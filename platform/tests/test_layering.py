"""Gate for platform/: self-contained, caller-neutral, no deployment in the code (offline, AST + text).

  1. imports: a platform module imports only the standard library, other platform modules (platform/ and
     platform/owners/ are flat module directories), and the SDK ``self_hosted_agent_sandbox``; an optional deployment
     compatibility module (``owner_helper_compat``) is imported lazily and may be absent.
  2. the platform does not know its callers: no identifier, string or op name (docstrings and comments excluded)
     names a particular agent product, orchestrator or memory service. Words are matched whole after splitting on
     _ - . / and camelCase ("pip", "spin", "api" pass). Whatever a caller needs it passes in (store layouts, protected
     command names, the variables that carry its run key, refusal wording).
  3. no deployment: no private address, personal domain or task-tracker id anywhere in platform/ (code, docstrings and
     comments). Deployment values come from SANDBOX_* / SYS_* / OWNER_* environment variables.
"""
from __future__ import annotations

import ast
import os
import pathlib
import re
import sys
import unittest

PLAT = pathlib.Path(__file__).resolve().parent.parent
STDLIB = set(getattr(sys, "stdlib_module_names", ())) | {"__future__"}
SDK = {"self_hosted_agent_sandbox"}
OPTIONAL = {"owner_helper_compat"}
FORBIDDEN_WORDS = {"pi", "multica", "hindsight", "skillhub", "skill", "skills", "hermes", "codex", "claude",
                   "curator", "retro", "retrospective", "gitea"}
DEPLOYMENT_RE = re.compile(
    r"192\.168\.|\b10\.\d+\.\d+\.\d+\b|\b172\.(1[6-9]|2\d|3[01])\.\d+|"
    r"\bt_[0-9a-f]{8}\b|\bLAB-\d|\bAI-\d"
    # A deployment adds its own names (hosts, domains, org) without publishing them.
    + (("|" + os.environ["SHAS_LAYERING_EXTRA_RE"]) if os.environ.get("SHAS_LAYERING_EXTRA_RE") else ""))


def sources(plat: pathlib.Path):
    """Python files of platform/, including the extension-less in-sandbox tools (agent-env)."""
    for f in sorted(plat.rglob("*")):
        if not f.is_file() or "__pycache__" in f.parts or "tests" in f.relative_to(plat).parts:
            continue
        if f.suffix == ".py" or (not f.suffix and f.read_bytes()[:40].startswith(b"#!/usr/bin/env python")):
            yield f


def code_strings(tree: ast.AST):
    doc_ids = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
                doc_ids.add(id(first.value))
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in doc_ids:
            yield node


def words(text: str) -> set[str]:
    out = set()
    for part in re.split(r"[^A-Za-z0-9]+", text):
        out.update(w.lower() for w in re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|[0-9]+", part))
    return out


def check_imports(plat: pathlib.Path) -> list[str]:
    own = {f.stem for f in sources(plat)}
    bad = []
    for f in sources(plat):
        tree = ast.parse(f.read_text(encoding="utf-8"), str(f))
        for node in ast.walk(tree):
            mods = []
            if isinstance(node, ast.Import):
                mods = [a.name.split(".")[0] for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                mods = [node.module.split(".")[0]]
            for m in mods:
                if m not in STDLIB | own | SDK | OPTIONAL:
                    bad.append(f"{f.relative_to(plat.parent)}:{node.lineno}: imports {m}")
    return bad


def check_wording(plat: pathlib.Path) -> list[str]:
    bad = []
    for f in sources(plat):
        tree = ast.parse(f.read_text(encoding="utf-8"), str(f))
        seen = set()
        for c in code_strings(tree):
            hit = words(str(c.value)) & FORBIDDEN_WORDS
            if hit:
                seen.add((c.lineno, f"string {str(c.value)[:60]!r}", tuple(sorted(hit))))
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.Name):
                names = [node.id]
            elif isinstance(node, ast.Attribute):
                names = [node.attr]
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names = [node.name]
            elif isinstance(node, ast.arg):
                names = [node.arg]
            elif isinstance(node, ast.keyword) and node.arg:
                names = [node.arg]
            elif isinstance(node, ast.alias):
                names = [node.name] + ([node.asname] if node.asname else [])
            for n in names:
                hit = words(n) & FORBIDDEN_WORDS
                if hit:
                    seen.add((node.lineno, f"name {n!r}", tuple(sorted(hit))))
        bad += [f"{f.relative_to(plat.parent)}:{ln}: {what} names a caller ({', '.join(h)})" for ln, what, h in sorted(seen)]
    return bad


def check_deployment(plat: pathlib.Path) -> list[str]:
    bad = []
    for f in sorted(plat.rglob("*")):
        if not f.is_file() or "__pycache__" in f.parts or f.suffix in (".jar", ".pyc", ".class"):
            continue
        if "tests" in f.relative_to(plat).parts and f.name == "test_layering.py":
            continue  # the patterns themselves
        try:
            text = f.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        for i, line in enumerate(text.splitlines(), 1):
            m = DEPLOYMENT_RE.search(line)
            if m:
                bad.append(f"{f.relative_to(plat.parent)}:{i}: deployment-specific {m.group(0)!r}")
    return bad


class Gate(unittest.TestCase):
    def test_imports(self):
        self.assertEqual(check_imports(PLAT), [])

    def test_wording(self):
        self.assertEqual(check_wording(PLAT), [])

    def test_deployment(self):
        self.assertEqual(check_deployment(PLAT), [])

    def test_rules_fire(self):
        import tempfile
        d = pathlib.Path(tempfile.mkdtemp()) / "platform"
        (d / "owners").mkdir(parents=True)
        (d / "a.py").write_text('import requests\nX = "http://192.168.0.10:8080"\nrealm = "pi-scheduler"\n')
        (d / "owners" / "b.py").write_text('def keep_hindsight_bank(x):\n    return 1\n# see t_0123abcd\n')
        (d / "ok.py").write_text('"""Talks about any agent in prose."""\nimport json, os\nPIP = "pip install spin"\n'
                                 'C = os.environ.get("SANDBOX_PKG_CACHE", "")\n')
        s = "\n".join(check_imports(d) + check_wording(d) + check_deployment(d))
        for needle in ("a.py:1: imports requests", "a.py:3: string 'pi-scheduler'", "b.py:1: name 'keep_hindsight_bank'",
                       "a.py:2: deployment-specific '192.168.'", "b.py:3: deployment-specific 't_0123abcd'"):
            self.assertIn(needle, s)
        self.assertNotIn("ok.py", s)


if __name__ == "__main__":
    unittest.main()
