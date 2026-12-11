#!/usr/bin/env python3
"""ai-sbx-sys: host helper for in-card root installs and per-Agent image builds.

Runs on the sandbox node as root in its own container. Listens ONLY on a unix socket shared with the
scheduler (one JSON request line, one JSON reply line). It never gives anyone a shell; it runs exactly three things:

  {"op": "install", "pod", "namespace", "pkgs"}
      Find the card's sandbox container by its k8s labels (containerd, namespace k8s.io) and run
      `runsc exec --user 0:0 <container> /usr/local/sbin/agent-sys-apply install <pkgs>` in it. The root process in
      the sandbox has no capabilities and no-new-privileges (the Pod spec is unchanged: uid 10000, caps drop ALL,
      gVisor). Package names are validated here and again inside agent-sys-apply. One install per Pod at a time.
  {"op": "build", "from", "pkgs", "ref", "keep"}
      `FROM <from>` + `RUN agent-sys-apply --build install <pkgs>` with the local Docker engine (no pull), then
      `docker save | k3s ctr import`, pin the image in k3s, and drop this Agent's older images not listed in keep.
  {"op": "resolve-channel", "repo", "channel"}   ("bundle" in the previous version, still accepted)
      Resolve a channel tag of an allowed bundle repository (SYS_BUNDLE_REPOS) to a digest by pulling it into k3s's
      containerd (`ctr images pull --hosts-dir`; the registry credential is a read-only hosts.toml mounted only here,
      SYS_REGISTRY_HOSTS_DIR), name it <repo>@<digest>, pin it, and remember it as this channel's last-known-good.
      When the registry cannot be reached or the tag does not resolve, answer the last-known-good digest (still on
      the node) with source=lkg and the error as a warning; only when there is none either, ok=false. Cards then mount
      <repo>@<digest> as a read-only image volume, so a release is a channel-tag move and no container is rebuilt.
  {"op": "fixown", "owner"}   (or the old {"agent"})
      chown back to the sandbox uid every entry under the owner's {env,shared} not owned by it (never follows
      symlinks). Run after each card. Owner dir: <agent-data>/owners/<kind>/<id>, or the legacy <agent-data>/<agent>.

Owner check: an install request may name the owner ("owner": "agent:dev1");
the helper then reads the Pod's ``<SANDBOX_LABEL_PREFIX>owner`` label from containerd (the pod sandbox carries the Pod
labels) and refuses a Pod that belongs to someone else. The scheduler sends it from the verified run key.

Configuration (env): SYS_SOCK, SYS_NAMESPACES (allowed k8s namespaces), SYS_AGENT_DATA (<agent-data> root as mounted
here), SYS_RUNSC_ROOT, SYS_CONTAINERD_SOCK, SYS_CTR (k3s's ctr), SYS_DOCKER_SOCK, SYS_UID; for "bundle":
SYS_BUNDLE_REPOS (comma list), SYS_REGISTRY_HOSTS_DIR, SYS_BUNDLE_STATE (last-known-good file), SYS_BUNDLE_PULL_TIMEOUT,
SYS_BUNDLE_TTL (seconds one resolution is shared by cards arriving together), SYS_BUNDLE_KEEP (digests kept pinned).
"""
from __future__ import annotations

import http.client
import io
import json
import os
import re
import socket
import socketserver
import subprocess
import sys
import tarfile
import threading
import time
import urllib.parse

PKG_RE = re.compile(r"^[a-z0-9][a-z0-9+.-]{0,99}$")
# localhost/agent-<agent>:<seq> (Agents) or localhost/owner-<kind>-<id>:<seq> (other owners)
REF_RE = re.compile(r"^localhost/(?:agent|owner)-[a-z0-9-]{1,60}:[0-9]{1,6}$")
FROM_RE = re.compile(r"^[A-Za-z0-9.:/_@-]{1,300}$")

SOCK = os.environ.get("SYS_SOCK", "/run/sbx-sys/helper.sock")
NAMESPACES = {x for x in os.environ.get("SYS_NAMESPACES", "agent-sandbox").split(",") if x}
AGENT_DATA = os.environ.get("SYS_AGENT_DATA", "/agent-data")
RUNSC_ROOT = os.environ.get("SYS_RUNSC_ROOT", "/run/containerd/runsc/k8s.io")
RUNSC = os.environ.get("SYS_RUNSC", "/usr/local/bin/runsc")
CTRD_SOCK = os.environ.get("SYS_CONTAINERD_SOCK", "/run/k3s/containerd/containerd.sock")
CTR = os.environ.get("SYS_CTR", "/var/lib/rancher/k3s/data/current/bin/ctr")
DOCKER_SOCK = os.environ.get("SYS_DOCKER_SOCK", "/var/run/docker.sock")
UID = int(os.environ.get("SYS_UID", "10000"))
INSTALL_TIMEOUT = int(os.environ.get("SYS_INSTALL_TIMEOUT", "1800"))
BUILD_TIMEOUT = int(os.environ.get("SYS_BUILD_TIMEOUT", "3600"))

BUNDLE_REPOS = {x.strip() for x in os.environ.get("SYS_BUNDLE_REPOS", "").split(",") if x.strip()}
HOSTS_DIR = os.environ.get("SYS_REGISTRY_HOSTS_DIR", "")
BUNDLE_STATE = os.environ.get("SYS_BUNDLE_STATE", os.path.join(os.path.dirname(SOCK), "state", "bundle-lkg.json"))
BUNDLE_PULL_TIMEOUT = float(os.environ.get("SYS_BUNDLE_PULL_TIMEOUT", "90"))
BUNDLE_TTL = float(os.environ.get("SYS_BUNDLE_TTL", "5"))
BUNDLE_KEEP = int(os.environ.get("SYS_BUNDLE_KEEP", "5"))
REPO_RE = re.compile(r"^[a-z0-9.-]{1,100}(?::[0-9]{1,5})?(?:/[a-z0-9][a-z0-9._-]{0,60}){1,4}$")
CHANNEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")

_pod_locks: dict[str, threading.Lock] = {}
_pod_locks_guard = threading.Lock()
_build_lock = threading.Lock()  # one docker build at a time on this node (Agents queue; same Agent is serial anyway)


def log(ev: str, **kw) -> None:
    print(json.dumps({"t": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "ev": ev, **kw}, ensure_ascii=False), flush=True)


def ctr(*args: str, **kw) -> subprocess.CompletedProcess:
    return subprocess.run([CTR, "--address", CTRD_SOCK, "-n", "k8s.io", *args], capture_output=True, **kw)


def container_of(namespace: str, pod: str) -> str:
    """containerd id of the pod's "main" container (CRI labels), or ""."""
    flt = (f'labels."io.kubernetes.pod.namespace"=={namespace},labels."io.kubernetes.pod.name"=={pod},'
           f'labels."io.kubernetes.container.name"==main')
    r = ctr("containers", "ls", "-q", flt, text=True, timeout=20)
    ids = [x for x in r.stdout.split() if re.match(r"^[0-9a-f]{64}$", x)]
    # several ids only if the container restarted; the running one is the one runsc knows
    for cid in ids:
        st = subprocess.run([RUNSC, f"--root={RUNSC_ROOT}", "state", cid], capture_output=True, text=True, timeout=20)
        if st.returncode == 0 and json.loads(st.stdout or "{}").get("status") == "running":
            return cid
    return ""


OWNER_LABEL = os.environ.get("SANDBOX_LABEL_PREFIX", "agent-sandbox/") + "owner"
# OCI label namespace of the per-owner images this helper builds (records base image + packages)
IMAGE_LABEL_NS = os.environ.get("SANDBOX_IMAGE_LABEL_NS", "org.agent-sandbox")
OWNER_RE = re.compile(r"^[a-z][a-z0-9-]{0,11}:[A-Za-z0-9](?:[A-Za-z0-9_.-]{0,48}[A-Za-z0-9])?$")
AGENT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,80}$")


def pod_owner(namespace: str, pod: str) -> str | None:
    """The Pod's owner label value (``kind.id``) as containerd recorded it on the pod sandbox; None if not found."""
    flt = (f'labels."io.kubernetes.pod.namespace"=={namespace},labels."io.kubernetes.pod.name"=={pod},'
           f'labels."io.cri-containerd.kind"==sandbox')
    r = ctr("containers", "ls", "-q", flt, text=True, timeout=20)
    for sid in [x for x in r.stdout.split() if re.match(r"^[0-9a-f]{64}$", x)]:
        info = ctr("containers", "info", sid, text=True, timeout=20)
        try:
            labels = json.loads(info.stdout or "{}").get("Labels") or {}
        except ValueError:
            continue
        return str(labels.get(OWNER_LABEL, ""))
    return None


def owner_dir(req: dict) -> str | None:
    """<agent-data>/owners/<kind>/<id> (or the legacy <agent-data>/<agent>) for {"owner"} / {"agent"}; None if bad."""
    who = str(req.get("owner") or "")
    if who:
        if not OWNER_RE.match(who):
            return None
        kind, _, ident = who.partition(":")
    else:
        kind, ident = "agent", str(req.get("agent", ""))
        if not AGENT_NAME_RE.match(ident):
            return None
    new = os.path.join(AGENT_DATA, "owners", kind, ident)
    if os.path.isdir(new) and not os.path.islink(new):
        return new
    old = os.path.join(AGENT_DATA, ident)
    if kind == "agent" and os.path.isdir(old) and not os.path.islink(old):
        return old
    return new


def op_install(req: dict) -> dict:
    ns, pod = str(req.get("namespace", "")), str(req.get("pod", ""))
    pkgs = [str(p) for p in req.get("pkgs") or []]
    if ns not in NAMESPACES:
        return {"ok": False, "error": f"namespace {ns!r} not served"}
    if not re.match(r"^[a-z0-9][a-z0-9-]{0,62}$", pod):
        return {"ok": False, "error": "bad pod name"}
    if not pkgs or len(pkgs) > 50 or not all(PKG_RE.match(p) for p in pkgs):
        return {"ok": False, "error": "bad package list"}
    want = str(req.get("owner") or "")
    if want:
        if not OWNER_RE.match(want):
            return {"ok": False, "error": "bad owner"}
        got = pod_owner(ns, pod)
        if got != want.replace(":", ".", 1):
            log("install_refused", pod=pod, owner=want, pod_owner=got)
            return {"ok": False, "error": "card sandbox does not belong to this owner"}
    cid = container_of(ns, pod)
    if not cid:
        return {"ok": False, "error": "card sandbox not found or not running"}
    with _pod_locks_guard:
        lk = _pod_locks.setdefault(pod, threading.Lock())
    t0 = time.time()
    if not lk.acquire(blocking=False):  # the scheduler already refuses this; never queue
        return {"ok": False, "busy": True, "error": "another install is still running in this card sandbox"}
    try:
        r = subprocess.run([RUNSC, f"--root={RUNSC_ROOT}", "exec", "--user", "0:0",
                            "--env", "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
                            "--env", "HOME=/root", "--env", "DEBIAN_FRONTEND=noninteractive", "--env", "LANG=C.UTF-8",
                            # the Pod env points the loader at the Agent env (/agent/env/sys/usr/lib...): never for root
                            "--env", "LD_LIBRARY_PATH=", "--env", "LD_PRELOAD=", "--env", "PYTHONPATH=",
                            "--cwd", "/", cid, "/usr/local/sbin/agent-sys-apply", "install", *pkgs],
                           capture_output=True, text=True, timeout=INSTALL_TIMEOUT)
    finally:
        lk.release()
    res = _last_json(r.stdout) or {"ok": False, "installed": {}}
    res.update({"rc": r.returncode, "stderr": r.stderr[-1500:], "secs": round(time.time() - t0, 1)})
    if r.returncode != 0:
        res["ok"] = False
    with _pod_locks_guard:
        _pod_locks.pop(pod, None) if not lk.locked() else None
    log("install", pod=pod, pkgs=pkgs, ok=res.get("ok"), secs=res["secs"], installed=res.get("installed"))
    return res


def _last_json(text: str) -> dict | None:
    for line in reversed((text or "").splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                return json.loads(line)
            except ValueError:
                continue
    return None


class _UnixHTTP(http.client.HTTPConnection):
    def __init__(self, path: str, timeout: float):
        super().__init__("localhost", timeout=timeout)
        self._path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self._path)


def docker(method: str, path: str, body: bytes | None = None, headers: dict | None = None, timeout: float = 120):
    c = _UnixHTTP(DOCKER_SOCK, timeout)
    c.request(method, path, body=body, headers=headers or {})
    return c, c.getresponse()


def op_build(req: dict) -> dict:
    src, ref = str(req.get("from", "")), str(req.get("ref", ""))
    pkgs = [str(p) for p in req.get("pkgs") or []]
    keep = [str(k) for k in req.get("keep") or [] if k]
    if not FROM_RE.match(src) or not REF_RE.match(ref) or not pkgs or not all(PKG_RE.match(p) for p in pkgs):
        return {"ok": False, "error": "bad build request"}
    dockerfile = (f"FROM {src}\nUSER root\n"
                  f"LABEL {IMAGE_LABEL_NS}.agent-sys.from=\"{src}\" {IMAGE_LABEL_NS}.agent-sys.pkgs=\"{' '.join(pkgs)}\"\n"
                  f"RUN /usr/local/sbin/agent-sys-apply --build install {' '.join(pkgs)}\n"
                  "USER 10000:10000\n").encode()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        ti = tarfile.TarInfo("Dockerfile")
        ti.size = len(dockerfile)
        ti.mtime = int(time.time())
        tf.addfile(ti, io.BytesIO(dockerfile))
    t0 = time.time()
    with _build_lock:
        q = urllib.parse.urlencode({"t": ref, "rm": "1", "forcerm": "1", "pull": "0", "nocache": "0"})
        conn, resp = docker("POST", f"/build?{q}", buf.getvalue(), {"Content-Type": "application/x-tar"}, BUILD_TIMEOUT)
        out, err, image_id = [], "", ""
        try:
            for raw in resp:
                try:
                    m = json.loads(raw)
                except ValueError:
                    continue
                if m.get("stream"):
                    out.append(m["stream"])
                if m.get("error"):
                    err = m["error"]
                if (m.get("aux") or {}).get("ID"):
                    image_id = m["aux"]["ID"]
        finally:
            conn.close()
        t_build = time.time() - t0
        text = "".join(out)
        inner = _last_json(text.replace("\r", "\n")) or {}
        if resp.status != 200 or err or not image_id:
            log("build_failed", ref=ref, frm=src, pkgs=pkgs, error=err[-500:], secs=round(t_build, 1))
            return {"ok": False, "error": (err or f"docker build HTTP {resp.status}")[-1200:], "log": text[-2000:]}
        # docker save | k3s ctr import (k3s has its own containerd: the Pod spec uses imagePullPolicy Never)
        t1 = time.time()
        conn, resp = docker("GET", f"/images/{urllib.parse.quote(ref, safe='')}/get", timeout=BUILD_TIMEOUT)
        try:
            p = subprocess.Popen([CTR, "--address", CTRD_SOCK, "-n", "k8s.io", "images", "import", "-"],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            assert p.stdin is not None
            while True:
                chunk = resp.read(1 << 20)
                if not chunk:
                    break
                p.stdin.write(chunk)
            p.stdin.close()
            imp_out, imp_err = p.communicate(timeout=600)
        finally:
            conn.close()
        if p.returncode != 0:
            return {"ok": False, "error": "k3s import failed: " + imp_err.decode(errors="replace")[-600:]}
        ctr("images", "label", ref, "io.cri-containerd.pinned=pinned", timeout=60)
        t_import = time.time() - t1
    removed = gc_agent_images(ref, keep)
    log("built", ref=ref, frm=src, pkgs=pkgs, build_s=round(t_build, 1), import_s=round(t_import, 1), removed=removed)
    return {"ok": True, "ref": ref, "image_id": image_id, "installed": inner.get("installed", {}),
            "build_s": round(t_build, 1), "import_s": round(t_import, 1), "removed": removed}


def gc_agent_images(ref: str, keep: list[str]) -> list[str]:
    """Drop this Agent's images (same repository as ref) that are neither ref nor in keep, from Docker and k3s."""
    repo = ref.rsplit(":", 1)[0]
    keep_set = {ref, *keep}
    gone = []
    r = ctr("images", "ls", "-q", text=True, timeout=30)
    for name in r.stdout.split():
        if name.rsplit(":", 1)[0] == repo and name not in keep_set:
            ctr("images", "rm", name, timeout=60)
            gone.append(name)
    try:
        conn, resp = docker("GET", "/images/json?" + urllib.parse.urlencode({"filters": json.dumps({"reference": [repo]})}))
        imgs = json.loads(resp.read() or b"[]")
        conn.close()
        for im in imgs:
            for tag in im.get("RepoTags") or []:
                if tag.rsplit(":", 1)[0] == repo and tag not in keep_set:
                    c2, r2 = docker("DELETE", f"/images/{urllib.parse.quote(tag, safe='')}")
                    r2.read()
                    c2.close()
                    if tag not in gone:
                        gone.append(tag)
    except OSError:
        pass
    return gone


def op_has(req: dict) -> dict:
    """Is this Agent image in k3s's containerd? (a node rebuilt / cold-started / pruned loses them)"""
    ref = str(req.get("ref", ""))
    if not REF_RE.match(ref):
        return {"ok": False, "error": "bad ref"}
    r = ctr("images", "ls", "-q", f"name=={ref}", text=True, timeout=20)
    if r.returncode != 0:
        return {"ok": False, "error": (r.stderr or "ctr images ls failed")[-300:]}
    return {"ok": True, "present": ref in r.stdout.split()}


# ---- read-only image by channel ------------------------------------------------------------------------
_bundle_locks: dict[str, threading.Lock] = {}
_bundle_recent: dict[str, tuple[float, str]] = {}   # "<repo>:<channel>" -> (resolved at, digest)


def _bundle_state() -> dict:
    try:
        with open(BUNDLE_STATE) as f:
            st = json.load(f)
        return st if isinstance(st, dict) else {}
    except (OSError, ValueError):
        return {}


def _bundle_state_put(key: str, digest: str) -> dict:
    st = _bundle_state()
    rec = st.get(key) if isinstance(st.get(key), dict) else {}
    hist = [d for d in rec.get("history", []) if d != digest][: max(BUNDLE_KEEP - 1, 0)]
    st[key] = {"digest": digest, "at": int(time.time()), "history": [digest] + hist}
    os.makedirs(os.path.dirname(BUNDLE_STATE), mode=0o700, exist_ok=True)
    tmp = BUNDLE_STATE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f, indent=1)
    os.replace(tmp, BUNDLE_STATE)
    return st[key]


def _present(ref: str) -> str:
    """Digest of image ``ref`` in k3s's containerd, or ""."""
    r = ctr("images", "ls", f"name=={ref}", text=True, timeout=20)
    for line in (r.stdout or "").splitlines()[1:]:
        cols = line.split()
        if len(cols) >= 3 and cols[0] == ref and DIGEST_RE.match(cols[2]):
            return cols[2]
    return ""


def _unpin_old(repo: str, keep: set) -> list[str]:
    """Pinned <repo>@<digest> names whose digest is not in keep lose the pin (the kubelet may then collect them)."""
    gone = []
    r = ctr("images", "ls", "-q", text=True, timeout=30)
    for name in (r.stdout or "").split():
        if name.startswith(repo + "@sha256:") and name.split("@", 1)[1] not in keep:
            ctr("images", "label", name, "io.cri-containerd.pinned=", timeout=30)
            gone.append(name.split("@", 1)[1][:19])
    return gone


def op_bundle(req: dict) -> dict:
    repo, channel = str(req.get("repo", "")), str(req.get("channel", ""))
    if not REPO_RE.match(repo) or not CHANNEL_RE.match(channel):
        return {"ok": False, "error": "bad bundle request"}
    if repo not in BUNDLE_REPOS:
        return {"ok": False, "error": f"bundle repository {repo!r} not served"}
    key = f"{repo}:{channel}"
    t0 = time.time()
    with _pod_locks_guard:
        lk = _bundle_locks.setdefault(key, threading.Lock())
    with lk:  # one pull per channel at a time; cards arriving together share one answer
        at, dig = _bundle_recent.get(key, (0.0, ""))
        if dig and time.time() - at < BUNDLE_TTL and _present(f"{repo}@{dig}"):
            return {"ok": True, "source": "registry", "digest": dig, "ref": f"{repo}@{dig}", "shared": True,
                    "secs": round(time.time() - t0, 3)}
        err = ""
        if not HOSTS_DIR or not os.path.isdir(HOSTS_DIR):
            err = "registry access not configured (SYS_REGISTRY_HOSTS_DIR)"
        else:
            try:
                r = ctr("images", "pull", "--hosts-dir", HOSTS_DIR, "--platform", "linux/amd64", key,
                        text=True, timeout=BUNDLE_PULL_TIMEOUT)
                if r.returncode != 0:
                    err = ((r.stderr or r.stdout or "").strip().splitlines() or ["pull failed"])[-1][-300:]
            except subprocess.TimeoutExpired:
                err = f"pull timed out after {BUNDLE_PULL_TIMEOUT:.0f}s"
        if not err:
            dig = _present(key)
            if not dig:
                err = "pulled, but the channel tag has no digest in containerd"
        if not err:
            ref = f"{repo}@{dig}"
            ctr("images", "tag", "--force", key, ref, timeout=30)
            ctr("images", "label", ref, "io.cri-containerd.pinned=pinned", timeout=30)
            if _present(ref) != dig:
                err = f"could not name {ref} in containerd"
        if not err:
            _bundle_state_put(key, dig)
            _bundle_recent[key] = (time.time(), dig)
            keep = {d for k, v in _bundle_state().items() if k.startswith(repo + ":") and isinstance(v, dict)
                    for d in v.get("history", [])}
            unpinned = _unpin_old(repo, keep)
            log("bundle", repo=repo, channel=channel, digest=dig, secs=round(time.time() - t0, 2), unpinned=unpinned)
            return {"ok": True, "source": "registry", "digest": dig, "ref": ref, "secs": round(time.time() - t0, 2)}
        last = (_bundle_state().get(key) or {}).get("digest", "")
        if last and DIGEST_RE.match(last) and _present(f"{repo}@{last}") == last:
            log("bundle_lkg", repo=repo, channel=channel, digest=last, error=err)
            return {"ok": True, "source": "lkg", "digest": last, "ref": f"{repo}@{last}", "warning": err,
                    "secs": round(time.time() - t0, 2)}
        log("bundle_failed", repo=repo, channel=channel, error=err)
        return {"ok": False, "error": err, "secs": round(time.time() - t0, 2)}


def op_fixown(req: dict, shared_base: str | None = None) -> dict:
    """Ownership back to the sandbox uid under the owner's env/, shared/ and home/. Walks by directory file descriptors
    (os.fwalk, never into a link) and changes each entry relative to its directory's descriptor without following it,
    so a directory swapped for a link while this runs (another run of the same owner) is never walked through.

    ``shared_base`` (in-process callers only, never from a request): the owner's directory on a shared data root,
    where shared/ and home/ then live; env/ stays under the local owner directory."""
    base = owner_dir(req)
    if base is None:
        return {"ok": False, "error": "bad owner"}
    fixed, seen = [], 0
    tops = [os.path.join(base, "env")] + [os.path.join(shared_base or base, sub) for sub in ("shared", "home")]
    if shared_base and os.path.islink(shared_base):
        tops = tops[:1]
    for top in tops:
        if os.path.islink(top) or not os.path.isdir(top):
            continue
        for root, dirs, files, dfd in os.fwalk(top, follow_symlinks=False):
            entries = [(None, os.fstat(dfd))] if root == top else []
            for name in dirs + files:
                try:
                    entries.append((name, os.stat(name, dir_fd=dfd, follow_symlinks=False)))
                except OSError:
                    continue
            for name, st in entries:
                seen += 1
                if st.st_uid == UID and st.st_gid == UID:
                    continue
                try:
                    if name is None:
                        os.fchown(dfd, UID, UID)
                    else:
                        os.chown(name, UID, UID, dir_fd=dfd, follow_symlinks=False)
                    if len(fixed) < 200:
                        p = root if name is None else os.path.join(root, name)
                        fixed.append({"path": os.path.relpath(p, base), "uid": st.st_uid})
                except OSError:
                    pass
    if fixed:
        log("fixown", owner=req.get("owner") or f"agent:{req.get('agent')}", fixed=len(fixed), sample=fixed[:5])
    return {"ok": True, "checked": seen, "fixed": len(fixed), "paths": fixed[:50]}


OPS = {"install": op_install, "build": op_build, "has": op_has, "fixown": op_fixown, "resolve-channel": op_bundle,
       "bundle": op_bundle}


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        try:
            req = json.loads(self.rfile.readline(65536) or b"{}")
            fn = OPS.get(req.get("op"))
            res = fn(req) if fn else {"ok": False, "error": "unknown op"}
        except subprocess.TimeoutExpired:
            res = {"ok": False, "error": "timeout"}
        except Exception as exc:  # noqa: BLE001
            res = {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:500]}
        try:
            self.wfile.write((json.dumps(res, ensure_ascii=False) + "\n").encode())
        except OSError:
            pass


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


def main() -> int:
    os.makedirs(os.path.dirname(SOCK), exist_ok=True)
    if os.path.exists(SOCK):
        os.unlink(SOCK)
    old = os.umask(0o177)
    srv = Server(SOCK, Handler)
    os.umask(old)
    os.chown(SOCK, UID, UID)  # only the scheduler (uid 10000) may connect
    os.chmod(SOCK, 0o600)
    log("listening", sock=SOCK, namespaces=sorted(NAMESPACES))
    with open("/tmp/healthy", "w") as f:
        f.write(str(int(time.time())))

    def beat():
        while True:
            time.sleep(10)
            ok = ctr("version", timeout=10).returncode == 0
            if ok:
                with open("/tmp/healthy", "w") as f:
                    f.write(str(int(time.time())))
    threading.Thread(target=beat, daemon=True).start()
    srv.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
