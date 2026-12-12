"""Who persistent sandbox data belongs to: ``owner=<kind>:<id>``.

The env volume, shared area, Maven/Gradle tails, system package list + own image and the cold store used to be keyed on
an Agent name. They are not tied to one orchestrator: a Temporal job (``temporal:ci-build``) or any other caller can own
them too. An Agent is the owner ``agent:<name>``.

Layout under <agent-data>:
  owners/<kind>/<id>/          everything of that owner (env/, env-state/, shared/, m2-tail/, ... plus, for Agents,
                               the adapter's own parts: git stores, cards/, ...)
  <id> -> owners/agent/<id>    for kind ``agent`` only: relative symlink left by owner_migrate.py so old paths (and
                               old images, probes, the host helper) keep working for one version
  _audit/                      shared audit logs (unchanged)

Pod label: ``<SANDBOX_LABEL_PREFIX>owner=<kind>.<id>`` (a label value cannot hold ':'; kinds never contain '.').
"""
from __future__ import annotations

import os
import pathlib
import re
from dataclasses import dataclass

# Standard label prefix of the sandboxes (same default as the SDK; a deployment sets SANDBOX_LABEL_PREFIX).
LABEL_PREFIX = os.environ.get("SANDBOX_LABEL_PREFIX", "agent-sandbox/")
LABEL = LABEL_PREFIX + "owner"
OWNERS_DIR = "owners"
AGENT = "agent"

# kind + "." + id must fit a label value (63 chars); kinds never contain '.' or ':'.
KIND_RE = re.compile(r"^[a-z][a-z0-9-]{0,11}$")
ID_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9_.-]{0,48}[A-Za-z0-9])?$")
# Top-level names under <agent-data> that are not legacy Agent dirs.
RESERVED = frozenset({OWNERS_DIR, "_audit", "_secrets", "_trash", "_depcache"})


@dataclass(frozen=True)
class Owner:
    kind: str
    id: str

    def __post_init__(self):
        if not KIND_RE.match(self.kind or ""):
            raise ValueError(f"bad owner kind {self.kind!r}")
        if not ID_RE.match(self.id or "") or self.id in RESERVED or self.id.startswith("_"):
            raise ValueError(f"bad owner id {self.id!r}")

    @property
    def key(self) -> str:
        return f"{self.kind}:{self.id}"

    @property
    def label_value(self) -> str:
        return f"{self.kind}.{self.id}"

    def __str__(self) -> str:
        return self.key

    def dir(self, data_root: str | os.PathLike) -> pathlib.Path:
        return pathlib.Path(data_root) / OWNERS_DIR / self.kind / self.id

    def legacy_dir(self, data_root: str | os.PathLike) -> pathlib.Path | None:
        return pathlib.Path(data_root) / self.id if self.kind == AGENT else None


def parse(text: str | Owner) -> Owner:
    """``kind:id`` or a bare Agent name (the scheduler's existing callers) -> Owner."""
    if isinstance(text, Owner):
        return text
    s = str(text or "").strip()
    if ":" in s:
        kind, _, ident = s.partition(":")
        return Owner(kind, ident)
    return Owner(AGENT, s)


def parse_label(value: str) -> Owner:
    """The Pod label form ``kind.id`` -> Owner (the id itself may contain '.')."""
    kind, sep, ident = str(value or "").partition(".")
    if not sep:
        raise ValueError(f"bad owner label {value!r}")
    return Owner(kind, ident)


def agent(name: str) -> Owner:
    return Owner(AGENT, name)


def resolve(data_root: str | os.PathLike, who: str | Owner, create: bool = True) -> pathlib.Path:
    """Directory of this owner's data.

    owners/<kind>/<id> when it exists (or when nothing exists yet and create=True). An Agent not migrated yet keeps its
    legacy real dir <data>/<id> (never moved here: owner_migrate.py does that, on an idle lab, with a backup).
    """
    o = parse(who)
    new = o.dir(data_root)
    if new.is_dir():
        return new
    old = o.legacy_dir(data_root)
    if old is not None and old.is_dir() and not old.is_symlink():
        return old
    if create:
        new.mkdir(parents=True, exist_ok=True)
        if old is not None and not old.exists() and not old.is_symlink():
            try:  # same compatibility link owner_migrate.py leaves: old paths work for new Agents too
                os.symlink(f"{OWNERS_DIR}/{o.kind}/{o.id}", old)
            except OSError:
                pass
    return new


def data_root_of(owner_dir: str | os.PathLike) -> pathlib.Path:
    """<agent-data> for an owner dir in either layout (owners/<kind>/<id> or legacy <id>)."""
    p = pathlib.Path(owner_dir)
    if p.parent.parent.name == OWNERS_DIR:
        return p.parent.parent.parent
    return p.parent


def label_selector(who: str | Owner) -> str:
    return f"{LABEL}={parse(who).label_value}"
