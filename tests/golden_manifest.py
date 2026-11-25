"""Compatibility gate for the ``pod`` driver: SandboxSpec renders the Pods an existing per-run scheduler makes.

tests/golden/*.json are Pod manifests produced by a production per-card scheduler's own builders (private
values replaced by neutral placeholders, structure untouched): a coding-agent card, a CLI card, and a card on
the agent's own image with a writable root. For each, the equivalent SandboxSpec below must render a Pod
that is equal field by field; only ``metadata.labels`` may differ (the SDK writes its standard labels).
Offline, no cluster. Run: PYTHONPATH=src python3 tests/golden_manifest.py
"""
import json
import pathlib
import sys

from self_hosted_agent_sandbox import Mount, SandboxSpec
from self_hosted_agent_sandbox.spec import pod_manifest

G = pathlib.Path(__file__).resolve().parent / "golden"
O = "/host/owners/agent-one"
T = "/workspaces/ws-1f2e/task-9a8b/workdir"
TH = "/host/runtime/workspaces/ws-1f2e/task-9a8b/workdir"
PROXY = "http://egress-proxy.example:8080"
DEPS = "http://deps-cache.example:8080"
RUN_KEY = "run-0123456789abcdef"

BASE_ENV = {
    "HOME": "/home/agent", "TMPDIR": "/tmp", "PI_SKIP_VERSION_CHECK": "1", "PI_TELEMETRY": "0",
    "PI_CODING_AGENT_DIR": "/home/agent/.pi", "PI_SKILLS_READ_DIR": "/skills/mine",
    "PI_SKILLS_BASELINE_DIR": "/skills/baseline", "PI_SKILLS_STAGING_DIR": "/skills/staging",
    "PI_SCHEDULER_PROXY_URL": PROXY, "PI_SCHEDULER_RUN_KEY": RUN_KEY, "PI_HOME_MODEL": "model-a",
    "PI_THINKING": "medium", "PIP_INDEX_URL": f"{DEPS}/pypi/index/", "PIP_TRUSTED_HOST": "deps-cache.example",
    "npm_config_registry": f"{DEPS}/npm/", "GOPROXY": f"{DEPS}/go", "GOSUMDB": "off",
    "JAVA_TOOL_OPTIONS": "-XX:MaxRAMPercentage=25.0",
    "NPM_CONFIG_PREFIX": "/agent/env/npm", "PIP_CACHE_DIR": "/agent/env/cache/pip",
    "PI_HOME_API_KEY": RUN_KEY, "MULTICA_TOKEN": "mat_standin0123", "PI_EXT_SANDBOX": "1",
    "MULTICA_SERVER_URL": f"{PROXY}/multica",
    "GIT_AUTHOR_NAME": "agent-one", "GIT_AUTHOR_EMAIL": "agent-one@example.invalid",
    "MULTICA_TASK_ID": "task-9a8b-7c6d", "PI_HOME_WORKSPACE_SLUG": "ws-demo",
}
# Per-run keys the scheduler revokes when the card ends: allowed past the credential-name guard on purpose.
SECRETS = frozenset({"PI_SCHEDULER_RUN_KEY", "PI_HOME_API_KEY", "MULTICA_TOKEN"})


def pi_mounts(*, sys_image=False):
    m = [Mount(T, TH, name="task-dir"),
         Mount("/skills/mine", f"{O}/skills/work-abc", read_only=False, host_type="DirectoryOrCreate", name="skills-mine"),
         Mount("/skills/staging", f"{O}/cards/c1/staging", host_type="DirectoryOrCreate", name="skills-staging"),
         Mount("/run/pi-session", f"{O}/cards/c1/session", host_type="DirectoryOrCreate", name="pi-session"),
         Mount.empty_dir("/home/agent", "512Mi", name="home"),
         Mount.empty_dir("/tmp", "1Gi", name="tmp"),
         Mount("/skills/mine/.git", f"{O}/skills/repo.git", read_only=True, name="skills-mine-git"),
         Mount("/skills/shared", "/host/owners/_shared/skills", read_only=True, name="skills-shared"),
         Mount("/pi", f"{O}/cards/c1/pi", name="pi-home"),
         Mount("/agent/env", f"{O}/env", read_only=False, name="agent-env")]
    if sys_image:
        m += [Mount("/agent/env/m2", f"{O}/m2-tail", read_only=True, name="m2-tail"),
              Mount("/agent/env/gradle-ro", f"{O}/gradle-tail", read_only=True, name="gradle-tail"),
              Mount("/agent/card-cache", f"{O}/card-cache/c1-cd34", name="card-cache")]
    m += [Mount("/agent/shared", f"{O}/shared", name="agent-shared"),
          Mount("/skills/baseline", "/host/owners/_baseline/skills", read_only=True, name="skills-base")]
    if sys_image:
        m.append(Mount("/tmp/pi-mcp-xyz", "/host/runtime/tmp/pi-mcp-xyz", read_only=True, name="mcp-ext"))
    m += [Mount(f"{T}/.git/hooks", f"{TH}/.git/hooks", read_only=True, name="git-ro-0"),
          Mount(f"{T}/.git/config", f"{TH}/.git/config", read_only=True, host_type="File", name="git-ro-1")]
    return tuple(m)


def res(req_mem, lim_mem):
    return {"requests": {"cpu": "250m", "memory": req_mem, "ephemeral-storage": "64Mi"},
            "limits": {"cpu": "4", "memory": lim_mem, "ephemeral-storage": "6Gi"}}


OWNER = dict(owner="agent:agent-one", run="task-9a8b-7c6d", elastic=True)

CASES = {
    "pi-card": SandboxSpec(
        image="localhost/pi-sandbox:cand-1", name="pi-agent-one-task-9a8b-7c6d-ab12", working_dir=T,
        resources=res("1Gi", "4Gi"), mounts=pi_mounts(), env=BASE_ENV, secret_env=SECRETS, **OWNER),
    "sys-image-card": SandboxSpec(
        image="localhost/agent-agent-one:7", name="pi-agent-one-task-9a8b-7c6d-cd34", working_dir=T,
        read_only_root=False, resources=res("2Gi", "4Gi"), mounts=pi_mounts(sys_image=True),
        env={**BASE_ENV, "AGENT_SYS_ROOT": "1", "JAVA_HOME": "/agent/env/jdk/current"}, secret_env=SECRETS, **OWNER),
    "cli-card": SandboxSpec(
        image="localhost/cli-sandbox:cand-1", name="cli-codex-agent-one-task-9a8b-ef56", working_dir=T,
        resources=res("1Gi", "4Gi"),
        mounts=(Mount.empty_dir("/home/agent", "1Gi", name="home"), Mount.empty_dir("/tmp", "2Gi", name="tmp"),
                Mount(T, TH, name="rw-0"), Mount("/xfer", f"{O}/cli-runs/x/xfer", name="rw-1"),
                Mount("/cli-state/codex", f"{O}/cli-home/codex/codex", name="rw-2"),
                Mount("/agent/shared", f"{O}/shared", name="rw-3"), Mount("/agent/env", f"{O}/env", name="rw-4"),
                Mount(f"{T}/.git/config", f"{TH}/.git/config", read_only=True, host_type="File", name="ro-0"),
                Mount(f"{T}/.git/hooks", f"{TH}/.git/hooks", read_only=True, name="ro-1")),
        env={"HOME": "/home/agent", "TMPDIR": "/tmp", "IS_SANDBOX": "1", "PIP_INDEX_URL": f"{DEPS}/pypi/index/",
             "CLI_RUN_KEY": RUN_KEY, "MULTICA_SERVER_URL": f"{PROXY}/multica", "CLI_PROVIDER": "codex"},
        secret_env=frozenset({"CLI_RUN_KEY"}), owner="agent:agent-one", run="task-9a8b-7c6d", elastic=True),
}


def diff(a, b, path=""):
    """Every differing leaf path between two JSON values."""
    if type(a) is not type(b):
        return [f"{path}: {type(a).__name__} != {type(b).__name__}"]
    if isinstance(a, dict):
        out = []
        for k in sorted(set(a) | set(b)):
            if k not in a or k not in b:
                out.append(f"{path}.{k}: only in {'golden' if k in a else 'rendered'}")
            else:
                out += diff(a[k], b[k], f"{path}.{k}")
        return out
    if isinstance(a, list):
        if len(a) != len(b):
            return [f"{path}: len {len(a)} != {len(b)}"]
        return [d for i, (x, y) in enumerate(zip(a, b)) for d in diff(x, y, f"{path}[{i}]")]
    return [] if a == b else [f"{path}: {a!r} != {b!r}"]


def spec_from_pod(pod: dict) -> tuple:
    """The SandboxSpec (plus name/namespace/labels/annotations) that should render ``pod`` back exactly.

    Checks that a scheduler's Pod is *expressible* as a SandboxSpec, also for samples that cannot live in this
    repository: ``python3 tests/golden_manifest.py --expressible <pod.json>...`` (exit 1 on any difference;
    field equality, key order not compared)."""
    spec, c = pod["spec"], pod["spec"]["containers"][0]
    vols = {v["name"]: v for v in spec.get("volumes", [])}
    if [m["name"] for m in c.get("volumeMounts", [])] != [v["name"] for v in spec.get("volumes", [])]:
        raise ValueError("volumes and volumeMounts are not in the same order: not expressible as Mounts")
    mounts = []
    for vm in c.get("volumeMounts", []):
        v = vols[vm["name"]]
        if "hostPath" in v:
            mounts.append(Mount(vm["mountPath"], v["hostPath"]["path"], read_only=vm.get("readOnly"),
                                host_type=v["hostPath"].get("type", ""), name=vm["name"]))
        else:
            mounts.append(Mount(vm["mountPath"], read_only=vm.get("readOnly"), name=vm["name"],
                                size_limit=v.get("emptyDir", {}).get("sizeLimit", "")))
    env = {e["name"]: e["value"] for e in c.get("env", [])}
    secret = frozenset(k for k in env if SandboxSpec(image="x")._secretish(k))
    sc, csc = spec.get("securityContext", {}), c.get("securityContext", {})
    s = SandboxSpec(
        image=c["image"], runtime_class=spec.get("runtimeClassName", ""),
        run_as=(sc["runAsUser"], sc["runAsGroup"]),
        fs_group=None if sc.get("fsGroup") == sc["runAsGroup"] else sc.get("fsGroup"),
        read_only_root=csc.get("readOnlyRootFilesystem", False), drop_caps="capabilities" in csc,
        image_pull_policy=c.get("imagePullPolicy", ""), command=tuple(c.get("command", ())),
        working_dir=c.get("workingDir", ""), resources=c.get("resources", {}), mounts=tuple(mounts),
        env=env, secret_env=secret, active_deadline_s=spec.get("activeDeadlineSeconds"),
        termination_grace_s=spec.get("terminationGracePeriodSeconds"), container=c["name"])
    m = pod["metadata"]
    return s, m["name"], m["namespace"], m.get("labels", {}), m.get("annotations")


if sys.argv[1:2] == ["--expressible"]:
    bad = 0
    for f in sys.argv[2:]:
        # samples may carry "<TMP>"-style placeholders for random roots: made absolute for Mount
        pod = json.loads(pathlib.Path(f).read_text().replace('"<TMP>/', '"/<TMP>/'))
        s_, n_, ns_, l_, a_ = spec_from_pod(pod)
        d = diff(pod, pod_manifest(s_, name=n_, namespace=ns_, labels=l_, annotations=a_))
        print(("ok  " if not d else "FAIL"), f, "renders back field-equal (labels included)" if not d else d[:8])
        bad += bool(d)
    sys.exit(1 if bad else 0)

# Every public golden sample also round-trips through spec_from_pod (what a downstream check runs on its
# private samples).
for f in sorted(G.glob("*.json")):
    pod = json.loads(f.read_text())
    s_, n_, ns_, l_, a_ = spec_from_pod(pod)
    assert not diff(pod, pod_manifest(s_, name=n_, namespace=ns_, labels=l_, annotations=a_)), f
print("ok   spec_from_pod round-trips every golden sample")

fails = 0
for name, spec in CASES.items():
    golden = json.loads((G / f"{name}.json").read_text())
    labels = spec.standard_labels("pi", "task-9a8b-7c6d")
    got = pod_manifest(spec, name=spec.pod_name("pi", "task-9a8b-7c6d"), namespace="sbx-lab", labels=labels,
                       annotations=spec.standard_annotations())
    d = [x for x in diff(golden, got) if not x.startswith(".metadata.labels")]
    same_json = (json.dumps({**golden, "metadata": {**golden["metadata"], "labels": None}})
                 == json.dumps({**got, "metadata": {**got["metadata"], "labels": None}}))
    ok = not d and same_json
    std = all(got["metadata"]["labels"].get(f"agent-sandbox/{k}") for k in ("owner", "run", "app", "elastic"))
    print(("ok  " if ok and std else "FAIL"), name, "field-equal except labels" if ok else d[:8] or "key order differs",
          "" if std else "missing standard labels")
    fails += not (ok and std)

# The credential-name guard still refuses what the caller did not name.
try:
    SandboxSpec(image="x", env={"GITHUB_TOKEN": "t"})
    print("FAIL credential-like env refused"); fails += 1
except ValueError:
    print("ok   credential-like env refused unless listed in secret_env")
print(f"failures={fails}")
sys.exit(1 if fails else 0)
