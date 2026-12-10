"""Per-owner concurrency: at most N runs of one owner hold a sandbox at the same time.

A caller (one process per run) takes a slot before it creates the run's sandbox and gives it back when the run ends.
More runs than slots wait here, before anything is created; they are not failed. Slots are flock()ed files under
the owner dir, so they need no service, are released by the kernel when the holder dies (SIGKILL, container restart)
and work across the processes of one host that share the owner's data dir:

  <owner dir>/slots/slot-<i>.lock      i = 0 .. limit-1

Waiting order: polling, not a fair queue. Runs of one owner usually arrive seconds apart and the poll is short, so
the practical order is close to arrival order; a strict FIFO would need a ticket file, not worth it at N <= a few.
A lower limit while runs are holding higher slots only bites once those runs end (higher slot files are not taken).
Not a cluster-wide count: two hosts holding the same owner dir on different disks count separately.

    slot = acquire(owner_dir, limit=2, timeout=3600, log=print)   # blocks; raises SlotTimeout
    ...                                                            # create the sandbox, run
    slot.release()

``limit_for(owner_id, spec, default)`` reads a limit spec: an integer for everyone, or JSON {"<id>": n, "*": n}.
A limit of 0 (or a spec that does not parse) means no limit.
"""
from __future__ import annotations

import fcntl
import json
import os
import pathlib
import time

SLOTS_DIR = "slots"


class SlotTimeout(Exception):
    pass


class Slot:
    def __init__(self, fd: int | None, index: int, waited_s: float, path: str = ""):
        self._fd = fd
        self.index = index
        self.waited_s = waited_s
        self.path = path

    @property
    def held(self) -> bool:
        return self._fd is not None

    def release(self) -> None:
        fd, self._fd = self._fd, None
        if fd is None:
            return
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def close_inherited(self) -> None:
        """In a forked child: drop this process's copy of the descriptor WITHOUT unlocking (flock belongs to the open
        file, shared with the parent; LOCK_UN here would free the parent's slot). The slot stays with the parent."""
        fd, self._fd = self._fd, None
        if fd is not None:
            os.close(fd)

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.release()


NO_LIMIT = Slot(None, -1, 0.0)


def limit_for(owner_id: str, spec: str | int | None, default: int = 0) -> int:
    if spec is None or spec == "":
        return default
    if isinstance(spec, int):
        return max(spec, 0)
    s = str(spec).strip()
    if s.startswith("{"):
        try:
            table = json.loads(s)
        except ValueError:
            return 0
        if not isinstance(table, dict):
            return 0
        v = table.get(owner_id, table.get("*", default))
    else:
        v = s
    try:
        return max(int(v), 0)
    except (TypeError, ValueError):
        return 0


def _try(path: pathlib.Path) -> int | None:
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    return fd


def held(owner_dir: str | os.PathLike, limit: int) -> int:
    """How many of the first ``limit`` slots are taken right now (for logs and probes)."""
    d = pathlib.Path(owner_dir) / SLOTS_DIR
    n = 0
    for i in range(limit):
        p = d / f"slot-{i}.lock"
        if not p.exists():
            continue
        fd = _try(p)
        if fd is None:
            n += 1
        else:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
    return n


def acquire(owner_dir: str | os.PathLike, limit: int, timeout: float, poll: float = 2.0, log=None) -> Slot:
    """Block until one of the owner's ``limit`` slots is free; ``limit`` <= 0 returns at once without a slot.

    ``log(event, **fields)`` gets ``owner_slot_wait`` once when the run has to wait and ``owner_slot`` when it got
    one. Raises SlotTimeout after ``timeout`` seconds without a slot (nothing was created; the caller decides).
    """
    if limit <= 0:
        return NO_LIMIT
    d = pathlib.Path(owner_dir) / SLOTS_DIR
    d.mkdir(parents=True, exist_ok=True)
    t0 = time.monotonic()
    announced = False
    while True:
        for i in range(limit):
            fd = _try(d / f"slot-{i}.lock")
            if fd is not None:
                waited = round(time.monotonic() - t0, 1)
                if log:
                    log("owner_slot", slot=i, limit=limit, waited_s=waited)
                return Slot(fd, i, waited, str(d / f"slot-{i}.lock"))
        waited = time.monotonic() - t0
        if not announced and log:
            log("owner_slot_wait", limit=limit, held=limit)
            announced = True
        if waited >= timeout:
            raise SlotTimeout(f"all {limit} slots of this owner busy for {round(waited)}s")
        time.sleep(min(poll, max(timeout - waited, 0.05)))


__all__ = ["NO_LIMIT", "Slot", "SlotTimeout", "acquire", "held", "limit_for"]
