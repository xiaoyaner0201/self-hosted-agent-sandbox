"""Per-owner concurrency slots (platform/owners/owner_slots.py), offline.

  * the (limit+1)-th run of one owner waits (is not failed) and starts as soon as a run gives its slot back;
  * another owner is not held up by this owner's runs;
  * a holder that dies (SIGKILL) frees its slot without any clean-up;
  * timeout raises SlotTimeout; limit 0 = no limit; the limit spec is an int or {"<id>": n, "*": n}.
"""
from __future__ import annotations

import multiprocessing as mp
import os
import pathlib
import signal
import sys
import tempfile
import time
import unittest

PLAT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PLAT / "owners"))
import owner_slots  # noqa: E402

CTX = mp.get_context("fork")


def _hold(owner_dir, limit, secs, q):
    s = owner_slots.acquire(owner_dir, limit, timeout=30, poll=0.05)
    q.put(("got", os.getpid(), s.index, time.monotonic()))
    time.sleep(secs)
    s.release()
    q.put(("released", os.getpid(), s.index, time.monotonic()))


class Slots(unittest.TestCase):
    def setUp(self):
        self.t = pathlib.Path(tempfile.mkdtemp())
        self.a = self.t / "owners" / "agent" / "dev-a"
        self.b = self.t / "owners" / "agent" / "dev-b"

    def test_third_run_waits_then_starts(self):
        a1 = owner_slots.acquire(self.a, 2, timeout=1, poll=0.05)
        a2 = owner_slots.acquire(self.a, 2, timeout=1, poll=0.05)
        self.assertEqual({a1.index, a2.index}, {0, 1})
        self.assertEqual(owner_slots.held(self.a, 2), 2)
        q = CTX.Queue()
        p = CTX.Process(target=_hold, args=(str(self.a), 2, 0, q))
        p.start()
        time.sleep(0.5)
        self.assertTrue(q.empty(), "third run of the same owner must wait while two hold slots")
        a1.release()
        got = q.get(timeout=5)
        self.assertEqual(got[0], "got")
        p.join(5)
        a2.release()
        self.assertEqual(owner_slots.held(self.a, 2), 0)

    def test_other_owner_not_blocked(self):
        held = [owner_slots.acquire(self.a, 2, timeout=1, poll=0.05) for _ in range(2)]
        b = owner_slots.acquire(self.b, 2, timeout=0.5, poll=0.05)
        self.assertTrue(b.held)
        for s in held + [b]:
            s.release()

    def test_timeout_raises_and_logs_wait_once(self):
        s = owner_slots.acquire(self.a, 1, timeout=1)
        events = []
        t0 = time.monotonic()
        with self.assertRaises(owner_slots.SlotTimeout):
            owner_slots.acquire(self.a, 1, timeout=0.4, poll=0.05, log=lambda ev, **kw: events.append(ev))
        self.assertLess(time.monotonic() - t0, 3)
        self.assertEqual(events, ["owner_slot_wait"])
        s.release()

    def test_dead_holder_frees_slot(self):
        q = CTX.Queue()
        p = CTX.Process(target=_hold, args=(str(self.a), 1, 60, q))
        p.start()
        self.assertEqual(q.get(timeout=5)[0], "got")
        os.kill(p.pid, signal.SIGKILL)
        p.join(5)
        s = owner_slots.acquire(self.a, 1, timeout=3, poll=0.05)
        self.assertTrue(s.held)
        s.release()

    def test_concurrent_never_more_than_limit(self):
        q = CTX.Queue()
        ps = [CTX.Process(target=_hold, args=(str(self.a), 2, 0.3, q)) for _ in range(6)]
        for p in ps:
            p.start()
        evs = [q.get(timeout=30) for _ in range(12)]
        for p in ps:
            p.join(5)
        evs.sort(key=lambda e: (e[3], 0 if e[0] == "released" else 1))
        cur = peak = 0
        for e in evs:
            cur += 1 if e[0] == "got" else -1
            peak = max(peak, cur)
        self.assertEqual(peak, 2, evs)

    def test_forked_child_closes_without_freeing_parent_slot(self):
        s = owner_slots.acquire(self.a, 1, timeout=1)
        pid = os.fork()
        if pid == 0:
            s.close_inherited()
            os._exit(0)
        os.waitpid(pid, 0)
        with self.assertRaises(owner_slots.SlotTimeout):
            owner_slots.acquire(self.a, 1, timeout=0.3, poll=0.05)
        s.release()
        owner_slots.acquire(self.a, 1, timeout=1).release()

    def test_no_limit_and_spec(self):
        self.assertFalse(owner_slots.acquire(self.a, 0, timeout=0).held)
        self.assertEqual(owner_slots.limit_for("dev-a", "2"), 2)
        self.assertEqual(owner_slots.limit_for("dev-a", '{"dev-a": 1, "*": 2}'), 1)
        self.assertEqual(owner_slots.limit_for("dev-b", '{"dev-a": 1, "*": 2}'), 2)
        self.assertEqual(owner_slots.limit_for("dev-b", '{"dev-a": 1}', default=3), 3)
        self.assertEqual(owner_slots.limit_for("dev-a", "", default=0), 0)
        self.assertEqual(owner_slots.limit_for("dev-a", "{bad"), 0)
        self.assertEqual(owner_slots.limit_for("dev-a", "x"), 0)

    def test_symlinked_slot_not_followed(self):
        d = self.a / "slots"
        d.mkdir(parents=True)
        target = self.t / "elsewhere"
        target.write_text("keep")
        os.symlink(target, d / "slot-0.lock")
        with self.assertRaises(OSError):
            owner_slots.acquire(self.a, 1, timeout=0.2, poll=0.05)
        self.assertEqual(target.read_text(), "keep")


if __name__ == "__main__":
    unittest.main()
