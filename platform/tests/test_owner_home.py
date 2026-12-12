"""The owner's persistent HOME (platform 0.3.0), offline.

  * ensure_home creates <owner>/home owned by the sandbox uid (when root), never through a planted link;
  * quota: post_home prunes only rebuildable caches (login state stays), records usage outside home/, and the next
    home_mount_mode is read-only only while still over quota;
  * the snapshot covers env/ + shared/ + home/ and excludes home's caches;
  * reset --home-only snapshots and clears home/ only; a full reset clears home/ too; a planted link is never cleared
    through; git stores are never touched;
  * owner_helper prepare/finish: home is prepared only on request, finish records its usage;
  * agent-env repo-config: the per-run key file goes to the run's own dir, HOME gets a link; a second run (concurrent
    or later) of the same owner reuses the link, the user's own file or link is never replaced, a dangling link is
    left for the next run to point back at its own file.
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import pathlib
import sys
import tempfile
import unittest

PLAT = pathlib.Path(__file__).resolve().parent.parent
for _p in (PLAT / "owners", PLAT):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))
import agent_env  # noqa: E402
import agent_reset  # noqa: E402
import cold_store  # noqa: E402


def agent_env_tool():
    path = str(PLAT / "owners" / "agent_env_tool" / "agent-env")
    spec = importlib.util.spec_from_loader("agent_env_tool_mod", importlib.machinery.SourceFileLoader("agent_env_tool_mod", path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Home(unittest.TestCase):
    def setUp(self):
        self.t = pathlib.Path(tempfile.mkdtemp())
        self.o = self.t / "owners" / "agent" / "dev-a"
        self.o.mkdir(parents=True)

    def test_ensure_home_and_planted_link(self):
        h = agent_env.ensure_home(self.o)
        self.assertEqual(h, self.o / "home")
        self.assertTrue(h.is_dir())
        other = self.t / "owners" / "agent" / "dev-b" / "home"
        other.mkdir(parents=True)
        o2 = self.t / "owners" / "agent" / "dev-c"
        o2.mkdir(parents=True)
        os.symlink(other, o2 / "home")
        self.assertIsNone(agent_env.ensure_home(o2))
        self.assertEqual(list(other.iterdir()), [])

    def test_quota_prunes_caches_keeps_login_state(self):
        h = agent_env.ensure_home(self.o)
        (h / ".lark-cli").mkdir()
        (h / ".lark-cli" / "config.json").write_text("{}")
        (h / ".local" / "share" / "lark-cli").mkdir(parents=True)
        (h / ".local" / "share" / "lark-cli" / "master.key").write_bytes(b"k" * 64)
        (h / ".npm" / "_cacache").mkdir(parents=True)
        (h / ".npm" / "_cacache" / "blob").write_bytes(b"x" * 300_000)
        (h / ".cache" / "pip").mkdir(parents=True)
        (h / ".cache" / "pip" / "w").write_bytes(b"y" * 300_000)
        self.assertEqual(agent_env.home_mount_mode(h, 100_000), (False, ""))  # nothing recorded yet
        r = agent_env.post_home(h, 100_000)
        self.assertGreater(r["pruned_bytes"], 500_000)
        self.assertFalse(r["next_readonly"])
        self.assertFalse((h / ".npm").exists() or (h / ".cache").exists())
        self.assertTrue((h / ".lark-cli" / "config.json").is_file())
        self.assertTrue((h / ".local" / "share" / "lark-cli" / "master.key").is_file())
        self.assertFalse((h / "home-usage.json").exists())  # usage lives outside home/
        self.assertTrue((self.o / "env-state" / "home-usage.json").is_file())
        # still over quota after pruning (login state is not a cache): next run read-only, with a reason
        (h / "big").write_bytes(b"z" * 200_000)
        r = agent_env.post_home(h, 100_000)
        self.assertTrue(r["next_readonly"])
        ro, why = agent_env.home_mount_mode(h, 100_000)
        self.assertTrue(ro)
        self.assertIn("quota", why)
        (h / "big").unlink()
        agent_env.post_home(h, 100_000)
        self.assertFalse(agent_env.home_mount_mode(h, 100_000)[0])

    def test_prune_never_follows_a_link(self):
        h = agent_env.ensure_home(self.o)
        victim = self.t / "victim"
        victim.mkdir()
        (victim / "keep").write_text("x")
        os.symlink(victim, h / ".cache")
        agent_env.prune_home_caches(h)
        self.assertTrue((victim / "keep").is_file())

    def test_snapshot_dirs_and_excludes(self):
        agent_env.ensure_dirs(self.o)
        self.assertEqual(agent_env.snapshot_dirs(self.o), [str(self.o / "env"), str(self.o / "shared")])
        agent_env.ensure_home(self.o)
        self.assertEqual(agent_env.snapshot_dirs(self.o)[-1], str(self.o / "home"))
        ex = agent_env.snapshot_excludes(self.o)
        self.assertIn(str(self.o / "home" / ".npm"), ex)
        self.assertIn(str(self.o / "env" / "cache"), ex)
        self.assertNotIn(str(self.o / "home" / ".local" / "share"), ex)
        # a planted link in home's place is not snapshotted
        o2 = self.t / "owners" / "agent" / "dev-c"
        agent_env.ensure_dirs(o2)
        os.symlink(self.t, o2 / "home")
        self.assertNotIn(str(o2 / "home"), agent_env.snapshot_dirs(o2))


class Reset(unittest.TestCase):
    def setUp(self):
        self.t = pathlib.Path(tempfile.mkdtemp())
        os.environ["SCHEDULER_AGENT_DATA_ROOT"] = str(self.t)
        self.o = self.t / "owners" / "agent" / "dev-a"
        agent_env.ensure_dirs(self.o)
        agent_env.ensure_home(self.o)
        (self.o / "env" / "bin" / "tool").write_text("t")
        (self.o / "shared" / "handoff").write_text("h")
        (self.o / "home" / ".gitconfig").write_text("[broken")
        (self.o / "home" / ".config").mkdir()
        (self.o / "home" / ".config" / "x").write_text("x")
        self.store = self.o / "skills"
        (self.store / ".git").mkdir(parents=True)
        (self.store / "a.md").write_text("skill")
        self.cfg = self.t / "restic.json"
        self.cfg.write_text("{}")
        self.snaps: list[list[str]] = []
        self._real = cold_store.snapshot_paths
        cold_store.snapshot_paths = lambda cfg, who, paths, **kw: (
            self.snaps.append(list(paths)),
            {"ok": True, "snapshot_id": "s1"} if paths else {"ok": False, "reason": "no_paths"})[1]

    def tearDown(self):
        cold_store.snapshot_paths = self._real
        os.environ.pop("SCHEDULER_AGENT_DATA_ROOT", None)

    def test_home_only(self):
        rc, rec = agent_reset.reset("dev-a", False, "test", "bad .gitconfig", str(self.cfg), pods_fn=lambda a: [],
                                    settle_secs=0, home_only=True)
        self.assertEqual(rc, 0, rec)
        self.assertEqual(rec["op"], "reset-home")
        self.assertEqual(self.snaps, [[str(self.o / "home")]])
        self.assertEqual(list((self.o / "home").iterdir()), [])
        self.assertTrue((self.o / "env" / "bin" / "tool").is_file())
        self.assertTrue((self.o / "shared" / "handoff").is_file())
        self.assertEqual((self.store / "a.md").read_text(), "skill")
        self.assertFalse((self.o / "env-state" / "resetting").exists())

    def test_shared_usage_record_survives_home_only_and_is_voided_by_a_full_reset(self):
        # over-quota record -> the next run would get shared/ read-only; a full reset empties shared/, so the record
        # must go too (else the empty area stays read-only until some run finishes); a HOME-only reset keeps it
        rec = json.dumps({"bytes": 6 * 2**30, "quota": 5 * 2**30, "t": 1.0})
        (self.o / "env-state" / "shared-usage.json").write_text(rec)
        rc, _ = agent_reset.reset("dev-a", False, "test", "", str(self.cfg), pods_fn=lambda a: [], settle_secs=0,
                                  home_only=True)
        self.assertEqual(rc, 0)
        self.assertTrue(agent_env.shared_mount_mode(self.o, 5 * 2**30)[0])
        rc, _ = agent_reset.reset("dev-a", False, "test", "", str(self.cfg), pods_fn=lambda a: [], settle_secs=0)
        self.assertEqual(rc, 0)
        self.assertEqual(agent_env.shared_mount_mode(self.o, 5 * 2**30), (False, ""))

    def test_full_reset_clears_home_too(self):
        rc, rec = agent_reset.reset("dev-a", False, "test", "", str(self.cfg), pods_fn=lambda a: [], settle_secs=0)
        self.assertEqual(rc, 0, rec)
        self.assertEqual(sorted(self.snaps[0]), sorted(str(self.o / n) for n in ("env", "shared", "home")))
        self.assertEqual(list((self.o / "home").iterdir()), [])
        self.assertFalse((self.o / "env" / "bin" / "tool").exists())
        self.assertEqual((self.store / "a.md").read_text(), "skill")

    def test_busy_refused_and_no_snapshot_refused(self):
        rc, rec = agent_reset.reset("dev-a", False, "t", "", str(self.cfg), pods_fn=lambda a: ["pod/x"],
                                    settle_secs=0, home_only=True)
        self.assertEqual(rc, 3)
        self.assertTrue((self.o / "home" / ".gitconfig").exists())
        rc, rec = agent_reset.reset("dev-a", False, "t", "", str(self.t / "none.json"), pods_fn=lambda a: [],
                                    settle_secs=0, home_only=True)
        self.assertEqual(rc, 4)
        self.assertTrue((self.o / "home" / ".gitconfig").exists())

    def test_home_created_while_the_reset_waits_is_cleared(self):
        import shutil
        shutil.rmtree(self.o / "home")

        def pods(_a):  # a run admitted just before the marker creates HOME, then ends
            agent_env.ensure_home(self.o)
            (self.o / "home" / ".gitconfig").write_text("[late")
            return []
        rc, rec = agent_reset.reset("dev-a", False, "t", "", str(self.cfg), pods_fn=pods, settle_secs=0,
                                    home_only=True)
        self.assertEqual(rc, 0, rec)
        self.assertEqual(list((self.o / "home").iterdir()), [])

    def test_readonly_marker_never_written_through_a_link(self):
        h = agent_env.ensure_home(self.o)
        victim = self.t / "victim.txt"
        victim.write_text("keep")
        os.symlink(victim, h / ".readonly")
        agent_env.write_readonly_marker(h, True, "over quota")
        self.assertEqual(victim.read_text(), "keep")
        self.assertFalse((h / ".readonly").is_symlink())
        self.assertIn("over quota", (h / ".readonly").read_text())
        agent_env.write_readonly_marker(h, False, "")
        self.assertFalse((h / ".readonly").exists())

    def test_home_store_appearing_behind_the_gate_is_refused(self):
        def pods(_a):  # a run admitted before the marker lays out a store named home
            (self.o / "home" / ".git").mkdir()
            return []
        for force in (False, True):
            rc, rec = agent_reset.reset("dev-a", False, "t", "", str(self.cfg), pods_fn=pods, settle_secs=0,
                                        home_only=True, force=force)
            self.assertEqual(rc, 3, rec)
            self.assertTrue((self.o / "home" / ".gitconfig").is_file())
            import shutil
            shutil.rmtree(self.o / "home" / ".git")

    def test_finish_leaves_a_home_git_store_alone(self):
        import importlib
        os.environ["OWNER_DATA_ROOT"] = str(self.t)
        try:
            import owner_helper
            oh = importlib.reload(owner_helper)
            import shutil
            shutil.rmtree(self.o / "home")
            (self.o / "home" / ".git").mkdir(parents=True)
            (self.o / "home" / ".npm").mkdir()
            (self.o / "home" / ".npm" / "tracked").write_bytes(b"x" * 50_000)
            fin = oh.op_finish({"owner": "agent:dev-a", "card": "c1-abcd", "card_ref": "REF-1", "task": "t1",
                                "home_quota_bytes": 10}, b"")
            self.assertTrue(fin["ok"], fin)
            self.assertTrue((self.o / "home" / ".npm" / "tracked").is_file())
            self.assertNotIn("home_bytes", fin)
        finally:
            os.environ.pop("OWNER_DATA_ROOT", None)

    def test_legacy_home_store_is_never_cleared(self):
        import shutil
        shutil.rmtree(self.o / "home")
        (self.o / "home" / ".git").mkdir(parents=True)
        (self.o / "home" / "unit.md").write_text("store")
        for home_only in (True, False):
            rc, rec = agent_reset.reset("dev-a", False, "t", "", str(self.cfg), pods_fn=lambda a: [], settle_secs=0,
                                        home_only=home_only)
            self.assertEqual(rc, 3, rec)
            self.assertTrue((self.o / "home" / "unit.md").is_file())

    def test_never_clears_through_a_link(self):
        victim = self.t / "victim"
        victim.mkdir()
        (victim / "keep").write_text("x")
        import shutil
        shutil.rmtree(self.o / "home")
        os.symlink(victim, self.o / "home")
        rc, rec = agent_reset.reset("dev-a", False, "t", "", str(self.cfg), pods_fn=lambda a: [], settle_secs=0,
                                    home_only=True)
        self.assertEqual(rc, 0, rec)
        self.assertTrue((victim / "keep").is_file())

    def test_cli_flag(self):
        import contextlib
        import io
        buf = io.StringIO()
        os.environ["SCHEDULER_RESTIC_CONFIG"] = str(self.cfg)
        real = agent_reset.running_pods
        agent_reset.running_pods = lambda a: []
        try:
            with contextlib.redirect_stdout(buf):
                rc = agent_reset.main(["reset", "dev-a", "--home-only", "--dry-run"])
        finally:
            agent_reset.running_pods = real
            os.environ.pop("SCHEDULER_RESTIC_CONFIG", None)
        self.assertEqual(rc, 0)
        rec = json.loads(buf.getvalue())
        self.assertEqual(rec["op"], "reset-home")
        self.assertEqual(list(rec["before"]), ["home"])
        self.assertTrue((self.o / "home" / ".gitconfig").exists())


class Helper(unittest.TestCase):
    def setUp(self):
        self.t = pathlib.Path(tempfile.mkdtemp())
        os.environ["OWNER_DATA_ROOT"] = str(self.t)
        import importlib
        import owner_helper
        self.h = importlib.reload(owner_helper)

    def tearDown(self):
        os.environ.pop("OWNER_DATA_ROOT", None)

    def _call(self, op, **kw):
        return self.h.handle(json.dumps({"op": op, **kw}).encode())

    def test_prepare_finish(self):
        base = dict(owner="agent:dev-a", card="c1-aaaa", card_ref="T-1", base_image="img:1", agent_env=True)
        r = self._call("prepare", **base)
        self.assertTrue(r["ok"], r)
        self.assertNotIn("home", r)  # only on request
        r = self._call("prepare", **base, home=True, home_quota_bytes=1000)
        self.assertTrue(r["ok"], r)
        home = pathlib.Path(r["home"])
        self.assertEqual(home, self.t / "owners" / "agent" / "dev-a" / "home")
        self.assertFalse(r["home_readonly"])
        (home / "big").write_bytes(b"x" * 5000)
        f = self._call("finish", owner="agent:dev-a", card="c1-aaaa", card_ref="T-1", task="t1",
                       home_quota_bytes=1000)
        self.assertTrue(f["ok"], f)
        self.assertGreaterEqual(f["home_bytes"], 5000)
        r = self._call("prepare", **base, home=True, home_quota_bytes=1000)
        self.assertTrue(r["home_readonly"])
        self.assertTrue((home / ".readonly").is_file())


    def test_shared_quota_and_usage_report(self):
        # shared/ has no rebuildable part: over quota the next run gets it read-only (marker inside, decision outside);
        # no quota requested (older callers) = never read-only. finish reports every layer's usage for a dashboard.
        base = dict(owner="agent:dev-s", card="c1-ssss", card_ref="T-1", base_image="img:1", agent_env=True)
        r = self._call("prepare", **base, shared_quota_bytes=2**20)
        self.assertTrue(r["ok"], r)
        self.assertFalse(r["shared_readonly"])
        shared = pathlib.Path(r["shared"])
        (shared / "handoff.bin").write_bytes(b"x" * 3 * 2**20)
        f = self._call("finish", owner="agent:dev-s", card="c1-ssss", card_ref="T-1", task="t1", shared_quota_bytes=2**20)
        self.assertTrue(f["ok"], f)
        self.assertGreaterEqual(f["shared_bytes"], 3 * 2**20)
        self.assertEqual(sorted(f["usage"]), ["env", "gradle_tail", "m2_tail", "shared"])
        self.assertEqual(f["usage"]["shared"]["quota"], 2**20)
        r = self._call("prepare", **dict(base, card="c2-ssss"), shared_quota_bytes=2**20)
        self.assertTrue(r["shared_readonly"])
        self.assertIn("quota", r["shared_readonly_reason"])
        self.assertTrue((shared / ".readonly").is_file())
        self.assertTrue((shared / "handoff.bin").is_file())  # never pruned
        r = self._call("prepare", **dict(base, card="c3-ssss"))  # caller without a shared quota
        self.assertFalse(r["shared_readonly"])
        (shared / "handoff.bin").unlink()
        f = self._call("finish", owner="agent:dev-s", card="c3-ssss", card_ref="T-3", task="t3", shared_quota_bytes=2**20)
        r = self._call("prepare", **dict(base, card="c4-ssss"), shared_quota_bytes=2**20)
        self.assertFalse(r["shared_readonly"])
        self.assertFalse((shared / ".readonly").exists())

    def test_usage_report_reads_only_recorded_state(self):
        o = self.t / "owners" / "agent" / "dev-u"
        (o / "env-state").mkdir(parents=True)
        (o / "env-state" / "usage.json").write_text(json.dumps({"bytes": 7, "quota": 20, "t": 1.0}))
        (o / "env-state" / "home-usage.json").write_text("not json")
        rep = agent_env.usage_report(o)
        self.assertEqual(rep, {"env": {"bytes": 7, "quota": 20, "t": 1.0}})


class RepoConfig(unittest.TestCase):
    def setUp(self):
        self.t = pathlib.Path(tempfile.mkdtemp())
        self.src = self.t / "repo"
        self.src.mkdir()
        (self.src / "npmrc").write_text("//g/repo/x/:_authToken=K1\n")
        (self.src / "settings.xml").write_text("<settings>K1</settings>")
        self.home = self.t / "home"
        self.home.mkdir()
        self.mod = agent_env_tool()

    def test_link_not_copy(self):
        run = self.t / "run-a"
        done = self.mod.install_repo_config(str(self.src), str(self.home), str(run))
        self.assertEqual(sorted(done), [".m2/settings.xml", ".npmrc"])
        for rel, fn in ((".npmrc", "npmrc"), (".m2/settings.xml", "settings.xml")):
            p = self.home / rel
            self.assertTrue(p.is_symlink())
            self.assertEqual(os.readlink(p), str(run / fn))
        self.assertEqual(oct(os.stat(run / "npmrc").st_mode & 0o777), "0o600")
        self.assertIn("K1", (self.home / ".npmrc").read_text())
        # no key in HOME itself
        for root, _d, files in os.walk(self.home):
            for f in files:
                p = pathlib.Path(root, f)
                if not p.is_symlink():
                    self.assertNotIn("K1", p.read_text())

    def test_readonly_home_without_links_does_not_fail(self):
        if os.geteuid() == 0:
            self.skipTest("root ignores directory modes")
        run = self.t / "run-ro"
        os.chmod(self.home, 0o555)  # HOME mounted read-only (over quota)
        try:
            done = self.mod.install_repo_config(str(self.src), str(self.home), str(run))
        finally:
            os.chmod(self.home, 0o755)
        self.assertEqual(done, [])
        self.assertTrue((run / "npmrc").is_file())  # the run's own copy is still there

    def test_platform_links_match_the_sweep_keep_list(self):
        targets = {os.path.join(self.mod.REPO_RUN_DIR, fn) for fn in self.mod.REPO_USER_PATHS}
        self.assertEqual(targets, set(agent_env.PLATFORM_LINK_TARGETS))

    def test_second_run_same_link_text_and_user_file_wins(self):
        run = self.t / "run"
        self.mod.install_repo_config(str(self.src), str(self.home), str(run))
        import shutil
        shutil.rmtree(run)  # the first run ended: its /tmp is gone, the link dangles
        self.assertFalse((self.home / ".npmrc").exists())
        (self.src / "npmrc").write_text("//g/repo/x/:_authToken=K2\n")
        done = self.mod.install_repo_config(str(self.src), str(self.home), str(run))  # next run, same /tmp path
        self.assertIn(".npmrc", done)
        self.assertIn("K2", (self.home / ".npmrc").read_text())
        # the user's own file or own link is kept
        h2 = self.t / "home2"
        (h2 / ".m2").mkdir(parents=True)
        (h2 / ".m2" / "settings.xml").write_text("<mine/>")
        os.symlink("/elsewhere/npmrc", h2 / ".npmrc")
        self.assertEqual(self.mod.install_repo_config(str(self.src), str(h2), str(self.t / "run2")), [])
        self.assertEqual((h2 / ".m2" / "settings.xml").read_text(), "<mine/>")
        self.assertEqual(os.readlink(h2 / ".npmrc"), "/elsewhere/npmrc")


if __name__ == "__main__":
    unittest.main()
