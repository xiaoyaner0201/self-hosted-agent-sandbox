"""Detached watchdog: deletes the sandbox when the process that owns it dies without closing it.

Started with ``Sandbox(..., watchdog=True)`` (or ``AGENT_SANDBOX_WATCHDOG=true``) just before the
sandbox is created. It runs in its own session and is not the owner's descendant: it double-forks
(the intermediate exits at once), so it is reparented to init or the nearest subreaper. A SIGKILL of
the owner's whole process group (a CI runner or workflow worker cancelling a job) does not reach it,
and neither does a supervisor that cancels by walking the owner's process tree and killing every
descendant (agent daemons do that). The owner keeps the write end of a pipe; the watchdog blocks
reading the other end:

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


class Detached:
    """Handle of the detached watchdog (not a child of this process): ``pid``, ``poll()``, ``wait()``."""

    def __init__(self, pid: int):
        self.pid = pid

    def poll(self):
        try:
            os.kill(self.pid, 0)
        except ProcessLookupError:
            return 0
        except PermissionError:
            return None
        try:  # a zombie waiting for its new parent to reap it has exited for our purposes
            with open(f"/proc/{self.pid}/stat") as f:
                return 0 if f.read().rsplit(")", 1)[1].split()[0] == "Z" else None
        except OSError:
            return None

    def wait(self, timeout: float | None = None):
        end = None if timeout is None else time.monotonic() + timeout
        while self.poll() is None:
            if end is not None and time.monotonic() > end:
                raise subprocess.TimeoutExpired(f"watchdog {self.pid}", timeout)
            time.sleep(0.05)
        return 0


def start(delete_argv: list[str], log_path: str = "") -> tuple[Detached, int]:
    """Spawn the watchdog; returns (handle, write fd). Close the fd after writing b'done' to disarm.

    ``--detach`` makes the launched process fork the real watchdog, report its pid and exit, so the
    watchdog is no longer in this process's tree (reparented) and keeps running when a supervisor
    kills every descendant of the owner."""
    r, w = os.pipe()
    try:
        launcher = subprocess.Popen([sys.executable, "-m", "self_hosted_agent_sandbox.watchdog", "--detach",
                                     json.dumps({"argv": delete_argv, "log": log_path})],
                                    stdin=r, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                    start_new_session=True, close_fds=True,
                                    env={**os.environ, "PYTHONPATH": _pkg_parent()})
        try:
            out, _ = launcher.communicate(timeout=30)
            pid = int(out.split()[0])
        except BaseException:
            launcher.kill()
            launcher.wait()
            raise RuntimeError("agent-sandbox: watchdog did not start") from None
    except BaseException:
        os.close(w)
        raise
    finally:
        os.close(r)
    os.set_inheritable(w, False)
    return Detached(pid), w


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


def _detach(arg: str) -> int:
    """Fork the watchdog, print its pid, exit: the watchdog's parent becomes init / the subreaper."""
    pid = os.fork()
    if pid:
        sys.stdout.write(f"{pid}\n")
        sys.stdout.flush()
        os._exit(0)
    try:
        os.setsid()
    except OSError:
        pass
    devnull = os.open(os.devnull, os.O_WRONLY)
    os.dup2(devnull, 1)
    os.close(devnull)
    os._exit(_main(arg))


if __name__ == "__main__":
    if sys.argv[1:2] == ["--detach"]:
        sys.exit(_detach(sys.argv[2]))
    sys.exit(_main(sys.argv[1]))
