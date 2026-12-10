"""Gateway core and admission client work for any caller (offline).

A tiny adapter with its own identity rule (a "job token", credentials from CREDS only) uses nothing but
platform/gateway.py. Checked against a fake upstream:
  * REGISTER binds a run key; an unknown key and a REVOKEd key answer 401; ALIAS works and is revoked on its own;
  * inbound credentials (Authorization, x-api-key, x-goog-api-key, ?key=) never reach the upstream; the gateway attaches
    the run's own upstream credential instead; CREDS values are dropped on REVOKE;
  * proxy_req / proxy_deny audit lines carry who and which run, never the run key or the query string;
  * keep-alive: a refused request with a body leaves the connection usable for the next request;
  * large bodies stream through as chunked (memory stays flat), small ones keep Content-Length;
  * the Git boundary (git_policy) refuses a push to main before anything reaches the forge;
  * admission.admit_wait passes ns= to the service and fails open when it is unreachable;
  * public MCP (/pmcp/): consecutive requests reuse one keep-alive upstream connection; a response that closes the
    connection is not pooled; an idle pooled connection the upstream dropped is retried once on a fresh connection.
"""
from __future__ import annotations

import base64
import contextlib
import http.client
import http.server
import io
import json
import os
import pathlib
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

PLAT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PLAT))
import admission  # noqa: E402
import gateway  # noqa: E402


class _Up(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    seen: list = []

    def log_message(self, *a):
        pass

    def _any(self):
        n = int(self.headers.get("Content-Length") or 0)
        if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
            body = b""
            while True:
                sz = int(self.rfile.readline().strip(), 16)
                if sz == 0:
                    self.rfile.readline()
                    break
                body += self.rfile.read(sz)
                self.rfile.readline()
            mode = "chunked"
        else:
            body = self.rfile.read(n) if n else b""
            mode = "length"
        _Up.seen.append({"path": self.path, "m": self.command, "auth": self.headers.get("Authorization", ""),
                         "xkey": self.headers.get("x-api-key", ""), "gkey": self.headers.get("x-goog-api-key", ""),
                         "n": len(body), "mode": mode})
        out = b'{"ok":true}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    do_GET = do_POST = do_PUT = _any


class JobGateway(gateway.Gateway):
    """A minimal adapter: identity = a 'job_' token issued by the caller itself; routes /api/ and /git/."""

    JOBS = {"job_ci_build_1": ("temporal.ci-build", "wf-42")}

    def verify_identity(self, credential, claimed_extra=""):
        hit = self.JOBS.get(credential)
        return ((hit[0], hit[1], time.time() + 600), "") if hit else (None, "job_token_invalid")

    def cred_kinds(self):
        return {"api", "git"}

    def dispatch(self, h, run, raw_path, t0):
        raw_path = h._path_without_key()
        kind, _, tail = raw_path.lstrip("/").partition("/")
        rest = "/" + tail
        up = self.upstreams.get(kind)
        if not up:
            return h._deny(404, "unknown_route")
        pieces = None
        if kind == "git":
            ok, pieces = h.git_guard(rest, run["agent"], run)
            if not ok:
                return
        hdr = h.inbound_headers()
        tok = self.secret(run, kind)
        if not tok:
            return h._deny(404, "no_credential")
        hdr["Authorization"] = f"Bearer {tok}" if kind == "api" else "Basic " + base64.b64encode(f"ci:{tok}".encode()).decode()
        h.relay(kind, run, up, rest, hdr, t0, pieces=pieces)


class GatewayCore(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.up = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Up)
        threading.Thread(target=cls.up.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{cls.up.server_address[1]}"
        cls.td = tempfile.TemporaryDirectory()
        cls.gw = JobGateway({"api": url + "/base", "git": url + "/forge"}, listen_addr=("127.0.0.1", 0),
                            admin_sock=os.path.join(cls.td.name, "admin.sock"))
        cls.port = cls.gw.start()[1]

    @classmethod
    def tearDownClass(cls):
        cls.gw.stop()
        cls.up.shutdown()
        cls.td.cleanup()

    def setUp(self):
        _Up.seen.clear()
        self.out = io.StringIO()
        self.rk = "rk_" + os.urandom(12).hex()
        self.assertEqual(self.admin(f"REGISTER {self.rk} job_ci_build_1"), "OK temporal.ci-build wf-42")
        self.assertEqual(self.admin(f'CREDS {self.rk} {{"api": "UPSTREAM-SECRET-1", "git": "FORGE-SECRET-1", "other": "x"}}'), "OK")

    def tearDown(self):
        self.admin(f"REVOKE {self.rk}")

    def admin(self, line):
        with contextlib.redirect_stdout(self.out):
            return gateway.admin_cmd(self.gw.admin_sock, line)

    def req(self, method, path, body=None, headers=None, conn=None):
        c = conn or http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        with contextlib.redirect_stdout(self.out):
            c.request(method, path, body=body, headers=headers or {})
            r = c.getresponse()
            data = r.read()
        return r.status, data, c

    def lines(self):
        return [json.loads(x) for x in self.out.getvalue().splitlines() if x.startswith("{")]

    def test_identity_is_the_adapters(self):
        self.assertTrue(self.admin("REGISTER rk_" + "x" * 20 + " mat_looks_like_another_token").startswith("ERR job_token_invalid"))
        self.assertEqual(self.admin("REGISTER short job_ci_build_1"), "ERR bad_run_key")
        self.assertTrue(self.admin("REGISTER rk_" + "y" * 20 + " job_ci_build_1 someone-else").startswith("ERR agent_mismatch"))

    def test_credentials_stripped_and_attached(self):
        # the run key in the query string (Gemini-native clients): never forwarded
        st, _, _ = self.req("POST", f"/api/v1/x?key={self.rk}&q=1", b'{"a":1}', {"Content-Type": "application/json"})
        self.assertEqual(st, 200)
        got = _Up.seen[-1]
        self.assertEqual(got["path"], "/base/v1/x?q=1")
        self.assertEqual(got["auth"], "Bearer UPSTREAM-SECRET-1")  # the run's credential, not the caller's
        # the run key as x-api-key, plus a caller x-goog-api-key: neither reaches the upstream
        st, _, _ = self.req("POST", "/api/v1/y", b"{}", {"x-api-key": self.rk, "x-goog-api-key": "CALLER-G"})
        self.assertEqual(st, 200)
        got = _Up.seen[-1]
        self.assertEqual((got["xkey"], got["gkey"], got["auth"]), ("", "", "Bearer UPSTREAM-SECRET-1"))
        req = [x for x in self.lines() if x.get("ev") == "proxy_req"][-1]
        self.assertEqual((req["agent"], req["task"], req["kind"], req["status"]), ("temporal.ci-build", "wf-42", "api", 200))
        self.assertEqual(req["provider"], "")   # the core does not stamp an adapter default on someone else's run
        self.assertNotIn(self.rk, self.out.getvalue())
        self.assertNotIn("UPSTREAM-SECRET-1", self.out.getvalue())

    def test_unknown_and_revoked_keys(self):
        st, _, _ = self.req("GET", "/api/v1/x", headers={"Authorization": "Bearer rk_nope_nope_nope_nope"})
        self.assertEqual(st, 401)
        alias = "rk_alias_" + os.urandom(8).hex()
        self.assertEqual(self.admin(f"ALIAS {alias} {self.rk}"), "OK")
        self.assertEqual(self.req("GET", "/api/v1/x", headers={"Authorization": f"Bearer {alias}"})[0], 200)
        self.admin(f"REVOKE {alias}")
        self.assertEqual(self.req("GET", "/api/v1/x", headers={"Authorization": f"Bearer {alias}"})[0], 401)
        # the original key is still a valid run, but an ALIAS shares the creds dict: REVOKE of either clears the
        # run's upstream credentials (same as before S6), so nothing is attached any more -> 404 no_credential
        st, data, _ = self.req("GET", "/api/v1/x", headers={"Authorization": f"Bearer {self.rk}"})
        self.assertEqual((st, json.loads(data)["error"]), (404, "no_credential"))
        deny = [x for x in self.lines() if x.get("ev") == "proxy_deny"]
        self.assertTrue(deny and deny[0]["agent"] == "" and deny[0]["status"] == 401)   # unknown key stays anonymous

    def test_keepalive_after_refusal_and_streaming(self):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        st, _, c = self.req("POST", "/nope/x", b"z" * 5000, {"Authorization": f"Bearer {self.rk}"}, conn=c)
        self.assertEqual(st, 404)
        big = b"b" * (gateway.BODY_BUFFER_MAX + 17)
        st, _, c = self.req("PUT", "/api/blob", big, {"Authorization": f"Bearer {self.rk}"}, conn=c)
        self.assertEqual(st, 200, "same keep-alive connection usable after a refused request with a body")
        self.assertEqual((_Up.seen[-1]["n"], _Up.seen[-1]["mode"]), (len(big), "chunked"))
        st, _, c = self.req("PUT", "/api/small", b"s" * 10, {"Authorization": f"Bearer {self.rk}"}, conn=c)
        self.assertEqual((_Up.seen[-1]["n"], _Up.seen[-1]["mode"]), (10, "length"))
        c.close()

    def test_git_boundary(self):
        a, b = "a" * 40, "b" * 40
        line = f"{a} {b} refs/heads/main\0 report-status agent=git/2".encode()
        body = b"%04x" % (len(line) + 4) + line + b"0000" + b"PACK"
        auth = base64.b64encode(f"x:{self.rk}".encode()).decode()
        st, data, _ = self.req("POST", "/git/org/repo.git/git-receive-pack", body,
                               {"Authorization": f"Basic {auth}", "Content-Type": "application/x-git-receive-pack-request"})
        self.assertEqual(st, 200)
        self.assertIn(b"protected", data)
        self.assertEqual(_Up.seen, [], "nothing reached the forge")
        st, _, _ = self.req("GET", "/git/org/repo.git/info/refs?service=git-upload-pack", headers={"Authorization": f"Basic {auth}"})
        self.assertEqual((st, _Up.seen[-1]["auth"]), (200, "Basic " + base64.b64encode(b"ci:FORGE-SECRET-1").decode()))

    def test_gitlab_project_without_dot_git(self):
        # GitLab would 301 <project>/info/refs to an absolute URL; the gateway asks for <project>.git itself
        auth = base64.b64encode(f"x:{self.rk}".encode()).decode()
        with mock.patch.dict(os.environ, {"SANDBOX_GIT_FORGE": "gitlab"}):
            st, _, _ = self.req("GET", "/git/grp/sub/proj/info/refs?service=git-upload-pack",
                                headers={"Authorization": f"Basic {auth}"})
            self.assertEqual((st, _Up.seen[-1]["path"]), (200, "/forge/grp/sub/proj.git/info/refs?service=git-upload-pack"))
            st, _, _ = self.req("GET", "/git/grp/proj.git/info/refs?service=git-upload-pack",
                                headers={"Authorization": f"Basic {auth}"})
            self.assertEqual(_Up.seen[-1]["path"], "/forge/grp/proj.git/info/refs?service=git-upload-pack")
        st, _, _ = self.req("GET", "/git/org/repo/info/refs?service=git-upload-pack", headers={"Authorization": f"Basic {auth}"})
        self.assertEqual(_Up.seen[-1]["path"], "/forge/org/repo/info/refs?service=git-upload-pack", "default dialect: as sent")


class Admission(unittest.TestCase):
    def test_namespace_passed_and_failopen(self):
        seen = []

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                seen.append(self.path)
                b = b'{"ok": true, "reason": "ok"}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)
        s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=s.serve_forever, daemon=True).start()
        try:
            r = admission.admit_wait(f"http://127.0.0.1:{s.server_address[1]}", "temporal-x-1", "2Gi", 10, namespace="sbx-tmp")
            self.assertTrue(r["ok"])
            self.assertIn("ns=sbx-tmp", seen[0])
        finally:
            s.shutdown()
        with mock.patch.dict(os.environ, {"SANDBOX_ADMIT_FAILOPEN_S": "0"}):
            r = admission.admit_wait("http://127.0.0.1:1", "p", "1Gi", 10)
        self.assertEqual((r["ok"], r["reason"]), (True, "admit_unreachable"))

    def test_hook_raises_given_type(self):
        class Mine(RuntimeError):
            pass
        hook = admission.admission_hook("http://127.0.0.1:1", "1Gi", 0, timeout_exc=Mine)
        with mock.patch.dict(os.environ, {"SANDBOX_ADMIT_FAILOPEN_S": "999"}):
            with self.assertRaises(Mine):
                hook(None)



class _McpUp(http.server.BaseHTTPRequestHandler):
    """Fake public MCP upstream: counts TCP connections; ``close_after`` answers with Connection: close."""
    protocol_version = "HTTP/1.1"
    conns: set = set()
    close_after = False

    def log_message(self, *a):
        pass

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        _McpUp.conns.add(self.client_address)
        out = b'{"jsonrpc":"2.0","id":1,"result":{}}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        if _McpUp.close_after:
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()
        self.wfile.write(out)


class McpGateway(JobGateway):
    def dispatch(self, h, run, raw_path, t0):
        raw_path = h._path_without_key()
        kind, _, tail = raw_path.lstrip("/").partition("/")
        if kind == "pmcp":
            return h.public_mcp(run, "/" + tail, t0)
        return h._deny(404, "unknown_route")


class PublicMcpKeepAlive(unittest.TestCase):
    def setUp(self):
        _McpUp.conns = set()
        _McpUp.close_after = False
        self.up = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _McpUp)
        threading.Thread(target=self.up.serve_forever, daemon=True).start()
        self.td = tempfile.TemporaryDirectory()
        env = json.dumps({"docs": {"url": f"http://127.0.0.1:{self.up.server_address[1]}/mcp"}})
        with mock.patch.dict(os.environ, {"PUBLIC_MCP_UPSTREAMS": env}):
            self.gw = McpGateway({}, listen_addr=("127.0.0.1", 0), admin_sock=os.path.join(self.td.name, "a.sock"))
        self.port = self.gw.start()[1]
        # audit lines are emitted from the gateway's request threads: capture them at the source
        self.events = []
        patcher = mock.patch.object(gateway, "emit", lambda **kw: self.events.append(kw))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.rk = "rk_" + os.urandom(12).hex()
        with contextlib.redirect_stdout(io.StringIO()):
            gateway.admin_cmd(self.gw.admin_sock, f"REGISTER {self.rk} job_ci_build_1")
        self.gw.runs[self.rk]["pmcp"] = ["docs"]

    def tearDown(self):
        self.gw.stop()
        self.up.shutdown()
        self.up.server_close()
        self.td.cleanup()

    def call(self, n=1):
        sts = []
        for _ in range(n):
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            c.request("POST", "/pmcp/docs", body=b'{"jsonrpc":"2.0","id":1,"method":"tools/list"}',
                      headers={"Authorization": f"Bearer {self.rk}", "Content-Type": "application/json"})
            r = c.getresponse()
            r.read()
            c.close()
            sts.append(r.status)
        return sts

    def audit(self, n):
        # the audit line is written in the gateway's finally block, after the client already has the response
        deadline = time.monotonic() + 5
        while True:
            got = [e for e in list(self.events) if e.get("kind") == "pmcp"]
            if len(got) >= n or time.monotonic() > deadline:
                return got
            time.sleep(0.01)

    def test_consecutive_requests_share_one_upstream_connection(self):
        self.assertEqual(self.call(4), [200] * 4)
        self.assertEqual(len(_McpUp.conns), 1, "four requests, one upstream TCP connection")
        self.assertEqual([a["reused"] for a in self.audit(4)], [False, True, True, True])

    def test_connection_close_is_not_pooled(self):
        _McpUp.close_after = True
        self.assertEqual(self.call(3), [200] * 3)
        self.assertEqual(len(_McpUp.conns), 3)
        self.assertEqual([a["reused"] for a in self.audit(3)], [False, False, False])

    def test_stale_pooled_connection_is_retried_fresh(self):
        self.assertEqual(self.call(1), [200])
        # the upstream drops the idle connection (server keep-alive timeout): close the pooled socket's peer side
        with self.gw.pmcp_pool.lock:
            (conn, _), = [x for lst in self.gw.pmcp_pool.idle.values() for x in lst]
        conn.sock.shutdown(2)
        self.assertEqual(self.call(1), [200], "the request is sent again on a new connection, not answered 502")
        self.assertEqual(len(_McpUp.conns), 2)
        self.assertEqual(self.audit(2)[-1]["reused"], False)

    def test_idle_connections_expire(self):
        self.gw.pmcp_pool.idle_s = 0.0
        self.assertEqual(self.call(2), [200, 200])
        self.assertEqual(len(_McpUp.conns), 2, "an idle connection older than idle_s is not reused")


if __name__ == "__main__":
    unittest.main()
