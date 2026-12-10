"""Per-Agent system packages and the Agent's own sandbox image.

A card may install Debian packages as root (``apt-get install`` / ``sudo apt-get install`` / ``agent-env sys install``
inside the sandbox). The scheduler proxy hands the request to the host helper (``sys_helper.py``), which runs
``agent-sys-apply install <pkgs>`` in THIS card's gVisor sandbox as a capability-less root; the package is usable in
that card at once. Every requested package is appended to the Agent's package list, whatever the card's outcome:

  <agent-data>/<agent>/env-state/sys-packages.jsonl     (env-state is never mounted into a sandbox)
     {"t", "card", "task", "pkg", "version", "ok", "pod", "secs"}            one line per requested package

After the card the finisher calls ``ensure_image``: the Agent's image is rebuilt by REPLAYING the list on top of its
current image (``FROM <current>; RUN agent-sys-apply --build install <new pkgs>``), never by copying the sandbox's
file diff (two concurrent cards both rewrite dpkg's status file; a diff would also carry temp files and env values).

  <agent-data>/<agent>/env-state/sys-image.json        the Agent's image pointer
     {"base", "current", "seq", "applied": [pkg...], "layers", "history": [...], "paused", "last_error"}

  * one rebuild per Agent at a time (fcntl lock on env-state/sys-image.lock; the scheduler is a real kernel)
  * new packages -> one more layer on the current image; base image changed, an entry removed, or more than
    MAX_LAYERS layers -> full rebuild from the base with the whole list (layers never pile up)
  * build failure -> pointer unchanged (the Agent keeps its last good image), alert written, same failing set is not
    retried until the list or the base changes
  * rollback = pointer back to the previous image (``agent_reset.py sys-image rollback``), paused until the
    operator removes the bad entry and runs ``sys-image rebuild``

No approval: the list is an audit trail. To undo a package, remove its lines (``agent_reset.py sys-pkg remove``) and
rebuild; a removed entry always forces a full rebuild from the base.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import pathlib
import re
import socket
import time

PKG_RE = re.compile(r"^[a-z0-9][a-z0-9+.-]{0,99}$")
MAX_LAYERS = int(os.environ.get("SANDBOX_SYS_MAX_LAYERS", "8"))
KEEP_IMAGES = int(os.environ.get("SANDBOX_SYS_KEEP", "3"))


def _state(agent_root: pathlib.Path) -> pathlib.Path:
    d = agent_root / "env-state"
    d.mkdir(parents=True, exist_ok=True)
    return d


def packages_path(agent_root: pathlib.Path) -> pathlib.Path:
    return _state(agent_root) / "sys-packages.jsonl"


def pointer_path(agent_root: pathlib.Path) -> pathlib.Path:
    return _state(agent_root) / "sys-image.json"


def valid_pkg(name: str) -> bool:
    return bool(PKG_RE.match(name or ""))


def record(agent_root: pathlib.Path, card: str, task: str, pod: str, requested: list[str], result: dict) -> list[dict]:
    """Append one line per requested package (installed or not) to the Agent's list. Returns the lines written."""
    got = result.get("installed") or {}
    t = round(time.time(), 3)
    lines = [{"t": t, "card": card, "task": task, "pod": pod, "pkg": p, "version": got.get(p, ""),
              # per package: installed (dpkg "ii") counts even when another package of the request failed
              "ok": p.split("=", 1)[0] in got, "secs": result.get("secs")}
             for p in requested]
    with open(packages_path(agent_root), "a") as f:
        f.write("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in lines))
    return lines


def read_list(agent_root: pathlib.Path) -> list[dict]:
    p = packages_path(agent_root)
    out = []
    if p.exists():
        for line in p.read_text().splitlines():
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if isinstance(rec, dict) and valid_pkg(str(rec.get("pkg", ""))):
                out.append(rec)
    return out


def desired(agent_root: pathlib.Path) -> list[str]:
    """Packages to replay: every package that installed successfully at least once, in first-install order."""
    seen: dict[str, None] = {}
    for rec in read_list(agent_root):
        if rec.get("ok"):
            seen.setdefault(rec["pkg"], None)
    return list(seen)


def remove_entries(agent_root: pathlib.Path, pkgs: list[str], by: str, reason: str) -> int:
    """Drop every line of the given packages (audited in sys-packages.removed.jsonl). Next ensure_image rebuilds."""
    p = packages_path(agent_root)
    keep, gone = [], []
    for line in (p.read_text().splitlines() if p.exists() else []):
        try:
            rec = json.loads(line)
        except ValueError:
            keep.append(line)
            continue
        if isinstance(rec, dict) and rec.get("pkg") in pkgs:
            gone.append(rec)
        else:
            keep.append(line)
    tmp = p.with_suffix(".jsonl.tmp")
    tmp.write_text("".join(x + "\n" for x in keep))
    os.replace(tmp, p)
    with open(_state(agent_root) / "sys-packages.removed.jsonl", "a") as f:
        for rec in gone:
            f.write(json.dumps({"t": time.time(), "by": by, "reason": reason, "removed": rec}, ensure_ascii=False) + "\n")
    return len(gone)


def read_pointer(agent_root: pathlib.Path) -> dict:
    try:
        st = json.loads(pointer_path(agent_root).read_text())
        return st if isinstance(st, dict) else {}
    except (OSError, ValueError):
        return {}


def write_pointer(agent_root: pathlib.Path, st: dict) -> None:
    p = pointer_path(agent_root)
    tmp = p.with_name(p.name + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=1))
    os.replace(tmp, p)


def image_for_card(agent_root: pathlib.Path, base: str) -> tuple[str, dict]:
    """Image a new card of this Agent starts from (no lock, no build: the pointer is replaced atomically).

    Returns (image, info). info["stale_base"] is True when the Agent image was built on another base than the
    scheduler's current one: the card still gets the Agent image (its packages are there) and the caller kicks a
    background rebuild.
    """
    st = read_pointer(agent_root)
    cur = st.get("current") or ""
    if not cur:
        return base, {"source": "base"}
    return cur, {"source": "agent", "seq": st.get("seq"), "stale_base": st.get("base") != base}


def plan(agent_root: pathlib.Path, base: str) -> dict:
    """What ensure_image would do now: {"action": none|layer|full, "pkgs", "from", "reason"}."""
    st = read_pointer(agent_root)
    want = desired(agent_root)
    applied = list(st.get("applied") or [])
    cur = st.get("current") or ""
    if st.get("paused"):
        return {"action": "none", "reason": "paused"}
    if not want:
        if cur:  # every entry removed: back to the plain base
            return {"action": "reset", "reason": "list_empty"}
        return {"action": "none", "reason": "no_packages"}
    removed = [p for p in applied if p not in want]
    new = [p for p in want if p not in applied]
    if cur and st.get("base") != base:
        why = "base_changed"
    elif removed:
        why = "entries_removed"
    elif cur and new and int(st.get("layers", 0)) + 1 > MAX_LAYERS:
        why = "too_many_layers"
    elif not cur:
        why = "first_image"
    else:
        why = ""
    if why:
        act = {"action": "full", "pkgs": want, "from": base, "reason": why}
    elif new:
        act = {"action": "layer", "pkgs": new, "from": cur, "reason": "new_packages"}
    else:
        return {"action": "none", "reason": "up_to_date"}
    fail = st.get("last_error") or {}
    if fail.get("want") == want and fail.get("base") == base:
        return {"action": "none", "reason": "same_set_failed_before", "error": fail.get("error", "")[:300]}
    return act


@contextlib.contextmanager
def _locked(agent_root: pathlib.Path, timeout: float = 0):
    """Per-Agent rebuild lock. timeout 0 = wait forever; otherwise TimeoutError after ``timeout`` seconds."""
    fd = os.open(_state(agent_root) / "sys-image.lock", os.O_CREAT | os.O_RDWR, 0o644)
    try:
        t0 = time.time()
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | (fcntl.LOCK_NB if timeout else 0))
                break
            except BlockingIOError:
                if time.time() - t0 > timeout:
                    raise TimeoutError("sys-image lock busy")
                time.sleep(1)
        yield time.time() - t0
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def image_ref(agent: str, seq: int, prefix: str = "") -> str:
    """Image name of an owner: Agents keep localhost/agent-<name>:<seq> (images already on the node,
    pointers, probes); any other owner kind gets localhost/owner-<kind>-<id>:<seq>. ``agent`` is an Agent name or
    an owner key (kind:id)."""
    import owner as owner_mod
    o = owner_mod.parse(agent)
    if o.kind == owner_mod.AGENT:
        prefix = prefix or os.environ.get("SANDBOX_SYS_IMAGE_PREFIX", "localhost/agent-")
        raw = o.id
    else:
        prefix = prefix or "localhost/owner-"
        raw = f"{o.kind}-{o.id}"
    name = re.sub(r"[^a-z0-9-]+", "-", raw.lower()).strip("-")[:60] or "agent"
    return f"{prefix}{name}:{seq}"


def alert(agent_root: pathlib.Path, agent: str, what: str, **kw) -> None:
    rec = {"t": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "kind": "sys_image", "agent": agent, "what": what, **kw}
    import owner as owner_mod
    for p in (owner_mod.data_root_of(agent_root) / "_audit" / "oncall-alerts.jsonl",
              _state(agent_root) / "sys-image-alerts.jsonl"):
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            with open(p, "a") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except OSError:
            pass


def drop_missing(agent_root: pathlib.Path, agent: str, helper, log=None, lock_timeout: float = 30) -> dict:
    """The pointer names an Agent image the node no longer has (node rebuilt, cold start, image pruned): point the
    Agent back to the plain base so the next plan() is a full rebuild from its package list instead of every card
    failing on a missing image . The package list is kept. A helper that cannot answer leaves the
    pointer alone (an older helper without "has", or ctr down: same behaviour as before)."""
    log = log or (lambda ev, **kw: None)
    cur = read_pointer(agent_root).get("current") or ""
    if not cur:
        return {"checked": False}
    try:
        res = helper({"op": "has", "ref": cur})
    except OSError as exc:
        return {"checked": False, "error": str(exc)[:200]}
    if not res.get("ok") or res.get("present") is not False:
        return {"checked": bool(res.get("ok")), "present": res.get("present")}
    with _locked(agent_root, lock_timeout):
        st = read_pointer(agent_root)
        if (st.get("current") or "") != cur:  # someone rebuilt it meanwhile
            return {"checked": True, "present": True, "raced": True}
        hist = list(st.get("history") or [])
        hist.append({"ref": cur, "seq": st.get("seq"), "t": time.time(), "kind": "missing"})
        write_pointer(agent_root, {**st, "current": "", "applied": [], "layers": 0, "history": hist[-20:],
                                   "last_error": None, "missing": {"ref": cur, "t": time.time()}})
    alert(agent_root, agent, "image_missing", ref=cur, action="rebuild_from_list")
    log("sys_image_missing", agent=agent, ref=cur)
    return {"checked": True, "present": False, "dropped": cur}


def ensure_image(agent_root: pathlib.Path, agent: str, base: str, helper, log=None, lock_timeout: float = 0) -> dict:
    """Bring the Agent's image up to its package list (serialised per Agent). ``helper(cmd: dict) -> dict``."""
    log = log or (lambda ev, **kw: None)
    with _locked(agent_root, lock_timeout) as waited:
        p = plan(agent_root, base)
        if p["action"] == "none":
            return {"built": False, **p, "lock_wait_s": round(waited, 2)}
        st = read_pointer(agent_root)
        if p["action"] == "reset":
            hist = list(st.get("history") or [])
            hist.append({"ref": st.get("current"), "seq": st.get("seq"), "t": time.time(), "kind": "reset"})
            write_pointer(agent_root, {**st, "current": "", "applied": [], "layers": 0, "base": base,
                                       "history": hist[-20:], "last_error": None})
            log("sys_image_reset", agent=agent, reason=p["reason"])
            return {"built": False, "action": "reset", "image": base}
        seq = int(st.get("seq", 0)) + 1
        ref = image_ref(agent, seq)
        t0 = time.time()
        res = helper({"op": "build", "from": p["from"], "pkgs": p["pkgs"], "ref": ref, "agent": agent,
                      "keep": [h.get("ref") for h in (st.get("history") or [])[-KEEP_IMAGES:] if h.get("ref")]
                              + ([st["current"]] if st.get("current") else [])})
        secs = round(time.time() - t0, 1)
        want = desired(agent_root)
        if not res.get("ok"):
            err = str(res.get("error") or res)[:800]
            write_pointer(agent_root, {**st, "last_error": {"t": time.time(), "want": want, "base": base,
                                                            "plan": p, "error": err}})
            alert(agent_root, agent, "rebuild_failed", plan=p, error=err, secs=secs, kept=st.get("current") or base)
            log("sys_image_build_failed", agent=agent, plan=p, error=err, secs=secs)
            return {"built": False, "ok": False, **p, "error": err, "secs": secs}
        applied = p["pkgs"] if p["action"] == "full" else list(st.get("applied") or []) + p["pkgs"]
        layers = 1 if p["action"] == "full" else int(st.get("layers", 0)) + 1
        hist = list(st.get("history") or [])
        if st.get("current"):
            hist.append({"ref": st["current"], "seq": st.get("seq"), "applied": st.get("applied"), "base": st.get("base"),
                         "layers": st.get("layers"), "image_id": st.get("image_id"), "t": st.get("t")})
        new = {"base": base, "current": ref, "seq": seq, "applied": applied, "layers": layers,
               "image_id": res.get("image_id", ""), "t": time.time(), "built_secs": secs, "kind": p["action"],
               "reason": p["reason"], "history": hist[-20:], "paused": False, "last_error": None,
               "installed": res.get("installed", {})}
        write_pointer(agent_root, new)
        log("sys_image_built", agent=agent, ref=ref, action=p["action"], reason=p["reason"], pkgs=p["pkgs"], secs=secs,
            layers=layers, removed=res.get("removed", []))
        return {"built": True, "ok": True, "ref": ref, "seq": seq, "secs": secs, **p}


def rollback(agent_root: pathlib.Path, by: str, reason: str) -> dict:
    """Pointer back to the previous image; paused so the next card does not rebuild the bad set again."""
    with _locked(agent_root):
        st = read_pointer(agent_root)
        hist = list(st.get("history") or [])
        prev = hist.pop() if hist else {"ref": "", "seq": 0, "applied": [], "base": st.get("base"), "layers": 0}
        new = {**st, "current": prev.get("ref") or "", "seq": st.get("seq", 0), "applied": prev.get("applied") or [],
               "layers": prev.get("layers") or 0, "image_id": prev.get("image_id", ""), "history": hist,
               "paused": True, "rolled_back_from": st.get("current"), "rolled_back": {"t": time.time(), "by": by, "reason": reason}}
        write_pointer(agent_root, new)
        return {"from": st.get("current"), "to": new["current"] or "(base)", "paused": True}


def wait_build(agent_root: pathlib.Path, timeout: float) -> float:
    """If this Agent's image is being rebuilt right now, wait (bounded) for it; returns the seconds waited."""
    if timeout <= 0:
        return 0.0
    try:
        with _locked(agent_root, timeout) as waited:
            return waited
    except TimeoutError:
        return timeout


def unpause(agent_root: pathlib.Path) -> None:
    with _locked(agent_root):
        st = read_pointer(agent_root)
        st["paused"] = False
        st["last_error"] = None
        write_pointer(agent_root, st)


# --- helper client -------------------------------------------------------------------------------------------------

def helper_call(sock_path: str, cmd: dict, timeout: float = 1800) -> dict:
    """One JSON request line to the host helper over its unix socket; one JSON reply line."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        s.connect(sock_path)
        s.sendall((json.dumps(cmd) + "\n").encode())
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
    try:
        return json.loads(buf.decode("utf-8", "replace") or "{}")
    except ValueError:
        return {"ok": False, "error": f"bad helper reply: {buf[:200]!r}"}


def sys_root_on(raw: str, agent: str) -> bool:
    """PI_SCHEDULER_SYS_ROOT: "1"/"0" for every Agent, or JSON {"<agent>": "1"} per Agent (others off)."""
    raw = (raw or "").strip()
    if raw.startswith("{"):
        try:
            return str(json.loads(raw).get(agent, "0")) == "1"
        except ValueError:
            return False
    return raw == "1"


# --- Maven tail merge (per Agent, after each card) -----------------------------------------------------------------

M2_SKIP = (".lastUpdated", ".part", ".lock", "resolver-status.properties", ".tmp")


def merge_tree(card_dir: pathlib.Path, tail: pathlib.Path, skip_snapshot: bool = True) -> dict:
    """Add files the card downloaded that the tail does not have yet (never overwrite: released artifacts are
    immutable). Each file lands atomically (copy to a temp name in the tail, then rename). Symlinks are ignored."""
    import shutil
    added = skipped = existed = 0
    nbytes = 0
    if not card_dir.is_dir() or card_dir.is_symlink():
        return {"added": 0, "existed": 0, "skipped": 0, "bytes": 0}
    for root, dirs, files in os.walk(card_dir):
        dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(root, d))]
        rel_root = os.path.relpath(root, card_dir)
        if skip_snapshot and "SNAPSHOT" in rel_root:
            skipped += len(files)
            continue
        for fn in files:
            src = os.path.join(root, fn)
            if os.path.islink(src) or fn.endswith(M2_SKIP):
                skipped += 1
                continue
            dst = tail / rel_root / fn
            if dst.exists():
                existed += 1
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            tmp = dst.with_name(f".{fn}.merge-{os.getpid()}")
            shutil.copyfile(src, tmp)
            os.replace(tmp, dst)
            added += 1
            nbytes += dst.stat().st_size
    return {"added": added, "existed": existed, "skipped": skipped, "bytes": nbytes}


def merge_gradle(card_mod: pathlib.Path, tail_mod: pathlib.Path) -> dict:
    """Fold the card's Gradle downloads into the Agent's read-only cache (GRADLE_RO_DEP_CACHE).

    A card runs with an empty GRADLE_USER_HOME on top of the tail, so its modules-2 holds only what it downloaded
    itself (the delta), never the tail's content. The earlier rule "replace the tail when the card has more files"
    therefore dropped the tail whenever a bigger project followed a smaller one, and kept a delta-only tail.
    Now:
      * files-2.1 (immutable, checksum-addressed): union, new files only, each landing with one rename; never
        overwrite, skip symlinks/locks/partials. A dependency the tail already has is found locally by checksum and
        never downloaded again, whatever the metadata says (measured: 0 downloads, only HEAD revalidations).
      * metadata-* (binary stores, cannot be merged): taken from the card only when the tail has none for that
        layout version, or when the card's store is bigger (it resolved more); swapped in with one rename.
    Serialised per Agent by merge_m2's lock; cards reading the tail meanwhile keep their open files."""
    import shutil
    out = {"card_files": 0, "added": 0, "existed": 0, "bytes": 0, "metadata": "kept"}
    if not card_mod.is_dir() or card_mod.is_symlink() or tail_mod.is_symlink():
        return {**out, "reason": "no_card_cache"}
    tail_mod.mkdir(parents=True, exist_ok=True)
    files = card_mod / "files-2.1"
    tail_files = tail_mod / "files-2.1"
    if files.is_dir() and not files.is_symlink():
        for root, dirs, fs in os.walk(files):
            dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(root, d))]
            rel = os.path.relpath(root, files)
            for fn in fs:
                src = os.path.join(root, fn)
                if os.path.islink(src) or fn.endswith(M2_SKIP):
                    continue
                out["card_files"] += 1
                dst = tail_files / rel / fn
                if dst.exists():
                    out["existed"] += 1
                    continue
                dst.parent.mkdir(parents=True, exist_ok=True)
                tmp = dst.with_name(f".{fn}.merge-{os.getpid()}")
                shutil.copyfile(src, tmp)
                os.replace(tmp, dst)
                out["added"] += 1
                out["bytes"] += dst.stat().st_size

    def size(d: pathlib.Path) -> int:
        return sum(os.lstat(os.path.join(r, f)).st_size for r, _d, fs in os.walk(d) for f in fs) \
            if d.is_dir() and not d.is_symlink() else 0

    for meta in sorted(card_mod.glob("metadata-*")):
        if not meta.is_dir() or meta.is_symlink():
            continue
        dst = tail_mod / meta.name
        if dst.exists() and size(meta) <= size(dst):
            continue
        tmp = tail_mod / f".{meta.name}.new-{os.getpid()}"
        shutil.rmtree(tmp, ignore_errors=True)
        skip = shutil.ignore_patterns("*.lock", "gc.properties")
        # symlinks=True + leave links out: a link the card planted is never followed (copied as its target's content)
        shutil.copytree(meta, tmp, symlinks=True, ignore=lambda d, n: set(skip(d, n)) | _no_links(d, n))
        old = tail_mod / f".{meta.name}.old-{os.getpid()}"
        if dst.exists():
            os.replace(dst, old)
        os.replace(tmp, dst)
        shutil.rmtree(old, ignore_errors=True)
        out["metadata"] = "replaced"
    out["tail_files"] = sum(len(fs) for _r, _d, fs in os.walk(tail_files)) if tail_files.is_dir() else 0
    return out


def _linked(path: pathlib.Path, base: pathlib.Path) -> bool:
    """True when ``base`` or any component of ``path`` below it is a symlink (or ``path`` is not below ``base``)."""
    try:
        rel = path.relative_to(base)
    except ValueError:
        return True
    cur = base
    for part in (None, *rel.parts):
        cur = cur if part is None else cur / part
        if cur.is_symlink():
            return True
    return False


def _no_links(src: str, names: list[str]) -> set[str]:
    """copytree ignore callable: leave out every symlink (they are never copied, as links or as their targets)."""
    return {n for n in names if os.path.islink(os.path.join(src, n))}


def merge_m2(agent_root: pathlib.Path, card_m2: pathlib.Path, card_gradle: pathlib.Path | None = None) -> dict:
    """Serialised per Agent (same lock file family as the image rebuild, separate lock)."""
    fd = os.open(_state(agent_root) / "m2-merge.lock", os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        t0 = time.time()
        # the card cache is sandbox-writable: any of these components may have been replaced by a link (to another
        # owner's files on this host); a linked component is never walked or copied from
        out = {"maven": merge_tree(card_m2, agent_root / "m2-tail") if not _linked(card_m2, card_m2.parent)
               else {"added": 0, "existed": 0, "skipped": 0, "bytes": 0, "reason": "linked_card_cache"}}
        if card_gradle is not None:
            mod = card_gradle / "caches" / "modules-2"
            out["gradle"] = merge_gradle(mod, agent_root / "gradle-tail" / "modules-2") \
                if not _linked(mod, card_gradle.parent) else {"card_files": 0, "added": 0, "reason": "linked_card_cache"}
        out["secs"] = round(time.time() - t0, 2)
        return out
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _cli(argv: list[str]) -> int:
    """sys_image.py ensure <agent_root> <agent> <base_image> <helper_sock>  (detached background rebuild)"""
    if len(argv) == 5 and argv[0] == "ensure":
        root = pathlib.Path(argv[1])

        def log(ev, **kw):
            with open(root / "finisher.jsonl", "a") as f:
                f.write(json.dumps({"t": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "ev": ev, "agent": argv[2], **kw},
                                   ensure_ascii=False) + "\n")
        res = ensure_image(root, argv[2], argv[3], lambda c: helper_call(argv[4], c), log)
        log("sys_image_ensure", **{k: v for k, v in res.items() if k != "pkgs"})
        return 0 if res.get("ok", True) else 1
    print(_cli.__doc__)
    return 2


if __name__ == "__main__":
    import sys
    sys.exit(_cli(sys.argv[1:]))
