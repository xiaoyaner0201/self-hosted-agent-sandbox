"""Admission client of the sandbox platform.

Before a caller (an agent run, a Temporal activity, a CI job) creates a sandbox Pod it asks the host admission service on
the sandbox host (``GET /admit?pod=<name>&mem=<request>&ns=<namespace>``) whether there is room now:
k3s headroom, host MemAvailable, memory pressure (PSI) and a max-sandboxes cap. Not now = wait and ask again
(``retry_s``); sandboxes already running are never touched.

  admit_wait(url, pod, mem, timeout, log=None, namespace="")   poll until admitted or timeout
  admission_hook(url, mem, timeout, log=None, result=None, namespace="")
                                                              the SHAS SDK's ``before_acquire`` callable

The service unreachable for ``SANDBOX_ADMIT_FAILOPEN_S`` (default 20 s) -> admitted with reason
"admit_unreachable": the namespace ResourceQuota still caps the namespace, so a dead helper never blocks every caller.
Only the standard library; no caller-specific code.
"""
from __future__ import annotations

import json
import os
import time
import urllib.parse
import urllib.request


class AdmissionTimeout(RuntimeError):
    """Not admitted within the timeout (the SDK's own AdmissionTimeout is raised by the hook when available)."""


def admit_wait(url: str, pod_name: str, mem: str, timeout: int, log=None, namespace: str = "") -> dict:
    """Returns {"ok", "waited_s", "reason", "polls"}. No url -> admitted at once (only the namespace ResourceQuota
    gates). Not admitted within ``timeout`` -> ok False."""
    t0 = time.time()
    if not url:
        return {"ok": True, "waited_s": 0.0, "reason": "no_admit_url", "polls": 0}
    failopen = float(os.environ.get("SANDBOX_ADMIT_FAILOPEN_S", "20"))
    q = {"pod": pod_name, "mem": mem}
    if namespace:
        q["ns"] = namespace
    q = urllib.parse.urlencode(q)
    polls, last_reason, unreachable_since, logged = 0, "", None, None
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    while True:
        polls += 1
        retry = 3.0
        try:
            with opener.open(url.rstrip("/") + "/admit?" + q, timeout=5) as r:
                ans = json.loads(r.read() or b"{}")
            unreachable_since = None
            last_reason = str(ans.get("reason", ""))
            if ans.get("ok"):
                waited = round(time.time() - t0, 3)
                if log:
                    log("admitted", waited_s=waited, polls=polls, reason=last_reason,
                        **{k: ans.get(k) for k in ("psi_some", "k8s_free_mb", "host_free_mb", "running", "leases")})
                return {"ok": True, "waited_s": waited, "reason": last_reason, "polls": polls}
            retry = float(ans.get("retry_s") or 3)
            if log and last_reason != logged:
                log("admit_queued", reason=last_reason, waited_s=round(time.time() - t0, 1))
                logged = last_reason
        except Exception as exc:  # noqa: BLE001
            last_reason = f"admit_unreachable: {type(exc).__name__}"
            unreachable_since = unreachable_since or time.time()
            if time.time() - unreachable_since >= failopen:
                waited = round(time.time() - t0, 3)
                if log:
                    log("admitted", waited_s=waited, polls=polls, reason="admit_unreachable")
                return {"ok": True, "waited_s": waited, "reason": "admit_unreachable", "polls": polls}
            retry = 2.0
        if time.time() - t0 + retry > timeout:
            return {"ok": False, "waited_s": round(time.time() - t0, 1), "reason": last_reason, "polls": polls}
        time.sleep(retry)


def admission_hook(url: str, mem: str, timeout: int, log=None, result: dict | None = None, namespace: str = "",
                   timeout_exc=AdmissionTimeout):
    """``before_acquire`` for the SDK: blocks until admitted; raises ``timeout_exc`` otherwise (pass the SDK's
    AdmissionTimeout so the SDK and its callers see their own type). ``result`` (a dict) receives admit_wait's answer
    so the caller can log the wait."""
    def hook(spec):
        ans = admit_wait(url, spec.name if spec is not None else "", mem, timeout, log, namespace)
        if result is not None:
            result.update(ans)
        if not ans["ok"]:
            raise timeout_exc(f"no sandbox room after {ans['waited_s']}s ({ans['reason']})")
    return hook


__all__ = ["AdmissionTimeout", "admission_hook", "admit_wait"]
