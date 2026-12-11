"""Per-run sandbox specification for the ``pod`` driver (and the ``docker`` driver's subset).

A :class:`SandboxSpec` describes ONE disposable Pod: image, runtime class, user, read-only root,
resources, host and emptyDir mounts, environment, labels and an optional deadline. Nothing here
talks to a cluster; :func:`pod_manifest` only renders the Pod JSON, so callers can test it offline
and compare it with what they created before.

Environment: only the names and values the caller puts in ``env`` reach the Pod. Names that look
like credentials (``*_TOKEN``, ``*_KEY``, ``*_SECRET``, ``*PASSWORD*``, ...) are refused unless the
caller lists them in ``secret_env`` (e.g. a short-lived per-run key it revokes afterwards). With
``env_allow`` set, every other name is dropped silently (an allowlist for values a caller passes
through from elsewhere). Pod env is stored in the cluster datastore: keep long-lived credentials out.
"""
from __future__ import annotations

import fnmatch
import re
import uuid
from dataclasses import dataclass, field

LABEL_PREFIX = "agent-sandbox/"
# Names that look like credentials; refused in ``env`` unless listed in ``secret_env``.
SECRET_ENV_GLOBS = ("*_TOKEN", "*TOKEN", "*_KEY", "*_KEYS", "*_SECRET", "*SECRET*", "*PASSWORD*",
                    "*_PASS", "*_PASSWD", "*CREDENTIAL", "*_AUTH")
_LABEL_VALUE_RE = re.compile(r"[^A-Za-z0-9._-]+")
_DNS_RE = re.compile(r"[^a-z0-9-]+")
_PATH_TYPES = ("Directory", "DirectoryOrCreate", "File", "FileOrCreate", "")
# label key: [DNS subdomain prefix "/"] name. The prefix is dot-separated non-empty labels of [a-z0-9-] that neither
# start nor end with "-", 253 characters in all (Kubernetes IsDNS1123Subdomain: no per-label length cap); the name is
# at most 63. Checked by _sel_key_ok.
_SEL_PREFIX_LABEL_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?")
_SEL_NAME_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]{0,61}[A-Za-z0-9])?")


def _sel_key_ok(k: str) -> bool:
    prefix, slash, name = k.rpartition("/")
    if slash and (not prefix or len(prefix) > 253
                  or not all(_SEL_PREFIX_LABEL_RE.fullmatch(p) for p in prefix.split("."))):
        return False
    return bool(_SEL_NAME_RE.fullmatch(name))

_SEL_VALUE_RE = re.compile(r"(?:[A-Za-z0-9](?:[A-Za-z0-9._-]{0,61}[A-Za-z0-9])?)?")
_TOLERATION_KEYS = frozenset({"key", "operator", "value", "effect", "tolerationSeconds"})


class AdmissionTimeout(RuntimeError):
    """Raised by a ``before_acquire`` hook that did not get its sandbox admitted in time."""


def label_value(value: str) -> str:
    """A Kubernetes label value (<= 63 chars of [A-Za-z0-9._-], alphanumeric at both ends)."""
    v = _LABEL_VALUE_RE.sub(".", str(value))[:63]
    return v.strip("._-")


def dns_name(text: str, max_len: int = 63) -> str:
    s = _DNS_RE.sub("-", str(text).lower()).strip("-")
    return (s[:max_len].strip("-")) or "sbx"


@dataclass(frozen=True)
class Mount:
    """One volume and its mount, in the order given.

    ``host`` set: a hostPath of ``host_type`` (Directory by default) at ``path``. ``config_map`` set: that
    ConfigMap of the namespace (read-only is the caller's ``read_only``). ``image`` set (0.5.0rc4): a
    Kubernetes image volume (an OCI image's filesystem, ``ImageVolume`` feature, k8s >= 1.33), always
    read-only, ``image_pull_policy`` IfNotPresent by default; ``sub_path`` mounts one directory of it.
    None of them: an emptyDir (``size_limit`` optional). ``read_only``: True/False write the
    ``readOnly`` key, None (default) leaves it out (= read-write). ``name`` defaults to ``vol-<index>``.
    """
    path: str
    host: str = ""
    read_only: bool | None = None
    host_type: str = "Directory"
    name: str = ""
    size_limit: str = ""
    config_map: str = ""
    image: str = ""
    image_pull_policy: str = "IfNotPresent"
    sub_path: str = ""

    @classmethod
    def empty_dir(cls, path: str, size_limit: str = "", *, name: str = "") -> "Mount":
        return cls(path=path, size_limit=size_limit, name=name)

    def __post_init__(self):
        if not self.path.startswith("/"):
            raise ValueError(f"mount path must be absolute: {self.path!r}")
        if self.host and not self.host.startswith("/"):
            raise ValueError(f"host path must be absolute: {self.host!r}")
        if self.host_type not in _PATH_TYPES:
            raise ValueError(f"unknown hostPath type {self.host_type!r}")
        if self.size_limit and (self.host or self.config_map):
            raise ValueError("size_limit applies to emptyDir mounts only")
        if self.host and self.config_map:
            raise ValueError("a mount is a hostPath or a ConfigMap, not both")
        if self.image:
            if self.host or self.config_map or self.size_limit:
                raise ValueError("an image mount is not also a hostPath, ConfigMap or emptyDir")
            if self.read_only is False:
                raise ValueError("an image mount is always read-only")
            if self.image_pull_policy not in ("IfNotPresent", "Never", "Always"):
                raise ValueError(f"unknown image pull policy {self.image_pull_policy!r}")
            object.__setattr__(self, "read_only", True)
        if self.sub_path:
            if not self.image:
                raise ValueError("sub_path applies to image mounts only")
            parts = self.sub_path.split("/")
            if self.sub_path.startswith("/") or any(p in ("", ".", "..") for p in parts):
                raise ValueError(f"sub_path must be a relative path inside the image: {self.sub_path!r}")


@dataclass(frozen=True)
class SandboxSpec:
    """What one disposable Pod looks like. Only ``image`` is required.

    Labels: ``owner`` (who the persistent data belongs to, e.g. ``"agent:alice"``), ``run`` (this
    run's id) and ``elastic`` become ``<label_prefix>owner|run|elastic``; the Sandbox adds
    ``<prefix>app`` and ``<prefix>session``. Values are sanitised to label syntax.
    ``labels``/``annotations`` add caller keys (annotations keep raw values).
    """
    image: str
    name: str = ""                       # Pod name; default <app>-<session>-<6 hex>
    runtime_class: str = "gvisor"        # "" = cluster default
    run_as: tuple = (10000, 10000)       # (uid, gid); fsGroup = gid unless fs_group is set
    fs_group: int | None = None
    read_only_root: bool = True
    drop_caps: bool = True
    image_pull_policy: str = "Never"     # the image must already be on the node by default
    command: tuple = ("sleep", "infinity")
    working_dir: str = ""
    resources: dict = field(default_factory=dict)
    mounts: tuple = ()
    env: dict = field(default_factory=dict)
    env_allow: frozenset | None = None
    secret_env: frozenset = frozenset()
    owner: str = ""
    run: str = ""
    elastic: bool = False
    labels: dict = field(default_factory=dict)
    annotations: dict = field(default_factory=dict)
    label_prefix: str = LABEL_PREFIX
    active_deadline_s: int | None = None  # cluster-side backstop (Pod activeDeadlineSeconds)
    termination_grace_s: int | None = None
    container: str = "main"
    # Off by default (0.5.0rc2); for images that need them, e.g. a rootless BuildKit whose newuidmap is setuid:
    allow_privilege_escalation: bool = False
    add_caps: tuple = ()                  # capabilities added back after drop ALL (e.g. ("SETUID", "SETGID"))
    seccomp: str = ""                     # seccompProfile.type, e.g. "Unconfined" / "RuntimeDefault"; "" = leave out
    apparmor: str = ""                    # appArmorProfile.type; "" = leave out
    omit_fs_group: bool = False           # leave fsGroup out (an fsGroup makes emptyDirs setgid)
    readiness_probe: dict = field(default_factory=dict)  # container readinessProbe, verbatim
    # Placement (0.5.0rc6): which node(s) may run this Pod. The caller decides which host (e.g. its own stickiness
    # policy); the SDK only renders. node_selector: label -> value; tolerations: verbatim Kubernetes tolerations.
    node_selector: dict = field(default_factory=dict)
    tolerations: tuple = ()

    def __post_init__(self):
        if not self.image:
            raise ValueError("SandboxSpec needs an image")
        if len(self.run_as) != 2 or int(self.run_as[0]) == 0:
            raise ValueError(f"run_as must be a non-root (uid, gid), got {self.run_as!r}")
        if self.omit_fs_group and self.fs_group is not None:
            raise ValueError("omit_fs_group and fs_group are exclusive")
        for cap in self.add_caps:
            if not re.fullmatch(r"[A-Z][A-Z_]{1,31}", str(cap)):
                raise ValueError(f"bad capability name {cap!r}")
        if not self.label_prefix.endswith("/"):
            raise ValueError("label_prefix must end with '/'")
        names = [m.name for m in self.mounts if m.name]
        if len(names) != len(set(names)):
            raise ValueError("mount names must be unique")
        for k, v in self.node_selector.items():
            if not (isinstance(k, str) and isinstance(v, str) and _sel_key_ok(k)
                    and _SEL_VALUE_RE.fullmatch(v)):
                raise ValueError(f"bad node_selector entry {k!r}: {v!r}")
        for t in self.tolerations:
            if not isinstance(t, dict) or not set(t) <= _TOLERATION_KEYS:
                raise ValueError(f"bad toleration {t!r}")
        bad = self.refused_env()
        if bad:
            raise ValueError(f"credential-like env names refused (list them in secret_env to allow): {bad}")

    # ---- environment -------------------------------------------------------------------------
    def _secretish(self, name: str) -> bool:
        return any(fnmatch.fnmatchcase(name.upper(), g) for g in SECRET_ENV_GLOBS)

    def refused_env(self) -> list[str]:
        return sorted(k for k in self.env if k not in self.secret_env and self._secretish(k)
                      and (self.env_allow is None or k in self.env_allow))

    def pod_env(self) -> dict[str, str]:
        """The variables that reach the Pod (allowlist applied), as str values."""
        out = {}
        for k, v in self.env.items():
            if not isinstance(v, str) or not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", k):
                continue
            if self.env_allow is not None and k not in self.env_allow:
                continue
            out[k] = v
        return out

    # ---- labels ------------------------------------------------------------------------------
    def standard_labels(self, app: str, session: str) -> dict[str, str]:
        p = self.label_prefix
        lab = {f"{p}app": label_value(app), f"{p}session": label_value(session)}
        if self.owner:
            lab[f"{p}owner"] = label_value(self.owner)
        if self.run:
            lab[f"{p}run"] = label_value(self.run)
        if self.elastic:
            lab[f"{p}elastic"] = "true"
        lab.update({k: label_value(v) for k, v in self.labels.items()})
        return {k: v for k, v in lab.items() if v}

    def standard_annotations(self) -> dict[str, str]:
        return {k: str(v) for k, v in self.annotations.items()}

    def pod_name(self, app: str, session: str) -> str:
        if self.name:
            return dns_name(self.name, 63)
        return dns_name(f"{dns_name(app, 20)}-{dns_name(session, 30)}-{uuid.uuid4().hex[:6]}", 63)


def pod_manifest(spec: SandboxSpec, *, name: str, namespace: str, labels: dict,
                 annotations: dict | None = None) -> dict:
    """Render the Pod JSON for ``spec`` (no cluster access)."""
    volumes, mounts = [], []
    for i, m in enumerate(spec.mounts):
        vname = m.name or f"vol-{i}"
        if m.host:
            hp = {"path": m.host}
            if m.host_type:
                hp["type"] = m.host_type
            volumes.append({"name": vname, "hostPath": hp})
        elif m.config_map:
            volumes.append({"name": vname, "configMap": {"name": m.config_map}})
        elif m.image:
            volumes.append({"name": vname, "image": {"reference": m.image, "pullPolicy": m.image_pull_policy}})
        else:
            volumes.append({"name": vname, "emptyDir": {"sizeLimit": m.size_limit} if m.size_limit else {}})
        vm = {"name": vname, "mountPath": m.path}
        if m.read_only is not None:
            vm["readOnly"] = bool(m.read_only)
        if m.sub_path:
            vm["subPath"] = m.sub_path
        mounts.append(vm)
    uid, gid = int(spec.run_as[0]), int(spec.run_as[1])
    csc: dict = {"allowPrivilegeEscalation": bool(spec.allow_privilege_escalation),
                 "readOnlyRootFilesystem": bool(spec.read_only_root)}
    if spec.drop_caps or spec.add_caps:
        caps: dict = {"drop": ["ALL"]} if spec.drop_caps else {}
        if spec.add_caps:
            caps["add"] = [str(c) for c in spec.add_caps]
        csc["capabilities"] = caps
    if spec.seccomp:
        csc["seccompProfile"] = {"type": spec.seccomp}
    if spec.apparmor:
        csc["appArmorProfile"] = {"type": spec.apparmor}
    container: dict = {"name": spec.container, "image": spec.image}
    if spec.image_pull_policy:
        container["imagePullPolicy"] = spec.image_pull_policy
    if spec.command:
        container["command"] = list(spec.command)
    if spec.working_dir:
        container["workingDir"] = spec.working_dir
    container["env"] = [{"name": k, "value": v} for k, v in sorted(spec.pod_env().items())]
    if spec.readiness_probe:
        container["readinessProbe"] = dict(spec.readiness_probe)
    if spec.resources:
        container["resources"] = spec.resources
    container["securityContext"] = csc
    container["volumeMounts"] = mounts
    meta: dict = {"name": name, "namespace": namespace, "labels": dict(labels)}
    if annotations:
        meta["annotations"] = dict(annotations)
    pod_spec: dict = {}
    if spec.runtime_class:
        pod_spec["runtimeClassName"] = spec.runtime_class
    pod_spec.update({
        "restartPolicy": "Never", "automountServiceAccountToken": False, "enableServiceLinks": False,
        "securityContext": {"runAsNonRoot": True, "runAsUser": uid, "runAsGroup": gid,
                            "fsGroup": gid if spec.fs_group is None else int(spec.fs_group)},
    })
    if spec.omit_fs_group:
        del pod_spec["securityContext"]["fsGroup"]
    if spec.active_deadline_s:
        pod_spec["activeDeadlineSeconds"] = int(spec.active_deadline_s)
    if spec.termination_grace_s is not None:
        pod_spec["terminationGracePeriodSeconds"] = int(spec.termination_grace_s)
    if spec.node_selector:
        pod_spec["nodeSelector"] = dict(spec.node_selector)
    if spec.tolerations:
        pod_spec["tolerations"] = [dict(t) for t in spec.tolerations]
    pod_spec["containers"] = [container]
    pod_spec["volumes"] = volumes
    return {"apiVersion": "v1", "kind": "Pod", "metadata": meta, "spec": pod_spec}
