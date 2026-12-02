"""Remove the symlinks in an owner's directory that lead out of it (run after each run of that owner).

A sandbox may create any symlink in the directories it mounts read-write (environment volume, shared area, per-run
caches, git store work trees). Inside the sandbox a link to another owner's host path leads nowhere (it is not
mounted), but the link stays on the host after the run, where host-side processes see it: a process that follows it
would read or change another owner's files. Every host-side walker of the platform already refuses to follow links;
this removes the links themselves, so a future walker that forgets cannot be led anywhere.

Rule, per link, judged on the link text (never resolved by following links):
  * relative: joined with the directory the link sits in and normalised; kept when the result stays inside the owner
    root, removed when it climbs out (``../../<other owner>/...``). A sandbox cannot climb out of a mount with ``..``,
    so such a link was never usable inside the sandbox either. The kernel applies ``..`` to where a link points, not
    to the link's own path: a ``..`` after a component that is itself a link (``a -> b/../../x`` with ``b -> /usr/bin``)
    can leave the owner while the text looks inside, so that is removed too (each component is checked with lstat,
    stopping at the first link).
  * absolute: removed when it holds a ``..`` segment (the same trick through a link outside the owner); else kept when
    it is inside the owner root or inside one of the caller's ``keep`` prefixes, removed otherwise. ``keep`` is the caller's list of paths that mean something inside its
    sandboxes and nothing on the host's data roots: the image's system directories (``/usr/``, ``/etc/``, ...),
    the owner's own mount points as the sandbox sees them, the owner root as other host-side views see it. An exact
    entry (no trailing slash, e.g. ``/dev/null``) matches that path and anything below it.
Deny mode (``deny`` given), for a directory that also holds the user's own files (a git checkout reused by the next
run): a link is removed only when it leads out of ``root`` into one of the ``deny`` prefixes (the host's data roots,
other runs' directories) or uses ``..`` through a link; every other link (``/opt/tool``, a repository's own
``../shared``) is the user's and stays, whatever ``keep`` says.
A chain (``a -> b -> elsewhere``) is cut at the link that leaves. ``start`` sweeps only a sub-tree of ``root`` (a run's
work directory) while judging against ``root``. ``skip``: directory names not descended into (default none).

Race-free against a sandbox of the same owner still running: the walk goes by directory file descriptors
(``os.fwalk``, never following a link), each link is read and removed relative to the descriptor of the directory it
was found in, and an entry that changed between the check and the removal is left alone. Links that stay inside the
owner (a concurrent run's ``venv/bin/python -> python3``, ``current -> 21.0.5``) are never touched.

Every removal is audited: one JSON line per sweep (counts, and up to ``AUDIT_MAX`` removed entries with their link
text) appended to ``audit`` (a file outside every sandbox mount, e.g. ``<owner>/env-state/link-sweep.jsonl``).
"""
from __future__ import annotations

import json
import os
import posixpath
import stat
import time

AUDIT_MAX = 200


def _norm(p: str) -> str:
    p = posixpath.normpath(p)
    return "/" + p.lstrip("/") if p.startswith("/") else p


def _inside(path: str, prefix: str) -> bool:
    prefix = prefix.rstrip("/") or "/"
    return prefix == "/" or path == prefix or path.startswith(prefix + "/")


def verdict(link_dir: str, text: str, root: str, keep: tuple[str, ...] | list[str] = (), *,
            deny: tuple[str, ...] | list[str] | None = None, lstat_links: bool = True) -> str:
    """'keep' or a removal reason for a link at ``<link_dir>/<name> -> text`` under owner ``root``.
    ``lstat_links``: check whether a component before a ``..`` is a link (needs ``link_dir`` to be a real path)."""
    root = _norm(root)
    if not text:
        return "empty"
    parts = text.split("/")
    if text.startswith("/"):
        if ".." in parts:
            return "absolute_dotdot"
        t = _norm(text)
        if _inside(t, root):
            return "keep"
        if deny is not None:
            return "absolute_denied" if any(_inside(t, _norm(d)) for d in deny if d) else "keep"
        if any(_inside(t, _norm(k)) for k in keep if k):
            return "keep"
        return "absolute_outside"
    cur, through_link = _norm(link_dir), False
    for i, part in enumerate(parts):
        if part in ("", "."):
            continue
        if part == "..":
            if through_link:
                return "relative_dotdot_via_link"
            cur = posixpath.dirname(cur) or "/"
            continue
        cur = posixpath.join(cur, part)
        if lstat_links and not through_link and i < len(parts) - 1 and os.path.islink(cur):
            through_link = True  # its target decides where a later ".." goes; never looked up further
    t = _norm(cur)
    if _inside(t, root):
        return "keep"
    if deny is not None:
        return "relative_denied" if any(_inside(t, _norm(d)) for d in deny if d) else "keep"
    return "relative_escape"


def sweep(root: str | os.PathLike, keep: tuple[str, ...] | list[str] = (), *, start: str | os.PathLike | None = None,
          deny: tuple[str, ...] | list[str] | None = None, skip: tuple[str, ...] = (), audit: str | os.PathLike | None = None, ref: str = "", dry_run: bool = False,
          max_entries: int = 2_000_000) -> dict:
    """Remove links under ``start`` (default ``root``) that lead out of ``root`` (see the module docstring)."""
    root_s = _norm(os.fspath(root))
    start_s = _norm(os.fspath(start)) if start is not None else root_s
    if not _inside(start_s, root_s):
        return {"root": root_s, "start": start_s, "links": 0, "kept": 0, "removed": 0, "errors": 0, "entries": 0,
                "dry_run": dry_run, "reason": "start_outside_root"}
    t0 = time.time()
    out: dict = {"root": root_s, "links": 0, "kept": 0, "removed": 0, "errors": 0, "entries": 0, "dry_run": dry_run}
    removed: list[dict] = []
    if start_s != root_s:
        out["start"] = start_s
    try:
        top = os.lstat(start_s)
    except OSError:
        out["reason"] = "no_root"
        return out
    if not stat.S_ISDIR(top.st_mode):
        out["reason"] = "root_not_a_directory"  # a link or a file where the directory should be: never walked
        return out
    # fwalk(follow_symlinks=False) lists a link to a directory among the directory names but never descends into it
    for dirpath, dirnames, filenames, dfd in os.fwalk(start_s, follow_symlinks=False):
        for name in list(dirnames) + filenames:
            out["entries"] += 1
            if out["entries"] > max_entries:
                out["truncated"] = True
                break
            try:
                st1 = os.stat(name, dir_fd=dfd, follow_symlinks=False)
            except OSError:
                continue
            if not stat.S_ISLNK(st1.st_mode):
                continue
            out["links"] += 1
            try:
                text = os.readlink(name, dir_fd=dfd)
            except OSError:
                out["errors"] += 1
                continue
            why = verdict(_norm(dirpath), text, root_s, keep, deny=deny)
            if why == "keep":
                out["kept"] += 1
                continue
            rel = posixpath.relpath(posixpath.join(_norm(dirpath), name), root_s)
            rec = {"path": rel, "target": text[:300], "why": why}
            if not dry_run:
                try:
                    st2 = os.stat(name, dir_fd=dfd, follow_symlinks=False)
                    if not stat.S_ISLNK(st2.st_mode) or (st2.st_ino, st2.st_dev) != (st1.st_ino, st1.st_dev) \
                            or os.readlink(name, dir_fd=dfd) != text:
                        out["errors"] += 1
                        rec["error"] = "changed"
                        removed.append(rec) if len(removed) < AUDIT_MAX else None
                        continue
                    os.unlink(name, dir_fd=dfd)
                except OSError as exc:
                    out["errors"] += 1
                    rec["error"] = type(exc).__name__
                    removed.append(rec) if len(removed) < AUDIT_MAX else None
                    continue
            out["removed"] += 1
            if len(removed) < AUDIT_MAX:
                removed.append(rec)
        if out.get("truncated"):
            break
        if skip:
            dirnames[:] = [d for d in dirnames if d not in skip]
    out["secs"] = round(time.time() - t0, 3)
    out["removed_entries"] = removed
    if audit and (removed or out["errors"]):
        try:
            os.makedirs(os.path.dirname(os.fspath(audit)), exist_ok=True)
            fd = os.open(os.fspath(audit), os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "a") as f:
                f.write(json.dumps({"t": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "ev": "link_sweep", "ref": ref,
                                    **out}, ensure_ascii=False) + "\n")
        except OSError as exc:
            out["audit_error"] = type(exc).__name__
    return out


def _cli(argv: list[str]) -> int:
    """link_sweep.py <owner dir> [--start SUBDIR] [--keep PREFIX ...] [--deny PREFIX ...] [--audit FILE] [--ref REF] [--dry-run]
    One JSON line on stdout. Also for a restored cold-store copy: point it at the restored owner dir."""
    import argparse
    ap = argparse.ArgumentParser(prog="link_sweep.py")
    ap.add_argument("root")
    ap.add_argument("--start", default=None)
    ap.add_argument("--keep", action="append", default=[])
    ap.add_argument("--deny", action="append", default=None)
    ap.add_argument("--audit", default=None)
    ap.add_argument("--ref", default="manual")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    res = sweep(a.root, tuple(a.keep), start=a.start, deny=a.deny, audit=a.audit, ref=a.ref, dry_run=a.dry_run)
    print(json.dumps(res, ensure_ascii=False))
    return 0 if not res["errors"] else 1


if __name__ == "__main__":
    import sys
    sys.exit(_cli(sys.argv[1:]))
