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
