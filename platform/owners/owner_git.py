"""Per-owner git store: one git repository of named units per owner .

An owner (``kind:id``, owner.py) may keep any number of stores; each is a directory ``<owner dir>/<layout.name>``
holding one git repository whose top-level entries are *units* (a directory each). The platform knows nothing about
what a unit is: the caller describes the layout (:class:`Layout`: directory name, commit tag, unit name rule, an
optional index file with frontmatter and a growth cap, allowed sub-directories, file size limits, commit e-mail
domain) and passes it in. ``ref`` (the writer's unit of work, e.g. a ticket id) and ``task_id`` are opaque strings that
only end up in commit messages, so ``agent_reset.py store-rollback --card <ref>`` can find them.

  repo        ensure_repo / head / _lock (per-owner flock) / _git (+ _git_plain): the repository itself.
  freeze      frozen_marker / is_frozen: the per-owner "pause writes" marker next to (never inside) the repo.
  live tree   prepare / commit_unit / sweep / excl_lock / chown_worktree: the repo's work tree mounted read-write into
              the owner's sandboxes (its .git read-only). A writer takes the O_EXCL lock file <repo>/.locks/write.lock
              (flock does not cross gVisor sandboxes), writes, and asks the host side to commit_unit() that one unit;
              sweep() reverts whatever reached the work tree without a commit and keeps a patch for forensics.
  validation  validate_index / validate_unit_dir / size_cap_error: the layout's rules, applied on every commit.

Disk names follow the layout: ``<name>/`` (the repo), ``<name>.frozen`` (freeze marker), ``.<id>-<name>.lock`` (flock),
``<tag>-sweeps/`` (sweep patches), commit subjects ``<tag>(<ref>): update <unit>``.

Registered layouts (for the operator CLI and the owner helper, which have no caller code to ask): SANDBOX_STORE_LAYOUTS
names a JSON file (or holds the JSON itself) ``{"<store name>": {<Layout fields>}}``; :func:`registered`.
"""
from __future__ import annotations

import dataclasses
import fcntl
import json
import os
import pathlib
import re
import subprocess
import time

NAME_RE = re.compile(r"^[a-z][a-z0-9-]{0,30}$")         # a store directory name / commit tag
DEFAULT_UNIT_RE = r"^[a-z0-9][a-z0-9-]{0,62}[a-z0-9]$"
MAX_INDEX_BYTES = 100 * 1024     # hard size limit of the index file (the layout's growth cap is a separate, lower one)
MAX_FILE_BYTES = 1024 * 1024     # any other file in a unit


@dataclasses.dataclass(frozen=True)
class Layout:
    """What a store holds, as the caller defines it. Every field has a neutral default."""
    name: str = "store"                       # directory under the owner dir; also the freeze marker / lock name
    tag: str = "store"                        # commit subject prefix and sweep/revert directory prefix
    unit_re: str = DEFAULT_UNIT_RE            # top-level unit names (no "--" either)
    index_file: str = ""                      # required file in every unit ("" = none)
    frontmatter: tuple[str, ...] = ()         # required YAML frontmatter keys of the index ("name" must equal the unit)
    index_max_bytes: int = 0                  # growth cap of the index file (0 = off; shrinking is always allowed)
    split_hint: str = ""                      # appended to the growth-cap refusal
    allowed_subdirs: tuple[str, ...] = ()     # sub-directories a unit may have next to the index ("" tuple = any)
    email_domain: str = "localhost"           # commit author <owner id>@<domain>
    unit_label: str = "unit"                  # what a unit is called in refusal messages
    frozen_message: str = ""                  # refusal text while the store is frozen ("" = a neutral default)

    def __post_init__(self):
        for f in ("name", "tag"):
            if not NAME_RE.match(getattr(self, f) or ""):
                raise ValueError(f"bad store {f}")
        re.compile(self.unit_re)
        if self.index_file and ("/" in self.index_file or self.index_file.startswith(".")):
            raise ValueError("bad index_file")

    @property
    def unit_rx(self) -> re.Pattern:
        return re.compile(self.unit_re)

    @property
    def freeze_file(self) -> str:
        return f"{self.name}.frozen"

    @property
    def sweeps_dir(self) -> str:
        return f"{self.tag}-sweeps"

    def email(self, owner_id: str) -> str:
        return f"{owner_id}@{self.email_domain}"

    def to_dict(self) -> dict:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "Layout":
        """A layout a caller sent over the owner helper: only known keys, simple types, bounded sizes."""
        if not isinstance(d, dict):
            raise ValueError("bad store layout")
        fields = {f.name: f for f in dataclasses.fields(cls)}
        kw = {}
        for k, v in d.items():
            if k not in fields:
                raise ValueError(f"bad store layout key {k}")
            if k in ("frontmatter", "allowed_subdirs"):
                if not isinstance(v, (list, tuple)) or len(v) > 16 or not all(
                        isinstance(x, str) and re.match(r"^[A-Za-z0-9_-]{1,32}$", x) for x in v):
                    raise ValueError(f"bad store layout {k}")
                v = tuple(v)
            elif k == "index_max_bytes":
                if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= MAX_INDEX_BYTES:
                    raise ValueError("bad store layout index_max_bytes")
            elif not isinstance(v, str) or len(v) > 300:
                raise ValueError(f"bad store layout {k}")
            kw[k] = v
        return cls(**kw)


def _registry(env: dict | None = None) -> dict:
    raw = (env if env is not None else os.environ).get("SANDBOX_STORE_LAYOUTS", "").strip()
    if not raw:
        return {}
    text = raw if raw.startswith("{") else pathlib.Path(raw).read_text(encoding="utf-8")
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("SANDBOX_STORE_LAYOUTS must be a JSON object")
    return data


def registered_aliases(env: dict | None = None) -> dict[str, list[str]]:
    """``_aliases`` of the registry: older operator command names -> the argv prefix they stand for."""
    al = _registry(env).get("_aliases") or {}
    if not isinstance(al, dict) or not all(isinstance(v, list) and all(isinstance(x, str) for x in v) for v in al.values()):
        raise ValueError("bad _aliases in SANDBOX_STORE_LAYOUTS")
    return al


def registered(env: dict | None = None) -> dict[str, Layout]:
    """The layouts the deployment registered (SANDBOX_STORE_LAYOUTS: a JSON file path or inline JSON); {} if none."""
    out = {}
    for k, v in _registry(env).items():
        if k.startswith("_"):
            continue
        lay = Layout.from_dict(v)
        if lay.name != k:
            raise ValueError(f"store layout {k!r} names directory {lay.name!r}")
        out[k] = lay
    return out


def unit_name_ok(layout: Layout, name: str) -> bool:
    return bool(name) and bool(layout.unit_rx.match(name)) and "--" not in name


def validate_index(layout: Layout, unit: str, text: str) -> str | None:
    """The index file's own rules: hard size, frontmatter keys (``name`` equal to the unit), a body."""
    idx = layout.index_file
    if len(text.encode("utf-8")) > MAX_INDEX_BYTES:
        return f"{idx} exceeds {MAX_INDEX_BYTES} bytes"
    if not layout.frontmatter:
        return None
    m = re.match(r"^---\n([\s\S]*?)\n---\n([\s\S]*)$", text)
    if not m:
        return f"{idx} missing YAML frontmatter"
    fm: dict[str, str] = {}
    for line in m.group(1).splitlines():
        if ":" in line and not line.startswith(" "):
            k, v = line.split(":", 1)
            fm[k.strip()] = v.strip().strip("\"'")
    for key in layout.frontmatter:
        if key == "name":
            if fm.get("name") != unit:
                return f"frontmatter name {fm.get('name')!r} != {unit!r}"
        else:
            v = fm.get(key, "")
            if not v.strip() or len(v) > 1024:
                return f"frontmatter {key} must be 1..1024 chars"
    if not m.group(2).strip():
        return f"{idx} body is empty"
    return None


_GIT_BASE = {
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_TERMINAL_PROMPT": "0",
}


def _proc_env(extra: dict | None = None) -> dict:
    e = dict(os.environ)
    e.update(_GIT_BASE)
    if extra:
        e.update(extra)
    return e


def frozen_marker(owner_root: pathlib.Path, layout: Layout) -> pathlib.Path:
    """Per-owner "pause writes" marker, next to (not inside) the store, never mounted into a sandbox."""
    return owner_root / layout.freeze_file


def is_frozen(owner_root: pathlib.Path, layout: Layout) -> bool:
    """True while `agent_reset.py store-freeze` is on: the owner's sandboxes still run and still read the store, but
    nothing new is committed to it (the caller decides what else a freeze stops). Absent marker = normal (default)."""
    m = frozen_marker(owner_root, layout)
    return m.is_file() and not m.is_symlink()


def ensure_repo(repo: pathlib.Path, owner_id: str, layout: Layout) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    if not (repo / ".git").exists():
        _git_plain(repo, "init", "-q", "-b", "main")
    _git_plain(repo, "config", "user.name", owner_id)
    _git_plain(repo, "config", "user.email", layout.email(owner_id))
    info = repo / ".git" / "info"
    info.mkdir(parents=True, exist_ok=True)
    (info / "attributes").write_text("*.jsonl merge=union\n")
    if _git_plain(repo, "rev-parse", "--verify", "-q", "HEAD", check=False).returncode != 0:
        _git_plain(repo, "add", "-A")
        _git_plain(repo, "commit", "-q", "--allow-empty", "-m", f"{layout.tag} repo for {owner_id}")


def head(repo: pathlib.Path) -> str:
    return _git_plain(repo, "rev-parse", "HEAD").stdout.strip()


def _lock(repo: pathlib.Path, owner_id: str):
    """Per-owner flock next to the repo: ``.<id>-<repo dir name>.lock``."""
    repo.parent.mkdir(parents=True, exist_ok=True)
    lf = open(repo.parent / f".{owner_id}-{repo.name}.lock", "a+")
    fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
    return lf


def _unlock(lf) -> None:
    fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
    lf.close()


def validate_unit_dir(layout: Layout, entry: pathlib.Path) -> str | None:
    name = entry.name
    if not unit_name_ok(layout, name):
        return f"invalid {layout.unit_label} name"
    idx = layout.index_file
    if idx:
        md = entry / idx
        if not md.is_file() or md.is_symlink():
            return f"missing {idx}"
        try:
            fd = os.open(md, os.O_RDONLY | os.O_NOFOLLOW)  # the work tree is sandbox-writable: no link swapped in
            with os.fdopen(fd, "r", encoding="utf-8") as f:
                err = validate_index(layout, name, f.read(MAX_INDEX_BYTES + 1))
        except Exception as exc:  # noqa: BLE001
            return f"unreadable {idx}: {exc}"
        if err:
            return err
    for root, dirs, files in os.walk(entry, followlinks=False):
        rp = pathlib.Path(root)
        for d in dirs:
            if (rp / d).is_symlink():
                return f"symlink dir {d}"
        for f in files:
            fp = rp / f
            rel = fp.relative_to(entry)
            if fp.is_symlink():
                return f"symlink file {rel}"
            if layout.allowed_subdirs and rel.as_posix() != idx and rel.parts[0] not in layout.allowed_subdirs:
                return f"disallowed path {rel.as_posix()}"
            if fp.lstat().st_size > MAX_FILE_BYTES:
                return f"file too large {rel.as_posix()}"
    return None


def _git_plain(repo: pathlib.Path, *args: str, extra: dict | None = None, check: bool = True, stdin: str | None = None):
    # Same explicit trust as _git: after chown_worktree the repo dir belongs to the sandbox uid, and a root
    # caller would otherwise stop at git's "dubious ownership" check (HEAD, config, next prepare).
    return subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", f"safe.directory={repo}", "-C", str(repo), *args],
                          capture_output=True, text=True, env=_proc_env(extra), check=check, input=stdin)


LOCK_REL = ".locks/write.lock"
EXCLUDE = [".locks/"]
SANDBOX_UID = 10000


def _git(repo: pathlib.Path, *args: str, check: bool = True, extra: dict | None = None):
    # The work tree is owned by the sandbox uid; the host side (root) must still be allowed to run git in it.
    return subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", f"safe.directory={repo}", "-C", str(repo), *args],
                          capture_output=True, text=True, env=_proc_env(extra), check=check)


def prepare(repo: pathlib.Path, owner_id: str, layout: Layout) -> str:
    """Make the repo usable as a live work tree: repo exists, .locks excluded, work tree owned by the sandbox uid
    (the .git directory stays root-owned and is mounted read-only). Returns HEAD.

    Several runs of one owner start at once: the whole preparation holds the per-owner flock, otherwise two first
    runs both see no .git and race ``git init`` / the first commit (exit 128 on the loser)."""
    lf = _lock(repo, owner_id)
    try:
        ensure_repo(repo, owner_id, layout)
        excl = repo / ".git" / "info" / "exclude"
        cur = excl.read_text() if excl.exists() else ""
        add = [e for e in EXCLUDE if e not in cur.split()]
        if add:
            excl.write_text(cur + ("" if cur.endswith("\n") or not cur else "\n") + "\n".join(add) + "\n")
        _safe_locks_dir(repo)
        chown_worktree(repo)
        return head(repo)
    finally:
        _unlock(lf)


def ensure_repo_locked(repo: pathlib.Path, owner_id: str, layout: Layout) -> str:
    """ensure_repo under the per-owner flock (an operator pre-creating an owner's store before its first run).
    Returns HEAD."""
    lf = _lock(repo, owner_id)
    try:
        ensure_repo(repo, owner_id, layout)
        return head(repo)
    finally:
        _unlock(lf)


def chown_worktree(repo: pathlib.Path) -> None:
    """Give the work tree (not .git) to the sandbox uid, never following links."""
    for root, dirs, files in os.walk(repo, followlinks=False):
        rp = pathlib.Path(root)
        if rp == repo:
            dirs[:] = [d for d in dirs if d != ".git"]
        for n in [*dirs, *files]:
            try:
                os.lchown(rp / n, SANDBOX_UID, SANDBOX_UID)
            except OSError:
                pass
    try:
        os.lchown(repo, SANDBOX_UID, SANDBOX_UID)
    except OSError:
        pass


def _dirty(repo: pathlib.Path, paths: list[str] | None = None) -> list[str]:
    """Dirty entries under ``paths``; ``None`` means the whole repo, an empty list means nothing."""
    if paths is not None and not paths:
        return []
    out = _git(repo, "status", "--porcelain", "-z", "--untracked-files=all", "--", *(paths if paths is not None else ["."])).stdout
    names = []
    for rec in out.split("\0"):
        if len(rec) > 3:
            names.append(rec[3:])
    return [n for n in names if not n.startswith(".locks/")]


def _revert(repo: pathlib.Path, paths: list[str]) -> None:
    for p in paths:
        _git(repo, "checkout", "-q", "HEAD", "--", p, check=False)
        _git(repo, "clean", "-q", "-fd", "--", p, check=False)


def _head_size(repo: pathlib.Path, rel: str) -> int:
    """Size in bytes of rel at HEAD, -1 when it is not there."""
    r = _git(repo, "cat-file", "-s", f"HEAD:{rel}", check=False)
    try:
        return int(r.stdout.strip()) if r.returncode == 0 else -1
    except ValueError:
        return -1


def size_cap_error(repo: pathlib.Path, unit: str, layout: Layout) -> str | None:
    """Refusal text when <unit>/<index> on disk is over the layout's growth cap and not smaller than at HEAD
    (shrinking is always allowed, so an old oversized index can be split down). The index is checked again at commit:
    a writer in the sandbox can write the live work tree directly."""
    limit, idx = layout.index_max_bytes, layout.index_file
    md = repo / unit / idx
    if limit <= 0 or not idx or not md.is_file() or md.is_symlink():
        return None
    n = md.stat().st_size
    before = _head_size(repo, f"{unit}/{idx}")
    if n <= limit or (before >= 0 and n < before):
        return None
    return (f"{unit}/{idx} is {n} bytes, over the {limit}-byte cap (was {before if before >= 0 else 'new'})"
            + (f"; {layout.split_hint}" if layout.split_hint else ""))


def commit_unit(repo: pathlib.Path, owner_id: str, unit: str, ref: str, task_id: str, layout: Layout,
                action: str = "", actor: str = "agent", meta: tuple[str, ...] = ()) -> dict:
    """Commit one unit's current state (called by the host side while the writer holds the O_EXCL lock)."""
    if not unit_name_ok(layout, unit or ""):
        return {"ok": False, "status": "bad_name"}
    owner_root = repo.parent
    lf = _lock(repo, owner_id)
    try:
        paths = [unit, *meta]  # meta: the caller's repo-level bookkeeping files committed with any unit
        existing = [p for p in paths if (repo / p).exists() or _git(repo, "ls-files", "--error-unmatch", p, check=False).returncode == 0]
        if is_frozen(owner_root, layout):
            _revert(repo, existing)
            chown_worktree(repo)
            return {"ok": False, "status": "frozen",
                    "message": layout.frozen_message or f"writes to this owner's {layout.name} are paused ({layout.freeze_file}); change reverted"}
        sd = repo / unit
        if sd.exists():
            err = validate_unit_dir(layout, sd) or size_cap_error(repo, unit, layout)
            if err:
                _revert(repo, [unit])
                chown_worktree(repo)
                return {"ok": False, "status": "rejected", "message": err}
        if not existing or not _dirty(repo, existing):  # no paths: never fall back to the whole repo
            return {"ok": True, "status": "no_changes", "commit": head(repo)}
        _git(repo, "add", "-A", "--", *existing)
        msg = f"{layout.tag}({ref}): update {unit}{f' ({action})' if action else ''}\n\ntask: {task_id}\nactor: {actor}\n"
        r = _git(repo, "-c", f"user.name={owner_id}", "-c", f"user.email={layout.email(owner_id)}", "commit", "-q", "-m", msg, check=False)
        if r.returncode != 0:
            return {"ok": False, "status": "commit_failed", "message": (r.stderr or r.stdout)[-300:]}
        return {"ok": True, "status": "committed", "commit": head(repo)}
    finally:
        import fcntl
        fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
        lf.close()


def _safe_locks_dir(repo: pathlib.Path) -> None:
    """The sandbox can write the work tree: never follow a .locks it replaced with a link (or a file)."""
    d = repo / ".locks"
    if d.is_symlink() or (d.exists() and not d.is_dir()):
        d.unlink()
    d.mkdir(exist_ok=True)


def excl_lock(repo: pathlib.Path, owner: str, wait: float = 60.0, stale: float = 60.0):
    """Take the same O_EXCL lock the sandboxes use (host side: sweep, rollback). Returns a release callable."""
    lp = repo / LOCK_REL
    _safe_locks_dir(repo)
    t0 = time.time()
    while True:
        try:
            fd = os.open(lp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
            os.write(fd, json.dumps({"owner": owner, "pid": os.getpid(), "at": time.time()}).encode())
            os.close(fd)
            return lambda: lp.unlink(missing_ok=True)
        except FileExistsError:
            try:
                if time.time() - lp.lstat().st_mtime > stale:
                    lp.unlink()
                    continue
            except FileNotFoundError:
                continue
            if time.time() - t0 > wait:
                raise TimeoutError("store write lock busy")
            time.sleep(0.2)


def sweep(repo: pathlib.Path, owner_id: str, ref: str, forensic_dir: pathlib.Path, layout: Layout,
          redact_values: list[str] | None = None, meta_keep: tuple[str, ...] = ()) -> dict:
    """Revert work-tree changes that did not come through commit_unit; keep a patch for forensics.
    ``redact_values``: values to mask in the kept patch. ``meta_keep``: the caller's bookkeeping files
    (runtime state, no unit content) that are committed as metadata instead of reverted."""
    if not (repo / ".git").exists():
        return {"swept": [], "reason": "no_repo"}
    release = excl_lock(repo, f"sweep:{ref}")
    try:
        lf = _lock(repo, owner_id)
        try:
            meta_dirty = [d for d in _dirty(repo, list(meta_keep)) if d in meta_keep] if meta_keep else []
            kept = ""
            if meta_dirty:
                _git(repo, "add", "-A", "--", *meta_dirty)
                r = _git(repo, "-c", f"user.name={owner_id}", "-c", f"user.email={layout.email(owner_id)}", "commit", "-q", "-m",
                         f"{layout.tag}({ref}): update metadata\n\nfiles: {', '.join(meta_dirty)}\n", check=False)
                kept = head(repo) if r.returncode == 0 else ""
            dirty = _dirty(repo)
            if not dirty:
                return {"swept": [], **({"meta_commit": kept, "meta_files": meta_dirty} if kept else {})}
            forensic_dir.mkdir(parents=True, exist_ok=True)
            patch = forensic_dir / f"{ref or 'run'}-{int(time.time())}.patch"
            idx = forensic_dir / f".idx-{os.getpid()}"
            try:
                _git(repo, "read-tree", "HEAD", extra={"GIT_INDEX_FILE": str(idx)})
                _git(repo, "add", "-A", "--", *dirty, extra={"GIT_INDEX_FILE": str(idx)}, check=False)
                diff = _git(repo, "diff", "--cached", "--binary", "HEAD", extra={"GIT_INDEX_FILE": str(idx)}, check=False).stdout
                for v in redact_values or []:
                    diff = diff.replace(v, "***")
                patch.write_text(diff)
            finally:
                idx.unlink(missing_ok=True)
            tops = sorted({d.split("/", 1)[0] for d in dirty})
            _revert(repo, tops)
            chown_worktree(repo)
            return {"swept": tops, "files": dirty[:50], "patch": str(patch)}
        finally:
            import fcntl
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
            lf.close()
    finally:
        release()
