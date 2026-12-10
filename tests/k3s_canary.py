#!/usr/bin/env python3
"""Live-cluster canary of the pod driver and the claim-override question. Disposable namespace, deleted
and read back at the end (also on failure). Needs: kubectl with an admin kubeconfig (to create the
namespace and RBAC), a gVisor RuntimeClass, an image already on the node, the agent-sandbox controller
(only for the claim-override part).

    python3 tests/k3s_canary.py --image <local image> [--namespace shas-canary] [--runtime-class gvisor]
                                [--kubectl kubectl] [--kubeconfig PATH] [--report out.json]

The SDK itself runs with a least-privilege token from cluster/rbac-pod-driver.yaml (namespace renamed),
never with the admin kubeconfig. Exit 0 = every case passed and the namespace is gone.
"""
import argparse
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from self_hosted_agent_sandbox import Mount, Sandbox, SandboxSpec  # noqa: E402

results: list[dict] = []


class opened:
    """``with opened(...) as sb``: close(force_remove=True) on the way out."""

    def __init__(self, **kw):
        self.kw = kw

    def __enter__(self) -> Sandbox:
        self.sb = Sandbox(**self.kw)
        return self.sb

    def __exit__(self, *exc):
        self.sb.close(force_remove=True)


def case(name, fn):
    t0 = time.monotonic()
    try:
        detail = fn()
        results.append({"case": name, "ok": True, "s": round(time.monotonic() - t0, 1), "detail": detail})
        print(f"PASS {name} {time.monotonic() - t0:.1f}s {detail if detail else ''}", flush=True)
    except Exception as e:  # noqa: BLE001 - a canary reports, it does not stop at the first failure
        results.append({"case": name, "ok": False, "s": round(time.monotonic() - t0, 1), "error": repr(e)[:600]})
        print(f"FAIL {name}: {e!r}"[:800], flush=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--image", required=True)
    ap.add_argument("--namespace", default="shas-canary")
    ap.add_argument("--runtime-class", default="gvisor")
    ap.add_argument("--kubectl", default="kubectl")
    ap.add_argument("--kubeconfig", default=os.environ.get("KUBECONFIG", ""))
    ap.add_argument("--report", default="")
    ap.add_argument("--skip-claim-poc", action="store_true")
    a = ap.parse_args()
    ns = a.namespace
    if not ns.startswith("shas-canary"):
        sys.exit("refusing: the canary namespace must start with shas-canary (it is deleted at the end)")
    admin = [a.kubectl] + (["--kubeconfig", a.kubeconfig] if a.kubeconfig else [])

    def k(*args, input=None, check=True, timeout=120):
        r = subprocess.run([*admin, *args], input=input, capture_output=True, text=True, timeout=timeout)
        if check and r.returncode:
            raise RuntimeError(f"kubectl {' '.join(args[:3])}: {r.stderr.strip()[:400]}")
        return r

    if k("get", "namespace", ns, check=False).returncode == 0:
        sys.exit(f"refusing: namespace {ns} already exists (left over? delete it first)")
    work = pathlib.Path(tempfile.mkdtemp(prefix="shas-canary-"))
    os.chmod(work, 0o700)
    started = time.time()
    try:
        k("create", "namespace", ns)
        k("label", "namespace", ns, "app.kubernetes.io/managed-by=shas-canary")
        rbac = (ROOT / "cluster/rbac-pod-driver.yaml").read_text().replace("namespace: sbx-pods", f"namespace: {ns}")
        rbac = rbac.split("\n---\napiVersion: v1\nkind: Secret")[0]  # a short-lived token instead of a Secret
        k("apply", "-f", "-", input=rbac)
        token = k("-n", ns, "create", "token", "agent-sandbox-pod", "--duration=1h").stdout.strip()
        view = json.loads(k("config", "view", "--minify", "--raw", "-o", "json").stdout)
        cluster = view["clusters"][0]["cluster"]
        kc = {"apiVersion": "v1", "kind": "Config", "current-context": "c",
              "clusters": [{"name": "c", "cluster": cluster}],
              "users": [{"name": "u", "user": {"token": token}}],
              "contexts": [{"name": "c", "context": {"cluster": "c", "user": "u", "namespace": ns}}]}
        kcp = work / "kubeconfig"
        kcp.write_text(json.dumps(kc))
        os.chmod(kcp, 0o600)
        cfg = {"agent_sandbox_kubectl": a.kubectl, "agent_sandbox_kubeconfig": str(kcp),
               "agent_sandbox_namespace": ns, "agent_sandbox_idle_ttl": 0}
        spec = SandboxSpec(image=a.image, runtime_class=a.runtime_class, owner="canary-agent", run="r1",
                           resources={"requests": {"cpu": "100m", "memory": "256Mi"},
                                      "limits": {"memory": "512Mi"}},
                           # a read-only root needs a writable HOME (the SDK writes ~/.gitconfig there)
                           env={"HOME": "/home/canary"},
                           mounts=(Mount.empty_dir("/tmp", "256Mi"), Mount.empty_dir("/home/canary", "64Mi")),
                           active_deadline_s=900)

        def pod_count():
            return len(json.loads(k("-n", ns, "get", "pods", "-o", "json").stdout)["items"])

        def basic():
            with opened(session="basic", driver="pod", spec=spec, config=cfg) as sb:
                r = sb.execute("cat /proc/version; id -u; echo $HOME")
                assert r["returncode"] == 0, r
                assert "gvisor" in r["output"].lower() or not a.runtime_class, r["output"][:200]
                assert "10000" in r["output"], r["output"]
                assert sb.execute("exit 7")["returncode"] == 7
                assert "command terminated" not in sb.execute("echo x; exit 3")["output"]
                pod = json.loads(k("-n", ns, "get", "pods", "-o", "json").stdout)["items"][0]
                labels = pod["metadata"]["labels"]
                assert labels.get("agent-sandbox/owner") == "canary-agent", labels  # default label prefix
                assert pod["spec"]["activeDeadlineSeconds"] == 900
                assert pod["spec"].get("runtimeClassName") == (a.runtime_class or None)
            for _ in range(60):
                if pod_count() == 0:
                    return "exec, exit codes, labels, deadline, gone after close"
                time.sleep(1)
            raise AssertionError("pod still present 60s after close")

        def popen_and_signal():
            with opened(session="stream", driver="pod", spec=spec, config=cfg) as sb:
                p = sb.popen(["bash", "-c", "for i in 1 2 3; do echo tick$i; sleep 1; done"], stdout=subprocess.PIPE)
                out = p.stdout.read().decode()
                assert p.wait(timeout=30) == 0 and out.count("tick") == 3, out
                p = sb.popen(["sleep", "600"])
                for _ in range(60):  # exec start-up under gVisor takes a moment: signal once it runs
                    if "sleep600" in sb.execute("cat /proc/[0-9]*/cmdline 2>/dev/null | tr -d '\\0'")["output"]:
                        break
                    time.sleep(0.5)
                assert sb.signal("TERM", "[s]leep 600", kill_after=5)
                try:
                    rc = p.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    ps = sb.execute("for d in /proc/[0-9]*; do echo ${d#/proc/} $(tr '\\0' ' ' < $d/cmdline); done")["output"]
                    p.kill()
                    raise AssertionError(f"exec stream did not end after TERM+KILL; in-sandbox ps: {ps}")
                assert rc != 0, rc
            return "streamed 3 lines; TERM stopped a running command"

        def resize():
            with opened(session="resize", driver="pod", spec=spec, config=cfg) as sb:
                ok = sb.resize(memory="384Mi", limit_memory="768Mi")
                got = json.loads(k("-n", ns, "get", "pods", "-o", "json").stdout)["items"][0]["spec"]["containers"][0]
                restarts = (json.loads(k("-n", ns, "get", "pods", "-o", "json").stdout)["items"][0]
                            .get("status", {}).get("containerStatuses", [{}])[0].get("restartCount"))
                assert ok, "resize returned False"
                assert got["resources"]["limits"]["memory"] == "768Mi", got["resources"]
                assert sb.execute("echo alive")["output"].strip() == "alive"
            return f"limits.memory 512Mi -> 768Mi in place, restarts={restarts}"

        def watchdog_reaps_after_sigkill():
            script = work / "owner.py"
            script.write_text(
                "import sys, time\n"
                f"sys.path.insert(0, {str(ROOT / 'src')!r})\n"
                "from self_hosted_agent_sandbox import Sandbox, SandboxSpec\n"
                "from self_hosted_agent_sandbox import Mount\n"
                f"spec = SandboxSpec(image={a.image!r}, runtime_class={a.runtime_class!r}, owner='canary-agent',"
                " resources={'requests': {'cpu': '100m', 'memory': '128Mi'}}, active_deadline_s=900,"
                " env={'HOME': '/home/canary'}, mounts=(Mount.empty_dir('/tmp'), Mount.empty_dir('/home/canary')))\n"
                f"sb = Sandbox(session='wd', driver='pod', spec=spec, watchdog=True, config={cfg!r})\n"
                "print('ready', flush=True)\n"
                "time.sleep(3600)\n")
            p = subprocess.Popen([sys.executable, str(script)], stdout=subprocess.PIPE, text=True,
                                 start_new_session=True)
            assert p.stdout is not None
            line = p.stdout.readline()
            assert line.strip() == "ready", line
            assert pod_count() == 1
            os.killpg(p.pid, 9)  # owner and its process group are gone: only the detached watchdog remains
            p.wait()
            t0 = time.monotonic()
            while time.monotonic() - t0 < 90:
                if pod_count() == 0:
                    return f"pod deleted {time.monotonic() - t0:.1f}s after SIGKILL of the owner group"
                time.sleep(1)
            raise AssertionError("pod survived its SIGKILLed owner for 90s")

        def admission_hook():
            seen = []
            with opened(session="adm", driver="pod", spec=spec, config=cfg,
                         before_acquire=lambda s: seen.append(s.image)) as sb:
                sb.execute("true")
            assert seen == [a.image], seen
            return "before_acquire saw the resolved spec once"

        case("pod/basic", basic)
        case("pod/popen+signal", popen_and_signal)
        case("pod/resize", resize)
        case("pod/watchdog-after-SIGKILL", watchdog_reaps_after_sigkill)
        case("pod/before_acquire", admission_hook)
        if not a.skip_claim_poc:
            case("claim-override-poc", lambda: claim_override_poc(k, ns, a))
    finally:
        r = k("delete", "namespace", ns, "--wait=true", "--timeout=180s", check=False, timeout=240)
        gone = k("get", "namespace", ns, check=False).returncode != 0
        results.append({"case": "cleanup/namespace-deleted-and-read-back", "ok": gone,
                        "detail": r.stderr.strip()[:200]})
        print(f"{'PASS' if gone else 'FAIL'} cleanup: namespace {ns} {'gone' if gone else 'STILL PRESENT'}")
        for f in work.iterdir():
            f.unlink()
        work.rmdir()
    report = {"namespace": ns, "image": a.image, "runtime_class": a.runtime_class,
              "started": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(started)),
              "seconds": round(time.time() - started), "results": results}
    if a.report:
        pathlib.Path(a.report).write_text(json.dumps(report, indent=1))
    failed = [r["case"] for r in results if not r["ok"]]
    print(f"canary: {len(results) - len(failed)}/{len(results)} passed" + (f"; failed: {failed}" if failed else ""))
    return 1 if failed else 0


def claim_override_poc(k, ns, a):
    """Does a SandboxClaim let each claim override image/resources/env/mounts of its template? If not,
    "one template per Agent + one claim per card" cannot express per-run specs: that is the reason for the
    pod driver. Applies a template with one image and a claim asking for others, reads the resulting Pod."""
    crd = json.loads(k("get", "crd", "sandboxclaims.extensions.agents.x-k8s.io", "-o", "json").stdout)
    version = next(v for v in crd["spec"]["versions"] if v.get("storage")) or next(
        v for v in crd["spec"]["versions"] if v.get("served"))
    api = f"extensions.agents.x-k8s.io/{version['name']}"
    claim_props = sorted(version["schema"]["openAPIV3Schema"]["properties"]["spec"].get("properties", {}))
    controller = ""
    for dep in json.loads(k("get", "deploy", "-A", "-o", "json").stdout)["items"]:
        for c in dep["spec"]["template"]["spec"]["containers"]:
            if "agent-sandbox" in c["image"] or "agent-sandbox" in dep["metadata"]["name"]:
                controller = c["image"].rsplit("/", 1)[-1]
    template = {"apiVersion": api, "kind": "SandboxTemplate",
                "metadata": {"name": "canary-tpl", "namespace": ns},
                # the most permissive policy the template offers: per-claim env may add and override
                "spec": {"envVarsInjectionPolicy": "Overrides", "networkPolicyManagement": "Unmanaged",
                         "podTemplate": {"spec": {
                    "runtimeClassName": a.runtime_class or None,
                    "containers": [{"name": "main", "image": a.image, "command": ["sleep", "infinity"],
                                    "resources": {"requests": {"cpu": "100m", "memory": "128Mi"}},
                                    "env": [{"name": "FROM", "value": "template"}]}]}}}}
    if not a.runtime_class:
        template["spec"]["podTemplate"]["spec"].pop("runtimeClassName")
    pool = {"apiVersion": api, "kind": "SandboxWarmPool", "metadata": {"name": "canary-pool", "namespace": ns},
            "spec": {"replicas": 1, "sandboxTemplateRef": {"name": "canary-tpl"}}}
    k("apply", "-f", "-", input=json.dumps(template) + "\n---\n" + json.dumps(pool))
    wanted = {"image": "registry.invalid/other:1", "memory": "333Mi", "env": "claim"}
    env_schema = version["schema"]["openAPIV3Schema"]["properties"]["spec"]["properties"].get("env", {})
    item = env_schema.get("items", {}).get("properties", {})
    env_entry = {"name": "FROM", "value": wanted["env"]}
    if "containerName" in item:  # v1beta1: per-container env entries
        env_entry["containerName"] = "main"
    # The claim schema has no image/resources/podTemplate field: only env and metadata can differ per claim.
    claim = {"apiVersion": api, "kind": "SandboxClaim", "metadata": {"name": "canary-claim", "namespace": ns},
             "spec": {"warmPoolRef": {"name": "canary-pool"}, "env": [env_entry],
                      "additionalPodMetadata": {"labels": {"sandbox.users.io/per-claim": "yes"}}}}
    attempted = ["env", "additionalPodMetadata.labels"]
    probe = json.loads(json.dumps(claim))
    probe["metadata"]["name"] = "canary-claim-image"
    probe["spec"]["image"] = wanted["image"]
    r_img = k("apply", "--dry-run=server", "-f", "-", input=json.dumps(probe), check=False)
    image_field = "accepted" if r_img.returncode == 0 else r_img.stderr.strip()[:200]
    r = k("apply", "-f", "-", input=json.dumps(claim), check=False)
    accepted = r.returncode == 0
    apply_error = r.stderr.strip()[:300]
    pod = {}
    sandbox_name = ""
    for _ in range(int(os.environ.get("CANARY_CLAIM_WAIT", "120"))):
        c = json.loads(k("-n", ns, "get", "sandboxclaim", "canary-claim", "-o", "json", check=False).stdout or "{}")
        sandbox_name = (c.get("status", {}).get("sandbox") or {}).get("name", "") or (c.get("status", {}).get("sandbox") or {}).get("Name", "")
        if sandbox_name:
            got = k("-n", ns, "get", "pod", sandbox_name, "-o", "json", check=False)
            if got.returncode == 0:
                pod = json.loads(got.stdout)
                break
        time.sleep(1)
    claim_status = (json.loads(k("-n", ns, "get", "sandboxclaim", "canary-claim", "-o", "json", check=False).stdout
                               or "{}").get("status"))
    pods_now = [(p_["metadata"]["name"], p_["status"].get("phase"))
                for p_ in json.loads(k("-n", ns, "get", "pods", "-o", "json").stdout)["items"]]
    if not pod:  # no bound sandbox name: take the claim's Pod by its per-claim label, if any
        for p_ in json.loads(k("-n", ns, "get", "pods", "-o", "json").stdout)["items"]:
            if p_["metadata"].get("labels", {}).get("sandbox.users.io/per-claim") == "yes":
                pod = p_
    c0 = (pod.get("spec", {}).get("containers") or [{}])[0]
    env = {e["name"]: e.get("value") for e in c0.get("env", [])}
    found = {"image": c0.get("image"), "memory": c0.get("resources", {}).get("requests", {}).get("memory"),
             "env.FROM": env.get("FROM"), "label": pod.get("metadata", {}).get("labels", {}).get("sandbox.users.io/per-claim"),
             # adopted from the pool = the pool's Pod name; a new name = the controller created it for this claim
             "pod_name": pod.get("metadata", {}).get("name"),
             "pool_pods_left": [n for n, _ in pods_now if n.startswith("canary-pool-")]}
    k("-n", ns, "delete", "sandboxclaim", "canary-claim", "--wait=false", check=False)
    overridable = {"image": found["image"] == wanted["image"], "resources": found["memory"] == wanted["memory"],
                   "env": found["env.FROM"] == wanted["env"], "labels": found["label"] == "yes"}
    return {"controller": controller, "api": api, "claim_spec_fields": claim_props, "override_fields_tried": sorted(attempted),
            "claim_accepted": accepted, "apply_error": apply_error, "env_item_fields": sorted(item),
            "image_field_on_claim": image_field, "sandbox": sandbox_name, "claim_status": claim_status,
            "pods": pods_now, "pod_got": found,
            "overridable": overridable,
            "verdict": ("image and resources come only from the template: per-run specs need one template "
                        "(and pool) per spec" if not (overridable["image"] or overridable["resources"])
                        else "image/resources overridable per claim: see overridable")}


if __name__ == "__main__":
    sys.exit(main())
