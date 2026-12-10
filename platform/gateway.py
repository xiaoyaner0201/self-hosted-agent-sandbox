#!/usr/bin/env python3
"""Sandbox egress gateway core.

Sandboxes have no internet: their NetworkPolicy lets them reach this gateway and the dependency cache only. The gateway
is how a sandbox reaches anything else, and it is the only place upstream credentials exist:

  * one ephemeral **run key** per run (a card, a CI job, a Temporal activity). The sandbox gets only that key.
    ``REGISTER <run_key> <credential> [claimed_owner] [claimed_extra]`` on the admin Unix socket (0600, same uid as
    the caller) binds it to a verified identity; ``REVOKE <run_key>`` ends it (the next request answers 401);
    ``ALIAS <new> <existing>`` adds a second key for the same run; ``CREDS <run_key> <json>`` stores per-run upstream
    credentials in memory only. How a credential is verified is the adapter's ``verify_identity`` (an adapter
    may check a task token of its orchestrator, a CI job token, ...).
  * **inbound credentials are stripped**: Authorization / x-api-key / x-goog-api-key / proxy headers / hop-by-hop
    headers never go upstream; identity comes only from the run key, never from URL segments or caller headers.
  * **routes**: ``/<kind>/<rest>`` -> ``upstreams[kind]``. Which kinds a run may use and how each is checked is the
    adapter's ``dispatch``; the core forwards and attaches the upstream credential (``attach_auth``).
  * **audit**: one ``proxy_req`` line per forwarded request and one ``proxy_deny`` line per refusal (who, which run,
    route kind, upstream host, status, bytes in/out, ms). Never headers, bodies or query strings (a ``?key=`` run key
    must never reach a log).
  * **keep-alive framing**: after every request the connection is positioned exactly at the next request or
    closed; refused bodies are drained up to BODY_DRAIN_MAX.
  * **streaming**: request bodies above BODY_BUFFER_MAX are relayed piece by piece as chunked (a large git push must
    not grow the gateway); responses are relayed chunk by chunk as they arrive.
  * **Git boundary** (git_policy.py): fetch and branch pushes pass; merge / tags / releases / API file writes / pushes
    to protected branches are refused before anything reaches the forge.
  * **public MCP** (``/pmcp/<name>/``, public_mcp.py): allowlisted credential-free MCP upstreams, per-run declared
    names, per-server denied tools.
  * **private registries** (``/repo/<name>/``, repo_proxy.py): read-only Maven / npm registries that need an account;
    the account stays here, the sandbox sends its run key, writes (deploy / publish) are refused.
  * **web search** (``/ws/``): a Responses call whose tools are all ``web_search`` on an allowed model, nothing else.
  * **pacing**: an optional scheduler-wide start-rate limit for chosen routes (``Pacer``).

What is NOT here (adapter layer): how a run's identity is verified (task
tokens, an identity service), where upstream credentials come from (a secret store, per-owner secrets, per-run env),
the adapter's own routes, per-run budgets, adapter-specific stores and namespaces.
"""
from __future__ import annotations

import base64
import http.client
import http.server
import json
import os
import pathlib
import socket
import socketserver
import sys
import threading
import time
import urllib.parse

HERE = pathlib.Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import git_policy  # noqa: E402
import public_mcp  # noqa: E402
import repo_proxy  # noqa: E402

# Request bodies are relayed in pieces: at most BODY_BUFFER_MAX is buffered (small API calls keep their
# Content-Length); larger bodies such as git pushes stream through as chunked.
BODY_PIECE = 64 * 1024
BODY_BUFFER_MAX = 1024 * 1024
# A request answered without consuming its body (refusals) is drained up to this many bytes so the keep-alive
# connection stays aligned on the next request; past it, or when a body was only partly read, the connection is closed.
BODY_DRAIN_MAX = 8 * BODY_BUFFER_MAX

# Never forwarded upstream: hop-by-hop headers and every inbound credential (the run key itself travels in these).
HOP = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade", "host", "content-length",
    "authorization", "x-api-key", "x-agent-id", "x-goog-api-key",
}


def chain_pieces(head: bytes, rest):
    if head:
        yield head
    yield from rest


def search_reason(body: object, models: list[str]) -> str | None:
    """/ws/ (web search through the model gateway's OpenAI Responses API): only a Responses call whose tools are all
    web_search, on an allowed model, not stored / backgrounded. Anything else belongs on the model route."""
    if not isinstance(body, dict):
        return "bad_json"
    if body.get("model") not in models:
        return "search_model"
    tools = body.get("tools")
    if not isinstance(tools, list) or not tools:
        return "search_tools"
    if not all(isinstance(t, dict) and str(t.get("type", "")).startswith("web_search") for t in tools):
        return "search_tools"
    if body.get("background") or body.get("store") is True:
        return "search_store"
    return None


class UpstreamPool:
    """Idle keep-alive connections to upstreams, per (scheme, host, port).

    Opening a TLS connection to a distant upstream costs one TCP and one TLS round trip on every request when each
    request gets a fresh connection; a client that sends a handful of short requests in a row (an MCP handshake:
    initialize, notifications/initialized, tools/list) pays it each time. A connection goes back to the pool only when
    its response was read to the end and the upstream did not ask to close it; idle connections older than
    ``idle_s`` (kept below common server keep-alive timeouts) are dropped instead of reused."""

    def __init__(self, max_idle: int = 8, idle_s: float = 20.0, clock=time.monotonic):
        self.max_idle, self.idle_s, self.clock = max_idle, idle_s, clock
        self.idle: dict[tuple, list] = {}
        self.lock = threading.Lock()

    @staticmethod
    def key(up) -> tuple:
        return (up.scheme, up.hostname, up.port)

    def get(self, up, timeout: float) -> tuple[http.client.HTTPConnection, bool]:
        """(connection, reused)."""
        k = self.key(up)
        now = self.clock()
        stale = []
        conn = None
        with self.lock:
            lst = self.idle.get(k, [])
            while lst:
                c, at = lst.pop()
                if now - at < self.idle_s:
                    conn = c
                    break
                stale.append(c)
        for c in stale:
            c.close()
        if conn is not None:
            conn.timeout = timeout
            if conn.sock is not None:
                conn.sock.settimeout(timeout)
            return conn, True
        return self.fresh(up, timeout), False

    @staticmethod
    def fresh(up, timeout: float) -> http.client.HTTPConnection:
        cls = http.client.HTTPSConnection if up.scheme == "https" else http.client.HTTPConnection
        return cls(up.hostname, up.port, timeout=timeout)

    def put(self, up, conn: http.client.HTTPConnection) -> None:
        k = self.key(up)
        with self.lock:
            lst = self.idle.setdefault(k, [])
            if len(lst) < self.max_idle:
                lst.append((conn, self.clock()))
                return
        conn.close()

    def close(self) -> None:
        with self.lock:
            conns = [c for lst in self.idle.values() for c, _ in lst]
            self.idle.clear()
        for c in conns:
            c.close()


class Pacer:
    """Gateway-wide pacing of chosen routes: at most ``rpm`` requests may start in any rolling 60 s.
    A request over budget waits for the oldest start to age out instead of being refused, so a burst from several runs
    is spread out rather than hitting a single-account upstream pool (which answers 502 overloaded and then 429 during
    its cooldown). ``rpm`` 0 = off. A request that would wait longer than ``max_wait`` gets None (the caller says 429)."""

    def __init__(self, rpm: int, max_wait: float = 300.0, clock=time.monotonic, sleep=time.sleep):
        self.rpm, self.max_wait, self.clock, self.sleep = rpm, max_wait, clock, sleep
        self.starts: list[float] = []
        self.lock = threading.Lock()

    def acquire(self) -> float | None:
        """Block until this request may start; return seconds waited, or None when over ``max_wait``."""
        if self.rpm <= 0:
            return 0.0
        t0 = self.clock()
        while True:
            with self.lock:
                now = self.clock()
                self.starts = [t for t in self.starts if now - t < 60.0]
                if len(self.starts) < self.rpm:
                    self.starts.append(now)
                    return now - t0
                wait = 60.0 - (now - self.starts[0]) + 0.01
            if now - t0 + wait > self.max_wait:
                return None
            self.sleep(min(wait, 5.0))


def emit(**kw) -> None:
    """One JSON audit/event line on stdout (the host log collector ships it to Loki)."""
    print(json.dumps(kw), flush=True)


class Gateway:
    """Run keys + admin Unix socket + HTTP gateway. Subclass and implement the hooks marked ADAPTER.

    ``default_provider``: the ``provider`` field of audit lines for a run whose REGISTER did not set one (core: empty;
    an adapter may name its default client).

    ``limits_module``: the module whose BODY_PIECE / BODY_BUFFER_MAX / BODY_DRAIN_MAX the handler reads at request time
    (default this module; an adapter module re-exporting them may be patched by its tests).
    """

    default_provider = ""
    # what refusals and the Basic realm are signed with (the adapter sets its own)
    name = "sandbox-gateway"
    # per-reason Git refusal texts that name the adapter's own tools (e.g. how pull requests are opened there)
    git_refusal_text: dict = {}

    limits_module = sys.modules[__name__]

    def __init__(self, upstreams: dict[str, str], listen_addr: tuple[str, int] = ("0.0.0.0", 18890),
                 admin_sock: str = "/tmp/sandbox-gateway-admin.sock"):
        self.upstreams = {k: v.rstrip("/") for k, v in upstreams.items() if v}
        self.listen_addr = listen_addr
        self.admin_sock = admin_sock
        self.runs: dict[str, dict] = {}
        self.lock = threading.Lock()
        self.public_mcp = public_mcp.load_upstreams()
        self.pmcp_pool = UpstreamPool()
        self.repos = repo_proxy.load_upstreams()
        self._http: socketserver.ThreadingTCPServer | None = None
        self._admin: socketserver.UnixStreamServer | None = None

    def limit(self, name: str) -> int:
        return int(getattr(self.limits_module, name, globals()[name]))

    # ------------------------------------------------------------------------------------------ ADAPTER hooks --
    def verify_identity(self, credential: str, claimed_extra: str = "") -> tuple[tuple[str, str, float] | None, str]:
        """ADAPTER: (owner, run_id, expires_at) for a REGISTER credential, or (None, why)."""
        return None, "no identity verifier"

    def new_run(self, run_key: str, credential: str, owner: str, run_id: str, exp: float) -> dict:
        """ADAPTER may extend: the record kept for a registered run key. ``agent`` is the owner id used in audit."""
        return {"agent": owner, "task_id": run_id, "exp": exp, "creds": {}}

    def on_revoked(self, run: dict, last_key_of_run: bool) -> None:
        """ADAPTER: called after REVOKE removed a key (``last_key_of_run``: no ALIAS of the same run is left)."""

    def same_run(self, a: dict, b: dict) -> bool:
        return a.get("task_id") == b.get("task_id") and a.get("agent") == b.get("agent")

    def cred_kinds(self) -> set[str]:
        """ADAPTER: credential kinds a CREDS line may carry."""
        return set()

    def admin_extra(self, parts: list[str], line: str):
        """ADAPTER: other admin commands; return reply bytes, or None for 'not mine'."""
        return None

    def audit_fields(self, run: dict | None) -> dict:
        """Who/which run, in every proxy_req / proxy_deny line. ADAPTER may rename or add."""
        run = run or {}
        return {"agent": run.get("agent", ""), "card": run.get("card_ref", ""), "task": run.get("task_id", ""),
                "provider": run.get("provider", "") if run else ""}

    def dispatch(self, h, run: dict, raw_path: str, t0: float) -> None:
        """ADAPTER: route one authenticated request (h = the request handler; use its helpers)."""
        h._deny(404, "unknown_route")

    def secret(self, run: dict, kind: str) -> str | None:
        """ADAPTER: the upstream credential of ``kind`` for this run. Default: what CREDS stored for it."""
        return (run.get("creds") or {}).get(kind) or None

    # ------------------------------------------------------------------------------------------ run keys --------
    def register_run(self, run_key: str, credential: str, claimed_owner: str = "", claimed_extra: str = "") -> tuple[bool, str]:
        if not run_key or len(run_key) < 16:
            return False, "bad_run_key"
        res, why = self.verify_identity(credential, claimed_extra)
        if not res:
            return False, why
        owner, run_id, exp = res
        if claimed_owner and claimed_owner != owner:
            return False, "agent_mismatch"
        with self.lock:
            self.runs[run_key] = self.new_run(run_key, credential, owner, run_id, exp)
        return True, f"{owner} {run_id}"

    def revoke_run(self, run_key: str) -> None:
        with self.lock:
            run = self.runs.pop(run_key, None)
            if run is not None:
                run.get("creds", {}).clear()  # shared with an ALIAS of the same run: both lose them at once
            still = run is not None and any(self.same_run(r, run) for r in self.runs.values())
        if run is not None:
            self.on_revoked(run, not still)

    def alias_run(self, new_key: str, existing: str) -> bool:
        with self.lock:
            src = self.runs.get(existing)
            if src and len(new_key) >= 16:
                self.runs[new_key] = dict(src)
        return bool(src)

    def set_creds(self, run_key: str, creds: dict) -> bool:
        """Per-run upstream credentials (values only in memory, cleared on REVOKE)."""
        kinds = self.cred_kinds()
        with self.lock:
            run = self.runs.get(run_key)
            if run is None:
                return False
            run.setdefault("creds", {}).update({k: str(v) for k, v in creds.items()
                                                if k in kinds and isinstance(v, str) and v})
            return True

    def known_owners(self) -> set[str]:
        with self.lock:
            return {r["agent"] for r in self.runs.values()}

    def lookup(self, run_key: str) -> dict | None:
        with self.lock:
            run = self.runs.get(run_key)
        if not run or run["exp"] <= time.time():
            return None
        return run

    # ------------------------------------------------------------------------------------------ admin socket ----
    def _make_admin_handler(self):
        gw = self

        class AdminHandler(socketserver.StreamRequestHandler):
            def handle(self):
                # An exception here (e.g. the identity store unreachable) used to close the socket without a
                # reply, and the caller printed `REGISTER refused:` with nothing after the colon.
                try:
                    self._handle()
                except Exception as exc:  # noqa: BLE001
                    why = gw.one_line(f"{type(exc).__name__}: {exc}")
                    emit(ev="admin_error", err=why)
                    try:
                        self.wfile.write(f"ERR {why}\n".encode())
                    except OSError:
                        pass

            def _handle(self):
                line = self.rfile.readline(8192).decode("utf-8", "replace").strip()
                parts = line.split()
                if len(parts) >= 3 and parts[0] == "REGISTER":
                    claimed = "" if (len(parts) < 4 or parts[3] == "-") else parts[3]
                    extra = parts[4] if len(parts) >= 5 else ""
                    ok, msg = gw.register_run(parts[1], parts[2], claimed, extra)
                    self.wfile.write((f"OK {msg}\n" if ok else f"ERR {msg}\n").encode())
                elif len(parts) == 2 and parts[0] == "REVOKE":
                    gw.revoke_run(parts[1])
                    self.wfile.write(b"OK\n")
                elif len(parts) == 3 and parts[0] == "ALIAS":
                    # ALIAS <new_key> <existing_run_key>: a second key for the same verified run. Revoked independently.
                    self.wfile.write(b"OK\n" if gw.alias_run(parts[1], parts[2]) else b"ERR unknown_run\n")
                elif len(parts) >= 3 and parts[0] == "CREDS":
                    try:
                        creds = json.loads(line.split(" ", 2)[2])
                    except Exception:
                        creds = None
                    ok = isinstance(creds, dict) and gw.set_creds(parts[1], creds)
                    self.wfile.write(b"OK\n" if ok else b"ERR unknown_run\n")
                    if ok:
                        emit(ev="proxy_creds", agent=gw.runs.get(parts[1], {}).get("agent"),
                             kinds=sorted(k for k, v in creds.items() if v))
                else:
                    reply = gw.admin_extra(parts, line)
                    self.wfile.write(reply if reply is not None else b"ERR bad_request\n")

        return AdminHandler

    @staticmethod
    def one_line(text: str, limit: int = 300) -> str:
        return " ".join(str(text).split())[:limit]

    # ------------------------------------------------------------------------------------------ HTTP ------------
    def _make_http_handler(self):
        gw = self

        class GatewayHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            # ---- replies and audit
            def _send(self, code: int, body: bytes, ctype: str = "application/json", extra: dict | None = None):
                # Answering before the body was read (refusals): consume it first so the reply can say truthfully
                # whether the connection stays usable.
                self._finish_request()
                self.send_response(code)
                for k, v in (extra or {}).items():
                    self.send_header(k, v)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                if self.close_connection:
                    self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)

            def _deny(self, code: int, reason: str):
                self._send(code, json.dumps({"error": reason}).encode())
                # who was refused (verified run only; an unknown run key stays anonymous), route kind and
                # path without the query string (a ?key= run key must never reach the log), request bytes read so far.
                path = self.path.split("?")[0]
                emit(ev="proxy_deny", status=code, reason=reason, path=path[:200],
                     kind=path.lstrip("/").split("/", 1)[0][:16], m=self.command,
                     **gw.audit_fields(getattr(self, "_audit_run", None)), bytes_in=getattr(self, "_bytes_in", 0))

            def _deny_logged(self, code: int, reason: str, kind: str):
                """A refusal whose reply was already sent (budget 402): just the audit line, with an explicit kind."""
                emit(ev="proxy_deny", status=code, reason=reason, path=self.path.split("?")[0][:200], kind=kind,
                     m=self.command, **gw.audit_fields(getattr(self, "_audit_run", None)), bytes_in=self._bytes_in)

            def _send_git_refusal(self, why: str):
                """403 for a refused push when the client did not ask for report-status (git itself only prints
                "HTTP 403" then; the body is for other clients and the log)."""
                text = git_policy.refusal_text(why, gw.git_refusal_text)
                self._send(403, f"{gw.name}: push refused ({why}): {text}\n".encode(), ctype="text/plain; charset=utf-8")
                self._log_git_refusal(why, 403)

            def _log_git_refusal(self, why: str, status: int = 200):
                emit(ev="proxy_deny", status=status, reason=f"git_{why}", path=self.path.split("?")[0][:200], kind="git",
                     m=self.command, **gw.audit_fields(getattr(self, "_audit_run", None)),
                     bytes_in=getattr(self, "_bytes_in", 0))

            # ---- run key
            def _extract_run_key(self) -> str:
                auth = self.headers.get("Authorization", "")
                if auth.startswith("Bearer "):
                    return auth[7:].strip()
                if auth.startswith("Basic "):
                    # git over HTTP: the run key travels as the Basic password (user part ignored).
                    try:
                        return base64.b64decode(auth[6:].strip()).decode("utf-8", "replace").split(":", 1)[1].strip()
                    except Exception:
                        return ""
                xkey = self.headers.get("x-api-key", "") or self.headers.get("x-goog-api-key", "")
                if xkey:
                    return xkey.strip()
                # Gemini-native clients (Antigravity) may put the key in the query string instead.
                q = urllib.parse.urlsplit(self.path).query
                if q:
                    for k, v in urllib.parse.parse_qsl(q, keep_blank_values=True):
                        if k == "key" and v:
                            return v.strip()
                return ""

            def _path_without_key(self) -> str:
                """The request path minus a ?key=<run key> parameter (never forwarded upstream)."""
                parts = urllib.parse.urlsplit(self.path)
                if not parts.query:
                    return self.path
                q = [(k, v) for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True) if k != "key"]
                return urllib.parse.urlunsplit(("", "", parts.path, urllib.parse.urlencode(q), ""))

            # ---- request framing on keep-alive connections
            # One handler object serves every request of a connection; whatever part of a request body is left unread
            # becomes the start of the "next request". After every request the connection is either positioned exactly
            # at the next request or closed: _body_state is "none" (no body), "unread", "partial" (reading started, not
            # finished) or "done"; _finish_request drains an unread body (bounded) and closes otherwise.

            def _body_pieces(self):
                """Yield the request body in pieces of at most BODY_PIECE bytes (Content-Length or chunked), never
                holding more than one piece: a sandbox pushing a large git pack must not grow the gateway."""
                if self._body_state != "unread":
                    raise RuntimeError(f"request body already {self._body_state}")
                self._body_state = "partial"
                piece_max = gw.limit("BODY_PIECE")
                if self._chunked():
                    while True:
                        line = self.rfile.readline(1024)
                        try:
                            sz = int(line.strip().split(b";")[0], 16)
                        except ValueError:
                            raise ValueError("bad chunk size") from None
                        if sz < 0:
                            raise ValueError("bad chunk size")
                        if sz == 0:
                            while True:
                                t = self.rfile.readline(1024)
                                if t in (b"\r\n", b"\n"):
                                    break  # end of trailers
                                if not t:
                                    raise ConnectionError("client closed in trailers")
                            self._body_state = "done"
                            return
                        while sz > 0:
                            piece = self.rfile.read(min(piece_max, sz))
                            if not piece:
                                raise ConnectionError("client closed mid-chunk")
                            sz -= len(piece)
                            self._bytes_in += len(piece)
                            yield piece
                        if self.rfile.readline(1024) not in (b"\r\n", b"\n"):
                            raise ValueError("chunk not followed by CRLF")
                left = self._content_length()
                while left > 0:
                    piece = self.rfile.read(min(piece_max, left))
                    if not piece:
                        raise ConnectionError("client closed mid-body")
                    left -= len(piece)
                    self._bytes_in += len(piece)
                    yield piece
                self._body_state = "done"

            def _chunked(self) -> bool:
                return "chunked" in self.headers.get("Transfer-Encoding", "").lower()

            def _content_length(self) -> int:
                raw = self.headers.get_all("Content-Length") or []
                if len(set(v.strip() for v in raw)) > 1:
                    raise ValueError("conflicting Content-Length")
                n = int(raw[0]) if raw else 0
                if n < 0:
                    raise ValueError("negative Content-Length")
                return n

            def _has_body(self) -> bool:
                return self._chunked() or self.headers.get("Content-Length") is not None

            def _framing_ok(self) -> bool:
                """Bodies are delimited by chunked or Content-Length only; anything else cannot be skipped safely."""
                te = self.headers.get("Transfer-Encoding")
                if te is not None and te.lower().replace(" ", "").split(",")[-1] != "chunked":
                    return False
                if not self._chunked() and self.headers.get("Content-Length") is not None:
                    try:
                        self._content_length()
                    except ValueError:
                        return False
                return True

            def _finish_request(self) -> None:
                """Leave the connection at the start of the next request, or close it."""
                if self._body_state == "unread":
                    try:
                        n, cap = 0, gw.limit("BODY_DRAIN_MAX")
                        for piece in self._body_pieces():
                            n += len(piece)
                            if n > cap:
                                break
                    except Exception:  # noqa: BLE001
                        pass
                if self._body_state not in ("none", "done"):
                    self.close_connection = True

            def _read_body(self, limit: int | None = None) -> bytes | None:
                """Whole body for small JSON endpoints and policy checks; None if absent, ValueError over ``limit``."""
                if not self._has_body():
                    return None
                limit = gw.limit("BODY_BUFFER_MAX") if limit is None else limit
                buf = bytearray()
                for piece in self._body_pieces():
                    buf += piece
                    if len(buf) > limit:
                        raise ValueError("request body too large")
                return bytes(buf)

            def _send_upstream(self, conn, target_path: str, hdr: dict, pieces=None) -> None:
                """Send the request upstream. Bodies up to BODY_BUFFER_MAX keep the old shape (one buffer +
                Content-Length); anything larger is relayed piece by piece as chunked, so memory stays flat.
                ``pieces`` replaces the request body when the gateway already looked at its start (search policy,
                git push commands)."""
                if pieces is None:
                    if not self._has_body():
                        conn.request(self.command, target_path, body=None, headers=hdr)
                        return
                    pieces = self._body_pieces()
                pieces = iter(pieces)
                head = bytearray()
                cap = gw.limit("BODY_BUFFER_MAX")
                for piece in pieces:
                    head += piece
                    if len(head) > cap:
                        break
                else:
                    conn.request(self.command, target_path, body=bytes(head), headers={**hdr, "Content-Length": str(len(head))})
                    return
                names = {k.lower() for k in hdr}
                conn.putrequest(self.command, target_path, skip_host="host" in names,
                                skip_accept_encoding="accept-encoding" in names)
                for k, v in {**hdr, "Transfer-Encoding": "chunked"}.items():
                    conn.putheader(k, v)
                conn.endheaders()
                conn.send(b"%x\r\n%s\r\n" % (len(head), bytes(head)))
                del head
                for piece in pieces:
                    conn.send(b"%x\r\n%s\r\n" % (len(piece), piece))
                conn.send(b"0\r\n\r\n")

            # ---- policy helpers the adapter calls
            def search_guard(self, rest: str, models: list[str]):
                """/ws/: returns the body pieces to forward, or None after refusing."""
                if self.command != "POST" or rest.split("?", 1)[0] != "/v1/responses":
                    self._deny(403, "ws_path")
                    return None
                try:
                    raw = self._read_body() or b""
                    why = search_reason(json.loads(raw.decode("utf-8") or "null"), models)
                except ValueError:
                    why = "bad_json"
                if why:
                    self._deny(403, why)
                    return None
                return [raw]

            def git_guard(self, rest: str, who: str, run: dict):
                """/git/ boundary (git_policy): returns (ok, pieces). ok False = already answered (refused)."""
                if not git_policy.enabled():
                    return True, None
                pieces = None
                body_json = None
                if not git_policy.is_push(self.command, rest) and self.command not in ("GET", "HEAD") and self._has_body():
                    try:
                        raw = self._read_body() or b""
                    except ValueError:
                        self._deny(413, "body_too_large")
                        return False, None
                    try:
                        body_json = json.loads(raw.decode("utf-8") or "null")
                    except ValueError:
                        body_json = None
                    pieces = [raw]
                why = git_policy.request_reason(self.command, rest, body_json)
                if why:
                    self._deny(403, f"git_{why}")
                    return False, None
                if not git_policy.is_push(self.command, rest):
                    return True, pieces
                # Read the ref-update commands (first pkt-lines) before anything reaches the forge. A refusal leaves the
                # pack unread: _finish_request closes the connection (body state "partial").
                it = self._body_pieces() if self._has_body() else iter(())
                head = b""
                cap = gw.limit("BODY_BUFFER_MAX")
                try:
                    for piece in it:
                        head += piece
                        cmds, _ = git_policy.parse_receive_commands(head)
                        if cmds is not None or len(head) > cap:
                            break
                    cmds, _ = git_policy.parse_receive_commands(head)
                except ValueError:
                    self._deny(403, "git_push_parse")
                    return False, None
                why = git_policy.push_reason(cmds) if cmds is not None else "push_parse"
                if why == "empty_push" and head == b"0000":
                    # git's probe before a large (chunked) push: a bare flush that updates nothing. The forge answers
                    # it; refusing it makes every push over http.postBuffer fail.
                    why = None
                if why:
                    emit(ev="git_push_deny", agent=who, card=run.get("card_ref", ""), reason=why,
                         refs=[c[2] for c in (cmds or [])][:10])
                    # Read the rest of the pack (bounded) before answering: git is still uploading, and a reply + close
                    # mid-upload shows only "remote end hung up unexpectedly" (and a misleading "Everything
                    # up-to-date") instead of the 403 and its reason.
                    n, drain = len(head), gw.limit("BODY_DRAIN_MAX")
                    try:
                        for piece in it:
                            n += len(piece)
                            if n > drain:
                                break
                    except Exception:  # noqa: BLE001
                        pass
                    report = git_policy.refusal_report(head, cmds, why, gw.name, gw.git_refusal_text)
                    if report is not None:
                        # 200 + report-status: git prints "! [remote rejected] <ref> (<reason>)"
                        self._send(200, report, ctype="application/x-git-receive-pack-result")
                        self._log_git_refusal(why)
                    else:
                        self._send_git_refusal(why)
                    return False, None
                return True, chain_pieces(head, it)

            def inbound_headers(self) -> dict:
                """The caller's headers minus hop-by-hop and every inbound credential."""
                return {k: v for k, v in self.headers.items() if k.lower() not in HOP}

            # ---- forwarding
            def relay(self, kind: str, run: dict, upstream_base: str, rest: str, hdr: dict, t0: float, pieces=None,
                      meter=None, on_tokens=None, audit_extra: dict | None = None) -> None:
                """Forward to ``upstream_base + rest`` and stream the answer back, then one proxy_req line.
                ``meter`` (optional): object with feed(chunk) / finish() -> tokens; ``on_tokens(tokens)`` is called
                before the client sees the end of the response."""
                up = urllib.parse.urlsplit(upstream_base)
                conn_cls = http.client.HTTPSConnection if up.scheme == "https" else http.client.HTTPConnection
                conn = conn_cls(up.hostname, up.port, timeout=900)
                status, bytes_out, tokens = 502, 0, None
                if kind == "git":
                    # gitlab dialect: <project>/info/refs -> <project>.git/info/refs (the forge would 301 to an
                    # absolute URL the sandbox cannot reach); unchanged otherwise (git_policy.upstream_path)
                    rest = git_policy.upstream_path(rest)
                try:
                    target_path = up.path.rstrip("/") + rest
                    self._send_upstream(conn, target_path, {**hdr, "Host": up.netloc}, pieces)
                    resp = conn.getresponse()
                    status = resp.status
                    self._resp_started = True
                    self.send_response(resp.status)
                    for k, v in resp.getheaders():
                        if k.lower() not in HOP and k.lower() != "content-length":
                            self.send_header(k, v)
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    m = meter(resp) if callable(meter) else None
                    while True:
                        chunk = resp.read1(65536) if hasattr(resp, "read1") else resp.read(65536)
                        if not chunk:
                            break
                        self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
                        self.wfile.flush()
                        bytes_out += len(chunk)
                        if m is not None:
                            m.feed(chunk)
                    if m is not None:
                        tokens = m.finish()
                        if on_tokens:
                            on_tokens(tokens)
                        m = None
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()
                except Exception as exc:
                    # The request body may be half-relayed and/or the response half-written: this connection cannot
                    # carry another request.
                    self.close_connection = True
                    if not self._resp_started:
                        try:
                            self._send(502, json.dumps({"error": type(exc).__name__}).encode())
                        except Exception:
                            pass
                    m = locals().get("m")
                    if m is not None:
                        tokens = m.finish()
                        if on_tokens:
                            on_tokens(tokens)
                finally:
                    conn.close()
                    a = gw.audit_fields(run)
                    # + run, upstream host (no path/query), request/response body bytes. Never headers/bodies.
                    emit(ev="proxy_req", m=self.command, kind=kind, agent=a.get("agent", ""),
                         provider=run.get("provider", gw.default_provider), card=a.get("card", ""), task=a.get("task", ""),
                         up=up.netloc, status=status, ms=int((time.monotonic() - t0) * 1000),
                         bytes_in=self._bytes_in, bytes_out=bytes_out, **(audit_extra or {}),
                         **({"tokens": tokens} if meter is not None else {}))

            def public_mcp(self, run: dict, rest: str, t0: float):
                """/pmcp/<name>/... -> the allowlisted public MCP upstream. No credential goes upstream;
                the run must have declared <name> (``run["pmcp"]``); deny_tools are refused."""
                name, tail = public_mcp.split_route(rest)
                cfg = gw.public_mcp.get(name)
                if not cfg:
                    return self._deny(403, "pmcp_not_allowed")
                if name not in (run.get("pmcp") or []):
                    return self._deny(403, "pmcp_not_configured")
                if self.command not in ("GET", "POST", "DELETE"):
                    return self._deny(405, "method")
                try:
                    body = self._read_body() if self._has_body() else None
                except ValueError:
                    self.close_connection = True
                    return self._deny(413, "body_too_large")
                tools = public_mcp.called_tools(body or b"")
                methods = public_mcp.rpc_methods(body or b"")
                if [t for t in tools if t in cfg["deny_tools"]]:
                    return self._deny(403, "pmcp_tool_denied")
                up = urllib.parse.urlsplit(cfg["url"])
                hdr = {k: v for k, v in self.headers.items() if k.lower() not in HOP and k.lower() != "cookie"}
                hdr["Host"] = up.netloc
                conn, reused = gw.pmcp_pool.get(up, timeout=300)
                status, bytes_out, pooled, retried = 502, 0, False, False
                try:
                    target = public_mcp.target_path(up.path, tail)
                    if body is not None:
                        hdr["Content-Length"] = str(len(body))
                    try:
                        conn.request(self.command, target, body=body, headers=hdr)
                        resp = conn.getresponse()
                    except (http.client.RemoteDisconnected, BrokenPipeError, ConnectionResetError):
                        # An idle pooled connection the upstream already closed fails before any response: the
                        # request never reached the server, so it is sent once more on a fresh connection.
                        if not reused:
                            raise
                        conn.close()
                        conn = gw.pmcp_pool.fresh(up, timeout=300)
                        retried = True
                        conn.request(self.command, target, body=body, headers=hdr)
                        resp = conn.getresponse()
                    status = resp.status
                    self._resp_started = True
                    self.send_response(resp.status)
                    for k, v in resp.getheaders():
                        if k.lower() not in HOP and k.lower() not in ("content-length", "set-cookie"):
                            self.send_header(k, v)
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    while True:
                        chunk = resp.read1(65536) if hasattr(resp, "read1") else resp.read(65536)
                        if not chunk:
                            break
                        self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
                        self.wfile.flush()
                        bytes_out += len(chunk)
                    # Reused only when the response was read to its end (some Python versions mark it finished
                    # only on a read() that sees the end) and the upstream did not ask to close.
                    resp.read()
                    if resp.isclosed() and not resp.will_close:
                        # back in the pool before the client sees the end, so its next request can take it
                        gw.pmcp_pool.put(up, conn)
                        pooled = True
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()
                except Exception as exc:
                    self.close_connection = True
                    if not self._resp_started:
                        try:
                            self._send(502, json.dumps({"error": type(exc).__name__}).encode())
                        except Exception:
                            pass
                finally:
                    if not pooled:
                        conn.close()
                    a = gw.audit_fields(run)
                    emit(ev="proxy_req", m=self.command, kind="pmcp", mcp=name, rpc=methods, tool=tools,
                         agent=a.get("agent", ""), provider=run.get("provider", gw.default_provider), card=a.get("card", ""),
                         task=a.get("task", ""), up=up.netloc, status=status, ms=int((time.monotonic() - t0) * 1000),
                         bytes_in=self._bytes_in, bytes_out=bytes_out, reused=reused and not retried)

            def repo(self, run: dict, rest: str, t0: float):
                """/repo/<name>/<path> -> the configured private registry, read-only, with the gateway's own account. Writes are refused before anything reaches the registry."""
                name, tail = repo_proxy.split_route(rest)
                cfg = gw.repos.get(name)
                if not cfg:
                    return self._deny(404, "repo_unknown")
                if not repo_proxy.owner_allowed(cfg, run.get("agent", "")):
                    return self._deny(403, "repo_not_allowed")
                if self.command not in repo_proxy.READ_METHODS:
                    return self._deny(405, "repo_read_only")
                if not repo_proxy.in_prefixes(cfg, tail):
                    # not this registry's artifacts: answer like the registry would, no upstream call, no audit line
                    return self._send(404, b'{"error":"repo_not_here"}')
                if not cfg["auth"]:
                    return self._deny(503, "repo_no_credential")
                hdr = {k: v for k, v in self.inbound_headers().items() if k.lower() != "cookie"}
                hdr["Authorization"] = cfg["auth"]
                up = urllib.parse.urlsplit(cfg["url"])
                target = up.path.rstrip("/") + tail
                doc = cfg["type"] == "npm" and self.command == "GET" and repo_proxy.is_npm_document(tail)
                if self.command == "GET" and not doc:
                    return self.relay("repo", run, cfg["url"], tail, hdr, t0, audit_extra={"repo": name})
                # HEAD (headers only), or an npm package document: buffered so the registry's own tarball URLs can
                # point back at this route
                hdr.pop("Accept-Encoding", None)
                hdr.pop("accept-encoding", None)
                conn_cls = http.client.HTTPSConnection if up.scheme == "https" else http.client.HTTPConnection
                conn = conn_cls(up.hostname, up.port, timeout=300)
                status, out = 502, b""
                try:
                    conn.request(self.command, target, headers={**hdr, "Host": up.netloc})
                    resp = conn.getresponse()
                    status = resp.status
                    if self.command == "HEAD":
                        # headers only (a chunked terminator after a HEAD reply would break the keep-alive stream)
                        resp.read()
                        self._finish_request()
                        self.send_response(status)
                        for k, v in resp.getheaders():
                            if k.lower() not in HOP or k.lower() == "content-length":
                                self.send_header(k, v)
                        self.end_headers()
                        return
                    body = resp.read(repo_proxy.DOC_MAX + 1)
                    if len(body) > repo_proxy.DOC_MAX:
                        status = 502
                        return self._deny(502, "repo_document_too_large")
                    ctype = resp.getheader("Content-Type", "application/json")
                    host = self.headers.get("Host", "")
                    out = repo_proxy.rewrite_document(body, cfg, f"http://{host}/repo/{name}") if host else body
                    self._send(status, out, ctype=ctype)
                except Exception as exc:
                    self.close_connection = True
                    try:
                        self._send(502, json.dumps({"error": type(exc).__name__}).encode())
                    except Exception:
                        pass
                finally:
                    conn.close()
                    a = gw.audit_fields(run)
                    emit(ev="proxy_req", m=self.command, kind="repo", repo=name, agent=a.get("agent", ""),
                         provider=run.get("provider", gw.default_provider), card=a.get("card", ""), task=a.get("task", ""),
                         up=up.netloc, status=status, ms=int((time.monotonic() - t0) * 1000),
                         bytes_in=self._bytes_in, bytes_out=len(out))

            # ---- entry
            def _route(self):
                # one handler object serves every request of a keep-alive connection: reset per request
                self._body_state = "unread" if self._has_body() else "none"
                self._resp_started = False
                self._bytes_in = 0
                self._audit_run = None
                if not self._framing_ok():
                    self._body_state = "partial"  # cannot find the end of this body: answer and close
                    self.close_connection = True
                    return self._send(400, b'{"error":"bad_request_framing"}')
                if self._chunked() and self.headers.get("Content-Length") is not None:
                    self.close_connection = True  # both framings sent (RFC 9112 6.3): read as chunked, never reuse
                try:
                    self._route_inner()
                except Exception:
                    self.close_connection = True
                    raise
                finally:
                    self._finish_request()

            def _route_inner(self):
                t0 = time.monotonic()
                if self.path == "/healthz":
                    return self._send(200, b'{"ok":true}')
                run = gw.lookup(self._extract_run_key())
                if run is None:
                    # git and Maven send their password only after a Basic challenge
                    if self.path.startswith(("/git/", "/repo/")) and not self.headers.get("Authorization"):
                        return self._send(401, b'{"error":"auth_required"}',
                                          extra={"WWW-Authenticate": f'Basic realm="{gw.name}"'})
                    return self._deny(401, "unknown_or_revoked_run")
                self._audit_run = run
                if ".." in self.path or "//" in self.path:
                    return self._deny(404, "bad_path")
                return gw.dispatch(self, run, self.path, t0)

            do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = _route

        return GatewayHandler

    # ------------------------------------------------------------------------------------------ lifecycle -------
    def start(self) -> tuple[str, int]:
        if os.path.exists(self.admin_sock):
            os.unlink(self.admin_sock)
        os.makedirs(os.path.dirname(self.admin_sock) or ".", exist_ok=True)
        old_umask = os.umask(0o177)
        try:
            self._admin = socketserver.ThreadingUnixStreamServer(self.admin_sock, self._make_admin_handler())
        finally:
            os.umask(old_umask)
        os.chmod(self.admin_sock, 0o600)

        class _ThreadedHTTP(socketserver.ThreadingMixIn, http.server.HTTPServer):
            daemon_threads = True
            allow_reuse_address = True

        self._http = _ThreadedHTTP(self.listen_addr, self._make_http_handler())
        threading.Thread(target=self._admin.serve_forever, daemon=True).start()
        threading.Thread(target=self._http.serve_forever, daemon=True).start()
        return self._http.server_address

    def stop(self) -> None:
        self.pmcp_pool.close()
        if self._http:
            self._http.shutdown()
            self._http.server_close()
        if self._admin:
            self._admin.shutdown()
            self._admin.server_close()
        if os.path.exists(self.admin_sock):
            try:
                os.unlink(self.admin_sock)
            except OSError:
                pass


def admin_cmd(sock_path: str, line: str, timeout: float = 15.0) -> str:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        s.connect(sock_path)
        s.sendall((line.strip() + "\n").encode())
        return s.recv(4096).decode("utf-8", "replace").strip()


__all__ = ["BODY_BUFFER_MAX", "BODY_DRAIN_MAX", "BODY_PIECE", "Gateway", "HOP", "Pacer", "admin_cmd", "chain_pieces",
           "emit", "search_reason"]
