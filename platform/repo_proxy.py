"""Private package registries through the sandbox gateway, read-only.

Sandboxes reach only the gateway and the public dependency cache. A build whose parent POM or npm scope lives in a
private registry that needs an account is served by one more gateway route:

    /repo/<name>/<path>   ->  the upstream registry configured for <name> in SANDBOX_REPO_UPSTREAMS

  * read-only: GET and HEAD only; PUT / POST / DELETE / PATCH (``mvn deploy``, ``npm publish``, unpublish) are refused
    with 405 ``repo_read_only`` before anything reaches the registry;
  * the upstream account lives only on the gateway side: a credentials file (0400, mounted read-only into the gateway
    container) named per registry in the config. The sandbox only ever has its run key; inbound credentials are
    stripped like on every route;
  * per-owner allowlist (``owners``: owner ids or ``*``);
  * optional path prefixes (``prefixes``: e.g. ``["com/example/"]`` for Maven, ``["@example/"]`` for npm): anything
    else is answered 404 by the gateway itself, without an upstream call or an audit line. Maven asks every repository
    in its list for every artifact; without this a build sends each public artifact to the private registry first;
  * npm package documents carry absolute tarball URLs of the registry itself, which a sandbox cannot reach: they are
    rewritten to the gateway route (``rewrite``: URL prefixes the registry emits; default its own URL);
  * a request without a run key on /repo/ gets 401 + ``WWW-Authenticate: Basic`` (Maven sends its server password
    only after a challenge);
  * one ``proxy_req`` audit line per request (kind=repo, registry name, method, status, bytes), never paths' query
    strings, headers or bodies.

The client side is standard configuration only (``client_files``): a Maven user settings file with a mirror + server
+ always-active profile per Maven registry, and an npm user config with ``<scope>:registry=`` + ``_authToken`` per npm
registry, installed as the sandbox user's own ``~/.m2/settings.xml`` and ``~/.npmrc`` (Maven 3.6 has no MAVEN_ARGS, so
the user settings path is the one place every Maven reads). The password / token in them is the run's own run key
(revoked when the run ends), never an upstream account. A value and not a ``${env.X}`` reference: some coding CLIs run
their shell commands with a filtered environment (Codex keeps only a daemon-computed name list), and a reference to a
variable that is not there would silently send an empty password.

    SANDBOX_REPO_UPSTREAMS='{"lab-maven": {"type": "maven", "url": "http://forge:3300/api/packages/lab/maven",
                                           "cred_file": "/run/repo/lab.json", "owners": ["*"]},
                             "lab-npm":   {"type": "npm", "url": "http://forge:3300/api/packages/lab/npm",
                                           "scopes": ["@example"], "cred_file": "/run/repo/lab.json",
                                           "rewrite": ["http://forge/api/packages/lab/npm"]}}'
    cred_file: {"user": "<account>", "token": "<read-only token>"}  (Basic) or {"bearer": "<token>"}
"""
from __future__ import annotations

import base64
import json
import os
import re
import urllib.parse
from xml.sax.saxutils import escape as _xml

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")
SCOPE_RE = re.compile(r"^@[a-z0-9][a-z0-9._-]{0,213}$")
TYPES = ("maven", "npm")
READ_METHODS = ("GET", "HEAD")
DOC_MAX = 16 * 1024 * 1024  # npm package documents are buffered for the tarball rewrite; larger ones are refused


def _cred_header(path: str) -> str:
    """Authorization header value from a credentials file; '' when missing/invalid (the route then answers 503)."""
    try:
        with open(path, encoding="utf-8") as f:
            c = json.load(f)
    except (OSError, ValueError):
        return ""
    if not isinstance(c, dict):
        return ""
    if c.get("bearer"):
        return "Bearer " + str(c["bearer"])
    if c.get("user") and c.get("token"):
        return "Basic " + base64.b64encode(f"{c['user']}:{c['token']}".encode()).decode()
    return ""


def load_upstreams(raw: str | None = None, read_cred: bool = True) -> dict[str, dict]:
    """Parse SANDBOX_REPO_UPSTREAMS. Invalid names, types or non-http(s) URLs are dropped. The credential is read
    once here (memory only, never logged; ``read_cred=False``: a launcher that only writes client files never
    touches it); ``has_cred`` tells whether it was found."""
    raw = os.environ.get("SANDBOX_REPO_UPSTREAMS", "") if raw is None else raw
    try:
        table = json.loads(raw or "{}")
    except ValueError:
        return {}
    out: dict[str, dict] = {}
    if not isinstance(table, dict):
        return out
    for name, cfg in table.items():
        if not isinstance(cfg, dict) or not NAME_RE.match(str(name)):
            continue
        url = str(cfg.get("url", "")).rstrip("/")
        typ = str(cfg.get("type", ""))
        if typ not in TYPES or urllib.parse.urlsplit(url).scheme not in ("http", "https"):
            continue
        owners = cfg.get("owners", ["*"])
        owners = [str(o) for o in owners] if isinstance(owners, list) else ["*"]
        scopes = [str(s) for s in cfg.get("scopes", []) or [] if SCOPE_RE.match(str(s))]
        prefixes = [str(p).lstrip("/") for p in (cfg.get("prefixes") or []) if str(p).strip("/")]
        rewrite = [str(u).rstrip("/") for u in (cfg.get("rewrite") or []) if str(u).startswith(("http://", "https://"))]
        auth = _cred_header(str(cfg.get("cred_file", ""))) if (read_cred and cfg.get("cred_file")) else ""
        out[str(name)] = {"type": typ, "url": url, "owners": owners, "scopes": scopes,
                          "prefixes": prefixes, "rewrite": sorted(set(rewrite + [url]), key=len, reverse=True), "auth": auth,
                          "has_cred": bool(auth)}
    return out


def public_view(upstreams: dict[str, dict]) -> dict[str, dict]:
    """What a launcher may know about the registries (no credential, no upstream URL)."""
    return {n: {"type": c["type"], "scopes": list(c["scopes"]), "owners": list(c["owners"])} for n, c in upstreams.items()}


def owner_allowed(cfg: dict, owner: str) -> bool:
    return "*" in cfg.get("owners", []) or owner in cfg.get("owners", [])


def in_prefixes(cfg: dict, tail: str) -> bool:
    """True when the registry has no prefix list or ``tail`` (URL-decoded, npm's %2f scope separator included) is
    under one of them."""
    pre = cfg.get("prefixes") or []
    if not pre:
        return True
    t = urllib.parse.unquote(tail).lstrip("/")
    return any(t.startswith(p) or t + "/" == p for p in pre)


def split_route(rest: str) -> tuple[str, str]:
    """'/lab-maven/com/x/1.0/x.pom?y' -> ('lab-maven', '/com/x/1.0/x.pom'); the query string is dropped (registries
    do not need one for reads, and it must never carry a key upstream)."""
    path = rest.split("?", 1)[0]
    name, _, tail = path.lstrip("/").partition("/")
    return name, "/" + tail if tail else "/"


def is_npm_document(tail: str) -> bool:
    """A package document (JSON with tarball URLs), not a tarball (``/<pkg>/-/<file>.tgz``)."""
    return "/-/" not in tail and not tail.endswith(".tgz")


def rewrite_document(body: bytes, cfg: dict, gateway_base: str) -> bytes:
    """Replace the registry's own absolute URLs with the gateway route (``gateway_base`` = http://<gw>/repo/<name>)."""
    text = body.decode("utf-8", "replace")
    for prefix in cfg.get("rewrite", []):
        text = text.replace(prefix, gateway_base)
    return text.encode("utf-8")


# ------------------------------------------------------------------------------------------------ client side --------
def wants_any(public: dict[str, dict], owner: str) -> bool:
    return any(owner_allowed(c, owner) for c in public.values())


def client_files(public: dict[str, dict], owner: str, gateway_url: str, run_key: str) -> dict[str, str]:
    """{'settings.xml': ..., 'npmrc': ...} for this owner's registries ({} when none). Standard client formats only;
    the password / token is ``run_key``."""
    if not run_key or any(ch in run_key for ch in "\r\n<>&\"' "):
        raise ValueError("run_key")
    gw = gateway_url.rstrip("/")
    mine = {n: c for n, c in sorted(public.items()) if owner_allowed(c, owner)}
    maven = [n for n, c in mine.items() if c["type"] == "maven"]
    npm = [(n, c) for n, c in mine.items() if c["type"] == "npm" and c["scopes"]]
    files: dict[str, str] = {}
    if maven:
        servers, mirrors, repos, plugin_repos = [], [], [], []
        for n in maven:
            rid, url = f"sandbox-repo-{n}", _xml(f"{gw}/repo/{n}/")
            servers.append(f"    <server><id>{rid}</id><username>sandbox</username>"
                           f"<password>{run_key}</password></server>")
            # an exact-id mirror wins over a global '*' mirror (the dependency cache) for this repository
            mirrors.append(f"    <mirror><id>{rid}</id><mirrorOf>{rid}</mirrorOf><url>{url}</url></mirror>")
            body = (f"<id>{rid}</id><url>{url}</url>"
                    "<releases><enabled>true</enabled></releases><snapshots><enabled>true</enabled></snapshots>")
            repos.append(f"        <repository>{body}</repository>")
            plugin_repos.append(f"        <pluginRepository>{body}</pluginRepository>")
        files["settings.xml"] = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            "<!-- sandbox platform: read-only private registries through the gateway (password = this run's key) -->\n"
            '<settings xmlns="http://maven.apache.org/SETTINGS/1.0.0">\n'
            "  <servers>\n" + "\n".join(servers) + "\n  </servers>\n"
            "  <mirrors>\n" + "\n".join(mirrors) + "\n  </mirrors>\n"
            "  <profiles>\n    <profile>\n      <id>sandbox-repos</id>\n"
            "      <repositories>\n" + "\n".join(repos) + "\n      </repositories>\n"
            "      <pluginRepositories>\n" + "\n".join(plugin_repos) + "\n      </pluginRepositories>\n"
            "    </profile>\n  </profiles>\n"
            "  <activeProfiles><activeProfile>sandbox-repos</activeProfile></activeProfiles>\n"
            "</settings>\n")
    if npm:
        lines = ["; sandbox platform: private npm scopes through the gateway (read-only; token = this run's key)"]
        for n, c in npm:
            u = urllib.parse.urlsplit(f"{gw}/repo/{n}/")
            for sc in c["scopes"]:
                lines.append(f"{sc}:registry={gw}/repo/{n}/")
            lines.append(f"//{u.netloc}{u.path}:_authToken={run_key}")
        files["npmrc"] = "\n".join(lines) + "\n"
    return files


def client_env(files: dict[str, str], dir_in_sandbox: str) -> dict[str, str]:
    """``SANDBOX_REPO_DIR``: where the files are in the sandbox. The sandbox entry runs ``agent-env repo-config``, which
    copies them to the user's own config paths before the tool starts (``~/.m2/settings.xml``, ``~/.npmrc``: every
    Maven 3.x incl. ./mvnw, npm, pnpm and yarn 1 read those). An explicit ``mvn -s`` or a project .npmrc still win."""
    return {"SANDBOX_REPO_DIR": dir_in_sandbox.rstrip("/")} if files else {}


def write_client(public: dict[str, dict], owner: str, gateway_url: str, run_key: str, host_dir: str,
                 dir_in_sandbox: str) -> dict[str, str]:
    """Write the client files into ``host_dir`` (0600; the caller chowns its card dir to the sandbox user) and return
    their variables ({} if none). ``host_dir`` belongs to this run only and goes away with it."""
    files = client_files(public, owner, gateway_url, run_key)
    if not files:
        return {}
    os.makedirs(host_dir, exist_ok=True)
    for fn, body in files.items():
        p = os.path.join(host_dir, fn)
        with open(p + ".tmp", "w", encoding="utf-8") as f:
            f.write(body)
        os.chmod(p + ".tmp", 0o600)
        os.replace(p + ".tmp", p)
    return client_env(files, dir_in_sandbox)
