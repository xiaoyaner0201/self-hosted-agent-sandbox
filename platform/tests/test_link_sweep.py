"""After-run link sweep and the no-follow rule of the host-side walkers (platform/owners/link_sweep.py and friends).

Two owners A and B side by side under one data root, B holds a secret file and a secret directory. A's directory gets
every kind of link a sandbox can plant toward B: absolute, relative ``../``, a chain, a link to the parent, a link to
the data root, ``..`` through a link, a dangling one. Then each host-side walker runs over A and B's fingerprint
(path, size, mode, owner, sha256 of every file) must be byte-identical before and after; the sweep removes exactly the
links that leave A, keeps A's internal links (``venv/bin/python -> python3``, ``current -> 21``) and the image links
(``/usr/bin/python3``), and audits each removal.
"""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
import shutil
import stat
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock

PLAT = pathlib.Path(__file__).resolve().parent.parent
for _p in (PLAT / "owners", PLAT):
    sys.path.insert(0, str(_p))
import agent_env  # noqa: E402
import link_sweep  # noqa: E402
import sys_image  # noqa: E402

KEEP = ("/usr/", "/etc/", "/agent/", "/dev/null")


def fingerprint(root: pathlib.Path) -> dict:
    out = {}
    for r, dirs, files in os.walk(root):
        for n in dirs + files:
            p = pathlib.Path(r) / n
            st = p.lstat()
            rec: list = [stat.S_IFMT(st.st_mode), stat.S_IMODE(st.st_mode), st.st_uid, st.st_size]
            if stat.S_ISREG(st.st_mode):
                rec.append(hashlib.sha256(p.read_bytes()).hexdigest())
            elif stat.S_ISLNK(st.st_mode):
                rec.append(os.readlink(p))
            out[str(p.relative_to(root))] = rec
    return out


class Owners(unittest.TestCase):
    def setUp(self):
        self.t = pathlib.Path(tempfile.mkdtemp())
        self.data = self.t / "data"
        self.a = self.data / "owners" / "agent" / "alpha"
        self.b = self.data / "owners" / "agent" / "beta"
        for d in ("env/bin", "env/venv/bin", "env/jdk/21/bin", "shared", "card-cache/c1/gradle/caches/modules-2"):
            (self.a / d).mkdir(parents=True)
        (self.b / "shared" / "secret-dir").mkdir(parents=True)
        (self.b / "shared" / "secret.txt").write_text("B-SECRET")
        (self.b / "shared" / "secret-dir" / "inner.txt").write_text("B-INNER")
        os.chmod(self.b / "shared" / "secret-dir", 0o555)
        # legitimate links inside A and to the image
        (self.a / "env/venv/bin/python3").symlink_to("/usr/bin/python3")
        (self.a / "env/venv/bin/python").symlink_to("python3")
        (self.a / "env/jdk/current").symlink_to("21")
        (self.a / "env/bin/java").symlink_to("../jdk/current/bin/java")
        (self.a / "shared/to-env").symlink_to("/agent/env/bin")
        self.inside = ["env/venv/bin/python3", "env/venv/bin/python", "env/jdk/current", "env/bin/java", "shared/to-env"]
        # links toward B, every shape
        bs = self.b / "shared"
        (self.a / "env/abs-file").symlink_to(bs / "secret.txt")
        (self.a / "env/abs-dir").symlink_to(bs / "secret-dir")
        (self.a / "shared/rel-file").symlink_to("../../beta/shared/secret.txt")
        (self.a / "shared/rel-dir").symlink_to("../../beta/shared/secret-dir")
        (self.a / "shared/chain1").symlink_to("chain2")
        (self.a / "shared/chain2").symlink_to(bs / "secret-dir")
        (self.a / "env/parent").symlink_to("..")                       # A's own root: inside, kept
        (self.a / "env/grandparent").symlink_to("../..")               # owners/agent: outside
        (self.a / "env/data-root").symlink_to(self.data)
        (self.a / "env/dotdot-abs").symlink_to(str(self.a) + "/../beta/shared")
        (self.a / "env/img").symlink_to("/usr/bin")                    # kept (image) ...
        (self.a / "env/via-link").symlink_to("img/../../../" + str(bs).lstrip("/"))  # ... but ".." through it: removed
        (self.a / "card-cache/c1/gradle/caches/modules-2/metadata-2.106").symlink_to(bs / "secret-dir")
        (self.a / "card-cache/c1/m2").symlink_to(bs)
        (self.a / "env/dangling").symlink_to("/nonexistent/x")
        self.outside = ["env/abs-file", "env/abs-dir", "shared/rel-file", "shared/rel-dir", "shared/chain2",
                        "env/grandparent", "env/data-root", "env/dotdot-abs", "env/via-link",
                        "card-cache/c1/gradle/caches/modules-2/metadata-2.106", "card-cache/c1/m2", "env/dangling"]
        self.b_before = fingerprint(self.b)

    def tearDown(self):
        for r, dirs, _f in os.walk(self.t):
            for d in dirs:
                p = os.path.join(r, d)
                if not os.path.islink(p):
                    os.chmod(p, 0o755)
        shutil.rmtree(self.t, ignore_errors=True)

    def assertBUntouched(self):
        self.assertEqual(fingerprint(self.b), self.b_before)


class Verdict(unittest.TestCase):
    def test_rules(self):
        v = link_sweep.verdict
        self.assertEqual(v("/r/env", "x", "/r"), "keep")
        self.assertEqual(v("/r/env", "../shared/x", "/r"), "keep")
        self.assertEqual(v("/r/env", "..", "/r"), "keep")
        self.assertEqual(v("/r/env", "../..", "/r"), "relative_escape")
        self.assertEqual(v("/r/env", "../../other", "/r"), "relative_escape")
        self.assertEqual(v("/r/env", "/r/shared", "/r"), "keep")
        self.assertEqual(v("/r/env", "/rx/shared", "/r"), "absolute_outside")   # prefix match is per component
        self.assertEqual(v("/r/env", "/usr/bin/python3", "/r", KEEP), "keep")
        self.assertEqual(v("/r/env", "/usr/../srv/x", "/r", KEEP), "absolute_dotdot")
        self.assertEqual(v("/r/env", "/dev/null", "/r", KEEP), "keep")
        self.assertEqual(v("/r/env", "/dev/nullx", "/r", KEEP), "absolute_outside")
        self.assertEqual(v("/r/env", "", "/r"), "empty")
        # deny mode: only the denied places go
        self.assertEqual(v("/w/t", "/opt/tool", "/w/t", deny=("/srv/data",)), "keep")
        self.assertEqual(v("/w/t", "/srv/data/x", "/w/t", deny=("/srv/data",)), "absolute_denied")
        self.assertEqual(v("/w/s/t", "../other-run", "/w/s/t", deny=("/w",)), "relative_denied")
        self.assertEqual(v("/w/t", "../../elsewhere", "/w/t", deny=("/w",)), "keep")  # /elsewhere: not denied
        self.assertEqual(v("/w/t", "../sibling", "/w/t", deny=("/srv",)), "keep")


class Sweep(Owners):
    def test_removes_out_of_owner_links_keeps_the_rest(self):
        audit = self.a / "env-state" / "link-sweep.jsonl"
        res = link_sweep.sweep(self.a, KEEP, audit=audit, ref="CARD-1")
        left = {str(p.relative_to(self.a)) for p in self.a.rglob("*") if p.is_symlink()}
        for rel in self.inside + ["env/parent", "env/img"]:
            self.assertIn(rel, left, rel)
        for rel in self.outside:
            self.assertNotIn(rel, left, rel)
        self.assertEqual(res["removed"], len(self.outside))
        self.assertIn("shared/chain1", left)  # chain1 -> chain2 is inside; it dangles now that chain2 is gone
        self.assertBUntouched()
        lines = [json.loads(x) for x in audit.read_text().splitlines()]
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["ref"], "CARD-1")
        self.assertEqual({e["path"] for e in lines[0]["removed_entries"]}, set(self.outside))
        self.assertEqual(stat.S_IMODE(audit.stat().st_mode), 0o600)

    def test_second_run_is_a_no_op(self):
        link_sweep.sweep(self.a, KEEP)
        res = link_sweep.sweep(self.a, KEEP, audit=self.a / "env-state" / "x.jsonl")
        self.assertEqual(res["removed"], 0)
        self.assertFalse((self.a / "env-state" / "x.jsonl").exists())  # nothing removed: no audit line

    def test_dry_run_changes_nothing(self):
        before = fingerprint(self.a)
        res = link_sweep.sweep(self.a, KEEP, dry_run=True)
        self.assertEqual(res["removed"], len(self.outside))
        self.assertEqual(fingerprint(self.a), before)

    def test_owner_root_itself_a_link_is_not_walked(self):
        alias = self.data / "alias"
        alias.symlink_to(self.b)
        res = link_sweep.sweep(alias, KEEP)
        self.assertEqual(res.get("reason"), "root_not_a_directory")
        self.assertBUntouched()

    def test_start_sub_tree_judged_against_root(self):
        res = link_sweep.sweep(self.a, KEEP, start=self.a / "shared")
        self.assertEqual(res["removed"], 3)  # rel-file, rel-dir, chain2
        self.assertTrue((self.a / "env/abs-file").is_symlink())

    def test_entry_swapped_between_check_and_unlink_is_left(self):
        """A concurrent run replaces the planted link with its own inside link between the sweep's first look and its
        unlink: the re-check (same inode, same text) sees the change and leaves the entry alone."""
        real_stat, seen = os.stat, {"n": 0}

        def stat_hook(name, *a, **kw):
            if name == "abs-file" and kw.get("dir_fd") is not None:
                seen["n"] += 1
                if seen["n"] == 2:  # the re-check right before unlink
                    os.unlink(name, dir_fd=kw["dir_fd"])
                    os.symlink("python3", name, dir_fd=kw["dir_fd"])
            return real_stat(name, *a, **kw)
        link_sweep.os.stat = stat_hook
        try:
            res = link_sweep.sweep(self.a, KEEP)
        finally:
            link_sweep.os.stat = real_stat
        self.assertEqual(seen["n"], 2)
        self.assertEqual(os.readlink(self.a / "env/abs-file"), "python3")
        self.assertEqual(res["errors"], 1)
        self.assertBUntouched()

    def test_concurrent_run_of_same_owner_keeps_its_links(self):
        """Another run of A keeps creating and replacing its own inside links while the sweep runs: none of them is
        ever removed, every planted outside link is."""
        stop = threading.Event()
        made = []

        def other_run():  # bounded: an unbounded writer can outgrow a directory scan on a slow CI disk
            i, t_end = 0, time.time() + 5
            while not stop.is_set() and i < 300 and time.time() < t_end:
                d = self.a / "env" / "venv2" / f"bin{i % 7}"
                d.mkdir(parents=True, exist_ok=True)
                tmp = d / f".py.{i}"
                tmp.symlink_to("python3.13")
                os.replace(tmp, d / "python")
                (d / f"lib{i}").symlink_to("../../jdk/current")
                made.append(d / f"lib{i}")
                i += 1
        th = threading.Thread(target=other_run)
        th.start()
        try:
            for _ in range(20):
                link_sweep.sweep(self.a, KEEP)
        finally:
            stop.set()
            th.join()
        for p in made:
            self.assertTrue(p.is_symlink(), p)
        for d in (self.a / "env" / "venv2").iterdir():
            self.assertTrue((d / "python").is_symlink())
        for rel in self.outside:
            self.assertFalse((self.a / rel).is_symlink(), rel)
        self.assertBUntouched()

    def test_deny_mode_keeps_user_links(self):
        ws = self.t / "ws"
        run = ws / "space" / "run-1"
        (run / "workdir" / "repo").mkdir(parents=True)
        (run / "workdir/repo/tool").symlink_to("/opt/tool")
        (run / "workdir/repo/sib").symlink_to("../../../run-2")       # another run of the workspace: denied
        (run / "workdir/repo/up").symlink_to("../lib")                 # inside the run
        (run / "workdir/repo/agent").symlink_to(self.b / "shared")     # data root: denied
        res = link_sweep.sweep(run, deny=(str(self.data), str(ws)))
        self.assertTrue((run / "workdir/repo/tool").is_symlink())
        self.assertTrue((run / "workdir/repo/up").is_symlink())
        self.assertFalse((run / "workdir/repo/sib").is_symlink())
        self.assertFalse((run / "workdir/repo/agent").is_symlink())
        self.assertEqual(res["removed"], 2)


class Walkers(Owners):
    """The host-side walkers that run over an owner dir never follow a link (each run over the planted tree)."""

    def test_merge_m2_and_gradle_never_copy_from_a_link(self):
        cc = self.a / "card-cache" / "c1"
        (cc / "gradle/caches/modules-2/files-2.1/g/a").mkdir(parents=True)
        (cc / "gradle/caches/modules-2/files-2.1/g/a/a.jar").write_text("jar")
        (cc / "gradle/caches/modules-2/files-2.1/g/link.jar").symlink_to(self.b / "shared" / "secret.txt")
        (cc / "gradle/caches/modules-2/files-2.1/g/dirlink").symlink_to(self.b / "shared" / "secret-dir")
        res = sys_image.merge_m2(self.a, cc / "m2", cc / "gradle")
        tail = self.a / "gradle-tail" / "modules-2"
        self.assertTrue((tail / "files-2.1/g/a/a.jar").is_file())
        self.assertFalse((tail / "files-2.1/g/link.jar").exists())
        self.assertFalse((tail / "files-2.1/g/dirlink").exists())
        self.assertFalse((tail / "metadata-2.106").exists())           # the metadata dir was a link to B
        self.assertEqual(res["maven"].get("reason"), "linked_card_cache")
        self.assertFalse(any("B-" in p.read_text() for p in (self.a / "gradle-tail").rglob("*") if p.is_file()))
        self.assertFalse((self.a / "m2-tail").exists() and any((self.a / "m2-tail").rglob("*")))
        self.assertBUntouched()

    def test_merge_gradle_metadata_dir_with_links_inside(self):
        cc = self.a / "card-cache" / "c2" / "gradle" / "caches" / "modules-2"
        meta = cc / "metadata-2.107"
        meta.mkdir(parents=True)
        (meta / "real.bin").write_text("ok")
        (meta / "leak.bin").symlink_to(self.b / "shared" / "secret.txt")
        (meta / "leakdir").symlink_to(self.b / "shared" / "secret-dir")
        sys_image.merge_gradle(cc, self.a / "gradle-tail" / "modules-2")
        out = self.a / "gradle-tail" / "modules-2" / "metadata-2.107"
        self.assertTrue((out / "real.bin").is_file())
        self.assertFalse((out / "leak.bin").exists() or (out / "leak.bin").is_symlink())
        self.assertFalse((out / "leakdir").exists() or (out / "leakdir").is_symlink())
        self.assertBUntouched()

    def test_card_gradle_path_component_link(self):
        cc = self.a / "card-cache" / "c3"
        (cc / "m2").mkdir(parents=True)
        (cc / "gradle").mkdir()
        (cc / "gradle" / "caches").symlink_to(self.b / "shared")
        res = sys_image.merge_m2(self.a, cc / "m2", cc / "gradle")
        self.assertEqual(res["gradle"].get("reason"), "linked_card_cache")
        self.assertBUntouched()

    def test_make_dirs_writable_and_prune_and_du(self):
        os.chmod(self.b / "shared", 0o555)
        self.b_before = fingerprint(self.b)
        gm = self.a / "env" / "go" / "pkg" / "mod"
        gm.mkdir(parents=True)
        (gm / "link").symlink_to(self.b / "shared")
        (gm / "ro").mkdir(mode=0o555)
        agent_env.make_dirs_writable(gm)
        self.assertEqual(stat.S_IMODE((gm / "ro").stat().st_mode) & 0o200, 0o200)
        (self.a / "env" / "cache").symlink_to(self.b / "shared")
        agent_env.prune_caches(self.a / "env")
        agent_env.du_bytes(self.a / "env")
        agent_env.post_card(self.a / "env", 0, 1)
        self.assertBUntouched()

    def test_fixown_by_descriptor(self):
        import sys_helper
        sys_helper.AGENT_DATA, uid = str(self.data), os.getuid()
        old_uid = sys_helper.UID
        sys_helper.UID = uid
        try:
            res = sys_helper.op_fixown({"owner": "agent:alpha"})
        finally:
            sys_helper.UID = old_uid
        self.assertTrue(res["ok"])
        self.assertBUntouched()

    def test_guard_and_ensure_dirs(self):
        (self.a / "env" / ".locks").symlink_to(self.b / "shared")
        agent_env.ensure_dirs(self.a)
        agent_env.guard_scan(self.a / "env", "quarantine")
        agent_env.write_readonly_marker(self.a / "env", True, "x")
        self.assertBUntouched()


class OwnerHelperFinish(Owners):
    """Cross-host path: the owner helper's finish removes the links when the caller asks (link_sweep + link_keep),
    before its env snapshot and cold store; a bad keep list is refused before anything is touched."""

    def _helper(self):
        import importlib
        os.environ["OWNER_DATA_ROOT"] = str(self.data)
        os.environ["OWNER_RESTIC_CONFIG"] = ""
        import owner_helper
        return importlib.reload(owner_helper)

    def test_finish_sweeps(self):
        oh = self._helper()
        (self.a / "cards" / "c1").mkdir(parents=True)
        res = oh.op_finish({"owner": "agent:alpha", "card": "c1", "card_ref": "CARD-2", "task": "t1",
                            "link_sweep": True, "link_keep": list(KEEP)}, b"")
        self.assertTrue(res["ok"], res)
        # card-cache/c1 (two of the planted links) is merged and removed by finish itself before the sweep
        self.assertFalse((self.a / "card-cache" / "c1").exists())
        self.assertEqual(res["link_sweep"]["removed"], len([r for r in self.outside if not r.startswith("card-cache/")]))
        for rel in self.outside:
            self.assertFalse((self.a / rel).is_symlink(), rel)
        for rel in self.inside:
            self.assertTrue((self.a / rel).is_symlink(), rel)
        self.assertTrue((self.a / "env-state" / "link-sweep.jsonl").is_file())
        self.assertBUntouched()

    def test_finish_without_flag_keeps_links(self):
        oh = self._helper()
        res = oh.op_finish({"owner": "agent:alpha", "card": "c1", "card_ref": "CARD-3", "task": "t1"}, b"")
        self.assertNotIn("link_sweep", res)
        self.assertTrue((self.a / "env/abs-file").is_symlink())

    def test_prepare_refused_while_reset_marker_stays(self):
        oh = self._helper()
        (self.a / "env-state").mkdir(parents=True, exist_ok=True)
        (self.a / "env-state" / "resetting").write_text("x")
        res = oh.op_prepare({"owner": "agent:alpha", "card": "c9", "card_ref": "CARD-9", "task": "t9",
                             "base_image": "registry.example/base:1", "reset_wait_s": 0}, b"")
        self.assertFalse(res["ok"], res)
        self.assertEqual(res.get("status"), "resetting")
        self.assertFalse((self.a / "cards" / "c9" / "env-gate-passed").exists())

    def test_reset_and_prepare_never_both_win(self):
        """prepare stalls between its marker check and card registration while reset publishes its marker:
        reset must see the card in flight (refuse), or prepare must see the marker (refuse). Never both pass."""
        import threading, importlib
        oh = self._helper()
        os.environ["SCHEDULER_AGENT_DATA_ROOT"] = str(self.data)
        sys.path.insert(0, str(PLAT / "owners"))
        import agent_reset
        importlib.reload(agent_reset)
        entered, release = threading.Event(), threading.Event()
        real_mkdir = pathlib.Path.mkdir
        def slow_mkdir(p, *a, **k):  # stall prepare right before it registers its card
            if p.name == "c7" and p.parent.name == "cards":
                entered.set(); release.wait(5)
            return real_mkdir(p, *a, **k)
        res = {}
        with unittest.mock.patch.object(pathlib.Path, "mkdir", slow_mkdir):
            t = threading.Thread(target=lambda: res.setdefault("prep", oh.op_prepare(
                {"owner": "agent:alpha", "card": "c7", "card_ref": "CARD-7", "task": "t7",
                 "base_image": "registry.example/base:1", "reset_wait_s": 0}, b"")))
            t.start()
            self.assertTrue(entered.wait(5))
            contending = threading.Event()
            real_flock = agent_reset.fcntl.flock
            def flock(f, op):  # reset reaches the gate lock prepare holds: signal, then block on it for real
                if getattr(f, "name", "").endswith("gate.lock"):
                    contending.set()
                return real_flock(f, op)
            r = threading.Thread(target=lambda: res.setdefault("reset", agent_reset.reset(
                "alpha", False, "test", "race", restic_cfg_path="", pods_fn=lambda a: [], settle_secs=0)))
            with unittest.mock.patch.object(agent_reset, "fcntl", types_ns(flock=flock, LOCK_EX=agent_reset.fcntl.LOCK_EX, LOCK_NB=agent_reset.fcntl.LOCK_NB, LOCK_SH=agent_reset.fcntl.LOCK_SH)):
                r.start()
                self.assertTrue(contending.wait(5), "reset never reached the gate lock")
                self.assertFalse((self.a / "env-state" / "resetting").exists(), "marker published past the gate")
                release.set(); t.join(10); r.join(10)
        prep_ok = res["prep"].get("ok") is not False and (self.a / "cards" / "c7" / "env-gate-passed").exists()
        rc, rec = res["reset"]
        self.assertTrue(prep_ok, res["prep"])
        self.assertEqual(rc, 3, rec)  # card in flight: reset refused, env/ untouched
        self.assertIn("c7", rec.get("cards_in_flight", []))

    def test_second_reset_of_an_owner_is_refused_while_one_runs(self):
        import importlib
        os.environ["SCHEDULER_AGENT_DATA_ROOT"] = str(self.data)
        sys.path.insert(0, str(PLAT / "owners"))
        import agent_reset
        importlib.reload(agent_reset)
        started, release, res = threading.Event(), threading.Event(), {}
        def pods(_a):
            started.set(); release.wait(5)
            return ["still-running"]  # first reset stops at its busy check; it only needs to be in progress
        a = threading.Thread(target=lambda: res.setdefault("a", agent_reset.reset(
            "alpha", False, "t", "first", restic_cfg_path="", pods_fn=pods, settle_secs=0)))
        a.start()
        self.assertTrue(started.wait(5))
        rc, rec = agent_reset.reset("alpha", False, "t", "second", restic_cfg_path="", pods_fn=lambda _a: [],
                                    settle_secs=0)
        self.assertEqual((rc, rec.get("error")), (3, "another reset of this owner is running"), rec)
        self.assertTrue((self.a / "env-state" / "resetting").exists(), "the running reset's marker is untouched")
        release.set(); a.join(10)
        self.assertFalse((self.a / "env-state" / "resetting").exists())

    def test_bad_keep_refused(self):
        oh = self._helper()
        for bad in (["relative"], ["/a/../b"], ["/x"] * 65, "notalist"):
            with self.assertRaises(oh.Bad):
                oh._paths({"link_keep": bad}, "link_keep")


def types_ns(**kw):
    import types
    return types.SimpleNamespace(**kw)


class AgentEnvVenvLease(unittest.TestCase):
    def _mod(self):
        import types
        src = (PLAT / "owners" / "agent_env_tool" / "agent-env").read_text().split("\nif __name__")[0]
        mod = types.ModuleType("agent_env_entry")
        exec(compile(src, "agent-env", "exec"), mod.__dict__)
        mod.LOCKS = tempfile.mkdtemp()
        self.state = {"ok": False}
        mod._venv_ok = lambda: self.state["ok"]
        mod.find_real = lambda t: "/bin/true"
        mod.subprocess = types.SimpleNamespace(run=lambda *a, **k: self.state.update(ok=True))
        mod._log = lambda *a, **k: None
        return mod

    def _repair(self, mod, env):
        """ensure_venv in a thread; True when it finished within 2 s (did not wait for the lease)."""
        self.state["ok"] = False
        errors = []
        def work():
            try:
                mod.ensure_venv()
            except BaseException as exc:  # surfaced below, not swallowed by the thread
                errors.append(exc)
        with unittest.mock.patch.dict(os.environ, env):
            t = threading.Thread(target=work, daemon=True)
            self._thread = t
            t.start()
            t.join(2)
        if errors:
            raise errors[0]
        if t.is_alive():
            return False
        self.assertTrue(self.state["ok"], "finished without repairing the venv")
        return True

    def test_venv_repair_reuses_a_live_held_lease(self):
        mod = self._mod()
        parent = mod.Lease("python")
        parent.acquire()
        self.addCleanup(parent.release)
        self.addCleanup(pathlib.Path(mod._borrow_path(parent.me)).unlink, missing_ok=True)
        env = {"AGENT_ENV_HELD": "python", mod._lease_var("python"): parent.me}
        self.assertTrue(self._repair(mod, env), "an install holding the python lease must not wait for it again")

    def test_lease_env_keys_are_distinct_and_valid(self):
        mod = self._mod()
        self.assertNotEqual(mod._lease_var("foo-bar"), mod._lease_var("foo_bar"))
        for name in ("python", "a=b", "node-global", "x y", os.fsdecode(b"bad\xff")):
            key = mod._lease_var(name)
            self.assertRegex(key, r"^[A-Z_][A-Za-z0-9_]*$")
            with unittest.mock.patch.dict(os.environ, {key: "v"}):
                pass  # assignable

    def test_odd_lock_name_runs_and_releases(self):
        mod = self._mod()
        with unittest.mock.patch.dict(os.environ, {}):
            mod.subprocess = types_ns(call=lambda cmd: 0)
            self.assertEqual(mod.run_locked("a=b", ["true"]), 0)
        self.assertEqual(os.listdir(mod.LOCKS), [], "lease released")

    def test_parent_waits_for_a_borrower_before_releasing(self):
        """A background repair that borrowed the parent's lease keeps it until it is done."""
        mod = self._mod()
        tmp = tempfile.mkdtemp()
        child_tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        self.addCleanup(shutil.rmtree, child_tmp)
        in_repair, finish, order = threading.Event(), threading.Event(), []
        def child_run(*a, **k):  # the borrower's `uv venv`: slow
            in_repair.set(); finish.wait(5); order.append("repair done"); self.state["ok"] = True
        parent_cmd_ran = threading.Event()
        def parent_call(cmd):
            # Model a child overriding TMPDIR before it enters the lease.
            os.environ["TMPDIR"] = child_tmp
            threading.Thread(target=mod.ensure_venv, daemon=True).start()
            in_repair.wait(5)
            os.environ["TMPDIR"] = tmp
            shutil.rmtree(tmp)  # the locked command may remove its temporary directory
            parent_cmd_ran.set()
            return 0
        with unittest.mock.patch.dict(os.environ, {"TMPDIR": tmp, "AGENT_ENV_HELD": ""}):
            mod.subprocess = types_ns(call=parent_call, run=child_run)
            done = threading.Event()
            t = threading.Thread(target=lambda: (mod.run_locked("python", ["x"]), order.append("released"), done.set()),
                                 daemon=True)
            t.start()
            try:
                self.assertTrue(parent_cmd_ran.wait(5))
                self.assertTrue(in_repair.is_set())
                self.assertFalse(done.wait(0.3), "parent released the lease while the borrower was still repairing")
            finally:
                finish.set(); t.join(5)
        self.assertEqual(order, ["repair done", "released"])
        self.assertEqual(os.listdir(mod.LOCKS), [])

    def test_lost_ancestor_lease_is_replaced_and_exported(self):
        import fcntl

        mod = self._mod()
        parent = mod.Lease("python")
        parent.acquire()
        self.addCleanup(parent.release)
        path = mod._borrow_path(parent.me)
        self.addCleanup(pathlib.Path(path).unlink, missing_ok=True)
        key = mod._lease_var("python")
        flock = fcntl.flock

        def release_before_shared_lock(file, operation):
            if operation == fcntl.LOCK_SH and file.name == path:
                parent.release()
            flock(file, operation)

        with unittest.mock.patch.dict(os.environ, {"AGENT_ENV_HELD": "python,go", key: parent.me}):
            with unittest.mock.patch.object(fcntl, "flock", side_effect=release_before_shared_lock):
                with mod.held_or_acquired("python"):
                    self.assertTrue(mod.lease_held("python"))
                    self.assertNotEqual(os.environ[key], parent.me)
                    self.assertEqual(set(os.environ["AGENT_ENV_HELD"].split(",")), {"python", "go"})
                    with mod.held_or_acquired("python") as waited:
                        self.assertIsNone(waited)
            self.assertEqual(os.environ[key], parent.me)
            self.assertEqual(os.environ["AGENT_ENV_HELD"], "python,go")
        self.assertEqual(os.listdir(mod.LOCKS), [])

    def test_coordination_open_failure_releases_lease_before_running_command(self):
        mod = self._mod()
        mod._borrow_path = lambda owner: os.path.join(mod.LOCKS, "missing", owner)
        mod.subprocess.call = unittest.mock.Mock()
        with self.assertRaises(FileNotFoundError):
            mod.run_locked("python", ["unused"])
        mod.subprocess.call.assert_not_called()
        self.assertEqual(os.listdir(mod.LOCKS), [])

    def test_outlived_lease_is_not_reused(self):
        # A child that outlived its locked parent keeps the variables; another sandbox now holds the lease.
        mod = self._mod()
        gone = mod.Lease("python")
        gone.acquire()
        gone.release()
        other = mod.Lease("python")
        other.acquire()
        env = {"AGENT_ENV_HELD": "python", mod._lease_var("python"): gone.me}
        # The repair keeps waiting for the lease after _repair gives up on it; once `other` releases, it takes the lease
        # and, finishing, writes the variables it saw back into os.environ. Let it finish here, inside a snapshot of
        # os.environ, so nothing of it reaches the next test (it made test_parent_waits... and
        # test_venv_repair_reuses... flaky on slower machines).
        with unittest.mock.patch.dict(os.environ, {}):
            self.assertFalse(self._repair(mod, env), "stale variables must not bypass another holder's lease")
            other.release()
            self._thread.join(10)
            self.assertFalse(self._thread.is_alive(), "the waiting repair finishes once the lease is free")


if __name__ == "__main__":
    unittest.main()
