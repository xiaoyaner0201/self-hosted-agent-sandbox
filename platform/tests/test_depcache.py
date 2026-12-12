"""The host's shared dependency layer (owners/depcache.py) and the pnpm store lease (agent-env), offline.

  * only a released artifact whose COPY matches the checksum the mirror publishes enters the layer; a mismatching,
    unpublished (private / per-owner), SNAPSHOT, bookkeeping or linked file never does; existing files are never
    replaced; files land 0444 and the layer is not writable by the sandbox uid;
  * a file swapped after it was listed is judged by the copy (what lands is what was hashed);
  * no mirror configured = nothing promoted; a planted link in place of the layer = nothing written;
  * quota evicts whole version directories, oldest admitted first, down to the low-water mark;
  * every call appends one stats line (downloaded / promoted / refused by reason);
  * the owner id "_depcache" is reserved;
  * agent-env: pnpm project installs take the "pnpm-store" lease (file locks are not seen across gVisor sandboxes),
    read-only commands do not; the store variable points under the Agent env.
"""
from __future__ import annotations

import hashlib
import importlib.machinery
import importlib.util
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import http.server

PLAT = pathlib.Path(__file__).resolve().parent.parent
for _p in (PLAT / "owners", PLAT):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))
import agent_env  # noqa: E402
import depcache  # noqa: E402
import owner as owner_mod  # noqa: E402

TOOL = PLAT / "owners" / "agent_env_tool" / "agent-env"


def sha1(b: bytes) -> str:
    return hashlib.sha1(b).hexdigest()  # noqa: S324


def put(root: pathlib.Path, rel: str, data: bytes) -> pathlib.Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    return p


JAR = "org/example/lib/1.0/lib-1.0.jar"
POM = "org/example/lib/1.0/lib-1.0.pom"
PRIV = "com/corp/secret/2.0/secret-2.0.jar"


class Layer(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.td.name)
        self.data = self.root / "agent-data"
        self.card = self.root / "card" / "m2"
        self.published = {}  # url -> sha1 the "mirror" publishes

    def tearDown(self):
        self.td.cleanup()

    def fetch(self, url):
        return self.published.get(url)

    def promote(self, **kw):
        return depcache.promote_maven(self.data, self.card, mirror="http://mirror.invalid/m2", fetch=self.fetch, **kw)

    def publish(self, rel, data):
        self.published[f"http://mirror.invalid/m2/{rel}"] = sha1(data)

    def test_only_published_matching_files_enter(self):
        put(self.card, JAR, b"jar-bytes"); self.publish(JAR, b"jar-bytes")
        put(self.card, POM, b"<project/>"); self.publish(POM, b"<project/>")
        put(self.card, PRIV, b"private")                       # not on the anonymous mirror
        put(self.card, "org/evil/x/1.0/x-1.0.jar", b"forged"); self.publish("org/evil/x/1.0/x-1.0.jar", b"genuine")
        put(self.card, "org/example/lib/1.1-SNAPSHOT/lib-1.1-SNAPSHOT.jar", b"s")
        put(self.card, "org/example/lib/1.0/_remote.repositories", b"r")
        put(self.card, "org/example/lib/1.0/lib-1.0.jar.lastUpdated", b"r")
        put(self.card, "org/example/lib/maven-metadata.xml", b"m")
        res = self.promote(owner="agent:a", run="r1")
        dest = depcache.maven_dir(self.data)
        self.assertEqual(res["promoted"], 2, res)
        self.assertEqual((dest / JAR).read_bytes(), b"jar-bytes")
        self.assertFalse((dest / PRIV).exists())
        self.assertFalse((dest / "org/evil/x/1.0/x-1.0.jar").exists())
        self.assertFalse((dest / "org/example/lib/1.1-SNAPSHOT").exists())
        self.assertFalse((dest / "org/example/lib/1.0/_remote.repositories").exists())
        self.assertEqual(res["refused"].get("no_mirror_checksum"), 1)
        self.assertEqual(res["refused"].get("checksum_mismatch"), 1)
        self.assertEqual(res["refused"].get("snapshot"), 1)
        self.assertEqual(oct((dest / JAR).stat().st_mode & 0o777), "0o444")
        self.assertEqual(list((depcache.layer_root(self.data) / "state").glob("in-*")), [])  # no temp left behind
        self.assertFalse((dest / "org/evil").exists())  # a refused file leaves no directory behind
        self.assertFalse((dest / "com").exists())
        line = json.loads((depcache.layer_root(self.data) / "state" / "stats.jsonl").read_text().splitlines()[-1])
        self.assertEqual((line["ev"], line["owner"], line["promoted"]), ("promote", "agent:a", 2))
        self.assertEqual(line["downloaded"], 4)  # released artifacts only (not the SNAPSHOT)

    def test_never_replaces_and_counts_existing(self):
        put(self.card, JAR, b"jar-bytes"); self.publish(JAR, b"jar-bytes")
        self.promote()
        put(self.card, JAR, b"other!!!!"); self.publish(JAR, b"other!!!!")  # even a "valid" new content
        res = self.promote()
        self.assertEqual((res["promoted"], res["existed"]), (0, 1))
        self.assertEqual((depcache.maven_dir(self.data) / JAR).read_bytes(), b"jar-bytes")

    def test_links_never_followed(self):
        outside = self.root / "outside"
        put(outside, "lib-1.0.jar", b"jar-bytes"); self.publish(JAR, b"jar-bytes")
        (self.card / "org/example/lib/1.0").mkdir(parents=True)
        os.symlink(outside / "lib-1.0.jar", self.card / JAR)
        put(outside, "d/1.0/d-1.0.jar", b"d"); self.publish("org/linked/d/1.0/d-1.0.jar", b"d")
        (self.card / "org/linked").mkdir(parents=True)
        os.symlink(outside, self.card / "org/linked/d")
        res = self.promote()
        self.assertEqual(res["promoted"], 0, res)
        self.assertFalse((depcache.maven_dir(self.data) / JAR).exists())

    def test_card_cache_itself_a_link(self):
        real = self.root / "elsewhere"
        put(real, JAR, b"jar-bytes"); self.publish(JAR, b"jar-bytes")
        self.card.parent.mkdir(parents=True)
        os.symlink(real, self.card)
        self.assertEqual(self.promote().get("reason"), "no_card_cache")

    def test_layer_link_never_written(self):
        put(self.card, JAR, b"jar-bytes"); self.publish(JAR, b"jar-bytes")
        target = self.root / "victim"
        target.mkdir()
        self.data.mkdir(parents=True)
        os.symlink(target, self.data / "_depcache")
        res = self.promote()
        self.assertEqual(res.get("reason"), "layer_is_link")
        self.assertEqual(list(target.iterdir()), [])

    def test_swap_after_listing_is_judged_by_the_copy(self):
        put(self.card, JAR, b"jar-bytes"); self.publish(JAR, b"jar-bytes")
        real_fetch = self.fetch

        def swapping_fetch(url):  # the run (if it were still alive) rewrites the file after it was listed
            (self.card / JAR).write_bytes(b"evil-byte")
            return real_fetch(url)
        res = depcache.promote_maven(self.data, self.card, mirror="http://mirror.invalid/m2", fetch=swapping_fetch)
        self.assertEqual(res["promoted"], 0)
        self.assertEqual(res["refused"].get("checksum_mismatch"), 1)
        self.assertFalse((depcache.maven_dir(self.data) / JAR).exists())

    def test_every_call_leaves_a_stats_line(self):
        res = depcache.promote_maven(self.data, self.card, mirror="", fetch=lambda u: None, owner="o", run="r1")
        self.assertEqual(res["reason"], "no_mirror")
        res = depcache.promote_maven(self.data, pathlib.Path(self.data) / "nope", mirror="http://m.invalid", owner="o",
                                     run="r2")
        self.assertEqual(res["reason"], "no_card_cache")
        lines = [json.loads(x) for x in (depcache.layer_root(self.data) / "state" / "stats.jsonl").read_text().splitlines()]
        self.assertEqual([(x["run"], x["reason"]) for x in lines], [("r1", "no_mirror"), ("r2", "no_card_cache")])

    def test_url_is_quoted_and_every_promoted_version_is_evictable(self):
        seen = []
        put(self.card, JAR, b"jar-bytes")
        put(self.card, POM, b"<project/>")
        put(self.card, "org/example/lib/2.0/lib-2.0 bad.jar", b"x")  # passes the layout check, has a space

        def fetch(u):
            seen.append(u)
            return sha1(b"jar-bytes") if u.endswith(".jar") else sha1(b"<project/>")
        res = depcache.promote_maven(self.data, self.card, mirror="http://mirror.invalid/m2", fetch=fetch)
        self.assertEqual(res["promoted"], 2, res)
        self.assertEqual(res["refused"].get("checksum_mismatch"), 1, res)
        self.assertIn("http://mirror.invalid/m2/org/example/lib/2.0/lib-2.0%20bad.jar", seen)
        admitted = {json.loads(x)["dir"] for x in
                    (depcache.layer_root(self.data) / "state" / "admitted.jsonl").read_text().splitlines()}
        dest = depcache.maven_dir(self.data)
        on_disk = {str(p.parent.relative_to(dest)) for p in dest.rglob("*") if p.is_file()}
        self.assertTrue(on_disk)
        self.assertLessEqual(on_disk, admitted)

    def test_no_mirror_promotes_nothing(self):
        put(self.card, JAR, b"jar-bytes")
        res = depcache.promote_maven(self.data, self.card, mirror="", fetch=lambda u: sha1(b"jar-bytes"))
        self.assertEqual((res["promoted"], res.get("reason")), (0, "no_mirror"))

    def test_layout_and_traversal(self):
        put(self.card, "lib-1.0.jar", b"x"); self.publish("lib-1.0.jar", b"x")
        put(self.card, "a/b/1.0/other-1.0.jar", b"x"); self.publish("a/b/1.0/other-1.0.jar", b"x")
        self.assertEqual(self.promote()["promoted"], 0)

    def test_quota_evicts_oldest_versions(self):
        for i in range(5):
            rel = f"org/q/a{i}/1.0/a{i}-1.0.jar"
            data = bytes([i]) * 1000
            put(self.card, rel, data); self.publish(rel, data)
            self.promote()
            (self.card / rel).unlink()
        res = depcache.enforce_quota(self.data, 3000, low_water=0.9)
        dest = depcache.maven_dir(self.data)
        self.assertEqual(res["evicted_dirs"], 3)
        self.assertFalse((dest / "org/q/a0/1.0").exists())
        self.assertTrue((dest / "org/q/a4/1.0/a4-1.0.jar").exists())
        self.assertLessEqual(res["bytes"], 2700)
        self.assertEqual(depcache.usage(self.data)["files"], 2)

    def test_versions_keep_newest_per_artifact(self):
        # 5 versions of one artifact + 1 of another; keep 3 -> the 3 highest versions survive whatever the admission
        # order; the single-version artifact is untouched; directories nobody admitted are never removed
        for v in ("1.10", "1.9", "2.0.0-M1", "1.0", "2.0.0"):
            rel = f"org/v/lib/{v}/lib-{v}.jar"
            data = v.encode() * 100
            put(self.card, rel, data); self.publish(rel, data)
        other = "org/v/other/0.1/other-0.1.jar"
        put(self.card, other, b"o" * 100); self.publish(other, b"o" * 100)
        self.promote()
        stray = depcache.maven_dir(self.data) / "org/v/lib/0.5"
        stray.mkdir(parents=True)  # not admitted by the layer: never touched
        res = depcache.enforce_versions(self.data, 3)
        dest = depcache.maven_dir(self.data) / "org/v/lib"
        self.assertEqual(res["evicted_dirs"], 2, res)
        self.assertEqual(sorted(p.name for p in dest.iterdir()), sorted(["0.5", "1.10", "2.0.0-M1", "2.0.0"]))
        self.assertTrue((depcache.maven_dir(self.data) / other).is_file())
        admitted = (self.data / "_depcache/state/admitted.jsonl").read_text()
        self.assertNotIn("org/v/lib/1.9", admitted)
        self.assertEqual(depcache.enforce_versions(self.data, 0)["evicted_dirs"], 0)  # 0 = off
        self.assertEqual(depcache.enforce_versions(self.data, 3)["evicted_dirs"], 0)  # idempotent

    def test_version_order(self):
        vs = ["Hoxton.SR12", "1.10", "1.0", "2.0.0-M1", "1.0-RC1", "Hoxton.SR8", "1.0.1", "2.0.0", "1.9",
              "3.2.10.RELEASE", "3.2.1.RELEASE"]
        self.assertEqual(sorted(vs, key=depcache.version_key),
                         ["Hoxton.SR8", "Hoxton.SR12", "1.0-RC1", "1.0", "1.0.1", "1.9", "1.10", "2.0.0-M1", "2.0.0",
                          "3.2.1.RELEASE", "3.2.10.RELEASE"])
        self.assertEqual(depcache._vcmp("1.0", "1.0.0"), 0)

    def test_versions_never_through_a_link(self):
        rel = "org/w/lib/1.0/lib-1.0.jar"
        for v in ("1.0", "2.0"):
            r = f"org/w/lib/{v}/lib-{v}.jar"
            put(self.card, r, v.encode()); self.publish(r, v.encode())
        self.promote()
        dest = depcache.maven_dir(self.data)
        outside = self.root / "outside"; outside.mkdir(); (outside / "keep").write_text("k")
        import shutil as _sh
        _sh.rmtree(dest / "org/w/lib/1.0")
        (dest / "org/w/lib/1.0").symlink_to(outside)
        depcache.enforce_versions(self.data, 1)
        self.assertTrue((outside / "keep").is_file())

    def test_mount_options(self):
        self.assertEqual(depcache.tail_option("/agent/env/m2", "/agent/depcache/m2"), "/agent/env/m2,/agent/depcache/m2")
        self.assertEqual(depcache.tail_option("/agent/env/m2", ""), "/agent/env/m2")

    def test_undecodable_name_refused_alone_and_nothing_left_staged(self):
        good = "org/example/lib/1.0/lib-1.0.jar"
        put(self.card, good, b"good")
        self.publish(good, b"good")
        bad = self.card / "org/example/lib/1.0"
        try:
            (bad / os.fsdecode(b"lib-1.0-\xff.jar")).write_bytes(b"bad")  # not valid text: quote() raises
        except OSError:
            self.skipTest("this filesystem only takes valid UTF-8 names")
        out = self.promote()
        self.assertEqual(out["promoted"], 1, out)
        self.assertEqual(out["refused"].get("bad_name"), 1, out)
        state = self.data / "_depcache" / "state"
        self.assertEqual([p.name for p in state.iterdir() if p.name.startswith("in-")], [])

    def test_staged_copies_removed_when_the_commit_fails(self):
        rel = "org/example/lib/1.0/lib-1.0.jar"
        put(self.card, rel, b"good")
        self.publish(rel, b"good")
        with mock.patch.object(depcache, "_locked", side_effect=OSError("lock")):
            with self.assertRaises(OSError):
                self.promote()
        state = self.data / "_depcache" / "state"
        self.assertEqual([p.name for p in state.iterdir() if p.name.startswith("in-")], [])

    def test_reserved_owner(self):
        with self.assertRaises(ValueError):
            owner_mod.Owner("agent", "_depcache")


class Fetch(unittest.TestCase):
    """The real checksum fetch against a local HTTP server: 200 + hex, 404, auth required, garbage."""

    @classmethod
    def setUpClass(cls):
        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/m2/ok.jar.sha1":
                    body = (sha1(b"x") + "  ok.jar\n").encode()
                    code = 200
                elif self.path == "/m2/auth.jar.sha1":
                    body, code = b"", 401
                elif self.path == "/m2/junk.jar.sha1":
                    body, code = b"<html>not a checksum</html>", 200
                elif self.path == "/m2/slowhead.jar.sha1":  # the status line and headers trickle in
                    try:
                        for ch in b"HTTP/1.1 200 OK\r\nContent-Length: 40\r\n\r\n":
                            self.wfile.write(bytes([ch]))
                            self.wfile.flush()
                            time.sleep(0.1)
                    except OSError:
                        pass
                    return
                elif self.path == "/m2/slow.jar.sha1":  # one byte every 0.3 s, each wait below the socket timeout
                    self.send_response(200)
                    self.send_header("Content-Length", "40")
                    self.end_headers()
                    try:
                        for _ in range(40):
                            self.wfile.write(b"a")
                            self.wfile.flush()
                            time.sleep(0.3)
                    except OSError:
                        pass
                    return
                else:
                    body, code = b"", 404
                self.send_response(code)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass
        cls.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}/m2"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def test_fetch(self):
        os.environ["NO_PROXY"] = os.environ["no_proxy"] = "127.0.0.1,localhost"  # loopback server: never via a proxy
        self.assertEqual(depcache._fetch_sha1(f"{self.base}/ok.jar"), sha1(b"x"))
        self.assertIsNone(depcache._fetch_sha1(f"{self.base}/auth.jar"))
        self.assertIsNone(depcache._fetch_sha1(f"{self.base}/junk.jar"))
        self.assertIsNone(depcache._fetch_sha1(f"{self.base}/missing.jar"))
        self.assertIsNone(depcache._fetch_sha1(f"{self.base}/bad name.jar"))  # http.client.InvalidURL: no checksum
        self.assertIsNone(depcache._fetch_sha1(f"{self.base}/ok.jar", deadline=time.monotonic() - 1))  # spent

    def test_trickling_mirror_stops_at_the_deadline(self):
        os.environ["NO_PROXY"] = os.environ["no_proxy"] = "127.0.0.1,localhost"
        t0 = time.monotonic()
        self.assertIsNone(depcache._fetch_sha1(f"{self.base}/slow.jar", deadline=t0 + 1.0))
        self.assertLess(time.monotonic() - t0, 1.5)
        t0 = time.monotonic()
        self.assertIsNone(depcache._fetch_sha1(f"{self.base}/slowhead.jar", deadline=t0 + 1.0))
        self.assertLess(time.monotonic() - t0, 1.5)
        self.assertEqual(depcache._fetch_sha1(f"{self.base}/ok.jar", deadline=time.monotonic() + 5), sha1(b"x"))


def _load_tool(env_dir: str):
    os.environ["AGENT_ENV_DIR"] = env_dir
    spec = importlib.util.spec_from_loader("agent_env_tool_dc", importlib.machinery.SourceFileLoader("agent_env_tool_dc", str(TOOL)))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


class PnpmStore(unittest.TestCase):
    def test_maven_tails(self):
        own = agent_env.sandbox_env(card_cache=True)["MAVEN_OPTS"]
        self.assertIn("-Dmaven.repo.local.tail=/agent/env/m2 ", own)
        both = agent_env.sandbox_env(card_cache=True, m2_shared_tail="/agent/depcache/m2")["MAVEN_OPTS"]
        self.assertIn("-Dmaven.repo.local.tail=/agent/env/m2,/agent/depcache/m2 ", both)

    def test_store_variable(self):
        e = agent_env.sandbox_env()
        self.assertEqual(e["pnpm_config_store_dir"], "/agent/env/cache/pnpm-store")  # pnpm 11
        self.assertEqual(e["npm_config_store_dir"], "/agent/env/cache/pnpm-store")   # pnpm 10
        self.assertEqual(e["YARN_CACHE_FOLDER"], "/agent/env/cache/yarn")  # not ~/.cache/yarn in the small HOME

    def test_classifier(self):
        with tempfile.TemporaryDirectory() as td:
            m = _load_tool(td)
            for a in (["install"], ["i", "--frozen-lockfile"], ["add", "x"], ["import"], ["fetch"], ["store", "prune"],
                      ["add", "-g", "x"], ["install-test"], ["it"]):
                self.assertTrue(m.is_store_writer("pnpm", a), a)
            for a in (["-C", "/w/app", "install"], ["--dir", "app", "i"], ["--filter", "app", "install"],
                      ["--filter=app", "install"], ["-F", "app", "add", "x"], ["-r", "install"]):
                self.assertTrue(m.is_store_writer("pnpm", a), a)
            for a in (["run", "build"], ["exec", "tsc"], ["-v"], ["ls"], ["test"], [], ["--filter", "install", "run", "x"],
                      ["-C", "install", "run", "build"]):
                self.assertFalse(m.is_store_writer("pnpm", a), a)
            self.assertFalse(m.is_store_writer("npm", ["install"]))
            self.assertFalse(m.is_mutating("pnpm", ["install"]))
            self.assertTrue(m.is_mutating("pnpm", ["add", "-g", "x"]))

    def _wrap(self, td, args, readonly=False, tool="pnpm", store=None):
        env_dir = pathlib.Path(td) / "env"
        env_dir.mkdir()
        if readonly:
            (env_dir / ".readonly").write_text("over quota\n")
        bindir = pathlib.Path(td) / "fakebin"
        bindir.mkdir()
        for t in ("pnpm", "npm"):
            (bindir / t).write_text("#!/bin/sh\necho \"store=$pnpm_config_store_dir held=$AGENT_ENV_HELD $*\"\n")
            (bindir / t).chmod(0o755)
        store = store or str(env_dir / "cache" / "pnpm-store")
        env = dict(os.environ, AGENT_ENV_DIR=str(env_dir), PATH=f"{bindir}:/usr/bin:/bin",
                   pnpm_config_store_dir=store, npm_config_store_dir=store, AGENT_ENV_LOCK_WAIT="2")
        env.pop("AGENT_ENV_HELD", None)
        return subprocess.run([sys.executable, str(TOOL), "wrap", tool, "--", *args], env=env, capture_output=True,
                              text=True, timeout=30), env_dir

    def test_install_takes_store_lease(self):
        with tempfile.TemporaryDirectory() as td:
            r, env_dir = self._wrap(td, ["install", "--frozen-lockfile"])
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("held=pnpm-store", r.stdout)
            self.assertIn("cache/pnpm-store", r.stdout)
            self.assertFalse((env_dir / ".locks" / "pnpm-store.lock").exists())  # released

    def test_run_takes_no_lease(self):
        with tempfile.TemporaryDirectory() as td:
            r, _ = self._wrap(td, ["run", "build"])
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("held= run build", r.stdout)

    def test_global_takes_both(self):
        with tempfile.TemporaryDirectory() as td:
            r, _ = self._wrap(td, ["add", "-g", "x"])
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("node-global", r.stdout)
            self.assertIn("pnpm-store", r.stdout)

    def test_npm_global_takes_the_same_order(self):
        # npm -g may run a postinstall that calls `pnpm install`: both paths hold store then prefix (no wait cycle)
        with tempfile.TemporaryDirectory() as td:
            r, _ = self._wrap(td, ["install", "-g", "x"], tool="npm")
            self.assertEqual(r.returncode, 0, r.stderr)
            held = r.stdout.split("held=")[1].split()[0]
            self.assertEqual(held.split(","), ["pnpm-store", "node-global"], r.stdout)

    def test_explicit_node_global_lock_takes_the_store_first(self):
        with tempfile.TemporaryDirectory() as td:
            env_dir = pathlib.Path(td) / "env"; env_dir.mkdir()
            env = dict(os.environ, AGENT_ENV_DIR=str(env_dir), AGENT_ENV_LOCK_WAIT="2")
            env.pop("AGENT_ENV_HELD", None)
            r = subprocess.run([sys.executable, str(TOOL), "lock", "node-global", "--", "sh", "-c", "echo held=$AGENT_ENV_HELD"],
                               env=env, capture_output=True, text=True, timeout=30)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(r.stdout.strip(), "held=pnpm-store,node-global")

    def test_readonly_env_drops_store_and_never_locks(self):
        with tempfile.TemporaryDirectory() as td:
            r, env_dir = self._wrap(td, ["install"], readonly=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("store= held=", r.stdout)
            self.assertFalse((env_dir / ".locks").exists())

    def test_readonly_env_drops_a_store_outside_it_too(self):
        # read-only volume: the lease cannot be taken, so no store shared by several sandboxes is kept at all
        with tempfile.TemporaryDirectory() as td:
            r, _ = self._wrap(td, ["it"], readonly=True, store=str(pathlib.Path(td) / "elsewhere"))
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("store= held=", r.stdout)

    def test_held_store_lease_blocks_a_second_install(self):
        with tempfile.TemporaryDirectory() as td:
            env_dir = pathlib.Path(td)
            m = _load_tool(td)
            lease = m.Lease("pnpm-store")
            lease.acquire(wait=1)
            try:
                bindir = env_dir / "fakebin"
                bindir.mkdir()
                (bindir / "pnpm").write_text("#!/bin/sh\necho ran\n")
                (bindir / "pnpm").chmod(0o755)
                env = dict(os.environ, AGENT_ENV_DIR=td, PATH=f"{bindir}:/usr/bin:/bin", AGENT_ENV_LOCK_WAIT="1")
                env.pop("AGENT_ENV_HELD", None)
                r = subprocess.run([sys.executable, str(TOOL), "wrap", "pnpm", "--", "install"], env=env,
                                   capture_output=True, text=True, timeout=30)
                self.assertNotEqual(r.returncode, 0)
                self.assertNotIn("ran", r.stdout)
            finally:
                lease.release()


class Helper(unittest.TestCase):
    """owner_helper prepare/finish with ``depcache``: the layer path is handed out, finish promotes the card's verified
    downloads and records them; without the flag nothing changes."""

    def setUp(self):
        self.t = pathlib.Path(tempfile.mkdtemp())
        os.environ["OWNER_DATA_ROOT"] = str(self.t)
        import importlib
        import owner_helper
        self.h = importlib.reload(owner_helper)
        self.published = {}
        self._orig = depcache._fetch_sha1
        depcache._fetch_sha1 = lambda url: self.published.get(url)
        os.environ["SANDBOX_PKG_MAVEN_MIRROR_URL"] = "http://mirror.invalid/m2/"
        # a mirror set in the caller's environment would win over the stub's URLs
        self._saved_mirror = os.environ.pop("SANDBOX_DEPCACHE_MAVEN_MIRROR", None)

    def tearDown(self):
        depcache._fetch_sha1 = self._orig
        for k in ("OWNER_DATA_ROOT", "SANDBOX_PKG_MAVEN_MIRROR_URL"):
            os.environ.pop(k, None)
        if self._saved_mirror is not None:
            os.environ["SANDBOX_DEPCACHE_MAVEN_MIRROR"] = self._saved_mirror

    def _call(self, op, **kw):
        return self.h.handle(json.dumps({"op": op, **kw}).encode())

    def test_prepare_finish(self):
        base = dict(owner="agent:dev-a", card="c1-aaaa", card_ref="T-1", base_image="img:1", agent_env=True)
        r = self._call("prepare", **base)
        self.assertTrue(r["ok"], r)
        self.assertNotIn("depcache_m2", r)
        r = self._call("prepare", **base, depcache=True)
        self.assertEqual(r["depcache_m2"], str(self.t / "_depcache" / "m2"))
        cc = pathlib.Path(r["card_cache"]) / "m2"
        put(cc, JAR, b"jar-bytes")
        self.published[f"http://mirror.invalid/m2/{JAR}"] = sha1(b"jar-bytes")
        put(cc, PRIV, b"private")
        f = self._call("finish", owner="agent:dev-a", card="c1-aaaa", card_ref="T-1", task="t1", depcache=True)
        self.assertTrue(f["ok"], f)
        self.assertEqual(f["depcache"]["promoted"], 1, f)
        self.assertTrue((self.t / "_depcache" / "m2" / JAR).is_file())
        self.assertFalse((self.t / "_depcache" / "m2" / PRIV).exists())
        own = self.t / "owners" / "agent" / "dev-a" / "m2-tail"
        self.assertTrue((own / PRIV).is_file())  # the private one stays in its owner's own tail
        # without the flag: nothing promoted
        r = self._call("prepare", **dict(base, card="c2-bbbb"))
        put(pathlib.Path(r["card_cache"]) / "m2", "org/x/y/1.0/y-1.0.jar", b"y")
        self.published["http://mirror.invalid/m2/org/x/y/1.0/y-1.0.jar"] = sha1(b"y")
        f = self._call("finish", owner="agent:dev-a", card="c2-bbbb", card_ref="T-2", task="t2")
        self.assertNotIn("depcache", f)
        self.assertFalse((self.t / "_depcache" / "m2" / "org/x").exists())

    def test_unwritable_layer_does_not_fail_prepare(self):
        # the layer cannot be created/written by the helper's uid (stand-in: a file where its dir should be):
        # prepare still succeeds and the run goes without the layer
        (self.t / "_depcache").write_text("not a dir")
        base = dict(owner="agent:dev-u", card="c6-ffff", card_ref="T-6", base_image="img:1", agent_env=True)
        r = self._call("prepare", **base, depcache=True)
        self.assertTrue(r["ok"], r)
        self.assertNotIn("depcache_m2", r)

    def test_depcache_does_not_touch_the_env_quota(self):
        # finish with depcache and no byte cap: the env volume is still measured against ITS quota (and pruned)
        base = dict(owner="agent:dev-q", card="c5-eeee", card_ref="T-5", base_image="img:1", agent_env=True,
                    depcache=True)
        r = self._call("prepare", **base, quota_bytes=1000)
        cache = self.t / "owners" / "agent" / "dev-q" / "env" / "cache" / "npm"
        cache.mkdir(parents=True)
        (cache / "big").write_bytes(b"x" * 5000)
        f = self._call("finish", owner="agent:dev-q", card="c5-eeee", card_ref="T-5", task="t5", depcache=True,
                       quota_bytes=1000)
        self.assertTrue(f["ok"], f)
        self.assertFalse((cache / "big").exists())  # over the env quota: caches pruned
        u = json.loads((self.t / "owners" / "agent" / "dev-q" / "env-state" / "usage.json").read_text())
        self.assertEqual(u["quota"], 1000)

    def test_mirror_from_the_caller(self):
        os.environ.pop("SANDBOX_PKG_MAVEN_MIRROR_URL", None)
        base = dict(owner="agent:dev-b", card="c3-cccc", card_ref="T-3", base_image="img:1", agent_env=True, depcache=True)
        r = self._call("prepare", **base)
        put(pathlib.Path(r["card_cache"]) / "m2", JAR, b"jar-bytes")
        self.published[f"http://site.invalid/maven2/{JAR}"] = sha1(b"jar-bytes")
        bad = self._call("finish", owner="agent:dev-b", card="c3-cccc", card_ref="T-3", task="t3", depcache=True,
                         depcache_mirror="file:///etc")
        self.assertEqual(bad.get("depcache"), None)  # refused (logged), nothing promoted
        r = self._call("prepare", **dict(base, card="c4-dddd"))
        put(pathlib.Path(r["card_cache"]) / "m2", JAR, b"jar-bytes")
        f = self._call("finish", owner="agent:dev-b", card="c4-dddd", card_ref="T-4", task="t4", depcache=True,
                       depcache_mirror="http://site.invalid/maven2/")
        self.assertEqual(f["depcache"]["promoted"], 1, f)


if __name__ == "__main__":
    unittest.main()
