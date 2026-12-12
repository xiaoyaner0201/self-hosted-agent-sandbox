"""Shared data root (platform 0.4.0), offline.

A deployment may keep the owner's HOME and shared area on a filesystem every sandbox host mounts (e.g. a JuiceFS
volume) while env/, tails, caches and state stay on the host's own disk:

  * ensure_home / ensure_shared put them under <shared root>/owners/<kind>/<id>/, never through a planted link;
  * home_cache_dirs creates one local dir per HOME_CACHE_DIRS entry (owned by the sandbox uid when root);
  * HOME usage is recorded in the LOCAL env-state (a run cannot forge it through the shared HOME);
  * owner_helper prepare answers the shared home/shared paths plus home_caches; without the setting nothing changes;
  * reset --home-only clears the shared HOME, not a same-named local one.
"""
from __future__ import annotations

import importlib
import json
import os
import pathlib
import sys
import tempfile
import time
import unittest
from unittest import mock

PLAT = pathlib.Path(__file__).resolve().parent.parent
for _p in (PLAT / "owners", PLAT):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))
import agent_env  # noqa: E402


class SharedRoot(unittest.TestCase):
    def setUp(self):
        self.t = pathlib.Path(tempfile.mkdtemp())
        self.local = self.t / "local"
        self.shared = self.t / "shared"
        self.o = self.local / "owners" / "agent" / "dev-a"
        self.o.mkdir(parents=True)
        self.s = agent_env.shared_owner_dir(self.shared, "owners/agent/dev-a")

    def test_home_and_shared_live_on_the_shared_root(self):
        h = agent_env.ensure_home(self.o, self.s)
        sh = agent_env.ensure_shared(self.o, self.s)
        self.assertEqual(h, self.shared / "owners" / "agent" / "dev-a" / "home")
        self.assertEqual(sh, self.shared / "owners" / "agent" / "dev-a" / "shared")
        self.assertTrue(h.is_dir() and sh.is_dir())
        self.assertFalse((self.o / "home").exists())
        # default (no shared root): unchanged
        self.assertEqual(agent_env.ensure_home(self.o), self.o / "home")
        self.assertEqual(agent_env.ensure_shared(self.o), self.o / "shared")

    def test_planted_links_are_never_followed(self):
        victim = self.t / "victim"
        victim.mkdir()
        self.s.parent.mkdir(parents=True)
        os.symlink(victim, self.s)
        self.assertIsNone(agent_env.ensure_home(self.o, self.s))
        self.assertIsNone(agent_env.ensure_shared(self.o, self.s))
        self.assertEqual(list(victim.iterdir()), [])

    def test_owner_path_is_relative_and_inside(self):
        for bad in ("/abs", "../x", "owners/../../x", ""):
            with self.assertRaises(ValueError):
                agent_env.shared_owner_dir(self.shared, bad)

    def test_home_caches_local_and_usage_local(self):
        h = agent_env.ensure_home(self.o, self.s)
        caches = agent_env.home_cache_dirs(self.o)
        self.assertEqual(set(caches), set(agent_env.HOME_CACHE_DIRS))
        for rel, d in caches.items():
            self.assertTrue(pathlib.Path(d).is_dir())
            self.assertTrue(d.startswith(str(self.o / agent_env.HOME_CACHE_LOCAL) + "/"))
            self.assertNotIn("/", pathlib.Path(d).name)
        (h / "cfg").write_bytes(b"x" * 1000)
        agent_env.post_home(h, 10, self.o)
        self.assertTrue((self.o / "env-state" / "home-usage.json").is_file())
        self.assertFalse((self.s / "env-state").exists())  # nothing a run could write to
        self.assertTrue(agent_env.home_mount_mode(h, 10, self.o)[0])
        self.assertFalse(agent_env.home_mount_mode(h, 10)[0])  # without the local state root: no reading

    def test_mount_points_in_shared_home_exist_before_the_mount(self):
        h = agent_env.ensure_home(self.o, self.s)
        caches = agent_env.home_cache_dirs(self.o, h)
        self.assertEqual(set(caches), set(agent_env.HOME_CACHE_DIRS))
        for rel in agent_env.HOME_CACHE_DIRS:
            self.assertTrue((h / rel).is_dir(), rel)
        self.assertTrue((h / ".local" / "share").is_dir())  # a tool can still create ~/.local/share/<tool>
        # a link planted at a mount point (or above it) is never followed: that entry is left out
        victim = self.t / "victim"
        victim.mkdir()
        h2 = agent_env.ensure_home(self.local / "owners" / "agent" / "dev-b",
                                   agent_env.shared_owner_dir(self.shared, "owners/agent/dev-b"))
        os.symlink(victim, h2 / ".cache")
        caches2 = agent_env.home_cache_dirs(self.local / "owners" / "agent" / "dev-b", h2)
        self.assertNotIn(".cache", caches2)
        self.assertIn(".npm", caches2)
        self.assertEqual(list(victim.iterdir()), [])

    def test_planted_cache_link_left_out(self):
        root = self.o / agent_env.HOME_CACHE_LOCAL
        root.mkdir()
        os.symlink(self.t, root / ".cache")
        caches = agent_env.home_cache_dirs(self.o)
        self.assertNotIn(".cache", caches)
        self.assertIn(".npm", caches)


    def test_snapshot_covers_the_shared_home_and_area(self):
        agent_env.ensure_dirs(self.o)
        h = agent_env.ensure_home(self.o, self.s)
        sh = agent_env.ensure_shared(self.o, self.s)
        dirs = agent_env.snapshot_dirs(self.o, self.s)
        self.assertEqual(dirs, [str(self.o / "env"), str(sh), str(h)])
        self.assertNotIn(str(self.o / "shared"), dirs)  # the unused local one
        ex = agent_env.snapshot_excludes(self.o, self.s)
        self.assertIn(str(h / ".npm"), ex)
        self.assertNotIn(str(self.o / "home" / ".npm"), ex)
        # a link planted in place of the shared owner dir: only env/ is taken
        s2 = agent_env.shared_owner_dir(self.shared, "owners/agent/dev-x")
        s2.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(self.t, s2)
        self.assertEqual(agent_env.snapshot_dirs(self.o, s2), [str(self.o / "env")])

    def test_unwritable_mount_point_parent_leaves_the_cache_out(self):
        if os.geteuid() == 0:
            self.skipTest("root ignores directory modes")
        h = agent_env.ensure_home(self.o, self.s)
        (h / ".local").mkdir()
        os.chmod(h / ".local", 0o555)
        try:
            caches = agent_env.home_cache_dirs(self.o, h)
        finally:
            os.chmod(h / ".local", 0o755)
        self.assertNotIn(".local/share/pnpm/store", caches)
        self.assertIn(".cache", caches)

    def test_local_caches_count_towards_the_quota_and_are_pruned(self):
        h = agent_env.ensure_home(self.o, self.s)
        caches = agent_env.home_cache_dirs(self.o, h)
        (pathlib.Path(caches[".npm"]) / "blob").write_bytes(b"x" * 50_000)
        (h / "login").write_text("keep")
        r = agent_env.post_home(h, 20_000, self.o)
        self.assertGreater(r["bytes"], 50_000)
        self.assertGreaterEqual(r["pruned_bytes"], 50_000)
        self.assertFalse((pathlib.Path(caches[".npm"]) / "blob").exists())
        self.assertTrue((h / "login").is_file())

    def test_prune_never_follows_a_swapped_intermediate_component(self):
        h = agent_env.ensure_home(self.o, self.s)
        victim = self.t / "victim"
        (victim / "cache").mkdir(parents=True)
        (victim / "cache" / "keep").write_text("x")
        # what a racing sandbox leaves after the check: ~/.yarn swapped for a link to somewhere else
        os.symlink(victim, h / ".yarn")
        real = agent_env._linked_component
        agent_env._linked_component = lambda base, rel: None  # the check passed before the swap
        try:
            agent_env.prune_home_caches(h)
        finally:
            agent_env._linked_component = real
        self.assertTrue((victim / "cache" / "keep").is_file())
        # a link inside the cache tree is unlinked, never followed
        (h / ".cache" / "sub").mkdir(parents=True)
        os.symlink(victim, h / ".cache" / "sub" / "out")
        agent_env.prune_home_caches(h)
        self.assertFalse((h / ".cache").exists())
        self.assertTrue((victim / "cache" / "keep").is_file())

    def test_pruning_keeps_the_mounted_cache_directories(self):
        h = agent_env.ensure_home(self.o, self.s)
        caches = agent_env.home_cache_dirs(self.o, h)
        d = pathlib.Path(caches[".npm"])
        (d / "sub").mkdir()
        (d / "sub" / "blob").write_bytes(b"x" * 50_000)
        ino = d.stat().st_ino
        agent_env.post_home(h, 20_000, self.o)
        self.assertTrue(d.is_dir())  # a running sandbox's bind mount still points at it
        self.assertEqual(d.stat().st_ino, ino)
        self.assertEqual(list(d.iterdir()), [])

    def test_marker_fallback_never_blocks_on_a_fifo(self):
        if os.geteuid() == 0:
            self.skipTest("root ignores directory modes")
        h = agent_env.ensure_home(self.o, self.s)
        os.mkfifo(h / ".readonly")
        os.chmod(h, 0o555)
        import threading
        errors = []

        def work():
            try:
                agent_env.write_readonly_marker(h, True, "over")
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)
        t = threading.Thread(target=work, daemon=True)
        try:
            t.start()
            t.join(3)
            self.assertFalse(t.is_alive(), "write_readonly_marker blocked on a FIFO")
            self.assertEqual(errors, [], "write_readonly_marker must not raise")
        finally:
            os.chmod(h, 0o755)
            if t.is_alive():  # unblock it
                os.open(h / ".readonly", os.O_RDONLY | os.O_NONBLOCK)

    def test_usage_record_is_replaced_atomically(self):
        h = agent_env.ensure_home(self.o, self.s)
        agent_env.post_home(h, 10, self.o)
        seen = []
        real_replace = os.replace

        def spy(src, dst, *a, **kw):
            seen.append((pathlib.Path(src).name, pathlib.Path(dst).name))
            return real_replace(src, dst, *a, **kw)
        with mock.patch.object(agent_env.os, "replace", spy):
            agent_env.post_home(h, 10, self.o)
        self.assertTrue(any(d == "home-usage.json" for _s, d in seen), seen)
        self.assertEqual([p.name for p in (self.o / "env-state").iterdir() if p.name.endswith(".tmp")], [])

    def test_usage_record_of_an_older_home_generation_is_ignored(self):
        h = agent_env.ensure_home(self.o, self.s)
        (h / "cfg").write_bytes(b"x" * 1000)
        agent_env.post_home(h, 10, self.o, agent_env.home_generation(self.s))
        self.assertTrue(agent_env.home_mount_mode(h, 10, self.o, agent_env.home_generation(self.s))[0])
        agent_env.bump_home_generation(self.s)  # a reset of the shared HOME, e.g. on another host
        self.assertFalse(agent_env.home_mount_mode(h, 10, self.o, agent_env.home_generation(self.s))[0])


    def test_mount_point_creation_never_follows_a_swapped_component(self):
        h = agent_env.ensure_home(self.o, self.s)
        victim = self.t / "victim"
        victim.mkdir()
        os.symlink(victim, h / ".local")  # a running sandbox swapped ~/.local for a link
        self.assertFalse(agent_env._mount_point_owned(h, ".local/share/pnpm/store"))
        self.assertEqual(list(victim.iterdir()), [])
        self.assertTrue(agent_env._mount_point_owned(h, ".cache"))

    def test_marker_failure_does_not_fail_and_updates_an_existing_regular_marker(self):
        if os.geteuid() == 0:
            self.skipTest("root ignores directory modes")
        h = agent_env.ensure_home(self.o, self.s)
        (h / ".readonly").write_text("old\n")
        os.chmod(h, 0o555)
        try:
            agent_env.write_readonly_marker(h, True, "over quota")  # no exception
            self.assertIn("over quota", (h / ".readonly").read_text())
        finally:
            os.chmod(h, 0o755)

    def test_fixown_walks_the_shared_home_and_area(self):
        sys.path.insert(0, str(PLAT))
        import sys_helper
        agent_env.ensure_dirs(self.o)
        agent_env.ensure_home(self.o, self.s)
        agent_env.ensure_shared(self.o, self.s)
        (self.s / "shared" / "root-made").mkdir()
        old = sys_helper.AGENT_DATA, sys_helper.UID
        sys_helper.AGENT_DATA, sys_helper.UID = str(self.local), os.getuid()
        try:
            seen = {}

            def spy(*a, **kw):
                seen.setdefault("tops", []).append(a[0])
                return real(*a, **kw)
            real = os.fwalk
            with mock.patch.object(sys_helper.os, "fwalk", spy):
                self.assertTrue(sys_helper.op_fixown({"owner": "agent:dev-a"}, shared_base=str(self.s))["ok"])
        finally:
            sys_helper.AGENT_DATA, sys_helper.UID = old
        self.assertIn(str(self.s / "shared"), seen["tops"])
        self.assertIn(str(self.s / "home"), seen["tops"])
        self.assertIn(str(self.o / "env"), seen["tops"])
        self.assertNotIn(str(self.o / "shared"), seen["tops"])


class SharedReset(unittest.TestCase):
    """reset with a shared root: canonical shared path, cross-host gate, generation."""

    def setUp(self):
        self.t = pathlib.Path(tempfile.mkdtemp())
        self.data, self.jfs = self.t / "data", self.t / "jfs"
        self.env = mock.patch.dict(os.environ, {"SCHEDULER_AGENT_DATA_ROOT": str(self.data),
                                                "OWNER_SHARED_DATA_ROOT": str(self.jfs)})
        self.env.start()
        sys.modules.pop("agent_reset", None)
        self.ar = importlib.import_module("agent_reset")
        import cold_store
        self.cs, self._real = cold_store, cold_store.snapshot_paths
        self.snaps = []
        cold_store.snapshot_paths = lambda cfg, who, paths, **kw: (self.snaps.append(list(paths)),
                                                                   {"ok": True, "snapshot_id": "s1"})[1]
        self.cfg = self.t / "restic.json"
        self.cfg.write_text("{}")

    def tearDown(self):
        self.cs.snapshot_paths = self._real
        self.env.stop()

    def _shared_owner(self, agent):
        s = agent_env.shared_owner_dir(self.jfs, f"owners/agent/{agent}")
        agent_env.ensure_home(pathlib.Path("/nonexistent"), s)
        agent_env.ensure_shared(pathlib.Path("/nonexistent"), s)
        (s / "home" / ".gitconfig").write_text("[broken")
        (s / "shared" / "handoff").write_text("h")
        return s

    def test_legacy_local_layout_clears_the_canonical_shared_dirs(self):
        legacy = self.data / "dev-a"  # an Agent not migrated to owners/agent/<id> yet
        agent_env.ensure_dirs(legacy)
        s = self._shared_owner("dev-a")
        rc, rec = self.ar.reset("dev-a", False, "t", "", str(self.cfg), pods_fn=lambda a: [], settle_secs=0)
        self.assertEqual(rc, 0, rec)
        self.assertEqual(rec["shared_root"], str(s))
        self.assertEqual(list((s / "home").iterdir()), [])
        self.assertEqual(list((s / "shared").iterdir()), [])

    def test_card_admitted_on_another_host_blocks_the_reset(self):
        o = self.data / "owners" / "agent" / "dev-a"
        agent_env.ensure_dirs(o)
        s = self._shared_owner("dev-a")
        st = agent_env.shared_state(s)
        (st / "cards").mkdir()
        (st / "cards" / "c9-abcd").write_text("{}")  # registered by prepare on host A
        rc, rec = self.ar.reset("dev-a", False, "t", "", str(self.cfg), pods_fn=lambda a: [], settle_secs=0)
        self.assertEqual(rc, 3, rec)
        self.assertEqual(rec["cards_in_flight"], ["c9-abcd"])
        self.assertTrue((s / "home" / ".gitconfig").is_file())
        self.assertFalse((st / "resetting").exists())  # the marker is withdrawn again

    def test_reset_bumps_the_home_generation(self):
        o = self.data / "owners" / "agent" / "dev-a"
        agent_env.ensure_dirs(o)
        s = self._shared_owner("dev-a")
        g0 = agent_env.home_generation(s)
        rc, rec = self.ar.reset("dev-a", False, "t", "", str(self.cfg), pods_fn=lambda a: [], settle_secs=0,
                                home_only=True)
        self.assertEqual(rc, 0, rec)
        self.assertNotEqual(agent_env.home_generation(s), g0)

    def test_failed_shared_marker_publication_withdraws_the_local_one(self):
        o = self.data / "owners" / "agent" / "dev-a"
        agent_env.ensure_dirs(o)
        self._shared_owner("dev-a")
        real_open = open
        shared_gate = str(agent_env.shared_owner_dir(self.jfs, "owners/agent/dev-a") / agent_env.SHARED_STATE_DIR
                          / "gate.lock")

        def failing_open(p, *a, **kw):
            if str(p) == shared_gate:
                raise OSError("shared filesystem gone")
            return real_open(p, *a, **kw)
        with mock.patch("builtins.open", failing_open):
            rc, rec = self.ar.reset("dev-a", False, "t", "", str(self.cfg), pods_fn=lambda a: [], settle_secs=0)
        self.assertEqual(rc, 4, rec)
        self.assertFalse((o / "env-state" / "resetting").exists())

    def test_marker_left_behind_is_not_reported_as_success(self):
        o = self.data / "owners" / "agent" / "dev-a"
        agent_env.ensure_dirs(o)
        self._shared_owner("dev-a")
        shared_marker = agent_env.shared_owner_dir(self.jfs, "owners/agent/dev-a") / agent_env.SHARED_STATE_DIR / "resetting"
        real_unlink = pathlib.Path.unlink

        def failing_unlink(p, *a, **kw):
            if p == shared_marker:
                raise OSError("read-only for a moment")
            return real_unlink(p, *a, **kw)
        with mock.patch.object(pathlib.Path, "unlink", failing_unlink), mock.patch.object(self.ar.time, "sleep"):
            rc, rec = self.ar.reset("dev-a", False, "t", "", str(self.cfg), pods_fn=lambda a: [], settle_secs=0)
        self.assertEqual(rc, 6, rec)
        self.assertEqual(rec["markers_left"], [str(shared_marker)])
        self.assertFalse((o / "env-state" / "resetting").exists())  # the others are still withdrawn

    def test_publish_failure_reports_markers_left(self):
        o = self.data / "owners" / "agent" / "dev-a"
        agent_env.ensure_dirs(o)
        self._shared_owner("dev-a")
        st = agent_env.shared_owner_dir(self.jfs, "owners/agent/dev-a") / agent_env.SHARED_STATE_DIR
        real_open, real_unlink = open, pathlib.Path.unlink
        local_marker = o / "env-state" / "resetting"

        def failing_open(p, *a, **kw):
            if str(p) == str(st / "gate.lock"):
                raise OSError("shared filesystem gone")
            return real_open(p, *a, **kw)

        def failing_unlink(p, *a, **kw):
            if p == local_marker:
                raise OSError("busy")
            return real_unlink(p, *a, **kw)
        with mock.patch("builtins.open", failing_open), mock.patch.object(pathlib.Path, "unlink", failing_unlink), \
                mock.patch.object(self.ar.time, "sleep"):
            rc, rec = self.ar.reset("dev-a", False, "t", "", str(self.cfg), pods_fn=lambda a: [], settle_secs=0)
        self.assertEqual(rc, 4, rec)
        self.assertIn("could not publish", rec["error"])
        self.assertEqual(rec["markers_left"], [str(local_marker)])

    def test_shared_home_holding_a_git_store_is_never_cleared(self):
        o = self.data / "owners" / "agent" / "dev-a"
        agent_env.ensure_dirs(o)
        s = self._shared_owner("dev-a")
        (s / "home" / ".git").mkdir()
        for home_only in (True, False):
            rc, rec = self.ar.reset("dev-a", False, "t", "", str(self.cfg), pods_fn=lambda a: [], settle_secs=0,
                                    home_only=home_only, force=True)
            self.assertEqual(rc, 3, rec)
            self.assertTrue((s / "home" / ".gitconfig").is_file())

        def pods(_a):  # appears behind the gate
            (s / "home" / ".git").mkdir(exist_ok=True)
            return []
        import shutil
        shutil.rmtree(s / "home" / ".git")
        rc, rec = self.ar.reset("dev-a", False, "t", "", str(self.cfg), pods_fn=pods, settle_secs=0, home_only=True)
        self.assertEqual(rc, 3, rec)

    def test_linked_shared_home_does_not_block_the_reset(self):
        o = self.data / "owners" / "agent" / "dev-f"
        agent_env.ensure_dirs(o)
        s = agent_env.shared_owner_dir(self.jfs, "owners/agent/dev-f")
        agent_env.ensure_shared(pathlib.Path("/nonexistent"), s)
        (s / "shared" / "x").write_text("x")
        repo = self.t / "somerepo"
        (repo / ".git").mkdir(parents=True)
        os.symlink(repo, s / "home")  # a link the sweep removes: never cleared, never a reason to refuse
        rc, rec = self.ar.reset("dev-f", False, "t", "", str(self.cfg), pods_fn=lambda a: [], settle_secs=0)
        self.assertEqual(rc, 0, rec)
        self.assertEqual(list((s / "shared").iterdir()), [])
        self.assertTrue((repo / ".git").is_dir())

    def test_empty_reset_with_a_stray_local_shared_file(self):
        o = self.data / "owners" / "agent" / "dev-g"
        o.mkdir(parents=True)
        (o / "shared").write_text("not a directory")
        (o / "env-state").mkdir()
        (o / "env-state" / "usage.json").write_text("{}")
        rc, rec = self.ar.reset("dev-g", False, "t", "", str(self.cfg), pods_fn=lambda a: [], settle_secs=0)
        self.assertEqual(rc, 0, rec)
        self.assertFalse((o / "env-state" / "usage.json").exists())

    def test_empty_full_reset_clears_the_env_usage_too(self):
        o = self.data / "owners" / "agent" / "dev-d"
        o.mkdir(parents=True)
        (o / "env-state").mkdir()
        (o / "env-state" / "usage.json").write_text('{"bytes": 99999999999}')
        rc, rec = self.ar.reset("dev-d", False, "t", "", str(self.cfg), pods_fn=lambda a: [], settle_secs=0)
        self.assertEqual(rc, 0, rec)
        self.assertFalse((o / "env-state" / "usage.json").exists())
        # --home-only keeps it
        (o / "env-state" / "usage.json").write_text('{"bytes": 1}')
        import shutil
        for sub in ("env", "shared"):
            shutil.rmtree(o / sub, ignore_errors=True)
        rc, rec = self.ar.reset("dev-d", False, "t", "", str(self.cfg), pods_fn=lambda a: [], settle_secs=0,
                                home_only=True)
        self.assertEqual(rc, 0, rec)
        self.assertTrue((o / "env-state" / "usage.json").exists())

    def test_empty_reset_never_writes_through_a_linked_env(self):
        o = self.data / "owners" / "agent" / "dev-e"
        o.mkdir(parents=True)
        victim = self.t / "victim-env"
        victim.mkdir()
        os.symlink(victim, o / "env")
        rc, rec = self.ar.reset("dev-e", False, "t", "", str(self.cfg), pods_fn=lambda a: [], settle_secs=0)
        self.assertEqual(rc, 0, rec)
        self.assertEqual(list(victim.iterdir()), [])
        agent_env.ensure_dirs(o)  # prepare's path too
        self.assertEqual(list(victim.iterdir()), [])

    def test_nothing_to_clear_still_voids_the_usage_record(self):
        o = self.data / "owners" / "agent" / "dev-c"
        agent_env.ensure_dirs(o)
        s = agent_env.shared_owner_dir(self.jfs, "owners/agent/dev-c")
        s.mkdir(parents=True)
        (o / "env-state" / "home-usage.json").write_text('{"bytes": 99999999999}')
        g0 = agent_env.home_generation(s)
        rc, rec = self.ar.reset("dev-c", False, "t", "", str(self.cfg), pods_fn=lambda a: [], settle_secs=0,
                                home_only=True)
        self.assertEqual(rc, 0, rec)
        self.assertFalse((o / "env-state" / "home-usage.json").exists())
        self.assertNotEqual(agent_env.home_generation(s), g0)

    def test_nothing_to_clear_succeeds_without_a_snapshot(self):
        o = self.data / "owners" / "agent" / "dev-b"
        agent_env.ensure_dirs(o)
        rc, rec = self.ar.reset("dev-b", False, "t", "", str(self.cfg), pods_fn=lambda a: [], settle_secs=0,
                                home_only=True)
        self.assertEqual(rc, 0, rec)
        self.assertEqual(self.snaps, [])


class HelperPrepare(unittest.TestCase):
    def _helper(self, data: pathlib.Path, shared: str):
        env = {"OWNER_DATA_ROOT": str(data), "OWNER_SHARED_DATA_ROOT": shared}
        with mock.patch.dict(os.environ, env):
            sys.modules.pop("owner_helper", None)
            return importlib.import_module("owner_helper")

    def test_prepare_answers_shared_paths(self):
        t = pathlib.Path(tempfile.mkdtemp())
        data, shared = t / "data", t / "jfs"
        data.mkdir()
        shared.mkdir()
        oh = self._helper(data, str(shared))
        out = oh.op_prepare({"owner": "agent:dev-a", "card": "c1-abcd", "card_ref": "REF-1", "base_image": "img:1", "agent_env": True,
                             "home": True}, b"")
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["home"], str(shared / "owners" / "agent" / "dev-a" / "home"))
        self.assertEqual(out["shared"], str(shared / "owners" / "agent" / "dev-a" / "shared"))
        self.assertTrue(out["env"].startswith(str(data) + "/"))
        self.assertEqual(set(out["home_caches"]), set(agent_env.HOME_CACHE_DIRS))
        fin = oh.op_finish({"owner": "agent:dev-a", "card": "c1-abcd", "card_ref": "REF-1", "base_image": "img:1", "task": "t1"}, b"")
        self.assertTrue(fin.get("ok"), fin)
        self.assertTrue((data / "owners" / "agent" / "dev-a" / "env-state" / "home-usage.json").is_file())

    def test_prepare_on_one_host_waits_for_a_reset_on_another(self):
        t = pathlib.Path(tempfile.mkdtemp())
        data, shared = t / "data", t / "jfs"
        data.mkdir()
        shared.mkdir()
        oh = self._helper(data, str(shared))
        s = agent_env.shared_owner_dir(shared, "owners/agent/dev-a")
        s.mkdir(parents=True)
        st = agent_env.shared_state(s)
        (st / "resetting").write_text("{}")  # host B is resetting this owner
        out = oh.op_prepare({"owner": "agent:dev-a", "card": "c1-abcd", "card_ref": "REF-1", "base_image": "img:1",
                             "agent_env": True, "home": True, "reset_wait_s": 0}, b"")
        self.assertFalse(out["ok"])
        self.assertEqual(out["status"], "resetting")
        (st / "resetting").unlink()
        out = oh.op_prepare({"owner": "agent:dev-a", "card": "c1-abcd", "card_ref": "REF-1", "base_image": "img:1",
                             "agent_env": True, "home": True, "reset_wait_s": 0}, b"")
        self.assertTrue(out["ok"], out)
        self.assertTrue((st / "cards" / "c1-abcd").is_file())  # a reset on any host now sees this run
        fin = oh.op_finish({"owner": "agent:dev-a", "card": "c1-abcd", "card_ref": "REF-1", "base_image": "img:1",
                            "task": "t1"}, b"")
        self.assertTrue(fin.get("ok"), fin)
        self.assertFalse((st / "cards" / "c1-abcd").exists())

    def test_shared_area_quota_holds_across_hosts(self):
        # host A finishes a run that leaves shared/ over quota; host B (its own local data root, same shared root)
        # must mount it read-only on the next prepare
        t = pathlib.Path(tempfile.mkdtemp())
        a, b, shared = t / "a", t / "b", t / "jfs"
        for d in (a, b, shared):
            d.mkdir()
        req = {"owner": "agent:dev-a", "card_ref": "REF-1", "base_image": "img:1", "agent_env": True,
               "shared_quota_bytes": 2**20}
        oa = self._helper(a, str(shared))
        out = oa.op_prepare(dict(req, card="c1-abcd"), b"")
        self.assertTrue(out["ok"], out)
        (pathlib.Path(out["shared"]) / "big").write_bytes(b"x" * 3 * 2**20)
        fin = oa.op_finish(dict(req, card="c1-abcd", task="t1"), b"")
        self.assertTrue(fin.get("ok"), fin)
        ob = self._helper(b, str(shared))
        out = ob.op_prepare(dict(req, card="c2-abcd"), b"")
        self.assertTrue(out["ok"], out)
        self.assertTrue(out["shared_readonly"], out)
        ob.op_finish(dict(req, card="c2-abcd", task="t2"), b"")
        # the owner clears it from host B: back to writable on host A
        (pathlib.Path(out["shared"]) / "big").unlink()
        ob.op_prepare(dict(req, card="c3-abcd"), b"")
        ob.op_finish(dict(req, card="c3-abcd", task="t3"), b"")
        oa = self._helper(a, str(shared))
        out = oa.op_prepare(dict(req, card="c4-abcd"), b"")
        self.assertFalse(out["shared_readonly"], out)

    def test_platform_repo_config_links_survive_the_sweep(self):
        t = pathlib.Path(tempfile.mkdtemp())
        data, shared = t / "data", t / "jfs"
        data.mkdir()
        shared.mkdir()
        oh = self._helper(data, str(shared))
        out = oh.op_prepare({"owner": "agent:dev-a", "card": "c1-abcd", "card_ref": "REF-1", "base_image": "img:1",
                             "agent_env": True, "home": True}, b"")
        h = pathlib.Path(out["home"])
        (h / ".m2").mkdir()
        os.symlink("/tmp/.sandbox-repo/settings.xml", h / ".m2" / "settings.xml")
        os.symlink("/tmp/.sandbox-repo/npmrc", h / ".npmrc")
        os.symlink("/tmp/elsewhere", h / ".planted")
        fin = oh.op_finish({"owner": "agent:dev-a", "card": "c1-abcd", "card_ref": "REF-1", "base_image": "img:1",
                            "task": "t1", "link_sweep": True}, b"")
        self.assertTrue(fin.get("ok"), fin)
        self.assertTrue((h / ".m2" / "settings.xml").is_symlink())
        self.assertTrue((h / ".npmrc").is_symlink())
        self.assertFalse((h / ".planted").is_symlink())  # any other link out is still removed

    def test_gc_retires_this_hosts_stale_shared_registrations_only(self):
        t = pathlib.Path(tempfile.mkdtemp())
        data, shared = t / "data", t / "jfs"
        data.mkdir()
        shared.mkdir()
        oh = self._helper(data, str(shared))
        out = oh.op_prepare({"owner": "agent:dev-a", "card": "c1-abcd", "card_ref": "REF-1", "base_image": "img:1",
                             "agent_env": True, "home": True}, b"")
        self.assertTrue(out["ok"], out)
        st = agent_env.shared_owner_dir(shared, "owners/agent/dev-a") / agent_env.SHARED_STATE_DIR / "cards"
        # another host with the very same data-root path: still not this host's to retire
        (st / "c2-other").write_text(json.dumps({"t": 0, "host": "another-host", "data_root": str(data)}))
        old = time.time() - 7 * 3600
        for f in st.iterdir():
            os.utime(f, (old, old))
        for d in (data / "owners" / "agent" / "dev-a" / "cards").iterdir():
            os.utime(d, (old, old))
        g = oh.op_gc({"owner": "agent:dev-a", "active": []}, b"")
        self.assertIn("agent:dev-a/shared-cards/c1-abcd", g["removed"])
        self.assertFalse((st / "c1-abcd").exists())
        self.assertTrue((st / "c2-other").exists())  # another host's run: its own gc decides
        # a registration made anew while gc decides (same card, fresh mtime) is kept
        (st / "c4-abcd").write_text(json.dumps({"t": 0, "host": oh.HOST_ID}))
        os.utime(st / "c4-abcd", (old, old))
        real_os_open = os.open

        def refresh_on_lock(p, *a, **kw):
            if str(p).endswith("gate.lock") and (st / "c4-abcd").exists():
                os.utime(st / "c4-abcd")  # prepare refreshed it just before gc took the locks
            return real_os_open(p, *a, **kw)
        with mock.patch.object(oh.os, "open", refresh_on_lock):
            oh.op_gc({"owner": "agent:dev-a", "active": []}, b"")
        self.assertTrue((st / "c4-abcd").exists())
        # an active run keeps its registration
        oh.op_prepare({"owner": "agent:dev-a", "card": "c3-abcd", "card_ref": "REF-3", "base_image": "img:1",
                       "agent_env": True, "home": True}, b"")
        os.utime(st / "c3-abcd", (old, old))
        oh.op_gc({"owner": "agent:dev-a", "active": ["c3-abcd"]}, b"")
        self.assertTrue((st / "c3-abcd").exists())

    def test_finish_reports_a_shared_registration_it_could_not_withdraw(self):
        t = pathlib.Path(tempfile.mkdtemp())
        data, shared = t / "data", t / "jfs"
        data.mkdir()
        shared.mkdir()
        oh = self._helper(data, str(shared))
        oh.op_prepare({"owner": "agent:dev-a", "card": "c1-abcd", "card_ref": "REF-1", "base_image": "img:1",
                       "agent_env": True, "home": True}, b"")
        reg = agent_env.shared_owner_dir(shared, "owners/agent/dev-a") / agent_env.SHARED_STATE_DIR / "cards" / "c1-abcd"
        real_unlink = pathlib.Path.unlink

        def failing_unlink(p, *a, **kw):
            if p == reg:
                raise OSError("read-only for a moment")
            return real_unlink(p, *a, **kw)
        with mock.patch.object(pathlib.Path, "unlink", failing_unlink), mock.patch.object(oh.time, "sleep"):
            fin = oh.op_finish({"owner": "agent:dev-a", "card": "c1-abcd", "card_ref": "REF-1", "base_image": "img:1",
                                "task": "t1"}, b'{"event": "done"}\n')
        self.assertFalse(fin["ok"])
        self.assertEqual(fin["status"], "incomplete")
        self.assertEqual(fin["shared_registration_left"], str(reg))
        ext = data / "owners" / "agent" / "dev-a" / "logs" / "ext.jsonl"
        n = len(ext.read_text().splitlines()) if ext.exists() else 0
        log_lines = (data / "owners" / "agent" / "dev-a" / "finisher.jsonl").read_text().splitlines()
        rid = fin["registration_id"]
        fin = oh.op_finish({"owner": "agent:dev-a", "card": "c1-abcd", "card_ref": "REF-1", "base_image": "img:1",
                            "task": "t1", "unregister_only": True, "registration_id": rid},
                           b'{"event": "done"}\n')  # the retry, as the caller sends it again: only the registration
        self.assertTrue(fin["ok"], fin)
        self.assertEqual(fin, {"ok": True, "unregistered": True})
        new = (data / "owners" / "agent" / "dev-a" / "finisher.jsonl").read_text().splitlines()[len(log_lines):]
        self.assertFalse([ln for ln in new if json.loads(ln)["ev"] in ("agent_env_post", "agent_home_post", "finished")],
                         new)  # none of the other finish work ran again
        # the root part (fixown) is skipped for this retry
        calls = []
        with mock.patch.object(oh.os, "geteuid", return_value=0), \
                mock.patch.dict(sys.modules, {"sys_helper": mock.Mock(op_fixown=lambda *a, **k: calls.append(a) or {})}):
            r = {"op": "finish", "owner": "agent:dev-a", "sys_root": True, "unregister_only": True}
            oh._privileged_part(r)
            self.assertEqual(calls, [])
            oh._privileged_part({"op": "finish", "owner": "agent:dev-a", "sys_root": True})
            self.assertEqual(len(calls), 1)
        self.assertFalse(reg.exists())
        self.assertEqual(len(ext.read_text().splitlines()) if ext.exists() else 0, n)  # nothing appended again

    def _two_hosts(self):
        t = pathlib.Path(tempfile.mkdtemp())
        data, shared = t / "data", t / "jfs"
        data.mkdir()
        shared.mkdir()
        return t, data, shared, self._helper(data, str(shared))

    def test_late_unregister_keeps_a_newer_registration_of_the_same_card(self):
        t, data, shared, oh = self._two_hosts()
        req = {"owner": "agent:dev-a", "card": "c1-abcd", "card_ref": "REF-1", "base_image": "img:1",
               "agent_env": True, "home": True}
        oh.op_prepare(req, b"")
        cdir = data / "owners" / "agent" / "dev-a" / "cards" / "c1-abcd"
        old_id = next(p.name.split(".", 1)[1] for p in cdir.iterdir() if p.name.startswith("shared-registration."))
        oh.op_prepare(req, b"")  # the same card admitted again: a new registration
        reg = agent_env.shared_owner_dir(shared, "owners/agent/dev-a") / agent_env.SHARED_STATE_DIR / "cards" / "c1-abcd"
        new_id = json.loads(reg.read_text())["id"]
        self.assertNotEqual(old_id, new_id)
        fin = oh.op_finish({"owner": "agent:dev-a", "card": "c1-abcd", "card_ref": "REF-1", "base_image": "img:1",
                            "task": "t1", "unregister_only": True, "registration_id": old_id}, b"")
        self.assertTrue(fin["ok"], fin)
        self.assertTrue(reg.exists())  # the newer one stays
        self.assertEqual(json.loads(reg.read_text())["id"], new_id)
        self.assertTrue((cdir / f"shared-registration.{new_id}").exists())  # and so does its local id / card dir
        fin = oh.op_finish({"owner": "agent:dev-a", "card": "c1-abcd", "card_ref": "REF-1", "base_image": "img:1",
                            "task": "t1"}, b"")  # its own finish withdraws it
        self.assertTrue(fin["ok"], fin)
        self.assertFalse(reg.exists())
        self.assertFalse(cdir.exists())

    def test_unreachable_shared_state_is_not_reported_as_withdrawn(self):
        t, data, shared, oh = self._two_hosts()
        oh.op_prepare({"owner": "agent:dev-a", "card": "c1-abcd", "card_ref": "REF-1", "base_image": "img:1",
                       "agent_env": True, "home": True}, b"")
        st = agent_env.shared_owner_dir(shared, "owners/agent/dev-a") / agent_env.SHARED_STATE_DIR
        import shutil
        moved = t / "unmounted"
        shutil.move(str(st), str(moved))  # the shared mount is down: an empty mount point
        fin = oh.op_finish({"owner": "agent:dev-a", "card": "c1-abcd", "card_ref": "REF-1", "base_image": "img:1",
                            "task": "t1"}, b"")
        self.assertFalse(fin["ok"])
        self.assertEqual(fin["status"], "incomplete")
        self.assertIn("mounted", fin["unregister_error"])
        cdir = data / "owners" / "agent" / "dev-a" / "cards" / "c1-abcd"
        self.assertTrue(any(p.name.startswith("shared-registration.") for p in cdir.iterdir()))
        shutil.move(str(moved), str(st))  # back: the retry withdraws it
        fin = oh.op_finish({"owner": "agent:dev-a", "card": "c1-abcd", "card_ref": "REF-1", "base_image": "img:1",
                            "task": "t1", "unregister_only": True, "registration_id": fin["registration_id"]}, b"")
        self.assertTrue(fin["ok"], fin)
        self.assertFalse((st / "cards" / "c1-abcd").exists())
        self.assertFalse((data / "owners" / "agent" / "dev-a" / "cards" / "c1-abcd").exists())

    def test_registration_is_not_published_without_its_local_id(self):
        t, data, shared, oh = self._two_hosts()
        real_open = os.open

        def no_space(p, *a, **kw):
            if "shared-registration." in str(p):
                raise OSError(28, "No space left on device")
            return real_open(p, *a, **kw)
        with mock.patch.object(oh.os, "open", no_space):
            out = oh.handle(json.dumps({"op": "prepare", "owner": "agent:dev-a", "card": "c1-abcd", "card_ref": "REF-1",
                                        "base_image": "img:1", "agent_env": True, "home": True}).encode())
        self.assertFalse(out["ok"])
        cards = agent_env.shared_owner_dir(shared, "owners/agent/dev-a") / agent_env.SHARED_STATE_DIR / "cards"
        self.assertFalse((cards / "c1-abcd").exists())

    def test_unreadable_id_keeps_the_card_for_a_retry(self):
        t, data, shared, oh = self._two_hosts()
        oh.op_prepare({"owner": "agent:dev-a", "card": "c1-abcd", "card_ref": "REF-1", "base_image": "img:1",
                       "agent_env": True, "home": True}, b"")
        cdir = data / "owners" / "agent" / "dev-a" / "cards" / "c1-abcd"
        req = {"owner": "agent:dev-a", "card": "c1-abcd", "card_ref": "REF-1", "base_image": "img:1", "task": "t1"}
        with mock.patch.object(oh.os, "listdir", side_effect=OSError(5, "Input/output error")):
            fin = oh.op_finish(req, b"")
        self.assertFalse(fin["ok"])
        self.assertTrue(cdir.exists())
        fin = oh.op_finish(req, b"")  # the retry withdraws it
        self.assertTrue(fin["ok"], fin)
        reg = agent_env.shared_owner_dir(shared, "owners/agent/dev-a") / agent_env.SHARED_STATE_DIR / "cards" / "c1-abcd"
        self.assertFalse(reg.exists())

    def test_failed_re_registration_keeps_the_earlier_id(self):
        t, data, shared, oh = self._two_hosts()
        req = {"owner": "agent:dev-a", "card": "c1-abcd", "card_ref": "REF-1", "base_image": "img:1",
               "agent_env": True, "home": True}
        oh.op_prepare(req, b"")
        reg = agent_env.shared_owner_dir(shared, "owners/agent/dev-a") / agent_env.SHARED_STATE_DIR / "cards" / "c1-abcd"
        first = json.loads(reg.read_text())["id"]
        real_fsync = os.fsync
        with mock.patch.object(oh.os, "fsync", side_effect=OSError(5, "Input/output error")):
            out = oh.handle(json.dumps({"op": "prepare", **req}).encode())
        self.assertFalse(out["ok"])
        self.assertEqual(json.loads(reg.read_text())["id"], first)  # not replaced
        fin = oh.op_finish({"owner": "agent:dev-a", "card": "c1-abcd", "card_ref": "REF-1", "base_image": "img:1",
                            "task": "t1"}, b"")
        self.assertTrue(fin["ok"], fin)
        self.assertFalse(reg.exists())  # the earlier registration is still withdrawn
        del real_fsync

    def test_linked_cards_dir_is_never_followed(self):
        t, data, shared, oh = self._two_hosts()
        oh.op_prepare({"owner": "agent:dev-a", "card": "c1-abcd", "card_ref": "REF-1", "base_image": "img:1",
                       "agent_env": True, "home": True}, b"")
        import shutil
        odir = data / "owners" / "agent" / "dev-a"
        victim = t / "victim-cards"
        shutil.move(str(odir / "cards"), str(victim))
        os.symlink(victim, odir / "cards")
        before = sorted(p.name for p in (victim / "c1-abcd").iterdir())
        oh.op_finish({"owner": "agent:dev-a", "card": "c1-abcd", "card_ref": "REF-1", "base_image": "img:1",
                      "task": "t1"}, b"")
        self.assertEqual(sorted(p.name for p in (victim / "c1-abcd").iterdir()), before)

    def test_empty_shared_record_is_not_taken_for_withdrawn(self):
        t, data, shared, oh = self._two_hosts()
        oh.op_prepare({"owner": "agent:dev-a", "card": "c1-abcd", "card_ref": "REF-1", "base_image": "img:1",
                       "agent_env": True, "home": True}, b"")
        reg = agent_env.shared_owner_dir(shared, "owners/agent/dev-a") / agent_env.SHARED_STATE_DIR / "cards" / "c1-abcd"
        reg.write_text("")
        with mock.patch.object(oh.time, "sleep"):
            fin = oh.op_finish({"owner": "agent:dev-a", "card": "c1-abcd", "card_ref": "REF-1", "base_image": "img:1",
                                "task": "t1"}, b"")
        self.assertFalse(fin["ok"])
        self.assertEqual(fin["status"], "incomplete")
        cdir = data / "owners" / "agent" / "dev-a" / "cards" / "c1-abcd"
        self.assertTrue(any(p.name.startswith("shared-registration.") for p in cdir.iterdir()))

    def test_gc_never_walks_a_linked_owner_state(self):
        t = pathlib.Path(tempfile.mkdtemp())
        data, shared, outside = t / "data", t / "jfs", t / "outside"
        data.mkdir()
        shared.mkdir()
        (outside / "cards").mkdir(parents=True)
        oh = self._helper(data, str(shared))
        (data / "owners" / "agent" / "dev-a").mkdir(parents=True)
        s = agent_env.shared_owner_dir(shared, "owners/agent/dev-a")
        s.mkdir(parents=True)
        os.symlink(outside, s / agent_env.SHARED_STATE_DIR)
        f = outside / "cards" / "c1-abcd"
        f.write_text(json.dumps({"t": 0, "host": oh.HOST_ID}))
        old = time.time() - 7 * 3600
        os.utime(f, (old, old))
        g = oh.op_gc({"owner": "agent:dev-a", "active": []}, b"")
        self.assertTrue(g["ok"])
        self.assertTrue(f.exists())
        self.assertFalse((outside / "gate.lock").exists())

    def test_gc_skips_a_registration_whose_gate_lock_is_a_link(self):
        t = pathlib.Path(tempfile.mkdtemp())
        data, shared = t / "data", t / "jfs"
        data.mkdir()
        shared.mkdir()
        oh = self._helper(data, str(shared))
        for agent in ("dev-a", "dev-b"):
            out = oh.op_prepare({"owner": f"agent:{agent}", "card": "c1-abcd", "card_ref": "REF-1",
                                 "base_image": "img:1", "agent_env": True, "home": True}, b"")
            self.assertTrue(out["ok"], out)
        old = time.time() - 7 * 3600
        sts = {a: agent_env.shared_owner_dir(shared, f"owners/agent/{a}") / agent_env.SHARED_STATE_DIR
               for a in ("dev-a", "dev-b")}
        for st in sts.values():
            os.utime(st / "cards" / "c1-abcd", (old, old))
        victim = t / "victim"
        victim.write_text("keep")
        (sts["dev-a"] / "gate.lock").unlink()
        os.symlink(victim, sts["dev-a"] / "gate.lock")
        g = oh.op_gc({"active": []}, b"")  # every owner
        self.assertTrue(g["ok"])
        self.assertTrue((sts["dev-a"] / "cards" / "c1-abcd").exists())  # not both locks: kept
        self.assertFalse((sts["dev-b"] / "cards" / "c1-abcd").exists())  # the next owner is still cleaned
        self.assertEqual(victim.read_text(), "keep")

    def test_store_named_home_refused_with_home(self):
        t = pathlib.Path(tempfile.mkdtemp())
        oh = self._helper(t, "")
        out = oh.handle(json.dumps({"op": "prepare", "owner": "agent:dev-a", "card": "c1-abcd", "card_ref": "REF-1",
                                    "base_image": "img:1", "agent_env": True, "home": True,
                                    "stores": [{"name": "home", "tag": "home"}]}).encode())
        self.assertFalse(out["ok"])
        self.assertIn("collides", out["error"])

    def test_prepare_without_shared_root_unchanged(self):
        t = pathlib.Path(tempfile.mkdtemp())
        oh = self._helper(t, "")
        out = oh.op_prepare({"owner": "agent:dev-b", "card": "c2-abcd", "card_ref": "REF-2", "base_image": "img:1", "agent_env": True,
                             "home": True}, b"")
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["home"], str(t / "owners" / "agent" / "dev-b" / "home"))
        self.assertNotIn("home_caches", out)

    def tearDown(self):
        sys.modules.pop("owner_helper", None)


if __name__ == "__main__":
    unittest.main()
