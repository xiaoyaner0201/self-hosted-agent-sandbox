"""Bounded pull-back: the sync layer (now in core.py).

Before: the pull-back read kubectl's whole stdout into memory (``capture_output``), opened it with ``BytesIO``,
copied the inner ``changed.tar`` out again and ``read()`` every member: the resident Hermes peaked at about 3x
the pulled bytes and ai-gateway was OOM-killed (1.88 GB anon-rss) while a 176 MB toolchain dir came back.
Also the sandbox moved its mark *before* the transfer, so a lost transfer lost those files for good.

Checks:
 1. memory: tracemalloc peak of a real pull-back of 8 / 64 / 128 MiB stays flat (and the vendored core's old
    in-memory path, run on the same archives, does grow ~3x the bytes: the measurement can see the problem)
 2. over budget: refused, nothing written or deleted, mark not moved; with room again everything comes back
 3. kubectl dies mid-transfer (partial stdout, rc!=0): same; retry brings everything
 4. truncated transfer with rc=0: same (no deletion), retry brings everything
 5. timeout: same; retry
 6. Git data (objects/refs/HEAD) comes back, .git/config and hooks do not
 7. the spool is not in /tmp and leaves nothing behind; the failing command's output says the copy failed
 8. directory-only pull-backs ACK in-sandbox after packing; regular files ACK after apply
 9. PR #40 review: failed pack, later read error, close retention, EOF deadline, metadata budgets

No cluster: a fake ``kubectl`` runs every ``exec`` in a separate root dir (the "sandbox"), as in
tests/test_pullback_ctime.py. Needs GNU tar/touch/xargs/find. Run: python3 tests/test_pullback_bounded.py
"""
import gc, io, json, logging, os, pathlib, shutil, subprocess, sys, tarfile, tempfile, textwrap, time, tracemalloc, types
from datetime import datetime, timezone

HERE = pathlib.Path(__file__).resolve().parent
for tool in ('tar', 'touch', 'xargs', 'find'):
    out = subprocess.run([tool, '--version'], capture_output=True, text=True).stdout
    if 'GNU' not in out:
        print(f'SKIP: GNU {tool} required (found: {out.splitlines()[:1]})'); sys.exit(0)

sys.path.insert(0, str(HERE))
from _shim import lean_sync, core, exec_output  # noqa: E402  (ported: SDK names, cases verbatim)

fails = 0
def check(name, cond, extra=''):
    global fails
    print(('ok  ' if cond else 'FAIL'), name, extra)
    fails += 0 if cond else 1

tmp = pathlib.Path(tempfile.mkdtemp(prefix='pull-bounded-', dir=os.environ.get('TEST_TMP') or None))
MiB = 1024 * 1024

# ---------------------------------------------------------------------------------------------------------
# 1. memory: the pull-back's Python heap does not grow with the bytes pulled
# ---------------------------------------------------------------------------------------------------------
class LocalNew(lean_sync.LeanSandbox):
    """The real pull-back code, with ``kubectl exec`` replaced by ``cat <prepared transfer>``."""
    def _exec_argv(self, *_a, **_k):
        return ['cat', str(self.archive)]
    def _commit_pulled(self):
        return 'ok'

import importlib.util as _ilu  # DEVIATION: the "old" path is the SDK's own previous (0.4.x) core
_bspec = _ilu.spec_from_file_location('_baseline_core_040', str(HERE / '_baseline_core_040.py'))
_baseline = _ilu.module_from_spec(_bspec); _bspec.loader.exec_module(_baseline)

class LocalOld(_baseline.Sandbox):
    """The previous core's in-memory pull-back (the behaviour this release fixes), same transfer."""
    def _exec_argv(self, *_a, **_k):
        return ['cat', str(self.archive)]

def make_transfer(base: pathlib.Path, mib: int, nfiles: int = 1):
    root = base / 'ws' / 't' / 'workdir'; root.mkdir(parents=True)
    src = base / 'src'; src.mkdir()
    names = []
    per = mib * MiB // nfiles
    block = os.urandom(MiB)
    for i in range(nfiles):
        f = src / f'f{i}.bin'
        with f.open('wb') as w:
            left = per
            while left > 0:
                w.write(block[:min(MiB, left)]); left -= MiB
        names.append(str(root / f.name))
    inner = base / 'changed.tar'
    with tarfile.open(inner, 'w') as t:
        for i, n in enumerate(names):
            t.add(src / f'f{i}.bin', arcname=n.lstrip('/'))
    (base / 'all').write_bytes(b''.join(n.encode() + b'\0' for n in names))
    outer = base / 'outer.tar'
    import hashlib  # the SDK envelope ends with sha256 lines of both members
    def _sha(p):
        h = hashlib.sha256()
        with open(p, 'rb') as f:
            for chunk in iter(lambda: f.read(MiB), b''):
                h.update(chunk)
        return h.hexdigest()
    (base / 'checksums').write_text(f"{_sha(base / 'all')} *all\n{_sha(inner)} *changed.tar\n")
    with tarfile.open(outer, 'w') as t:
        t.add(base / 'all', arcname='all'); t.add(inner, arcname='changed.tar'); t.add(base / 'checksums', arcname='checksums')
    return root, outer, src, names

def peak(cls, mib, nfiles=1):
    base = pathlib.Path(tempfile.mkdtemp(dir=tmp))
    root, outer, src, names = make_transfer(base, mib, nfiles)
    sb = object.__new__(cls)
    sb._code_dirs = [str(root)]; sb._pod = 'offline'; sb._file_sync = None; sb.archive = outer
    if cls is LocalNew:
        sb._pull_lock = lean_sync.threading.RLock()
    gc.collect()
    tracemalloc.start()
    w = sb._pull_code()
    _, pk = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    same = all(pathlib.Path(n).read_bytes() == (src / pathlib.Path(n).name).read_bytes() for n in names)
    shutil.rmtree(base, ignore_errors=True)
    return pk, w, same

new_peaks = {}
for mib, nfiles in ((8, 1), (64, 1), (128, 1), (64, 64)):
    pk, w, same = peak(LocalNew, mib, nfiles)
    new_peaks[(mib, nfiles)] = pk
    check(f'1 new pull-back of {mib} MiB in {nfiles} file(s): content identical, wrote {nfiles}', same and w == (nfiles, 0), str(w))
    print(f'     heap peak {pk / MiB:.2f} MiB')
old8, _, _ = peak(LocalOld, 8)
old64, _, _ = peak(LocalOld, 64)
print(f'     old in-memory path: heap peak 8 MiB -> {old8 / MiB:.1f} MiB, 64 MiB -> {old64 / MiB:.1f} MiB')
check('1 the measurement sees the old problem (old path, 64 MiB: peak > 2x the bytes)', old64 > 2 * 64 * MiB, f'{old64 / MiB:.1f} MiB')
check('1 new path: heap peak below 8 MiB at every size', max(new_peaks.values()) < 8 * MiB,
      str({k: round(v / MiB, 2) for k, v in new_peaks.items()}))
check('1 new path: 8 -> 128 MiB adds less than 2 MiB of peak (not linear in the bytes)',
      new_peaks[(128, 1)] - new_peaks[(8, 1)] < 2 * MiB, f'{(new_peaks[(128, 1)] - new_peaks[(8, 1)]) / MiB:.2f} MiB')

# ---------------------------------------------------------------------------------------------------------
# 2-8. against a fake sandbox (separate root dir), with failure injection
# ---------------------------------------------------------------------------------------------------------
sbx_root = tmp / 'sbx'
host = tmp / 'host'
task = host / 'workspaces' / 'ws-1' / 'ai-1-abc' / 'workdir'
task.mkdir(parents=True)
(sbx_root / 'tmp').mkdir(parents=True); (sbx_root / 'root').mkdir()  # PORTED: the fake sandbox HOME (a host ~/.gitconfig is pushed there)
flags = tmp / 'flags'; flags.mkdir()
xlog = tmp / 'exec.log'

fake = tmp / 'kubectl'
fake.write_text(textwrap.dedent(f'''\
    #!{sys.executable}
    import json, os, subprocess, sys, time
    R = {str(sbx_root)!r}; F = {str(flags)!r}
    a = sys.argv[1:]
    if 'exec' not in a:
        if 'delete' in a or 'patch' in a:
            open({str(xlog)!r}, 'a').write(('DELETE' if 'delete' in a else 'PATCH ' + a[a.index('-p') + 1]) + '\\n')
        if 'get' in a and 'sandboxclaim' in a and '-o' in a:
            print(json.dumps({{"status": {{"conditions": [{{"type": "Ready", "status": "True"}}], "sandbox": {{"name": "pod-1"}}}}}}))
        elif 'get' in a:
            print(json.dumps({{"items": []}}))
        sys.exit(0)
    argv = a[a.index('--') + 1:]
    def rr(x):
        return R + x if x.startswith('/') else x
    if argv[0] == 'tar':
        argv = [rr(x) if x == '/' else x for x in argv]
        sys.exit(subprocess.run(argv, stdin=sys.stdin).returncode)
    if argv[:2] == ['bash', '-c']:
        script = argv[2]
        open({str(xlog)!r}, 'a').write(('PULL' if 'tar cf - -C' in script else 'MV' if 'mark.new ] ||' in script else 'X') + '\\n')
        for p in ('/tmp/.agent-sbx', {str(host)!r}):
            script = script.replace(p, R + p)
        script = script.replace('cd /;', 'cd ' + R + ';')
        env = dict(os.environ, HOME=R + '/root')
        rest = argv[3:]
        if 'xargs -0' in script:
            data = sys.stdin.buffer.read().split(b'\\0')
            data = b'\\0'.join((R.encode() + d) if d.startswith(b'/') else d for d in data)
            sys.exit(subprocess.run(['bash', '-c', script, *rest], input=data, env=env).returncode)
        if 'tar cf - -C' in script and os.path.exists(F + '/pack-fail'):
            env['PATH'] = F + ':' + env['PATH']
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
            if os.path.exists(F + '/slow'):
                time.sleep(5)
            if os.path.exists(F + '/die'):      # connection lost mid-stream
                sys.stdout.buffer.write(out[:len(out) // 2]); sys.stdout.flush(); sys.exit(137)
            if os.path.exists(F + '/truncate'):  # stream cut short, kubectl still says 0
                sys.stdout.buffer.write(out[:len(out) // 2]); sys.exit(0)
        sys.stdout.buffer.write(out); sys.stderr.buffer.write(p.stderr)
        sys.exit(p.returncode)
    sys.exit(subprocess.run([rr(x) for x in argv]).returncode)
'''))
fake.chmod(0o755)
kube = tmp / 'kubeconfig'; kube.write_text('x')
# PORTED: the SDK keeps both of these off by default (opt-in); this suite tests them, so it turns them on.
cfg = {'agent_sandbox_pull_note': True, 'agent_sandbox_pull_retain_ttl': 86400,
       'agent_sandbox_kubectl': str(fake), 'agent_sandbox_kubeconfig': str(kube), 'agent_sandbox_namespace': 'sbx-t',
       'agent_sandbox_idle_ttl': 0, 'agent_sandbox_code_dirs': str(task)}
S = lambda p: sbx_root / str(p).lstrip('/')
MARK = sbx_root / core._MARK_FILE.lstrip('/')

(task / 'keep.txt').write_text('keep\n'); (task / 'doomed.txt').write_text('doomed\n')
sb = lean_sync.LeanSandbox(cwd=str(task), session='b1', config=cfg, app='hermes')
time.sleep(0.05)

def sh(script):
    subprocess.run(['bash', '-c', script], cwd=S(task), check=True, capture_output=True)

def flag(name, on=True):
    f = flags / name
    f.touch() if on else f.unlink(missing_ok=True)

def leftovers():
    found = [p for p in (host / 'workspaces').rglob('.agent-sbx*')]
    return [str(p) for p in found]

def failed_round(label, setup, teardown):
    """A sandbox command makes 3 files (one big) and deletes doomed.txt; the pull-back fails; the retry works."""
    sb.before_command()
    sh(f'mkdir -p out-{label} && head -c 3000000 /dev/urandom > out-{label}/big.bin && echo a > out-{label}/a.txt '
       f'&& echo b > out-{label}/b.txt && rm -f doomed.txt')
    mark0 = MARK.stat().st_mtime_ns
    setup()
    err = None
    try:
        sb._pull_code()
    except Exception as e:
        err = e
    teardown()
    check(f'{label}: the pull-back fails with PullBackError', isinstance(err, lean_sync.PullBackError), repr(err)[:200])
    check(f'{label}: ... the deletion was not applied', (task / 'doomed.txt').exists())
    check(f'{label}: ... the sandbox mark did not move', MARK.stat().st_mtime_ns == mark0)
    check(f'{label}: ... no spool / temp file left in the task dir', leftovers() == [], str(leftovers()))
    w = sb._pull_code()
    ok = all((task / f'out-{label}' / n).is_file() for n in ('big.bin', 'a.txt', 'b.txt')) and \
        (task / f'out-{label}/big.bin').read_bytes() == S(task / f'out-{label}/big.bin').read_bytes()
    check(f'{label}: retry brings every file back, content identical', ok, str(w))
    check(f'{label}: retry mirrors the deletion', not (task / 'doomed.txt').exists())
    check(f'{label}: the pull-back after that is empty', sb._pull_code() == (0, 0))
    (task / 'doomed.txt').write_text('doomed\n'); sb.before_command()  # for the next round

# 2. over budget
real_max = lean_sync.PULL_MAX_BYTES
def small(): lean_sync.PULL_MAX_BYTES = 1 * MiB
def restore(): lean_sync.PULL_MAX_BYTES = real_max
failed_round('over-budget', small, restore)

# 3. kubectl dies mid-transfer
failed_round('kubectl-died', lambda: flag('die'), lambda: flag('die', False))

# 4. truncated transfer, rc 0
failed_round('truncated', lambda: flag('truncate'), lambda: flag('truncate', False))

# 5. timeout
real_to = lean_sync.PULL_TIMEOUT
def slow(): flag('slow'); lean_sync.PULL_TIMEOUT = 1
def fast(): flag('slow', False); lean_sync.PULL_TIMEOUT = real_to
t0 = time.monotonic()
failed_round('timeout', slow, fast)
check('timeout: the timed-out exec was killed, not waited out', time.monotonic() - t0 < 20, f'{time.monotonic() - t0:.1f}s')

# 6. Git data
sb.before_command()
sh('mkdir -p repo/.git/objects/ab repo/.git/refs/heads repo/.git/hooks && echo obj > repo/.git/objects/ab/cdef '
   '&& echo 1234 > repo/.git/refs/heads/main && echo "ref: refs/heads/main" > repo/.git/HEAD '
   '&& echo "[core]" > repo/.git/config && printf "#!/bin/sh\\nexit 0\\n" > repo/.git/hooks/pre-commit && echo x > repo/x.txt')
w = sb._pull_code()
g = task / 'repo/.git'
check('6 Git objects, refs and HEAD pulled back', (g / 'objects/ab/cdef').read_text() == 'obj\n'
      and (g / 'refs/heads/main').read_text() == '1234\n' and (g / 'HEAD').read_text() == 'ref: refs/heads/main\n', str(w))
check('6 .git/config and hooks never pulled back', not (g / 'config').exists() and not (g / 'hooks/pre-commit').exists())

# 7. spool location and the agent-facing note
seen = []
orig_spool_dir = lean_sync.LeanSandbox._spool_dir
def spy(self):
    d = orig_spool_dir(self); seen.append(d); return d
lean_sync.LeanSandbox._spool_dir = spy
sb._pull_code()
lean_sync.LeanSandbox._spool_dir = orig_spool_dir
check('7 spool is on the task disk (task root), not /tmp', seen == [str(task.parent)], str(seen))
lean_sync.PULL_MAX_BYTES = 1 * MiB
sb.before_command()
r = sb.execute(f'head -c 3000000 /dev/urandom > {S(task)}/note.bin', str(task),
               run_in_sandbox=lambda c, d, t: {'output': 'done\n', 'returncode': subprocess.run(['bash', '-c', c]).returncode})
lean_sync.PULL_MAX_BYTES = real_max
check("7 a failed pull-back is said in the command's output", r['output'].startswith('[agent-sandbox] copying this command')
      and r['output'].endswith('done\n'), repr(r['output'][:160]))
r = sb.execute('true', str(task), run_in_sandbox=lambda c, d, t: {'output': 'ok\n', 'returncode': 0})
check('7 ... the next command brings the file back, no note', r['output'] == 'ok\n' and (task / 'note.bin').is_file(), repr(r['output']))

# 8. directory-only transfer advances the mark in-sandbox, without a second exec
sh('mkdir -p empty-deliverable')
xlog.write_text('')
m0 = MARK.stat().st_mtime_ns
time.sleep(0.02)
sb._pull_code()
# DEVIATION (SDK receipt contract): a transfer with only empty directories is ACKed by the host after it applied
# them (one more exec), so a host file/directory conflict never advances the mark; only a round with nothing at
# all to transfer ACKs inside the sandbox. Originally: xlog == ['PULL'].
check("8 directory-only pull-back: the host ACKs after applying (['PULL', 'MV']), mark moved", xlog.read_text().split() == ['PULL', 'MV'] and MARK.stat().st_mtime_ns > m0,
      str(xlog.read_text().split()))
check('8 the empty directory was actually transferred', (task / 'empty-deliverable').is_dir())
xlog.write_text('')
sh('echo y > y.txt'); sb._pull_code()
check('8 pull-back with files: the mark is moved by a second exec after they are written', xlog.read_text().split() == ['PULL', 'MV'],
      str(xlog.read_text().split()))
check('mark.new never left behind', not (sbx_root / 'tmp/.agent-sbx/mark.new').exists())

# Permission regressions require a user for whom chmod 000 really denies reads.
permission_probe = tmp / 'permission-probe'
permission_probe.write_bytes(b'probe')
permission_probe.chmod(0)
try:
    permission_checks = not os.access(permission_probe, os.R_OK)
finally:
    permission_probe.chmod(0o644)
if not permission_checks:
    print('SKIP perm: running as root')
    for label in ('P1 unreadable file + normal file', 'P2 readable again via ctime', 'P3 unreadable dir'):
        print('SKIP', label)
else:
    secret = S(task / 'secret.bin')
    kept = S(task / 'kept')
    secret.write_bytes(b'secret contents\x00\xff')
    # Recovery must rely on ctime, not mtime, after the skipped round ACKs.
    os.utime(secret, ns=(1, 1))
    secret.chmod(0)
    S(task / 'plain.txt').write_bytes(b'plain contents\n')
    m0 = MARK.stat().st_mtime_ns
    time.sleep(0.02)
    perm_error = None
    try:
        try:
            sb._pull_code()
        except lean_sync.PullBackError as e:
            perm_error = e
        skipped_round_acked = MARK.stat().st_mtime_ns > m0
        check('P1 unreadable file + normal file: succeeds, identical plain, ACK, no secret',
              perm_error is None and (task / 'plain.txt').is_file()
              and (task / 'plain.txt').read_bytes() == b'plain contents\n'
              and skipped_round_acked and not (task / 'secret.bin').exists(), repr(perm_error))
        secret.chmod(0o644)
        sb._pull_code()
        check('P2 after chmod 644 the next pull-back brings the skipped file via ctime',
              skipped_round_acked and (task / 'secret.bin').is_file()
              and (task / 'secret.bin').read_bytes() == b'secret contents\x00\xff')
        kept.mkdir()
        (kept / 'a.txt').write_bytes(b'already synced\n')
        sb._pull_code()
        check('P3 setup: kept/a.txt already synced to Runtime',
              (task / 'kept/a.txt').read_bytes() == b'already synced\n'
              and str(task / 'kept/a.txt') in sb._file_sync.synced)
        kept.chmod(0)
        S(task / 'other.txt').write_bytes(b'other contents\n')
        perm_error = None
        try:
            sb._pull_code()
        except lean_sync.PullBackError as e:
            perm_error = e
        check('P3 unreadable dir: succeeds, other arrives, synced child not deleted',
              perm_error is None and (task / 'other.txt').is_file()
              and (task / 'other.txt').read_bytes() == b'other contents\n'
              and (task / 'kept/a.txt').read_bytes() == b'already synced\n', repr(perm_error))
    finally:
        secret.chmod(0o644)
        if kept.exists():
            kept.chmod(0o755)
    sb._pull_code()

# review item 1: inject a failed write of the inner archive, with a valid empty tar
# left behind (GNU tar can also leave a partial archive after an I/O error).
tar_shim = flags / 'tar'
tar_shim.write_text(f'#!/bin/bash\nif [[ "$2" == */changed.tar ]]; then {shutil.which("tar")} cf "$2" -T /dev/null; exit 2; fi\nexec {shutil.which("tar")} "$@"\n')
tar_shim.chmod(0o755)
pushed = MARK.with_name('mark.pushed')
pushed.write_bytes(b'old record\0')
m0 = MARK.stat().st_mtime_ns
sh('echo packed > packed.txt')
flag('pack-fail')
err = None
try:
    sb._pull_code()
except Exception as e:
    err = e
flag('pack-fail', False)
check('2372/1 failed pack leaves mark and pushed untouched', isinstance(err, lean_sync.PullBackError)
      and MARK.stat().st_mtime_ns == m0 and pushed.read_bytes() == b'old record\0', repr(err))
sb._pull_code()
check('2372/1 retry recovers the file omitted by the failed tar', (task / 'packed.txt').is_file())
sh('mkdir -p empty-pack-fail')
m0 = MARK.stat().st_mtime_ns
flag('pack-fail')
err = None
try:
    sb._pull_code()
except Exception as e:
    err = e
flag('pack-fail', False)
check('2372/1 directory-only failed pack raises without moving mark', isinstance(err, lean_sync.PullBackError)
      and MARK.stat().st_mtime_ns == m0, repr(err))
tar_shim.write_text(f'#!/bin/bash\nif [[ "$2" == */changed.tar ]]; then {shutil.which("tar")} "$@"; exit 1; fi\nexec {shutil.which("tar")} "$@"\n')
sh('echo warning > pack-warning.txt')
flag('pack-fail')
sb._pull_code()
flag('pack-fail', False)
check('2372/1 tar warning exit 1 accepts the valid archive', (task / 'pack-warning.txt').read_text() == 'warning\n')

# review item 2: the second member fails during copy, not the outer transfer read.
from unittest.mock import patch
(task / 'later-a').write_text('host a')
(task / 'later-b').write_text('host b')
sb.before_command()
sh('echo sandbox-a > later-a; echo sandbox-b > later-b')
original_copy = shutil.copyfileobj
copies = 0

def fail_second(src, dst, length):
    global copies
    copies += 1
    if copies == 2:
        raise tarfile.ReadError('injected later member read error')
    return original_copy(src, dst, length)

m0 = MARK.stat().st_mtime_ns
err = None
with patch.object(shutil, 'copyfileobj', fail_second):
    try:
        sb._pull_code()
    except Exception as e:
        err = e
check('2372/2 no overwrite before all members are read', copies == 2 and isinstance(err, lean_sync.PullBackError)
      and (task / 'later-a').read_text() == 'host a' and (task / 'later-b').read_text() == 'host b'
      and MARK.stat().st_mtime_ns == m0 and not leftovers(), repr(err))
sb._pull_code()
check('2372/2 retry applies both files', (task / 'later-a').read_text() == 'sandbox-a\n'
      and (task / 'later-b').read_text() == 'sandbox-b\n')

# review item 4: stdout is already EOF; only the child exit is slow.
t0 = time.monotonic()
err = None
with tempfile.TemporaryFile(dir=tmp) as spool, patch.object(lean_sync, 'PULL_TIMEOUT', 0.2):
    try:
        sb._fetch_to_spool([sys.executable, '-c', 'import os,time; os.close(1); time.sleep(2)'], spool)
    except Exception as e:
        err = e
check('2372/4 deadline covers wait after stdout EOF', isinstance(err, lean_sync.PullBackError)
      and 'timed out' in str(err) and time.monotonic() - t0 < 1.5, repr(err))

# review item 5: 100k independent small files, not one large member. Exercise
# manifest and inner member limits independently (outer tar fits byte budget).
root = tmp / 'large-tree'
root.mkdir()
inner = tmp / 'many.tar'
outer = tmp / 'many-outer.tar'
manifest = tmp / 'many-manifest'
with tarfile.open(inner, 'w') as t, manifest.open('wb') as f:
    for i in range(100_000):
        path = root / f'f{i:06d}'
        if i < 4:
            path.write_bytes(b'old')
        ti = tarfile.TarInfo(str(path).lstrip('/')); ti.size = 1
        t.addfile(ti, io.BytesIO(b'x'))
        f.write(os.fsencode(path) + b'\0')
local = object.__new__(LocalNew)
local._code_dirs = [str(root)]; local._file_sync = None
for label, overrides in [('manifest', {'PULL_MAX_MANIFEST_BYTES': 128 * 1024}),
                         ('member', {'PULL_MAX_MEMBERS': 4096, 'PULL_MAX_MANIFEST_FILES': 100_000})]:
    with tarfile.open(outer, 'w') as t:
        t.add(manifest, arcname='all'); t.add(inner, arcname='changed.tar')
    gc.collect()
    err = None
    tracemalloc.start()
    try:
        with patch.multiple(lean_sync, create=True, **overrides), outer.open('rb') as f:
            local._apply_pulled(f)
    except Exception as e:
        err = e
    _, pk = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    check(f'2372/5 {label} budget, no publish, heap < 24 MiB', isinstance(err, lean_sync.PullBackError)
          and label in str(err) and pk < 24 * MiB and (root / 'f000000').read_bytes() == b'old',
          f'{pk / MiB:.2f} MiB; {err!r}')

# review item 3: a full deliverable exceeds the transfer budget during forced close.
sb._persistent = False
claim = sb._claim
xlog.write_text('')
sh('head -c 3000000 /dev/zero > deliverable.bin')
err = None
records = tmp / 'records'
retention_started = time.time()
retained_logs = []
class RetainedLogHandler(logging.Handler):
    def emit(self, record):
        retained_logs.append(record.getMessage())
retained_handler = RetainedLogHandler(level=logging.WARNING)
lean_sync.logger.addHandler(retained_handler)
# LEFT IN THE ADAPTER: 'claim record exists before failed close', 'retained claim record removed, not mistaken
# for sweeper release' (2 checks): the sweeper's claim-record file is the adapter's protocol, not the SDK's.
with patch.object(lean_sync, 'PULL_MAX_BYTES', MiB):
    try:
        sb.close(force_remove=True)
    except Exception as e:
        err = e
    finally:
        lean_sync.logger.removeHandler(retained_handler)
check('P4 retained close logs structured action, claim and deadline', any(
      line.startswith('agent-sandbox: action=pull_retained ')
      and f'claim={claim}' in line and 'until=' in line for line in retained_logs))
check('2372/3 failed forced close keeps claim and reports where to recover', err is not None and claim in str(err)
      and sb._claim == claim and 'DELETE' not in xlog.read_text() and S(task / 'deliverable.bin').stat().st_size == 3000000,
      repr(err))
patches = [json.loads(line.removeprefix('PATCH ')) for line in xlog.read_text().splitlines() if line.startswith('PATCH ')]
check('2372/3 PATCH extends lifecycle by retention TTL', len(patches) == 1
      and patches[0]['spec']['lifecycle']['shutdownPolicy'] == 'Delete'
      and datetime.strptime(patches[0]['spec']['lifecycle']['shutdownTime'], '%Y-%m-%dT%H:%M:%SZ').replace(
          tzinfo=timezone.utc).timestamp() >= retention_started + sb._pull_retain_ttl - 120, str(patches))
check('2372/3 recovery note includes namespace, pod, deadline, changed list and instructions',
      isinstance(err, lean_sync.PullBackError) and all(s in str(err) for s in (
          'namespace=sbx-t', 'pod=pod-1', 'until=', 'reason=', '/tmp/.agent-sbx/changed',
          'AGENT_SANDBOX_PULL_MAX_BYTES', 'close again', 'kubectl exec/cp before')))
sb.close(force_remove=True)
check('2372/3 retry after raising budget syncs before deleting', (task / 'deliverable.bin').is_file()
      and sb._claim is None and xlog.read_text().split().count('DELETE') == 1)

# Accepted metadata-scale transfer: measure application, not archive construction.
accepted_root = tmp / 'accepted-tree'; accepted_root.mkdir()
with tarfile.open(inner, 'w') as t, manifest.open('wb') as f:
    for i in range(50_000):
        path = accepted_root / f'f{i:06d}'
        ti = tarfile.TarInfo(str(path).lstrip('/')); ti.size = 1
        t.addfile(ti, io.BytesIO(b'x'))
        f.write(os.fsencode(path) + b'\0')
with tarfile.open(outer, 'w') as t:
    t.add(manifest, arcname='all'); t.add(inner, arcname='changed.tar')
local._code_dirs = [str(accepted_root)]
gc.collect()
tracemalloc.start()
with outer.open('rb') as f:
    result = local._apply_pulled(f)
_, pk = tracemalloc.get_traced_memory()
tracemalloc.stop()
print(f'     accepted 50k one-byte members heap peak {pk / MiB:.2f} MiB ({pk} bytes)')
check('2372/5 accepted 50k members, heap < 48 MiB, all files written', pk < 48 * MiB
      and result == (50_000, 0, (50_000, 50_000))
      and sum(1 for _ in accepted_root.iterdir()) == 50_000
      and all((accepted_root / f'f{i:06d}').read_bytes() == b'x' for i in range(50_000)), str(result))

# Small transaction probes: failures in both pre-publish phases and during publication.
probe = tmp / 'transaction'; probe.mkdir()
names = [probe / 'a', probe / 'b', probe / 'fresh/deep/c']
for path in names[:2]:
    path.write_bytes(b'old')
doomed = probe / 'doomed'; doomed.write_bytes(b'keep until publish')
with tarfile.open(inner, 'w') as t:
    for path in names:
        ti = tarfile.TarInfo(str(path).lstrip('/')); ti.size = 3
        t.addfile(ti, io.BytesIO(b'new'))
manifest.write_bytes(b''.join(os.fsencode(path) + b'\0' for path in names))
with tarfile.open(outer, 'w') as t:
    t.add(manifest, arcname='all'); t.add(inner, arcname='changed.tar')
local._code_dirs = [str(probe)]
local._file_sync = types.SimpleNamespace(synced={str(path): core._mtime_key(str(path)) for path in [*names[:2], doomed]})

def untouched():
    return (all(path.read_bytes() == b'old' for path in names[:2]) and doomed.is_file()
            and not (probe / 'fresh').exists() and not list(probe.rglob('.agent-sbx-*')))

for failure in (OSError('injected disk full'), KeyboardInterrupt()):
    copies = 0
    def fail_third(src, dst, length):
        global copies
        copies += 1
        if copies == 3:
            raise failure
        return original_copy(src, dst, length)
    err = None
    with patch.object(shutil, 'copyfileobj', fail_third), outer.open('rb') as f:
        try:
            local._apply_pulled(f)
        except BaseException as e:
            err = e
    check('2372/2 staging cleanup on ' + type(failure).__name__, untouched()
          and isinstance(err, lean_sync.PullBackError if isinstance(failure, Exception) else KeyboardInterrupt), repr(err))

err = None
with patch.object(lean_sync, 'PULL_MAX_MANIFEST_FILES', 1), outer.open('rb') as f:
    try:
        local._apply_pulled(f)
    except lean_sync.PullBackError as e:
        err = e
check('2372/5 manifest file-count limit cleans staged files and new ancestors', err is not None
      and 'AGENT_SANDBOX_PULL_MAX_MANIFEST_FILES' in str(err) and untouched(), repr(err))

original_replace = os.replace
renames = 0
def fail_second_rename(src, dst):
    global renames
    renames += 1
    if renames == 2:
        raise PermissionError('injected publication failure')
    return original_replace(src, dst)

err = None
with patch.object(os, 'replace', fail_second_rename), outer.open('rb') as f:
    try:
        local._apply_pulled(f)
    except lean_sync.PullBackError as e:
        err = e
check('2372/2 publish failure reports applied count, syncs only replaced files, no deletion', err is not None
      and err.applied == 1 and names[0].read_bytes() == b'new' and names[1].read_bytes() == b'old'
      and doomed.is_file() and not (probe / 'fresh').exists() and not list(probe.rglob('.agent-sbx-*'))
      and local._file_sync.synced[str(names[0])] == core._mtime_key(str(names[0])), repr(err))
local._pull_lock = lean_sync.threading.RLock()
with patch.object(local, '_pull_once', side_effect=err), patch.object(local, '_missing_code_dirs_note', return_value=''):  # PORTED: SDK name of the inner round
    try:
        local._pull_code()
    except lean_sync.PullBackError as note_error:
        check('2372/2 agent note preserves partial publish count', note_error.applied == 1
              and '1 files were already written, nothing was deleted' in local._pull_note.text
              and 'nothing was copied or deleted' not in local._pull_note.text)
shutil.rmtree(tmp, ignore_errors=True)
print(f'failures={fails}')
sys.exit(1 if fails else 0)
