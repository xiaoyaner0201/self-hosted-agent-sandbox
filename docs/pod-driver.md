# Pod driver — one Pod per Sandbox, specified per call

```python
from self_hosted_agent_sandbox import Mount, Sandbox, SandboxSpec

spec = SandboxSpec(
    image="registry.example/agent-env:1",       # must be on the node (image_pull_policy="Never" by default)
    runtime_class="gvisor", run_as=(10000, 10000), read_only_root=True,
    resources={"requests": {"cpu": "500m", "memory": "2Gi"}, "limits": {"memory": "4Gi"}},
    mounts=(Mount("/workspaces/ws-1/task-1/workdir", host="/srv/runtime/workspaces/ws-1/task-1/workdir"),
            Mount.empty_dir("/tmp", "1Gi"), Mount.empty_dir("/home/agent", "256Mi")),
    env={"HOME": "/home/agent", "LANG": "C.UTF-8"}, owner="agent-one", run="r-42",
    active_deadline_s=6 * 3600,
)
sb = Sandbox(session="r-42", driver="pod", spec=spec, sync="none", watchdog=True,
             config={"agent_sandbox_namespace": "sbx-pods"})
print(sb.execute("make test"))       # {"output": ..., "returncode": ...}
sb.close()                           # deletes the Pod
```

**Why not a claim per run?** A `SandboxClaim` (agent-sandbox v1.0.9, `v1beta1`) can only add env (when the
template's `envVarsInjectionPolicy` allows it), extra labels in an allowed domain, PVC templates and lifecycle;
it has no image, resources or pod-template field (`spec.image` is rejected by strict decoding). Measured by
`tests/k3s_canary.py`: env and labels per claim work, image and resources come only from the template. Per-run
specs therefore need one template (and pool) per spec, or this driver.

| Argument | Meaning |
|---|---|
| `spec` | `SandboxSpec`; rendered by `pod_manifest()` (pure, offline: `python -c` it to review) |
| `sync` | `"push-pull"` (default: files travel like the pool driver) or `"none"` (the mounts already share the paths; no push, no pull-back, no remote reset) |
| `before_acquire` | `callable(spec)` run before anything is created (admission, quota); raise `AdmissionTimeout` to refuse |
| `watchdog` | detached reaper: deletes the Pod when the owning process dies, also after SIGKILL of its process group; not with `persistent` |
| `lazy` | claim on the first command that needs the sandbox |

Also: `popen(argv)` streams both ways, `signal(sig, pattern)` signals in the sandbox, `resize(memory=…,
limit_memory=…)` changes memory in place (Kubernetes ≥ 1.33, RBAC `pods/resize` get+patch).

Images that need more than the defaults (0.5.0rc2, all off by default): `allow_privilege_escalation`,
`add_caps=("SETUID", "SETGID")`, `seccomp="Unconfined"`, `apparmor="Unconfined"`, `omit_fs_group=True`,
`readiness_probe={...}` and `Mount("/etc/x", config_map="x", read_only=True)`; with `agent_sandbox_shell="sh"`
the SDK's own scripts run under `sh` (busybox images). Example: a rootless BuildKit build sandbox.

Image volumes (0.5.0rc4): `Mount("/opt/tool", image="registry/tool@sha256:…", sub_path="opt/tool")` mounts the
files of another OCI image read-only (Kubernetes `ImageVolume`, >= 1.33; `image_pull_policy` IfNotPresent by
default). Use it to ship a part that changes faster than the sandbox image (a plugin bundle, a toolchain) and pick
its version per run. Works under gVisor.

Environment: `env` names that look like credentials (`*_TOKEN`, `*_KEY`, `*_SECRET`, `*PASSWORD*`) are refused
unless listed in `secret_env`; `env_allow` restricts names further. Labels: `<prefix>owner|run|app|elastic|session`
(`label_prefix`, default `agent-sandbox/`).

RBAC: [cluster/rbac-pod-driver.yaml](../cluster/rbac-pod-driver.yaml) (pods get/list/create/delete, pods/exec,
pods/resize). It is separate from the pool identity in `rbac.yaml`, which gets no pod create/delete.

Verification: `tests/golden_manifest.py` (field-equal to a scheduler's existing manifests except labels),
`tests/pod_unit.py` (fake kubectl), `tests/k3s_canary.py` / workflow `k3s-canary.yml` (live cluster, disposable
namespace deleted and read back).
