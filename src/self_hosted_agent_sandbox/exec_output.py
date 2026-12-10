"""``kubectl exec`` output as a shell would give it.

``kubectl exec`` prints ``command terminated with exit code N`` on its own stderr whenever the remote
command exits non-zero. Callers that read stdout and stderr merged (an agent's terminal tool) then see
that line as if the command printed it; a poller reading a result file with ``cat f 2>/dev/null``
reads it as the file's content while the file is still missing.

:func:`spawn` starts the exec with stdout and stderr on one pipe (order kept) and a thread that copies it
to the pipe the caller reads, holding back only the last 64 bytes until the exec exits. If it exited with
N != 0 and the output ends with that exact trailer, the trailer is dropped. Everything else, the exit code
included, is unchanged. ``poll()`` reports the exit only after the copy is complete, so a caller that
drains until shortly after exit never loses a tail. :func:`strip_trailer` does the same for a finished
``(output, returncode)`` pair.
"""
from __future__ import annotations

import os
import re
import selectors
import subprocess
import threading
import time

_HOLD = 64
_AFTER_EXIT_S = 1.5
_TRAILER = re.compile(rb"command terminated with exit code (\d+)\r?\n?\Z")
_TRAILER_TEXT = re.compile(r"command terminated with exit code (\d+)\r?\n?\Z")


def strip_trailer(output: str, returncode: int) -> str:
    """``output`` without kubectl's own ``command terminated with exit code <returncode>`` tail."""
    if returncode:
        m = _TRAILER_TEXT.search(output)
        if m and int(m.group(1)) == returncode:
            return output[:m.start()]
    return output
class KubectlExec:
    """Popen-like handle (stdout, stdin, poll, wait, kill, returncode, pid: what agent frameworks' process
    drains use, e.g. Hermes's ``_wait_for_process``) over one ``kubectl exec`` whose merged output is
    filtered as described above. ``_hermes_stdin_thread`` is the attribute name such drains join."""

    def __init__(self, argv: list[str], stdin_data: str | None = None):
        r_raw, w_raw = os.pipe()
        r_out = w_out = -1
        try:
            r_out, w_out = os.pipe()
            self._proc = subprocess.Popen(argv, stdout=w_raw, stderr=w_raw,
                                          stdin=subprocess.PIPE if stdin_data is not None else subprocess.DEVNULL)
        except BaseException:
            for fd in (r_raw, w_raw, r_out, w_out):
                if fd >= 0:
                    os.close(fd)
            raise
        os.close(w_raw)  # kubectl holds the only write end: EOF when it (and its children) are done
        self._w_out = w_out
        self.stdout = os.fdopen(r_out, "r", encoding="utf-8", errors="replace")
        self.stdin = None
        self.pid = self._proc.pid
        self._done = threading.Event()
        try:
            self._copier = threading.Thread(target=self._copy, args=(r_raw,), daemon=True)
            self._copier.start()
            if stdin_data is not None:
                self._hermes_stdin_errors: list[BaseException] = []
                self._hermes_stdin_thread = threading.Thread(target=self._feed, args=(stdin_data,), daemon=True)
                self._hermes_stdin_thread.start()
        except BaseException:
            self._proc.kill()
            raise

    # ---- plumbing ---------------------------------------------------------------------------------
    def _feed(self, data: str) -> None:
        stdin = self._proc.stdin
        assert stdin is not None
        try:
            stdin.write(data.encode("utf-8", "surrogateescape"))
        except UnicodeEncodeError as e:  # recorded like Hermes's own _pipe_stdin
            self._hermes_stdin_errors.append(e)
        except (BrokenPipeError, OSError, ValueError):
            pass
        finally:
            try:
                stdin.close()
            except OSError:
                pass

    def _write_all(self, data: bytes) -> None:
        view = memoryview(data)
        while view:
            n = os.write(self._w_out, view)
            view = view[n:]

    def _copy(self, r_raw: int) -> None:
        held = b""  # the last bytes read: the trailer, if any, is in here when kubectl exits
        exited_at = None
        try:
            with selectors.DefaultSelector() as sel:
                sel.register(r_raw, selectors.EVENT_READ)
                while True:
                    if not sel.select(0.2):
                        # Same bound as Hermes's own drain: a child of kubectl (e.g. an exec credential
                        # plugin) may keep the pipe open after kubectl is gone; do not wait for it.
                        if self._proc.poll() is not None:
                            exited_at = exited_at or time.monotonic()
                            if time.monotonic() - exited_at > _AFTER_EXIT_S:
                                break
                        continue
                    chunk = os.read(r_raw, 65536)
                    if not chunk:
                        break
                    buf = held + chunk
                    if len(buf) > _HOLD:
                        self._write_all(buf[:-_HOLD])
                        buf = buf[-_HOLD:]
                    held = buf
            rc = self._proc.wait()
            m = _TRAILER.search(held)  # also after output that did not end in a newline
            if rc != 0 and m and int(m.group(1)) == rc:
                held = held[:m.start()]
            if held:
                self._write_all(held)
        except OSError:
            pass  # Hermes closed its end (timeout/kill): nobody is reading any more
        finally:
            try:
                os.close(r_raw)
            except OSError:
                pass
            try:
                os.close(self._w_out)
            except OSError:
                pass
            self._done.set()

    # ---- Popen surface Hermes uses ----------------------------------------------------------------
    @property
    def returncode(self):
        return self._proc.returncode if self._done.is_set() else None

    def poll(self):
        if self._proc.poll() is None:
            return None
        if not self._done.wait(0.2):  # output still being copied: report the exit once it is all through
            return None
        return self._proc.returncode

    def wait(self, timeout: float | None = None) -> int:
        rc = self._proc.wait(timeout=timeout)
        self._done.wait(5)
        return rc

    def communicate(self, input=None, timeout: float | None = None) -> tuple[str, None]:
        """Like Popen.communicate with stderr merged: (all output, None). Input goes through stdin_data.
        ``timeout`` bounds the whole call (draining included) and raises subprocess.TimeoutExpired. As with
        Popen, the usual retry (kill, then communicate() again) returns the complete output: one reader per
        handle keeps draining into the handle across calls."""
        deadline = None if timeout is None else time.monotonic() + timeout
        if getattr(self, "_drain", None) is None:
            self._drained: list[str] = []
            self._drain = threading.Thread(target=lambda: self._drained.append(self.stdout.read()), daemon=True)
            self._drain.start()
        self._drain.join(None if deadline is None else max(0.0, deadline - time.monotonic()))
        if self._drain.is_alive():
            raise subprocess.TimeoutExpired(self._proc.args, timeout)
        self.wait(timeout=None if deadline is None else max(0.0, deadline - time.monotonic()))
        return "".join(self._drained), None

    def kill(self) -> None:
        self._proc.kill()

    def terminate(self) -> None:
        self._proc.terminate()

    def send_signal(self, sig) -> None:
        self._proc.send_signal(sig)


def spawn(argv: list[str], stdin_data: str | None = None) -> KubectlExec:
    return KubectlExec(argv, stdin_data)
