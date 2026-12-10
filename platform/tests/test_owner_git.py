"""Per-owner git store (platform/owners/owner_git.py), offline: the caller's layout decides what a unit is.

  * a unit is committed on its own, with the layout's tag in the subject and <owner>@<email_domain> as author;
  * a unit name outside the layout's rule, a missing index file or frontmatter key, a disallowed sub-directory and an
    index that grows past the cap are refused and the work tree is restored; shrinking an oversized index is allowed;
  * a frozen store reverts writes and says so with the layout's text;
  * sweep reverts what did not come through commit_unit (kept as a patch), keeps the caller's bookkeeping files;
  * the cross-sandbox O_EXCL lock excludes a second writer and is taken over when stale;
  * layouts from JSON (SANDBOX_STORE_LAYOUTS) are checked: unknown keys and bad types are refused.
"""
from __future__ import annotations

import json
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest

PLAT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PLAT / "owners"))
import owner_git  # noqa: E402

NOTES = owner_git.Layout(name="notes", tag="note", unit_re=r"^[a-z][a-z0-9-]{1,30}$", index_file="INDEX.md",
                         frontmatter=("name", "summary"), index_max_bytes=400, split_hint="move details to parts/",
                         allowed_subdirs=("parts",), email_domain="example.invalid", unit_label="note",
                         frozen_message="notes are paused for this owner")


def git(repo, *a):
    return subprocess.run(["git", "-C", str(repo), *a], capture_output=True, text=True, check=True).stdout.strip()


class Base(unittest.TestCase):
    def setUp(self):
        self.t = pathlib.Path(tempfile.mkdtemp())
        self.owner_root = self.t / "owners" / "job" / "nightly"
        self.owner_root.mkdir(parents=True)
        self.repo = self.owner_root / NOTES.name
        owner_git.prepare(self.repo, "nightly", NOTES)

    def write(self, unit, body="x", **fm):
        d = self.repo / unit
        d.mkdir(parents=True, exist_ok=True)
        fm = {"name": unit, "summary": "s", **fm}
        head = "".join(f"{k}: {v}\n" for k, v in fm.items() if v is not None)
        (d / "INDEX.md").write_text(f"---\n{head}---\n{body}\n")
        return d


class Commit(Base):
    def test_commit_subject_and_author(self):
        self.write("build-cache")
        r = owner_git.commit_unit(self.repo, "nightly", "build-cache", "RUN-1", "t1", NOTES)
        self.assertEqual(r["status"], "committed", r)
        self.assertEqual(git(self.repo, "log", "-1", "--format=%s|%ae"),
                         "note(RUN-1): update build-cache|nightly@example.invalid")
        self.assertEqual(owner_git.commit_unit(self.repo, "nightly", "build-cache", "RUN-1", "t1", NOTES)["status"],
                         "no_changes")

    def test_absent_unit_never_commits_other_units(self):
        self.write("other-unit")
        before = git(self.repo, "rev-parse", "HEAD")
        r = owner_git.commit_unit(self.repo, "nightly", "absent-unit", "RUN-1", "t1", NOTES)
        self.assertEqual(r["status"], "no_changes", r)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), before)
        self.assertIn("other-unit/", git(self.repo, "status", "--porcelain", "--untracked-files=all"))

    def test_plain_git_trusts_the_repo_like_git(self):
        # root + a work tree chowned to the sandbox uid: both helpers must pass safe.directory for this repo
        import unittest.mock as um
        seen = []
        real = owner_git.subprocess.run
        def spy(argv, *a, **k):
            seen.append(argv)
            return real(argv, *a, **k)
        with um.patch.object(owner_git.subprocess, "run", spy):
            owner_git.head(self.repo)
        self.assertIn(f"safe.directory={self.repo}", seen[-1])

    def test_refusals_restore_the_tree(self):
        self.assertEqual(owner_git.commit_unit(self.repo, "nightly", "Bad_Name", "R", "t", NOTES)["status"], "bad_name")
        self.write("no-summary", summary=None)
        r = owner_git.commit_unit(self.repo, "nightly", "no-summary", "R", "t", NOTES)
        self.assertEqual(r["status"], "rejected", r)
        self.assertFalse((self.repo / "no-summary").exists(), "a refused new unit is removed")
        d = self.write("odd-dir")
        (d / "bin").mkdir()
        (d / "bin" / "x").write_text("x")
        self.assertEqual(owner_git.commit_unit(self.repo, "nightly", "odd-dir", "R", "t", NOTES)["status"], "rejected")

    def test_growth_cap_with_shrink_allowed(self):
        self.write("big", "y" * 300)
        self.assertEqual(owner_git.commit_unit(self.repo, "nightly", "big", "R1", "t", NOTES)["status"], "committed")
        self.write("big", "y" * 500)
        r = owner_git.commit_unit(self.repo, "nightly", "big", "R2", "t", NOTES)
        self.assertEqual(r["status"], "rejected", r)
        self.assertIn("move details to parts/", r["message"])
        self.assertIn("y" * 300 + "\n", (self.repo / "big" / "INDEX.md").read_text())  # restored to the committed one

    def test_frozen(self):
        self.write("a-note")
        owner_git.frozen_marker(self.owner_root, NOTES).write_text("by test\n")
        self.assertTrue(owner_git.is_frozen(self.owner_root, NOTES))
        r = owner_git.commit_unit(self.repo, "nightly", "a-note", "R", "t", NOTES)
        self.assertEqual((r["status"], r["message"]), ("frozen", "notes are paused for this owner"))
        self.assertFalse((self.repo / "a-note").exists())


class Sweep(Base):
    def test_sweep_reverts_and_keeps_bookkeeping(self):
        self.write("kept")
        owner_git.commit_unit(self.repo, "nightly", "kept", "R1", "t", NOTES)
        self.write("stray")
        (self.repo / ".usage.json").write_text('{"n": 1}\n')
        r = owner_git.sweep(self.repo, "nightly", "R2", self.t / "sweeps", NOTES, meta_keep=(".usage.json",))
        self.assertEqual(r["swept"], ["stray"], r)
        self.assertFalse((self.repo / "stray").exists())
        self.assertTrue((self.repo / ".usage.json").exists())
        self.assertTrue(any((self.t / "sweeps").rglob("*")), "the swept change is kept for forensics")


class Lock(Base):
    def test_excl_lock(self):
        release = owner_git.excl_lock(self.repo, "first")
        t0 = time.time()
        with self.assertRaises(Exception):
            owner_git.excl_lock(self.repo, "second", wait=0.5, stale=60)
        self.assertLess(time.time() - t0, 5)
        release()
        owner_git.excl_lock(self.repo, "third", wait=1)()

    def test_stale_lock_taken_over(self):
        owner_git.excl_lock(self.repo, "dead-writer")  # never released
        owner_git.excl_lock(self.repo, "next", wait=5, stale=0.5)()


class Prepare(unittest.TestCase):
    """Several first runs of one owner start together: none may lose a ``git init`` / first-commit race."""

    def _race(self, fn, n=8):
        import multiprocessing as mp
        ctx = mp.get_context("fork")
        repo = pathlib.Path(tempfile.mkdtemp()) / "owners" / "job" / "nightly" / NOTES.name
        barrier, q = ctx.Barrier(n), ctx.Queue()

        def work():
            barrier.wait()
            try:
                fn(repo)
                q.put("ok")
            except Exception as exc:  # noqa: BLE001
                q.put(repr(exc)[:200])
        ps = [ctx.Process(target=work) for _ in range(n)]
        for p in ps:
            p.start()
        for p in ps:
            p.join(60)
        return repo, [q.get(timeout=5) for _ in ps]

    def test_concurrent_prepare(self):
        for _ in range(5):
            repo, res = self._race(lambda r: owner_git.prepare(r, "nightly", NOTES))
            self.assertEqual(res, ["ok"] * len(res), res)
            self.assertEqual(git(repo, "rev-list", "--count", "HEAD"), "1")

    def test_ensure_repo_locked(self):
        repo, res = self._race(lambda r: owner_git.ensure_repo_locked(r, "nightly", NOTES))
        self.assertEqual(res, ["ok"] * len(res), res)
        self.assertEqual(git(repo, "log", "-1", "--format=%ae"), "nightly@example.invalid")
        self.assertEqual(owner_git.ensure_repo_locked(repo, "nightly", NOTES), git(repo, "rev-parse", "HEAD"))


class SysPackages(unittest.TestCase):
    def test_partial_failure_keeps_installed_packages_for_replay(self):
        import sys_image
        root = pathlib.Path(tempfile.mkdtemp())
        sys_image.record(root, "c1", "t1", "p1", ["curl", "broken=1.0"],
                         {"ok": False, "installed": {"curl": "8.0"}, "secs": 1})
        self.assertEqual(sys_image.desired(root), ["curl"])


class Registry(unittest.TestCase):
    def test_layouts_from_json(self):
        reg = {"notes": NOTES.to_dict(), "_aliases": {"note-freeze": ["store-freeze", "--store", "notes"]}}
        cfg = {"SANDBOX_STORE_LAYOUTS": json.dumps(reg)}
        self.assertEqual(owner_git.registered(cfg)["notes"], NOTES)
        self.assertEqual(owner_git.registered_aliases(cfg)["note-freeze"][0], "store-freeze")
        for bad in ({"notes": {**NOTES.to_dict(), "evil": 1}}, {"notes": {**NOTES.to_dict(), "index_max_bytes": "9"}},
                    {"other": NOTES.to_dict()}):
            with self.assertRaises(ValueError):
                owner_git.registered({"SANDBOX_STORE_LAYOUTS": json.dumps(bad)})
        self.assertEqual(owner_git.registered({}), {})


if __name__ == "__main__":
    unittest.main()
