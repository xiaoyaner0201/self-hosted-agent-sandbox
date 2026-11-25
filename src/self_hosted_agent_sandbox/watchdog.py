"""Detached watchdog: deletes the sandbox when the process that owns it dies without closing it.

Started with ``Sandbox(..., watchdog=True)`` (or ``AGENT_SANDBOX_WATCHDOG=true``) just before the
sandbox is created. It runs in its own session, so a SIGKILL of the owner's whole process group
(a CI runner or workflow worker cancelling a job) does not reach it. The owner keeps the write end of
a pipe; the watchdog blocks reading the other end:

* ``close()`` writes ``done`` and closes the pipe: the watchdog exits and touches nothing;
* the owner dies (any signal, OOM kill, crash): the kernel closes the pipe, the watchdog reads EOF
  without ``done`` and runs the driver's delete command (bounded retries), then exits.

Children the owner starts with ``subprocess`` do not inherit the pipe (``close_fds`` default), so a
lingering ``kubectl exec`` does not keep a dead owner's sandbox alive. A process that ``fork()``s
without exec keeps the pipe open until that child exits too.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time


def start(delete_argv: list[str], log_path: str = "") -> tuple[subprocess.Popen, int]:
    """Spawn the watchdog; returns (process, write fd). Close the fd after writing b'done' to disarm."""
    r, w = os.pipe()
    try:
        proc = subprocess.Popen([sys.executable, "-m", "self_hosted_agent_sandbox.watchdog",
                                 json.dumps({"argv": delete_argv, "log": log_path})],
                                stdin=r, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                start_new_session=True, close_fds=True,
                                env={**os.environ, "PYTHONPATH": _pkg_parent()})
    except BaseException:
        os.close(w)
        raise
    finally:
        os.close(r)
    os.set_inheritable(w, False)
    return proc, w


def _pkg_parent() -> str:
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    extra = os.environ.get("PYTHONPATH", "")
    return here + (os.pathsep + extra if extra else "")


def disarm(fd: int) -> None:
    try:
        os.write(fd, b"done\n")
    except OSError:
        pass
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def _main(arg: str) -> int:
    cfg = json.loads(arg)
    data = b""
    while True:
        try:
            chunk = os.read(0, 64)
        except InterruptedError:
            continue
        except OSError:
            chunk = b""
        if not chunk:
            break
        data += chunk
        if b"done" in data:
            return 0
    rc = None
    for attempt in range(5):
        try:
            rc = subprocess.run(cfg["argv"], stdin=subprocess.DEVNULL, capture_output=True, timeout=60).returncode
        except (OSError, subprocess.SubprocessError):
            rc = -1
        if rc == 0:
            break
        time.sleep(2 * (attempt + 1))
    if cfg.get("log"):
        try:
            with open(cfg["log"], "a") as f:
                f.write(json.dumps({"ev": "watchdog_cleanup", "t": time.time(), "argv": cfg["argv"][-6:],
                                    "rc": rc}) + "\n")
        except OSError:
            pass
    return 0 if rc == 0 else 1


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1]))
