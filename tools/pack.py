#!/usr/bin/env python3
"""Pack the SDK and the platform services as two versioned, reproducible tarballs from one git commit.

    python3 tools/pack.py [--ref HEAD] [--out dist/]

writes
    dist/shas-sdk-<sdk version>.tar.gz            self_hosted_agent_sandbox/ + LICENSE   (version: pyproject.toml)
    dist/shas-platform-<platform version>.tar.gz  sandbox_platform/ + LICENSE            (version: platform/VERSION)
    dist/SHA256SUMS
    dist/SOURCE.json                              {"commit", "sdk": {...}, "platform": {...}}

The files come from ``git archive <ref>`` (never the work tree), entries are sorted, owner 0:0, mtime = the commit
time, modes 0644/0755, gzip header without a name or time: the same commit always gives byte-identical tarballs, so a
consumer can pin them by sha256 and anyone can rebuild them. Tests and the CI files are not in the tarballs.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import pathlib
import re
import subprocess
import sys
import tarfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
PARTS = {
    # name: (archive root, source dir in the repo)
    "sdk": ("self_hosted_agent_sandbox", "src/self_hosted_agent_sandbox"),
    "platform": ("sandbox_platform", "platform"),
}
SKIP = re.compile(r"(^|/)(tests|__pycache__)(/|$)|\.pyc$")


def git_bytes(*a: str) -> bytes:
    return subprocess.run(["git", "-C", str(ROOT), *a], capture_output=True, check=True).stdout


def git(*a: str) -> str:
    return git_bytes(*a).decode().strip()


def versions(ref: str) -> dict[str, str]:
    pyproject = git("show", f"{ref}:pyproject.toml")
    m = re.search(r'^version\s*=\s*"([^"]+)"', pyproject, re.M)
    if not m:
        raise SystemExit("pyproject.toml: no version")
    sdk = m.group(1)
    plat = git("show", f"{ref}:platform/VERSION").strip()
    if not re.fullmatch(r"\d+\.\d+\.\d+(?:(?:a|b|rc)\d+)?", plat):
        raise SystemExit(f"platform/VERSION: bad version {plat!r}")
    return {"sdk": sdk, "platform": plat}


def members(ref: str) -> dict[str, tuple[bytes, int]]:
    """path -> (content, mode) of every file at ref (from git archive)."""
    raw = git_bytes("archive", "--format=tar", ref)
    out = {}
    with tarfile.open(fileobj=io.BytesIO(raw)) as tf:
        for m in tf.getmembers():
            fh = tf.extractfile(m) if m.isfile() else None
            if fh is not None:
                out[m.name] = (fh.read(), m.mode)
    return out


def pack(files: dict[str, tuple[bytes, int]], root: str, src: str, mtime: int) -> bytes:
    sel = {}
    for path, (data, mode) in files.items():
        if path.startswith(src + "/") and not SKIP.search(path[len(src) + 1:]):
            sel[f"{root}/{path[len(src) + 1:]}"] = (data, mode)
    sel[f"{root}/LICENSE"] = files["LICENSE"]
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tf:
        for d in sorted({"/".join(p.split("/")[:i]) for p in sel for i in range(1, p.count("/") + 1)}):
            ti = tarfile.TarInfo(d)
            ti.type, ti.mode, ti.mtime = tarfile.DIRTYPE, 0o755, mtime
            tf.addfile(ti)
        for path in sorted(sel):
            data, mode = sel[path]
            ti = tarfile.TarInfo(path)
            ti.size, ti.mtime = len(data), mtime
            ti.mode = 0o755 if mode & 0o111 else 0o644
            tf.addfile(ti, io.BytesIO(data))
    gz = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=gz, mtime=0, compresslevel=9) as g:
        g.write(buf.getvalue())
    return gz.getvalue()


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ref", default="HEAD")
    ap.add_argument("--out", default=str(ROOT / "dist"))
    a = ap.parse_args(argv)
    commit = git("rev-parse", f"{a.ref}^{{commit}}")
    mtime = int(git("show", "-s", "--format=%ct", commit))
    vers, files = versions(commit), members(commit)
    out = pathlib.Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    source: dict[str, object] = {"commit": commit}
    sums = []
    for name, (root, src) in PARTS.items():
        fn = f"shas-{name}-{vers[name]}.tar.gz"
        data = pack(files, root, src, mtime)
        (out / fn).write_bytes(data)
        h = hashlib.sha256(data).hexdigest()
        sums.append(f"{h}  {fn}")
        source[name] = {"version": vers[name], "file": fn, "sha256": h, "root": root}
        print(f"{fn} {h}")
    (out / "SHA256SUMS").write_text("\n".join(sums) + "\n")
    (out / "SOURCE.json").write_text(json.dumps(source, indent=1) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
