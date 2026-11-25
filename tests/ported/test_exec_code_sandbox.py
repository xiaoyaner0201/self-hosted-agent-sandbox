"""execute_code on agent_sandbox (card t_889fc66c): exec_output.py + the serialized pull-back in lean_sync.py.

No cluster, no Hermes. Two failures seen on every group since 11-19 02:08:
1. ``kubectl exec`` appends ``command terminated with exit code N`` to stderr when the remote command fails;
   Hermes's remote kernel polls ``cat cell_res_N.json 2>/dev/null`` and read that line as the cell result
   ("Remote kernel protocol failure"). exec_output.spawn must drop exactly that trailer, nothing else.
2. Two commands at once on one sandbox (cell poll + tool-RPC poll) ran two pull-backs at once on one
   ``mark.new`` ("mv: cannot stat '/tmp/.agent-sbx/mark.new'"). LeanSandbox._pull_code must serialize.
Needs GNU find/tar/touch/xargs for part 2 (Linux; the PR check sandbox has them). Run: python3 tests/test_exec_code_sandbox.py
"""
import json, os, pathlib, shutil, subprocess, sys, tempfile, textwrap, threading, time, types

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from _shim import lean_sync, core, exec_output  # noqa: E402  (ported: SDK names, cases verbatim)

fails = 0
def check(name, cond, extra=''):
    global fails
    print(('ok  ' if cond else 'FAIL'), name, '' if cond else extra)
    fails += 0 if cond else 1

tmp = pathlib.Path(tempfile.mkdtemp(prefix='exec-code-'))
# A "kubectl" that behaves like the real one: runs the command, and when it fails writes
# "command terminated with exit code N" to its own stderr after the command's output.
kc = tmp / 'kubectl'
kc.write_text(textwrap.dedent(f'''\
    #!{sys.executable}
    import subprocess, sys
    argv = sys.argv[sys.argv.index('--') + 1:]
    rc = subprocess.run(argv).returncode
    if rc:
        sys.stdout.flush(); sys.stderr.write('command terminated with exit code %d\\n' % rc)
    sys.exit(rc)
'''))
kc.chmod(0o755)
K = [str(kc), 'exec', 'pod', '--']


def run(script, stdin=None, drain_like_hermes=True):
    p = exec_output.spawn(K + ['bash', '-c', script], stdin)
    out = []
    if drain_like_hermes:  # Hermes: read until EOF or shortly after poll() says it exited
        import selectors
        sel = selectors.DefaultSelector(); sel.register(p.stdout, selectors.EVENT_READ)
        idle = 0
        while True:
            if sel.select(0.1):
                chunk = os.read(p.stdout.fileno(), 4096)
                if not chunk:
                    break
                out.append(chunk.decode()); idle = 0
            elif p.poll() is not None:
                idle += 1
                if idle >= 3:
                    break
    else:
        out.append(p.stdout.read())
    p.wait()
    return ''.join(out), p.returncode


# ---- 1. the trailer ------------------------------------------------------------------------------------
out, rc = run('cat /nonexistent-file 2>/dev/null')
check('cell poll on a missing result file: empty output (was the kubectl trailer)', out == '' and rc == 1, repr((out, rc)))
out, rc = run('echo hello; exit 3')
check('failed command keeps its own output and exit code, trailer dropped', out == 'hello\n' and rc == 3, repr((out, rc)))
out, rc = run('printf no-newline; exit 2')
check('trailer after output without a final newline is dropped too', out == 'no-newline' and rc == 2, repr((out, rc)))
out, rc = run('echo "command terminated with exit code 0"')
check('the same text printed by a successful command stays', out == 'command terminated with exit code 0\n' and rc == 0,
      repr((out, rc)))
out, rc = run('echo "command terminated with exit code 4"; exit 5')
check('text with another exit code is the command\'s own output: kept', out == 'command terminated with exit code 4\n'
      and rc == 5, repr((out, rc)))
out, rc = run('echo out; echo err >&2; exit 0')
check('stdout and stderr both reach the output (merged, as before)', sorted(out.split()) == ['err', 'out'] and rc == 0,
      repr((out, rc)))
big = 'x' * 200000
out, rc = run(f'head -c 200000 /dev/zero | tr "\\0" x; echo; exit 1')
check('large output passes intact', out == big + '\n' and rc == 1, str((len(out), rc)))
t0 = time.monotonic()
out, rc = run('head -c 20000000 /dev/zero | tr "\\0" y; exit 1')
dt = time.monotonic() - t0
check('20 MB on one line (no newline) streams through: intact, linear time', len(out) == 20000000 and set(out) == {'y'}
      and rc == 1 and dt < 20, str((len(out), rc, round(dt, 1))))
# A child of kubectl that keeps the pipe open after kubectl exits (e.g. an exec credential plugin): the
# handle must still report the exit within a bounded time, like Hermes's own drain.
kc2 = tmp / 'kubectl-child'
kc2.write_text(f'#!/bin/bash\n( sleep 20 ) &\necho done-early\nexit 0\n'); kc2.chmod(0o755)
t0 = time.monotonic()
p2 = exec_output.spawn([str(kc2)])
while p2.poll() is None and time.monotonic() - t0 < 15:
    time.sleep(0.1)
dt = time.monotonic() - t0
check('a lingering child holding the pipe does not delay the exit past a few seconds', p2.poll() == 0 and dt < 5,
      str((p2.poll(), round(dt, 1))))
check('...and the output before kubectl exited is all there', p2.stdout.read() == 'done-early\n')
out, rc = run('cat', stdin='from stdin\n')
check('stdin_data reaches the command', out == 'from stdin\n' and rc == 0, repr((out, rc)))
check('stdin writer thread exposed for Hermes', hasattr(exec_output.spawn(K + ['true'], 'x'), '_hermes_stdin_thread'))
p = exec_output.spawn(K + ['bash', '-c', 'sleep 30'])
check('poll() is None while running', p.poll() is None and p.returncode is None)
p.kill(); p.wait()
check('kill() ends it', p.returncode is not None and p.returncode != 0, str(p.returncode))
o, e = exec_output.spawn(K + ['bash', '-c', 'echo via-communicate; exit 4']).communicate(timeout=30)
check('communicate() like Popen (stderr merged)', o == 'via-communicate\n' and e is None, repr((o, e)))
out, rc = run('echo partial; exit 1', drain_like_hermes=False)
check('reading to EOF gives the same result', out == 'partial\n' and rc == 1, repr((out, rc)))

# ---- 2. concurrent pull-backs --------------------------------------------------------------------------
gnu = all('GNU' in subprocess.run([t, '--version'], capture_output=True, text=True).stdout
          for t in ('tar', 'touch', 'xargs', 'find'))
if not gnu:
    print('SKIP part 2: GNU tar/touch/xargs/find required')
else:
    state = tmp / 'state'
    core._STATE_DIR, core._ENV_FILE, core._MARK_FILE = str(state), str(state / 'env.sh'), str(state / 'mark')
    lean_sync._MARK_FILE = core._MARK_FILE
    task = tmp / 'workspaces' / 'ws' / 't-1' / 'workdir'
    task.mkdir(parents=True)
    (task / 'a.txt').write_text('a')
    # Sandbox = this machine (same paths): enough for the mark/pull-back race.
    fk = tmp / 'kubectl-same'
    fk.write_text(textwrap.dedent(f'''\
        #!{sys.executable}
        import json, subprocess, sys
        a = sys.argv[1:]
        if 'exec' not in a:
            if 'get' in a and 'sandboxclaim' in a and '-o' in a:
                print(json.dumps({{"status": {{"conditions": [{{"type": "Ready", "status": "True"}}], "sandbox": {{"name": "p"}}}}}}))
            elif 'get' in a:
                print(json.dumps({{"items": []}}))
            elif 'apply' in a:
                sys.stdin.read()
            sys.exit(0)
        sys.exit(subprocess.run(a[a.index('--') + 1:], stdin=sys.stdin).returncode)
    '''))
    fk.chmod(0o755)
    kube = tmp / 'kubeconfig'; kube.write_text('x')
    cfg = {'agent_sandbox_kubectl': str(fk), 'agent_sandbox_kubeconfig': str(kube), 'agent_sandbox_namespace': 'sbx-t',
           'agent_sandbox_idle_ttl': 0, 'agent_sandbox_code_dirs': str(task)}
    sb = lean_sync.LeanSandbox(cwd=str(task), session='race', config=cfg, app='hermes')
    errors = []
    start = threading.Barrier(8)

    def worker():
        start.wait()
        for _ in range(6):
            try:
                sb._pull_code()
            except Exception as e:  # the old code: "mv: cannot stat .../mark.new"
                errors.append(str(e))
    ts = [threading.Thread(target=worker) for _ in range(8)]
    [t.start() for t in ts]; [t.join(60) for t in ts]
    check('48 pull-backs from 8 threads at once: none failed', errors == [], str(errors[:2]))
    time.sleep(1.1)
    (task / 'b.txt').write_text('made in the "sandbox"')
    ts = [threading.Thread(target=worker) for _ in range(8)]
    start = threading.Barrier(8)
    [t.start() for t in ts]; [t.join(60) for t in ts]
    check('still none failed with a change to pull', errors == [], str(errors[:2]))
    check('mark.new never left behind', not (state / 'mark.new').exists())
    # Forced syncs (after a host / routed command) run while another thread pulls back: they share the synced
    # map, so they must not interleave (old code: RuntimeError dict changed size / lost updates).
    for i in range(40):
        (task / f'f{i}.txt').write_text(str(i))
    errs2 = []
    stop = threading.Event()
    def syncer():
        while not stop.is_set():
            try:
                sb._file_sync.sync(force=True)
            except Exception as e:
                errs2.append(repr(e))
    def puller():
        for i in range(15):
            (task / f'f{i}.txt').unlink(missing_ok=True)  # "sandbox" deletions the pull-back mirrors
            try:
                sb._pull_code()
            except Exception as e:
                errs2.append(repr(e))
    ts = [threading.Thread(target=syncer), threading.Thread(target=puller)]
    [t.start() for t in ts]; ts[1].join(120); stop.set(); ts[0].join(30)
    check('forced syncs interleaved with pull-backs: no errors', errs2 == [], str(errs2[:2]))
    import inspect
    held = []
    orig_acq = sb._pull_lock
    class Spy:
        def __enter__(s): held.append(True); return orig_acq.__enter__()
        def __exit__(s, *a): return orig_acq.__exit__(*a)
    sb._pull_lock = Spy()
    sb._file_sync.sync(force=True); sb.before_command()
    sb._pull_lock = orig_acq
    check('file sync (forced and pre-command) takes the pull-back lock', len(held) >= 2, str(held))
    sb._persistent = False
    sb.close()

shutil.rmtree(tmp, ignore_errors=True)
print(f'failures={fails}')
sys.exit(1 if fails else 0)
