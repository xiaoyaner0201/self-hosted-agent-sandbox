#!/usr/bin/python3
"""Gradle wrapper distribution from the dependency cache.

`./gradlew` downloads the distribution named in gradle/wrapper/gradle-wrapper.properties, almost always
https://services.gradle.org/distributions/gradle-<v>-bin.zip, which a sandbox cannot reach (NetworkPolicy: the home
dependency cache and the scheduler proxy only). GradleWrapperHook (a -javaagent the scheduler puts into every card's
JAVA_TOOL_OPTIONS) runs this script right before the wrapper's own main(), in the same `./gradlew` launch, so the
repository and the command stay unchanged.

For a distributionUrl on services.gradle.org / downloads.gradle.org (anything else: no-op, the wrapper behaves as
before):
  1. Installed already for this URL (the wrapper's own `<zip>.ok` marker): nothing.
  2. This Agent's store has it (/agent/env/gradle-dists/<name>/, shared by all of the Agent's cards; not pruned
     over quota because a running card's build points into it, not in cold snapshots because it is re-downloadable): link it
     where the wrapper looks and write the wrapper's marker. No download.
  3. Else, under the agent-env lease `gradle-dist` (cross-sandbox, O_EXCL): download <cache>/gradle-dist/<name>.zip,
     check sha256 (distributionSha256Sum when the project pins one, else the cache's .sha256), unpack into the store,
     then 2. A second card waiting on the lease finds it installed.
  4. The env is read-only (over quota) or agent-env is missing: download the checked zip to the exact path the wrapper
     downloads to; the wrapper then verifies and unpacks it itself, inside this card only.

Wrapper layout (gradle 8.14.3 PathAssembler/Install): <base>/<distributionPath>/<name>/<base36(md5(url))>/<gradle-x>/,
zip and `.ok` marker in <zipStorePath>/<name>/<hash>/.

Usage: prepare.py <gradle-wrapper.properties> <project root> [wrapper args...]
stderr only; always exit 0 (any failure leaves the wrapper to its own behaviour).
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import zipfile

CACHE = os.environ.get("SANDBOX_GRADLE_DIST_CACHE") or (
    os.environ.get("SANDBOX_PKG_CACHE", "").rstrip("/") + "/gradle-dist/" if os.environ.get("SANDBOX_PKG_CACHE") else "")
ENV = os.environ.get("AGENT_ENV_DIR", "/agent/env")
STORE = os.environ.get("SANDBOX_GRADLE_DIST_STORE", os.path.join(ENV, "gradle-dists"))
AGENT_ENV = os.environ.get("SANDBOX_AGENT_ENV_TOOL", "/opt/agent-env/bin/agent-env")
HOSTS = frozenset({"services.gradle.org", "downloads.gradle.org"})
NAME_RE = re.compile(r"^gradle-[0-9][0-9A-Za-z.+-]*-(bin|all)\.zip$")
B36 = "0123456789abcdefghijklmnopqrstuvwxyz"


def say(msg: str) -> None:
    sys.stderr.write(f"[sandbox] {msg}\n")
    sys.stderr.flush()


def load_properties(path: str) -> dict[str, str]:
    """java.util.Properties.load for what gradle-wrapper.properties uses: comments, `\\:` escapes, continuations."""
    out: dict[str, str] = {}
    with open(path, encoding="latin-1") as f:
        raw = f.read().splitlines()
    lines, buf = [], ""
    for ln in raw:
        s = ln.lstrip()
        if not buf and (not s or s[0] in "#!"):
            continue
        if (len(s) - len(s.rstrip("\\"))) % 2 == 1:
            buf += s[:-1]
            continue
        lines.append(buf + s)
        buf = ""
    if buf:
        lines.append(buf)
    esc = {"t": "\t", "n": "\n", "r": "\r", "f": "\f"}
    for s in lines:
        key, i = [], 0
        while i < len(s) and s[i] not in "=: \t\f":
            if s[i] == "\\" and i + 1 < len(s):
                key.append(s[i + 1])
                i += 2
                continue
            key.append(s[i])
            i += 1
        while i < len(s) and s[i] in " \t\f":
            i += 1
        if i < len(s) and s[i] in "=:":
            i += 1
        while i < len(s) and s[i] in " \t\f":
            i += 1
        out["".join(key)] = re.sub(r"\\(u[0-9a-fA-F]{4}|.)", lambda m: chr(int(m.group(1)[1:], 16))
                                   if len(m.group(1)) == 5 else esc.get(m.group(1), m.group(1)), s[i:])
    return out


def url_hash(url: str) -> str:
    """PathAssembler.getHash: MD5 of the URL as a number, in base 36."""
    n = int(hashlib.md5(url.encode("utf-8")).hexdigest(), 16)
    s = ""
    while n:
        n, r = divmod(n, 36)
        s = B36[r] + s
    return s or "0"


def safe_url(url: str) -> str:
    """Download.safeUri: user info stripped."""
    u = urllib.parse.urlsplit(url)
    netloc = (u.hostname or "") + (f":{u.port}" if u.port else "")
    return urllib.parse.urlunsplit((u.scheme, netloc, u.path, u.query, u.fragment))


def gradle_user_home(args: list[str]) -> str:
    """GradleWrapperMain: -g/--gradle-user-home, else gradle.user.home, else $GRADLE_USER_HOME, else ~/.gradle."""
    for i, a in enumerate(args):
        if a in ("-g", "--gradle-user-home") and i + 1 < len(args):
            return args[i + 1]
        if a.startswith("--gradle-user-home="):
            return a.split("=", 1)[1]
    return (os.environ.get("SANDBOX_GRADLE_HOOK_GUH") or os.environ.get("GRADLE_USER_HOME")
            or os.path.join(os.path.expanduser("~"), ".gradle"))


def plan(props_path: str, root: str, args: list[str]) -> dict | None:
    p = load_properties(props_path)
    url = p.get("distributionUrl", "")
    u = urllib.parse.urlsplit(url)
    name = u.path.rsplit("/", 1)[-1]
    if u.scheme not in ("http", "https") or (u.hostname or "") not in HOSTS or not NAME_RE.match(name):
        return None
    guh = gradle_user_home(args)

    def base(key: str) -> str | None:
        v = p.get(key, "GRADLE_USER_HOME")
        return guh if v == "GRADLE_USER_HOME" else root if v == "PROJECT" else None

    db, zb = base("distributionBase"), base("zipStoreBase")
    if db is None or zb is None:
        return None
    stem, h = name[:-4], url_hash(safe_url(url))
    zip_file = os.path.join(zb, p.get("zipStorePath", "wrapper/dists"), stem, h, name)
    return {"name": name, "stem": stem, "url": url, "zip": zip_file, "marker": zip_file + ".ok",
            "dist_dir": os.path.join(db, p.get("distributionPath", "wrapper/dists"), stem, h),
            "sha256": (p.get("distributionSha256Sum") or "").strip().lower(),
            "store": os.path.join(STORE, stem)}


def _dirs(d: str) -> list[str]:
    try:
        return sorted(e for e in os.listdir(d) if os.path.isdir(os.path.join(d, e)))
    except OSError:
        return []


def stored(pl: dict) -> str | None:
    """The Agent store's <gradle-x> directory for this distribution, when complete and matching a pinned sha256."""
    s = pl["store"]
    try:
        with open(os.path.join(s, ".complete")) as f:
            sha = f.read().split()[0].lower()
    except (OSError, IndexError):
        return None
    if pl["sha256"] and sha != pl["sha256"]:
        return None
    tops = _dirs(s)
    return os.path.join(s, tops[0]) if len(tops) == 1 else None


def link_in(pl: dict, home: str) -> None:
    d = pl["dist_dir"]
    os.makedirs(d, exist_ok=True)
    for e in os.listdir(d):  # an earlier failed attempt would make "too many directories"
        q = os.path.join(d, e)
        if os.path.islink(q) or not os.path.isdir(q):
            os.unlink(q)
        else:
            shutil.rmtree(q, ignore_errors=True)
    os.symlink(home, os.path.join(d, os.path.basename(home)))
    os.makedirs(os.path.dirname(pl["marker"]), exist_ok=True)
    open(pl["marker"], "a").close()


def _get(url: str, timeout: float):
    return urllib.request.build_opener(urllib.request.ProxyHandler({})).open(url, timeout=timeout)


def fetch(pl: dict, dest: str) -> str:
    """Download the distribution from the dependency cache to dest; returns its sha256 (raises on mismatch)."""
    src = CACHE.rstrip("/") + "/" + pl["name"]
    want = pl["sha256"]
    if not want:
        with _get(src + ".sha256", 60) as r:
            want = r.read().decode("ascii", "replace").split()[0].lower()
    say(f"Gradle {pl['stem']}: {safe_url(pl['url'])} -> dependency cache {src}")
    h, t0 = hashlib.sha256(), time.time()
    with _get(src, 600) as r, open(dest, "wb") as f:
        while True:
            b = r.read(1 << 20)
            if not b:
                break
            h.update(b)
            f.write(b)
    if h.hexdigest() != want:
        os.unlink(dest)
        raise RuntimeError(f"sha256 {h.hexdigest()} of {src} does not match {want}")
    say(f"Gradle {pl['stem']}: {os.path.getsize(dest) >> 20} MiB in {time.time() - t0:.1f}s, sha256 ok")
    return want


def install(pl: dict) -> str | None:
    """Under the gradle-dist lease: fill the Agent store once. Returns the <gradle-x> home."""
    home = stored(pl)
    if home:
        return home
    os.makedirs(STORE, exist_ok=True)
    tmp = os.path.join(STORE, f".tmp-{pl['stem']}-{socket.gethostname()}-{os.getpid()}")
    shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(tmp)
    try:
        arc = os.path.join(tmp, ".zip")
        sha = fetch(pl, arc)
        with zipfile.ZipFile(arc) as z:
            for m in z.infolist():
                p = os.path.normpath(os.path.join(tmp, m.filename))
                if not p.startswith(tmp + os.sep):
                    continue
                if m.is_dir():
                    os.makedirs(p, exist_ok=True)
                    continue
                os.makedirs(os.path.dirname(p), exist_ok=True)
                with z.open(m) as a, open(p, "wb") as b:
                    shutil.copyfileobj(a, b)
                if (m.external_attr >> 16) & 0o111:
                    os.chmod(p, 0o755)
        os.unlink(arc)
        if len(_dirs(tmp)) != 1:
            raise RuntimeError(f"{pl['name']} does not hold exactly one directory")
        with open(os.path.join(tmp, ".complete"), "w") as f:
            f.write(sha + "\n")
        old = pl["store"] + f".old-{os.getpid()}"
        if os.path.exists(pl["store"]):
            os.replace(pl["store"], old)  # incomplete leftover (no .complete): replaced, never merged into
        os.replace(tmp, pl["store"])
        shutil.rmtree(old, ignore_errors=True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return stored(pl)


def env_writable() -> bool:
    return os.path.isdir(ENV) and os.access(ENV, os.W_OK) and not os.path.exists(os.path.join(ENV, ".readonly"))


def main(argv: list[str]) -> int:
    locked = bool(argv) and argv[0] == "--locked"
    if locked:
        argv = argv[1:]
    if len(argv) < 2:
        return 0
    try:
        pl = plan(argv[0], argv[1], argv[2:])
        if pl is None:
            return 0
        if os.path.isfile(pl["marker"]) and _dirs(pl["dist_dir"]):
            return 0
        home = stored(pl)
        if home:
            link_in(pl, home)
            say(f"Gradle {pl['stem']}: this Agent's copy (no download)")
            return 0
        if locked:
            home = install(pl)
            if home:
                link_in(pl, home)
            return 0
        if env_writable() and os.access(AGENT_ENV, os.X_OK):
            # agent-env's lease holds across sandboxes (flock does not under gVisor); the locked run re-checks
            subprocess.call([AGENT_ENV, "lock", "gradle-dist", "--", sys.executable, os.path.abspath(__file__),
                             "--locked", *argv])
            if os.path.isfile(pl["marker"]) and _dirs(pl["dist_dir"]):
                return 0
        if not os.path.isfile(pl["zip"]):
            os.makedirs(os.path.dirname(pl["zip"]), exist_ok=True)
            part = pl["zip"] + f".hook-{os.getpid()}"
            try:
                fetch(pl, part)
                os.replace(part, pl["zip"])
            finally:
                if os.path.exists(part):
                    os.unlink(part)
    except Exception as exc:  # noqa: BLE001 — never stop the build because of the hook
        say(f"Gradle wrapper hook: {type(exc).__name__}: {str(exc)[:300]}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
