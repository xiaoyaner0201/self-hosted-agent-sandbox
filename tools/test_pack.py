"""tools/pack.py: two tarballs from one commit, byte-identical on a rebuild, nothing from the work tree (offline).

  * a temporary repository with a fake SDK and platform is committed; pack.py --ref HEAD writes
    shas-sdk-<pyproject version>.tar.gz and shas-platform-<platform/VERSION>.tar.gz, SHA256SUMS and SOURCE.json;
  * each tarball holds only its package directory (renamed to the import name) + LICENSE, no tests, no __pycache__;
    executables stay 0755, everything else 0644, owner 0:0, mtime = commit time;
  * running it again (or later, after touching the work tree) gives the same bytes;
  * a bad platform/VERSION is refused.
"""
from __future__ import annotations

import hashlib
import json
import pathlib
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest

PACK = pathlib.Path(__file__).resolve().parent / "pack.py"


def run(cwd, *a, check=True):
    return subprocess.run(list(a), cwd=cwd, capture_output=True, text=True, check=check)


class Pack(unittest.TestCase):
    def setUp(self):
        self.t = pathlib.Path(tempfile.mkdtemp())
        r = self.t / "repo"
        (r / "tools").mkdir(parents=True)
        shutil.copy(PACK, r / "tools" / "pack.py")
        (r / "pyproject.toml").write_text('[project]\nname = "x"\nversion = "1.2.3rc1"\n')
        (r / "LICENSE").write_text("license text\n")
        (r / "src" / "self_hosted_agent_sandbox").mkdir(parents=True)
        (r / "src" / "self_hosted_agent_sandbox" / "core.py").write_text("X = 1\n")
        (r / "platform" / "owners" / "tool").mkdir(parents=True)
        (r / "platform" / "tests").mkdir()
        (r / "platform" / "VERSION").write_text("0.1.0\n")
        (r / "platform" / "gateway.py").write_text("G = 1\n")
        (r / "platform" / "owners" / "tool" / "agent-env").write_text("#!/usr/bin/env python3\n")
        (r / "platform" / "owners" / "tool" / "agent-env").chmod(0o755)
        (r / "platform" / "tests" / "test_x.py").write_text("T = 1\n")
        for c in (["git", "init", "-q"], ["git", "add", "-A"],
                  ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "c"]):
            run(r, *c)
        self.repo = r

    def pack(self, out):
        return run(self.repo, sys.executable, "tools/pack.py", "--out", str(out))

    def test_two_tarballs_reproducible(self):
        self.pack(self.t / "a")
        src = json.loads((self.t / "a" / "SOURCE.json").read_text())
        self.assertEqual((src["sdk"]["file"], src["platform"]["file"]),
                         ("shas-sdk-1.2.3rc1.tar.gz", "shas-platform-0.1.0.tar.gz"))
        with tarfile.open(self.t / "a" / src["platform"]["file"]) as tf:
            files = {m.name: m for m in tf.getmembers() if m.isfile()}
            self.assertEqual(sorted(files), ["sandbox_platform/LICENSE", "sandbox_platform/VERSION",
                                             "sandbox_platform/gateway.py", "sandbox_platform/owners/tool/agent-env"])
            self.assertEqual(files["sandbox_platform/owners/tool/agent-env"].mode, 0o755)
            self.assertEqual(files["sandbox_platform/gateway.py"].mode, 0o644)
            self.assertEqual({(m.uid, m.gid) for m in files.values()}, {(0, 0)})
        with tarfile.open(self.t / "a" / src["sdk"]["file"]) as tf:
            self.assertEqual(sorted(m.name for m in tf.getmembers() if m.isfile()),
                             ["self_hosted_agent_sandbox/LICENSE", "self_hosted_agent_sandbox/core.py"])
        sums = (self.t / "a" / "SHA256SUMS").read_text()
        for part in ("sdk", "platform"):
            h = hashlib.sha256((self.t / "a" / src[part]["file"]).read_bytes()).hexdigest()
            self.assertIn(f"{h}  {src[part]['file']}", sums)
            self.assertEqual(h, src[part]["sha256"])
        (self.repo / "platform" / "gateway.py").write_text("changed in the work tree only\n")
        self.pack(self.t / "b")
        for f in ("SHA256SUMS", src["sdk"]["file"], src["platform"]["file"]):
            self.assertEqual((self.t / "a" / f).read_bytes(), (self.t / "b" / f).read_bytes(), f)

    def test_bad_platform_version(self):
        (self.repo / "platform" / "VERSION").write_text("latest\n")
        run(self.repo, "git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qam", "bad")
        p = run(self.repo, sys.executable, "tools/pack.py", "--out", str(self.t / "c"), check=False)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("bad version", p.stderr)


if __name__ == "__main__":
    unittest.main()
