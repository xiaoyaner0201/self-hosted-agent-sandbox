#!/usr/bin/env python3
"""Run the repository's offline gates, one process per file, with a PASS/FAIL line each.

Lives under .github/ (protected): a pull request cannot change what its own check runs.
Gates that need a Docker daemon or a cluster are separate (ci.yml on GitHub runners, k3s-canary.yml).
Exit 1 if any gate failed. Skips are printed, never silent.
"""
import os
import pathlib
import subprocess
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parents[2]
GATES = [
    # (label, argv relative to ROOT, needs GNU userland)
    ("route_table", ["tests/route_table.py"], False),
    ("route_fuzz", ["tests/route_fuzz.py"], False),
    ("core_unit", ["tests/core_unit.py"], False),
    ("golden_manifest", ["tests/golden_manifest.py"], False),
    ("lifecycle_unit", ["tests/lifecycle_unit.py"], False),
    ("checkpoint_unit", ["tests/checkpoint_unit.py"], False),
    ("docker_unit", ["tests/docker_unit.py"], False),
    ("pod_unit", ["tests/pod_unit.py"], False),
    ("hibernate_unit", ["tests/hibernate_unit.py"], False),
    ("ported/test_lean_sync", ["tests/ported/test_lean_sync.py"], True),
    ("ported/test_pullback_ctime", ["tests/ported/test_pullback_ctime.py"], True),
    ("ported/test_pullback_bounded", ["tests/ported/test_pullback_bounded.py"], True),
    ("ported/test_exec_code_sandbox", ["tests/ported/test_exec_code_sandbox.py"], True),
    # platform/ (sandbox platform services, separate package and version): its own offline gates
    ("platform/test_layering", ["platform/tests/test_layering.py"], False),
    ("platform/test_gateway", ["platform/tests/test_gateway.py"], False),
    ("platform/test_git_policy", ["platform/tests/test_git_policy.py"], False),
    ("platform/test_owner_git", ["platform/tests/test_owner_git.py"], False),
    ("platform/test_owner_slots", ["platform/tests/test_owner_slots.py"], False),
    ("platform/test_link_sweep", ["platform/tests/test_link_sweep.py"], False),
    ("platform/test_owner_home", ["platform/tests/test_owner_home.py"], False),
    ("platform/test_owner_shared_root", ["platform/tests/test_owner_shared_root.py"], False),
    ("platform/test_depcache", ["platform/tests/test_depcache.py"], False),
    ("platform/test_pack", ["tools/test_pack.py"], False),
]


def gnu() -> bool:
    return all("GNU" in subprocess.run([t, "--version"], capture_output=True, text=True).stdout
               for t in ("tar", "find", "touch", "xargs"))


def main() -> int:
    env = dict(os.environ, PYTHONPATH=str(ROOT / "src"), KUBECONFIG="/dev/null")
    env.setdefault("TEST_TMP", "/var/tmp" if os.access("/var/tmp", os.W_OK) else "")
    for k in [k for k in env if k.startswith("AGENT_SANDBOX_")]:
        del env[k]
    have_gnu = gnu()
    failed = skipped = 0
    for label, rel, needs_gnu in GATES:
        if not (ROOT / rel[0]).is_file():  # a gate added by a later change is not here yet
            print(f"SKIP {label} (not in this tree)", flush=True)
            skipped += 1
            continue
        if needs_gnu and not have_gnu:
            print(f"SKIP {label} (GNU tar/find/touch/xargs not found)", flush=True)
            skipped += 1
            continue
        t0 = time.monotonic()
        p = subprocess.run([sys.executable, *rel], cwd=ROOT, env=env, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, text=True, timeout=900)
        ok = p.returncode == 0
        tail = p.stdout.strip().splitlines()[-1:] or [""]
        print(f"{'PASS' if ok else 'FAIL'} {label} {time.monotonic() - t0:.1f}s  {tail[0][:120]}", flush=True)
        if not ok:
            failed += 1
            print(f"----- {label} (rc={p.returncode}) -----\n{p.stdout[-20000:]}\n----- end {label} -----", flush=True)
    print(f"gates: {len(GATES)} total, {failed} failed, {skipped} skipped", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
