#!/usr/bin/env python3
"""Reset one owner's environment, keeping its git stores; roll back one run's change to a store; pause store writes.

Run where the owner data root is mounted (the scheduler container, or through the owner helper's ``admin`` op), as
``python3 /opt/sandbox_platform/owners/agent_reset.py ...``. Every command takes an Agent name or any owner key
``<kind>:<id>`` (e.g. ``temporal:ci-build``); data lives in <data>/owners/<kind>/<id>/ (an Agent not migrated yet:
<data>/<agent>/).

  agent_reset.py reset <owner> [--home-only] [--dry-run] [--by <who>] [--reason <text>]
      1. mark <owner>/env-state/resetting (new runs of this owner wait in the launcher until it is gone)
      2. refuse if a sandbox Pod of this owner is still running or a run dir is in flight (--force ignores dirs only)
      3. restic forensic snapshot of what is cleared (everything except .locks; tag kind:agent-env-reset)
      4. empty env/, shared/ and home/ (the directories stay, owned by the sandbox uid); usage/snapshot state reset,
         quarantine kept for forensics. --home-only: only home/ (the persistent HOME: a broken dotfile or tool
         config one run left behind), env/ and shared/ untouched
      5. verify every git store of the owner (any sub-directory with a .git) kept its HEAD and file hashes
      Every run (dry or not) appends one JSON line to <data>/_audit/agent-reset.jsonl and <owner>/env-state/reset.jsonl.

  agent_reset.py store-rollback <owner> --card <REF> [--store <name>] [--dry-run] [--by <who>] [--reason <text>]
      Restore every unit the run REF changed in the store to its version right before that run (the run commit's
      parent), as one new commit on main ("<tag>-rollback(REF): ..."). History stays; later commits that touched the
      same units are listed in the result (their changes to those units are undone too, on purpose: they may have
      built on the bad version). Uses the same per-owner lock as the store's writers. The result's
      ``republish_followup`` lists what a registry that mirrors the store would have to delete or republish.

  agent_reset.py store-freeze <owner> [--store <name>] [--dry-run] [--by <who>] [--reason <text>]
  agent_reset.py store-unfreeze <owner> [--store <name>] [--dry-run] [--by <who>] [--reason <text>]
      Pause / resume writes to the store: owner_git.commit_unit refuses and reverts while the marker is there; what
      else a freeze stops is the caller's business (it reads owner_git.is_frozen). Use it before a store-rollback when
      a bad change keeps coming back. No automatic revert or freeze: `git log` of the store shows which run changed what.

  --store: a store name registered in SANDBOX_STORE_LAYOUTS (owner_git.registered); may be left out when exactly one
  is registered. The registry may also map older command names onto these (``"_aliases": {"<old>": [argv...]}``).

  agent_reset.py sys-image show|rollback|rebuild <owner> [--by <who>] [--reason <text>]
      show: the owner's image pointer and package list. rollback: point the owner back at its previous image and pause
      rebuilds (new runs start from that image at once). rebuild: clear the pause/last failure and bring the image
      up to the list now (full rebuild from the base when entries were removed).
  agent_reset.py sys-pkg remove <owner> <pkg>... [--by <who>] [--reason <text>]
      drop every line of those packages from the owner's list (audited in env-state/sys-packages.removed.jsonl);
      follow with `sys-image rebuild`.

Exit codes: 0 ok, 2 usage/not found, 3 refused (busy), 4 snapshot failed (nothing cleared), 5 verify failed,
6 conflict (only with refuse_on_later).
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import pathlib
import shutil
import subprocess
import sys
import time

HERE = pathlib.Path(__file__).resolve().parent  # sandbox_platform/owners/: everything it uses is here
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import agent_env  # noqa: E402
import cold_store  # noqa: E402
import owner as owner_mod  # noqa: E402
import owner_git  # noqa: E402

RESET_MARKER = "resetting"
AGENT_RE = owner_mod.ID_RE


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def _data_root() -> pathlib.Path:
    return pathlib.Path(os.environ.get("SCHEDULER_AGENT_DATA_ROOT", "/srv/agent-data"))


def _audit(root: pathlib.Path, agent_root: pathlib.Path, rec: dict) -> None:
    line = json.dumps(rec, ensure_ascii=False) + "\n"
    for p in (root / "_audit" / "agent-reset.jsonl", agent_root / "env-state" / "reset.jsonl"):
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a") as f:
            f.write(line)
        try:
            os.chmod(p, 0o600)
        except OSError:
            pass


def _tree_stats(p: pathlib.Path) -> dict:
    files = bytes_ = 0
    top = []
    if p.is_dir():
        top = sorted(x.name for x in p.iterdir())
        for r, _d, fs in os.walk(p):
            for f in fs:
                files += 1
                try:
                    bytes_ += os.lstat(os.path.join(r, f)).st_size
                except OSError:
                    pass
    return {"files": files, "bytes": bytes_, "top": top[:50]}


def _store_fingerprint(repo: pathlib.Path) -> dict:
    """HEAD + sha256 over all tracked-tree files (ignoring .git) — proves the reset did not touch a store."""
    if not (repo / ".git").exists():
        return {"head": None, "sha": None, "files": 0}
    h = hashlib.sha256()
    n = 0
    for p in sorted(repo.rglob("*")):
        if ".git" in p.relative_to(repo).parts or not p.is_file() or p.is_symlink():
            continue
        h.update(p.relative_to(repo).as_posix().encode() + b"\0")
        h.update(p.read_bytes())
        n += 1
    head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    return {"head": head, "sha": h.hexdigest(), "files": n}


def _stores_of(owner_root: pathlib.Path) -> dict[str, pathlib.Path]:
    """Every git store of the owner: a direct sub-directory holding a .git (env/, shared/ and home/ never count)."""
    if not owner_root.is_dir():
        return {}
    return {d.name: d for d in sorted(owner_root.iterdir())
            if d.is_dir() and not d.is_symlink() and d.name not in ("env", "shared", "home") and (d / ".git").exists()}


def _fingerprints(owner_root: pathlib.Path) -> dict:
    return {n: _store_fingerprint(p) for n, p in _stores_of(owner_root).items()}


def running_pods(agent: str) -> list[str]:
    """Pods of this owner, by the standard owner label (owner.LABEL). Every caller labels its
    Pods with the owner."""
    kubectl = os.environ.get("AGENT_SANDBOX_KUBECTL_REAL", os.environ.get("AGENT_SANDBOX_KUBECTL", "kubectl"))
    base = [kubectl]
    if os.environ.get("AGENT_SANDBOX_KUBECONFIG"):
        base += ["--kubeconfig", os.environ["AGENT_SANDBOX_KUBECONFIG"]]
    base += ["-n", os.environ.get("AGENT_SANDBOX_NAMESPACE", "agent-sandbox"), "get", "pods", "-o", "name", "-l"]
    o = owner_mod.parse(agent)
    selectors = [owner_mod.label_selector(o)]
    out: list[str] = []
    for sel in selectors:
        r = subprocess.run(base + [sel], capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            raise RuntimeError(f"kubectl get pods failed: {r.stderr.strip()[:200]}")
        out += [x for x in r.stdout.split() if x and x not in out]
    return out


def _owner_root(root: pathlib.Path, who: str) -> tuple[owner_mod.Owner | None, pathlib.Path | None]:
    """(owner, its data dir) for an Agent name or kind:id; (None, None) when the name is not valid or has no data."""
    try:
        o = owner_mod.parse(who)
    except ValueError:
        return None, None
    if o.kind == owner_mod.AGENT and not AGENT_RE.match(o.id):
        return None, None
    d = owner_mod.resolve(root, o, create=False)
    return (o, d) if d.is_dir() else (o, None)


def _empty_dir(d: pathlib.Path) -> int:
    n = 0
    if not d.is_dir():
        return 0
    agent_env.make_dirs_writable(d)  # go/pkg/mod is read-only by design; never follows links
    for child in d.iterdir():
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()
        n += 1
    return n


def reset(agent: str, dry_run: bool, by: str, reason: str, restic_cfg_path: str | None = None,
          pods_fn=running_pods, settle_secs: float = 3.0, force: bool = False,
          home_only: bool = False) -> tuple[int, dict]:
    root = _data_root()
    who, agent_root = _owner_root(root, agent)
    rec: dict = {"t": _now(), "op": "reset-home" if home_only else "reset", "agent": agent, "dry_run": dry_run,
                 "by": by, "reason": reason}
    if who is None or agent_root is None:
        rec.update(result="error", error="unknown agent")
        return 2, rec
    rec["owner"] = who.key
    is_agent = who.kind == owner_mod.AGENT
    env, shared = agent_root / "env", agent_root / "shared"
    home = agent_root / agent_env.HOME_DIR
    sroot = os.environ.get("OWNER_SHARED_DATA_ROOT", "")
    sdir = None
    if sroot:  # 0.4.0: HOME and shared area on the shared filesystem, at the owner's canonical owners/<kind>/<id>
        # (the same path owner_helper.prepare uses, also for an Agent whose local data is still in the legacy layout)
        sdir = agent_env.shared_owner_dir(sroot, str(who.dir("").relative_to("")))
        if sdir.is_symlink():
            rec.update(result="error", error="the owner's shared directory is a link")
            return 2, rec
        shared, home = sdir / "shared", sdir / agent_env.HOME_DIR
        rec["shared_root"] = str(sdir)
    if home.is_dir() and not home.is_symlink() and (home / ".git").exists():
        # a git store in the HOME (e.g. one a caller laid out as "home" before 0.3.0): never clear it as a HOME
        rec.update(result="refused", error="home/ holds a git store; rename that store before resetting the HOME")
        _audit(root, agent_root, rec)
        return 3, rec
    # never a planted link: the sweep removes it after the run; clearing through it would empty another directory
    all_targets = {"home": home} if home_only else {"env": env, "shared": shared, "home": home}
    targets = {n: d for n, d in all_targets.items() if d.is_dir() and not d.is_symlink()}
    state = agent_root / "env-state"
    rec["before"] = {n: _tree_stats(d) for n, d in targets.items()}
    rec["keep"] = {n: str(p) for n, p in _stores_of(agent_root).items()}
    fp_before = _fingerprints(agent_root)
    rec["stores_before"] = fp_before
    cfg_path = restic_cfg_path if restic_cfg_path is not None else os.environ.get("SCHEDULER_RESTIC_CONFIG", "")

    if dry_run:
        try:
            rec["running_pods"] = pods_fn(agent)
        except Exception as exc:  # noqa: BLE001
            rec["running_pods_error"] = str(exc)[:200]
        rec["plan"] = [f"mark {state / RESET_MARKER}", "refuse if pods running",
                       f"restic snapshot {' '.join(str(d) for d in targets.values())} tag kind:agent-env-reset"
                       if cfg_path else "NO restic config: real run would refuse",
                       f"empty {' and '.join(str(d) for d in targets.values())}", "keep stores", "audit log"]
        rec["result"] = "dry_run"
        _audit(root, agent_root, rec)
        return 0, rec

    state.mkdir(parents=True, exist_ok=True)
    # One reset per owner at a time, held until the marker is gone: otherwise a finishing reset removes the
    # marker another reset still relies on while it empties env/.
    reset_lock = open(state / "reset.lock", "a")
    try:
        fcntl.flock(reset_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        reset_lock.close()
        rec.update(result="refused", error="another reset of this owner is running")
        _audit(root, agent_root, rec)
        return 3, rec
    sstate = None
    if sdir is not None:
        if not sdir.is_dir():
            agent_env._mkdir_owned(sdir)
        sstate = agent_env.shared_state(sdir)
        if sstate is None:
            reset_lock.close()
            rec.update(result="error", error="the owner's shared state directory is a link")
            _audit(root, agent_root, rec)
            return 2, rec
    shared_lock = None
    if sstate is not None:
        # one reset per owner across every host that mounts the shared root
        shared_lock = open(sstate / "reset.lock", "a")
        try:
            fcntl.flock(shared_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            shared_lock.close()
            reset_lock.close()
            rec.update(result="refused", error="another reset of this owner is running on another host")
            _audit(root, agent_root, rec)
            return 3, rec
    try:
        return _reset_locked(root, agent, agent_root, state, env, shared, cfg_path, rec, by, is_agent, who,
                             fp_before, pods_fn, settle_secs, force, all_targets, home_only, sdir, sstate)
    finally:
        if shared_lock is not None:
            shared_lock.close()
        reset_lock.close()


def _reset_locked(root, agent, agent_root, state, env, shared, cfg_path, rec, by, is_agent, who, fp_before,
                  pods_fn, settle_secs, force, all_targets, home_only, sdir=None, sstate=None):
    markers: list[pathlib.Path] = []
    # Publish the marker under the gate lock owner_helper.prepare takes for its check + card registration:
    # after this, a prepare either registered its card before (seen below as in flight) or sees the marker.
    # With a shared data root the same is done under the shared gate, which prepare on every host takes too.
    # Every marker attempted is withdrawn in the finally below, also when publishing one of them fails.
    gates = [state] + ([sstate] if sstate is not None else [])
    try:
        try:
            for g in gates:
                m = g / RESET_MARKER
                markers.append(m)
                with open(g / "gate.lock", "a") as gate:
                    fcntl.flock(gate, fcntl.LOCK_EX)
                    m.write_text(json.dumps({"t": _now(), "by": by, "pid": os.getpid()}))
        except OSError as exc:
            rec.update(result="error", error=f"could not publish the reset marker, nothing cleared: {str(exc)[:200]}")
            left = _withdraw(markers)
            markers = []
            if left:
                rec["markers_left"] = left
            _audit(root, agent_root, rec)
            return 4, rec
        rc, out = _reset_gated(root, agent, agent_root, state, env, cfg_path, rec, is_agent, who, fp_before,
                               pods_fn, settle_secs, force, all_targets, home_only, sdir, sstate)
        left = _withdraw(markers)
        markers = []
        if left:  # a marker left behind keeps every prepare of this owner waiting: say so, never report success
            out.update(result="error", error="reset marker(s) could not be removed; remove them by hand",
                       markers_left=left)
            _audit(root, agent_root, out)
            return 6, out
        return rc, out
    finally:
        _withdraw(markers)  # on an exception: best effort, the exception says what went wrong


def _withdraw(markers: list[pathlib.Path], tries: int = 3) -> list[str]:
    """Remove every published marker (a few tries each, the shared filesystem may blink); the ones left."""
    left = []
    for m in reversed(markers):
        for i in range(tries):
            try:
                m.unlink(missing_ok=True)
                break
            except OSError:
                time.sleep(0.5 * (i + 1))
        else:
            left.append(str(m))
    return left


def _reset_gated(root, agent, agent_root, state, env, cfg_path, rec, is_agent, who, fp_before,
                 pods_fn, settle_secs, force, all_targets, home_only, sdir, sstate):
    """The reset proper, run while this reset's markers are published (see _reset_locked)."""
    time.sleep(settle_secs)  # a launcher that read the marker just before it appeared has created its Pod by now
    pods = pods_fn(agent)
    # A launcher that passed the marker gate drops <card>/env-gate-passed before creating its Pod; the finisher
    # removes the card dir at the very end. Launchers still waiting at the gate have no such file and are fine.
    # --force skips this for dirs leaked by a crashed launcher (running Pods are never ignored).
    cards_dir = agent_root / "cards"
    in_flight = sorted(x.name for x in cards_dir.iterdir() if (x / "env-gate-passed").exists()) \
        if cards_dir.is_dir() else []
    if sstate is not None and (sstate / "cards").is_dir():  # runs admitted on any host
        in_flight = sorted(set(in_flight) | {x.name for x in (sstate / "cards").iterdir()})
    rec["cards_in_flight"] = in_flight
    if pods or (in_flight and not force):
        rec.update(result="refused", error="sandbox running or card in flight", running_pods=pods)
        _audit(root, agent_root, rec)
        return 3, rec
    # choose again now that no run can be admitted: a run admitted before the marker may have created HOME
    h = all_targets.get("home")
    if h is not None and h.is_dir() and not h.is_symlink() and (h / ".git").exists():  # same refusal as before the gate
        rec.update(result="refused", error="home/ holds a git store; rename that store before resetting the HOME")
        _audit(root, agent_root, rec)
        return 3, rec
    targets = {n: d for n, d in all_targets.items() if d.is_dir() and not d.is_symlink()}
    rec["before"] = {n: _tree_stats(d) for n, d in targets.items()}
    if not targets:  # nothing there to clear (e.g. HOME never created, or a planted link the sweep removes)
        # the HOME (and, full reset, env/) is empty from now on: usage recorded before (here or, shared, on another
        # host) is void
        for name in (("home-usage.json",) if home_only else ("usage.json", "snapshot.json", "home-usage.json",
                                                         "shared-usage.json")):
            (state / name).unlink(missing_ok=True)
        if not home_only and sstate is not None:  # shared/ emptied: every host's view of its usage is void
            (sstate / agent_env.SHARED_USAGE).unlink(missing_ok=True)
        # the directories are made again by the next prepare (in whatever layout it uses)
        if sdir is not None and "home" in all_targets and not sdir.is_symlink():
            rec["home_generation"] = agent_env.bump_home_generation(sdir)
        rec.update(result="ok", removed_top_entries={}, note="nothing to clear")
        _audit(root, agent_root, rec)
        return 0, rec
    if not cfg_path or not os.path.exists(cfg_path):
        rec.update(result="refused", error="no restic config: will not clear without a forensic snapshot")
        _audit(root, agent_root, rec)
        return 4, rec
    cfg = json.loads(pathlib.Path(cfg_path).read_text())
    t0 = time.time()
    try:
        snap = cold_store.snapshot_paths(cfg, who.id if is_agent else who.key, [str(d) for d in targets.values()],
                                         tags=["kind:agent-env-reset", f"owner:{who.key}", "forensic"]
                                         + ([f"agent:{who.id}"] if is_agent else []),
                                         excludes=[str(env / ".locks")])
    except Exception as exc:  # noqa: BLE001
        rec.update(result="error", error=f"snapshot failed, nothing cleared: {str(exc)[:300]}")
        _audit(root, agent_root, rec)
        return 4, rec
    if not snap.get("ok") or not snap.get("snapshot_id"):
        rec.update(result="error", error=f"snapshot not confirmed, nothing cleared: {snap}")
        _audit(root, agent_root, rec)
        return 4, rec
    rec["snapshot"] = {"id": snap["snapshot_id"], "secs": round(time.time() - t0, 1),
                       "data_added": snap.get("data_added"), "tag": "kind:agent-env-reset"}

    removed = {n: _empty_dir(d) for n, d in targets.items()}
    if sdir is not None and "home" in targets:
        # every host's HOME usage record now describes a HOME that no longer exists
        rec["home_generation"] = agent_env.bump_home_generation(sdir)
    for name in (("home-usage.json",) if home_only else ("usage.json", "snapshot.json", "home-usage.json",
                                                         "shared-usage.json")):
        (state / name).unlink(missing_ok=True)
    if not home_only and sstate is not None:
        (sstate / agent_env.SHARED_USAGE).unlink(missing_ok=True)
    if not home_only:
        agent_env.ensure_dirs(agent_root)  # recreate env/.locks .log bin with the sandbox uid
    rec["removed_top_entries"] = removed
    rec["after"] = {n: _tree_stats(d) for n, d in targets.items()}
    fp_after = _fingerprints(agent_root)
    rec["stores_after"] = fp_after
    if fp_after != fp_before:
        rec.update(result="error", error="a store changed during reset")
        _audit(root, agent_root, rec)
        return 5, rec
    rec["result"] = "ok"
    _audit(root, agent_root, rec)
    return 0, rec



def _git(repo: pathlib.Path, *a: str, check: bool = True):
    return owner_git._git_plain(repo, *a, check=check)


def find_card_commits(repo: pathlib.Path, card: str, layout: owner_git.Layout) -> list[dict]:
    """Run commits (not merge commits) whose subject is '<tag>(<card>): update ...', oldest first."""
    out = _git(repo, "log", "--reverse", "--format=%H%x09%P%x09%s", "main").stdout.splitlines()
    res = []
    for line in out:
        sha, parents, subj = line.split("\t", 2)
        ps = parents.split()
        if subj.startswith(f"{layout.tag}({card}): update") and len(ps) == 1:
            res.append({"commit": sha, "parent": ps[0], "subject": subj})
    return res


def _save_reverted(root: pathlib.Path, who: str, card: str, repo: pathlib.Path, base: str, units: list[str],
                   layout: owner_git.Layout) -> str:
    """Keep what is about to be undone under <data>/_audit/<tag>-reverts/<owner>/<card>-<ts>/ (patch + the files as
    the run left them), so a human can take any of it back."""
    d = root / "_audit" / f"{layout.tag}-reverts" / who / f"{card}-{time.strftime('%Y%m%dT%H%M%S')}"
    d.mkdir(parents=True, exist_ok=True)
    (d / "revert.patch").write_text(_git(repo, "diff", "--binary", base, "HEAD", "--", *units, check=False).stdout)
    for s in units:
        src = repo / s
        if src.is_dir() and not src.is_symlink():
            shutil.copytree(src, d / "files" / s, symlinks=True, ignore=shutil.ignore_patterns(".git"))
    try:
        os.chmod(d, 0o700)
    except OSError:
        pass
    return str(d)


def _layout(store: str | None) -> owner_git.Layout | None:
    reg = owner_git.registered()
    if store:
        return reg.get(store)
    return next(iter(reg.values())) if len(reg) == 1 else None


def store_rollback(owner: str, card: str, dry_run: bool, by: str, reason: str, *, store: str | None = None,
                   refuse_on_later: bool = False, audit_copy: bool = False, kind: str = "") -> tuple[int, dict]:
    """``refuse_on_later`` (automatic revert): when a later commit of another run touched the same units, change
    nothing and return 6. ``audit_copy``: save the undone content under _audit/<tag>-reverts first."""
    root = _data_root()
    layout = _layout(store)
    rec: dict = {"t": _now(), "op": "store-rollback", "owner": owner, "store": store or "", "card": card,
                 "dry_run": dry_run, "by": by, "reason": reason}
    if layout is None:
        rec.update(result="error", error="unknown store (register its layout in SANDBOX_STORE_LAYOUTS)")
        return 2, rec
    rec["store"] = layout.name
    who, owner_root = _owner_root(root, owner)
    repo = owner_root / layout.name if owner_root is not None else None
    if who is None or repo is None or not (repo / ".git").exists():
        rec.update(result="error", error=f"unknown owner or no {layout.name} store")
        return 2, rec
    oid = who.id
    release_excl = owner_git.excl_lock(repo, f"{layout.tag}-rollback:{card}") if (repo / ".locks").is_dir() else (lambda: None)
    lf = owner_git._lock(repo, oid)
    try:
        commits = find_card_commits(repo, card, layout)
        if not commits:
            rec.update(result="error", error=f"no {layout.tag} commit for this run")
            _audit(root, owner_root, rec)
            return 2, rec
        first = commits[0]
        base = first["parent"]
        names: set[str] = set()
        for c in commits:
            diff = _git(repo, "diff-tree", "-r", "--name-only", "--no-commit-id", c["parent"], c["commit"]).stdout.split()
            names |= {p.split("/", 1)[0] for p in diff}
        units = sorted(n for n in names if not n.startswith("."))
        head_before = owner_git.head(repo)
        later = _git(repo, "log", "--format=%h %s", f"{first['commit']}..main", "--", *units).stdout.splitlines() if units else []
        rec.update(card_commits=[c["commit"] for c in commits], restore_from=base, units=units,
                   later_commits_touching=[l for l in later if not l.split(" ", 1)[1].startswith(f"{layout.tag}({card})")],
                   head_before=head_before)
        if not units:
            rec.update(result="noop", error="run changed only metadata")
            _audit(root, owner_root, rec)
            return 0, rec
        if refuse_on_later and rec["later_commits_touching"]:
            rec.update(result="conflict", error="later commits of other runs touched the same units; not reverted")
            _audit(root, owner_root, rec)
            return 6, rec
        if dry_run:
            rec["result"] = "dry_run"
            _audit(root, owner_root, rec)
            return 0, rec
        if audit_copy:
            rec["audit_dir"] = _save_reverted(root, oid, card, repo, base, units, layout)
        for s in units:
            in_base = _git(repo, "cat-file", "-e", f"{base}:{s}", check=False).returncode == 0
            _git(repo, "rm", "-r", "-q", "--ignore-unmatch", "--", s)
            if (repo / s).exists():
                shutil.rmtree(repo / s)
            if in_base:
                _git(repo, "checkout", base, "--", s)
        st = _git(repo, "status", "--porcelain").stdout.strip()
        if not st:
            rec.update(result="noop", error="main already equals the pre-run version for these units")
            _audit(root, owner_root, rec)
            return 0, rec
        msg = (f"{kind or layout.tag + '-rollback'}({card}): restore {', '.join(units)} to {base[:12]}\n\n"
               f"by: {by}\nreason: {reason}\n" + (f"undone content: {rec['audit_dir']}\n" if rec.get("audit_dir") else ""))
        cr = _git(repo, "-c", f"user.name={oid}", "-c", f"user.email={layout.email(oid)}", "commit", "-q", "-m", msg,
                  check=False)
        if cr.returncode != 0:
            # Never leave a half-done rollback in the live work tree that every sandbox of the owner is reading.
            _git(repo, "reset", "-q", "--hard", "HEAD", check=False)
            rec.update(result="error", error=f"commit failed, work tree restored to HEAD: {(cr.stderr or cr.stdout)[-300:]}")
            _audit(root, owner_root, rec)
            return 5, rec
        rec["head_after"] = owner_git.head(repo)
        # verify: every restored unit now matches the base tree exactly
        bad = []
        for s in units:
            a = _git(repo, "rev-parse", "-q", "--verify", f"{base}:{s}", check=False)
            b = _git(repo, "rev-parse", "-q", "--verify", f"HEAD:{s}", check=False)
            a = a.stdout.strip() if a.returncode == 0 else None
            b = b.stdout.strip() if b.returncode == 0 else None
            if a != b:
                bad.append(s)
        if bad:
            rec.update(result="error", error=f"verify failed: {bad}")
            _audit(root, owner_root, rec)
            return 5, rec
        rec["result"] = "ok"
        # A registry that mirrors the store keeps whatever the bad run published; list what the operator has to fix.
        followup = []
        for s in units:
            existed = _git(repo, "cat-file", "-e", f"{base}:{s}", check=False).returncode == 0
            followup.append({"unit": s, "action": "republish-restored-version" if existed else "delete"})
        rec["republish_followup"] = followup
        rec["frozen"] = owner_git.is_frozen(owner_root, layout)
        if (repo / ".locks").is_dir():
            owner_git.chown_worktree(repo)  # live mode: the work tree stays writable for the sandbox uid
        _audit(root, owner_root, rec)
        return 0, rec
    finally:
        fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
        lf.close()
        release_excl()


def store_freeze(owner: str, on: bool, dry_run: bool, by: str, reason: str, *, store: str | None = None) -> tuple[int, dict]:
    root = _data_root()
    layout = _layout(store)
    rec: dict = {"t": _now(), "op": "store-freeze" if on else "store-unfreeze", "owner": owner, "store": store or "",
                 "dry_run": dry_run, "by": by, "reason": reason}
    if layout is None:
        rec.update(result="error", error="unknown store (register its layout in SANDBOX_STORE_LAYOUTS)")
        return 2, rec
    rec["store"] = layout.name
    who, owner_root = _owner_root(root, owner)
    if who is None or owner_root is None:
        rec.update(result="error", error="unknown owner")
        return 2, rec
    marker = owner_git.frozen_marker(owner_root, layout)
    rec["frozen_before"] = owner_git.is_frozen(owner_root, layout)
    if marker.is_symlink():
        marker.unlink()  # never follow a link someone planted here
    if dry_run:
        rec["result"] = "dry_run"
    elif on:
        marker.write_text(json.dumps({"t": rec["t"], "by": by, "reason": reason}, ensure_ascii=False))
        rec["result"] = "ok"
    else:
        marker.unlink(missing_ok=True)
        rec["result"] = "ok"
    rec["frozen_after"] = owner_git.is_frozen(owner_root, layout)
    _audit(root, owner_root, rec)
    return 0, rec


def sys_cmd(a) -> int:
    import sys_image
    root = _data_root()
    who, agent_root = _owner_root(root, a.agent)
    if who is None or agent_root is None:
        print(json.dumps({"error": f"no data dir for owner {a.agent!r}"}))
        return 2
    rec: dict = {"t": _now(), "op": f"{a.cmd} {a.action}", "agent": a.agent, "by": a.by, "reason": a.reason}
    if a.cmd == "sys-pkg":
        rec["removed_lines"] = sys_image.remove_entries(agent_root, a.pkgs, a.by, a.reason)
        rec["pkgs"] = a.pkgs
    elif a.action == "show":
        print(json.dumps({"pointer": sys_image.read_pointer(agent_root), "desired": sys_image.desired(agent_root),
                          "list": sys_image.read_list(agent_root)[-50:]}, ensure_ascii=False, indent=1))
        return 0
    elif a.action == "rollback":
        rec["result"] = sys_image.rollback(agent_root, a.by, a.reason)
    else:
        sys_image.unpause(agent_root)
        sock = os.environ.get("SANDBOX_SYS_HELPER", "")
        base = os.environ.get("SANDBOX_BASE_IMAGE", "")
        if not sock or not base:
            print(json.dumps({"error": "SANDBOX_SYS_HELPER / SANDBOX_BASE_IMAGE not set"}))
            return 2
        rec["result"] = sys_image.ensure_image(agent_root, who.id if who.kind == owner_mod.AGENT else who.key, base,
                                               lambda c: sys_image.helper_call(sock, c))
    _audit(root, agent_root, rec)
    print(json.dumps(rec, ensure_ascii=False, indent=1))
    return 0


STORE_CMDS = ("store-rollback", "store-freeze", "store-unfreeze")


def expand_aliases(argv: list[str], reg_aliases: dict | None = None) -> list[str]:
    """Older command names a deployment registered (SANDBOX_STORE_LAYOUTS ``_aliases``): ``{"<old>": [argv...]}``;
    the old name is replaced by that argv, the rest of the command line is kept."""
    if reg_aliases is None:
        reg_aliases = owner_git.registered_aliases()
    if argv and argv[0] in reg_aliases:
        return list(reg_aliases[argv[0]]) + argv[1:]
    return argv


def main(argv: list[str]) -> int:
    argv = expand_aliases(list(argv))
    ap = argparse.ArgumentParser(prog="agent_reset.py", description=(__doc__ or "").split("\n\n", 1)[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("reset", help="snapshot then empty the owner's env + shared; keep its git stores")
    r.add_argument("agent")
    r.add_argument("--force", action="store_true", help="ignore leftover run dirs (never ignores running Pods)")
    r.add_argument("--home-only", action="store_true", help="clear only the owner's persistent HOME (home/)")
    s = sub.add_parser("store-rollback", help="restore the units one run changed in a store to their pre-run version")
    s.add_argument("agent")
    s.add_argument("--card", required=True)
    fz = sub.add_parser("store-freeze", help="pause writes to the owner's store")
    fz.add_argument("agent")
    uf = sub.add_parser("store-unfreeze", help="resume writes to the owner's store")
    uf.add_argument("agent")
    for p in (s, fz, uf):
        p.add_argument("--store", default=None, help="registered store name (default: the only one registered)")
    si = sub.add_parser("sys-image", help="show / roll back / rebuild the owner's own sandbox image")
    si.add_argument("action", choices=["show", "rollback", "rebuild"])
    si.add_argument("agent")
    sp = sub.add_parser("sys-pkg", help="remove entries from the owner's system package list")
    sp.add_argument("action", choices=["remove"])
    sp.add_argument("agent")
    sp.add_argument("pkgs", nargs="+")
    for p in (si, sp):
        p.add_argument("--by", default=os.environ.get("RESET_BY", os.environ.get("USER", "operator")))
        p.add_argument("--reason", default="")
    for p in (r, s, fz, uf):
        p.add_argument("--dry-run", action="store_true")
        p.add_argument("--by", default=os.environ.get("RESET_BY", os.environ.get("USER", "operator")))
        p.add_argument("--reason", default="")
    a = ap.parse_args(argv)
    if a.cmd in ("sys-image", "sys-pkg"):
        return sys_cmd(a)
    if a.cmd == "reset":
        rc, rec = reset(a.agent, a.dry_run, a.by, a.reason, force=a.force, home_only=a.home_only)
    elif a.cmd in ("store-freeze", "store-unfreeze"):
        rc, rec = store_freeze(a.agent, a.cmd == "store-freeze", a.dry_run, a.by, a.reason, store=a.store)
    else:
        rc, rec = store_rollback(a.agent, a.card, a.dry_run, a.by, a.reason, store=a.store)
    print(json.dumps(rec, ensure_ascii=False, indent=1))
    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
