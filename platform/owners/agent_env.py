"""Per-Agent environment volume + shared file area, host side.

Layout on the node disk (all under <agent-data>/<agent>/):
  env/      mounted rw at /agent/env in every sandbox of this Agent. Tool prefixes and caches only:
              venv/ (pip), npm-global/, go/{sdk,bin,pkg/mod}, cargo/, bin/ (single-file tools), sys/ (user-space .deb),
              cache/{pip,uv,npm,go-build,apt}, .locks/ (cross-sandbox leases), .log/
  shared/   mounted rw at /agent/shared: files the Agent's concurrent cards hand to each other. Not a git worktree.
  env-state/  scheduler-only (never mounted): usage, last snapshot time, quarantined files. Kept outside env/ so a
              card cannot forge its own quota reading.

  home/     optional (``ensure_home``, the caller decides): the sandbox user's HOME, shared rw by every sandbox of
              this owner and kept across runs, so tools that keep their configuration and login state under $HOME
              (~/.config/*, ~/.local/share/*, ~/.gitconfig, ...) set up once per owner. Its own quota and read-only
              mode (``home_mount_mode``), rebuildable caches pruned first (``HOME_CACHE_DIRS``), same snapshot as
              env/ + shared/. Without it HOME is a per-run emptyDir as before. A run must keep its own short-lived
              files (anything holding a per-run credential) out of a shared HOME: in /tmp, linked from HOME if a tool
              insists on the HOME path (``agent-env repo-config`` does this for the registry client files).

What persists in env/ are binaries on PATH; ``guard_scan`` runs before every sandbox starts and quarantines persistent
executables that shadow protected image commands (git, sh, node, ...). A persistent HOME can carry shell startup files
(.bashrc, .profile) into later runs; a caller that runs commands non-interactively (``bash -c``) never reads them.

Everything here runs in the scheduler (root in the Runtime container, before / after the pod), never in the sandbox.
"""
from __future__ import annotations

import contextlib
import json
import os
import pathlib
import shutil
import stat
import subprocess
import tempfile
import time

UID = GID = 10000

# Directories inside env/ whose files land on the sandbox PATH (order = PATH order inside the sandbox).
BIN_DIRS = ("venv/bin", "bin", "npm-global/bin", "go/bin", "go/sdk/current/bin", "cargo/bin", "jdk/current/bin",
            "maven/current/bin", "gradle/current/bin", "sys/usr/bin", "sys/usr/local/bin", "sys/bin")
# Rebuildable: pruned first when the volume is over quota, excluded from cold snapshots.
CACHE_DIRS = ("cache", "go/pkg/mod", ".locks")
# gradle-dists: ./gradlew distributions from the dependency cache; never pruned (a running build points into it),
# not snapshotted (re-downloadable in seconds).
SNAPSHOT_EXCLUDES = ("cache", "go/pkg/mod", ".locks", ".log", "venv/lib/python*/site-packages/__pycache__", "gradle-dists")

# Commands a persistent copy must never shadow. A venv's python/python3 symlink back to the image interpreter is fine.
PROTECTED = frozenset({
    "sh", "bash", "dash", "env", "git", "ssh", "scp", "curl", "wget", "node", "npm", "npx", "corepack", "python3",
    "python", "sudo", "su", "kubectl", "ls", "cat", "cp", "mv", "rm", "chmod", "find", "grep", "rg",
    "tar", "sed", "awk", "xargs", "timeout", "nohup", "agent-env", "dpkg", "apt-get", "id", "whoami", "ps", "kill",
})
IMAGE_PREFIXES = ("/usr/bin/", "/bin/", "/usr/local/bin/", "/usr/lib/", "/opt/agent-env/")


M2_TAIL = "/agent/env/m2"          # this Agent's shared Maven tail (read-only mount over the rw env)
GRADLE_TAIL = "/agent/env/gradle-ro"
CARD_CACHE = "/agent/card-cache"   # this card's writable Maven/Gradle caches (merged into the tails after the card)


# The dependency cache the sandboxes may reach (one base URL: <base>/maven2/, /gradle-plugins/, /pypi/index/, /go,
# /gradle-dist/, /github/). The deployment sets SANDBOX_PKG_CACHE; unset = no cache settings are written.
def pkg_cache(env=None) -> str:
    return str((os.environ if env is None else env).get("SANDBOX_PKG_CACHE", "")).rstrip("/")


JDK_VERSIONS = ("8", "17", "21")
# Gradle: the sandbox reaches only the dependency cache, while real builds declare
# mavenCentral() / gradlePluginPortal() / google() / https mirrors. The launcher writes this init script and
# gradle.properties into every card's fresh GRADLE_USER_HOME, so every Gradle (agent-env's, one the Agent installed
# earlier, a wrapper distribution) gets them; nothing in the repo or HOME changes.
# Plugins: Maven Central first (Spring Boot, dependency-management and most popular plugins publish their markers and
# jars there), then the cached Plugin Portal.
GRADLE_INIT_TEMPLATE = """// sandbox: every remote Maven repository -> the dependency cache.
def cache = '%s'
def maven2 = "${cache}/maven2/"
def portal = "${cache}/gradle-plugins/"
def redirect = { RepositoryHandler repos ->
    repos.withType(MavenArtifactRepository).configureEach { r ->
        def u = r.url?.toString() ?: ''
        if ((u.startsWith('http://') || u.startsWith('https://')) && !u.startsWith(cache)) {
            r.url = (u.contains('plugins.gradle.org') ? portal : maven2)
            r.allowInsecureProtocol = true
        }
    }
}
beforeSettings { s ->
    def pr = s.pluginManagement.repositories
    pr.maven { name = 'sandboxMaven2'; url = maven2; allowInsecureProtocol = true }
    redirect(pr)
    pr.maven { name = 'sandboxPluginPortal'; url = portal; allowInsecureProtocol = true }
    redirect(s.dependencyResolutionManagement.repositories)
}
allprojects {
    buildscript { redirect(repositories) }
    redirect(repositories)
}
"""


def gradle_init(cache: str | None = None) -> str:
    return GRADLE_INIT_TEMPLATE % (pkg_cache() if cache is None else cache)


def gradle_user_home_files(env_mount: str = "/agent/env") -> dict[str, str]:
    """Files the launcher writes into the card's GRADLE_USER_HOME (relative path -> content)."""
    props = ("# sandbox: toolchains are the agent-env JDKs; foojay auto-download is unreachable\n"
             "org.gradle.java.installations.auto-detect=false\n"
             "org.gradle.java.installations.auto-download=false\n"
             f"org.gradle.java.installations.paths={','.join(f'{env_mount}/jdk/{v}' for v in JDK_VERSIONS)}\n")
    out = {"gradle.properties": props}
    if pkg_cache():
        out["init.d/sandbox-repos.gradle"] = gradle_init()
    return out


# `./gradlew`: the wrapper downloads its distribution from services.gradle.org before any
# init script or GRADLE_USER_HOME setting applies, and nothing in gradle-wrapper.properties can be overridden from
# outside. A -javaagent in JAVA_TOOL_OPTIONS is the one hook every `./gradlew` passes through (it runs the image's or
# the Agent's java directly, so no PATH shim sees it): sandbox_platform/owners/wrapper_hook/GradleWrapperHook.java does nothing
# unless the JVM's main is the Gradle wrapper, then prepare.py puts the same distribution from the dependency cache's
# /gradle-dist/ where the wrapper looks (sha256-checked, one copy per Agent in /agent/env/gradle-dists).
# The launcher copies both files into the card's own cache dir; JAVA_TOOL_OPTIONS names the jar only when it is there
# (a -javaagent pointing at a missing file stops every JVM from starting).
WRAPPER_HOOK_SRC = pathlib.Path(__file__).resolve().parent / "wrapper_hook"
WRAPPER_HOOK_FILES = ("gradle-wrapper-hook.jar", "prepare.py")
WRAPPER_HOOK_DIR = f"{CARD_CACHE}/wrapper-hook"
JAVA_TOOL_OPTIONS = "-XX:MaxRAMPercentage=25.0"   # card_sandbox / cli_launcher default, kept when the hook is added


def wrapper_hook_available(src: pathlib.Path = WRAPPER_HOOK_SRC) -> bool:
    return all((src / f).is_file() for f in WRAPPER_HOOK_FILES)


def install_wrapper_hook(card_cache_dir: str, src: pathlib.Path = WRAPPER_HOOK_SRC) -> bool:
    """Copy the wrapper hook into this card's cache dir (before its chown). False when the image has no hook jar."""
    if not wrapper_hook_available(src):
        return False
    dst = pathlib.Path(card_cache_dir) / "wrapper-hook"
    dst.mkdir(parents=True, exist_ok=True)
    for f in WRAPPER_HOOK_FILES:
        shutil.copyfile(src / f, dst / f)
    return True


def sandbox_env(env_mount: str = "/agent/env", shared_mount: str = "/agent/shared",
                shims: str = "/opt/agent-env/shims", card_cache: bool = False,
                wrapper_hook: bool = False, tool_bins: tuple[str, ...] = (), m2_shared_tail: str = "") -> dict[str, str]:
    """Environment variables that point every package manager's install prefix and cache into the Agent env.

    ``m2_shared_tail``: where the caller mounts the host's shared dependency layer (owners/depcache.py), read-only;
    Maven reads it after the owner's own tail."""
    e = env_mount
    java = {}
    if card_cache:
        # Maven >= 3.9 (maven.repo.local.tail): reads the Agent's tail, writes what it downloads into this card's own local repo.
        java = {
            "MAVEN_OPTS": (f"-Dmaven.repo.local={CARD_CACHE}/m2 "
                           f"-Dmaven.repo.local.tail={','.join(t for t in (M2_TAIL, m2_shared_tail) if t)} "
                           "-Dmaven.repo.local.tail.ignoreAvailability=true"),
            "GRADLE_USER_HOME": f"{CARD_CACHE}/gradle",
            "GRADLE_RO_DEP_CACHE": GRADLE_TAIL,
        }
        if wrapper_hook:
            java["JAVA_TOOL_OPTIONS"] = (f"{JAVA_TOOL_OPTIONS} -javaagent:{WRAPPER_HOOK_DIR}/gradle-wrapper-hook.jar="
                                         f"{WRAPPER_HOOK_DIR}/prepare.py")
    path = [shims] + [f"{e}/{d}" for d in BIN_DIRS] + ["/opt/agent-env/bin", *tool_bins, "/usr/local/sbin", "/usr/local/bin",
                                                       "/usr/sbin", "/usr/bin", "/sbin", "/bin"]
    return {
        "AGENT_ENV_DIR": e,
        "AGENT_SHARED_DIR": shared_mount,
        "PATH": ":".join(path),
        "VIRTUAL_ENV": f"{e}/venv",
        "PIP_CACHE_DIR": f"{e}/cache/pip",
        "PIP_DISABLE_PIP_VERSION_CHECK": "1",
        "UV_CACHE_DIR": f"{e}/cache/uv",
        "UV_TOOL_DIR": f"{e}/uv-tools",
        "UV_TOOL_BIN_DIR": f"{e}/bin",
        "UV_PYTHON_INSTALL_DIR": f"{e}/uv-python",
        "UV_LINK_MODE": "copy",
        "NPM_CONFIG_PREFIX": f"{e}/npm-global",
        "npm_config_cache": f"{e}/cache/npm",
        "npm_config_update_notifier": "false",
        "npm_config_fund": "false",
        "npm_config_audit": "false",
        "PNPM_HOME": f"{e}/bin",
        # pnpm's store, else it lands at the root of whatever mount holds the project (the run's own work dir) and is
        # never reused. The store keeps an SQLite index; file locks do not work between gVisor sandboxes, so the
        # agent-env shim serialises pnpm's installing commands with the cross-sandbox lease (``LOCK_OF``).
        # pnpm 11 reads pnpm_config_*, pnpm 10 (often installed into npm-global by an Agent) reads npm_config_*:
        # measured, each ignores the other's name.
        "pnpm_config_store_dir": f"{e}/cache/pnpm-store",
        "npm_config_store_dir": f"{e}/cache/pnpm-store",
        # yarn 1 keeps its cache in ~/.cache/yarn: with a persistent HOME that counts against HOME's small quota
        # (front-end projects keep several GiB of it) and is pruned with HOME, i.e. downloaded again on every run.
        # Under the env volume it is a local, rebuildable dependency cache like the others.
        "YARN_CACHE_FOLDER": f"{e}/cache/yarn",
        "GOPATH": f"{e}/go",
        "GOMODCACHE": f"{e}/go/pkg/mod",
        "GOCACHE": f"{e}/cache/go-build",
        "GOTOOLCHAIN": "local",
        "GOFLAGS": "-modcacherw",
        "CARGO_HOME": f"{e}/cargo",
        "RUSTUP_HOME": f"{e}/rustup",
        "LD_LIBRARY_PATH": f"{e}/sys/usr/lib/x86_64-linux-gnu:{e}/sys/usr/lib:{e}/sys/lib/x86_64-linux-gnu",
        "MANPATH": f"{e}/sys/usr/share/man",
        **java,
        **_uv_index(),
        # baseline PLATFORM.md + the "your persistent env and shared area" section (the sandbox image)
        "RUNTIME_GUIDANCE_DIR": "/opt/runtime/guidance-agent-env",
    }


def _uv_index() -> dict[str, str]:
    c = pkg_cache()
    if not c:
        return {}
    import urllib.parse
    return {"UV_DEFAULT_INDEX": f"{c}/pypi/index/", "UV_INSECURE_HOST": urllib.parse.urlsplit(c).hostname or ""}


def _linked_component(env: pathlib.Path, rel: str) -> pathlib.Path | None:
    """First path component of env/rel that is a symlink (planted by a sandbox), else None.

    The scheduler runs as root outside the sandbox; a link the sandbox created inside its own env (e.g. env/bin ->
    /srv/agent-data/<other>/env/bin) resolves on the scheduler side. Never walk through one.
    """
    cur = env
    for part in pathlib.PurePosixPath(rel).parts:
        cur = cur / part
        if cur.is_symlink():
            return cur
    return None


def make_dirs_writable(root: pathlib.Path) -> None:
    """u+w on every real directory under root (go/pkg/mod is read-only by design). Walks by directory file
    descriptors (os.fwalk, never into a link) and changes each directory through its own descriptor, so a directory
    swapped for a link meanwhile is never followed."""
    if pathlib.Path(root).is_symlink():
        return
    for _r, _dirs, _files, dfd in os.fwalk(root, follow_symlinks=False):
        try:
            os.fchmod(dfd, os.fstat(dfd).st_mode | 0o200)
        except OSError:
            pass


def state_dir(env: pathlib.Path) -> pathlib.Path:
    d = env.parent / "env-state"
    d.mkdir(parents=True, exist_ok=True)
    return d


def ensure_dirs(agent_root: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    env, shared = agent_root / "env", agent_root / "shared"
    for d in (env, shared, env / ".locks", env / ".log", env / "bin", env / "m2", env / "gradle-ro",
              agent_root / "m2-tail", agent_root / "gradle-tail"):
        if _linked_component(agent_root, str(d.relative_to(agent_root))) is not None:
            continue  # d or a directory above it (e.g. env/) is a planted link: never mkdir/chown through it
        d.mkdir(parents=True, exist_ok=True)
        try:
            os.chown(d, UID, GID, follow_symlinks=False)
        except OSError:
            pass
    state_dir(env)
    return env, shared


HOME_DIR = "home"
# Rebuildable trees in a persistent HOME (package-manager caches and logs): pruned first when over quota, never
# snapshotted. Login state and configuration (~/.config, ~/.local/share, dotfiles) are kept.
HOME_CACHE_DIRS = (".cache", ".npm", ".yarn/cache", ".pnpm-store", ".local/share/pnpm/store")
HOME_QUOTA_DEFAULT = 2 * 2**30
# Links the platform itself plants in a persistent HOME (``agent-env repo-config``: ~/.m2/settings.xml, ~/.npmrc ->
# the sandbox's own /tmp copy). Exact targets, kept by the end-of-run link sweep; any other link out of the owner
# directory is still removed. Must match REPO_RUN_DIR / REPO_USER_PATHS in agent_env_tool/agent-env.
PLATFORM_LINK_TARGETS = ("/tmp/.sandbox-repo/settings.xml", "/tmp/.sandbox-repo/npmrc")


def _mkdir_owned(d: pathlib.Path) -> pathlib.Path | None:
    """mkdir -p + chown to the sandbox uid; None when d (or a component below its parent) is a planted link."""
    if d.is_symlink():
        return None
    d.mkdir(parents=True, exist_ok=True)
    try:
        os.chown(d, UID, GID, follow_symlinks=False)
    except OSError:
        pass
    return d


def ensure_home(owner_root: pathlib.Path, shared_root: pathlib.Path | None = None) -> pathlib.Path | None:
    """The owner's persistent HOME (created, owned by the sandbox uid); None when a link was planted in its place
    (never mkdir/chown through it: ``link_sweep`` removes it after the run, the caller falls back to a per-run HOME).

    ``shared_root`` (0.4.0): the owner's directory on a filesystem every sandbox host mounts (e.g. a JuiceFS volume);
    HOME then lives there instead of next to env/ on this host's disk, so a run on another host sees it. Its
    rebuildable caches never go there: see :func:`home_cache_dirs`."""
    base = shared_root if shared_root is not None else owner_root
    if base.is_symlink():
        return None
    return _mkdir_owned(base / HOME_DIR)


# Local caches under a shared HOME: one directory per HOME_CACHE_DIRS entry on this host's disk, mounted over the same
# path inside HOME (a bind sub-mount, not an environment variable: many tools write ~/.cache/<tool> with no variable to
# redirect them). Rebuildable, so another host simply starts empty.
HOME_CACHE_LOCAL = "home-cache"


def home_cache_dirs(owner_root: pathlib.Path, home: pathlib.Path | None = None) -> dict[str, str]:
    """{path inside HOME: host dir} for every HOME_CACHE_DIRS entry, created on this host and owned by the sandbox uid
    (a kubelet DirectoryOrCreate would make them root-owned). Entries whose host dir is a planted link are left out.

    ``home``: the shared HOME the caches are mounted into. Their mount points (and the directories above them, e.g.
    ``.local/share`` for ``.local/share/pnpm/store``) are created there too, owned by the sandbox uid: otherwise the
    container runtime creates them as root 0755 and a tool can no longer write e.g. ``~/.local/share/<tool>``. An
    entry whose path inside HOME runs through a link is left out (never mkdir/chown through it)."""
    root = owner_root / HOME_CACHE_LOCAL
    if _mkdir_owned(root) is None:
        return {}
    out = {}
    for rel in HOME_CACHE_DIRS:
        if home is not None and not _mount_point_owned(home, rel):
            continue
        d = root / rel.replace("/", "__")
        try:
            if _mkdir_owned(d) is not None:
                out[rel] = str(d)
        except OSError:
            continue
    return out


def _mount_point_owned(home: pathlib.Path, rel: str) -> bool:
    """mkdir + chown every component of home/rel, each relative to the descriptor of the one above it, opened without
    following a link (HOME is shared with running sandboxes: a component may be swapped for a link at any moment).
    False when one is a link or not a directory, or cannot be created (e.g. a run left ~/.local 0555): that cache is
    then simply not mounted and prepare goes on."""
    fd = _open_dir_nofollow(home, ())
    if fd is None:
        return False
    try:
        for part in pathlib.PurePosixPath(rel).parts:
            try:
                os.mkdir(part, 0o755, dir_fd=fd)
            except FileExistsError:
                pass
            except OSError:
                return False
            try:
                nfd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            except OSError:
                return False
            os.close(fd)
            fd = nfd
            try:
                os.fchown(fd, UID, GID)
            except OSError:
                pass
        return True
    finally:
        os.close(fd)


def ensure_shared(owner_root: pathlib.Path, shared_root: pathlib.Path | None = None) -> pathlib.Path | None:
    """The owner's shared area: next to env/ (default) or under ``shared_root`` (0.4.0). None for a planted link."""
    if shared_root is None:
        return owner_root / "shared"
    if shared_root.is_symlink():
        return None
    _mkdir_owned(shared_root)
    return _mkdir_owned(shared_root / "shared")


def shared_owner_dir(shared_data_root: str | os.PathLike, owner_rel: str) -> pathlib.Path:
    """<shared data root>/<owner's path relative to its local data root> (same owners/<kind>/<id> layout)."""
    rel = pathlib.PurePosixPath(owner_rel)
    if rel.is_absolute() or ".." in rel.parts or not rel.parts:
        raise ValueError(f"bad owner path {owner_rel!r}")
    return pathlib.Path(shared_data_root) / rel


# State of the owner on the shared root that no sandbox mounts (only home/ and shared/ are mounted): the cross-host
# reset gate, the cards in flight on any host, and the HOME generation.
SHARED_STATE_DIR = ".owner-state"


def shared_state(shared_owner: pathlib.Path) -> pathlib.Path | None:
    """<shared owner dir>/.owner-state (created); None when a link was planted there."""
    if shared_owner.is_symlink():
        return None
    d = shared_owner / SHARED_STATE_DIR
    if d.is_symlink():
        return None
    d.mkdir(parents=True, exist_ok=True)
    return d


def home_generation(shared_owner: pathlib.Path | None) -> str | None:
    """The shared HOME's generation (changed by every reset of it); None without a shared root."""
    if shared_owner is None:
        return None
    try:
        return (shared_owner / SHARED_STATE_DIR / "home-gen").read_text().strip()
    except OSError:
        return ""


def bump_home_generation(shared_owner: pathlib.Path) -> str:
    st = shared_state(shared_owner)
    if st is None:
        raise OSError("the shared owner state is a link")
    gen = f"{time.time():.6f}-{os.getpid()}"
    tmp = st / f"home-gen.{os.getpid()}.tmp"
    tmp.write_text(gen)
    os.replace(tmp, st / "home-gen")
    return gen


def _home_usage_file(home: pathlib.Path, state_root: pathlib.Path | None = None) -> pathlib.Path:
    d = (state_root if state_root is not None else home.parent) / "env-state"
    d.mkdir(parents=True, exist_ok=True)
    return d / "home-usage.json"


def home_mount_mode(home: pathlib.Path, quota_bytes: int, state_root: pathlib.Path | None = None,
                    generation: str | None = None) -> tuple[bool, str]:
    """(readonly, reason) for the next sandbox, from the usage the last finisher recorded (outside home/, so a run
    cannot forge it). The reason is also written into home/.readonly by ``write_readonly_marker``.

    ``generation`` (shared HOME): a record made before the HOME's last reset (possibly on another host) is stale and
    ignored."""
    try:
        u = json.loads(_home_usage_file(home, state_root).read_text())
    except (OSError, ValueError):
        u = {}
    if generation is not None and u.get("gen", "") != generation:
        u = {}
    if quota_bytes and u.get("bytes", 0) > quota_bytes:
        return True, (f"HOME is {u['bytes'] / 2**30:.1f} GiB, over its {quota_bytes / 2**30:.1f} GiB quota after "
                      f"pruning caches; mounted read-only. Ask the owner to clear it or raise the quota.")
    return False, ""


def _open_dir_nofollow(base: pathlib.Path, parts: tuple[str, ...]) -> int | None:
    """fd of base/parts..., every component opened relative to the previous one without following a link;
    None when one is a link, missing or not a directory."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        fd = os.open(base, flags)
    except OSError:
        return None
    for part in parts:
        try:
            nfd = os.open(part, flags, dir_fd=fd)
        except OSError:
            os.close(fd)
            return None
        os.close(fd)
        fd = nfd
    return fd


def _remove_tree_at(parent_fd: int, name: str, keep_top: bool = False) -> int:
    """Remove parent_fd/name and everything below it, by directory descriptors only (never through a link, even one
    swapped in meanwhile: a link met anywhere is unlinked, not followed). Returns the bytes of the files removed.
    ``keep_top``: empty the directory but keep it (a bind-mount source a running sandbox may still use)."""
    freed = 0
    try:
        st = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except OSError:
        return 0
    if not stat.S_ISDIR(st.st_mode):
        return 0
    for _root, dirs, files, dfd in os.fwalk(name, topdown=False, follow_symlinks=False, dir_fd=parent_fd):
        try:
            os.fchmod(dfd, os.fstat(dfd).st_mode | 0o300)  # go/pkg/mod style read-only directories
        except OSError:
            pass
        for f in files:
            try:
                freed += os.stat(f, dir_fd=dfd, follow_symlinks=False).st_size
                os.unlink(f, dir_fd=dfd)
            except OSError:
                pass
        for d in dirs:
            try:
                if stat.S_ISLNK(os.stat(d, dir_fd=dfd, follow_symlinks=False).st_mode):
                    os.unlink(d, dir_fd=dfd)
                else:
                    os.rmdir(d, dir_fd=dfd)
            except OSError:
                pass
    if not keep_top:
        try:
            os.rmdir(name, dir_fd=parent_fd)
        except OSError:
            pass
    return freed


def _prune_rel(base: pathlib.Path, rel: str, keep_top: bool = False) -> int:
    parts = pathlib.PurePosixPath(rel).parts
    fd = _open_dir_nofollow(base, parts[:-1])
    if fd is None:
        return 0
    try:
        return _remove_tree_at(fd, parts[-1], keep_top)
    finally:
        os.close(fd)


def prune_home_caches(home: pathlib.Path, cache_root: pathlib.Path | None = None) -> int:
    """Remove the rebuildable caches of a HOME (and, with ``cache_root``, the host-local cache dirs mounted over them,
    see :func:`home_cache_dirs`). HOME is shared by the owner's running sandboxes, so a component may be swapped for a
    link at any moment: everything is resolved and removed relative to directory descriptors opened without following
    links."""
    freed = 0
    for rel in HOME_CACHE_DIRS:
        if _linked_component(home, rel) is None:
            freed += _prune_rel(home, rel)
    if cache_root is not None and not cache_root.is_symlink() and cache_root.is_dir():
        for rel in HOME_CACHE_DIRS:
            # the directory itself is a bind-mount source of the owner's running sandboxes: emptied, never removed
            freed += _prune_rel(cache_root, rel.replace("/", "__"), keep_top=True)
    return freed


def post_home(home: pathlib.Path, quota_bytes: int, state_root: pathlib.Path | None = None,
              generation: str | None = None) -> dict:
    """After the run: measure HOME, prune its caches if over quota, record usage for the next ``home_mount_mode``.

    With ``state_root`` (shared HOME) the host-local caches under ``<state_root>/home-cache`` count towards the same
    quota and are pruned with it; ``generation`` is recorded so a later reset of the shared HOME voids the record."""
    cache_root = state_root / HOME_CACHE_LOCAL if state_root is not None else None

    def measure() -> int:
        n = du_bytes(home)
        if cache_root is not None and cache_root.is_dir() and not cache_root.is_symlink():
            n += du_bytes(cache_root)
        return n

    used = measure()
    res: dict = {"bytes": used}
    if quota_bytes and used > quota_bytes:
        res["pruned_bytes"] = prune_home_caches(home, cache_root)
        used = measure()
        res["bytes_after_prune"] = used
    rec = {"bytes": used, "quota": quota_bytes, "t": time.time()}
    if generation is not None:
        rec["gen"] = generation
    f = _home_usage_file(home, state_root)
    tmp = f.with_name(f"{f.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(rec))
    os.replace(tmp, f)  # a reader sees the previous record or this one, never a half-written file
    res["next_readonly"] = bool(quota_bytes and used > quota_bytes)
    return res


SHARED_QUOTA_DEFAULT = 5 * 2**30


SHARED_USAGE = "shared-usage.json"


def _shared_usage_file(owner_root: pathlib.Path, shared_state_dir: pathlib.Path | None = None) -> pathlib.Path:
    """Where the shared area's usage is recorded: with a shared data root, in the owner's shared ``.owner-state/``
    (the area itself is shared by every host, so its record must be too); otherwise in this host's env-state/."""
    if shared_state_dir is not None:
        return shared_state_dir / SHARED_USAGE
    d = owner_root / "env-state"
    d.mkdir(parents=True, exist_ok=True)
    return d / SHARED_USAGE


def shared_mount_mode(owner_root: pathlib.Path, quota_bytes: int,
                      shared_state_dir: pathlib.Path | None = None) -> tuple[bool, str]:
    """(readonly, reason) for the owner's shared area in the next sandbox, from the usage the last finisher recorded
    (in env-state/ or, with a shared data root, the shared .owner-state/; never mounted, so a run cannot forge it).
    Nothing in shared/ is rebuildable, so nothing is pruned: over quota the area is mounted read-only until the owner
    clears it."""
    try:
        u = json.loads(_shared_usage_file(owner_root, shared_state_dir).read_text())
    except (OSError, ValueError):
        u = {}
    if quota_bytes and u.get("bytes", 0) > quota_bytes:
        return True, (f"The shared area is {u['bytes'] / 2**30:.1f} GiB, over its {quota_bytes / 2**30:.1f} GiB quota; "
                      f"mounted read-only. Remove files you no longer hand between runs, or ask the owner to raise it.")
    return False, ""


def post_shared(owner_root: pathlib.Path, shared: pathlib.Path, quota_bytes: int,
                shared_state_dir: pathlib.Path | None = None) -> dict:
    """After the run: measure the shared area and record it for the next ``shared_mount_mode`` (never pruned). With a
    shared data root the record goes to the shared .owner-state/ (every host decides from it) and is mirrored into this
    host's env-state/ for ``usage_report``."""
    used = du_bytes(shared) if shared.is_dir() and not shared.is_symlink() else 0
    body = json.dumps({"bytes": used, "quota": quota_bytes, "t": time.time()})
    targets = [_shared_usage_file(owner_root)]
    if shared_state_dir is not None:
        targets.insert(0, _shared_usage_file(owner_root, shared_state_dir))
    for f in targets:
        # exclusively created, random name: writers on two hosts (same pid possible) never share a temp file
        fd, tmp = tempfile.mkstemp(prefix=f".{f.name}.", suffix=".tmp", dir=f.parent)
        try:
            with os.fdopen(fd, "w") as w:
                w.write(body)
            os.replace(tmp, f)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise
    return {"bytes": used, "next_readonly": bool(quota_bytes and used > quota_bytes)}


def usage_report(owner_root: pathlib.Path) -> dict:
    """What the owner's finishers last recorded, per layer, for a dashboard: env (local), home and shared (synced when
    the host has a shared data root), plus the owner's own Maven/Gradle tails (local, rebuildable). Read only from
    env-state/ and the tails, never from inside a sandbox's view. Missing layers are omitted."""
    out: dict = {}
    st = owner_root / "env-state"
    for layer, name in (("env", "usage.json"), ("home", "home-usage.json"), ("shared", "shared-usage.json")):
        try:
            u = json.loads((st / name).read_text())
        except (OSError, ValueError):
            continue
        if isinstance(u, dict) and isinstance(u.get("bytes"), int):
            out[layer] = {"bytes": u["bytes"], "quota": int(u.get("quota") or 0), "t": float(u.get("t") or 0)}
    for layer, rel in (("m2_tail", "m2-tail"), ("gradle_tail", "gradle-tail")):
        d = owner_root / rel
        if d.is_dir() and not d.is_symlink():
            out[layer] = {"bytes": du_bytes(d)}
    return out


def snapshot_excludes(owner_root: pathlib.Path, shared_root: pathlib.Path | None = None) -> list[str]:
    """Absolute exclude paths for a snapshot of env/ (+ home/): caches and run-local state. ``shared_root``: the
    owner's directory on the shared data root, where its HOME then lives."""
    env, home = owner_root / "env", (shared_root if shared_root is not None else owner_root) / HOME_DIR
    return [str(env / x) for x in SNAPSHOT_EXCLUDES] + [str(home / x) for x in HOME_CACHE_DIRS]


def snapshot_dirs(owner_root: pathlib.Path, shared_root: pathlib.Path | None = None) -> list[str]:
    """What the owner's environment snapshot covers: env/, shared/ and home/ when it exists (never a link).
    ``shared_root``: shared/ and home/ are taken from the owner's directory there (env/ stays on this host)."""
    if shared_root is None:
        out = [str(owner_root / "env"), str(owner_root / "shared")]
        h = owner_root / HOME_DIR
        if h.is_dir() and not h.is_symlink():
            out.append(str(h))
        return out
    out = [str(owner_root / "env")]
    if not shared_root.is_symlink():
        for d in (shared_root / "shared", shared_root / HOME_DIR):
            if d.is_dir() and not d.is_symlink():
                out.append(str(d))
    return out


def _resolves_to_image(p: pathlib.Path, env: pathlib.Path, image_prefixes: tuple[str, ...] = IMAGE_PREFIXES) -> bool:
    """True if p is a symlink chain that ends at an image path (e.g. venv/bin/python3 -> /usr/bin/python3).

    Follows links hop by hop without touching anything outside env: uv/virtualenv make venv/bin/python3 -> python
    -> /usr/bin/python3. A hop that
    leaves env for a non-image path, a loop, or a dangling link is not image.
    """
    if not p.is_symlink():
        return False
    envs = str(env).rstrip("/") + "/"
    cur = p
    for _ in range(8):
        target = os.readlink(cur)
        if not target.startswith("/"):
            target = os.path.normpath(os.path.join(str(cur.parent), target))
        if target.startswith(image_prefixes) and not target.startswith(envs):
            return True
        if not target.startswith(envs):
            return False
        nxt = pathlib.Path(target)
        if not nxt.is_symlink():
            return False
        cur = nxt
    return False


def guard_scan(env: pathlib.Path, mode: str = "quarantine", protect: tuple[str, ...] = (),
               image_prefixes: tuple[str, ...] = ()) -> dict:
    """Before a sandbox starts: find persistent executables that would shadow protected image commands.

    mode=quarantine moves them to env-state/quarantine/<ts>/ (outside the mount, off PATH); mode=report only logs.
    ``protect`` / ``image_prefixes``: the caller's own image commands and image paths on top of the generic ones
    (the platform names none of them).
    """
    protected = PROTECTED | frozenset(protect)
    prefixes = IMAGE_PREFIXES + tuple(image_prefixes)
    found = []
    for d in sorted({*BIN_DIRS, *CACHE_DIRS, "venv", "go", "go/pkg", "go/sdk", "sys", "sys/usr", "npm-global"}):
        link = _linked_component(env, d)
        if link is not None and link.parent == env / pathlib.PurePosixPath(d).parent:
            rel = str(link.relative_to(env))
            if rel not in found:
                found.append(rel)  # a directory replaced by a link: quarantine the link itself
    for d in BIN_DIRS:
        bd = env / d
        if _linked_component(env, d) is not None or not bd.is_dir():
            continue
        for name in sorted(protected):
            p = bd / name
            if not (p.exists() or p.is_symlink()):
                continue
            if _resolves_to_image(p, env, prefixes):
                continue
            found.append(str(p.relative_to(env)))
    moved = []
    if found and mode == "quarantine":
        q = state_dir(env) / "quarantine" / time.strftime("%Y%m%dT%H%M%S")
        for rel in found:
            dst = q / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.rename(str(env / rel), str(dst))  # same filesystem; moves a link as a link
                os.chmod(dst, 0o600) if dst.is_file() and not dst.is_symlink() else None
                moved.append(rel)
            except OSError:
                pass
    return {"shadowing": found, "quarantined": moved, "mode": mode}


def du_bytes(path: pathlib.Path) -> int:
    try:
        out = subprocess.run(["du", "-sb", str(path)], capture_output=True, text=True, timeout=120).stdout
        return int(out.split()[0])
    except (OSError, ValueError, IndexError, subprocess.TimeoutExpired):
        total = 0
        for root, _dirs, files in os.walk(path):
            for f in files:
                try:
                    total += os.lstat(os.path.join(root, f)).st_size
                except OSError:
                    pass
        return total


def read_usage(env: pathlib.Path) -> dict:
    try:
        return json.loads((state_dir(env) / "usage.json").read_text())
    except (OSError, ValueError):
        return {}


def mount_mode(env: pathlib.Path, quota_bytes: int) -> tuple[bool, str]:
    """(readonly, reason) for the next sandbox, from the usage the last finisher recorded."""
    u = read_usage(env)
    if quota_bytes and u.get("bytes", 0) > quota_bytes:
        return True, (f"Agent env is {u['bytes'] / 2**30:.1f} GiB, over its {quota_bytes / 2**30:.0f} GiB quota after "
                      f"pruning caches; mounted read-only. Ask the owner to raise the quota or remove tools.")
    return False, ""


def write_readonly_marker(env: pathlib.Path, readonly: bool, reason: str) -> None:
    """<dir>/.readonly with the reason, or removed. The directory may be a HOME other running sandboxes write into, so
    the marker is written relative to a descriptor of the directory (opened without following a link) and created
    under a fresh name, then renamed over: a link planted at .readonly is replaced, never written through.
    The marker only informs the run; it never decides the mount mode, so failing to write it (e.g. a directory left
    0555) is not an error for the caller."""
    fd = _open_dir_nofollow(env, ())
    if fd is None:
        return
    try:
        if readonly:
            tmp = f".readonly.{os.getpid()}.tmp"
            try:
                try:
                    os.unlink(tmp, dir_fd=fd)
                except FileNotFoundError:
                    pass
                wfd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644, dir_fd=fd)
                with os.fdopen(wfd, "w") as f:
                    f.write(reason + "\n")
                os.replace(tmp, ".readonly", src_dir_fd=fd, dst_dir_fd=fd)
            except OSError:
                try:  # the directory is not writable: update an existing regular marker in place (never a link)
                    wfd = os.open(".readonly", os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
                    with os.fdopen(wfd, "w") as f:
                        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                            raise OSError("not a regular file")  # e.g. a FIFO a run planted: never block on it
                        f.truncate(0)
                        f.write(reason + "\n")
                except OSError:
                    pass
        else:
            try:
                os.unlink(".readonly", dir_fd=fd)
            except OSError:
                pass
    finally:
        os.close(fd)


def audit_changes(env: pathlib.Path, since: float, limit: int = 200) -> dict:
    """Executables and top-level areas the card created or changed in the persistent env (for the per-card log)."""
    bins, areas = [], {}
    for d in BIN_DIRS:
        bd = env / d
        if _linked_component(env, d) is not None or not bd.is_dir():
            continue
        for p in bd.iterdir():
            try:
                if p.lstat().st_mtime >= since:
                    bins.append(str(p.relative_to(env)))
            except OSError:
                pass
    for top in env.iterdir():
        if top.name in (".log", ".locks"):
            continue
        try:
            if top.lstat().st_mtime >= since:
                areas[top.name] = True
        except OSError:
            pass
    return {"new_or_changed_bins": sorted(bins)[:limit], "areas_touched": sorted(areas)}


def prune_caches(env: pathlib.Path) -> int:
    freed = 0
    for rel in ("cache",):
        p = env / rel
        if p.is_symlink():
            p.unlink()
            continue
        if p.is_dir():
            freed += du_bytes(p)
            for child in p.iterdir():
                shutil.rmtree(child, ignore_errors=True) if child.is_dir() else child.unlink(missing_ok=True)
    gm = env / "go" / "pkg" / "mod"
    if _linked_component(env, "go/pkg/mod") is None and gm.is_dir():
        freed += du_bytes(gm)
        make_dirs_writable(gm)
        shutil.rmtree(gm, ignore_errors=True)
    return freed


def post_card(env: pathlib.Path, card_started: float, quota_bytes: int) -> dict:
    """After the card: audit what changed, measure the volume, prune rebuildable caches if over quota."""
    res: dict = {"audit": audit_changes(env, card_started)}
    used = du_bytes(env)
    res["bytes"] = used
    if quota_bytes and used > quota_bytes:
        res["pruned_bytes"] = prune_caches(env)
        used = du_bytes(env)
        res["bytes_after_prune"] = used
    (state_dir(env) / "usage.json").write_text(json.dumps({"bytes": used, "quota": quota_bytes, "t": time.time()}))
    readonly = bool(quota_bytes and used > quota_bytes)
    res["next_readonly"] = readonly
    return res


def snapshot_due(env: pathlib.Path, every_secs: int) -> bool:
    if every_secs <= 0:
        return False
    try:
        last = json.loads((state_dir(env) / "snapshot.json").read_text()).get("t", 0)
    except (OSError, ValueError):
        last = 0
    return time.time() - last >= every_secs


def mark_snapshot(env: pathlib.Path) -> None:
    (state_dir(env) / "snapshot.json").write_text(json.dumps({"t": time.time()}))
