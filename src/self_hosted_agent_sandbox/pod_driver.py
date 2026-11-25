"""``pod`` driver: one disposable Pod per Sandbox, rendered from a :class:`SandboxSpec`.

No warm pool, no SandboxClaim: the Pod is created with ``kubectl create``, waited Ready, used through
``kubectl exec`` and deleted on close. Everything above the driver seam (routing, env file, code sync,
strict receipt) is the same Sandbox code as for the other drivers; with ``sync="none"`` (this driver's
default) nothing is copied: the spec's host mounts already put the task files at the same paths.

Backstops for a host process that dies without closing: the spec's ``active_deadline_s`` (cluster side)
and the opt-in detached watchdog (``watchdog=True``, see watchdog.py). A Pod has no renewable expiry,
so ``renew`` is a no-op.
"""
from __future__ import annotations

import json
import logging
import time
from dataclasses import replace
from urllib.parse import quote

from .spec import SandboxSpec, pod_manifest

logger = logging.getLogger("self_hosted_agent_sandbox.core")


class PodDriver:
    name = "pod"

    def __init__(self, sb, cc: dict, spec: SandboxSpec | None):
        from .core import _cfg
        if spec is None:
            raise ValueError("agent-sandbox: the pod driver needs spec=SandboxSpec(...)")
        self.sb = sb
        self.spec = spec
        self.quota_wait = float(_cfg(cc, "agent_sandbox_quota_wait", "AGENT_SANDBOX_QUOTA_WAIT", 0))
        # kubectl >= 1.30 execs over WebSocket by default; through some apiservers its client ping times out
        # on long streams and kubectl then exits 1 although the command succeeded. SPDY streams cleanly.
        ws = str(_cfg(cc, "agent_sandbox_kubectl_websockets", "AGENT_SANDBOX_KUBECTL_WEBSOCKETS", False)).lower()
        self.websockets = ws in ("true", "1", "yes")
        self.startup: dict = {}

    def resolve(self) -> SandboxSpec:
        """The spec with its final Pod name (what ``before_acquire`` sees)."""
        if not self.spec.name:
            self.spec = replace(self.spec, name=self.spec.pod_name(self.sb._app, self.sb._task_label))
        return self.spec

    def manifest(self) -> dict:
        sb, spec = self.sb, self.resolve()
        return pod_manifest(spec, name=spec.name, namespace=sb._ns,
                            labels=spec.standard_labels(sb._app, sb._task_label),
                            annotations=spec.standard_annotations())

    def _kubectl_env_prefix(self) -> list[str]:
        return [] if self.websockets else ["env", "KUBECTL_REMOTE_COMMAND_WEBSOCKETS=false"]

    def exec_argv(self, *argv: str, stdin: bool = False) -> list[str]:
        sb = self.sb
        return [*self._kubectl_env_prefix(),
                *sb._k("exec", *(["-i"] if stdin else []), sb._pod, "-c", self.spec.container, "--", *argv)]

    def prepare(self, dirs: list[str]) -> None:
        """Mounts and emptyDirs come from the spec; nothing to create."""

    def renew(self) -> None:
        """A Pod has no renewable expiry (activeDeadlineSeconds can only shrink)."""

    def acquire(self) -> None:
        from .core import Allocation
        sb = self.sb
        manifest = self.manifest()
        name = manifest["metadata"]["name"]
        t_first = time.monotonic()
        sb._observe_allocation(Allocation(sb._ns, name, pod=name, driver="pod"))  # before an ambiguous create
        deadline = t_first + max(0.0, self.quota_wait)
        while True:
            r = sb._run_k("create", "-f", "-", inp=json.dumps(manifest), timeout=30)
            if r.returncode == 0:
                break
            if "exceeded quota" in r.stderr and time.monotonic() < deadline:
                time.sleep(3)  # the namespace ResourceQuota is full: queue until room or quota_wait
                continue
            raise RuntimeError(f"agent-sandbox: pod create failed: {r.stderr.strip()[:300]}")
        t_created = time.monotonic()
        w = sb._run_k("wait", "--for=condition=Ready", f"pod/{name}", f"--timeout={int(sb._claim_timeout)}s",
                      timeout=sb._claim_timeout + 15)
        if w.returncode != 0:
            sb._run_k("delete", "pod", name, "--ignore-not-found=true", "--grace-period=1", "--wait=false")
            raise RuntimeError(f"agent-sandbox: pod {name} not Ready within {sb._claim_timeout}s: "
                               f"{w.stderr.strip()[:200]}")
        t_ready = time.monotonic()
        obj = {}
        g = sb._run_k("get", "pod", name, "-o", "json", timeout=20)
        if g.returncode == 0:
            obj = json.loads(g.stdout or "{}")
        uid = obj.get("metadata", {}).get("uid", "")
        sb._observe_allocation(Allocation(sb._ns, name, uid, "", "", name, uid, bool(uid), driver="pod"))
        sb._claim = sb._pod = name
        st = obj.get("status", {})
        conds = {c.get("type"): c.get("lastTransitionTime") for c in st.get("conditions", [])}
        cs = (st.get("containerStatuses") or [{}])[0]
        self.startup = {"create_s": round(t_created - t_first, 3), "ready_s": round(t_ready - t_created, 3),
                        "k8s_created": obj.get("metadata", {}).get("creationTimestamp"),
                        "k8s_scheduled": conds.get("PodScheduled"), "k8s_ready": conds.get("Ready"),
                        "k8s_started": ((cs.get("state") or {}).get("running") or {}).get("startedAt"),
                        "image_id": cs.get("imageID", "")}
        logger.info("agent-sandbox: pod %s Ready in %.2fs", name, t_ready - t_first)

    def remove(self) -> None:
        sb = self.sb
        r = sb._run_k("delete", "pod", sb._pod or sb._claim, "--ignore-not-found=true", "--grace-period=1",
                      "--wait=false")
        logger.info("agent-sandbox: deleted pod %s rc=%s", sb._pod or sb._claim, r.returncode)

    def resize(self, memory: str | None, limit_memory: str | None, cpu: str | None) -> bool:
        return resize_pod(self.sb, self.spec.container, memory, limit_memory, cpu)

    def watchdog_argv(self, allocation) -> list[str]:
        return [*self.sb._k("delete", "pod", allocation.pod or allocation.claim, "--ignore-not-found=true",
                            "--grace-period=1", "--wait=false")]

    def release_config(self) -> dict:
        return {"agent_sandbox_driver": "pod", "agent_sandbox_kubectl": self.sb._kubectl,
                "agent_sandbox_kubeconfig": self.sb._kubeconfig}

    @staticmethod
    def release_allocation(cls, allocation, *, config, timeout, poll_interval, on_allocation):
        """Delete this exact Pod (UID precondition) and verify the API reports it absent."""
        from .core import ReleaseError, _bare_kubectl
        if not allocation.namespace or not (allocation.pod or allocation.claim):
            raise ValueError("allocation needs namespace and pod")
        sb = _bare_kubectl(cls, config, allocation.namespace)
        target = allocation._replace(pod=allocation.pod or allocation.claim)
        end = time.monotonic() + timeout

        def remaining():
            left = end - time.monotonic()
            if left <= 0:
                raise TimeoutError("verified release deadline exceeded")
            return left

        def get():
            r = sb._run_k("get", "pod", target.pod, "--ignore-not-found", "-o", "json", timeout=remaining())
            remaining()
            if r.returncode:
                raise RuntimeError(f"kubectl get failed: {r.stderr.strip()[:300]}")
            if not r.stdout.strip():
                return None
            obj = json.loads(r.stdout)
            meta = obj.get("metadata", {})
            if meta.get("name") != target.pod or meta.get("namespace") != target.namespace or not meta.get("uid"):
                raise RuntimeError(f"invalid identity for pod/{target.pod}")
            if target.pod_uid and meta["uid"] != target.pod_uid:
                raise RuntimeError(f"UID changed for pod/{target.pod}; refusing name reuse")
            return obj

        try:
            obj = get()
            if obj is None:
                return target  # never created, or already gone
            if not target.pod_uid:
                uid = obj["metadata"]["uid"]
                target = target._replace(claim_uid=uid, pod_uid=uid, inventoried=True)
            if on_allocation is not None:
                on_allocation(target)  # persist the complete target before delete, every attempt
            path = f"/api/v1/namespaces/{quote(target.namespace, safe='')}/pods/{quote(target.pod, safe='')}"
            opts = {"apiVersion": "v1", "kind": "DeleteOptions", "gracePeriodSeconds": 1,
                    "preconditions": {"uid": target.pod_uid}}
            r = sb._run_k("delete", "--raw=" + path, "-f", "-", inp=json.dumps(opts), timeout=remaining())
            if r.returncode and "NotFound" not in r.stderr and "not found" not in r.stderr:
                raise RuntimeError(f"kubectl delete failed: {r.stderr.strip()[:300]}")
            while get() is not None:
                time.sleep(min(poll_interval, remaining()))
            return target
        except BaseException as error:
            if not isinstance(error, Exception):
                setattr(error, "allocation", target)
                raise
            raise ReleaseError(f"agent-sandbox: release not verified: {error}", target) from error

    @staticmethod
    def release_session(cls, cc: dict, label: str) -> int:
        from .core import _bare_kubectl, _cfg
        sb = _bare_kubectl(cls, cc, str(_cfg(cc, "agent_sandbox_namespace", "AGENT_SANDBOX_NAMESPACE", "sbx")))
        prefix = str(_cfg(cc, "agent_sandbox_label_prefix", "AGENT_SANDBOX_LABEL_PREFIX", "agent-sandbox/"))
        r = sb._run_k("delete", "pod", "-l", f"{prefix}session={label}", "--ignore-not-found=true",
                      "--grace-period=1", "--wait=false", "-o", "name")
        if r.returncode != 0:
            raise RuntimeError(f"agent-sandbox: release failed: {r.stderr.strip()[:300]}")
        return len([x for x in r.stdout.split() if x])


def resize_pod(sb, container: str, memory: str | None, limit_memory: str | None, cpu: str | None) -> bool:
    """In-place resize of the sandbox Pod's requests (and memory limit) through ``pods/resize``.

    Needs Kubernetes in-place Pod resize (1.33+ beta, on by default) and RBAC ``patch`` on
    ``pods/resize``. Returns False when the API refuses (not supported, not allowed, infeasible).
    """
    res: dict = {}
    if memory or cpu:
        res["requests"] = {k: v for k, v in (("memory", memory), ("cpu", cpu)) if v}
    if limit_memory:
        res["limits"] = {"memory": limit_memory}
    if not res or not sb._pod:
        return False
    patch = {"spec": {"containers": [{"name": container, "resources": res}]}}
    r = sb._run_k("patch", "pod", sb._pod, "--subresource", "resize", "--type", "strategic",
                  "-p", json.dumps(patch), timeout=15)
    if r.returncode != 0:
        logger.warning("agent-sandbox: resize %s refused: %s", sb._pod, r.stderr.strip()[:200])
    return r.returncode == 0

