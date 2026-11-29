#!/usr/bin/env python3
"""Move per-Agent data dirs to the owner layout.

  <agent-data>/<agent>/            ->  <agent-data>/owners/agent/<agent>/
  <agent-data>/<agent>             <-  relative symlink "owners/agent/<agent>" (old paths keep working one version)

A rename on the same filesystem: inodes stay, so a Pod that is already running keeps its mounts. Still run it only
when the lab is idle (no sandbox Pod, no card dir in flight), because a launcher between "resolve dir" and "create
Pod" would hand k3s the old path (it would still work through the link, but the check keeps the audit simple).

  owner_migrate.py plan     [--data <agent-data>]               read only: what would move, what is refused, sizes
  owner_migrate.py apply    [--data ...] --backup <dir> [--only a,b] [--force-busy]
                                1. tar every <agent>/env-state/ into <backup>/env-state-<ts>.tar (+ sha256)
                                2. per Agent: rename + symlink, then read back (link target, same inode)
  owner_migrate.py rollback [--data ...] [--only a,b]           undo: remove the link, rename back

Every apply / rollback appends one JSON line to <agent-data>/_audit/owner-migrate.jsonl.
Exit codes: 0 ok, 2 usage, 3 refused (busy), 4 a step failed (that Agent left as it was).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import sys
import tarfile
import time

HERE = pathlib.Path(__file__).resolve().parent  # sandbox_platform/owners/: owner.py is next to this file
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import owner as owner_mod  # noqa: E402

# A legacy Agent dir has at least one of these, or a git store (a direct sub-directory with a .git); stray dirs someone
# made by hand are skipped.
MARKERS = ("env", "env-state", "cards", "cli-runs", "shared", "finisher.jsonl", "cli-launcher.jsonl")


def _has_store(d: pathlib.Path) -> bool:
    try:
        return any(c.is_dir() and not c.is_symlink() and (c / ".git").exists() for c in d.iterdir())
    except OSError:
        return False


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def _audit(root: pathlib.Path, rec: dict) -> None:
    p = root / "_audit" / "owner-migrate.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def _in_flight(agent_dir: pathlib.Path) -> list[str]:
    """Card dirs whose launcher passed the env gate and whose finisher has not removed them yet (same rule as
    agent_reset.reset)."""
    cards = agent_dir / "cards"
    if not cards.is_dir():
        return []
    return sorted(x.name for x in cards.iterdir() if (x / "env-gate-passed").exists())


def _size(p: pathlib.Path) -> int:
    total = 0
    for r, _d, fs in os.walk(p):
        for f in fs:
            try:
                total += os.lstat(os.path.join(r, f)).st_size
            except OSError:
                pass
    return total


def scan(root: pathlib.Path, only: set[str] | None = None, sizes: bool = False) -> list[dict]:
    out = []
    for entry in sorted(root.iterdir()):
        name = entry.name
        if name in owner_mod.RESERVED or name.startswith(".") or (only and name not in only):
            continue
        rec: dict = {"agent": name}
        new = root / owner_mod.OWNERS_DIR / owner_mod.AGENT / name
        if entry.is_symlink():
            tgt = os.readlink(entry)
            rec["state"] = "migrated" if tgt == f"{owner_mod.OWNERS_DIR}/{owner_mod.AGENT}/{name}" and new.is_dir() \
                else "foreign_link"
            rec["link"] = tgt
        elif not entry.is_dir():
            rec["state"] = "not_a_dir"
        elif not any((entry / m).exists() for m in MARKERS) and not _has_store(entry):
            rec["state"] = "not_an_agent_dir"
        else:
            try:
                owner_mod.agent(name)
            except ValueError as exc:
                rec.update(state="bad_name", error=str(exc))
                out.append(rec)
                continue
            if new.exists() or new.is_symlink():
                rec["state"] = "conflict"  # both layouts present: never merge automatically
            else:
                rec["state"] = "todo"
            rec["in_flight"] = _in_flight(entry)
            if sizes:
                rec["bytes"] = _size(entry)
                rec["env_state_bytes"] = _size(entry / "env-state")
        out.append(rec)
    return out


def backup_env_state(root: pathlib.Path, agents: list[str], dest: pathlib.Path) -> dict:
    dest.mkdir(parents=True, exist_ok=True)
    tar_path = dest / f"env-state-{time.strftime('%Y%m%dT%H%M%S')}.tar"
    n = 0
    with tarfile.open(tar_path, "w") as tf:
        for a in agents:
            st = root / a / "env-state"
            if st.is_dir() and not st.is_symlink():
                tf.add(str(st), arcname=f"{a}/env-state", recursive=True)
                n += 1
    h = hashlib.sha256()
    with open(tar_path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    (tar_path.with_suffix(".tar.sha256")).write_text(f"{h.hexdigest()}  {tar_path.name}\n")
    # read back: the tar lists every Agent's env-state
    with tarfile.open(tar_path) as tf:
        names = {m.name.split("/", 1)[0] for m in tf.getmembers()}
    missing = [a for a in agents if (root / a / "env-state").is_dir() and a not in names]
    return {"tar": str(tar_path), "sha256": h.hexdigest(), "agents": n, "bytes": tar_path.stat().st_size,
            "missing_in_tar": missing}


def _mkdirs_like_root(root: pathlib.Path, d: pathlib.Path) -> None:
    """mkdir -p owners/<kind>, owned like <agent-data> itself: the scheduler (not root) creates new owner dirs there.
    Run as root on the host, plain mkdir would leave owners/ root-owned and every new Agent's first card would fail."""
    st = os.stat(root)
    rel = d.relative_to(root)
    cur = root
    for part in rel.parts:
        cur = cur / part
        if not cur.exists():
            cur.mkdir(mode=0o755)
            try:
                os.chown(cur, st.st_uid, st.st_gid)
            except PermissionError:
                pass


def migrate_one(root: pathlib.Path, name: str) -> dict:
    old = root / name
    new = root / owner_mod.OWNERS_DIR / owner_mod.AGENT / name
    ino = os.lstat(old).st_ino
    _mkdirs_like_root(root, new.parent)
    os.rename(old, new)
    try:
        os.symlink(f"{owner_mod.OWNERS_DIR}/{owner_mod.AGENT}/{name}", old)
        st = os.stat(root)
        try:
            os.lchown(old, st.st_uid, st.st_gid)
        except PermissionError:
            pass
    except OSError:
        os.rename(new, old)  # put it back exactly as it was
        raise
    ok = os.lstat(new).st_ino == ino and old.is_symlink() and os.stat(old).st_ino == ino
    return {"agent": name, "ok": ok, "inode": ino, "new": str(new)}


def rollback_one(root: pathlib.Path, name: str) -> dict:
    old = root / name
    new = root / owner_mod.OWNERS_DIR / owner_mod.AGENT / name
    if not (old.is_symlink() and new.is_dir() and not new.is_symlink()):
        return {"agent": name, "ok": False, "error": "not in migrated state"}
    old.unlink()
    os.rename(new, old)
    return {"agent": name, "ok": old.is_dir() and not old.is_symlink()}


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="owner_migrate.py", description=(__doc__ or "").split("\n\n", 1)[0])
    ap.add_argument("cmd", choices=["plan", "apply", "rollback"])
    ap.add_argument("--data", default=os.environ.get("SCHEDULER_AGENT_DATA_ROOT", "/srv/agent-data"))
    ap.add_argument("--only", default="", help="comma-separated Agent names")
    ap.add_argument("--backup", default="", help="apply: directory for the env-state tar (required)")
    ap.add_argument("--force-busy", action="store_true", help="apply even with card dirs in flight (never for Pods)")
    ap.add_argument("--by", default=os.environ.get("USER", "operator"))
    a = ap.parse_args(argv)
    root = pathlib.Path(a.data)
    if not root.is_dir():
        print(json.dumps({"error": f"no such dir {root}"}))
        return 2
    only = {x for x in a.only.split(",") if x} or None

    if a.cmd == "plan":
        rows = scan(root, only, sizes=True)
        print(json.dumps({"data": str(root), "agents": rows,
                          "todo": [r["agent"] for r in rows if r["state"] == "todo"],
                          "busy": [r["agent"] for r in rows if r.get("in_flight")],
                          "refused": [r["agent"] for r in rows if r["state"] in ("conflict", "foreign_link", "bad_name")]},
                         ensure_ascii=False, indent=1))
        return 0

    rec: dict = {"t": _now(), "op": a.cmd, "by": a.by, "data": str(root)}
    if a.cmd == "rollback":
        rows = [r for r in scan(root, only) if r["state"] == "migrated"]
        rec["results"] = [rollback_one(root, r["agent"]) for r in rows]
        _audit(root, rec)
        print(json.dumps(rec, ensure_ascii=False, indent=1))
        return 0 if all(x["ok"] for x in rec["results"]) else 4

    if not a.backup:
        print(json.dumps({"error": "--backup <dir> is required for apply"}))
        return 2
    rows = scan(root, only)
    todo = [r for r in rows if r["state"] == "todo"]
    busy = [r["agent"] for r in todo if r.get("in_flight")]
    if busy and not a.force_busy:
        rec.update(result="refused", busy=busy)
        _audit(root, rec)
        print(json.dumps(rec, ensure_ascii=False, indent=1))
        return 3
    rec["backup"] = backup_env_state(root, [r["agent"] for r in todo], pathlib.Path(a.backup))
    if rec["backup"]["missing_in_tar"]:
        rec.update(result="error", error="env-state backup incomplete, nothing moved")
        _audit(root, rec)
        print(json.dumps(rec, ensure_ascii=False, indent=1))
        return 4
    results = []
    for r in todo:
        try:
            results.append(migrate_one(root, r["agent"]))
        except OSError as exc:
            results.append({"agent": r["agent"], "ok": False, "error": f"{type(exc).__name__}: {exc}"[:300]})
    rec["results"] = results
    rec["skipped"] = [{"agent": r["agent"], "state": r["state"]} for r in rows if r["state"] != "todo"]
    rec["result"] = "ok" if all(x["ok"] for x in results) else "partial"
    _audit(root, rec)
    print(json.dumps(rec, ensure_ascii=False, indent=1))
    return 0 if rec["result"] == "ok" else 4


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
