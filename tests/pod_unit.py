"""Offline checks of the pod driver, admission hook, popen/signal, resize and the detached watchdog.

A fake kubectl (tests/fake_pod_kubectl.py) keeps Pods as JSON and runs ``exec`` locally; never
contacts a cluster. Real cluster behaviour is the k3s canary (tests/k3s_canary.py).
Run: PYTHONPATH=src python3 tests/pod_unit.py
"""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
import unittest.mock

from self_hosted_agent_sandbox import AdmissionTimeout, Allocation, Mount, ReleaseError, Sandbox, SandboxSpec
from self_hosted_agent_sandbox.spec import pod_manifest

FAKE = Path(__file__).with_name("fake_pod_kubectl.py").resolve()
SRC = str(Path(__file__).resolve().parent.parent / "src")


def _descendants(root: int) -> list:
    """Every process whose ppid chain reaches ``root`` (Linux /proc, else ps)."""
    parent = {}
    try:
        for d in os.listdir("/proc"):
            if d.isdigit():
                try:
                    with open(f"/proc/{d}/stat") as f:
                        parent[int(d)] = int(f.read().rsplit(")", 1)[1].split()[1])
                except OSError:
                    pass
    except FileNotFoundError:
        out = subprocess.run(["ps", "-axo", "pid=,ppid="], capture_output=True, text=True).stdout
        for line in out.splitlines():
            a, b = line.split()
            parent[int(a)] = int(b)
    found, frontier = [], {root}
    while frontier:
        nxt = {p for p, pp in parent.items() if pp in frontier and p not in found and p != root}
        found += sorted(nxt)
        frontier = nxt
    return found


class PodDriverTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(os.path.realpath(self.tmp.name))
        self.root = root
        self.state = root / "k.json"
        self.kubectl = root / "kubectl"
        self.kubectl.write_text(f"#!/bin/sh\nexec {sys.executable} {FAKE} \"$@\"\n")
        self.kubectl.chmod(0o755)
        self.task = root / "workspaces" / "ws" / "t1" / "workdir"
        self.task.mkdir(parents=True)
        (self.task / "keep.txt").write_text("host file\n")
        patch = unittest.mock.patch.dict(os.environ, {"FAKE_KUBECTL_STATE": str(self.state)})
        patch.start()
        self.addCleanup(patch.stop)
        for k in [k for k in os.environ if k.startswith("AGENT_SANDBOX_")]:
            self.addCleanup(os.environ.__setitem__, k, os.environ.pop(k))
        self.cfg = {"agent_sandbox_kubectl": str(self.kubectl), "agent_sandbox_kubeconfig": str(root / "kc"),
                    "agent_sandbox_namespace": "sbx-unit", "agent_sandbox_claim_timeout": 5}

    def spec(self, **kw):
        base = dict(image="local/sbx:1", mounts=(Mount(str(self.task), str(self.task)),
                                                 Mount.empty_dir("/tmp", "1Gi", name="tmp")),
                    env={"FOO": "bar"}, owner="agent:one", run="run-1", elastic=True,
                    resources={"requests": {"memory": "1Gi"}, "limits": {"memory": "4Gi"}})
        base.update(kw)
        return SandboxSpec(**base)

    def open(self, **kw):
        kw.setdefault("spec", self.spec())
        kw.setdefault("config", self.cfg)
        sb = Sandbox(cwd=str(self.task), session="Card 1", app="unit", driver="pod", **kw)
        self.addCleanup(lambda: sb.close(force_remove=True))
        return sb

    def data(self):
        return json.loads(self.state.read_text()) if self.state.exists() else {"pods": {}}

    def put(self, **kv):
        d = self.data()
        d.update(kv)
        self.state.write_text(json.dumps(d))

    def calls(self):
        p = Path(str(self.state) + ".log")
        return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []

    # ---- acquire / manifest ------------------------------------------------------------------
    def test_create_one_pod_from_spec_with_standard_labels(self):
        sb = self.open()
        pods = self.data()["pods"]
        self.assertEqual(len(pods), 1)
        pod = next(iter(pods.values()))
        lab = pod["metadata"]["labels"]
        self.assertEqual(lab["agent-sandbox/owner"], "agent.one")
        self.assertEqual(lab["agent-sandbox/run"], "run-1")
        self.assertEqual(lab["agent-sandbox/app"], "unit")
        self.assertEqual(lab["agent-sandbox/elastic"], "true")
        self.assertEqual(lab["agent-sandbox/session"], "card-1")
        self.assertEqual(pod["spec"]["runtimeClassName"], "gvisor")
        self.assertEqual(pod["spec"]["containers"][0]["volumeMounts"][0]["mountPath"], str(self.task))
        self.assertFalse(any(c["args"][0] == "apply" for c in self.calls()), "no SandboxClaim for the pod driver")
        self.assertEqual(sb.allocation.driver, "pod")
        self.assertTrue(sb.allocation.inventoried and sb.allocation.pod_uid)
        self.assertIn("ready_s", sb._drv.startup)

    def test_label_prefix_is_configurable(self):
        self.open(spec=self.spec(label_prefix="sandbox.example.org/"))
        lab = next(iter(self.data()["pods"].values()))["metadata"]["labels"]
        self.assertEqual(lab["sandbox.example.org/owner"], "agent.one")
        self.assertFalse(any(k.startswith("agent-sandbox/") for k in lab))

    def test_execute_shares_the_host_tree_and_never_resets_it(self):
        sb = self.open()
        r = sb.execute("cat keep.txt; echo new > made.txt")
        self.assertEqual(r, {"output": "host file\n", "returncode": 0})
        self.assertEqual((self.task / "keep.txt").read_text(), "host file\n", "sync=none must not reset the mount")
        self.assertEqual((self.task / "made.txt").read_text(), "new\n")
        self.assertFalse(sb._pull_pending)
        scripts = [" ".join(c["args"]) for c in self.calls() if c["args"][0] == "exec"]
        self.assertFalse(any("rm -rf" in s for s in scripts), scripts)
        self.assertFalse(any("changed.tar" in s for s in scripts), "no pull-back with sync=none")

    def test_exec_uses_spdy_unless_websockets_enabled(self):
        sb = self.open()
        sb.execute("true")
        self.assertTrue(all(c["env_ws"] == "false" for c in self.calls() if c["args"][0] == "exec"))
        self.assertIn(sb._drv.spec.container, sb.exec_argv("true"))

    def test_quota_full_queues_then_creates(self):
        self.put(quota_full=2)
        self.cfg["agent_sandbox_quota_wait"] = 30
        self.open()
        self.assertEqual(sum(c["args"][0] == "create" for c in self.calls()), 3)

    def test_quota_full_without_wait_fails(self):
        self.put(quota_full=1)
        with self.assertRaises(RuntimeError) as e:
            self.open()
        self.assertIn("exceeded quota", str(e.exception))

    def test_not_ready_deletes_the_pod(self):
        self.put(ready_fail=True)
        with self.assertRaises(RuntimeError):
            self.open()
        self.assertEqual(self.data()["pods"], {})

    def test_spec_needs_pod_driver_and_pod_needs_spec(self):
        with self.assertRaises(ValueError):
            Sandbox(cwd=str(self.task), config=self.cfg, spec=self.spec())
        with self.assertRaises(ValueError):
            Sandbox(cwd=str(self.task), config=self.cfg, driver="pod")
        with self.assertRaises(ValueError):
            Sandbox(cwd=str(self.task), config=dict(self.cfg, agent_sandbox_persistent=True), driver="pod",
                    spec=self.spec())
        self.assertFalse(self.state.exists(), "nothing created on a config error")

    # ---- admission ---------------------------------------------------------------------------
    def test_before_acquire_sees_final_spec_and_runs_first(self):
        seen = []

        def admit(spec):
            seen.append((spec.name, len(self.calls())))
        sb = self.open(before_acquire=admit)
        self.assertEqual(seen[0][1], 0, "admission ran before any kubectl call")
        self.assertEqual(seen[0][0], sb.allocation.pod)

    def test_before_acquire_refusal_creates_nothing(self):
        def admit(spec):
            raise AdmissionTimeout("node memory pressure")
        with self.assertRaises(AdmissionTimeout):
            self.open(before_acquire=admit)
        self.assertFalse(self.state.exists())

    # ---- popen / signal / resize -------------------------------------------------------------
    def test_popen_streams_both_ways_with_env_and_cwd(self):
        sb = self.open()
        p = sb.popen(["sh", "-c", 'read x; echo "got $x in $(pwd)"'], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        out, _ = p.communicate(b"hello\n", timeout=20)
        self.assertEqual(out.decode(), f"got hello in {self.task}\n")
        self.assertEqual(p.returncode, 0)

    @unittest.skipUnless(os.path.isdir("/proc/self"), "signal() scans /proc in the sandbox; the fake runs it on this host")
    def test_signal_by_pattern(self):
        sb = self.open()
        marker = f"sbx-sleep-{os.getpid()}"
        p = subprocess.Popen(["bash", "-c", f"exec -a {marker} sleep 30"])
        self.addCleanup(lambda: p.poll() is None and p.kill())
        time.sleep(0.3)
        # "[s]bx-..." matches the sleeper but not a command line that contains the pattern itself
        # (here the fake kubectl runs on this host; a real exec runs only inside the sandbox).
        self.assertTrue(sb.signal("TERM", "[" + marker[0] + "]" + marker[1:]))
        self.assertEqual(p.wait(timeout=10), -signal.SIGTERM)
        with self.assertRaises(ValueError):
            sb.signal("TERM; rm -rf /")

    def test_resize_patches_the_resize_subresource(self):
        sb = self.open()
        self.assertTrue(sb.resize(memory="3Gi", limit_memory="4Gi"))
        patch = self.data()["patches"][-1]
        self.assertEqual(patch["sub"], "resize")
        self.assertEqual(patch["patch"]["spec"]["containers"][0]["resources"],
                         {"requests": {"memory": "3Gi"}, "limits": {"memory": "4Gi"}})
        self.put(resize_fail=True)
        self.assertFalse(sb.resize(memory="4Gi"))

    # ---- release -----------------------------------------------------------------------------
    def test_close_deletes_and_release_verified_reads_back(self):
        sb = self.open()
        name = sb.allocation.pod
        sb.close()
        self.assertNotIn(name, self.data()["pods"])
        sb2 = self.open(spec=self.spec())
        seen = []
        target = sb2.release_verified(timeout=10)
        self.assertEqual(target.driver, "pod")
        self.assertEqual(self.data()["pods"], {})
        alloc = Allocation(**{**target._asdict(), "pod_uid": "other-uid"})
        # a name reused by another Pod is refused
        self.open(spec=self.spec(name=target.pod))
        with self.assertRaises(ReleaseError):
            Sandbox.release_allocation(alloc, config=dict(self.cfg, agent_sandbox_driver="pod"), timeout=5,
                                       on_allocation=seen.append)
        self.assertIn(target.pod, self.data()["pods"])

    def test_release_session_by_label(self):
        self.open()
        n = Sandbox.release("Card 1", config=dict(self.cfg, agent_sandbox_driver="pod"))
        self.assertEqual(n, 1)
        self.assertEqual(self.data()["pods"], {})

    # ---- lazy claim --------------------------------------------------------------------------
    def test_lazy_claims_on_first_sandbox_command_only(self):
        subprocess.run(["git", "init", "-q", str(self.task)], check=True)
        self.cfg["agent_sandbox_host_commands"] = "git status"
        self.cfg["agent_sandbox_code_dirs"] = str(self.task)
        sb = self.open(lazy=True)
        self.assertFalse(sb.started)
        self.assertFalse(self.state.exists(), "constructing a lazy sandbox calls nothing")
        r = sb.execute("git status --short", str(self.task))
        self.assertEqual(r["returncode"], 0)
        self.assertFalse(sb.started, "a confined host command needs no sandbox")
        self.assertFalse(self.state.exists())
        r = sb.execute("echo in-sandbox")
        self.assertEqual(r, {"output": "in-sandbox\n", "returncode": 0})
        self.assertTrue(sb.started)
        self.assertEqual(len(self.data()["pods"]), 1)
        sb.execute("true")
        self.assertEqual(sum(c["args"][0] == "create" for c in self.calls()), 1, "claimed once")

    def test_lazy_close_without_use_calls_nothing(self):
        sb = self.open(lazy=True)
        sb.close()
        self.assertFalse(self.state.exists())

    # ---- watchdog ----------------------------------------------------------------------------
    def owner_script(self, close: bool) -> str:
        return textwrap.dedent(f"""
            import os, sys, time
            sys.path.insert(0, {SRC!r})
            os.environ["FAKE_KUBECTL_STATE"] = {str(self.state)!r}
            from self_hosted_agent_sandbox import Sandbox, SandboxSpec, Mount
            sb = Sandbox(cwd={str(self.task)!r}, session="wd", app="unit", driver="pod", watchdog=True,
                         config={json.dumps(self.cfg)},
                         spec=SandboxSpec(image="local/sbx:1", mounts=(Mount({str(self.task)!r}, {str(self.task)!r}),)))
            print(sb._watchdog_proc.pid, flush=True)
            {'sb.close()' if close else 'time.sleep(60)'}
        """)

    def test_watchdog_deletes_the_pod_when_the_owner_is_sigkilled(self):
        owner = subprocess.Popen([sys.executable, "-c", self.owner_script(close=False)], stdout=subprocess.PIPE,
                                 start_new_session=True)
        wd_pid = int(owner.stdout.readline())
        owner.stdout.close()
        self.assertEqual(len(self.data()["pods"]), 1)
        os.killpg(owner.pid, signal.SIGKILL)  # the whole process group, like a cancelled job
        owner.wait()
        for _ in range(100):
            if not self.data()["pods"]:
                break
            time.sleep(0.1)
        self.assertEqual(self.data()["pods"], {}, "watchdog removed the orphaned Pod")
        for _ in range(50):
            try:
                os.kill(wd_pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.1)
        else:
            self.fail("watchdog did not exit")

    def test_watchdog_survives_a_supervisor_that_kills_every_descendant(self):
        """A supervisor that cancels by walking the owner's process tree (ppid ancestry, regardless of session or
        process group) and SIGKILLs every descendant must not take the watchdog with it. Agent daemons do that
        (TERM the group, short grace, then SIGKILL all retained descendants); a watchdog that is still the owner's
        child dies in the same sweep and the Pod is left behind."""
        owner = subprocess.Popen([sys.executable, "-c", self.owner_script(close=False)], stdout=subprocess.PIPE,
                                 start_new_session=True)
        wd_pid = int(owner.stdout.readline())
        owner.stdout.close()
        self.assertEqual(len(self.data()["pods"]), 1)
        tree = _descendants(owner.pid)
        for pid in [owner.pid, *tree]:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        owner.wait()
        self.assertNotIn(wd_pid, tree, "watchdog is still in the owner's process tree")
        for _ in range(100):
            if not self.data()["pods"]:
                break
            time.sleep(0.1)
        self.assertEqual(self.data()["pods"], {}, "watchdog removed the orphaned Pod")

    def test_watchdog_is_disarmed_by_close(self):
        out = subprocess.run([sys.executable, "-c", self.owner_script(close=True)], capture_output=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr.decode()[-500:])
        wd_pid = int(out.stdout.split()[0])
        time.sleep(0.5)
        with self.assertRaises(ProcessLookupError):
            os.kill(wd_pid, 0)
        deletes = [c for c in self.calls() if c["args"][0] == "delete"]
        self.assertEqual(len(deletes), 1, "only close() deleted; the watchdog did nothing")

    def test_watchdog_refuses_persistent(self):
        with self.assertRaises(ValueError):
            Sandbox(cwd=str(self.task), config=dict(self.cfg, agent_sandbox_persistent=True), watchdog=True)

    # ---- 0.5.0rc2: Pod shapes that need more than the defaults (e.g. a rootless BuildKit) -----
    def test_extra_security_fields_render_only_when_set(self):
        plain = pod_manifest(self.spec(), name="p", namespace="n", labels={})
        c = plain["spec"]["containers"][0]
        self.assertEqual(c["securityContext"], {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,
                                                "capabilities": {"drop": ["ALL"]}})
        self.assertNotIn("readinessProbe", c)
        self.assertIn("fsGroup", plain["spec"]["securityContext"])
        probe = {"exec": {"command": ["buildctl", "debug", "workers"]}, "periodSeconds": 1, "failureThreshold": 60}
        s = self.spec(allow_privilege_escalation=True, add_caps=("SETUID", "SETGID"), seccomp="Unconfined",
                      apparmor="Unconfined", omit_fs_group=True, readiness_probe=probe,
                      mounts=(Mount("/etc/cfg", config_map="cfg", read_only=True, name="cfg"),))
        m = pod_manifest(s, name="p", namespace="n", labels={})
        c = m["spec"]["containers"][0]
        self.assertEqual(c["securityContext"], {
            "allowPrivilegeEscalation": True, "readOnlyRootFilesystem": True,
            "capabilities": {"drop": ["ALL"], "add": ["SETUID", "SETGID"]},
            "seccompProfile": {"type": "Unconfined"}, "appArmorProfile": {"type": "Unconfined"}})
        self.assertEqual(c["readinessProbe"], probe)
        self.assertNotIn("fsGroup", m["spec"]["securityContext"])
        self.assertEqual(m["spec"]["volumes"], [{"name": "cfg", "configMap": {"name": "cfg"}}])
        self.assertEqual(c["volumeMounts"], [{"name": "cfg", "mountPath": "/etc/cfg", "readOnly": True}])

    def test_image_mount_renders_an_image_volume_read_only(self):
        ref = "registry.example/bundle@sha256:" + "a" * 64
        s = self.spec(mounts=(Mount("/opt/pi/node_modules", image=ref, sub_path="opt/pi/node_modules", name="bundle"),
                              Mount("/opt/pi-ext", image=ref, sub_path="opt/pi-ext", name="bundle-ext",
                                    image_pull_policy="Never")))
        m = pod_manifest(s, name="p", namespace="n", labels={})
        self.assertEqual(m["spec"]["volumes"], [
            {"name": "bundle", "image": {"reference": ref, "pullPolicy": "IfNotPresent"}},
            {"name": "bundle-ext", "image": {"reference": ref, "pullPolicy": "Never"}}])
        self.assertEqual(m["spec"]["containers"][0]["volumeMounts"], [
            {"name": "bundle", "mountPath": "/opt/pi/node_modules", "readOnly": True, "subPath": "opt/pi/node_modules"},
            {"name": "bundle-ext", "mountPath": "/opt/pi-ext", "readOnly": True, "subPath": "opt/pi-ext"}])

    def test_image_mount_is_always_read_only_and_exclusive(self):
        ref = "registry.example/bundle@sha256:" + "b" * 64
        with self.assertRaises(ValueError):
            Mount("/x", image=ref, read_only=False)
        with self.assertRaises(ValueError):
            Mount("/x", image=ref, host="/h")
        with self.assertRaises(ValueError):
            Mount("/x", image=ref, config_map="c")
        with self.assertRaises(ValueError):
            Mount("/x", image=ref, size_limit="1Gi")
        with self.assertRaises(ValueError):
            Mount("/x", image=ref, sub_path="../etc")
        with self.assertRaises(ValueError):
            Mount("/x", image=ref, sub_path="/abs")
        with self.assertRaises(ValueError):
            Mount("/x", image=ref, image_pull_policy="Sometimes")
        with self.assertRaises(ValueError):
            Mount("/x", sub_path="a")  # sub_path only with an image mount
        self.assertTrue(Mount("/x", image=ref).read_only)

    def test_bad_extra_fields_refused(self):
        with self.assertRaises(ValueError):
            Mount("/etc/cfg", host="/x", config_map="cfg")
        with self.assertRaises(ValueError):
            self.spec(omit_fs_group=True, fs_group=5)
        with self.assertRaises(ValueError):
            self.spec(add_caps=("setuid; rm",))

    def test_placement_renders_only_when_set(self):
        base = pod_manifest(SandboxSpec(image="img"), name="n", namespace="ns", labels={})["spec"]
        self.assertNotIn("nodeSelector", base)
        self.assertNotIn("tolerations", base)
        tol = {"key": "example.com/host", "operator": "Equal", "value": "b", "effect": "NoSchedule"}
        s = SandboxSpec(image="img", node_selector={"example.com/host": "b"}, tolerations=(tol,))
        spec = pod_manifest(s, name="n", namespace="ns", labels={})["spec"]
        self.assertEqual(spec["nodeSelector"], {"example.com/host": "b"})
        self.assertEqual(spec["tolerations"], [tol])

    def test_bad_placement_refused(self):
        for sel in ({"a b": "x"}, {"k": "bad value!"}, {"k": 1}, {"a..b/host": "b"}, {"a-.b/host": "b"},
                    {"-a.b/host": "b"}, {"/host": "b"}, {("a" * 252) + ".b/host": "b"}, {"k/" + "n" * 64: "b"}):
            with self.assertRaises(ValueError):
                SandboxSpec(image="img", node_selector=sel)
        for ok in ({"a.b/host": "b"}, {"host": "b"}, {"x-1.example.com/n_a.me": ""}, {("a" * 64) + ".b/host": "b"}):
            SandboxSpec(image="img", node_selector=ok)
        for tol in ({"key": "k", "command": "x"}, "NoSchedule"):
            with self.assertRaises(ValueError):
                SandboxSpec(image="img", tolerations=(tol,))

    def test_shell_is_configurable_for_images_without_bash(self):
        sb = self.open(config=dict(self.cfg, agent_sandbox_shell="sh"))
        sb.execute("true")
        execs = [c["args"][c["args"].index("--") + 1:] for c in self.calls() if c["args"][0] == "exec"]
        self.assertTrue(execs)
        self.assertTrue(all(a[0] != "bash" for a in execs), [a[:2] for a in execs])
        self.assertIn(["sh", "-c"], [a[:2] for a in execs])


if __name__ == "__main__":
    unittest.main(verbosity=2)
