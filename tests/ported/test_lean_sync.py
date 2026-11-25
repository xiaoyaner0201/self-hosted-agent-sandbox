"""Tests for the sync layer (now in core.py): memory-lean file sync.

No cluster: a fake ``kubectl`` runs every ``exec`` locally inside a separate root directory (the
"sandbox"), so host and sandbox are different trees with the same absolute paths, as in production.
Needs GNU tar/touch/xargs/find (Linux; the PR check sandbox has them). Run: python3 tests/test_lean_sync.py
"""
import os, pathlib, shutil, subprocess, sys, tempfile, textwrap, types

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from _shim import lean_sync, core, exec_output  # noqa: E402  (ported: SDK names, cases verbatim)
for tool in ('tar', 'touch', 'xargs', 'find'):
    out = subprocess.run([tool, '--version'], capture_output=True, text=True).stdout
    if 'GNU' not in out:
        print(f'SKIP: GNU {tool} required (found: {out.splitlines()[:1]})'); sys.exit(0)


tmp = pathlib.Path(tempfile.mkdtemp(prefix='lean-sync-'))
sbx_root = tmp / 'sbx'           # the sandbox's filesystem
host_ws = tmp / 'host' / 'workspaces'
task = host_ws / 'ws-1' / 'ai-1-abc' / 'workdir'
task.mkdir(parents=True)
(sbx_root / 'tmp').mkdir(parents=True); (sbx_root / 'root').mkdir()  # PORTED: the fake sandbox HOME (a host ~/.gitconfig is pushed there)

# Fake kubectl: `kubectl ... exec [-i] POD -c main -- argv...` runs argv with every absolute path
# argument re-rooted under sbx_root (cwd too). Everything else (claims) is answered from a stub.
fake = tmp / 'kubectl'
fake.write_text(textwrap.dedent(f'''\
    #!/usr/bin/env python3
    import json, os, subprocess, sys
    R = {str(sbx_root)!r}
    a = sys.argv[1:]
    if 'exec' not in a:
        if 'get' in a and 'sandboxclaim' in a and '-o' in a:
            print(json.dumps({{"status": {{"conditions": [{{"type": "Ready", "status": "True"}}], "sandbox": {{"name": "pod-1"}}}}}}))
        elif 'get' in a:
            print(json.dumps({{"items": []}}))
        sys.exit(0)
    argv = a[a.index('--') + 1:]
    def rr(x):
        return R + x if x.startswith('/') else x
    if argv[0] == 'tar':                    # tar xpf - -C /  ->  -C <R>/
        argv = [rr(x) if x == '/' else x for x in argv]
        sys.exit(subprocess.run(argv, stdin=sys.stdin).returncode)
    if argv[:2] == ['bash', '-c']:
        script = argv[2]
        for p in ('/tmp/.agent-sbx', {str(tmp / 'host')!r}):
            script = script.replace(p, R + p)
        script = script.replace('cd /;', 'cd ' + R + ';')
        env = dict(os.environ, HOME=R + '/root')
        rest = argv[3:]
        # xargs -0 touch: re-root the NUL list read from stdin
        if 'xargs -0' in script:
            data = sys.stdin.buffer.read().split(b'\\0')
            data = b'\\0'.join((R.encode() + d) if d.startswith(b'/') else d for d in data)
            sys.exit(subprocess.run(['bash', '-c', script, *rest], input=data, env=env).returncode)
        p = subprocess.run(['bash', '-c', script, *rest], stdin=sys.stdin, env=env, capture_output=True)
        out = p.stdout
        if 'tar cf - -C' in script and p.returncode == 0:   # pull-back: strip the fake root again
            import io, tarfile
            outer = tarfile.open(fileobj=io.BytesIO(out), mode='r:')
            allb = outer.extractfile('all').read().split(b'\\0')
            allb = b'\\0'.join(x[len(R):] if x.startswith(R.encode()) else x for x in allb)
            inner = outer.extractfile('changed.tar').read()
            ib = io.BytesIO()
            if inner:
                with tarfile.open(fileobj=io.BytesIO(inner), mode='r:') as it, tarfile.open(fileobj=ib, mode='w') as ot:
                    for m in it.getmembers():
                        f = it.extractfile(m) if m.isfile() else None
                        m.name = m.name[len(R.lstrip('/')):] if m.name.startswith(R.lstrip('/')) else m.name
                        ot.addfile(m, f)
            ob = io.BytesIO()
            with tarfile.open(fileobj=ob, mode='w') as ot:
                # the SDK envelope ends with sha256 lines of both members: recompute after re-rooting
                import hashlib
                ck = ''.join(hashlib.sha256(b).hexdigest() + ' *' + n + '\\n' for n, b in (('all', allb), ('changed.tar', ib.getvalue()))).encode()
                for n, b in (('all', allb), ('changed.tar', ib.getvalue()), ('checksums', ck)):
                    ti = tarfile.TarInfo(n); ti.size = len(b); ot.addfile(ti, io.BytesIO(b))
            out = ob.getvalue()
        sys.stdout.buffer.write(out); sys.stderr.buffer.write(p.stderr)
        sys.exit(p.returncode)
    sys.exit(subprocess.run([rr(x) for x in argv]).returncode)
'''))
fake.chmod(0o755)
kube = tmp / 'kubeconfig'; kube.write_text('x')

fails = 0
def check(name, cond, extra=''):
    global fails
    print(('ok  ' if cond else 'FAIL'), name, extra)
    fails += 0 if cond else 1

cfg = {'agent_sandbox_kubectl': str(fake), 'agent_sandbox_kubeconfig': str(kube), 'agent_sandbox_namespace': 'sbx-t',
       'agent_sandbox_idle_ttl': 0, 'agent_sandbox_code_dirs': str(task)}

# 1) a "cloned" tree on the host, like git clone on the Runtime
for i in range(300):
    d = task / 'repo' / f'd{i % 10}'
    d.mkdir(parents=True, exist_ok=True)
    (d / f'f{i}.txt').write_text('x' * 200)

pushes = []
sb = lean_sync.LeanSandbox(cwd=str(task), session='t1', config=cfg, app='hermes')
_push = sb._file_sync._push_fn          # bound at construction; count what the per-command sync sends
def counting_push(pairs):
    pushes.append(len(pairs)); return _push(pairs)
sb._file_sync._push_fn = counting_push

check('initial push mirrored the tree', (sbx_root / str(task).lstrip('/') / 'repo/d3/f3.txt').is_file())

# 2) a few commands with no host change: nothing pushed, nothing pulled back
pulled = []
for _ in range(3):
    sb.before_command()
    pulled.append(sb._pull_code())
check('no re-push when nothing changed', pushes == [], str(pushes))
check('no pull-back ping-pong', all(p == (0, 0) for p in pulled), str(pulled))

# 3) a sandbox edit flows back, exactly once
sfile = sbx_root / str(task).lstrip('/') / 'repo/d1/f1.txt'
import time; time.sleep(1.1)
sfile.write_text('changed in sandbox')
w = sb._pull_code()
check('sandbox edit pulled back', (task / 'repo/d1/f1.txt').read_text() == 'changed in sandbox', str(w))
sb.before_command()
check('pulled file not pushed back', pushes == [], str(pushes))
check('second pull-back is empty', sb._pull_code() == (0, 0))

# 4) a host-side change (e.g. a host git command) is pushed, and does not bounce back
time.sleep(1.1)
(task / 'repo/d2/new.txt').write_text('host new')
sb.before_command()
check('host change pushed (only the changed file)', pushes == [1], str(pushes))
check('host change present in sandbox', (sbx_root / str(task).lstrip('/') / 'repo/d2/new.txt').read_text() == 'host new')
check('host change not pulled back', sb._pull_code() == (0, 0))

# 5) the push streams: no BytesIO in LeanSandbox._tar_push
src = pathlib.Path(core.__file__).read_text()  # PORTED: the push now lives in the SDK core
body = src.split('def _tar_push', 1)[1].split('def _align_pushed', 1)[0]
check('push does not build the tar in memory', 'BytesIO(' not in body and 'getvalue' not in body and 'mode="w|"' in body)

# 6) LEFT IN THE ADAPTER: claim record written/removed (2 checks). The claim-record file a Runtime-side
#    sweeper reads is the adapter's protocol, not the SDK's (see tests/ported/README.md).
sb._persistent = False
sb.close()

shutil.rmtree(tmp, ignore_errors=True)
print(f'failures={fails}')
sys.exit(1 if fails else 0)
