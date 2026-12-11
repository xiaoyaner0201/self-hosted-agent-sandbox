"""Offline checks of suspend()/resume() (hibernation) with a fake kubectl; never contacts a cluster.

The fake keeps one Sandbox's operatingMode; a resume to Running wipes the fake sandbox's /tmp (a new Pod's
emptyDir) and can be held "queued" for N polls. exec runs locally with paths re-rooted under a fake root.
Run: PYTHONPATH=src python3 tests/hibernate_unit.py
"""
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import textwrap
import unittest

from self_hosted_agent_sandbox import Queued, Sandbox

FAKE = textwrap.dedent('''\
    #!PY
    import json, os, shutil, subprocess, sys
    S = os.environ["FAKE_SBX_STATE"]; R = os.environ["FAKE_SBX_ROOT"]
    a = sys.argv[1:]; a = a[a.index("-n") + 2:]
    st = json.load(open(S))
    def save():  # tmp + rename: a kubectl killed by its caller's timeout never leaves S half-written
        tmp = "%s.%d" % (S, os.getpid())
        with open(tmp, "w") as f:
            json.dump(st, f)
        os.replace(tmp, S)
    st.setdefault("log", []).append(" ".join(a[:3])); save()
    if a[0] == "apply":
        sys.stdin.read(); sys.exit(0)
    if a[0] == "get" and a[1] == "sandboxclaim":
        print(json.dumps({"metadata": {"uid": "u1"}, "status": {"conditions": [{"type": "Ready", "status": "True"}],
                                                               "sandbox": {"name": "pod-1"}}})); sys.exit(0)
    if a[0] == "get" and a[1] == "sandbox":
        ready = st["mode"] == "Running" and st["polls"] <= 0
        if st["mode"] == "Running" and st["polls"] > 0:
            st["polls"] -= 1; save()
        print(json.dumps({"spec": {"operatingMode": st["mode"]},
                          "status": {"conditions": [{"type": "Ready", "status": "True" if ready else "False"}]}}))
        sys.exit(0)
    if a[0] == "get" and a[1] == "pod":
        print(json.dumps({"spec": {"schedulingGates": [{"name": "kueue.x-k8s.io/admission"}]}})); sys.exit(0)
    if a[0] == "patch" and a[1] == "sandbox":
        mode = json.loads(a[a.index("-p") + 1])["spec"]["operatingMode"]
        if mode == "Running" and st["mode"] != "Running":
            shutil.rmtree(R + "/tmp", ignore_errors=True); os.makedirs(R + "/tmp")
        st["mode"] = mode; save(); sys.exit(0)
    if a[0] in ("patch", "delete"):
        sys.exit(0)
    if a[0] == "exec":
        if st["mode"] != "Running" or st["polls"] > 0:
            print("error: pod not running", file=sys.stderr); sys.exit(1)
        argv = a[a.index("--") + 1:]
        if argv[:2] == ["bash", "-c"]:
            script = argv[2].replace("/tmp/.agent-sbx", R + "/tmp/.agent-sbx")
            sys.exit(subprocess.run(["bash", "-c", script, *argv[3:]], stdin=sys.stdin,
                                    env=dict(os.environ, HOME=R + "/home")).returncode)
        sys.exit(subprocess.run(argv, stdin=sys.stdin).returncode)
    sys.exit(0)
''').replace("#!PY", "#!" + sys.executable)


class HibernateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(os.path.realpath(self.tmp.name))
        self.R = root / "sbx"
        (self.R / "tmp").mkdir(parents=True)
        (self.R / "home").mkdir()
        self.state = root / "s.json"
        self.state.write_text(json.dumps({"mode": "Running", "polls": 0}))
        k = root / "kubectl"
        k.write_text(FAKE)
        k.chmod(0o755)
        os.environ.update(FAKE_SBX_STATE=str(self.state), FAKE_SBX_ROOT=str(self.R))
        self.addCleanup(os.environ.pop, "FAKE_SBX_STATE")
        self.addCleanup(os.environ.pop, "FAKE_SBX_ROOT")
        self.sb = Sandbox(cwd="/", session="hib", config={"agent_sandbox_kubectl": str(k),
                                                          "agent_sandbox_kubeconfig": str(root / "kc"),
                                                          "agent_sandbox_idle_ttl": 0})
        self.addCleanup(lambda: self.sb.close(force_remove=True))

    def st(self):
        return json.loads(self.state.read_text())

    def test_running_sandbox_needs_no_resume(self):
        self.assertIsNone(self.sb.resume(wait=5))
        self.assertFalse(any(x.startswith("patch sandbox") for x in self.st()["log"]))

    def test_suspend_then_resume_rebuilds_state(self):
        self.assertTrue(self.sb.suspend())
        self.assertEqual(self.st()["mode"], "Suspended")
        waited = self.sb.resume(wait=10, poll=0.05)
        self.assertIsNotNone(waited)
        self.assertEqual(self.st()["mode"], "Running")
        self.assertTrue((self.R / "tmp/.agent-sbx/env.sh").exists(), "state dir rebuilt in the new /tmp")
        self.assertEqual(sum(x == "patch sandbox pod-1" for x in self.st()["log"]), 2)  # Suspended, Running
        self.assertIsNone(self.sb.resume(wait=5), "second resume: nothing to do")

    def test_queued_resume_raises_and_keeps_its_place(self):
        self.sb.suspend()
        s = self.st()
        s["polls"] = 10 ** 6
        self.state.write_text(json.dumps(s))
        with self.assertRaises(Queued) as e:
            self.sb.resume(wait=1, poll=0.05)
        self.assertIn("Kueue", e.exception.why)
        self.assertEqual(self.st()["mode"], "Running", "stays Running (queued): the next call continues the wait")
        s = self.st()
        s["polls"] = 0
        self.state.write_text(json.dumps(s))
        self.assertIsNotNone(self.sb.resume(wait=5, poll=0.05))

    def test_kubectl_killed_mid_write_keeps_state_readable(self):
        # resume() runs kubectl with timeout=min(20, left()): near the deadline that is milliseconds, and
        # subprocess.run SIGKILLs the fake inside save(). A truncate-then-write save left s.json empty
        # (CI: JSONDecodeError in test_queued_resume_raises_and_keeps_its_place). Made deterministic:
        # a sitecustomize parks the fake's first json.dump (after its file was opened) until it is killed.
        import subprocess
        import time
        hook = Path(self.tmp.name) / "hook"
        hook.mkdir()
        parked = Path(self.tmp.name) / "parked"
        (hook / "sitecustomize.py").write_text(textwrap.dedent(f'''\
            import json, time
            def _park(obj, fp, *a, **k):
                open({str(parked)!r}, "w").close()
                time.sleep(30)
            json.dump = _park
        '''))
        env = dict(os.environ, PYTHONPATH=str(hook))
        p = subprocess.Popen(self.sb._k("get", "sandbox", "pod-1", "-o", "json"), env=env,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            deadline = time.monotonic() + 10
            while not parked.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(parked.exists(), "fake kubectl reached save()")
        finally:
            p.kill()
            p.wait()
        self.assertEqual(self.st()["mode"], "Running", "state stays whole when its writer is killed")

    def test_lock_wait_counts_against_the_budget(self):
        import threading
        import time
        self.sb.suspend()
        held = threading.Event()
        release = threading.Event()

        def hold():
            with self.sb._pull_guard():
                held.set()
                release.wait(10)
        t = threading.Thread(target=hold)
        t.start()
        held.wait(5)
        t0 = time.monotonic()
        with self.assertRaises(Queued) as e:
            self.sb.resume(wait=1)
        self.assertLess(time.monotonic() - t0, 2.5)
        self.assertIn("behind another command", e.exception.why)
        release.set()
        t.join()
        self.assertIsNotNone(self.sb.resume(wait=10, poll=0.05))

    def test_next_command_resumes_a_suspended_sandbox(self):
        self.assertTrue(self.sb.suspend())
        r = self.sb.execute("printf hi")
        self.assertEqual((r["returncode"], r["output"]), (0, "hi"), r)
        self.assertEqual(self.st()["mode"], "Running")

    def test_each_command_renews_the_claim(self):
        calls = []
        self.sb._drv.renew = lambda: calls.append(1)
        for _ in range(3):
            self.sb.execute("true")
        self.assertGreaterEqual(len(calls), 3, "one renewal per command, before the keepalive's first tick")

    def test_failed_restore_stays_retryable(self):
        self.assertTrue(self.sb.suspend())
        real = self.sb._after_resume
        calls = []
        def flaky():
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("exec failed once")
            real()
        self.sb._after_resume = flaky
        with self.assertRaises(RuntimeError):
            self.sb.resume(wait=10, poll=0.05)
        r = self.sb.execute("printf hi")  # still marked suspended: resumes (restores) again first
        self.assertEqual((r["returncode"], r["output"]), (0, "hi"), r)
        self.assertEqual(len(calls), 2)
        self.assertTrue((self.R / "tmp/.agent-sbx/env.sh").exists())

    def test_other_drivers_do_not_suspend(self):
        real = self.sb._driver
        self.sb._driver = type("D", (), {"name": "pod"})()
        try:
            self.assertFalse(self.sb.suspend())
            self.assertIsNone(self.sb.resume())
        finally:
            self.sb._driver = real


if __name__ == "__main__":
    unittest.main(verbosity=2)
