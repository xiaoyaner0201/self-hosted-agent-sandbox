"""A dependency layer shared by every owner on one sandbox host: read-only in sandboxes, written only here.

Each owner already keeps its own Maven tail (``<owner>/m2-tail``, read-only in its sandboxes, filled after each run
from that run's writable card cache by ``sys_image.merge_m2``). That keeps a second owner from downloading what the
first one already has only if they are the same owner. This module adds ONE more read-only tail per host, shared by
all owners:

    <data-root>/_depcache/m2/       Maven repository layout, files 0444 owned by whoever runs this (the scheduler; it may
                                    be the sandbox uid); sandboxes mount it READ-ONLY (that is the protection) and
                                    list it as the LAST tail (own tail first):
                                    -Dmaven.repo.local.tail=<own tail>,<shared tail>
    <data-root>/_depcache/state/    never mounted: lock, admission log (stats.jsonl), refusal memo

What may enter: only a file whose content the caller can PROVE independently of the run that downloaded it. The proof
is the SHA-1 the site's Maven mirror publishes next to the artifact (``<url>.sha1``), fetched by this process, without
the run's credentials. That rule is also the visibility rule: an artifact the mirror serves anonymously is readable by
everyone on the site; one that only an authenticated per-owner route serves gets no anonymous checksum and stays in its
owner's own tail. Nothing a run writes is trusted: the file is copied into the layer under a temporary name, the COPY
is hashed, and only a matching copy is renamed into place (a run cannot swap the file between check and copy, its
sandbox is gone by now anyway). Existing files are never replaced. Links, SNAPSHOT versions, resolver bookkeeping,
oversized files and anything outside ``groupId/artifactId/version/file`` are skipped.

Each call writes one line to state/stats.jsonl: files the run downloaded (fewer = more hits in the owner's tail or the
shared tail), promoted, refused by reason, layer size. Eviction is by version, not by size: ``enforce_versions`` keeps
the newest N versions of every artifact (groupId/artifactId) and removes older version directories, so the layer holds
"what current projects build against" and its size follows from that. ``enforce_quota`` (oldest-admitted first) stays
as an optional hard cap, off unless the caller sets one. Neither can use "least recently used": reads inside gVisor do
not update atime on the host.

Everything here runs in the scheduler (same-host finisher, or the owner helper after it dropped to the sandbox uid),
never in a sandbox. Standard library only.
"""
from __future__ import annotations

import contextlib
import fcntl
import functools
import hashlib
import json
import os
import pathlib
import re
import shutil
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

LAYER_DIR = "_depcache"
MAVEN = "m2"
STATE = "state"
SKIP_SUFFIXES = (".lastUpdated", ".part", ".lock", ".tmp", ".sha1", ".sha256", ".sha512", ".md5", ".asc")
SKIP_NAMES = ("_remote.repositories", "resolver-status.properties", "maven-metadata.xml")
MAX_FILE = int(os.environ.get("SANDBOX_DEPCACHE_MAX_FILE", str(512 * 2**20)))
FETCH_TIMEOUT = float(os.environ.get("SANDBOX_DEPCACHE_FETCH_TIMEOUT", "10"))
MAX_CHECKS = int(os.environ.get("SANDBOX_DEPCACHE_MAX_CHECKS", "4000"))  # checksum fetches per call (bounded finish)
BUDGET_SECS = float(os.environ.get("SANDBOX_DEPCACHE_BUDGET_SECS", "300"))  # whole checksum phase per call


def layer_root(data_root: str | os.PathLike) -> pathlib.Path:
    return pathlib.Path(data_root) / LAYER_DIR


def maven_dir(data_root: str | os.PathLike) -> pathlib.Path:
    return layer_root(data_root) / MAVEN


def _state(data_root) -> pathlib.Path:
    d = layer_root(data_root) / STATE
    d.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(d, 0o700)
    return d


def ensure(data_root: str | os.PathLike) -> pathlib.Path | None:
    """Create the layer (world-readable; owned by root when this runs as root). Sandboxes only ever get it as a
    read-only mount; that mount, not file ownership, is what keeps runs from writing it. The helper creates and
    writes the layer and its state dir with its own (dropped) uid, so a layer pre-created by another uid must stay
    writable by it; otherwise this raises OSError and the caller runs without the layer. Returns the Maven dir, or
    None when the layer path is a link (never mounted, never written through)."""
    root = layer_root(data_root)
    for d in (root, root / MAVEN):
        if d.is_symlink():
            return None
        d.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):  # not root / not the owner: the layer stays as it is
            os.chown(d, 0, 0, follow_symlinks=False)
        with contextlib.suppress(OSError):
            os.chmod(d, 0o755)
    _state(data_root)
    return root / MAVEN


def mirror_url(env=None) -> str:
    """Where checksums come from: the site's Maven mirror (anonymous). Empty = nothing is ever promoted."""
    e = os.environ if env is None else env
    return str(e.get("SANDBOX_DEPCACHE_MAVEN_MIRROR") or e.get("SANDBOX_PKG_MAVEN_MIRROR_URL") or "").rstrip("/")


def tail_option(own_tail: str, shared_tail: str) -> str:
    """The value of -Dmaven.repo.local.tail: the owner's own tail first, then the shared one."""
    return ",".join(t for t in (own_tail, shared_tail) if t)


def _linked(p: pathlib.Path, base: pathlib.Path) -> bool:
    cur = base
    if cur.is_symlink():
        return True
    for part in p.relative_to(base).parts:
        cur = cur / part
        if cur.is_symlink():
            return True
    return False


def _candidates(card_m2: pathlib.Path):
    """(relative path, absolute path) of plain files under card_m2 that look like released Maven artifacts."""
    if not card_m2.is_dir() or card_m2.is_symlink():
        return
    for root, dirs, files in os.walk(card_m2):
        dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(root, d)) and not d.startswith(".")]
        rel_root = pathlib.PurePosixPath(os.path.relpath(root, card_m2))
        for fn in files:
            rel = rel_root / fn
            yield rel, pathlib.Path(root) / fn


def _reason_to_skip(rel: pathlib.PurePosixPath, src: pathlib.Path) -> str:
    fn = rel.name
    if fn.startswith(".") or fn.endswith(SKIP_SUFFIXES) or fn in SKIP_NAMES:
        return "bookkeeping"
    parts = rel.parts
    if len(parts) < 4 or any(p in ("", ".", "..") for p in parts):
        return "layout"  # groupId path / artifactId / version / file
    version, artifact = parts[-2], parts[-3]
    if "SNAPSHOT" in version:
        return "snapshot"
    if not fn.startswith(f"{artifact}-{version}"):
        return "layout"
    try:
        st = os.lstat(src)
    except OSError:
        return "gone"
    if not os.path.isfile(src) or os.path.islink(src):
        return "not_a_file"
    if st.st_size > MAX_FILE:
        return "too_large"
    return ""


def _fetch_once(url: str, timeout: float) -> str | None:
    req = urllib.request.Request(url + ".sha1", headers={"User-Agent": "sandbox-depcache"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 (http(s) mirror from config)
            body = r.read(256).decode("ascii", "replace").strip()
    except Exception:  # noqa: BLE001  any failure for this one URL (incl. http.client.InvalidURL) = no checksum
        return None
    word = body.split()[0].lower() if body else ""
    return word if len(word) == 40 and all(c in "0123456789abcdef" for c in word) else None


def _fetch_sha1(url: str, deadline: float | None = None) -> str | None:
    """The mirror's published SHA-1 for url, None when there is none (404, auth required, garbage, timeout).
    ``deadline`` (time.monotonic()) bounds the whole request: connect, headers, chunk framing and body. The request
    runs in a daemon thread and is abandoned at the deadline (a mirror that trickles bytes keeps only that thread,
    and the caller sends no further request once the phase budget is spent)."""
    if deadline is None:
        return _fetch_once(url, FETCH_TIMEOUT)
    left = deadline - time.monotonic()
    if left <= 0:
        return None
    box: list = []
    t = threading.Thread(target=lambda: box.append(_fetch_once(url, min(FETCH_TIMEOUT, left))), daemon=True)
    t.start()
    t.join(left)
    return box[0] if box else None


_FETCH_SHA1 = _fetch_sha1  # the real one (promote_maven passes it the deadline; a replacement gets the URL only)


def _sha1(path: pathlib.Path) -> str:
    h = hashlib.sha1()  # noqa: S324 (Maven repository checksum, compared with the mirror's)
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def promote_maven(data_root: str | os.PathLike, card_m2: pathlib.Path, mirror: str | None = None,
                  fetch=None, owner: str = "", run: str = "") -> dict:
    """After a run: copy the released artifacts its card cache downloaded into the shared tail, each one only if its
    copy matches the checksum the site mirror publishes. Checksums and copies happen outside the host lock (bounded
    by MAX_CHECKS and BUDGET_SECS); only the final renames are serialised per host (flock, real kernel). Never raises
    for a single file; returns counts and writes one stats line (except when the layer path is a link)."""
    mirror = mirror_url() if mirror is None else mirror.rstrip("/")
    deadline = time.monotonic() + BUDGET_SECS
    if fetch is None:
        real = _fetch_sha1
        fetch = (lambda u: real(u, deadline)) if real is _FETCH_SHA1 else real  # tests may replace the module's fetch
    # downloaded: released artifacts the run fetched itself (its tails did not have them): fewer = more hits
    out: dict = {"card_files": 0, "downloaded": 0, "promoted": 0, "existed": 0, "bytes": 0, "refused": {}}
    dest = ensure(data_root)
    if dest is None:
        return {**out, "reason": "layer_is_link"}  # nothing safe to write a stats line into
    t0 = time.time()

    def done(reason: str = "") -> dict:
        if reason:
            out["reason"] = reason
        out["secs"] = round(time.time() - t0, 2)
        _stat_line(data_root, {"ev": "promote", "owner": owner, "run": run, **out})
        return out

    if not mirror:
        return done("no_mirror")
    if not card_m2.is_dir() or card_m2.is_symlink():
        return done("no_card_cache")
    if not mirror.startswith(("http://", "https://")):
        return done("bad_mirror")

    def refuse(why: str):
        out["refused"][why] = out["refused"].get(why, 0) + 1

    # 1) without the host lock (network and copying can be slow; other owners' promotions and quota must not wait):
    #    fetch the mirror's checksum, copy the file into the never-mounted state dir, hash the COPY.
    staged: list[tuple[pathlib.PurePosixPath, pathlib.Path]] = []
    state = _state(data_root)
    try:
        _stage(card_m2, dest, state, mirror, fetch, out, refuse, staged, t0)
        _commit(data_root, dest, staged, out, refuse)
    finally:  # whatever happened, nothing staged stays behind in the state dir
        for _rel, tmp in staged:
            with contextlib.suppress(OSError):
                tmp.unlink()
    return done()


def _stage(card_m2, dest, state, mirror, fetch, out, refuse, staged, t0) -> None:
    checks = 0
    for rel, src in _candidates(card_m2):
        out["card_files"] += 1
        why = _reason_to_skip(rel, src)
        if why:
            if why != "bookkeeping":
                refuse(why)
            continue
        out["downloaded"] += 1
        if _linked(src, card_m2):
            refuse("link")
            continue
        dst = dest / rel
        if dst.exists() or dst.is_symlink():
            out["existed"] += 1
            continue
        if checks >= MAX_CHECKS:
            refuse("check_budget")
            continue
        if time.time() - t0 > BUDGET_SECS:
            refuse("time_budget")
            continue
        try:
            url = f"{mirror}/{urllib.parse.quote(str(rel))}"
        except UnicodeError:  # a name that is not valid text (a run can create one): never admitted
            refuse("bad_name")
            continue
        checks += 1
        want = fetch(url)
        if not want:
            refuse("no_mirror_checksum")  # private / per-owner / absent from the mirror: stays in the owner's tail
            continue
        tmp = state / f"in-{os.getpid()}-{out['card_files']}"
        try:
            fd = os.open(src, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(fd, "rb") as fin, open(tmp, "xb") as fout:
                shutil.copyfileobj(fin, fout, 1 << 20)
            if _sha1(tmp) != want:
                refuse("checksum_mismatch")
                tmp.unlink(missing_ok=True)
                continue
            os.chmod(tmp, 0o444)
        except OSError:
            refuse("io")
            with contextlib.suppress(OSError):
                tmp.unlink()
            continue
        except BaseException:  # interrupted mid-copy: this copy is not in ``staged`` yet, remove it here
            with contextlib.suppress(OSError):
                tmp.unlink()
            raise
        staged.append((rel, tmp))


def _commit(data_root, dest, staged, out, refuse) -> None:
    # 2) under the host lock: re-check, create directories (never through a link), record the admission, rename in.
    #    The admission is recorded BEFORE the rename, so a version the layer holds is always one quota can evict.
    with _locked(data_root):
        for rel, tmp in staged:
            dst = dest / rel
            try:
                if dst.exists() or dst.is_symlink():
                    out["existed"] += 1
                    continue
                par = dest
                for part in rel.parts[:-1]:
                    par = par / part
                    if par.is_symlink():
                        raise IsADirectoryError("link in the layer")
                    if not par.exists():
                        par.mkdir(mode=0o755)
                _admitted(data_root, rel)
                os.replace(tmp, dst)
            except IsADirectoryError:
                refuse("link")
                continue
            except OSError:
                refuse("io")
                continue
            out["promoted"] += 1
            out["bytes"] += dst.stat().st_size


@contextlib.contextmanager
def _locked(data_root):
    fd = os.open(_state(data_root) / "layer.lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _admitted(data_root, rel: pathlib.PurePosixPath) -> None:
    """Version directory -> first admission time (for quota eviction), appended."""
    vdir = str(rel.parent)
    with open(_state(data_root) / "admitted.jsonl", "a") as f:
        f.write(json.dumps({"t": round(time.time(), 3), "dir": vdir}) + "\n")


def _stat_line(data_root, rec: dict) -> None:
    with open(_state(data_root) / "stats.jsonl", "a") as f:
        f.write(json.dumps({"t": time.strftime("%Y-%m-%dT%H:%M:%S%z"), **rec}, ensure_ascii=False) + "\n")


_VSPLIT = re.compile(r"[.\-_+]")
_QUALIFIER = {"alpha": -5, "a": -5, "beta": -4, "b": -4, "milestone": -3, "m": -3, "rc": -2, "cr": -2, "snapshot": -1,
              "": 0, "ga": 0, "final": 0, "release": 0, "sp": 1}


def _vparts(v: str) -> list[tuple]:
    out = []
    for part in _VSPLIT.split(v.lower()):
        m = re.fullmatch(r"([a-z]*)(\d*)", part)
        if part.isdigit():
            out.append((1, int(part), ""))
        elif m and m.group(1) in _QUALIFIER:
            out.append((0, _QUALIFIER[m.group(1)], m.group(2).zfill(9)))
        elif m:
            out.append((0, 2, m.group(1) + "\0" + m.group(2).zfill(9)))  # SR8 < SR12
        else:
            out.append((0, 2, part))
    return out


def _vcmp(a: str, b: str) -> int:
    """Close to Maven's ComparableVersion for the cases that matter here: numeric parts compare as numbers
    (1.10 > 1.9), a missing part counts as 0 / \"release\" (1.0 == 1.0.0), a pre-release qualifier sorts before the
    release (1.0-RC1 < 1.0 < 1.0.1), unknown words after it. A misjudged pair only decides which of two near versions
    is kept; never which file is trusted."""
    pa, pb = _vparts(a), _vparts(b)
    for i in range(max(len(pa), len(pb))):
        x = pa[i] if i < len(pa) else None
        y = pb[i] if i < len(pb) else None
        if x is None:
            x = (1, 0, "") if y[0] == 1 else (0, 0, "")
        if y is None:
            y = (1, 0, "") if x[0] == 1 else (0, 0, "")
        if x != y:
            return -1 if x < y else 1
    return 0


version_key = functools.cmp_to_key(_vcmp)


def enforce_versions(data_root: str | os.PathLike, keep: int) -> dict:
    """Keep the newest ``keep`` versions of every artifact the layer admitted; remove older version directories.
    Only directories this module admitted are ever removed (admitted.jsonl), never through a link. keep <= 0 = off."""
    dest = maven_dir(data_root)
    out = {"kept_per_artifact": keep, "evicted_dirs": 0, "evicted_bytes": 0}
    if keep <= 0 or not dest.is_dir() or dest.is_symlink():
        return out
    with _locked(data_root):
        order = _admission_order(data_root)
        by_ga: dict[str, list[str]] = {}
        for vdir in order:
            ga, _sep, ver = vdir.rpartition("/")
            if ga and (dest / vdir).is_dir():
                by_ga.setdefault(ga, []).append(ver)
        for ga, vers in by_ga.items():
            if len(vers) <= keep:
                continue
            vers.sort(key=lambda v: (version_key(v), order[f"{ga}/{v}"]), reverse=True)
            for ver in vers[keep:]:
                p = dest / ga / ver
                if _linked(p, dest):
                    continue
                n = du_bytes(p)
                shutil.rmtree(p, ignore_errors=True)
                out["evicted_dirs"] += 1
                out["evicted_bytes"] += n
        _rewrite_admitted(data_root, order)
    if out["evicted_dirs"]:
        _stat_line(data_root, {"ev": "versions", **out})
    return out


def _admission_order(data_root) -> dict[str, float]:
    order: dict[str, float] = {}
    with contextlib.suppress(OSError):
        for line in (_state(data_root) / "admitted.jsonl").read_text().splitlines():
            with contextlib.suppress(ValueError, KeyError, TypeError):
                r = json.loads(line)
                order.setdefault(str(r["dir"]), float(r["t"]))
    return order


def _rewrite_admitted(data_root, order: dict[str, float]) -> None:
    dest = maven_dir(data_root)
    log = _state(data_root) / "admitted.jsonl"
    kept = {k: v for k, v in order.items() if (dest / k).is_dir()}
    tmp = log.with_suffix(".tmp")
    tmp.write_text("".join(json.dumps({"t": t, "dir": d}) + "\n" for d, t in sorted(kept.items(), key=lambda kv: kv[1])))
    os.replace(tmp, log)


def du_bytes(p: pathlib.Path) -> int:
    total = 0
    for root, dirs, files in os.walk(p):
        dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(root, d))]
        for fn in files:
            with contextlib.suppress(OSError):
                total += os.lstat(os.path.join(root, fn)).st_size
    return total


def enforce_quota(data_root: str | os.PathLike, quota_bytes: int, low_water: float = 0.9) -> dict:
    """Evict whole version directories, oldest admitted first, until the layer is under low_water * quota.
    A version directory removed while a sandbox reads it: the reader keeps its open files, Maven then falls back to
    the mirror for what is missing."""
    dest = maven_dir(data_root)
    out = {"bytes": 0, "evicted_dirs": 0, "evicted_bytes": 0}
    if not quota_bytes or not dest.is_dir() or dest.is_symlink():
        return out
    with _locked(data_root):
        used = du_bytes(dest)
        out["bytes"] = used
        if used <= quota_bytes:
            return out
        order = _admission_order(data_root)
        target = int(quota_bytes * low_water)
        for vdir, _t in sorted(order.items(), key=lambda kv: kv[1]):
            if used <= target:
                break
            p = dest / vdir
            if _linked(p, dest) if p.exists() else True:
                continue
            n = du_bytes(p)
            shutil.rmtree(p, ignore_errors=True)
            used -= n
            out["evicted_dirs"] += 1
            out["evicted_bytes"] += n
        _rewrite_admitted(data_root, order)
        out["bytes"] = used
    _stat_line(data_root, {"ev": "quota", **out})
    return out


def usage(data_root: str | os.PathLike) -> dict:
    dest = maven_dir(data_root)
    files = 0
    if dest.is_dir() and not dest.is_symlink():
        for _r, dirs, fs in os.walk(dest):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            files += len(fs)
    return {"files": files, "bytes": du_bytes(dest) if dest.is_dir() else 0}
