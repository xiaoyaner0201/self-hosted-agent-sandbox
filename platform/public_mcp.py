"""Public (credential-free) MCP servers through the sandbox gateway: the gateway side.

Sandboxes have no internet (NetworkPolicy: gateway + dependency cache only). A public documentation MCP such as
LangChain's (https://docs.langchain.com/mcp) is reached through one more gateway route instead of opening egress:

    /pmcp/<name>/...   ->  the upstream URL configured for <name> in PUBLIC_MCP_UPSTREAMS

  * only names in the allowlist (PUBLIC_MCP_UPSTREAMS) have an upstream; anything else is 403 pmcp_not_allowed;
  * a run may only use the names it declared at registration (the adapter stores them on the run as ``pmcp``);
    anything else is 403 pmcp_not_configured even with the URL;
  * no credential is ever attached upstream (the caller's run key is stripped like on every route);
  * per-server ``deny_tools``: JSON-RPC ``tools/call`` of a listed tool is refused;
  * every request is a proxy_req audit line with the server and (for tools/call) the tool name, never bodies.

Where a run's declared names come from is the adapter's business (e.g. from the
run's MCP configuration, rewritten by the launcher).
"""
from __future__ import annotations

import json
import os
import re
import urllib.parse

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,62}$")


def load_upstreams(raw: str | None = None) -> dict[str, dict]:
    """PUBLIC_MCP_UPSTREAMS='{"langchain-docs": {"url": "https://docs.langchain.com/mcp", "deny_tools": [...]}}'
    (a bare string value is the URL). Invalid names or non-http(s) URLs are dropped."""
    raw = os.environ.get("PUBLIC_MCP_UPSTREAMS", "") if raw is None else raw
    try:
        table = json.loads(raw or "{}")
    except ValueError:
        return {}
    out: dict[str, dict] = {}
    if not isinstance(table, dict):
        return out
    for name, v in table.items():
        cfg = {"url": v} if isinstance(v, str) else (v if isinstance(v, dict) else {})
        url = str(cfg.get("url", ""))
        if not NAME_RE.match(str(name)) or urllib.parse.urlsplit(url).scheme not in ("http", "https"):
            continue
        out[str(name)] = {"url": url.rstrip("/"), "deny_tools": {str(t) for t in cfg.get("deny_tools", []) or []}}
    return out


def split_route(rest: str) -> tuple[str, str]:
    """'/langchain-docs/x?y' -> ('langchain-docs', '/x?y'); '/langchain-docs' -> ('langchain-docs', '')."""
    path, sep, query = rest.partition("?")
    name, _, tail = path.lstrip("/").partition("/")
    tail = "/" + tail if tail else ""
    return name, tail + (sep + query if sep else "")


def target_path(upstream_path: str, tail: str) -> str:
    """The upstream path for a request tail. An empty tail or '/' maps to the upstream URL exactly: LangChain answers
    /mcp/ with a 308 to /mcp, which MCP clients do not follow for POST."""
    base = upstream_path.rstrip("/") or "/"
    path, sep, query = tail.partition("?")
    if path in ("", "/"):
        return base + (sep + query if sep else "")
    return base.rstrip("/") + path + (sep + query if sep else "")


def called_tools(body: bytes) -> list[str]:
    """Tool names of JSON-RPC tools/call requests in a request body (single or batch). Unparseable -> []."""
    try:
        doc = json.loads(body.decode("utf-8", "replace") or "null")
    except ValueError:
        return []
    out = []
    for m in (doc if isinstance(doc, list) else [doc]):
        if isinstance(m, dict) and m.get("method") == "tools/call":
            name = (m.get("params") or {}).get("name") if isinstance(m.get("params"), dict) else None
            out.append(str(name) if name is not None else "")
    return out


def rpc_methods(body: bytes) -> list[str]:
    try:
        doc = json.loads(body.decode("utf-8", "replace") or "null")
    except ValueError:
        return []
    return [str(m.get("method", "")) for m in (doc if isinstance(doc, list) else [doc]) if isinstance(m, dict)][:8]
