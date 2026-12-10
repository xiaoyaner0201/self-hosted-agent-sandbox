"""What a sandbox may do on the Git forge through the egress gateway's /git/ route.

The Agent's own forge token decides WHICH repositories it can touch (the forge checks that). This table decides WHAT it
may do there, because a collaborator token can also merge, tag, publish releases and edit files through the API:

  git fetch / clone              allowed
  git push                       only refs/heads/<branch>; no tags, no deletes, not to a protected branch
                                 (main / master / develop / dev / release/* / hotfix/* by default)
  REST GET                       allowed (except /admin)
  REST writes                    open a PR, edit its title/body, comment on a PR or issue, submit a review
  everything else                403: merge (the home merge queue does that), tags, releases, file writes through the
                                 API, branch create/delete, settings, hooks, keys, collaborators, statuses, DELETE

SANDBOX_GIT_POLICY=off turns the table off (the token's own permissions only). SANDBOX_GIT_PROTECTED is a
comma-separated list of extra protected branch patterns (fnmatch).

Two forge API dialects, picked by SANDBOX_GIT_FORGE (default ``v1``):
  v1      repositories are ``<owner>/<repo>``; REST under /api/v1 (pulls, issue comments, reviews)
  gitlab  repositories are ``<group>/<subgroup>/.../<project>`` (nested groups); REST under /api/v4 with the project
          addressed by its numeric id or URL-encoded path (``%2F``); writes = open a merge request, edit its
          title/description, add a note to a merge request or an issue. Merge, approve, tags, releases, file writes,
          branch create/delete, settings stay refused (the forge's own protected-branch rules still apply on top).
          Smart-HTTP paths without ``.git`` are sent upstream with it (``upstream_path``): GitLab would answer a 301
          to an absolute URL the sandbox cannot reach.
"""
from __future__ import annotations

import fnmatch
import os
import re

ZERO = "0" * 40
GIT_PATH = re.compile(r"^/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?(\.git)?/(info/refs|git-upload-pack|git-receive-pack)$")
REPO = r"/api/v1/repos/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+"
API_WRITES = [
    ("POST", re.compile(rf"^{REPO}/pulls$"), None),
    ("PATCH", re.compile(rf"^{REPO}/pulls/[1-9][0-9]*$"), {"title", "body"}),
    ("POST", re.compile(rf"^{REPO}/issues/[1-9][0-9]*/comments$"), None),
    ("POST", re.compile(rf"^{REPO}/pulls/[1-9][0-9]*/reviews$"), None),
]
DEFAULT_PROTECTED = ("main", "master", "develop", "dev", "release/*", "hotfix/*")

# GitLab (SANDBOX_GIT_FORGE=gitlab): nested groups in the smart-HTTP path; REST v4 with a numeric project id or the
# URL-encoded full path (%2F between segments; only that escape is accepted, decoded before any other check).
GL_SEG = r"[A-Za-z0-9_.][A-Za-z0-9_.-]*"
GL_GIT_PATH = re.compile(rf"^(/{GL_SEG}){{2,8}}?(\.git)?/(info/refs|git-upload-pack|git-receive-pack)$")
GL_PROJECT = rf"/api/v4/projects/(?:[0-9]+|{GL_SEG}(?:%2F{GL_SEG}){{1,7}})"
GL_API_WRITES = [
    ("POST", re.compile(rf"^{GL_PROJECT}/merge_requests$"),
     {"source_branch", "target_branch", "title", "description", "remove_source_branch", "squash", "draft",
      "labels", "assignee_id", "reviewer_ids"}),
    ("PUT", re.compile(rf"^{GL_PROJECT}/merge_requests/[1-9][0-9]*$"), {"title", "description"}),
    ("POST", re.compile(rf"^{GL_PROJECT}/merge_requests/[1-9][0-9]*/notes$"), {"body"}),
    ("POST", re.compile(rf"^{GL_PROJECT}/issues/[1-9][0-9]*/notes$"), {"body"}),
]


def forge() -> str:
    return "gitlab" if os.environ.get("SANDBOX_GIT_FORGE", "").strip().lower() == "gitlab" else "v1"


def enabled() -> bool:
    return os.environ.get("SANDBOX_GIT_POLICY", "strict").lower() not in ("off", "0", "false")


def protected_patterns() -> tuple[str, ...]:
    extra = [x.strip() for x in os.environ.get("SANDBOX_GIT_PROTECTED", "").split(",") if x.strip()]
    return DEFAULT_PROTECTED + tuple(extra)


def is_push(method: str, rest: str) -> bool:
    return method == "POST" and rest.split("?", 1)[0].endswith("/git-receive-pack")


def request_reason(method: str, rest: str, body: dict | None = None) -> str | None:
    """Denial code for a /git/ request (path after the agent segment), or None when allowed. Push commands are
    checked separately (push_reason) once their pkt-lines have been read."""
    path, _, query = rest.partition("?")
    if forge() == "gitlab":
        return _gitlab_reason(method, path, query, body)
    if ".." in path or "//" in path or "%" in path:
        return "path"
    if GIT_PATH.match(path):
        if path.endswith("/info/refs"):
            return None if method in ("GET", "HEAD") and query.startswith("service=git-") else "git_method"
        return None if method == "POST" else "git_method"
    if not path.startswith("/api/v1/"):
        return "not_api"
    if path.startswith("/api/v1/admin"):
        return "admin"
    if method in ("GET", "HEAD"):
        return None
    for m, rx, keys in API_WRITES:
        if method == m and rx.match(path):
            if keys is not None and not (isinstance(body, dict) and set(body) <= keys):
                return "payload"
            return None
    if re.search(r"/pulls/[0-9]+/merge$", path):
        return "merge_via_queue"
    if "/releases" in path or "/tags" in path:
        return "release_or_tag"
    return "write_not_allowed"


def _gitlab_reason(method: str, path: str, query: str, body: dict | None) -> str | None:
    if ".." in path or "//" in path or "\\" in path:
        return "path"
    # the only escape allowed is %2F inside a /api/v4/projects/<encoded path> segment
    if "%" in path.replace("%2F", ""):
        return "path"
    if GL_GIT_PATH.match(path):
        if path.endswith("/info/refs"):
            return None if method in ("GET", "HEAD") and query.startswith("service=git-") else "git_method"
        return None if method == "POST" else "git_method"
    if "%" in path and not re.match(rf"^{GL_PROJECT}(/|$)", path):
        return "path"
    if not path.startswith("/api/v4/"):
        return "not_api"
    if path.startswith("/api/v4/admin") or path.startswith("/api/v4/users") and method not in ("GET", "HEAD"):
        return "admin"
    if method in ("GET", "HEAD"):
        return None
    for m, rx, keys in GL_API_WRITES:
        if method == m and rx.match(path):
            if keys is not None and not (isinstance(body, dict) and set(body) <= keys):
                return "payload"
            return None
    if re.search(r"/merge_requests/[0-9]+/(merge|approve|unapprove|rebase)$", path):
        return "merge_via_queue"
    if "/releases" in path or "/repository/tags" in path:
        return "release_or_tag"
    return "write_not_allowed"


GL_SMART = re.compile(r"^(?P<repo>(?:/[^/?]+){2,8}?)(?P<tail>/(?:info/refs|git-upload-pack|git-receive-pack))$")


def upstream_path(rest: str) -> str:
    """The path to send upstream for an allowed /git/ request (path after the agent segment, query kept).

    GitLab answers a smart-HTTP request for ``<project>/info/refs`` (no ``.git``) with a 301 to the absolute
    ``https://<host>/<project>.git/info/refs``; a sandbox that can only reach the gateway cannot follow that. In the
    gitlab dialect the gateway therefore asks for ``<project>.git/...`` itself. Everything else (REST, the v1 dialect,
    paths that already end in ``.git``) is returned unchanged."""
    if forge() != "gitlab":
        return rest
    path, sep, query = rest.partition("?")
    if any(x in path for x in ("..", "//", "%", "\\")):
        return rest
    m = GL_SMART.match(path)
    if not m or m.group("repo").endswith(".git") or not GL_GIT_PATH.match(path):
        return rest
    return m.group("repo") + ".git" + m.group("tail") + sep + query


def parse_receive_commands(buf: bytes) -> tuple[list[tuple[str, str, str]] | None, int]:
    """Parse the pkt-line command list at the start of a git-receive-pack request.

    Returns (commands, consumed) once the flush packet has been seen, (None, 0) when more bytes are needed.
    Raises ValueError on anything that is not a plain command list (push certificates, garbage)."""
    pos, cmds = 0, []
    while True:
        if len(buf) < pos + 4:
            return None, 0
        try:
            n = int(buf[pos:pos + 4], 16)
        except ValueError as exc:
            raise ValueError("pkt-line length") from exc
        if n == 0:
            return cmds, pos + 4
        if n < 4:
            raise ValueError("pkt-line length")
        if len(buf) < pos + n:
            return None, 0
        line = buf[pos + 4:pos + n].split(b"\0", 1)[0].rstrip(b"\n").decode("utf-8", "replace")
        pos += n
        if line.startswith("shallow "):
            continue
        parts = line.split(" ")
        if len(parts) != 3 or not all(re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", p) for p in parts[:2]):
            raise ValueError("not a ref update")
        cmds.append((parts[0], parts[1], parts[2]))


def push_reason(cmds: list[tuple[str, str, str]]) -> str | None:
    if not cmds:
        return "empty_push"
    pats = protected_patterns()
    for old, new, ref in cmds:
        if ref.startswith("refs/for/"):
            return "agit_pr"
        if not ref.startswith("refs/heads/"):
            return "tag_or_other_ref"
        if set(new) == {"0"}:
            return "delete"
        branch = ref[len("refs/heads/"):]
        if any(fnmatch.fnmatchcase(branch, p) for p in pats):
            return "protected_branch"
    return None


REFUSAL_TEXT = {
    "protected_branch": "protected branch: push a feature branch and open a pull request",
    "tag_or_other_ref": "tags and non-branch refs are made by the release pipeline, not from the sandbox",
    # AGit-style `git push origin HEAD:refs/for/<base>`: say how pull requests are opened here
    "agit_pr": "refs/for/* is not used here: push a feature branch, then open a pull request",
    "delete": "deleting remote branches is not allowed from the sandbox",
    "empty_push": "empty push",
    "push_parse": "push request could not be read",
}


def first_caps(buf: bytes) -> set[str]:
    """Capabilities the client sent after NUL on its first ref-update line (report-status, side-band-64k, ...)."""
    try:
        n = int(buf[:4], 16)
    except ValueError:
        return set()
    line = buf[4:n]
    if b"\0" not in line:
        return set()
    return set(line.split(b"\0", 1)[1].decode("utf-8", "replace").strip().split())


def _pkt(data: bytes) -> bytes:
    return b"%04x" % (len(data) + 4) + data


def refusal_text(why: str, overrides: dict | None = None) -> str:
    """The text for a refusal reason; ``overrides`` (the gateway adapter's ``git_refusal_text``) wins."""
    return (overrides or {}).get(why) or REFUSAL_TEXT.get(why, why)


def refusal_report(head: bytes, cmds: list[tuple[str, str, str]] | None, why: str,
                   who: str = "sandbox-gateway", overrides: dict | None = None) -> bytes | None:
    """A receive-pack result that refuses every ref with the reason, so git prints
    ``! [remote rejected] main -> main (<who>: protected branch: ...)`` (``who``: the gateway's name) instead of a bare HTTP error (git does
    not show the body of a non-200 reply). None when the client did not ask for report-status (then a plain 403)."""
    caps = first_caps(head)
    if not cmds or not ({"report-status", "report-status-v2"} & caps):
        return None
    text = f"{who}: " + refusal_text(why, overrides)
    inner = _pkt(b"unpack ok\n") + b"".join(_pkt(f"ng {ref} {text}\n".encode()) for _o, _n, ref in cmds) + b"0000"
    if "side-band-64k" in caps or "side-band" in caps:
        size = 65515 if "side-band-64k" in caps else 995
        out = b"".join(_pkt(b"\x01" + inner[i:i + size]) for i in range(0, len(inner), size))
        return out + b"0000"
    return inner
