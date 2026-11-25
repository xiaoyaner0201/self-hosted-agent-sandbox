"""Pull-back of files whose mtime was preserved: the sync layer (now in core.py).

Before: the pull-back picked changed files with ``find -newer <mark>``, so whatever the agent produced in the
sandbox with ``cp -a``, ``tar xp``, ``rsync -a``, ``touch -r`` or ``unzip`` kept an old mtime and never came
back to the Runtime (a deliverable dir once came back empty). Also guards what a plain
switch to ``-cnewer`` would break: files the Runtime just pushed (push and mtime alignment both set ctime) must
not be pulled back, a Runtime-side edit made after the push must not be overwritten, deletions still mirror,
concurrent pull-backs / syncs still do not fail.

No cluster: a fake ``kubectl`` runs every ``exec`` locally inside a separate root directory (the
"sandbox"), so host and sandbox are different trees with the same absolute paths, as in production.
Needs GNU tar/touch/xargs/find (Linux; the PR check sandbox has them). Run: python3 tests/test_pullback_ctime.py
"""
import os, pathlib, shutil, subprocess, sys, tempfile, textwrap, types

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from _shim import lean_sync, core, exec_output  # noqa: E402  (ported: SDK names, cases verbatim)
for tool in ('tar', 'touch', 'xargs', 'find'):
    out = subprocess.run([tool, '--version'], capture_output=True, text=True).stdout
    if 'GNU' not in out:
        print(f'SKIP: GNU {tool} required (found: {out.splitlines()[:1]})'); sys.exit(0)


tmp = pathlib.Path(tempfile.mkdtemp(prefix='pull-ctime-'))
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

import threading, time, zipfile
cfg = {'agent_sandbox_kubectl': str(fake), 'agent_sandbox_kubeconfig': str(kube), 'agent_sandbox_namespace': 'sbx-t',
       'agent_sandbox_idle_ttl': 0, 'agent_sandbox_code_dirs': str(task)}
S = lambda p: sbx_root / str(p).lstrip('/')       # a path as the sandbox holds it
OLD = time.time() - 30 * 86400                     # "preserved" timestamps: a month old

# host task dir with a few files, pushed at claim time
(task / 'src').mkdir(); (task / 'src/app.py').write_text('print(1)\n'); (task / 'README.md').write_text('readme\n')
sb = lean_sync.LeanSandbox(cwd=str(task), session='t1', config=cfg, app='hermes')
pushes = []
_push = sb._file_sync._push_fn
def counting_push(pairs):
    pushes.append([h for h, _ in pairs]); return _push(pairs)
sb._file_sync._push_fn = counting_push
time.sleep(0.05)

def sh(script):  # a command the agent runs "in the sandbox" (cwd = the sandbox's task dir)
    subprocess.run(['bash', '-c', script], cwd=S(task), check=True, capture_output=True)

def make_old_tree(where, tag):
    where.mkdir(parents=True, exist_ok=True)
    for rel in ('a.txt', 'sub/b.txt', 'sub/deep/c.bin'):
        f = where / rel; f.parent.mkdir(parents=True, exist_ok=True); f.write_bytes(f'{tag}:{rel}\n'.encode())
        os.utime(f, (OLD, OLD))
    return ['a.txt', 'sub/b.txt', 'sub/deep/c.bin']

def pulled_tree(dst, names, tag):
    return all((task / dst / n).is_file() and (task / dst / n).read_bytes() == f'{tag}:{n}\n'.encode() for n in names)

# 1) cp -a: a release dir copied into the deliverable dir
names = make_old_tree(sbx_root / 'opt/stage/rel', 'cp')
sb.before_command(); sh(f'mkdir -p changes && cp -a {sbx_root}/opt/stage/rel changes/'); w = sb._pull_code()
check('cp -a: every file of the copied dir pulled back', pulled_tree('changes/rel', names, 'cp'), str(w))

# 2) tar xpf: an archive whose members carry old mtimes
make_old_tree(tmp / 'tarsrc', 'tar')
subprocess.run(['tar', 'cf', str(sbx_root / 'opt/stage/r.tar'), '-C', str(tmp / 'tarsrc'), '.'], check=True)
sb.before_command(); sh(f'mkdir -p out-tar && tar xpf {sbx_root}/opt/stage/r.tar -C out-tar'); w = sb._pull_code()
check('tar xpf: every extracted file pulled back', pulled_tree('out-tar', names, 'tar'), str(w))

# 3) touch -r: a fresh file given an old file's timestamp
ref = sbx_root / 'opt/stage/ref'; ref.write_text('r'); os.utime(ref, (OLD, OLD))
sb.before_command(); sh(f'printf "stamped\\n" > stamped.txt && touch -r {ref} stamped.txt'); w = sb._pull_code()
check('touch -r old file: pulled back', (task / 'stamped.txt').is_file() and (task / 'stamped.txt').read_text() == 'stamped\n', str(w))

# 4) unzip: restores the archive's member dates
zp = sbx_root / 'opt/stage/r.zip'
with zipfile.ZipFile(zp, 'w') as z:
    for n in names:
        zi = zipfile.ZipInfo(n, date_time=(2020, 1, 2, 3, 4, 6)); z.writestr(zi, f'zip:{n}\n')
if shutil.which('unzip'):
    sb.before_command(); sh(f'unzip -q -o {zp} -d out-zip'); how = 'unzip'
else:  # what unzip does: write, then set the member's date
    sb.before_command()
    with zipfile.ZipFile(zp) as z:
        for zi in z.infolist():
            f = S(task) / 'out-zip' / zi.filename; f.parent.mkdir(parents=True, exist_ok=True); f.write_bytes(z.read(zi))
            t = time.mktime(zi.date_time + (0, 0, -1)); os.utime(f, (t, t))
    how = 'unzip emulated (no unzip binary)'
w = sb._pull_code()
check(f'unzip: every extracted file pulled back [{how}]', pulled_tree('out-zip', names, 'zip'), str(w))
check('...and the preserved mtimes really were old (the old -newer test could not see them)',
      os.stat(S(task) / 'changes/rel/a.txt').st_mtime < time.time() - 86400 and os.stat(S(task) / 'out-zip/a.txt').st_mtime < time.time() - 86400)

# 5) cp -a over a file the Runtime pushed: the sandbox's older copy wins (it is the sandbox's edit)
(sbx_root / 'opt/stage/app.py').write_text('print("restored")\n'); os.utime(sbx_root / 'opt/stage/app.py', (OLD, OLD))
sb.before_command(); sh(f'cp -a {sbx_root}/opt/stage/app.py src/app.py'); w = sb._pull_code()
check('cp -a over a pushed file: pulled back', (task / 'src/app.py').read_text() == 'print("restored")\n', str(w))

# 6) quiet commands: nothing pulled (pushed files are not mistaken for sandbox edits)
pulls = []
for _ in range(3):
    sb.before_command(); pulls.append(sb._pull_code())
check('no pull-back ping-pong after the copies', all(p == (0, 0) for p in pulls), str(pulls))

# 7) a Runtime-side change is pushed and NOT pulled back (push and mtime alignment both set its ctime)
pushes.clear(); time.sleep(0.05)
(task / 'host-new.txt').write_text('host v1\n'); (task / 'README.md').write_text('readme v2 (host)\n')
sb.before_command()
check('host changes pushed', sorted(pushes[0]) == sorted([str(task / 'host-new.txt'), str(task / 'README.md')]) if pushes else False, str(pushes))
check('pushed file has a newer ctime than the mark in the sandbox (the case -cnewer alone gets wrong)',
      os.stat(S(task) / 'README.md').st_ctime > os.stat(core._MARK_FILE.replace('/tmp', str(sbx_root / 'tmp'), 1)).st_mtime)
# the Runtime edits the pushed file again before the sandbox command ends (e.g. a routed multica / file tool)
(task / 'README.md').write_text('readme v3 (host, after the push)\n')
sh('echo unrelated > other.txt'); w = sb._pull_code()
check('just-pushed files not pulled back (only the sandbox edit)', w == (1, 0), str(w))
check('Runtime edit made after the push not overwritten by the pushed copy', (task / 'README.md').read_text() == 'readme v3 (host, after the push)\n')
check('the next pull-back is empty', sb._pull_code() == (0, 0))
# review #1: that pull-back wrote another file; the Runtime's later README edit must still reach the sandbox
sb.before_command()
check('...and the Runtime edit is pushed by the next command (not marked synced by an unrelated pull-back)',
      (S(task) / 'README.md').read_text() == 'readme v3 (host, after the push)\n', repr((S(task) / 'README.md').read_text()))
check('...and does not bounce back', sb._pull_code() == (0, 0))

# review #2: cp -a keeps hard links; tar stores the second name as a link member, which the pull-back skipped
hl = sbx_root / 'opt/stage/hl'; hl.mkdir(parents=True)
(hl / 'orig.txt').write_text('linked\n'); os.link(hl / 'orig.txt', hl / 'alias.txt'); os.utime(hl / 'orig.txt', (OLD, OLD))
sb.before_command(); sh(f'cp -a {hl} hardlinks'); w = sb._pull_code()
check('cp -a of hard-linked files: both names pulled back with content',
      all((task / 'hardlinks' / n).is_file() and (task / 'hardlinks' / n).read_text() == 'linked\n' for n in ('orig.txt', 'alias.txt')), str(w))
check('...as independent files on the Runtime (no hard link written)',
      all((task / 'hardlinks' / n).is_file() and (task / 'hardlinks' / n).stat().st_nlink == 1 for n in ('orig.txt', 'alias.txt')))

# review #3: a failing candidate scan must fail the pull-back and keep the mark (the files come back on retry)
(sbx_root / 'opt/stage/late').mkdir(parents=True); (sbx_root / 'opt/stage/late/x.txt').write_text('late\n')
os.utime(sbx_root / 'opt/stage/late/x.txt', (OLD, OLD))
sb.before_command(); sh(f'cp -a {sbx_root}/opt/stage/late late')
bad = tmp / 'badbin'; bad.mkdir()   # comm fails mid-pipeline (comm | sed): sed's status used to hide it
(bad / 'comm').write_text('#!/bin/sh\nexit 3\n'); (bad / 'comm').chmod(0o755)
os.environ['PATH'] = f'{bad}:' + os.environ['PATH']
err = None
try:
    sb._pull_code()
except Exception as e:
    err = str(e)
os.environ['PATH'] = os.environ['PATH'].split(':', 1)[1]
check('a failing stage of the candidate pipeline fails the pull-back', err is not None and 'pull-back failed' in err, repr(err))
w = sb._pull_code()
check('...and the retry still brings the preserved-mtime file back', (task / 'late/x.txt').is_file(), str(w))

# 8) deletion mirroring still works (incl. a file that came back through the ctime path)
sb.before_command(); sh('rm -f changes/rel/sub/b.txt out-zip/a.txt'); w = sb._pull_code()
check('sandbox deletions mirrored on the Runtime', not (task / 'changes/rel/sub/b.txt').exists() and not (task / 'out-zip/a.txt').exists()
      and (task / 'changes/rel/a.txt').exists(), str(w))

# 9) a pushed file the sandbox then cp -a's over within the same command still comes back
pushes.clear(); time.sleep(0.05); (task / 'cfg.ini').write_text('host\n'); sb.before_command()
(sbx_root / 'opt/stage/cfg.ini').write_text('sandbox-old\n'); os.utime(sbx_root / 'opt/stage/cfg.ini', (OLD, OLD))
time.sleep(0.02); sh(f'cp -a {sbx_root}/opt/stage/cfg.ini cfg.ini'); w = sb._pull_code()
check('pushed then overwritten by cp -a in the same command: pulled back', (task / 'cfg.ini').read_text() == 'sandbox-old\n', str(w))

# 10) concurrent pull-backs and forced syncs (locking) still never fail
errs = []
def puller():
    for i in range(10):
        try:
            sh(f'cp -a {sbx_root}/opt/stage/rel conc{threading.get_ident() % 1000}-{i}'); sb._pull_code()
        except Exception as e:
            errs.append(repr(e))
def syncer():
    for i in range(10):
        try:
            (task / f'h{i}.txt').write_text(str(i)); sb._file_sync.sync(force=True)
        except Exception as e:
            errs.append(repr(e))
ts = [threading.Thread(target=puller) for _ in range(4)] + [threading.Thread(target=syncer) for _ in range(2)]
[t.start() for t in ts]; [t.join(120) for t in ts]
sb._pull_code()
check('4 pullers + 2 forced syncers at once: no errors', errs == [], str(errs[:2]))
missing = [d.name for d in S(task).glob('conc*') if not pulled_tree(d.name, names, 'cp')]
check('...and every concurrently cp -a\'d dir came back whole', not missing and any(S(task).glob('conc*')), str(missing[:3]))
check('mark.new / push.list never left behind', not any((sbx_root / 'tmp/.agent-sbx' / n).exists() for n in ('mark.new', 'push.list')))

sb._persistent = False
sb.close()
shutil.rmtree(tmp, ignore_errors=True)
print(f'failures={fails}')
sys.exit(1 if fails else 0)
