"""Core of self-hosted-agent-sandbox: one session = one sandbox claimed from a warm pool.

Runs commands inside a kubernetes-sigs/agent-sandbox Sandbox (gVisor on the cluster side) claimed
from a SandboxWarmPool. Transport = ``kubectl exec`` (spawn-per-call). No agent framework is
imported here; adapters (Hermes plugin, MCP server, CLI) build on :class:`Sandbox`.

What travels into the sandbox ("host" below = the machine the agent runs on):
* Environment: only the host variables named in ``forward_env`` (names or globs; empty by
  default, so nothing), never host-identity names that would break the sandbox shell (PATH,
  HOME, HOSTNAME, ...). The sandbox runs and builds code; credentials stay on the host. Re-written
  when it changed and sourced by every command, so a changed value is seen by the next command.
* Git config: an exact key allowlist (identity and everyday settings; no aliases, commands,
  helpers, http/url/include) of the host ~/.gitconfig, and of each repository's .git/config inside
  the code dirs (plus what git needs there: format, branches, remotes); values with user:pass@
  are dropped; if sanitizing fails the sandbox gets an empty file. Other files in the code dirs,
  sync paths and seed dirs are sent as they are.
* Declared files/dirs (``sync_paths``): pushed at the SAME absolute path, change-checked before
  every command. The host copy is the source of truth; sandbox edits are never copied back.
* Code (``code_dirs``; default = the task cwd when it is under /workspaces): pushed like declared
  files; after every command, files the sandbox created/changed are pulled back and files it
  deleted are deleted on the host, so the host tree stays the git source of truth.
* Host commands (``host_commands``): a command made only of these plus glue that cannot touch
  files (cd, echo, piped grep/jq/head/...), with no substitutions, subshells or file
  redirections, confined to the code dirs, runs on the host itself (git network operations, plus
  exact sub-commands you list) so the credentials they need stay out of the sandbox. Code is
  pulled back first and re-pushed after. Inside the sandbox the same tools are shell functions
  that explain this and exit 97.
* Pull-back into ``.git`` is an allowlist (objects, refs, logs, HEAD, index, packed-refs and the
  like); config, hooks, gitfiles and everything else stay as the host has them, and host-side
  git runs with ``safe.bareRepository=explicit``, so nothing built in the sandbox can plant a hook
  or config that a later host-side ``git push`` would run. Writes through host symlinks that leave
  the code dirs are refused.
* Lifecycle: one claim per session (kept between commands, deleted by :meth:`Sandbox.close`).
  The claim also carries lifecycle.shutdownTime = now + ``idle_ttl`` (default 1800 s), renewed
  while commands run, so the cluster reclaims it if the host process dies.
"""
from __future__ import annotations

import contextlib
import fnmatch
import hashlib
import io
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import tarfile
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import NamedTuple
from urllib.parse import quote


class Allocation(NamedTuple):
    """Immutable, JSON-friendly cleanup target; credentials are deliberately excluded."""
    namespace: str
    claim: str
    claim_uid: str = ""
    sandbox: str = ""
    sandbox_uid: str = ""
    pod: str = ""
    pod_uid: str = ""
    inventoried: bool = False
    # Which driver owns the target. Ledgers written before drivers existed load as kubernetes.
    # docker: claim = container name, claim_uid = container id, namespace = "".
    driver: str = "kubernetes"


class ReleaseError(RuntimeError):
    """Cleanup is NOT verified. Retain allocation and retry after resolving the cause."""
    def __init__(self, message: str, allocation: Allocation):
        super().__init__(message)
        self.allocation = allocation

logger = logging.getLogger(__name__)

# Pull-back limits. The transfer is spooled to disk next to the code dirs (or agent_sandbox_pull_spool_dir),
# never held in memory and never put on the host's /tmp. Each has an agent_sandbox_pull_* config key.
_MiB = 1024 * 1024
_CHUNK = _MiB
PULL_MAX_BYTES = int(os.environ.get("AGENT_SANDBOX_PULL_MAX_BYTES") or 2048 * _MiB)
PULL_MAX_MANIFEST_BYTES = int(os.environ.get("AGENT_SANDBOX_PULL_MAX_MANIFEST_BYTES") or 64 * _MiB)
PULL_MAX_MEMBERS = int(os.environ.get("AGENT_SANDBOX_PULL_MAX_MEMBERS") or 100_000)
PULL_MAX_MANIFEST_FILES = int(os.environ.get("AGENT_SANDBOX_PULL_MAX_MANIFEST_FILES") or 500_000)
PULL_TIMEOUT = int(os.environ.get("AGENT_SANDBOX_PULL_TIMEOUT") or 300)
# >0: a failed final pull-back in close() keeps the claim this many seconds and raises (opt-in; default
# close() keeps its legacy best-effort delete). Kubernetes claims get shutdownTime = now + this.
PULL_RETAIN_TTL = int(os.environ.get("AGENT_SANDBOX_PULL_RETAIN_TTL") or 0)
PULL_SPOOL_DIR = os.environ.get("AGENT_SANDBOX_PULL_SPOOL_DIR", "")
_SPOOL_RESERVE = 512 * _MiB  # free disk left alone (the spool and the written files both need room)


class Queued(RuntimeError):
    """The sandbox is waiting for quota or node room; nothing ran. ``waited`` = seconds this call waited."""

    def __init__(self, waited: float, why: str):
        super().__init__(f"agent-sandbox: queued ({why}); waited {waited:.0f}s")
        self.waited, self.why = waited, why


class PullBackError(RuntimeError):
    """Pull-back failed and was not acknowledged; retry with :meth:`Sandbox.pull` on the same instance.

    ``applied`` counts files already published before a publish failure (no deletion happened then).
    A host-side OSError cause (disk, permission, type conflict) is also an instance of that OSError type.
    """
    applied: int = 0

    def __str__(self):
        msg = self.__dict__.get("_msg")
        return msg if msg is not None else super().__str__()


_COMBINED: dict = {}


def _with_cause(err: PullBackError, cause: BaseException) -> PullBackError:
    """``err``, re-typed to also be ``type(cause)`` when that is an OSError (callers catch OSError kinds)."""
    if not isinstance(cause, OSError):
        return err
    base = type(cause)
    cls = _COMBINED.get(base)
    if cls is None:
        cls = _COMBINED[base] = type(f"PullBack{base.__name__}", (PullBackError, base), {})
    new = cls(cause.errno, cause.strerror) if cause.errno is not None else cls(str(cause))
    new._msg = str(err)
    new.applied = getattr(err, "applied", 0)
    return new


def _conflict(cause: OSError) -> PullBackError:
    return _with_cause(PullBackError(f"pull-back conflicts with the host tree (resolve it, then pull() again): "
                                     f"{cause}"), cause)



def bash_argv(cmd_string: str, login: bool = False) -> list[str]:
    return ["bash", "-l", "-c", cmd_string] if login else ["bash", "-c", cmd_string]


def _popen_bash(cmd: list[str], stdin_data: str | None = None) -> subprocess.Popen:
    """Spawn with merged stdout/stderr; stdin is written on a thread so large payloads can't deadlock."""
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            stdin=subprocess.PIPE if stdin_data is not None else subprocess.DEVNULL,
                            text=True, encoding="utf-8", errors="replace")
    if stdin_data is not None:
        def _write():
            try:
                proc.stdin.buffer.write(stdin_data.encode("utf-8", "surrogateescape"))
            except (BrokenPipeError, OSError, ValueError):
                pass
            finally:
                try:
                    proc.stdin.close()
                except OSError:
                    pass
        threading.Thread(target=_write, daemon=True).start()
    return proc


class _FileSync:
    """Push host files that changed (mtime+size) since the last sync; delete ones that vanished.

    ``files_fn`` returns (host_path, remote_path) pairs. ``synced`` maps host path -> signature
    of what the sandbox holds, and is shared with the pull-back so pulled files don't bounce."""

    def __init__(self, files_fn, push_fn, delete_fn):
        self._files_fn, self._push_fn, self._delete_fn = files_fn, push_fn, delete_fn
        self.synced: dict[str, tuple[int, int]] = {}
        self._remote: dict[str, str] = {}

    def sync(self, *, force: bool = False) -> None:
        current = {}
        for host, remote in self._files_fn():
            k = _mtime_key(host)
            if k is not None:
                current[host] = (remote, k)
        changed = [(h, r) for h, (r, k) in current.items() if force or self.synced.get(h) != k]
        gone = [self._remote[h] for h in self.synced if h not in current and h in self._remote]
        if changed:
            self._push_fn(changed)
        if gone:
            self._delete_fn(gone)
        self.synced = {h: k for h, (_r, k) in current.items()}
        self._remote = {h: r for h, (r, _k) in current.items()}

_CLAIM_API = "extensions.agents.x-k8s.io/v1beta1"
_STATE_DIR = "/tmp/.agent-sbx"
_ENV_FILE = f"{_STATE_DIR}/env.sh"
_EVERY_PID = "-" + "1"  # kill(2) target: every process the caller may signal
# signal(): send $1 to every process whose command line contains the extended regex $2 (like pkill -f),
# except this shell and its parent. Exit 0 also when nothing matched.
_SIGNAL_MATCHING = r"""
me=$$; up=$PPID
for d in /proc/[0-9]*; do
  p=${d#/proc/}
  [ "$p" = "$me" ] || [ "$p" = "$up" ] || [ "$p" = 1 ] && continue
  c=$(tr '\0' ' ' < "$d/cmdline" 2>/dev/null) || continue
  [ -n "$c" ] || continue
  if printf '%s\n' "$c" | grep -Eq -- "$2"; then kill -"$1" "$p" 2>/dev/null || :; fi
done
exit 0
"""
_MARK_FILE = f"{_STATE_DIR}/mark"
# Host-identity names that must come from the sandbox itself (or the shell breaks / lies);
# never forwarded, even when the allowlist names them.
_ENV_SKIP = frozenset({
    "PATH", "HOME", "HOSTNAME", "PWD", "OLDPWD", "SHLVL", "_", "TERM", "SHELL", "USER", "LOGNAME",
    "TMPDIR", "SSH_AUTH_SOCK", "SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY", "DISPLAY", "PS1",
    "KUBECONFIG", "AGENT_SANDBOX_KUBECONFIG", "AGENT_SANDBOX_KUBECTL",
    "AGENT_SANDBOX_DOCKER", "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG", "DOCKER_CERT_PATH",
    "DOCKER_TLS_VERIFY",
    # Sized for the sandbox's own memory limit by its template, not the host's.
    "JAVA_TOOL_OPTIONS",
})
_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_GLOB_CHARS = frozenset("*?[")
_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
# Glue that may accompany a host-only command on the host, as an allowlist of exact
# option letters per command. Nothing here can name a file: filters read only from a pipe,
# value-taking options take values that are not paths, and no long options are accepted.
#   flags: boolean short options (combinable, e.g. -inv)
#   vals:  short options that take a value (separate or attached), never a path
#   pos:   max positional words (patterns, jq filter, tr sets; never files)
#   pipe:  must read from a pipe (cannot be the first command of a pipeline)
_GLUE = {
    "echo": dict(flags="neE", vals="", pos=99, pipe=False),
    "printf": dict(flags="", vals="", pos=99, pipe=False),
    "true": dict(flags="", vals="", pos=0, pipe=False),
    "false": dict(flags="", vals="", pos=0, pipe=False),
    ":": dict(flags="", vals="", pos=99, pipe=False),
    "pwd": dict(flags="LP", vals="", pos=0, pipe=False),
    "uname": dict(flags="amnrsv", vals="", pos=0, pipe=False),
    "head": dict(flags="q", vals="nc", pos=0, pipe=True),
    "tail": dict(flags="q", vals="nc", pos=0, pipe=True),
    "grep": dict(flags="EFGicnovqwxsh", vals="emAB", pos=1, pipe=True),
    "egrep": dict(flags="icnovqwxsh", vals="emAB", pos=1, pipe=True),
    "fgrep": dict(flags="icnovqwxsh", vals="emAB", pos=1, pipe=True),
    "wc": dict(flags="lcwm", vals="", pos=0, pipe=True),
    "sort": dict(flags="nrufhVbs", vals="t", pos=0, pipe=True),
    "uniq": dict(flags="cdui", vals="", pos=0, pipe=True),
    "cut": dict(flags="s", vals="dfcb", pos=0, pipe=True),
    "tr": dict(flags="dsc", vals="", pos=2, pipe=True),
    "jq": dict(flags="rcejMSaC", vals="", pos=1, pipe=True),
}
_LIGHT_CMDS = frozenset(_GLUE) | {"cd"}


def _glue_ok(words: list, piped: bool) -> bool:
    """True when ``words`` is an allowlisted glue command with allowlisted options only."""
    name, args = words[0], words[1:]
    spec = _GLUE.get(name)
    if spec is None or (spec["pipe"] and not piped):
        return False
    if name in ("echo", "printf", ":"):
        return True  # only print their words ($ and ~ were rejected earlier)
    pos, i = 0, 0
    while i < len(args):
        a = args[i]
        if a.startswith("--"):
            return False  # long options (--output=, --file=, --rawfile, ...) never allowed
        if a.startswith("-") and len(a) > 1:
            if name in ("head", "tail") and a[1:].isdigit():
                i += 1
                continue  # head -5
            for k, ch in enumerate(a[1:]):
                if ch in spec["flags"]:
                    continue
                if ch in spec["vals"]:
                    if not a[k + 2:]:
                        i += 1  # value is the next word (a pattern, count or delimiter)
                        if i >= len(args):
                            return False
                    break
                return False
        else:
            pos += 1
        i += 1
    return pos <= spec["pos"]


_SEPARATORS = frozenset({";", "&&", "||", "|"})
# Anything that substitutes, spawns or redirects keeps the whole command in the sandbox.
# "#" too: shlex and bash disagree on where a comment starts (bash: only at a word start).
_UNSAFE_SNIPPETS = ("$(", "`", "<(", ">(", "<<", "#", "\r")
_REMOTE_URL_RE = re.compile(r"^(?!file:)[A-Za-z][A-Za-z0-9+.-]*://")
_SCP_LIKE_RE = re.compile(r"^[^/:\s]+:(?!/)")  # git@host:group/repo.git, origin-style host:path
_USERINFO_RE = re.compile(r"://[^/\s@]+@")
# Git config that reaches the sandbox is an exact allowlist of keys whose values are names,
# booleans or refspecs, never commands or credentials (no aliases, sshCommand, askpass, helpers,
# http.*, url.*, include). Values carrying URL userinfo (user:token@) are dropped as well.
_GIT_SAFE_KEYS = frozenset({
    "user.name", "user.email", "init.defaultbranch", "pull.rebase", "pull.ff", "push.default",
    "push.autosetupremote", "core.autocrlf", "core.eol", "core.filemode", "core.ignorecase",
    "core.quotepath", "core.precomposeunicode", "core.symlinks", "core.safecrlf",
})
# Additionally kept in a repository's own .git/config (needed for git to work in the sandbox).
_GIT_REPO_KEYS = frozenset({"core.repositoryformatversion", "core.bare", "core.logallrefupdates",
                            "core.worktree", "extensions.objectformat", "extensions.worktreeconfig",
                            "extensions.refstorage"})
_GIT_REPO_SUBKEYS = {"branch": {"remote", "merge", "rebase"}, "remote": {"url", "pushurl", "fetch"},
                     "submodule": {"url", "active", "path", "branch"}}


def _gitconfig_key_forwarded(key: str, repo: bool = False) -> bool:
    """``key`` as printed by ``git config --list`` (section and name lower-cased)."""
    k = key.lower()
    if k in _GIT_SAFE_KEYS or (repo and k in _GIT_REPO_KEYS):
        return True
    section, _, rest = key.partition(".")
    sub, _, name = rest.rpartition(".")
    return repo and bool(sub) and name.lower() in _GIT_REPO_SUBKEYS.get(section.lower(), ())


def _sanitized_gitconfig(src: str, repo: bool) -> list[tuple[str, str]]:
    """(key, value) pairs of ``src`` that may enter the sandbox."""
    r = subprocess.run(["git", "config", "--file", src, "--list", "-z"], capture_output=True, timeout=10)
    if r.returncode != 0:  # malformed file: git may still print a partial list; use none of it
        raise subprocess.CalledProcessError(r.returncode, "git config --list", stderr=r.stderr)
    out = []
    for item in r.stdout.decode(errors="surrogateescape").split("\0"):
        key, _, val = item.partition("\n")
        if key and _gitconfig_key_forwarded(key, repo) and not _USERINFO_RE.search(val):
            out.append((key, val))
    return out


def _is_repo_gitconfig(path: str) -> bool:
    """A git repository's own config file anywhere under a ``.git`` dir: ``config`` and
    ``config.worktree`` of the repository, its submodules (``modules/``) and worktrees."""
    parts = Path(path).parts
    return len(parts) >= 2 and parts[-1] in ("config", "config.worktree") and ".git" in parts[:-1]


_TASK_PATH_RE = re.compile(r"/workspaces/[A-Za-z0-9._-]+/[A-Za-z0-9._-]+/workdir")
# Default host commands: git network operations only. A CLI that can run user-defined code
# (aliases, extensions, plugins) must not be listed wholesale; list exact sub-commands instead,
# e.g. "gh pr create", "gh pr view".
_DEFAULT_HOST_CMDS = ("git push", "git pull", "git fetch", "git clone", "git ls-remote",
                      "git remote update", "git remote add", "git remote set-url", "git submodule update")
# Per git sub-command: options that make git run another program or read config/templates from
# a path the sandbox could have written. Refused on the host.
_GIT_UNSAFE_ARGS = {
    "clone": ("-u", "--upload-pack", "--template", "-c", "--config", "--separate-git-dir"),
    "fetch": ("--upload-pack",), "pull": ("--upload-pack",), "ls-remote": ("--upload-pack",),
    "push": ("--receive-pack", "--exec"), "remote": ("--upload-pack",), "submodule": (),
}
# Env assignments allowed in front of a host command; anything else (GIT_SSH_COMMAND, GIT_EXEC_PATH,
# LD_PRELOAD, ...) could make the host run sandbox-chosen code.
# Values are switches only: GIT_TRACE=/path would make git write a file on the host.
_SAFE_ASSIGN_RE = re.compile(r"^((GIT_TRACE[A-Z_]*|GIT_CURL_VERBOSE|GIT_TERMINAL_PROMPT|NO_COLOR)=(0|1|2|true|false)?"
                             r"|(LANG|LC_[A-Z]+)=[A-Za-z0-9_.@-]*)$")
# Pull-back into a .git dir is an allowlist: history and index only. Everything else (config,
# hooks, commondir, gitdir, modules, worktrees, info, ...) stays as the host has it, and a
# ``.git`` *file* (gitfile redirect) is never written, so the host's git never runs
# sandbox-written hooks or config.
_GIT_PULL_TOP = frozenset({"objects", "refs", "logs"})
_GIT_PULL_FILES = frozenset({"HEAD", "ORIG_HEAD", "FETCH_HEAD", "MERGE_HEAD", "MERGE_MSG", "MERGE_MODE",
                             "CHERRY_PICK_HEAD", "REVERT_HEAD", "AUTO_MERGE", "index", "packed-refs",
                             "COMMIT_EDITMSG", "description", "shallow"})
# Directory names never mirrored as code (rebuilt from cache inside the sandbox).
_CODE_SKIP_DIRS = frozenset({"node_modules", ".venv", "venv", "target", "build", "dist", ".gradle",
                             "__pycache__", ".pytest_cache", ".mypy_cache", ".next", ".turbo"})


def _cfg(cc: dict, key: str, env: str, default):
    v = cc.get(key)
    if v is None or v == "":
        v = os.environ.get(env)
    return default if v is None or v == "" else v


def _as_list(v) -> list[str]:
    if v is None:
        return []
    if isinstance(v, str):
        return [s.strip() for s in re.split(r"[,\n]", v) if s.strip()]
    return [str(s).strip() for s in v if str(s).strip()]


def _task_dirs(path: str, task_files: tuple = ()) -> list[str]:
    """Code dirs implied by a cwd. Task-runner layout /workspaces/<ws>/<task>/workdir: the
    workdir, the sibling output dir and any ``task_files`` found in the task root (pushed only,
    e.g. requester metadata a git wrapper reads). Otherwise the path itself when task-deep."""
    parts = Path(os.path.abspath(path or "/")).parts  # ('/', 'workspaces', ws, task, ...)
    if len(parts) < 4 or parts[1] != "workspaces":
        return []
    task = os.path.join(*parts[:4])
    if len(parts) >= 5 and parts[4] == "workdir":
        out = [os.path.join(task, "workdir")]
        for name in task_files:
            meta = os.path.join(task, name)
            if os.path.isfile(meta):
                out.append(meta)
        if os.path.isdir(os.path.join(task, "output")):
            out.append(os.path.join(task, "output"))
        return [d for d in out if os.path.exists(d)]
    return [os.path.abspath(path)] if os.path.isdir(path) else []


def _norm(path: str) -> str:
    return os.path.normpath("/" + path.lstrip("/")) if path.startswith("/") else os.path.normpath(path)


def is_task_root(path: str) -> bool:
    """``/workspaces/<ws>/<task>`` exactly (the task-runner layout of :func:`_task_dirs`)."""
    if not path or not os.path.isabs(path):
        return False
    norm = _norm(path)
    ws = os.path.dirname(norm)
    return os.path.dirname(ws) == "/workspaces" and bool(os.path.basename(ws)) and bool(os.path.basename(norm))


def task_dir_of(path: str) -> str:
    """A task root stands for its ``workdir`` when that is a real directory; other paths are unchanged.

    Adopting a task root itself as a code dir resets it in the sandbox (``rm -rf`` + ``mkdir``), which
    wipes the sandbox copy of ``workdir`` and ``output`` under it and breaks every later pull-back."""
    if not path or not os.path.isabs(path):
        return path
    norm = _norm(path)
    if is_task_root(norm):
        wd = norm + "/workdir"
        if os.path.isdir(wd) and not os.path.islink(wd):
            return wd
    return path


def task_dirs(path: str, task_files: tuple = ()) -> list[str]:
    """:func:`_task_dirs`, except that a task root is never a code dir (it stands for its workdir;
    without one it yields nothing)."""
    path = task_dir_of(path)
    if is_task_root(path):
        return []
    return _task_dirs(path, task_files)


def _git_protected(path: str, is_dir: bool = False) -> bool:
    """True unless ``path`` is outside any .git dir or on the .git pull-back allowlist.
    A path named .git that is not a directory (a gitfile) is always protected."""
    parts = Path(path).parts
    if ".git" not in parts:
        return False
    i = parts.index(".git")
    rest = parts[i + 1:]
    if not rest:
        return not is_dir
    if rest[:2] == ("refs", "sbx"):  # host-owned checkpoint refs: never forged or deleted
        return True
    if rest[0] in _GIT_PULL_TOP and ".git" not in rest:
        return False
    return not (len(rest) == 1 and rest[0] in _GIT_PULL_FILES)


def _inside(path: str, roots: list) -> bool:
    """Real-path containment: refuses host symlinks that lead out of every root."""
    real = os.path.realpath(path)
    for r in roots:
        rr = os.path.realpath(r)
        if real == rr or real.startswith(rr.rstrip("/") + "/"):
            return True
    return False


def _safe_makedirs(path: str, roots: list) -> bool:
    """mkdir -p that never creates or enters anything outside ``roots``: walks down from the
    root. Symlinks are protected skips; ordinary type conflicts must fail receipt."""
    path = os.path.abspath(path)
    root = next((r for r in roots if path == r or path.startswith(r.rstrip("/") + "/")), None)
    if root is None or not _inside(root, [root]):
        return False
    cur = root
    for part in Path(os.path.relpath(path, root)).parts if path != root else ():
        cur = os.path.join(cur, part)
        if os.path.islink(cur):
            return False
        if not os.path.exists(cur):
            try:
                os.mkdir(cur)
            except FileExistsError:
                pass
        if os.path.islink(cur):
            return False
        if not os.path.isdir(cur):
            raise NotADirectoryError(f"agent-sandbox: pull-back directory conflicts with host path: {cur}")
    return _inside(path, roots)


def _host_git_env() -> dict:
    """Environment for host-side commands: git ignores bare repositories it merely discovers
    (a directory the sandbox wrote with HEAD/config/hooks) and never uses the ext:: transport."""
    env = dict(os.environ)
    n = int(env.get("GIT_CONFIG_COUNT", "0") or 0)
    for k, v in (("safe.bareRepository", "explicit"), ("protocol.ext.allow", "never")):
        env[f"GIT_CONFIG_KEY_{n}"], env[f"GIT_CONFIG_VALUE_{n}"] = k, v
        n += 1
    env["GIT_CONFIG_COUNT"] = str(n)
    return env


def _mtime_key(p: str):
    try:
        st = os.stat(p)
        return (st.st_mtime, st.st_size)
    except OSError:
        return None


def _sibling(name: str):
    """A sibling module of this package, also when this file is loaded on its own (tests load core.py
    by path)."""
    try:
        import importlib
        return importlib.import_module(f"{__package__}.{name}") if __package__ else _load_sibling(name)
    except ImportError:
        return _load_sibling(name)


def _load_sibling(name: str):
    import importlib.util
    import sys
    key = f"self_hosted_agent_sandbox_{name}"
    if key not in sys.modules:
        spec = importlib.util.spec_from_file_location(key, os.path.join(os.path.dirname(__file__), f"{name}.py"))
        mod = importlib.util.module_from_spec(spec)
        sys.modules[key] = mod
        spec.loader.exec_module(mod)
    return sys.modules[key]


def _checkpoint_module():
    """checkpoint.py, also when this file is loaded on its own (tests import core.py by path)."""
    return _sibling("checkpoint")


class Sandbox:
    """One SandboxClaim per session; persistent mode reuses the claim by session label.

    ``config`` keys are the ``agent_sandbox_*`` names (each falls back to its AGENT_SANDBOX_*
    environment variable). ``app`` labels the claims; ``seed_dirs`` are (host_dir, path under the
    sandbox HOME) pairs copied in once at start; ``extra_env_skip`` adds names never forwarded.
    Host variables reach the sandbox only when ``agent_sandbox_forward_env`` names them (empty by
    default): the sandbox runs and builds code, credentials stay on the host."""

    def __init__(self, *, cwd: str = "", timeout: int = 600, session: str = "default",
                 config: dict | None = None, app: str = "agent-sandbox",
                 seed_dirs: tuple = (), extra_env_skip: tuple = (), on_allocation=None,
                 driver: str | None = None, spec=None, sync: str | None = None, before_acquire=None,
                 watchdog: bool | None = None, lazy: bool = False):
        cc = dict(config or {})
        if driver is not None:
            cc["agent_sandbox_driver"] = driver
        self._app = app
        self._task_label = _session_label(session)
        self._watchdog_on = (str(_cfg(cc, "agent_sandbox_watchdog", "AGENT_SANDBOX_WATCHDOG", False)).lower()
                             in ("true", "1", "yes")) if watchdog is None else bool(watchdog)
        self._watchdog_proc = None
        self._driver = _make_driver(self, cc, spec)  # validated before any claim is attempted
        mode = sync if sync is not None else _cfg(cc, "agent_sandbox_sync", "AGENT_SANDBOX_SYNC",
                                                  "none" if self._driver.name == "pod" else "push-pull")
        if mode not in ("none", "push-pull"):
            raise ValueError(f"agent-sandbox: sync must be 'none' or 'push-pull', got {mode!r}")
        # none: the code dirs ARE the sandbox's (host mounts at the same paths); nothing is copied either
        # way and nothing in them is ever reset (a reset would delete the host tree through the mount).
        self._sync_none = mode == "none"
        self._before_acquire = before_acquire
        self._kubectl = str(_cfg(cc, "agent_sandbox_kubectl", "AGENT_SANDBOX_KUBECTL", "kubectl"))
        self._kubeconfig = str(_cfg(cc, "agent_sandbox_kubeconfig", "AGENT_SANDBOX_KUBECONFIG",
                                    str(Path.home() / ".kube" / "agent-sandbox.yaml")))
        # Shell the SDK's own sandbox scripts run under. "sh" for images without bash (busybox, e.g. a rootless
        # BuildKit): the SDK's scripts are POSIX sh; push-pull sync still needs GNU tools (docs/artifact-pull.md).
        self._shell_name = str(_cfg(cc, "agent_sandbox_shell", "AGENT_SANDBOX_SHELL", "bash"))
        if self._shell_name not in ("bash", "sh"):
            raise ValueError(f"agent-sandbox: shell must be 'bash' or 'sh', got {self._shell_name!r}")
        self._ns = str(_cfg(cc, "agent_sandbox_namespace", "AGENT_SANDBOX_NAMESPACE", "sbx"))
        self._pool = str(_cfg(cc, "agent_sandbox_pool", "AGENT_SANDBOX_POOL", "agent-4g"))
        self._container = str(_cfg(cc, "agent_sandbox_container", "AGENT_SANDBOX_CONTAINER", "main"))
        # Default: one sandbox per session, deleted at close.
        self._persistent = str(_cfg(cc, "agent_sandbox_persistent", "AGENT_SANDBOX_PERSISTENT",
                                    False)).lower() in ("true", "1", "yes")
        if self._persistent and self._driver.name == "pod":
            raise ValueError("agent-sandbox: the pod driver is one-shot; persistent mode needs a pool driver")
        if self._persistent and self._watchdog_on:
            raise ValueError("agent-sandbox: watchdog deletes the sandbox when this process dies; "
                             "it cannot be combined with persistent mode")
        # ~/.gitconfig in the sandbox := the allowlisted part of the host's, at every claim. Off for a caller whose
        # sandbox HOME is a persistent per-owner directory shared by concurrent runs (it would delete what those runs
        # and earlier ones set with `git config --global`); identity and credentials then come from GIT_* variables.
        self._push_gitconfig_on = str(_cfg(cc, "agent_sandbox_push_gitconfig", "AGENT_SANDBOX_PUSH_GITCONFIG",
                                           True)).lower() in ("true", "1", "yes")
        self._strict_pull = str(_cfg(cc, "agent_sandbox_strict_pull", "AGENT_SANDBOX_STRICT_PULL",
                                    False)).lower() in ("true", "1", "yes")
        self._pull_pending = False
        # Cluster-side backstop: the claim expires unless renewed by activity (host crash, OOM, kill -9).
        self._idle_ttl = int(_cfg(cc, "agent_sandbox_idle_ttl", "AGENT_SANDBOX_IDLE_TTL", 1800))
        self._ttl_renewed = 0.0
        self._claim_timeout = int(_cfg(cc, "agent_sandbox_claim_timeout", "AGENT_SANDBOX_CLAIM_TIMEOUT", 180))
        self._sync_paths = [os.path.expanduser(p) for p in _as_list(
            _cfg(cc, "agent_sandbox_sync_paths", "AGENT_SANDBOX_SYNC_PATHS", ""))]
        host_cmds = _cfg(cc, "agent_sandbox_host_commands", "AGENT_SANDBOX_HOST_COMMANDS", None)
        self._host_cmds = tuple(_as_list(host_cmds)) if host_cmds is not None else _DEFAULT_HOST_CMDS
        # Allowlist of host variables to forward (names or globs such as NPM_CONFIG_*). Empty by default.
        fwd = _as_list(_cfg(cc, "agent_sandbox_forward_env", "AGENT_SANDBOX_FORWARD_ENV", ""))
        self._env_forward = frozenset(x for x in fwd if not _GLOB_CHARS & set(x))
        self._env_forward_globs = tuple(x for x in fwd if _GLOB_CHARS & set(x))
        skip = _as_list(_cfg(cc, "agent_sandbox_env_skip", "AGENT_SANDBOX_ENV_SKIP", ""))
        self._env_skip = (_ENV_SKIP | frozenset(extra_env_skip)
                          | frozenset(x for x in skip if not _GLOB_CHARS & set(x)))
        self._env_skip_globs = tuple(x for x in skip if _GLOB_CHARS & set(x))  # e.g. *_TOKEN
        self._task_files = tuple(_as_list(_cfg(cc, "agent_sandbox_task_files", "AGENT_SANDBOX_TASK_FILES", "")))
        # Code and configs are mirrored at identical absolute paths, so keep the host's cwd.
        start_cwd = cwd if cwd and cwd.startswith("/") else "/workspace"
        code_dirs = _as_list(_cfg(cc, "agent_sandbox_code_dirs", "AGENT_SANDBOX_CODE_DIRS", ""))
        if not code_dirs:
            code_dirs = task_dirs(start_cwd, self._task_files)
        self._auto_code_dirs = not _as_list(_cfg(cc, "agent_sandbox_code_dirs", "AGENT_SANDBOX_CODE_DIRS", ""))
        self._code_dirs = [os.path.abspath(d).rstrip("/") for d in code_dirs]
        self._config = dict(cc)
        self._checkpoint = str(_cfg(cc, "agent_sandbox_checkpoint", "AGENT_SANDBOX_CHECKPOINT",
                                    False)).lower() in ("true", "1", "yes")
        # Say a failed post-command pull-back at the start of that command's output (default: log only).
        self._pull_note_on = str(_cfg(cc, "agent_sandbox_pull_note", "AGENT_SANDBOX_PULL_NOTE",
                                      False)).lower() in ("true", "1", "yes")
        self._pull_retain_ttl = int(_cfg(cc, "agent_sandbox_pull_retain_ttl", "AGENT_SANDBOX_PULL_RETAIN_TTL",
                                         PULL_RETAIN_TTL) or 0)
        self.cwd, self.timeout = start_cwd, timeout
        self._seed_dirs = list(seed_dirs)
        self._lock = threading.Lock()
        self._claim = None
        self._pod = None
        self._env_digest = None
        self._allocation: Allocation | None = None
        self._on_allocation = on_allocation
        self._file_sync = None
        self._started = False
        self._start_lock = threading.Lock()
        if not lazy:
            self._start()

    def _start(self) -> None:
        """Claim and initialize (at construction, or with ``lazy=True`` the first time something has to
        run in the sandbox). Confined host commands and close() never claim."""
        if self.__dict__.get("_started", True):
            return
        with self._start_lock:
            if self._started:
                return
            try:
                self._initialize()
            except BaseException as error:
                # Preserve the original error type/cause, but never lose a possible allocation.
                setattr(error, "allocation", self._allocation)
                raise
            self._started = True

    @property
    def started(self) -> bool:
        """False while a ``lazy=True`` sandbox has not been claimed yet."""
        return self.__dict__.get("_started", True)

    def _initialize(self) -> None:
        if self._before_acquire is not None:
            # Admission (e.g. wait for node memory): blocks or raises before anything is created.
            resolve = getattr(self._drv, "resolve", None)
            self._before_acquire(resolve() if resolve else None)
        self._acquire()
        self._drv.prepare(self._prepare_paths(self._code_dirs + self._sync_paths + [self.cwd]))
        self._remote_home = (self._exec_simple("printf %s \"$HOME\"") or "/root").strip() or "/root"
        self._exec_simple(f"mkdir -p {_STATE_DIR} && chmod 700 {_STATE_DIR} && : > {_ENV_FILE}; "
                          f"mkdir -p {shlex.quote(self.cwd)} 2>/dev/null || true")
        self._reset_remote_dirs(self._code_dirs)
        self._seed()
        if getattr(self, "_push_gitconfig_on", True):  # objects built without __init__ (subclasses, tests): as before
            self._push_gitconfig()
        self._file_sync = self._make_file_sync()
        if self._file_sync is not None:
            self._file_sync.sync(force=True)
        self._push_env(force=True)
        if self._code_dirs and not getattr(self, "_sync_none", False):  # reused claim: only later sandbox edits flow back
            self._exec_simple(f"touch {_MARK_FILE}")

    # ---- driver seam: claim / exec / release (kubernetes or docker) -----------
    @property
    def _drv(self):
        """The driver; instances built without __init__ (tests, adapters) are kubernetes."""
        d = self.__dict__.get("_driver")
        if d is None:
            d = self.__dict__["_driver"] = _KubernetesDriver(self)
        return d

    @staticmethod
    def _prepare_paths(paths) -> list[str]:
        """Remote directories that must exist and be writable before files are pushed there."""
        out = []
        for p in paths:
            p = os.path.abspath(p)
            d = p if os.path.isdir(p) or not os.path.exists(p) else os.path.dirname(p)
            if d != "/" and d not in out:
                out.append(d)
        return out

    # ---- detached watchdog (watchdog.py) ---------------------------------------
    def _start_watchdog(self, allocation: Allocation) -> None:
        """Arm before the create call: the owner can die between create and Ready, too."""
        watchdog = _sibling("watchdog")
        argv = self._drv.watchdog_argv(allocation)
        self._watchdog_proc, self._watchdog_fd = watchdog.start(
            argv, str(_cfg(self._config_for_watchdog(), "agent_sandbox_watchdog_log", "AGENT_SANDBOX_WATCHDOG_LOG", "")))
        logger.info("agent-sandbox: watchdog pid %s armed for %s", self._watchdog_proc.pid, allocation.claim)

    def _config_for_watchdog(self) -> dict:
        return self.__dict__.get("_config") or {}

    def _disarm_watchdog(self) -> None:
        proc = self.__dict__.get("_watchdog_proc")
        if proc is None:
            return
        watchdog = _sibling("watchdog")
        watchdog.disarm(self._watchdog_fd)
        with contextlib.suppress(Exception):
            proc.wait(timeout=5)
        self._watchdog_proc = None

    # ---- streaming, signals, resize (opt-in extras; execute() stays the main path) ----------
    def popen(self, argv: list[str], *, stdin=None, stdout=None, stderr=None, env_file: bool = True,
              cwd: str = "", **popen_kw) -> subprocess.Popen:
        """Start ``argv`` in the sandbox and return the local Popen of the exec (streams both ways).

        Pushes changed host files and the env file first (``before_command``); with ``env_file`` the
        command runs under ``bash -c '. <env>; cd <cwd>; exec "$@"'``. Receipt is the caller's: call
        :meth:`pull` after it exits (push-pull sync). Stop it with :meth:`signal`; killing the local
        Popen only ends the exec stream, not necessarily the remote process.
        """
        self._start()
        self._renew_ttl()
        if getattr(self, "_suspended", False):
            self.resume()
        if self._pull_pending:
            self._pull_code()
        self.before_command()
        run = list(argv)
        if env_file or cwd:
            d = shlex.quote(cwd or self.cwd)
            run = [self._shell, "-c", f"{self.env_prefix() if env_file else ''}cd {d} 2>/dev/null || cd /\n"
                                 'exec "$@"', "sbx", *run]
        return subprocess.Popen(self._exec_argv(*run, stdin=stdin is not None), stdin=stdin, stdout=stdout,
                                stderr=stderr, **popen_kw)

    def signal(self, sig: str = "TERM", pattern: str = "", *, kill_after: float | None = None,
               timeout: float = 15) -> bool:
        """Send ``sig`` to processes in the sandbox: those whose command line matches ``pattern``
        (``pkill -f``, run directly so it cannot match a wrapper shell), else every process the sandbox
        user may signal (POSIX ``kill`` with pid -1; PID 1 is spared). With ``kill_after`` the same set
        gets SIGKILL that many seconds later. True if the signal exec ran (also when nothing matched)."""
        sig = str(sig).upper().removeprefix("SIG")
        if not re.fullmatch(r"[A-Z0-9]+", sig):
            raise ValueError(f"bad signal {sig!r}")

        def send(s: str) -> bool:
            # /proc scan in POSIX sh: images without procps (no ps/pkill) work too. The scanning shell and
            # its parent never match (their command lines contain the pattern as an argument).
            argv = (["sh", "-c", _SIGNAL_MATCHING, "sh", s, pattern] if pattern
                    else ["sh", "-c", f"kill -{s} -- " + _EVERY_PID])
            try:
                r = subprocess.run(self._exec_argv(*argv), capture_output=True, timeout=timeout)
            except (OSError, subprocess.SubprocessError):
                return False
            return r.returncode == 0 if pattern else True
        ok = send(sig)
        if kill_after:
            time.sleep(float(kill_after))
            send("KILL")
        return ok

    # ---- hibernation (kubernetes driver; agent-sandbox Sandbox spec.operatingMode) ------------------
    def suspend(self, *, timeout: float = 20) -> bool:
        """Give back the sandbox's CPU and memory, keep its disks: patch the claim's Sandbox to
        ``operatingMode: Suspended`` (the Pod is deleted; volumeClaimTemplates PVCs stay bound).

        Receives pending edits first (a suspended Pod cannot be pulled from). Only the kubernetes driver;
        needs ``patch`` on ``sandboxes``. Who decides *when* (idle detection, locks with other processes)
        is the caller's. False when unsupported or refused. :meth:`resume` (or the next command, which
        calls it) brings it back."""
        if self._drv.name != "kubernetes" or not self._pod:
            return False
        if self._code_dirs and not getattr(self, "_sync_none", False):
            self._pull_code()
        r = self._run_k("patch", "sandbox", self._pod, "--type", "merge", "-p",
                        json.dumps({"spec": {"operatingMode": "Suspended"}}), timeout=timeout)
        if r.returncode != 0:
            logger.warning("agent-sandbox: suspend %s refused: %s", self._pod, r.stderr.strip()[:200])
            return False
        self._suspended = True
        return True

    def resume(self, *, wait: float = 300, poll: float = 0.5, t0: float | None = None) -> float | None:
        """Make a suspended Sandbox run again and wait until it accepts exec. Returns None when it was
        running all along, else the seconds waited. Raises :class:`Queued` when not ready within ``wait``
        (the Sandbox stays Running/queued: call again to keep its place, e.g. behind a Kueue gate).
        ``t0`` (monotonic; default now) starts the budget: time spent waiting for this Sandbox's lock
        behind another command's resume counts too, so every queued caller gets its answer in ``wait``.

        After a resume the Pod is new: ``/tmp`` is empty and every process is gone. The SDK's state
        (env file, pull-back mark) is rebuilt and code dirs a disk no longer has are pushed again."""
        if self._drv.name != "kubernetes" or not self._pod:
            return None
        t0 = time.monotonic() if t0 is None else t0
        guard = self._pull_guard()
        if not guard.acquire(timeout=max(0.0, t0 + wait - time.monotonic())):
            raise Queued(time.monotonic() - t0, "waiting behind another command that is resuming this sandbox")
        try:
            return self._resume_locked(t0, wait, poll)
        finally:
            guard.release()

    def _resume_locked(self, t0: float, wait: float, poll: float) -> float | None:
        deadline = t0 + wait
        why, patched = "starting", False

        def left():
            now = time.monotonic()
            if now >= deadline:
                raise Queued(now - t0, why)
            return deadline - now

        r = self._run_k("get", "sandbox", self._pod, "-o", "json", timeout=min(20, wait))
        st = json.loads(r.stdout or "{}") if r.returncode == 0 else {}
        if (st.get("spec", {}).get("operatingMode") or "Running") == "Running" and not getattr(self, "_suspended", False):
            return None
        while True:
            try:
                r = self._run_k("get", "sandbox", self._pod, "-o", "json", timeout=min(20, left()))
                st = json.loads(r.stdout or "{}") if r.returncode == 0 else {}
                mode = st.get("spec", {}).get("operatingMode") or "Running"
                ready = any(c.get("type") == "Ready" and c.get("status") == "True"
                            for c in st.get("status", {}).get("conditions", []))
                if mode != "Running" and not patched:
                    p = self._run_k("patch", "sandbox", self._pod, "--type", "merge", "-p",
                                    json.dumps({"spec": {"operatingMode": "Running"}}), timeout=min(20, left()))
                    if p.returncode != 0:
                        raise RuntimeError(f"agent-sandbox: resuming {self._pod} failed: {p.stderr.strip()[:200]}")
                    patched = True
                    continue
                if mode == "Running" and ready:
                    why = "Pod Ready, waiting for exec"
                    try:
                        self._exec_simple("true", timeout=min(20, left()))
                    except (RuntimeError, subprocess.TimeoutExpired):
                        pass
                    else:
                        left()
                        break
                elif why == "starting":
                    why = self._queue_reason(min(20, left()))
            except subprocess.TimeoutExpired:
                pass
            time.sleep(min(poll, left()))
        self._after_resume()
        self._suspended = False  # only now: a failed restoration stays retryable (next command resumes again)
        return time.monotonic() - t0

    def _queue_reason(self, timeout: float) -> str:
        r = self._run_k("get", "pod", self._pod, "-o", "json", timeout=timeout)
        if r.returncode != 0:
            return "pod not created yet"
        p = json.loads(r.stdout or "{}")
        if any("kueue" in g.get("name", "") for g in p.get("spec", {}).get("schedulingGates", [])):
            return "waiting in the sandbox queue for quota (Kueue)"
        for c in p.get("status", {}).get("conditions", []):
            if c.get("type") == "PodScheduled" and c.get("status") == "False":
                return "waiting for free memory on a sandbox node"
        return "starting"

    def _after_resume(self) -> None:
        """New Pod on the same disks: rebuild /tmp state; the mark gets "now" (every command ended with a
        pull-back before the suspend); code dirs the disks no longer have are pushed again."""
        self._exec_simple(f"mkdir -p {_STATE_DIR} && chmod 700 {_STATE_DIR} && : > {_ENV_FILE}")
        self._env_digest = None
        self._push_env(force=True)
        dirs = [d for d in self._code_dirs if d and os.path.isdir(d)]
        missing = []
        if dirs:
            script = 'for d in "$@"; do [ -d "$d" ] || printf "%s\\n" "$d"; done'
            out = subprocess.run(self._exec_argv(self._shell, "-c", script, "_", *dirs), capture_output=True,
                                 check=True, timeout=30).stdout.decode(errors="replace")
            missing = [x for x in out.splitlines() if x]
        if not getattr(self, "_sync_none", False):
            self._exec_simple(f"touch {_MARK_FILE}")
        if missing and self._file_sync is not None:
            logger.info("agent-sandbox: resumed sandbox lacks %s (no persistent disk?): pushing them again", missing)
            self._file_sync.synced = {}
            self._file_sync.sync(force=True)

    def resize(self, *, memory: str | None = None, limit_memory: str | None = None,
               cpu: str | None = None) -> bool:
        """Grow (or shrink) the running sandbox's resources in place, without a restart.

        pod/kubernetes drivers: patch the Pod's ``resize`` subresource (Kubernetes in-place resize;
        RBAC needs ``patch`` on ``pods/resize``); docker: ``docker update``. False when refused or
        unsupported; the sandbox keeps running unchanged then."""
        fn = getattr(self._drv, "resize", None)
        return bool(fn(memory, limit_memory, cpu)) if fn else False

    # ---- kubectl plumbing -------------------------------------------------
    @property
    def _shell(self) -> str:
        """Shell for the SDK's own sandbox scripts (instances built without __init__: bash)."""
        return self.__dict__.get("_shell_name") or "bash"

    def _k(self, *args: str) -> list[str]:
        return [self._kubectl, "--kubeconfig", self._kubeconfig, "-n", self._ns, *args]

    def _run_k(self, *args: str, inp: str | None = None, timeout: float = 60) -> subprocess.CompletedProcess:
        return subprocess.run(self._k(*args), input=inp, capture_output=True, text=True, timeout=timeout)

    def _exec_argv(self, *argv: str, stdin: bool = False) -> list[str]:
        return self._drv.exec_argv(*argv, stdin=stdin)

    def _exec_simple(self, script: str, timeout: int = 60, inp: bytes | None = None) -> str:
        r = subprocess.run(self._exec_argv(self._shell, "-c", script, stdin=inp is not None),
                           input=inp, capture_output=True, timeout=timeout)
        if r.returncode != 0:
            raise RuntimeError(f"agent-sandbox exec failed rc={r.returncode}: "
                               f"{r.stderr.decode(errors='replace').strip()[:300]}")
        return r.stdout.decode(errors="replace")

    # ---- claim lifecycle --------------------------------------------------
    @property
    def allocation(self) -> Allocation | None:
        """Latest immutable target, retained even after legacy close()."""
        return self._allocation

    def _observe_allocation(self, allocation: Allocation) -> None:
        self._allocation = allocation
        if getattr(self, "_watchdog_on", False) and getattr(self, "_watchdog_proc", None) is None:
            self._start_watchdog(allocation)
        if self._on_allocation is not None:
            # An equal snapshot may follow a failed persistence callback; retry it too.
            self._on_allocation(allocation)

    def _find_existing_claim(self) -> str | None:
        r = self._run_k("get", "sandboxclaims", "-l", f"agent-sandbox/session={self._task_label}", "-o", "json")
        if r.returncode != 0:
            return None
        items = json.loads(r.stdout or "{}").get("items", [])
        return items[0]["metadata"]["name"] if items else None

    def _lifecycle(self) -> dict:
        lc = {"shutdownPolicy": "Delete"}
        if self._idle_ttl > 0:
            t = time.gmtime(time.time() + self._idle_ttl)
            lc["shutdownTime"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", t)
        return lc

    def _renew_ttl(self) -> None:
        """Push the backstop expiry forward while the session is active (at most once a minute)."""
        self._drv.renew()

    def _acquire(self) -> None:
        self._drv.acquire()

    # ---- tar transport ------------------------------------------------------
    def _tar_push(self, pairs: list[tuple[str, str]]) -> None:
        """Stream a tar of ``pairs`` into the sandbox (never built in memory), then align the pushed
        files' sandbox mtime to the pull-back mark so they are not mistaken for sandbox edits."""
        if not pairs:
            return
        with tempfile.TemporaryFile() as err:
            p = subprocess.Popen(self._exec_argv("tar", "xpf", "-", "-C", "/", "--no-same-owner", stdin=True),
                                 stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=err)
            sent: list[str] = []
            try:
                with tarfile.open(fileobj=p.stdin, mode="w|") as tar:
                    for host, remote in pairs:
                        try:
                            if _is_repo_gitconfig(host) and os.path.isfile(host):
                                try:
                                    self._add_repo_gitconfig(tar, host, remote)
                                except (OSError, subprocess.SubprocessError) as e:
                                    # fail closed: an empty file replaces whatever the sandbox held
                                    logger.warning("agent-sandbox: %s sent empty, sanitizing failed: %s", host, e)
                                    info = tar.gettarinfo(host, arcname=remote.lstrip("/"))
                                    info.size = 0
                                    tar.addfile(info)
                            else:
                                tar.add(host, arcname=remote.lstrip("/"), recursive=False)
                            sent.append(remote)
                        except (OSError, subprocess.SubprocessError):
                            continue
            except BrokenPipeError:
                pass  # tar on the other side died; its stderr says why
            finally:
                with contextlib.suppress(OSError):
                    p.stdin.close()
            try:
                rc = p.wait(timeout=300)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()
                raise RuntimeError("agent-sandbox: push timed out")
            if rc != 0:
                err.seek(0)
                raise RuntimeError(f"agent-sandbox: push failed: {err.read(300).decode(errors='replace')}")
        self._align_pushed(sent)

    def _align_pushed(self, remotes: list[str]) -> None:
        """Give just-pushed code files the mark's mtime (they are host state, not sandbox edits), then
        record their ``<ctime> <path>`` in ``<mark>.pushed``: the push and this touch both set ctime, so
        the pull-back's ctime test skips exactly these until the sandbox changes them again."""
        if not remotes or not getattr(self, "_code_dirs", None) or getattr(self, "_sync_none", False):
            return
        roots = [d for d in self._code_dirs if d]
        paths = [r for r in remotes if any(r.startswith(d + "/") for d in roots)]
        if not paths:
            return
        payload = ("\0".join(paths) + "\0").encode(errors="surrogateescape")
        lst = os.path.dirname(_MARK_FILE) + "/push.list"
        script = (f"[ -e {_MARK_FILE} ] || exit 0; cat > {lst}; "
                  f"xargs -0 -r -a {lst} touch -c -h -r {_MARK_FILE} --; "
                  f"find -files0-from {lst} -maxdepth 0 -type f -printf '%C@ %p\\0' 2>/dev/null "
                  f">> {_MARK_FILE}.pushed || true; rm -f {lst}")
        try:
            self._exec_simple(script, timeout=120, inp=payload)
        except Exception as e:  # worst case: one extra pull-back of these files
            logger.warning("agent-sandbox: mtime align failed: %s", e)

    @staticmethod
    def _add_repo_gitconfig(tar: tarfile.TarFile, host: str, remote: str) -> None:
        """Push a repository's .git/config with only the allowlisted keys (see _GIT_SAFE_KEYS)."""
        with tempfile.TemporaryDirectory(prefix="agent-sbx-gitcfg-") as d:
            tmp = os.path.join(d, "config")
            open(tmp, "w").close()
            for key, val in _sanitized_gitconfig(host, repo=True):
                subprocess.run(["git", "config", "--file", tmp, "--add", key, val],
                               capture_output=True, timeout=10, check=True)
            info = tar.gettarinfo(host, arcname=remote.lstrip("/"))
            data = open(tmp, "rb").read()
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))

    def _rm_remote(self, paths: list[str]) -> None:
        if paths:
            self._exec_simple("rm -f -- " + " ".join(shlex.quote(p) for p in paths))

    # ---- seed dirs (one-time copy, e.g. an agent's skills) -----------------
    def _seed(self) -> None:
        for src, rel in self._seed_dirs:
            try:
                src = str(src)
                if os.path.isdir(src):
                    dst = f"{self._remote_home}/{str(rel).strip('/')}"
                    self._tar_push([(h, dst + h[len(src):]) for h, _ in self._walk(src, code=True)])
            except Exception as e:  # a convenience; never block the session on it
                logger.warning("agent-sandbox: seed %s failed: %s", src, e)

    # ---- declared files + code: host -> sandbox, change-checked per command
    @staticmethod
    def _walk(root: str, code: bool) -> list[tuple[str, str]]:
        if os.path.isfile(root):
            return [(root, root)]
        out = []
        for d, dirs, files in os.walk(root):
            if code:
                dirs[:] = [x for x in dirs if x not in _CODE_SKIP_DIRS]
            for f in files:
                p = os.path.join(d, f)
                if not os.path.islink(p) and os.path.isfile(p):
                    out.append((p, p))
        return out

    def _code_files(self) -> list[tuple[str, str]]:
        return [x for d in self._code_dirs if os.path.isdir(d) for x in self._walk(d, code=True)]

    def _code_meta(self) -> list[tuple[str, str]]:
        return [(f, f) for f in self._code_dirs if os.path.isfile(f)]

    def _all_files(self) -> list[tuple[str, str]]:
        return ([x for p in self._sync_paths for x in self._walk(p, code=False)]
                + self._code_meta() + self._code_files())

    def _make_file_sync(self):
        if getattr(self, "_sync_none", False) or (not self._sync_paths and not self._code_dirs):
            return None
        fs = _FileSync(self._all_files, self._tar_push, self._rm_remote)
        plain = fs.sync

        def sync(*, force: bool = False) -> None:  # shares the synced map with the pull-back
            with self._pull_guard():
                plain(force=force)
        fs.sync = sync
        return fs

    # ---- code: sandbox -> host after each command ------------------------
    def _pull_code(self) -> tuple[int, int]:
        """Receive the sandbox's edits to the code dirs; one pull-back at a time per Sandbox.

        Bounded: the transfer is spooled to disk in chunks under a byte budget and a deadline, never
        held in memory and never on the host's /tmp. Its envelope (``all``, ``changed.tar``, final
        ``checksums``) is verified before any host write or deletion; every file is staged beside its
        target and deletions are planned before anything is published; the mark is ACKed only after
        the host applied the transfer. Failures raise :class:`PullBackError` without ACK (retry with
        :meth:`pull`). Commands on a Sandbox instance must be serialized by the caller.
        """
        if getattr(self, "_sync_none", False):
            self._pull_pending = False  # shared mounts: nothing to receive
            return (0, 0)
        with self._pull_guard():
            try:
                return self._pull_once()
            except PullBackError as e:
                note = self._missing_code_dirs_note()
                if note:
                    e.args = (f"{e}{note}",)
                applied = getattr(e, "applied", 0)
                progress = (f"{applied} files were already written, nothing was deleted" if applied
                            else "nothing was copied or deleted")
                self._pull_note.text = (f"[agent-sandbox] copying this command's file changes back to the host "
                                        f"failed, {progress} ({e}); the next command tries again.\n")
                raise

    def _pull_guard(self):
        lock = self.__dict__.get("_pull_lock")
        if lock is None:
            lock = self.__dict__["_pull_lock"] = threading.RLock()
        return lock

    def _pull_once(self) -> tuple[int, int]:
        if not self._code_dirs or self._pod is None:
            return (0, 0)
        dirs = " ".join(shlex.quote(d) for d in self._code_dirs if os.path.isdir(d))
        if not dirs:
            return (0, 0)
        mark = _MARK_FILE
        state = os.path.dirname(mark)
        pushed = mark + ".pushed"
        prune = " -o ".join(f"-name {shlex.quote(n)}" for n in sorted(_CODE_SKIP_DIRS))
        walk = f"find {dirs} -type d \\( {prune} \\) -prune -o "
        inaccessible = "-type d ! \\( -readable -executable \\)"
        find = f"{walk}{inaccessible} -prune -o -type f"
        self._pull_pending = True
        # Selection: mtime newer than the mark, or ctime newer (cp -a, tar xp, rsync -a, touch -r and unzip
        # keep an old mtime) except files whose ctime still equals what the last pushes recorded (the push
        # itself sets ctime). pipefail: a failing find/sort/comm fails the round before anything is ACKed.
        script = (f"set -eo pipefail; touch {mark}.new; cd /; "
                  # inaccessible subtrees stay in the deletion manifest (as 'dir/'), without traversing them
                  f"{walk}{inaccessible} -printf '%p/\\0' -prune -o -type f -print0 2>/dev/null > {state}/all; "
                  f"{find} ! -newer {mark} -cnewer {mark} -readable -printf '%C@ %p\\0' 2>/dev/null "
                  f"| LC_ALL=C sort -z > {state}/ctimed; "
                  f"touch {pushed}; LC_ALL=C sort -z {pushed} > {state}/pushed.sorted; "
                  f"{{ {find} -newer {mark} -readable -print0; "
                  f"LC_ALL=C comm -z -23 {state}/ctimed {state}/pushed.sorted | sed -z 's/^[^ ]* //'; }} "
                  f"2>/dev/null > {state}/files; "
                  f"{walk}{inaccessible} -prune -o -type d -empty -print0 2>/dev/null > {state}/dirs; "
                  f"cat {state}/files {state}/dirs > {state}/changed; "
                  # each hard-linked name as its own file; exit 1 = a file changed while read (archive valid)
                  f"tar cf {state}/changed.tar --hard-dereference --no-recursion --null -T {state}/changed "
                  f"2>/dev/null || [ $? -eq 1 ]; "
                  # Nothing changed at all: ACK in the sandbox (saves an exec per quiet command). Anything else,
                  # empty directories included, is ACKed by the host only after it applied the transfer.
                  f"if [ ! -s {state}/changed ]; then mv -f {mark}.new {mark}; : > {pushed}; fi; "
                  f"cd {state}; sha256sum -b all changed.tar > checksums; "
                  f"tar cf - -C {state} all changed.tar checksums")
        t0 = time.monotonic()
        self._pull_bytes = 0
        try:
            with self._spool() as spool:
                self._fetch_to_spool(self._exec_argv(self._shell, "-c", script), spool)
                self._verify_envelope(spool)
                written, deleted, entries = self._apply_pulled(spool)
        except PullBackError as e:
            logger.warning("agent-sandbox: pull-back failed bytes=%d %.1fs: %s", self._pull_bytes,
                           time.monotonic() - t0, e)
            raise
        # The timestamp was captured BEFORE scanning, never after host receipt. If this acknowledgement
        # is lost, host data is already applied; a retry is safe (the same files come back).
        if entries[0]:
            self._commit_pulled()
        self._pull_pending = False
        took = time.monotonic() - t0
        if written or deleted or self._pull_bytes > 4 * _MiB:
            logger.info("agent-sandbox: pull-back ok bytes=%d entries=%d files=%d wrote=%d deleted=%d %.1fs",
                        self._pull_bytes, entries[0], entries[1], written, deleted, took)
        return (written, deleted)

    def _commit_pulled(self) -> None:
        """ACK: the files are on the host. Move the mark, clear the pushed record. Raises on failure (the
        same files then come back on the retry, harmless: they equal what was written)."""
        mark = _MARK_FILE
        try:
            self._exec_simple(f"[ ! -e {mark}.new ] || mv -f {mark}.new {mark}; : > {mark}.pushed", timeout=60)
        except Exception as e:
            raise PullBackError(f"pull-back applied but not acknowledged (retry is safe): {e}") from e

    # ---- bounded transfer ---------------------------------------------------------------------------
    def _pull_limit(self, key: str, default):
        v = (self.__dict__.get("_config") or {}).get(key)
        return default if v in (None, "") else type(default)(v)

    def _spool_dir(self) -> str:
        """Disk for the transfer: agent_sandbox_pull_spool_dir / AGENT_SANDBOX_PULL_SPOOL_DIR, else next to
        the first code dir (a task root is not synced itself), else the code dir. Never the tmpfs /tmp."""
        configured = self._pull_limit("agent_sandbox_pull_spool_dir", "") or PULL_SPOOL_DIR
        cands = [configured] if configured else []
        for d in self._code_dirs:
            if d and os.path.isdir(d):
                cands += [os.path.dirname(d.rstrip("/")) or "/", d]
        for c in cands:
            if c and os.path.isdir(c) and os.access(c, os.W_OK | os.X_OK):
                return c
        raise PullBackError(f"no writable spool dir for the pull-back (tried {cands[:3]})")

    @contextlib.contextmanager
    def _spool(self):
        # An unnamed file (O_TMPFILE where available): no name a file sync could pick up, gone with the fd.
        with tempfile.TemporaryFile(prefix=".agent-sbx-pull-", dir=self._spool_dir()) as f:
            yield f

    def _pull_budget(self, spool) -> int:
        limit = self._pull_limit("agent_sandbox_pull_max_bytes", PULL_MAX_BYTES)
        try:
            st = os.fstatvfs(spool.fileno())
            free = st.f_bavail * st.f_frsize
        except OSError:
            return limit
        # the spool and the files written from it are on disk at once; a small transfer always passes
        return min(limit, max(64 * _MiB, (free - _SPOOL_RESERVE) // 2))

    def _fetch_to_spool(self, argv: list[str], spool) -> int:
        """Copy the exec's stdout to ``spool`` in chunks. PullBackError (nothing applied) on a non-zero exit,
        a timeout (reads and process exit share one deadline) or more bytes than the budget."""
        timeout = self._pull_limit("agent_sandbox_pull_timeout", PULL_TIMEOUT)
        deadline = time.monotonic() + timeout
        budget = self._pull_budget(spool)
        with tempfile.TemporaryFile() as err:
            p = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=err)
            why: list[str] = []
            timer = threading.Timer(timeout, lambda: (why.append(f"timed out after {timeout}s"), p.kill()))
            timer.daemon = True
            timer.start()
            size = 0
            try:
                while True:
                    chunk = p.stdout.read(_CHUNK)
                    if not chunk:
                        break
                    size += len(chunk)
                    self._pull_bytes = size
                    if size > budget:
                        why.append(f"more than {budget} bytes (budget: AGENT_SANDBOX_PULL_MAX_BYTES="
                                   f"{self._pull_limit('agent_sandbox_pull_max_bytes', PULL_MAX_BYTES)}, free disk); "
                                   "the files stay in the sandbox")
                        p.kill()
                        break
                    spool.write(chunk)
            except OSError as e:  # e.g. the spool's disk is full
                why.append(f"spool write failed: {e}")
                p.kill()
            finally:
                p.stdout.close()
                try:
                    rc = p.wait(timeout=max(0.0, deadline - time.monotonic()))
                except subprocess.TimeoutExpired:
                    why.append(f"timed out after {timeout}s")
                    p.kill()
                    rc = p.wait()
                finally:
                    timer.cancel()
            if why:
                raise PullBackError("pull-back " + why[0])
            if rc != 0:
                err.seek(0)
                raise PullBackError(f"pull-back failed rc={rc}: {err.read(200).decode(errors='replace')}")
        spool.flush()
        spool.seek(0)
        return size

    @staticmethod
    def _verify_envelope(spool) -> None:
        """Exactly ``all``, ``changed.tar``, ``checksums`` (final), whose SHA-256 lines match the first two
        members: catches truncation (also record-aligned cuts) and bit corruption before any host write."""
        try:
            with tarfile.open(fileobj=spool, mode="r:") as outer:
                members = outer.getmembers()
                if [m.name for m in members] != ["all", "changed.tar", "checksums"] or not all(m.isfile() for m in members):
                    raise PullBackError("pull-back incomplete envelope")
                if members[2].size > 4096:
                    raise PullBackError("pull-back checksum manifest too large")
                lines = []
                for m in members[:2]:
                    h = hashlib.sha256()
                    with outer.extractfile(m) as f:
                        while chunk := f.read(_CHUNK):
                            h.update(chunk)
                    lines.append(f"{h.hexdigest()} *{m.name}\n")
                with outer.extractfile(members[2]) as f:
                    if f.read() != "".join(lines).encode("ascii"):
                        raise PullBackError("pull-back checksum mismatch")
        except (tarfile.TarError, EOFError, OSError, KeyError) as e:
            raise PullBackError(f"pull-back incomplete envelope: {e!r}") from None
        finally:
            spool.seek(0)

    def _apply_pulled(self, spool) -> tuple[int, int, tuple[int, int]]:
        """Stage and plan the entire transfer before publishing; ACK belongs to the caller.

        Returns (written, deleted, (entries, regular files in the transfer)). Only files published here are
        marked synced, never unrelated host-side edits made since the last push. Host type conflicts (a file
        where the sandbox has a directory or the reverse) fail closed: nothing is ACKed, the caller resolves.
        """
        staged: list[tuple[str, str]] = []
        created: list[str] = []
        entries = files = 0
        synced = self._file_sync.synced if self._file_sync is not None else {}
        roots = [d for d in self._code_dirs if os.path.isdir(d)]
        max_manifest = self._pull_limit("agent_sandbox_pull_max_manifest_bytes", PULL_MAX_MANIFEST_BYTES)
        max_members = self._pull_limit("agent_sandbox_pull_max_members", PULL_MAX_MEMBERS)
        max_files = self._pull_limit("agent_sandbox_pull_max_manifest_files", PULL_MAX_MANIFEST_FILES)

        def makedirs(path):
            missing = []
            cur = path
            while not os.path.lexists(cur):
                missing.append(cur)
                cur = os.path.dirname(cur)
            try:
                return _safe_makedirs(path, roots)
            finally:
                created.extend(p for p in reversed(missing) if os.path.isdir(p) and not os.path.islink(p))

        def cleanup():
            for tmp, _ in staged:
                with contextlib.suppress(OSError):
                    os.unlink(tmp)
            for path in sorted(created, key=lambda p: p.count("/"), reverse=True):
                with contextlib.suppress(OSError):
                    os.rmdir(path)

        try:
            with tarfile.open(fileobj=spool, mode="r:") as outer:
                all_m = outer.getmember("all")
                inner_m = outer.getmember("changed.tar")
                if all_m.size > max_manifest:
                    raise PullBackError(f"manifest exceeds AGENT_SANDBOX_PULL_MAX_MANIFEST_BYTES={max_manifest}")
                # Phase A: no target is replaced until every member has been read.
                if inner_m.size:
                    # An archive with no members is only end-of-archive blocks. Python 3.10's stream mode
                    # raises StreamError("seeking backwards") on it (fixed in 3.11), and a pull-back with
                    # deletions but no changed files sends exactly that.
                    with outer.extractfile(inner_m) as raw:
                        has_members = bool(raw.read(tarfile.BLOCKSIZE).strip(b"\0"))
                else:
                    has_members = False
                if has_members:
                    with outer.extractfile(inner_m) as raw, tarfile.open(fileobj=raw, mode="r|") as tar:
                        while (m := tar.next()) is not None:
                            tar.members.clear()  # stream mode otherwise retains every TarInfo
                            entries += 1
                            if entries > max_members:
                                raise PullBackError(f"member count exceeds AGENT_SANDBOX_PULL_MAX_MEMBERS={max_members}")
                            files += m.isfile()
                            target = "/" + m.name.lstrip("/")
                            if ".." in Path(target).parts or _git_protected(target, m.isdir()):
                                continue
                            if m.isdir() and any(target == d or target.startswith(d + "/") for d in roots):
                                makedirs(target)  # empty dirs matter (e.g. .git/refs/tags)
                                continue
                            if not m.isfile() or not any(target.startswith(d + "/") for d in roots):
                                continue
                            if not makedirs(os.path.dirname(target)) or os.path.islink(target):
                                logger.warning("agent-sandbox: refused pull-back through a symlink: %s", target)
                                continue  # never write outside the declared code dirs (symlinks included)
                            fd, tmp = tempfile.mkstemp(prefix=".agent-sbx-", dir=os.path.dirname(target))
                            staged.append((tmp, target))
                            with os.fdopen(fd, "wb") as dst, tar.extractfile(m) as src:
                                shutil.copyfileobj(src, dst, _CHUNK)
                            os.chmod(tmp, m.mode & 0o777)
                # Phase B: plan deletion without touching the host tree.
                candidates = {host for host, _ in self._code_files()
                              if host in synced and not _git_protected(host, os.path.isdir(host))}
                count = 0
                keep_prefixes = set()

                def manifest_path(path):
                    nonlocal count
                    if not path:
                        return
                    count += 1
                    if count > max_files:
                        raise PullBackError(f"manifest file count exceeds AGENT_SANDBOX_PULL_MAX_MANIFEST_FILES={max_files}")
                    decoded = path.decode(errors="surrogateescape")
                    if decoded.endswith("/"):
                        keep_prefixes.add(decoded)  # an unreadable directory: keep what is under it
                    else:
                        candidates.discard(decoded)

                with outer.extractfile(all_m) as manifest:
                    tail = b""
                    while chunk := manifest.read(_CHUNK):
                        paths = (tail + chunk).split(b"\0")
                        tail = paths.pop()
                        for path in paths:
                            manifest_path(path)
                    manifest_path(tail)
                for host in tuple(candidates) if keep_prefixes else ():
                    parent = host
                    while parent:
                        if parent.rstrip("/") + "/" in keep_prefixes:
                            candidates.discard(host)
                            break
                        above = os.path.dirname(parent)
                        if above == parent:
                            break
                        parent = above
        except NotADirectoryError as e:  # host type conflict: the caller resolves it, then pull() again
            cleanup()
            raise _conflict(e) from None
        except (tarfile.TarError, KeyError, EOFError, OSError, PullBackError) as e:
            cleanup()
            if isinstance(e, PullBackError):
                raise
            raise PullBackError(f"pull-back staging/planning failed: {e!r}") from None
        except BaseException:
            cleanup()
            raise

        # Phase C: a rename failure can leave published files, but must not delete anything.
        wrote: list[str] = []
        try:
            for tmp, target in staged:
                os.replace(tmp, target)
                wrote.append(target)
        except BaseException as e:
            self._mark_synced(wrote, synced)
            cleanup()
            if isinstance(e, Exception):
                error = _with_cause(PullBackError(f"pull-back publish failed after {len(wrote)} files: {e!r}"), e)
                error.applied = len(wrote)
                raise error from None
            raise
        deleted = 0
        gone = []
        for host in sorted(candidates):
            try:
                os.unlink(host)
            except FileNotFoundError:
                pass
            except OSError as e:  # a deletion failure is not ACKed: the next pull-back retries it
                self._mark_synced(wrote, synced)
                error = _with_cause(PullBackError(f"pull-back delete failed for {host}: {e!r}"), e)
                error.applied = len(wrote)
                raise error from None
            else:
                deleted += 1
                if len(gone) < 8:
                    gone.append(host)
            synced.pop(host, None)
        # A caller may resolve a file->directory conflict before retrying receipt: retire that old file
        # entry too, or the next push tries rm -f on the remote directory.
        for host in list(synced):
            if (os.path.isdir(host) and not os.path.islink(host)
                    and any(host.startswith(d + "/") for d in roots) and not _git_protected(host, True)):
                synced.pop(host, None)
        self._mark_synced(wrote, synced)
        if wrote or deleted:
            logger.info("agent-sandbox: pull-back wrote %d, deleted %d %s", len(wrote), deleted, gone)
        return (len(wrote), deleted, (entries, files))

    def _mark_synced(self, wrote: list[str], synced: dict) -> None:
        if self._file_sync is None:
            return
        for host in wrote:
            k = _mtime_key(host)
            if k is not None:
                synced[host] = k

    # A failed pull-back after a command is otherwise only logged (default mode): with
    # agent_sandbox_pull_note it is also said at the start of that command's output.
    _pull_note = threading.local()

    def _missing_code_dirs_note(self) -> str:
        dirs = [d for d in self._code_dirs if d and os.path.isdir(d)]
        if not dirs or self._pod is None:
            return ""
        try:
            script = 'for d in "$@"; do [ -d "$d" ] || printf "%s\\n" "$d"; done'
            out = subprocess.run(self._exec_argv(self._shell, "-c", script, "_", *dirs),
                                 capture_output=True, timeout=30).stdout.decode(errors="replace")
        except Exception:
            return ""
        missing = [x for x in out.splitlines() if x]
        return f" (code dirs missing in the sandbox: {missing})" if missing else ""

    # ---- environment: allowlist only, re-written when changed ----------------
    def _env_forwarded(self, k: str) -> bool:
        return ((k in self._env_forward or any(fnmatch.fnmatchcase(k, g) for g in self._env_forward_globs))
                and k not in self._env_skip and bool(_NAME_RE.match(k))
                and not any(fnmatch.fnmatchcase(k, g) for g in self._env_skip_globs))

    def _env_payload(self) -> str:
        names = sorted(k for k in os.environ if self._env_forwarded(k))
        # A name forwarded earlier in this session but not any more (removed from the host or
        # from the allowlist) is unset, so a value kept by an adapter's shell snapshot goes too.
        sent = getattr(self, "_env_sent", set())
        gone = sorted(sent - set(names))
        sent.update(names)
        self._env_sent = sent
        env = "".join(f"unset {k}\n" for k in gone)
        env += "".join(f"export {k}={shlex.quote(os.environ[k])}\n" for k in names)
        return env + self._shims()

    def _shims(self) -> str:
        """Shell functions that stop host-only tools from silently failing inside the sandbox."""
        msg = ("[agent-sandbox] '%s' is not available inside the code sandbox. Run it as a SEPARATE "
               "terminal call (cd, echo and piped grep/jq/head are fine); keep build/test/inspection commands "
               "in their own calls so they stay in the sandbox.")
        tops = sorted({h.split()[0] for h in self._host_cmds if h.split()[0] != "git"})
        out = [f"{t}() {{ printf '%s\\n' {shlex.quote(msg % t)} >&2; return 97; }}" for t in tops]
        gsub = sorted({h.split()[1] for h in self._host_cmds
                       if h.startswith("git ") and len(h.split()) == 2})  # "git remote update" etc. stay local-checked
        if gsub:
            case = "|".join(gsub)
            out.append("git() { case \"$1\" in " + case + ") printf '%s\\n' "
                       + shlex.quote(msg % "git <network>") + " >&2; return 97;; esac; command git \"$@\"; }")
        return "\n".join(out) + "\n"

    def _push_env(self, force: bool = False) -> None:
        payload = self._env_payload()
        digest = hash(payload)
        if not force and digest == self._env_digest:
            return
        self._exec_simple(f"umask 077; cat > {_ENV_FILE}.tmp && mv -f {_ENV_FILE}.tmp {_ENV_FILE}",
                          inp=payload.encode())
        self._env_digest = digest

    # ---- per-command hooks (adapters with their own shell flow call these) ------
    def pull(self) -> tuple[int, int]:
        """Receive pending code edits without rerunning a command or pushing host files.

        Returns (written, deleted). Always raises on failure, independent of strict_pull.
        """
        return self._pull_code()

    def before_command(self) -> None:
        """Push changed files and env; call right before running a command in the sandbox."""
        self._start()
        if getattr(self, "_pull_pending", False):
            # Never push a stale host copy over an unreceived remote edit.
            # Recovery failure blocks this command even in best-effort mode.
            self._pull_code()
        if self._file_sync is not None:
            # Only what changed (mtime, size) since the last sync: host commands and adapters that write the
            # host tree force a full sync themselves (execute() does after every host command).
            self._file_sync.sync(force=False)
        self._push_env()
        # Reserve receipt before handing control to a command/adapter. Output sinks,
        # timeouts and callbacks can raise before execute() reaches its normal pull.
        if getattr(self, "_code_dirs", ()) and not getattr(self, "_sync_none", False):
            self._pull_pending = True

    @staticmethod
    def env_prefix() -> str:
        """Shell line that loads the host env; put it in front of every sandbox command (after
        any session snapshot an adapter sources, so current values win)."""
        return f"[ -r {_ENV_FILE} ] && . {_ENV_FILE} >/dev/null 2>&1\n"

    def exec_argv(self, *argv: str, stdin: bool = False) -> list[str]:
        """kubectl (or docker) argv that runs ``argv`` in the sandbox container (claims a lazy sandbox)."""
        self._start()
        return self._exec_argv(*argv, stdin=stdin)

    def _default_run(self, command: str, cwd: str, timeout: int, stream=None) -> dict:
        self.before_command()
        script = f"{self.env_prefix()}cd {shlex.quote(cwd)} 2>/dev/null || cd /\n{command}"
        if stream is None:
            r = subprocess.run(self._exec_argv(self._shell, "-c", script), capture_output=True, timeout=timeout,
                               stdin=subprocess.DEVNULL)
            out = (r.stdout + r.stderr).decode(errors="replace")
            if self._drv.name in ("kubernetes", "pod"):
                out = _sibling("exec_output").strip_trailer(out, r.returncode)  # kubectl's own trailer
            return {"output": out, "returncode": r.returncode}
        p = subprocess.Popen(self._exec_argv(self._shell, "-c", script), stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True)
        failure: list[BaseException] = []

        def _copy():  # every byte, in order, into any blocking binary file-like object
            try:
                for chunk in iter(lambda: p.stdout.read1(65536), b""):
                    view = memoryview(chunk)
                    while view:
                        n = stream.write(view)
                        if not isinstance(n, int) or n <= 0:
                            raise OSError("agent-sandbox: stream accepted no bytes "
                                          "(stream= needs a blocking binary writer)")
                        view = view[n:]
                    if hasattr(stream, "flush"):
                        stream.flush()
            except BaseException as e:  # reported to the caller below
                failure.append(e)
                with contextlib.suppress(OSError, AttributeError):
                    os.killpg(p.pid, 9)  # stop the command rather than run it with nobody listening
        t = threading.Thread(target=_copy, daemon=True)
        t.start()
        def reap_group():
            # Even an exited group leader may have living children holding the output pipe.
            try:
                os.killpg(p.pid, 9)
            except (OSError, AttributeError):
                if p.poll() is None:
                    p.kill()
            p.wait(timeout=5)

        try:
            rc = p.wait(timeout=timeout)  # deadline holds while output keeps coming
            reap_group()
            t.join()  # normal slow writers still drain completely (not a writer deadline)
        except BaseException:  # timeout, KeyboardInterrupt, caller cancellation, drain failure
            with contextlib.suppress(Exception):
                reap_group()
            t.join(5)  # cannot interrupt arbitrary user write(); do not wait forever here
            if not t.is_alive():
                p.stdout.close()
            raise
        p.stdout.close()
        if failure:
            raise failure[0]
        return {"output": "", "returncode": rc}

    def _is_host_command(self, command: str, cwd: str = "") -> bool:
        """Run on the host only when the command is host-only tools plus read-only glue,
        confined to the synced code dirs.

        Conservative by design: any substitution, variable expansion (except ``$?``), subshell,
        background job, heredoc, file redirection (other than to /dev/null or fd duplication),
        multi-line script, working directory or local path outside the code dirs keeps the
        command in the sandbox, where the host-only tools are stubs that print a hint."""
        text = command.strip()
        if not text or "\n" in text or any(x in text for x in _UNSAFE_SNIPPETS):
            return False
        if "$" in text.replace("$?", "") or "~" in text:
            return False  # host env vars and home paths never reach a host command
        roots = [d for d in self._code_dirs if d]
        here = os.path.abspath(cwd or self.cwd or "/")
        if not roots or not os.path.isdir(here) or not _inside(here, roots) or os.path.realpath(here) != here:
            return False  # must be an existing, non-symlinked dir inside the code dirs
        try:
            lex = shlex.shlex(text, posix=True, punctuation_chars=True)
            lex.whitespace_split = True
            lex.commenters = ""
            toks = list(lex)
        except ValueError:
            return False
        try:  # same split without quote removal: tells which words bash sees quoted
            rlex = shlex.shlex(text, posix=False, punctuation_chars=True)
            rlex.whitespace_split = True
            rlex.commenters = ""
            raw = list(rlex)
        except ValueError:
            return False
        if len(raw) != len(toks):
            return False
        for t, r in zip(toks, raw):  # unquoted glob/brace characters would be expanded by bash
            unquoted = not (len(r) >= 2 and r[0] == r[-1] and r[0] in "'\"")
            if unquoted and any(c in t.replace("$?", "") for c in "*?[]{}"):
                return False
        segs, cur, i, piped, pipes, seps = [], [], 0, False, [], []
        while i < len(toks):
            t = toks[i]
            if t in _SEPARATORS:
                segs.append(cur)
                pipes.append(piped)
                seps.append(t)
                piped = t == "|"
                cur = []
            elif t in (">", ">>", "&>"):
                if i + 1 >= len(toks) or toks[i + 1] != "/dev/null":
                    return False
                if cur and cur[-1].isdigit():
                    cur.pop()
                i += 1
            elif t == ">&":
                if not (cur and cur[-1].isdigit() and i + 1 < len(toks) and toks[i + 1].isdigit()):
                    return False
                cur.pop()
                i += 1
            elif t and set(t) <= set("();<>|&"):
                return False  # (, ), &, <, |&, ...
            else:
                cur.append(t)
            i += 1
        segs.append(cur)
        pipes.append(piped)
        seps.append(None)
        has_host = False

        def _confined(arg: str) -> bool:
            """Local paths (absolute, relative or file://) must stay inside the code dirs;
            remote URLs, scp-style host:path and plain words (refs, remotes) are fine."""
            if arg.startswith("-"):
                if "=" not in arg:
                    return True
                arg = arg.split("=", 1)[1]
            if arg.startswith("file:"):
                arg = arg[5:].lstrip("/") and "/" + arg[5:].lstrip("/")
            elif _REMOTE_URL_RE.match(arg) or _SCP_LIKE_RE.match(arg):
                return True
            if not arg:
                return True
            # realpath: a symlink in the tree (e.g. checked out by a host-side git pull) must not
            # lead a host command out of the code dirs
            full = os.path.realpath(os.path.join(here, arg))
            return _inside(full, roots)

        for seg_no, (words, piped) in enumerate(zip(segs, pipes)):
            assigns = 0
            while assigns < len(words) and _ASSIGN_RE.match(words[assigns]):
                assigns += 1
            if any(not _SAFE_ASSIGN_RE.match(w) for w in words[:assigns]):
                return False
            words = words[assigns:]
            if not words:
                continue
            if words[0] == "cd":
                # Only a leading "cd <dir> && ...": one plain argument, an existing directory with no
                # symlink on the way (bash's logical path == the real path), and && so that a
                # failed cd stops the command instead of running it from the old directory.
                if (seg_no != 0 or len(words) != 2 or words[1].startswith("-") or seps[0] != "&&"):
                    return False
                logical = os.path.normpath(os.path.join(here, words[1]))
                if not os.path.isdir(logical) or os.path.realpath(logical) != logical \
                        or not _inside(logical, roots):
                    return False
                here = logical
                continue
            if words[0] in _GLUE:
                if not _glue_ok(words, piped):
                    return False
                continue
            match = next((h.split() for h in self._host_cmds if words[:len(h.split())] == h.split()), None)
            # git takes local paths (clone target, file remotes): keep them inside the code dirs.
            # Other listed CLIs get their arguments verbatim; listing one is trusting it.
            if match is not None and match[0] == "git" and not all(_confined(a) for a in words[len(match):]):
                return False
            if match is not None:
                if words[0] == "git" and len(words) > 1:
                    bad = _GIT_UNSAFE_ARGS.get(words[1], ())
                    if any(a == u or a.startswith(u + "=") or (len(u) == 2 and a.startswith(u))
                           for a in words[2:] for u in bad):
                        return False  # e.g. --upload-pack=<cmd>, clone -c core.sshCommand=<cmd>
                if any(a.startswith(("ext::", "fd::")) for a in words[len(match):]):
                    return False  # git remote helpers that spawn commands
                has_host = True
            else:
                return False
        return has_host

    def _push_gitconfig(self) -> None:
        """Replace the sandbox ~/.gitconfig with the allowlisted part of the host's (identity and
        everyday settings, see _GIT_SAFE_KEYS). Always replaced, so a reused claim keeps nothing
        from an earlier session."""
        src = os.path.expanduser("~/.gitconfig")
        try:
            pairs = _sanitized_gitconfig(src, repo=False) if os.path.isfile(src) else []
        except Exception as e:  # fail closed: the sandbox copy is still cleared below
            logger.warning("agent-sandbox: host gitconfig not read, sandbox gets none: %s", e)
            pairs = []
        lines = [f"git config --global --add {shlex.quote(k)} {shlex.quote(v)}" for k, v in pairs]
        self._exec_simple("; ".join(["rm -f ~/.gitconfig"] + lines))

    def _reset_remote_dirs(self, dirs: list[str]) -> None:
        """host is the source of truth when a code dir is adopted: drop whatever a reused
        sandbox still holds there (stale files older than the mark would never flow back)."""
        if getattr(self, "_sync_none", False):
            return  # the dirs are host mounts: a reset would delete the host tree
        dirs = [d for d in dirs if os.path.isdir(d)]
        if dirs:
            q = " ".join(shlex.quote(d) for d in dirs)
            self._exec_simple(f"rm -rf {q} && mkdir -p {q}")

    def _ensure_code_dirs(self, cwd: str) -> None:
        """Task runners (ACP) may create the env at /workspaces and pass the task dir per command:
        adopt that task's workdir as a code dir the first time it is seen. A task root
        ``/workspaces/<ws>/<task>`` stands for its ``workdir`` and is never adopted itself."""
        cwd = task_dir_of(cwd)
        if not self._auto_code_dirs or not cwd or is_task_root(cwd):
            return
        new = [d for d in task_dirs(cwd, self._task_files) if d not in self._code_dirs]
        if not new:
            return
        if not self.started:
            self._code_dirs.extend(new)  # adopted by the start-up push
            return
        if self._pull_pending:
            self._pull_code()  # adoption must not reset the mark past an unreceived delta
        self._code_dirs.extend(new)
        self._drv.prepare(self._prepare_paths(new))
        self._reset_remote_dirs(new)
        if not getattr(self, "_sync_none", False):
            self._exec_simple(f"touch {_MARK_FILE}")
        if self._file_sync is None:
            self._file_sync = self._make_file_sync()
        logger.info("agent-sandbox: code dirs now %s", self._code_dirs)

    def execute(self, command: str, cwd: str = "", *, timeout: int | None = None,
                run_in_sandbox=None, stream=None) -> dict:
        """Run ``command``: on the host when it is a confined host command, else in the sandbox
        (via ``run_in_sandbox(command, cwd, timeout)`` when an adapter has its own shell flow).
        Returns {"output", "returncode"}; with ``stream`` (a file object) output goes there.
        With agent_sandbox_strict_pull, failed post-command receipt raises RuntimeError;
        the command may already have run. Use pull() to retry receipt, not the command.
        """
        self._pull_note.text = ""
        result = self._execute(command, cwd, timeout=timeout, run_in_sandbox=run_in_sandbox, stream=stream)
        note = getattr(self._pull_note, "text", "")
        if (note and getattr(self, "_pull_note_on", False) and isinstance(result, dict)
                and isinstance(result.get("output"), str)):
            result["output"] = note + result["output"]
        return result

    def _execute(self, command: str, cwd: str = "", *, timeout: int | None = None,
                 run_in_sandbox=None, stream=None) -> dict:
        if not self.started:
            self._ensure_code_dirs(cwd or self.cwd)
            for m in _TASK_PATH_RE.finditer(command):
                self._ensure_code_dirs(m.group(0))
            if not self._is_host_command(command, cwd or self.cwd):
                self._start()
        if self.started:
            # A burst of short commands each ends before the keepalive's first tick: renew up front too.
            self._renew_ttl()
            if getattr(self, "_suspended", False):
                self.resume()  # suspend() promises that the next command brings the sandbox back
        if self._pull_pending:
            self._pull_code()
        self._ensure_code_dirs(cwd or self.cwd)
        for m in _TASK_PATH_RE.finditer(command):  # absolute task paths used by file tools
            self._ensure_code_dirs(m.group(0))
        done = threading.Event()

        def _keepalive():  # long commands must not outlive the claim's cluster-side expiry
            while not done.wait(60):
                self._renew_ttl()
        threading.Thread(target=_keepalive, daemon=True).start()
        try:
            if self._is_host_command(command, cwd or self.cwd):
                self._pull_code()
                run_cwd = cwd or self.cwd
                p = subprocess.run(["bash", "-c", command], cwd=run_cwd,
                                   capture_output=True, text=True, timeout=timeout or self.timeout,
                                   stdin=subprocess.DEVNULL, env=_host_git_env())
                if self._file_sync is not None:  # e.g. git pull changed the tree on the host
                    self._file_sync.sync(force=True)
                if stream is not None:
                    stream.write((p.stdout + p.stderr).encode())  # binary stream, like the sandbox path
                    return self._with_checkpoint({"output": "", "returncode": p.returncode})
                return self._with_checkpoint({"output": p.stdout + p.stderr, "returncode": p.returncode})
            try:
                if run_in_sandbox is not None:
                    result = run_in_sandbox(command, cwd or self.cwd, timeout or self.timeout)
                else:
                    result = self._default_run(command, cwd or self.cwd, timeout or self.timeout, stream)
            except BaseException:
                # Also cover callbacks that don't use before_command(). Preserve the
                # original command error; the next command must receive, not rerun it.
                if self._code_dirs and not getattr(self, "_sync_none", False):
                    self._pull_pending = True
                raise
        finally:
            done.set()
        try:
            self._pull_code()
        except Exception as e:
            if self._strict_pull:
                raise RuntimeError("agent-sandbox: code pull-back failed; command may have completed; "
                                   "retry pull-back before rerunning side effects") from e
            logger.warning("agent-sandbox: code pull-back failed: %s", e)
            return result  # no checkpoint of a tree that missed the command's edits
        return self._with_checkpoint(result)

    # ---- opt-in git checkpoints (see checkpoint.py / docs/checkpoint.md) -----
    def _with_checkpoint(self, result: dict) -> dict:
        """With agent_sandbox_checkpoint, add "checkpoint": SHA of the host tree after the
        command (None when it could not be recorded). Without it, ``result`` is unchanged."""
        if not getattr(self, "_checkpoint", False) or not isinstance(result, dict):
            return result
        _ckpt = _checkpoint_module()
        sha = None
        try:
            repo = _ckpt.find_repo(self._code_dirs)
            if repo is None:
                logger.warning("agent-sandbox: checkpoint skipped: no code dir is inside a git work tree")
            else:
                sha = _ckpt.create_checkpoint(repo, self._task_label, skip_dirs=_CODE_SKIP_DIRS)["sha"]
        except Exception as e:  # the command already ran; report, never mask its result
            logger.warning("agent-sandbox: checkpoint failed: %s", e)
        result["checkpoint"] = sha
        return result

    def checkpoints(self) -> list[dict]:
        """This session's checkpoints, oldest first: [{"seq", "sha", "ref", "parent"}]."""
        _ckpt = _checkpoint_module()
        repo = _ckpt.find_repo(self._code_dirs)
        return _ckpt.list_checkpoints(repo, self._task_label) if repo else []

    def fork(self, checkpoint: str, cwd: str, *, session: str, config: dict | None = None,
             **kwargs) -> "Sandbox":
        """Check ``checkpoint`` out as a new detached worktree at ``cwd`` (``git worktree add
        --detach``) and start a new Sandbox there for ``session``. Its code dir is ``cwd``; other
        settings are this sandbox's config updated with ``config``. Files only: effects outside
        the work tree (API calls, databases, pushes) are not undone."""
        _ckpt = _checkpoint_module()
        repo = _ckpt.find_repo(self._code_dirs)
        if repo is None:
            raise RuntimeError("agent-sandbox fork: no code dir is inside a git work tree")
        dest = _ckpt.fork_worktree(repo, checkpoint, cwd)
        cfg = dict(self._config, **(config or {}))
        cfg["agent_sandbox_code_dirs"] = [dest]
        kwargs.setdefault("app", self._app)
        kwargs.setdefault("timeout", self.timeout)
        return Sandbox(cwd=dest, session=session, config=cfg, **kwargs)

    def release_verified(self, *, timeout: float = 30, poll_interval: float = 0.2) -> Allocation:
        """Delete this exact allocation and verify claim, Sandbox and Pod absence.

        Destructive: no artifact pull. Stop execute/acquire/renew owners first. Unlike close(),
        this ignores persistence and needs get permission on Sandbox CRs. Raises ReleaseError
        with the latest retry target on ANY unverified outcome; never clears that target.
        """
        import math
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be finite and positive")
        end = time.monotonic() + timeout
        if not self._lock.acquire(timeout=timeout):
            if self._allocation is None:
                raise ValueError("no allocation observed")
            raise ReleaseError("agent-sandbox: release lock deadline exceeded", self._allocation)
        try:
            if self._allocation is None:
                raise ValueError("no allocation observed")
            left = end - time.monotonic()
            if left <= 0:
                raise ReleaseError("agent-sandbox: release deadline exceeded", self._allocation)
            try:
                target = type(self).release_allocation(
                    self._allocation,
                    config=self._drv.release_config(),
                    timeout=left, poll_interval=poll_interval,
                    on_allocation=self._observe_allocation)
            except ReleaseError as error:
                self._allocation = error.allocation
                raise
            self._claim = self._pod = None
            self._disarm_watchdog()
            return target
        finally:
            self._lock.release()

    @classmethod
    def release_allocation(cls, allocation: Allocation, *, config: dict | None = None,
                           timeout: float = 30, poll_interval: float = 0.2,
                           on_allocation=None) -> Allocation:
        """Recover/verify an observed target without constructing or claiming a sandbox.

        timeout is one shared monotonic budget for inventory, delete and all read-backs.
        Callbacks run synchronously outside the subprocess timeout guarantee; persist the
        inventoried snapshot before delete. Incomplete inventory fails closed (use a reaper).
        """
        import math
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be finite and positive")
        if not math.isfinite(poll_interval) or poll_interval <= 0:
            raise ValueError("poll_interval must be finite and positive")
        if allocation.driver == "docker":
            return _DockerDriver.release_allocation(allocation, config=config or {}, timeout=timeout,
                                                    poll_interval=poll_interval, on_allocation=on_allocation)
        if allocation.driver == "pod":
            from .pod_driver import PodDriver
            return PodDriver.release_allocation(cls, allocation, config=config, timeout=timeout,
                                                poll_interval=poll_interval, on_allocation=on_allocation)
        if allocation.driver != "kubernetes":
            raise ValueError(f"unknown sandbox driver {allocation.driver!r}")
        return _KubernetesDriver.release_allocation(cls, allocation, config=config, timeout=timeout,
                                                    poll_interval=poll_interval, on_allocation=on_allocation)

    @classmethod
    def release(cls, session: str, *, config: dict | None = None) -> int:
        """Delete every claim kept for ``session`` (persistent mode) without claiming a new one.
        Returns how many delete requests were accepted, not confirmed reclamations."""
        cc = config or {}
        label = _session_label(session)
        if _driver_name(cc) == "docker":
            return _DockerDriver.release_session(cc, label)
        if _driver_name(cc) == "pod":
            from .pod_driver import PodDriver
            return PodDriver.release_session(cls, cc, label)
        return _KubernetesDriver.release_session(cls, cc, label)

    def _retain_after_failed_pull(self, e: Exception) -> None:
        """Opt-in (agent_sandbox_pull_retain_ttl > 0): keep the sandbox whose final pull-back failed instead
        of deleting the only copy of its files, extend the claim's expiry and raise with what to do."""
        claim = self._claim
        until = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + self._pull_retain_ttl))
        patch_note = ""
        if self._drv.name == "kubernetes":
            try:
                r = self._run_k("patch", "sandboxclaim", claim, "--type", "merge", "-p",
                                json.dumps({"spec": {"lifecycle": {"shutdownPolicy": "Delete",
                                                                  "shutdownTime": until}}}), timeout=20)
                if r.returncode:
                    raise RuntimeError(r.stderr.strip()[:300])
            except Exception as patch_error:
                patch_note = (f"; retention TTL patch failed: {patch_error}; "
                              "the old idle-TTL shutdownTime still applies")
        else:
            patch_note = "; this driver has no extendable expiry: its own deadline/backstop still applies"
        msg = (f"agent-sandbox: final pull-back failed, claim retained claim={claim} "
               f"namespace={self._ns} pod={self._pod} until={until} reason={e}{patch_note}; "
               f"files not copied back are listed in {_STATE_DIR}/changed in that sandbox; "
               "raise AGENT_SANDBOX_PULL_MAX_BYTES (or free disk) and close again, or copy them "
               f"out with kubectl exec/cp before {until}")
        logger.warning("agent-sandbox: action=pull_retained claim=%s until=%s", claim, until)
        logger.warning("%s", msg)
        error = PullBackError(msg)
        error.applied = getattr(e, "applied", 0)
        raise error from None

    def close(self, *, force_remove: bool = False):
        """Final pull-back, then delete the claim (kept when persistent unless ``force_remove``)."""
        with self._lock:
            if self._claim is None:
                return
            remove = force_remove or not self._persistent
            try:
                self._pull_code()
            except Exception as e:
                if self._strict_pull:
                    raise  # keep the claim available for a retry, subject to its idle TTL
                if remove and getattr(self, "_pull_retain_ttl", 0) > 0:
                    self._retain_after_failed_pull(e)  # raises; the claim stays for a retry or a manual copy
                logger.warning("agent-sandbox: final pull-back failed: %s", e)
            if remove:
                self._drv.remove()
                self._disarm_watchdog()
            self._claim = None


# ---- drivers ---------------------------------------------------------------------------------
# A driver owns only claim / exec argv / renew / remove / verified release. Everything above it
# (host-command routing, env allowlist, two-way code sync, .git allowlist, strict-pull receipt)
# is the same Sandbox code for every driver.

def _session_label(session) -> str:
    return "".join(ch if ch.isalnum() else "-" for ch in str(session).lower())[:50].strip("-") or "default"


def _driver_name(cc: dict) -> str:
    name = str(_cfg(cc, "agent_sandbox_driver", "AGENT_SANDBOX_DRIVER", "kubernetes")).strip().lower()
    if name not in ("kubernetes", "docker", "pod"):
        raise ValueError(f"agent-sandbox: unknown sandbox driver {name!r} (kubernetes, pod or docker)")
    return name


def _make_driver(sb: "Sandbox", cc: dict, spec=None):
    name = _driver_name(cc)
    if name == "pod":
        from .pod_driver import PodDriver
        return PodDriver(sb, cc, spec)
    if spec is not None:
        raise ValueError(f"agent-sandbox: spec= needs driver='pod' (the {name} driver takes its "
                         "sandbox shape from its pool/template or docker config)")
    return _DockerDriver(sb, cc) if name == "docker" else _KubernetesDriver(sb)


def _bare_kubectl(cls, cc: dict | None, namespace: str):
    """A Sandbox shell with only the kubectl plumbing set (recovery paths that must not claim)."""
    sb = cls.__new__(cls)
    cc = cc or {}
    sb._kubectl = str(_cfg(cc, "agent_sandbox_kubectl", "AGENT_SANDBOX_KUBECTL", "kubectl"))
    sb._kubeconfig = str(_cfg(cc, "agent_sandbox_kubeconfig", "AGENT_SANDBOX_KUBECONFIG",
                              str(Path.home() / ".kube" / "agent-sandbox.yaml")))
    sb._ns = namespace
    return sb


class _KubernetesDriver:
    """kubernetes-sigs/agent-sandbox: SandboxClaim from a warm pool, ``kubectl exec``. The
    kubectl plumbing (``Sandbox._k``/``_run_k``) and the claim manifest stay as they were."""
    name = "kubernetes"

    def __init__(self, sb: "Sandbox"):
        self.sb = sb

    def exec_argv(self, *argv: str, stdin: bool = False) -> list[str]:
        sb = self.sb
        return sb._k("exec", *(["-i"] if stdin else []), sb._pod, "-c", sb._container, "--", *argv)

    def prepare(self, dirs: list[str]) -> None:
        """The pool template provides writable workspaces; nothing to do."""

    def renew(self) -> None:
        """Push shutdownTime forward while the session is active (at most once a minute)."""
        sb = self.sb
        if sb._idle_ttl <= 0 or sb._claim is None or time.monotonic() - sb._ttl_renewed < 55:
            return
        sb._ttl_renewed = time.monotonic()
        patch = json.dumps({"spec": {"lifecycle": sb._lifecycle()}})
        try:
            r = sb._run_k("patch", "sandboxclaim", sb._claim, "--type", "merge", "-p", patch, timeout=20)
            if r.returncode != 0:
                logger.warning("agent-sandbox: ttl renew failed: %s", r.stderr.strip()[:200])
        except Exception as e:
            logger.warning("agent-sandbox: ttl renew failed: %s", e)

    def acquire(self) -> None:
        sb = self.sb
        name = sb._find_existing_claim() if sb._persistent else None
        created = name is None
        if name is None:
            name = f"{sb._app[:20]}-{sb._task_label[:30]}-{uuid.uuid4().hex[:6]}"
            manifest = {
                "apiVersion": _CLAIM_API, "kind": "SandboxClaim",
                "metadata": {"name": name, "labels": {"agent-sandbox/session": sb._task_label, "agent-sandbox/app": sb._app[:63]}},
                "spec": {"warmPoolRef": {"name": sb._pool}, "lifecycle": sb._lifecycle()},
            }
            sb._observe_allocation(Allocation(sb._ns, name))  # before ambiguous apply outcome
            r = sb._run_k("apply", "-f", "-", inp=json.dumps(manifest))
            if r.returncode != 0:
                raise RuntimeError(f"agent-sandbox: claim create failed: {r.stderr.strip()[:300]}")
        if sb._allocation is None:
            sb._observe_allocation(Allocation(sb._ns, name))
        t0 = time.monotonic()
        while time.monotonic() - t0 < sb._claim_timeout:
            r = sb._run_k("get", "sandboxclaim", name, "-o", "json")
            obj = json.loads(r.stdout or "{}") if r.returncode == 0 else {}
            st = obj.get("status", {})
            sb._observe_allocation(sb._allocation._replace(
                claim_uid=obj.get("metadata", {}).get("uid", sb._allocation.claim_uid),
                sandbox=st.get("sandbox", {}).get("name", sb._allocation.sandbox)))
            if any(c.get("type") == "Ready" and c.get("status") == "True" for c in st.get("conditions", [])):
                sb._claim, sb._pod = name, st["sandbox"]["name"]
                sb._ttl_renewed = time.monotonic()
                logger.info("agent-sandbox: claim %s -> pod %s in %.2fs", name, sb._pod, time.monotonic() - t0)
                return
            time.sleep(0.25)
        if created:  # don't leave a pending claim queued behind a failed session start
            sb._run_k("delete", "sandboxclaim", name, "--wait=false")
        raise RuntimeError(f"agent-sandbox: claim {name} not Ready within {sb._claim_timeout}s")

    def remove(self) -> None:
        sb = self.sb
        r = sb._run_k("delete", "sandboxclaim", sb._claim, "--wait=false")
        logger.info("agent-sandbox: deleted claim %s rc=%s", sb._claim, r.returncode)

    def release_config(self) -> dict:
        return {"agent_sandbox_kubectl": self.sb._kubectl, "agent_sandbox_kubeconfig": self.sb._kubeconfig}

    def resize(self, memory, limit_memory, cpu) -> bool:
        from .pod_driver import resize_pod
        return resize_pod(self.sb, self.sb._container, memory, limit_memory, cpu)

    def watchdog_argv(self, allocation) -> list[str]:
        return self.sb._k("delete", "sandboxclaim", allocation.claim, "--ignore-not-found=true", "--wait=false")

    @staticmethod
    def release_allocation(cls, allocation, *, config, timeout, poll_interval, on_allocation):
        if not allocation.namespace or not allocation.claim:
            raise ValueError("allocation needs namespace and claim")
        sb = cls.__new__(cls)
        cc = config or {}
        sb._kubectl = str(_cfg(cc, "agent_sandbox_kubectl", "AGENT_SANDBOX_KUBECTL", "kubectl"))
        sb._kubeconfig = str(_cfg(cc, "agent_sandbox_kubeconfig", "AGENT_SANDBOX_KUBECONFIG",
                                  str(Path.home() / ".kube" / "agent-sandbox.yaml")))
        sb._ns = allocation.namespace  # never use a different configured namespace
        target = allocation
        end = time.monotonic() + timeout

        def remaining():
            left = end - time.monotonic()
            if left <= 0:
                raise TimeoutError("verified release deadline exceeded")
            return left

        def observe(**fields):
            nonlocal target
            updated = target._replace(**fields)
            if updated != target:
                target = updated
                if on_allocation is not None:
                    on_allocation(target)

        def run(*args, **kwargs):
            result = sb._run_k(*args, timeout=remaining(), **kwargs)
            remaining()
            if result.returncode:
                raise RuntimeError(f"kubectl {args[0]} failed: {result.stderr.strip()[:300]}")
            return result

        def get(kind, name, uid=""):
            result = run("get", kind, name, "--ignore-not-found", "-o", "json")
            if not result.stdout.strip():
                return None
            obj = json.loads(result.stdout)
            meta = obj.get("metadata", {})
            if (meta.get("name") != name or meta.get("namespace") != target.namespace
                    or not meta.get("uid")):
                raise RuntimeError(f"invalid identity for {kind}/{name}")
            if uid and meta["uid"] != uid:
                raise RuntimeError(f"UID changed for {kind}/{name}; refusing name reuse")
            return obj

        try:
            claim = get("sandboxclaims.extensions.agents.x-k8s.io", target.claim, target.claim_uid)
            if claim is not None:
                observe(claim_uid=claim["metadata"]["uid"])
                bound = claim.get("status", {}).get("sandbox", {}).get("name", "")
                if target.sandbox and bound != target.sandbox:
                    raise RuntimeError("claim binding changed or disappeared")
                if bound:
                    observe(sandbox=bound)
            if not target.claim_uid or not target.sandbox:
                raise RuntimeError("claim identity/binding unknown; reaper inventory required")
            if not target.inventoried:
                sandbox = get("sandboxes.agents.x-k8s.io", target.sandbox, target.sandbox_uid)
                if sandbox is None:
                    raise RuntimeError("Sandbox absent before inventory; Pod identity unknown")
                pod = sandbox["metadata"].get("annotations", {}).get(
                    "agents.x-k8s.io/pod-name", target.sandbox)
                if target.pod and target.pod != pod:
                    raise RuntimeError("Sandbox Pod binding changed")
                observe(sandbox_uid=sandbox["metadata"]["uid"], pod=pod)
                pod_obj = get("pods", target.pod, target.pod_uid)
                if pod_obj is None:
                    raise RuntimeError("Pod absent before inventory; retry or use reaper")
                observe(pod_uid=pod_obj["metadata"]["uid"], inventoried=True)
            if not all((target.sandbox_uid, target.pod, target.pod_uid)):
                raise RuntimeError("incomplete inventory")
            # Observation (including inventoried=True) is not a persistence receipt.
            # Reconfirm the complete target on every attempt, even an unchanged retry.
            if on_allocation is not None:
                on_allocation(target)
            # Read all targets before delete, including on recovery of an inventoried ledger.
            get("sandboxes.agents.x-k8s.io", target.sandbox, target.sandbox_uid)
            get("pods", target.pod, target.pod_uid)
            if claim is not None:
                path = (f"/apis/{_CLAIM_API}/namespaces/{quote(target.namespace, safe='')}/"
                        f"sandboxclaims/{quote(target.claim, safe='')}")
                preconditions = {"uid": target.claim_uid}
                if claim["metadata"].get("resourceVersion"):
                    preconditions["resourceVersion"] = claim["metadata"]["resourceVersion"]
                options = {"apiVersion": "v1", "kind": "DeleteOptions",
                           "propagationPolicy": "Foreground", "preconditions": preconditions}
                run("delete", "--raw=" + path, "-f", "-", inp=json.dumps(options))
            while True:
                present = []
                for kind, name, uid in (
                    ("sandboxclaims.extensions.agents.x-k8s.io", target.claim, target.claim_uid),
                    ("sandboxes.agents.x-k8s.io", target.sandbox, target.sandbox_uid),
                    ("pods", target.pod, target.pod_uid),
                ):
                    if get(kind, name, uid) is not None:
                        present.append(f"{kind}/{name}")
                if not present:
                    return target
                time.sleep(min(poll_interval, remaining()))
        except BaseException as error:
            if not isinstance(error, Exception):
                setattr(error, "allocation", target)
                raise  # do not replace caller cancellation/KeyboardInterrupt
            raise ReleaseError(f"agent-sandbox: release not verified: {error}", target) from error

    @staticmethod
    def release_session(cls, cc: dict, label: str) -> int:
        sb = cls.__new__(cls)
        sb._kubectl = str(_cfg(cc, "agent_sandbox_kubectl", "AGENT_SANDBOX_KUBECTL", "kubectl"))
        sb._kubeconfig = str(_cfg(cc, "agent_sandbox_kubeconfig", "AGENT_SANDBOX_KUBECONFIG",
                                  str(Path.home() / ".kube" / "agent-sandbox.yaml")))
        sb._ns = str(_cfg(cc, "agent_sandbox_namespace", "AGENT_SANDBOX_NAMESPACE", "sbx"))
        r = sb._run_k("get", "sandboxclaims", "-l", f"agent-sandbox/session={label}", "-o", "json")
        if r.returncode != 0:
            raise RuntimeError(f"agent-sandbox: list claims failed: {r.stderr.strip()[:300]}")
        names = [i["metadata"]["name"] for i in json.loads(r.stdout or "{}").get("items", [])]
        failed = []
        for n in names:
            d = sb._run_k("delete", "sandboxclaim", n, "--wait=false", "--ignore-not-found")
            if d.returncode != 0:
                failed.append(f"{n}: {d.stderr.strip()[:200]}")
        if failed:
            raise RuntimeError("agent-sandbox: release failed for " + "; ".join(failed))
        return len(names)


def _docker_name(text: str) -> str:
    return re.sub(r"[^a-z0-9_.-]+", "-", text.lower()).strip("-.") or "x"


class _DockerDriver:
    """Local Docker for development and CI: ``docker run -d`` one container per session,
    ``docker exec``, ``docker rm -f``. The default runtime (runc) shares the host kernel and is
    NOT a security boundary; production stays on kubernetes + gVisor.

    No warm pool and no cluster reaper. Backstop for a dead host process: the container's main
    process exits once the session has been idle for ``idle_ttl`` and ``--rm`` deletes it."""
    name = "docker"
    _ALIVE = "/tmp/.agent-sbx-alive"

    def __init__(self, sb: "Sandbox", cc: dict):
        self.sb = sb
        self.bin = str(_cfg(cc, "agent_sandbox_docker", "AGENT_SANDBOX_DOCKER", "docker"))
        self.image = str(_cfg(cc, "agent_sandbox_docker_image", "AGENT_SANDBOX_DOCKER_IMAGE", ""))
        if not self.image:
            raise ValueError("agent-sandbox: docker driver needs an image (AGENT_SANDBOX_DOCKER_IMAGE)")
        self.runtime = str(_cfg(cc, "agent_sandbox_docker_runtime", "AGENT_SANDBOX_DOCKER_RUNTIME", ""))
        self.memory = str(_cfg(cc, "agent_sandbox_docker_memory", "AGENT_SANDBOX_DOCKER_MEMORY", "4g"))
        self.cpus = str(_cfg(cc, "agent_sandbox_docker_cpus", "AGENT_SANDBOX_DOCKER_CPUS", "2"))
        self.pids = str(_cfg(cc, "agent_sandbox_docker_pids_limit", "AGENT_SANDBOX_DOCKER_PIDS_LIMIT", "4096"))
        self.network = str(_cfg(cc, "agent_sandbox_docker_network", "AGENT_SANDBOX_DOCKER_NETWORK", ""))
        self.user = str(_cfg(cc, "agent_sandbox_docker_user", "AGENT_SANDBOX_DOCKER_USER", "1000:1000"))
        uid = self.user.split(":", 1)[0]
        if not uid or uid == "root" or (uid.isdigit() and int(uid) == 0):
            raise ValueError(f"agent-sandbox: docker driver runs commands as a non-root user, got {self.user!r}")
        self.home = ""  # set when the image has no home for the user (HOME would be /)

    def _run(self, *args: str, timeout: float = 60, inp: str | None = None) -> subprocess.CompletedProcess:
        return subprocess.run([self.bin, *args], input=inp, capture_output=True, text=True, timeout=timeout)

    def exec_argv(self, *argv: str, stdin: bool = False) -> list[str]:
        env = ["--env", f"HOME={self.home}"] if self.home else []
        return [self.bin, "exec", *(["-i"] if stdin else []), *env, self.sb._pod, *argv]

    def _main_cmd(self) -> list[str]:
        ttl = self.sb._idle_ttl
        if ttl <= 0:
            return ["sleep", "infinity"]
        minutes = max(1, -(-ttl // 60))
        a = self._ALIVE
        return ["sh", "-c", f"touch {a}; while [ -e {a} ] && [ -z \"$(find {a} -mmin +{minutes})\" ]; "
                            f"do sleep 20; done"]

    def _find_existing(self) -> str | None:
        r = self._run("ps", "--filter", f"label=agent-sandbox/session={self.sb._task_label}",
                      "--filter", "label=agent-sandbox/driver=docker", "--filter", "status=running",
                      "--format", "{{.Names}}")
        names = r.stdout.split() if r.returncode == 0 else []
        return names[0] if names else None

    def _inspect(self, ref: str, timeout: float = 30):
        """The container's inspect object, None when docker reports it absent; raises otherwise."""
        r = self._run("container", "inspect", ref, timeout=timeout)
        if r.returncode != 0:
            if "no such container" in r.stderr.lower() or "no such object" in r.stderr.lower():
                return None
            raise RuntimeError(f"docker inspect failed: {r.stderr.strip()[:300]}")
        objs = json.loads(r.stdout or "[]")
        return objs[0] if objs else None

    def acquire(self) -> None:
        sb = self.sb
        name = self._find_existing() if sb._persistent else None
        if name is None:
            name = _docker_name(f"{sb._app[:20]}-{sb._task_label[:30]}-{uuid.uuid4().hex[:6]}")
            sb._observe_allocation(Allocation("", name, driver="docker"))  # before ambiguous run outcome
            argv = ["run", "-d", "--rm", "--name", name,
                    "--label", f"agent-sandbox/session={sb._task_label}",
                    "--label", f"agent-sandbox/app={sb._app[:63]}", "--label", "agent-sandbox/driver=docker",
                    "--user", self.user, "--memory", self.memory, "--cpus", self.cpus,
                    "--pids-limit", self.pids, "--cap-drop", "ALL", "--security-opt", "no-new-privileges"]
            if self.runtime:
                argv += ["--runtime", self.runtime]
            if self.network:
                argv += ["--network", self.network]
            r = self._run(*argv, "--entrypoint", self._main_cmd()[0], self.image, *self._main_cmd()[1:],
                          timeout=sb._claim_timeout)
            if r.returncode != 0:
                with contextlib.suppress(Exception):  # a half-created container must not linger
                    self._run("rm", "-f", name, timeout=30)
                raise RuntimeError(f"agent-sandbox: docker run failed: {r.stderr.strip()[:300]}")
        obj = self._inspect(name)
        if obj is None or not obj.get("State", {}).get("Running"):
            raise RuntimeError(f"agent-sandbox: container {name} is not running")
        sb._observe_allocation(Allocation("", name, obj["Id"], name, obj["Id"], name, obj["Id"],
                                          True, driver="docker"))
        sb._claim, sb._pod = name, obj["Id"]
        logger.info("agent-sandbox: docker container %s (%s)", name, obj["Id"][:12])

    def prepare(self, dirs: list[str]) -> None:
        """As root, once: create the mirrored absolute paths (only what is missing is created and
        handed to the user) and a home when the image has none for the user."""
        script = ('U=$1; shift; for d in "$@"; do p=$d; new=; while [ ! -e "$p" ]; do new="$p $new"; '
                  'p=$(dirname "$p"); done; mkdir -p "$d"; [ -z "$new" ] || chown "$U" $new; done; '
                  'n=${U%%:*}; h=$(awk -F: -v u="$n" \'$1==u||$3==u{print $6; exit}\' /etc/passwd); '
                  'if [ -z "$h" ] || [ "$h" = / ]; then h=/home/agent; echo "$h"; fi; '
                  '[ -d "$h" ] || { mkdir -p "$h"; chown "$U" "$h"; }')
        r = subprocess.run([self.bin, "exec", "-u", "0", self.sb._pod, "sh", "-c", script, "prepare",
                            self.user, *dirs], capture_output=True, text=True, timeout=60)
        if r.returncode != 0:
            raise RuntimeError(f"agent-sandbox: docker prepare failed rc={r.returncode}: {r.stderr.strip()[:300]}")
        self.home = r.stdout.strip()

    def renew(self) -> None:
        sb = self.sb
        if sb._idle_ttl <= 0 or sb._pod is None or time.monotonic() - sb._ttl_renewed < 55:
            return
        sb._ttl_renewed = time.monotonic()
        try:
            r = subprocess.run(self.exec_argv("touch", self._ALIVE), capture_output=True, text=True, timeout=20)
            if r.returncode != 0:
                logger.warning("agent-sandbox: ttl renew failed: %s", r.stderr.strip()[:200])
        except Exception as e:
            logger.warning("agent-sandbox: ttl renew failed: %s", e)

    def remove(self) -> None:
        r = self._run("rm", "-f", self.sb._pod or self.sb._claim)
        logger.info("agent-sandbox: removed container %s rc=%s", self.sb._claim, r.returncode)

    def release_config(self) -> dict:
        return {"agent_sandbox_driver": "docker", "agent_sandbox_docker": self.bin}

    def resize(self, memory, limit_memory, cpu) -> bool:
        mem = limit_memory or memory
        args = (["--memory", mem, "--memory-swap", mem] if mem else []) + (["--cpus", cpu] if cpu else [])
        if not args or not self.sb._pod:
            return False
        r = self._run("update", *args, self.sb._pod, timeout=30)
        if r.returncode != 0:
            logger.warning("agent-sandbox: docker update refused: %s", r.stderr.strip()[:200])
        return r.returncode == 0

    def watchdog_argv(self, allocation) -> list[str]:
        return [self.bin, "rm", "-f", allocation.claim]

    @staticmethod
    def _bare(cc: dict) -> "_DockerDriver":
        d = _DockerDriver.__new__(_DockerDriver)
        d.bin = str(_cfg(cc, "agent_sandbox_docker", "AGENT_SANDBOX_DOCKER", "docker"))
        return d

    @staticmethod
    def release_allocation(allocation, *, config, timeout, poll_interval, on_allocation):
        """Remove this exact container and verify ``docker inspect`` reports it absent."""
        if not allocation.claim:
            raise ValueError("allocation needs claim")
        d = _DockerDriver._bare(config)
        target = allocation
        end = time.monotonic() + timeout

        def remaining():
            left = end - time.monotonic()
            if left <= 0:
                raise TimeoutError("verified release deadline exceeded")
            return left

        def get(ref):
            obj = d._inspect(ref, timeout=remaining())
            remaining()
            if obj is None:
                return None
            labels = (obj.get("Config") or {}).get("Labels") or {}
            if not obj.get("Id") or labels.get("agent-sandbox/driver", "docker") != "docker":
                raise RuntimeError(f"invalid identity for container {ref}")
            if target.claim_uid and obj["Id"] != target.claim_uid:
                raise RuntimeError(f"UID changed for container {ref}; refusing name reuse")
            return obj

        try:
            obj = get(target.claim_uid or target.claim)
            if obj is None and target.claim_uid:
                obj = get(target.claim)  # the id is gone; the name must not hide a live one
                if obj is not None:
                    raise RuntimeError("UID changed for container; refusing name reuse")
            if obj is None:
                return target  # never created, or already removed
            if not target.claim_uid:
                cid = obj["Id"]
                target = target._replace(claim_uid=cid, sandbox=target.claim, sandbox_uid=cid,
                                         pod=target.claim, pod_uid=cid, inventoried=True)
            if on_allocation is not None:
                on_allocation(target)  # persist the complete target before delete, every attempt
            r = d._run("rm", "-f", target.claim_uid, timeout=remaining())
            if r.returncode != 0:
                raise RuntimeError(f"docker rm failed: {r.stderr.strip()[:300]}")
            while get(target.claim_uid) is not None:
                time.sleep(min(poll_interval, remaining()))
            return target
        except BaseException as error:
            if not isinstance(error, Exception):
                setattr(error, "allocation", target)
                raise
            raise ReleaseError(f"agent-sandbox: release not verified: {error}", target) from error

    @staticmethod
    def release_session(cc: dict, label: str) -> int:
        d = _DockerDriver._bare(cc)
        r = d._run("ps", "-a", "--filter", f"label=agent-sandbox/session={label}",
                   "--filter", "label=agent-sandbox/driver=docker", "--format", "{{.Names}}")
        if r.returncode != 0:
            raise RuntimeError(f"agent-sandbox: list containers failed: {r.stderr.strip()[:300]}")
        names = r.stdout.split()
        failed = []
        for n in names:
            rm = d._run("rm", "-f", n)
            if rm.returncode != 0:
                failed.append(f"{n}: {rm.stderr.strip()[:200]}")
        if failed:
            raise RuntimeError("agent-sandbox: release failed for " + "; ".join(failed))
        return len(names)
