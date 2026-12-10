"""Restic S3 cold storage (one encrypted repository per owner).

Owners: ``agent`` is an Agent name or an owner key ``<kind>:<id>``.
Agents keep their repository ``<bucket>/<prefix>/<agent>`` (existing snapshots stay where they are); any other owner
kind gets ``<bucket>/<prefix>/owners/<kind>/<id>``.

Code only speaks standard S3 (``s3:<endpoint>/<bucket>/<agent>``) so switching
between S3-compatible stores only changes endpoint + access key.
Restic encrypts all data client-side before upload.
"""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
import subprocess
import time


def repo_key(agent: str) -> str:
    """Path of the owner's repository below bucket/prefix."""
    import owner as owner_mod
    o = owner_mod.parse(agent)
    return o.id if o.kind == owner_mod.AGENT else f"owners/{o.kind}/{o.id}"


def _restic_env(cfg: dict, agent: str) -> dict[str, str]:
    endpoint = cfg["s3_endpoint"].rstrip("/")
    bucket = cfg["s3_bucket"].strip("/")
    prefix = cfg.get("s3_prefix", "").strip("/")
    key = repo_key(agent)
    repo_path = f"{bucket}/{prefix}/{key}" if prefix else f"{bucket}/{key}"
    env = os.environ.copy()
    env["RESTIC_REPOSITORY"] = f"s3:{endpoint}/{repo_path}"
    env["RESTIC_PASSWORD"] = cfg["restic_password"]
    env["AWS_ACCESS_KEY_ID"] = cfg["aws_access_key_id"]
    env["AWS_SECRET_ACCESS_KEY"] = cfg["aws_secret_access_key"]
    env["RESTIC_CACHE_DIR"] = cfg.get("cache_dir", "/tmp/restic-cache")
    if cfg.get("aws_default_region"):
        env["AWS_DEFAULT_REGION"] = cfg["aws_default_region"]
    return env


def ensure_repo(cfg: dict, agent: str, restic_bin: str = "restic") -> None:
    env = _restic_env(cfg, agent)
    chk = subprocess.run([restic_bin, "cat", "config"], env=env, capture_output=True, text=True, timeout=60)
    if chk.returncode == 0:
        return
    init = subprocess.run([restic_bin, "init"], env=env, capture_output=True, text=True, timeout=60)
    if init.returncode != 0 and "already initialized" not in (init.stderr or ""):
        raise RuntimeError(f"restic init failed: {init.stderr.strip()}")


def snapshot_paths(
    cfg: dict,
    agent: str,
    paths: list[str],
    tags: list[str] | None = None,
    restic_bin: str = "restic",
    excludes: list[str] | None = None,
) -> dict:
    """Create a restic snapshot of existing paths for ``agent``. Returns timing + snapshot_id."""
    existing = [p for p in paths if os.path.exists(p)]
    if not existing:
        return {"ok": False, "reason": "no_paths"}
    t0 = time.monotonic()
    ensure_repo(cfg, agent, restic_bin=restic_bin)
    env = _restic_env(cfg, agent)
    cmd = [restic_bin, "backup", "--json"]
    for t in tags or []:
        cmd.extend(["--tag", t])
    for x in excludes or []:
        cmd.extend(["--exclude", x])
    cmd.extend(existing)
    res = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=300)
    elapsed_ms = int((time.monotonic() - t0) * 1000)
    if res.returncode != 0:
        raise RuntimeError(f"restic backup failed ({res.returncode}): {res.stderr.strip()[:400]}")
    summary = {}
    for line in res.stdout.splitlines():
        try:
            obj = json.loads(line)
            if obj.get("message_type") == "summary":
                summary = obj
        except Exception:
            pass
    return {
        "ok": True,
        "agent": agent,
        "snapshot_id": summary.get("snapshot_id", ""),
        "files_new": summary.get("files_new", 0),
        "files_changed": summary.get("files_changed", 0),
        "data_added": summary.get("data_added", 0),
        "elapsed_ms": elapsed_ms,
    }


def restore_snapshot(
    cfg: dict,
    agent: str,
    target_dir: str,
    snapshot_id: str = "latest",
    restic_bin: str = "restic",
    link_root: str | None = None,
    link_keep: tuple[str, ...] = (),
) -> dict:
    """Restore ``snapshot_id`` into empty ``target_dir``.

    restic stores a symlink as a link and restores the same link text (verified with restic 0.14).
    A snapshot of an owner's directories may hold links a sandbox planted (to another owner's host paths) if it was
    taken before the after-run link sweep. ``link_root``: the owner directory as it was backed up (absolute path);
    after the restore every link under ``<target_dir>/<link_root>`` that leads out of that owner directory is removed
    (owners/link_sweep.py, ``link_keep`` = the caller's allowed absolute prefixes; removals in the result and in
    ``<target_dir>/.link-sweep.jsonl``). Without ``link_root`` nothing is checked and the result says so."""
    t0 = time.monotonic()
    pathlib.Path(target_dir).mkdir(parents=True, exist_ok=True)
    env = _restic_env(cfg, agent)
    cmd = [restic_bin, "restore", snapshot_id, "--target", target_dir, "--verify"]
    res = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=300)
    elapsed_ms = int((time.monotonic() - t0) * 1000)
    if res.returncode != 0:
        raise RuntimeError(f"restic restore failed ({res.returncode}): {res.stderr.strip()[:400]}")
    out = {"ok": True, "agent": agent, "snapshot_id": snapshot_id, "target": target_dir, "elapsed_ms": elapsed_ms}
    if link_root:
        import link_sweep
        restored = os.path.join(target_dir, link_root.lstrip("/"))
        # judged against the owner dir where it now is, and where it was (absolute links to the owner's own path)
        sw = link_sweep.sweep(restored, tuple(link_keep) + (link_root,),
                              audit=os.path.join(target_dir, ".link-sweep.jsonl"), ref=f"restore:{snapshot_id}")
        out["link_sweep"] = {k: sw.get(k) for k in ("links", "kept", "removed", "errors", "reason")}
    else:
        out["link_sweep"] = {"skipped": "no link_root: restored links not checked"}
    return out


def dir_sha256_manifest(root: str | pathlib.Path) -> dict[str, str]:
    """Return {relative_posix_path: sha256_hex} for all regular files under root."""
    base = pathlib.Path(root)
    out: dict[str, str] = {}
    for p in sorted(base.rglob("*")):
        if p.is_file() and not p.is_symlink():
            h = hashlib.sha256()
            with open(p, "rb") as f:
                for chunk in iter(lambda: f.read(65536), b""):
                    h.update(chunk)
            out[p.relative_to(base).as_posix()] = h.hexdigest()
    return out
