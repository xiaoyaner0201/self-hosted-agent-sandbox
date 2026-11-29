"""Holder lease on a sandbox Pod: proof that the process owning the Pod is still alive.

Why: the SDK watchdog deletes a Pod when its owner dies, but it lives next to the owner. When the whole scheduler
container is recreated (an upgrade, an OOM of the container, a Docker restart), the owner, its detached finisher and
the watchdog die together and the card's Pod stays in the cluster with nobody to delete it.

Contract, both sides:

  * the Pod is created with the annotation ``<SANDBOX_LABEL_PREFIX>lease`` (value ``"0"``: created, not renewed yet);
  * while a process holds the Pod it overwrites that annotation every ``every`` seconds (`Holder`, a daemon thread;
    one ``kubectl annotate``, i.e. ``patch pods`` that the scheduler's ServiceAccount already has);
  * the host reaper (a deployment service, not in this package) only looks at Pods that carry the annotation; it deletes one when,
    by the reaper's own clock, the annotation has not changed for its grace period (default 300 s = 10 missed
    renewals), with the Pod's uid and resourceVersion as preconditions, so a renewal that lands in between wins.

Pods without the annotation (CI runners, long-lived claims, the owner helper, Pods of a caller that predates
this) are never touched by the reaper. Holder clocks never matter: the reaper only compares "changed or
not", so clock skew between the caller's host and the sandbox host is irrelevant.

A forked process does not inherit the thread: the finisher starts its own Holder after the fork (same Pod), and the
launcher's Holder ends with the launcher.
"""
from __future__ import annotations

import os
import subprocess
import threading
import time

ANNOTATION = os.environ.get("SANDBOX_LABEL_PREFIX", "agent-sandbox/") + "lease"
INITIAL = "0"
DEFAULT_EVERY = 30.0


def enabled(env=None) -> bool:
    """``SANDBOX_POD_LEASE`` (default on); ``0`` = no annotation, no renewals (the reaper ignores the Pod)."""
    env = os.environ if env is None else env
    return str(env.get("SANDBOX_POD_LEASE", "1")).strip() not in ("0", "false", "no", "")


def pod_annotations(env=None) -> dict[str, str]:
    """What the Pod is created with (empty when leases are off)."""
    return {ANNOTATION: INITIAL} if enabled(env) else {}


class Holder:
    """Renews the lease of one Pod until ``stop()``, the Pod is gone, or the process exits (daemon thread)."""

    def __init__(self, kubectl: str, kubeconfig: str, namespace: str, pod: str, every: float = DEFAULT_EVERY,
                 log=None):
        self.argv = [kubectl, *(["--kubeconfig", kubeconfig] if kubeconfig else []), "-n", namespace]
        self.namespace, self.pod, self.every = namespace, pod, max(1.0, float(every))
        self.renewals = 0
        self.failures = 0
        self._log = log or (lambda ev, **kw: None)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def renew(self) -> bool:
        """One renewal. False when the Pod no longer exists (the thread then ends)."""
        value = f"{time.time():.0f}.{self.renewals + 1}"
        try:
            r = subprocess.run([*self.argv, "annotate", "pod", self.pod, "--overwrite", f"{ANNOTATION}={value}"],
                               stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20)
        except (OSError, subprocess.SubprocessError) as exc:
            self.failures += 1
            self._log("pod_lease_error", pod=self.pod, error=str(exc)[:200])
            return True
        if r.returncode == 0:
            self.renewals += 1
            return True
        if "NotFound" in r.stderr or "not found" in r.stderr:
            return False
        self.failures += 1
        if self.failures in (1, 10) or self.failures % 60 == 0:
            self._log("pod_lease_error", pod=self.pod, failures=self.failures, error=r.stderr.strip()[:200])
        return True

    def _run(self) -> None:
        while not self._stop.wait(self.every):
            if not self.renew():
                self._log("pod_lease_end", pod=self.pod, reason="pod_gone", renewals=self.renewals)
                return

    def start(self) -> "Holder":
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name=f"lease-{self.pod}", daemon=True)
            self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()


def hold(kube: dict, pod: str, env=None, log=None) -> Holder | None:
    """Start a Holder for ``pod`` with the scheduler's kubectl settings (``kube``: kubectl / kubeconfig / namespace);
    None when leases are off or there is no Pod name."""
    env = os.environ if env is None else env
    if not pod or not enabled(env):
        return None
    every = float(env.get("SANDBOX_POD_LEASE_EVERY", DEFAULT_EVERY) or DEFAULT_EVERY)
    return Holder(kube["kubectl"], kube.get("kubeconfig", ""), kube["namespace"], pod, every, log).start()
