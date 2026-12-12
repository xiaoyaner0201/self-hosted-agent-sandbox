#!/usr/bin/env python3
"""Owner data helper on the sandbox host.

Who calls it: a scheduler that runs on ANOTHER host than the sandboxes (e.g. an orchestrator on one host, its sandboxes
in a k3s cluster on another; the two never share a disk). Everything that belongs to an owner (``owner=<kind>:<id>``, see
sandbox_platform/owners/owner.py) lives on the sandbox host under ``<data>/owners/<kind>/<id>/``: environment volume, shared area,
Maven/Gradle tails, per-card caches, the system package list and image pointer, the owner's git stores (live work
trees, owners/owner_git.py), the cold store state. Cards mount those as hostPath; the scheduler cannot reach them. It asks this helper instead.

How: the helper runs as a Pod on the sandbox host (k3s; starts as root with only CHOWN/DAC_OVERRIDE/FOWNER/SETUID/SETGID,
does the single root step (ownership fix after root installs) and drops to the sandbox uid 10000 for everything else;
no privilege escalation, read-only root fs; the owner data root as hostPath at its host path; the host root helper's
socket for installs and image builds; host network without listening, because the admission service is bound to the
host's 127.0.0.1); the scheduler runs

    kubectl exec -i -n <ns> <helper pod> -c helper -- python3 /opt/sandbox_platform/owner_helper.py

with ONE JSON request line on stdin (an optional payload follows, only for ``finish``: the card's extension log) and
gets ONE JSON line back. The request names one operation from the fixed table below; every argument is validated; no
argument is ever handed to a shell. Same rule as the in-card root helper (sys_helper.py, next to this file).

  prepare       before the card: owner dir, reset gate, env volume guard + quota mode, the git stores the caller names
                (``stores``: layouts, live work trees), system image (drop missing, inline build of new packages, image
                for the card), per-card cache dir (Gradle init + ./gradlew hook). Returns the host paths the Pod mounts.
  store-commit  commit one unit of one of the owner's stores
  sys-install   root install in the card's own sandbox (forwarded to the host root helper, which checks the Pod's
                owner label) + the owner's package list record
  sys-list      the owner's package list and image
  finish        after the card: ownership back to the sandbox uid, tail merge (+ the host's shared dependency layer
                when ``depcache`` is set, owners/depcache.py), image rebuild, store sweeps, links that
                lead out of the owner dir removed (``link_sweep``/``link_keep``), env volume audit/prune/snapshot, cold
                store, card dirs removed; appends the card's extension log
  gc            card dirs older than the TTL that no running Pod uses
  admit         one poll of the host admission service (bound to 127.0.0.1 on the sandbox host)
  admin         agent_reset.py sub-commands (store-rollback, store-freeze/-unfreeze, sys-image, sys-pkg; not reset),
                argv validated against the same table as its CLI

A deployment may install a compatibility module ``owner_helper_compat`` next to this file (on sys.path) with
``request(req) -> (req, tag)`` and ``response(res, tag) -> res`` to translate the request names of an older caller;
without one, requests are taken as they are.

What is not here: the callers' task tokens and comments, the model/forge credentials (the scheduler proxy keeps them).
The functions are the platform's per-owner modules in owners/ (agent_env, sys_image, owner_git, cold_store,
agent_reset; the same ones a same-host scheduler imports) run against the sandbox host's data root, so same-host and cross-host keep one implementation.
This file and the host root helper (sys_helper.py) are both in the platform package; they stay two processes because
they need different privileges and placement (root helper: host container with containerd/runsc/Docker; this one: a
k3s Pod that drops to the sandbox uid), and this one reuses the root helper's code (fixown) instead of copying it.

Configuration (env): OWNER_BASE_IMAGE (for admin sys-image rebuild), OWNER_DATA_ROOT (data root as mounted here = its host path), OWNER_SYS_HELPER (unix socket of
the host root helper ai-sbx-sys, for install/build/has), OWNER_RESTIC_CONFIG (root 0600 cold-store config on the
host; empty = no cold store), OWNER_SANDBOX_NAMESPACES (where card Pods run, for reset/gc busy checks),
OWNER_PAYLOAD_MAX (bytes, default 8 MiB), OWNER_ADMIT_URL (host admission service, e.g. http://127.0.0.1:8198),
OWNER_SHARED_DATA_ROOT (a data root every sandbox host mounts: HOME + shared area there), OWNER_HOST_ID (this host's
name in the run registrations on that root; default the machine's name).
"""
from __future__ import annotations

import json
import os
import pathlib
import re
import shutil
import sys
import time

HERE = pathlib.Path(__file__).resolve().parent
# everything this helper runs is the platform's own per-owner layer, next to this file in owners/
# (owner, agent_env, sys_image, cold_store, owner_git, agent_reset); nothing is imported from any caller.
for _p in (HERE / "owners", HERE):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import owner as owner_mod  # noqa: E402

DATA_ROOT = pathlib.Path(os.environ.get("OWNER_DATA_ROOT", "/srv/owner-data"))
SYS_SOCK = os.environ.get("OWNER_SYS_HELPER", "")
RESTIC_CONFIG = os.environ.get("OWNER_RESTIC_CONFIG", "")
# 0.4.0: a data root every sandbox host mounts (e.g. a JuiceFS volume), as mounted here = its host path. When set, the
# owner's HOME and shared area live under <OWNER_SHARED_DATA_ROOT>/owners/<kind>/<id>/ instead of next to env/; the
# caches inside HOME stay on this host (home_caches in the prepare answer). Empty = everything on this host's disk.
SHARED_DATA_ROOT = os.environ.get("OWNER_SHARED_DATA_ROOT", "")
REG_PREFIX = "shared-registration."  # cards/<card>/shared-registration.<id>: one per registration on the shared root
# Which host registered a run on the shared root (gc retires only its own): OWNER_HOST_ID, else this machine's name
# (the helper runs with the host network, so that is the node's). Data-root paths are no identity: hosts share defaults.
HOST_ID = os.environ.get("OWNER_HOST_ID", "") or __import__("socket").gethostname()
PAYLOAD_MAX = int(os.environ.get("OWNER_PAYLOAD_MAX", str(8 * 2**20)))
UID = 10000

CARD_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")          # <card slug>-<nonce>, also the card dir name
REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}$")  # card identifier or task id
TASK_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")
POD_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
NS_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
IMAGE_RE = re.compile(r"^[A-Za-z0-9.:/_@-]{1,300}$")
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$")            # a command name the env guard protects
PREFIX_RE = re.compile(r"^/[A-Za-z0-9._/-]{1,120}/$")                 # an image path prefix
META_RE = re.compile(r"^\.[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")         # a repo-level bookkeeping file / dir


def _names(req: dict, key: str, rx) -> tuple[str, ...]:
    """A short list of names the caller passes (the platform names no caller's files or commands itself)."""
    v = req.get(key) or []
    if not isinstance(v, list) or len(v) > 32 or not all(isinstance(x, str) and rx.match(x) and ".." not in x for x in v):
        raise Bad(f"bad {key}")
    return tuple(v)
# reset needs a busy check against the cluster, which this helper has no identity for: run it on the sandbox host
# (agent_reset.py reset in a same-host scheduler over the same data root)
ADMIN_CMDS = {"store-rollback", "store-freeze", "store-unfreeze", "sys-image", "sys-pkg"}
ADMIN_ARG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:@+/ -]{0,199}$|^--[a-z-]{1,20}$")


class Bad(ValueError):
    """A request that is not valid: refused before anything is touched."""


def _owner(req: dict) -> owner_mod.Owner:
    try:
        return owner_mod.parse(str(req.get("owner") or ""))
    except ValueError as exc:
        raise Bad(str(exc)) from None


def _str(req: dict, key: str, rx: re.Pattern, required: bool = True) -> str:
    v = req.get(key, "")
    if not isinstance(v, str) or (v and not rx.match(v)) or (required and not v):
        raise Bad(f"bad {key}")
    return v


KEEP_RE = re.compile(r"^/[A-Za-z0-9._/-]{0,200}$")


def _paths(req: dict, key: str) -> tuple[str, ...]:
    """A short list of absolute path prefixes the caller passes (no "..")."""
    v = req.get(key) or []
    if not isinstance(v, list) or len(v) > 64 or not all(isinstance(x, str) and KEEP_RE.match(x) and "/../" not in x + "/"
                                                         for x in v):
        raise Bad(f"bad {key}")
    return tuple(v)


def _flag(req: dict, key: str) -> bool:
    v = req.get(key, False)
    if not isinstance(v, bool):
        raise Bad(f"bad {key}")
    return v


def _num(req: dict, key: str, default: float, lo: float, hi: float) -> float:
    v = req.get(key, default)
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not lo <= v <= hi:
        raise Bad(f"bad {key}")
    return float(v)


def _layouts(req: dict, default_registered: bool = False):
    """The stores a request names (``stores``: a list of owner_git.Layout dicts), or the registered ones."""
    import owner_git
    raw = req.get("stores")
    if raw is None:
        return list(owner_git.registered().values()) if default_registered else []
    if not isinstance(raw, list) or len(raw) > 8:
        raise Bad("bad stores")
    try:
        return [owner_git.Layout.from_dict(x) for x in raw]
    except ValueError as exc:
        raise Bad(str(exc)) from None


def _owner_dir(o: owner_mod.Owner, create: bool) -> pathlib.Path:
    d = owner_mod.resolve(DATA_ROOT, o, create=create)
    if not d.is_dir():
        raise Bad("unknown owner")
    real, root = os.path.realpath(d), os.path.realpath(DATA_ROOT)
    if not real.startswith(root.rstrip("/") + "/"):
        raise Bad("owner dir outside the data root")
    return d


def _shared_dir(o: owner_mod.Owner) -> pathlib.Path | None:
    """The owner's directory under OWNER_SHARED_DATA_ROOT (same owners/<kind>/<id> layout), or None when unset."""
    if not SHARED_DATA_ROOT:
        return None
    import agent_env
    d = agent_env.shared_owner_dir(SHARED_DATA_ROOT, str(o.dir("").relative_to("")))
    real, root = os.path.realpath(d.parent), os.path.realpath(SHARED_DATA_ROOT)
    if not (real + "/").startswith(root.rstrip("/") + "/"):
        raise Bad("shared owner dir outside the shared data root")
    return d


def _shared_state(o: owner_mod.Owner) -> pathlib.Path | None:
    """<shared owner dir>/.owner-state (the cross-host reset gate), created; None without a shared root."""
    sdir = _shared_dir(o)
    if sdir is None:
        return None
    import agent_env
    if not sdir.is_symlink():
        agent_env._mkdir_owned(sdir)
    st = agent_env.shared_state(sdir)
    if st is None:
        raise Bad("the owner's shared state directory is a link")
    return st


def _shared_state_if_there(o: owner_mod.Owner) -> pathlib.Path | None:
    """The owner's shared .owner-state/ only if it already exists as a real directory (never created here: an empty
    mount point of a shared filesystem that is down must stay empty). None otherwise or without a shared root."""
    sdir = _shared_dir(o)
    if sdir is None or sdir.is_symlink():
        return None
    import agent_env
    st = sdir / agent_env.SHARED_STATE_DIR
    return st if st.is_dir() and not st.is_symlink() else None


def _chown_tree(root: pathlib.Path) -> None:
    for p in [root, *root.rglob("*")]:
        try:
            os.lchown(p, UID, UID)
        except OSError:
            pass


def _sys_helper(cmd: dict, timeout: float = 1800) -> dict:
    import sys_image
    if not SYS_SOCK:
        return {"ok": False, "error": "host root helper not configured"}
    return sys_image.helper_call(SYS_SOCK, cmd, timeout=timeout)


def _log_to(odir: pathlib.Path, base: dict):
    path = odir / "finisher.jsonl"

    def log(ev: str, **kw):
        with open(path, "a") as f:
            f.write(json.dumps({"t": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "ev": ev, **base, **kw},
                               ensure_ascii=False) + "\n")
    return log


# ---------------------------------------------------------------------------------------------------------------
def op_prepare(req: dict, _payload: bytes) -> dict:
    o = _owner(req)
    card = _str(req, "card", CARD_RE)
    card_ref = _str(req, "card_ref", REF_RE)
    if req.get("_bad"):
        raise Bad(str(req["_bad"]))
    layouts = _layouts(req)
    if _flag(req, "home") and any(lay.name == "home" for lay in layouts):
        raise Bad("a store named home collides with the persistent HOME")
    base_image = _str(req, "base_image", IMAGE_RE)
    agent_env_on = _flag(req, "agent_env")
    sys_root = _flag(req, "sys_root")
    quota = int(_num(req, "quota_bytes", 20 * 2**30, 0, 2**42))
    home_on = _flag(req, "home")
    home_quota = int(_num(req, "home_quota_bytes", 2 * 2**30, 0, 2**40))
    shared_quota = int(_num(req, "shared_quota_bytes", 0, 0, 2**42))  # 0 = no quota (callers before 0.5.0)
    guard_mode = req.get("guard", "quarantine")
    if guard_mode not in ("quarantine", "report"):
        raise Bad("bad guard")
    wait_reset = _num(req, "reset_wait_s", 600, 0, 3600)
    build_wait = _num(req, "build_wait_s", 600, 0, 3600)

    odir = _owner_dir(o, create=True)
    log = _log_to(odir, {"card": card_ref, "owner": o.key})
    out: dict = {"owner": o.key, "owner_dir": str(odir)}
    t0 = time.time()

    # the reset gate (agent_reset.py reset marks env-state/resetting while it empties env/ and shared/). With a shared
    # data root a reset on another host empties the same HOME and shared area, so the gate is kept there as well:
    # <shared owner>/.owner-state/ (never mounted into a sandbox) holds that marker, its lock and the cards in flight.
    sstate = _shared_state(o) if agent_env_on else None
    marker = odir / "env-state" / "resetting"
    markers = [marker] + ([sstate / "resetting"] if sstate is not None else [])
    waited = 0.0
    while any(m.exists() for m in markers) and waited < wait_reset:
        time.sleep(2)
        waited += 2
    if waited:
        out["reset_wait_s"] = waited
    # Check and card registration under the owner's gate lock(s); reset publishes its marker under the same lock,
    # so either reset sees this card in flight, or this prepare sees the marker. No interleaving admits both.
    # Lock order: local, then shared (reset takes only one of them at a time).
    import contextlib
    import fcntl
    (odir / "env-state").mkdir(parents=True, exist_ok=True)
    with contextlib.ExitStack() as stack:
        for lock_path in [odir / "env-state" / "gate.lock"] + ([sstate / "gate.lock"] if sstate is not None else []):
            gate = stack.enter_context(open(lock_path, "a"))
            fcntl.flock(gate, fcntl.LOCK_EX)
        if any(m.exists() for m in markers):  # the wait ran out (or was 0): never admit a run while a reset may still empty env/
            log("prepare_refused_resetting", waited=waited)
            return {"ok": False, "status": "resetting", "error": "owner environment reset in progress; retry later",
                    **out}
        card_dir = odir / "cards" / card
        card_dir.mkdir(parents=True, exist_ok=True)
        (card_dir / "env-gate-passed").write_text(str(time.time()))
        if sstate is not None:
            import secrets
            reg_id = secrets.token_hex(8)
            # The local record first, durable (file and every directory entry up to the owner dir): a published
            # registration always has its withdrawal id here. One file per registration, so an earlier one of the
            # same card keeps its own id until it is withdrawn.
            fd = os.open(card_dir / f"{REG_PREFIX}{reg_id}", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                         0o644)
            with os.fdopen(fd, "w") as f:
                f.write(reg_id)
                f.flush()
                os.fsync(f.fileno())
            for d in (card_dir, card_dir.parent, odir, odir.parent):
                dfd = os.open(d, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    os.fsync(dfd)
                finally:
                    os.close(dfd)
            (sstate / "cards").mkdir(exist_ok=True)
            tmp = sstate / "cards" / f".{card}.{reg_id}.tmp"
            tmp.write_text(json.dumps({"t": time.time(), "host": HOST_ID, "id": reg_id, "data_root": str(DATA_ROOT)}))
            os.replace(tmp, sstate / "cards" / card)  # never an empty or half-written registration

    # the git stores the caller asks for: live work trees every sandbox of this owner mounts (.git read-only)
    if layouts:
        import owner_git
        stores = {}
        for lay in layouts:
            repo = odir / lay.name
            stores[lay.name] = {"path": str(repo), "git": str(repo / ".git"), "base": owner_git.prepare(repo, o.id, lay),
                                "frozen": owner_git.is_frozen(odir, lay)}
        out["stores"] = stores

    # persistent env volume + shared area
    if agent_env_on:
        import agent_env
        env_dir, shared_dir = agent_env.ensure_dirs(odir)
        sdir = _shared_dir(o)
        if sdir is not None:
            sh = agent_env.ensure_shared(odir, sdir)
            if sh is None:
                raise Bad("the owner's shared directory is a link")
            shared_dir = sh
        guard = agent_env.guard_scan(env_dir, guard_mode, _names(req, "protect", NAME_RE), _names(req, "image_prefixes", PREFIX_RE))
        if guard["shadowing"]:
            log("agent_env_guard", **guard)
        ro, reason = agent_env.mount_mode(env_dir, quota)
        agent_env.write_readonly_marker(env_dir, ro, reason)
        s_ro, s_reason = agent_env.shared_mount_mode(odir, shared_quota, _shared_state_if_there(o))
        agent_env.write_readonly_marker(shared_dir, s_ro, s_reason)
        out.update(shared_readonly=s_ro, shared_readonly_reason=s_reason)
        out.update(env=str(env_dir), shared=str(shared_dir), env_readonly=ro, env_readonly_reason=reason,
                   m2_tail=str(odir / "m2-tail"), gradle_tail=str(odir / "gradle-tail"),
                   has_jdk=(env_dir / "jdk" / "current" / "bin").is_dir(),
                   has_maven=(env_dir / "maven" / "current" / "bin").is_dir())
        # this card's writable Maven/Gradle caches, merged into the tails in finish
        cc = odir / "card-cache" / card
        for sub in ("m2", "gradle"):
            (cc / sub).mkdir(parents=True, exist_ok=True)
        for rel, body in agent_env.gradle_user_home_files().items():
            dst = cc / "gradle" / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_text(body)
        out["wrapper_hook"] = agent_env.install_wrapper_hook(str(cc))
        _chown_tree(cc)
        out["card_cache"] = str(cc)
        # the host's shared dependency layer (read-only in the card, its last Maven tail); only on request
        if _flag(req, "depcache"):
            import depcache
            try:
                dc = depcache.ensure(DATA_ROOT)
            except OSError as exc:  # the layer must be writable by this helper's uid; if not, the run goes without it
                log("depcache_error", error=str(exc)[:300])
                dc = None
            if dc is not None:
                out["depcache_m2"] = str(dc)
        # the owner's persistent HOME (only with the env volume: same lifecycle, same reset, same snapshot)
        if home_on:
            home = agent_env.ensure_home(odir, sdir)
            if home is not None:
                h_ro, h_reason = agent_env.home_mount_mode(home, home_quota, odir, agent_env.home_generation(sdir))
                agent_env.write_readonly_marker(home, h_ro, h_reason)
                out.update(home=str(home), home_readonly=h_ro, home_readonly_reason=h_reason)
                if sdir is not None:  # caches stay on this host, mounted over the same paths inside HOME
                    out["home_caches"] = agent_env.home_cache_dirs(odir, home)
            else:
                log("owner_home_link", note="home/ is a link: this run gets a per-run HOME")

    # system packages + the owner's own image
    image, info = base_image, {"source": "base"}
    if sys_root and agent_env_on:
        import sys_image
        try:
            sys_image.drop_missing(odir, o.key if o.kind != owner_mod.AGENT else o.id,
                                   lambda c: _sys_helper(c, 30), log)
        except TimeoutError:
            pass
        pend = sys_image.plan(odir, base_image)
        who = o.id if o.kind == owner_mod.AGENT else o.key
        if pend["action"] == "layer" or (pend["action"] == "full" and pend.get("reason") == "first_image"):
            t_b = time.time()
            try:
                r = sys_image.ensure_image(odir, who, base_image, _sys_helper, log, lock_timeout=build_wait)
                out["inline_build"] = {k: v for k, v in r.items() if k != "pkgs"} | {"secs": round(time.time() - t_b, 1)}
            except TimeoutError:
                out["inline_build"] = {"timeout": True, "secs": round(time.time() - t_b, 1)}
        else:
            sys_image.wait_build(odir, min(build_wait, 120))
        image, info = sys_image.image_for_card(odir, base_image)
        out["rebuild_pending"] = sys_image.plan(odir, base_image)["action"] in ("layer", "full", "reset")
    out.update(image=image, image_info=info, secs=round(time.time() - t0, 2))
    log("owner_prepare", **{k: v for k, v in out.items() if k in ("image", "secs", "env_readonly", "home_readonly",
                                                                    "inline_build")})
    return {"ok": True, **out}


def op_store_commit(req: dict, _payload: bytes) -> dict:
    o = _owner(req)
    import owner_git
    lays = _layouts({"stores": [req.get("layout")]} if req.get("layout") is not None else {}, default_registered=True)
    if len(lays) != 1:
        raise Bad("name exactly one store layout")
    lay = lays[0]
    repo = _owner_dir(o, create=False) / lay.name
    if not (repo / ".git").exists():
        raise Bad(f"this owner has no {lay.name} store")
    return owner_git.commit_unit(repo, o.id, str(req.get("unit", "")), _str(req, "card_ref", REF_RE),
                                 _str(req, "task", TASK_RE), lay, str(req.get("action", ""))[:32],
                                 str(req.get("actor", "agent"))[:16], _names(req, "meta", META_RE))


def op_sys_install(req: dict, _payload: bytes) -> dict:
    import sys_image
    o = _owner(req)
    pod = _str(req, "pod", POD_RE)
    ns = _str(req, "namespace", NS_RE)
    pkgs = req.get("pkgs")
    if not isinstance(pkgs, list) or not pkgs or len(pkgs) > 50 or not all(isinstance(p, str) and sys_image.valid_pkg(p)
                                                                           for p in pkgs):
        raise Bad("bad package list")
    pkgs = list(dict.fromkeys(pkgs))
    odir = _owner_dir(o, create=False)
    timeout = _num(req, "timeout_s", 1800, 10, 3600)
    try:
        res = _sys_helper({"op": "install", "pod": pod, "namespace": ns, "owner": o.key, "pkgs": pkgs}, timeout)
    except OSError as exc:
        res = {"ok": False, "error": f"host root helper unreachable: {type(exc).__name__}"}
    lines = sys_image.record(odir, _str(req, "card_ref", REF_RE), _str(req, "task", TASK_RE), pod, pkgs, res)
    out = {k: res.get(k) for k in ("ok", "installed", "audit", "secs", "error", "stderr", "busy")}
    out["recorded"] = [{"pkg": x["pkg"], "version": x["version"], "ok": x["ok"]} for x in lines]
    return out


def op_sys_list(req: dict, _payload: bytes) -> dict:
    import sys_image
    odir = _owner_dir(_owner(req), create=False)
    return {"ok": True, "packages": sys_image.desired(odir), "image": sys_image.read_pointer(odir).get("current", "")}


def op_finish(req: dict, payload: bytes) -> dict:
    o = _owner(req)
    card = _str(req, "card", CARD_RE)
    card_ref = _str(req, "card_ref", REF_RE)
    task = _str(req, "task", TASK_RE)
    base_image = _str(req, "base_image", IMAGE_RE, required=False)
    sys_root = _flag(req, "sys_root")
    quota = int(_num(req, "quota_bytes", 20 * 2**30, 0, 2**42))
    card_started = _num(req, "card_started", time.time(), 0, 4e9)
    snapshot_secs = int(_num(req, "env_snapshot_secs", 86400, 0, 10**7))
    home_quota = int(_num(req, "home_quota_bytes", 2 * 2**30, 0, 2**40))
    shared_quota = int(_num(req, "shared_quota_bytes", 0, 0, 2**42))
    redact = req.get("redact") or []
    if not isinstance(redact, list) or not all(isinstance(v, str) for v in redact) or len(redact) > 200:
        raise Bad("bad redact")
    odir = _owner_dir(o, create=False)
    who = o.id if o.kind == owner_mod.AGENT else o.key
    log = _log_to(odir, {"card": card_ref, "task": task, "agent": who})
    t0 = time.time()
    done: dict = {}
    if _flag(req, "unregister_only"):
        # the retry an "incomplete" finish asks for: only the shared registration it named, nothing of the run again
        reg_id = _str(req, "registration_id", re.compile(r"^[0-9a-f]{16}$"))
        left, why = _unregister_shared(o, odir, card, reg_id, log)
        if left:
            return {"ok": False, "status": "incomplete", "shared_registration_left": left, "registration_id": reg_id,
                    "error": f"the run's registration on the shared root could not be withdrawn: {why}"}
        _drop_card_dir(odir, card)  # kept by the incomplete finish; only once no registration of it is left
        return {"ok": True, "unregistered": True}

    # 1. the card's extension log (sent by the scheduler, already redacted there; masked again here)
    if payload:
        text = payload[:PAYLOAD_MAX].decode("utf-8", "replace")
        for v in sorted(redact, key=len, reverse=True):
            if len(v) >= 8:
                text = text.replace(v, "***")
        dest = odir / "logs" / "ext.jsonl"
        dest.parent.mkdir(parents=True, exist_ok=True)
        n = 0
        with open(dest, "a") as out:
            for line in text.splitlines():
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if isinstance(rec, dict):
                    rec.setdefault("card", card_ref)
                    rec.setdefault("task", task)
                    out.write(json.dumps(rec, ensure_ascii=False) + "\n")
                    n += 1
        done["ext_lines"] = n

    # 2. stores: revert what reached a live work tree without a commit; nothing reads the caller's run status
    layouts = [lay for lay in _layouts(req, default_registered=True) if (odir / lay.name / ".git").exists()]
    meta_keep = _names(req, "store_meta_keep", META_RE)
    if layouts:
        import owner_git
        done["store_sweep"] = {}
        for lay in layouts:
            try:
                sw = owner_git.sweep(odir / lay.name, o.id, card_ref, odir / lay.sweeps_dir, lay, redact, meta_keep)
                log("store_sweep", store=lay.name, **sw)
                done["store_sweep"][lay.name] = sw.get("swept", [])
            except Exception as exc:  # noqa: BLE001
                log("store_sweep_error", store=lay.name, error=str(exc)[:300])

    # 3. ownership back, tails, image (the same order as the same-host finisher's post_card_sys)
    cc = odir / "card-cache" / card
    if sys_root:
        # root-installed files in env/ and shared/ back to the sandbox uid: done by handle() as root before it dropped
        # to the sandbox uid (the result is in the request it passed on)
        try:
            done["fixown"] = req.get("_fixown") or {"skipped": "not root"}
            log("sys_fixown", **done["fixown"])
        except Exception as exc:  # noqa: BLE001
            log("sys_fixown_error", error=str(exc)[:300])
    if cc.is_dir() and not cc.is_symlink():
        import sys_image
        try:
            m = sys_image.merge_m2(odir, cc / "m2", cc / "gradle")
            log("m2_merge", **m)
            done["m2_merge"] = m
        except Exception as exc:  # noqa: BLE001
            log("m2_merge_error", error=str(exc)[:300])
        if _flag(req, "depcache"):
            import depcache
            try:
                mirror = str(req.get("depcache_mirror") or "")
                if mirror and (len(mirror) > 512 or not mirror.startswith(("http://", "https://"))
                               or any(ch.isspace() for ch in mirror)):
                    raise Bad("bad depcache_mirror")
                # validated before any promotion. Versions are the eviction rule; the byte quota is an optional cap (0 = off)
                keep = int(_num(req, "depcache_keep_versions", 3, 0, 1000))
                dc_quota = int(_num(req, "depcache_quota_bytes", 0, 0, 2**42))  # not ``quota`` (the env volume's)
                d = depcache.promote_maven(DATA_ROOT, cc / "m2", mirror=mirror or None, owner=o.key, run=card_ref)
                v = depcache.enforce_versions(DATA_ROOT, keep)
                q = depcache.enforce_quota(DATA_ROOT, dc_quota)
                log("depcache_promote", **d, versions=v, quota=q)
                done["depcache"] = {k: d.get(k) for k in ("downloaded", "promoted", "existed", "refused", "reason")}
            except Exception as exc:  # noqa: BLE001
                log("depcache_error", error=str(exc)[:300])
        shutil.rmtree(cc, ignore_errors=True)
    if sys_root and base_image:
        import sys_image
        try:
            res = sys_image.ensure_image(odir, who, base_image, _sys_helper, log)
            log("sys_image_ensure", **{k: v for k, v in res.items() if k != "pkgs"})
            done["image"] = {k: res.get(k) for k in ("built", "ref", "action", "reason", "ok")}
        except Exception as exc:  # noqa: BLE001
            sys_image.alert(odir, who, "rebuild_error", error=str(exc)[:400])
            log("sys_image_error", error=str(exc)[:400])

    # 3b. links that lead out of the owner dir (a sandbox may plant them; never followed, removed before snapshots).
    # ``link_keep``: the caller's absolute prefixes that mean something inside its sandboxes (image dirs, its mounts).
    if req.get("link_sweep"):
        import link_sweep
        try:
            import agent_env
            keep = _paths(req, "link_keep") + agent_env.PLATFORM_LINK_TARGETS
            sw = link_sweep.sweep(odir, keep + (str(odir), os.path.realpath(odir)),
                                  audit=odir / "env-state" / "link-sweep.jsonl", ref=card_ref)
            done["link_sweep"] = {k: v for k, v in sw.items() if k != "removed_entries"}
            log("link_sweep", **done["link_sweep"], sample=sw.get("removed_entries", [])[:5])
            sdir = _shared_dir(o)
            if sdir is not None and sdir.is_dir() and not sdir.is_symlink():  # HOME + shared area live there
                ssw = link_sweep.sweep(sdir, keep + (str(sdir), os.path.realpath(sdir)),
                                       audit=odir / "env-state" / "link-sweep.jsonl", ref=card_ref)
                done["link_sweep_shared"] = {k: v for k, v in ssw.items() if k != "removed_entries"}
                log("link_sweep_shared", **done["link_sweep_shared"], sample=ssw.get("removed_entries", [])[:5])
        except Exception as exc:  # noqa: BLE001
            log("link_sweep_error", error=str(exc)[:300])

    # 4. env volume: audit, usage, prune over quota, daily snapshot
    envp = odir / "env"
    if envp.is_dir():
        import agent_env
        # the shared area's record decides whether the next run (on any host) gets it read-only: measured on its
        # own, so a failure measuring env/ or HOME never leaves it stale, and a failure here is reported
        try:
            shared = agent_env.ensure_shared(odir, _shared_dir(o))
            if shared is not None:
                ps = agent_env.post_shared(odir, shared, shared_quota, _shared_state_if_there(o))
                log("agent_shared_post", **ps)
                done["shared_bytes"] = ps.get("bytes")
        except Exception as exc:  # noqa: BLE001
            log("agent_shared_error", error=str(exc)[:300])
            done["shared_error"] = str(exc)[:300]
        try:
            post = agent_env.post_card(envp, card_started, quota)
            log("agent_env_post", **post)
            done["env_bytes"] = post.get("bytes")
            sdir = _shared_dir(o)
            home = (sdir if sdir is not None else odir) / agent_env.HOME_DIR
            if home.is_dir() and not home.is_symlink() and not (home / ".git").exists():
                ph = agent_env.post_home(home, home_quota, odir, agent_env.home_generation(sdir))
                log("agent_home_post", **ph)
                done["home_bytes"] = ph.get("bytes")
            done["usage"] = agent_env.usage_report(odir)
            cfg = _restic_cfg()
            if cfg and agent_env.snapshot_due(envp, snapshot_secs):
                import cold_store
                s = cold_store.snapshot_paths(cfg, who, agent_env.snapshot_dirs(odir, sdir),
                                              tags=["kind:agent-env", f"owner:{o.key}", f"card:{card_ref}"],
                                              excludes=agent_env.snapshot_excludes(odir, sdir))
                log("agent_env_snapshot", **s)
                agent_env.mark_snapshot(envp)
        except Exception as exc:  # noqa: BLE001
            log("agent_env_error", error=str(exc)[:400])

    # 5. cold store of the git stores (per card) when the host has a config
    cfg = _restic_cfg()
    if cfg and layouts:
        try:
            import cold_store
            s = cold_store.snapshot_paths(cfg, who, [str(odir / lay.name) for lay in layouts],
                                          tags=[f"task:{task}", f"owner:{o.key}", f"card:{card_ref}"])
            log("restic_snapshot", **s)
        except Exception as exc:  # noqa: BLE001
            log("restic_snapshot_err", error=str(exc)[:300])

    # withdraw this run's registration on the shared root (a few tries: the shared filesystem may blink). If it stays,
    # say so: the caller retries just that ({"op": "finish", ..., "unregister_only": true}; the rest of finish is not
    # done again), or this host's gc retires it once it is past its ttl.
    try:
        reg_ids = _reg_ids(odir, card)
    except FileNotFoundError:
        reg_ids = []  # no card dir: nothing registered
    except OSError as exc:  # unreadable now: keep the card dir (and the ids) for a retry of finish
        log("shared_registration_id_unreadable", error=str(exc)[:200])
        return {"ok": False, "status": "incomplete", "error": f"could not read this run's registration ids: {exc}"[:300],
                **done}
    left_all = []
    for reg_id in reg_ids:  # every registration of this card (normally one)
        left, why = _unregister_shared(o, odir, card, reg_id, log)
        if left:
            left_all.append({"path": left, "registration_id": reg_id, "error": why})
    if left_all:  # the card dir keeps those ids: a plain retry of finish (or unregister_only) can still withdraw them
        done.update(shared_registration_left=left_all[0]["path"], registration_id=left_all[0]["registration_id"],
                    unregister_error=left_all[0]["error"], shared_registrations_left=left_all)
    else:
        _drop_card_dir(odir, card)
    done["secs"] = round(time.time() - t0, 2)
    log("finished", total_secs=done["secs"], where="owner_helper")
    if left_all:
        return {"ok": False, "status": "incomplete", "error": "the run's registration on the shared root could not "
                "be withdrawn; retry finish or unregister_only (gc retires it after its ttl)", **done}
    return {"ok": True, **done}


def _unregister_shared(o: owner_mod.Owner, odir: pathlib.Path, card: str, reg_id: str, log) -> tuple[str, str]:
    """Withdraw registration ``reg_id`` of run ``card`` on the shared root: (path left behind, why) or ("", "") when
    it is confirmed gone. Under both gate locks (prepare's order) and only when it is still that registration: a
    later prepare of the same card has its own id and is kept. "Gone" needs the shared cards/ directory to be there:
    a shared mount that is down (an empty mount point) or a linked component is never taken for "nothing to do"."""
    import contextlib
    import fcntl
    try:
        sdir = _shared_dir(o)
    except Bad as exc:
        return str(o.key), f"shared owner dir not usable: {exc}"
    if sdir is None:
        return "", ""
    st = sdir / agent_env_state_dir()
    reg = st / "cards" / card
    if sdir.is_symlink() or st.is_symlink() or (st / "cards").is_symlink() or not (st / "cards").is_dir():
        return str(reg), "the shared state directory is missing or a link (is the shared filesystem mounted?)"
    why = ""
    for i in range(3):
        try:
            with contextlib.ExitStack() as stack:
                for lock_path in (odir / "env-state" / "gate.lock", st / "gate.lock"):
                    lfd = os.open(lock_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o644)
                    fcntl.flock(stack.enter_context(os.fdopen(lfd, "a")), fcntl.LOCK_EX)
                try:
                    fd = os.open(reg, os.O_RDONLY | os.O_NOFOLLOW)
                    with os.fdopen(fd) as fh:
                        cur = json.loads(fh.read())  # an empty or broken record raises: never taken for "gone"
                except FileNotFoundError:
                    cur = {}
                if cur.get("id") == reg_id:
                    reg.unlink()
                # gone, or replaced by a later prepare of the same card (that one stays): this id is done
                _card_fd_op(odir, card, lambda cfd: _unlink_at(cfd, f"{REG_PREFIX}{reg_id}"))
                return "", ""
        except (OSError, ValueError) as exc:
            why = str(exc)[:200]
            log("shared_card_unregister_error", attempt=i + 1, error=why)
            time.sleep(0.5 * (i + 1))
    return str(reg), why


def _card_fd_op(odir: pathlib.Path, card: str, fn):
    """fn(fd of odir/cards/<card>), every component opened with O_DIRECTORY|O_NOFOLLOW (a linked cards/ or card dir
    is never followed: FileNotFoundError / OSError instead)."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    ofd = os.open(odir, flags)
    try:
        cfd = os.open("cards", flags, dir_fd=ofd)
        try:
            kfd = os.open(card, flags, dir_fd=cfd)
            try:
                return fn(kfd)
            finally:
                os.close(kfd)
        finally:
            os.close(cfd)
    finally:
        os.close(ofd)


def _unlink_at(dfd: int, name: str) -> None:
    try:
        os.unlink(name, dir_fd=dfd)
    except FileNotFoundError:
        pass


def _reg_ids(odir: pathlib.Path, card: str) -> list[str]:
    """The registration ids recorded in cards/<card> (read without following links)."""
    return sorted(n[len(REG_PREFIX):] for n in _card_fd_op(odir, card, os.listdir) if n.startswith(REG_PREFIX))


def _drop_card_dir(odir: pathlib.Path, card: str) -> None:
    """Remove cards/<card> under the local gate lock, unless a registration id is (again) in it: a prepare of the
    same card may have registered anew meanwhile; its dir and id stay for its own finish. Never through a link."""
    import fcntl
    lfd = os.open(odir / "env-state" / "gate.lock", os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o644)
    with os.fdopen(lfd, "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            if _reg_ids(odir, card):
                return
        except OSError:  # gone, or a link where a directory should be: nothing of ours to remove
            return
        import agent_env
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        ofd = os.open(odir, flags)
        try:
            cfd = os.open("cards", flags, dir_fd=ofd)
            try:
                agent_env._remove_tree_at(cfd, card)
            finally:
                os.close(cfd)
        finally:
            os.close(ofd)


def agent_env_state_dir() -> str:
    import agent_env
    return agent_env.SHARED_STATE_DIR


def _restic_cfg() -> dict | None:
    if not RESTIC_CONFIG or not os.path.isfile(RESTIC_CONFIG):
        return None
    try:
        return json.loads(pathlib.Path(RESTIC_CONFIG).read_text())
    except (OSError, ValueError):
        return None


def op_gc(req: dict, _payload: bytes) -> dict:
    """Card dirs (cards/<card>, card-cache/<card>) and, with a shared data root, this host's run registrations there,
    left by a scheduler that died before finish: older than ttl_s and
    not named in ``active`` (the card dirs of runs the scheduler still has; it lists them with its own kubectl, this
    helper has no cluster identity). One owner per call, or every owner when none is named."""
    ttl = _num(req, "ttl_s", 6 * 3600, 600, 30 * 86400)
    dry = _flag(req, "dry_run")
    active = req.get("active", [])
    if not isinstance(active, list) or not all(isinstance(a, str) and CARD_RE.match(a) for a in active):
        raise Bad("bad active")
    owners = [_owner(req)] if req.get("owner") else _all_owners()
    now, removed, kept = time.time(), [], 0
    for o in owners:
        odir = owner_mod.resolve(DATA_ROOT, o, create=False)
        if not odir.is_dir():
            continue
        for top in ("cards", "card-cache"):
            base = odir / top
            if not base.is_dir() or base.is_symlink():
                continue
            for d in base.iterdir():
                try:
                    age = now - d.lstat().st_mtime
                except OSError:
                    continue
                if age < ttl or d.name in active or not CARD_RE.match(d.name):
                    kept += 1
                    continue
                if not dry:
                    if d.is_dir() and not d.is_symlink():
                        shutil.rmtree(d, ignore_errors=True)
                    else:
                        d.unlink(missing_ok=True)
                removed.append(f"{o.key}/{top}/{d.name}")
        # the run's registration on the shared root (OWNER_SHARED_DATA_ROOT): only the ones this host made (HOST_ID;
        # another host's runs are not in ``active``), by the same rule as the card dirs
        try:
            sdir = _shared_dir(o)
        except Bad:
            sdir = None
        sc = sdir / agent_env_state_dir() / "cards" if sdir is not None else None
        # never through a link a sandbox could have planted: the owner dir, .owner-state and cards/ all real dirs
        if sc is not None and not sdir.is_symlink() and not sc.parent.is_symlink() and sc.is_dir() \
                and not sc.is_symlink():
            def stale(f: pathlib.Path) -> bool:
                try:
                    fd = os.open(f, os.O_RDONLY | os.O_NOFOLLOW)
                    with os.fdopen(fd) as fh:
                        rec = json.loads(fh.read())
                        age = now - os.fstat(fh.fileno()).st_mtime
                    return (rec.get("host") == HOST_ID and age >= ttl and f.name not in active
                            and bool(CARD_RE.match(f.name)))
                except (OSError, ValueError, AttributeError):
                    return False  # a link, unreadable or from an older helper: kept
            for f in list(sc.iterdir()):
                if not stale(f):
                    kept += 1
                    continue
                if not dry:
                    # under both gate locks, in prepare's order (local, then shared), and checked again: a prepare of
                    # the same card may have just registered it anew
                    import contextlib
                    import fcntl
                    with contextlib.ExitStack() as stack:
                        try:
                            for lock_path in (odir / "env-state" / "gate.lock", sc.parent / "gate.lock"):
                                if lock_path.parent.is_symlink():
                                    raise OSError("gate directory is a link")
                                lfd = os.open(lock_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o644)
                                fcntl.flock(stack.enter_context(os.fdopen(lfd, "a")), fcntl.LOCK_EX)
                        except OSError:  # e.g. a link planted at gate.lock: not both locks, so not removed
                            kept += 1
                            continue
                        if not stale(f):
                            kept += 1
                            continue
                        f.unlink(missing_ok=True)
                removed.append(f"{o.key}/shared-cards/{f.name}")
    return {"ok": True, "removed": removed, "kept": kept, "dry_run": dry}


def _all_owners() -> list[owner_mod.Owner]:
    base = DATA_ROOT / owner_mod.OWNERS_DIR
    out = []
    for kind in (sorted(base.iterdir()) if base.is_dir() else []):
        for d in sorted(kind.iterdir()) if kind.is_dir() else []:
            try:
                out.append(owner_mod.Owner(kind.name, d.name))
            except ValueError:
                pass
    return out


def op_admin(req: dict, _payload: bytes) -> dict:
    import agent_reset
    argv = req.get("argv")
    if not isinstance(argv, list) or not argv or len(argv) > 20 or not all(
            isinstance(a, str) and ADMIN_ARG_RE.match(a) for a in argv):
        raise Bad("bad admin argv")
    argv = agent_reset.expand_aliases(argv)
    if argv[0] not in ADMIN_CMDS:
        raise Bad("bad admin argv")
    import contextlib
    import io
    os.environ["SCHEDULER_AGENT_DATA_ROOT"] = str(DATA_ROOT)
    if RESTIC_CONFIG:
        os.environ["SCHEDULER_RESTIC_CONFIG"] = RESTIC_CONFIG
    if SYS_SOCK:
        os.environ["SANDBOX_SYS_HELPER"] = SYS_SOCK
    if os.environ.get("OWNER_BASE_IMAGE"):
        os.environ["SANDBOX_BASE_IMAGE"] = os.environ["OWNER_BASE_IMAGE"]
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        try:
            rc = agent_reset.main(argv)
        except SystemExit as exc:  # argparse refusing an argument
            rc = exc.code if isinstance(exc.code, int) else 2
    text = buf.getvalue()
    try:
        result = json.loads(text)
    except ValueError:
        result = text[-4000:]
    return {"ok": rc == 0, "rc": rc, "result": result}


def op_admit(req: dict, _payload: bytes) -> dict:
    """One poll of the sandbox host's admission service (ai-sbx-elastic GET /admit, bound to 127.0.0.1 there): the
    scheduler on another host cannot reach it, so it asks through this helper and keeps the waiting loop itself."""
    import urllib.parse
    import urllib.request
    url = os.environ.get("OWNER_ADMIT_URL", "")
    if not url:
        return {"ok": True, "reason": "no_admit_url"}
    pod = _str(req, "pod", POD_RE)
    mem = _str(req, "mem", re.compile(r"^[0-9]{1,6}(Mi|Gi)$"))
    q = urllib.parse.urlencode({"pod": pod, "mem": mem})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url.rstrip("/") + "/admit?" + q, timeout=5) as r:
            ans = json.loads(r.read() or b"{}")
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "unreachable": True, "reason": f"admit_unreachable: {type(exc).__name__}"}
    return ans if isinstance(ans, dict) else {"ok": False, "reason": "bad admit reply"}


def op_resolve_channel(req: dict, _payload: bytes) -> dict:
    """A read-only image volume by channel: resolve a channel tag of an allowed repository to a digest.
    The root helper on this host resolves and pulls; this only relays."""
    repo, channel = str(req.get("repo", "")), str(req.get("channel", ""))
    if not re.match(r"^[a-z0-9.:/-]{1,200}$", repo) or not re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$", channel):
        raise Bad("bad channel request")
    try:
        return _sys_helper({"op": "resolve-channel", "repo": repo, "channel": channel}, timeout=120)
    except OSError as exc:
        return {"ok": False, "error": f"host root helper unreachable: {type(exc).__name__}"}


OPS = {"prepare": op_prepare, "store-commit": op_store_commit, "sys-install": op_sys_install, "sys-list": op_sys_list,
       "finish": op_finish, "gc": op_gc, "admin": op_admin, "admit": op_admit, "resolve-channel": op_resolve_channel}


def _privileged_part(req: dict) -> None:
    """The one step that needs root: after a card with root installs, chown back to the sandbox uid every entry of the
    owner's env/, shared/ and home/ (the host root helper's fixown, same code; never follows links). Nothing else runs as root."""
    req.pop("_fixown", None)
    if os.geteuid() != 0 or req.get("op") != "finish" or req.get("sys_root") is not True \
            or req.get("unregister_only") is True:  # that retry only withdraws a registration
        return
    import sys_helper
    sys_helper.AGENT_DATA, sys_helper.UID = str(DATA_ROOT), UID
    o = _owner(req)
    sdir = _shared_dir(o)  # realpath-checked against the shared root; HOME and shared area live there
    res = sys_helper.op_fixown({"owner": o.key}, shared_base=str(sdir) if sdir is not None else None)
    req["_fixown"] = {k: v for k, v in res.items() if k != "paths"}


def drop_privileges() -> None:
    """Run every operation as the sandbox uid, like the same-host scheduler (git, the env tools, the files it writes)."""
    if os.geteuid() != 0:
        return
    os.setgroups([])
    os.setgid(UID)
    os.setuid(UID)
    os.environ["HOME"] = os.environ.get("OWNER_HOME", "/tmp")


def _compat():
    """The deployment's optional request-name compatibility module (see the module docstring), or None."""
    try:
        import owner_helper_compat
    except ImportError:
        return None
    return owner_helper_compat


def handle(raw: bytes) -> dict:
    line, _, payload = raw.partition(b"\n")
    try:
        req = json.loads(line.decode("utf-8") or "{}")
    except ValueError:
        return {"ok": False, "error": "bad request"}
    if not isinstance(req, dict):
        return {"ok": False, "error": "unknown op"}
    compat = _compat()
    req, legacy = compat.request(req) if compat else (req, "")
    if req.get("op") not in OPS:
        return {"ok": False, "error": "unknown op"}
    if len(payload) > PAYLOAD_MAX + 1 or (payload and req["op"] != "finish"):
        return {"ok": False, "error": "payload refused"}
    try:
        _privileged_part(req)
        drop_privileges()
        res = OPS[req["op"]](req, payload)
        return compat.response(res, legacy) if compat else res
    except Bad as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:500]}


def main() -> int:
    raw = sys.stdin.buffer.read(PAYLOAD_MAX + 65536)
    res = handle(raw)
    sys.stdout.write(json.dumps(res, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return 0 if res.get("ok", True) else 1


if __name__ == "__main__":
    sys.exit(main())
