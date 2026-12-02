# -*- coding: utf-8 -*-
"""Streaming child processes that never touch Qt.

``QProcess`` is the obvious choice for showing git output while it is still
being produced, but it locks the calling thread twice:

* its per-object connection mutex comes from Qt's 131-slot address-hashed
  ``_q_ObjectMutexPool``, which unrelated objects share by design;
* ``QProcess::start()`` enters Qt from C++, and PySide does not release the
  GIL around that binding, so the calling thread holds the GIL while it waits
  for that mutex.

On the other side, destroying a Python-owned ``QObject`` from the GUI thread's
event dispatch (``~QObject`` inside ``sendPostedEvents``) needs the GIL while
it already holds a mutex from the same pool.  The two sides together are a
textbook lock-order inversion that freezes the whole process - and a worker
thread starting a process is exactly one of the two sides.

This module deliberately has no Qt import: a process can be started, pumped
and waited on from any thread, and the owner never holds a Qt lock while it
waits.
"""

import os
import queue
import selectors
import subprocess
import threading
import time

_CHUNK_SIZE = 64 * 1024


class StreamingProcess:
    """A child process whose stdout and stderr are read incrementally.

    The owner drives the object from one thread: call :meth:`start`, then
    :meth:`pump` in a loop (or :meth:`wait` for the exit code) and
    :meth:`close` when done.  ``pump`` never blocks for longer than its
    timeout and it returns whatever arrived meanwhile, which keeps git's
    output visible while the command is still running.
    """

    def __init__(self, args, cwd=None, env=None, stdin=False):
        self._args = [str(arg) for arg in args]
        self._cwd = cwd
        self._env = env
        self._stdinWanted = stdin
        self._proc = None
        self._selector = None
        self._queue = None
        self._readers = []
        self._eof = set()
        self._pendingOut = bytearray()
        self._pendingErr = bytearray()

    def __repr__(self):
        state = "running" if self.running else "stopped"
        return f"StreamingProcess({self._args!r}, {state})"

    @property
    def args(self):
        return list(self._args)

    @property
    def pid(self):
        return self._proc.pid if self._proc is not None else None

    @property
    def running(self):
        return self._proc is not None and self._proc.poll() is None

    @property
    def finished(self):
        """True once both pipes are closed and the process has been reaped."""
        return self._proc is not None and len(self._eof) == 2 and \
            self._proc.poll() is not None

    @property
    def returncode(self):
        return self._proc.poll() if self._proc is not None else None

    def start(self):
        """Start the child process.

        Raises :class:`FileNotFoundError` (or another ``OSError``) when the
        program cannot be started at all, so callers can report a friendly
        error instead of a silently dead fetcher.
        """
        if self._proc is not None:
            raise RuntimeError("process already started")

        kwargs = {
            "cwd": self._cwd,
            "env": self._env,
            "stdin": subprocess.PIPE if self._stdinWanted
                     else subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "bufsize": 0,
        }
        if os.name == "nt":
            kwargs["creationflags"] = getattr(
                subprocess, "CREATE_NO_WINDOW", 0)

        self._proc = subprocess.Popen(self._args, **kwargs)
        if os.name == "nt":
            self._startReaders()
        else:
            self._startSelector()
        return self

    def poll(self):
        """Return the exit code when the child has exited, else ``None``."""
        return self._proc.poll() if self._proc is not None else None

    def pump(self, timeout=0.05):
        """Wait up to *timeout* seconds and return ``(stdout, stderr, done)``.

        ``stdout``/``stderr`` hold the bytes that arrived since the previous
        call (they may be empty) and ``done`` is True once the process has
        exited and both pipes reached EOF.
        """
        if self._proc is None:
            raise RuntimeError("process is not started")

        self._readAvailable(timeout)

        out = bytes(self._pendingOut)
        err = bytes(self._pendingErr)
        self._pendingOut.clear()
        self._pendingErr.clear()
        return out, err, self.finished

    def wait(self, timeout=None):
        """Wait for the child to exit, keeping its pipes drained.

        Bytes read while waiting are kept and handed out by the next
        :meth:`pump` call, so waiting on a chatty child cannot deadlock it on
        a full pipe.  Returns the exit code, or ``None`` on timeout.
        """
        if self._proc is None:
            raise RuntimeError("process is not started")

        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            if deadline is None:
                sliceTimeout = 0.05
            else:
                sliceTimeout = max(0.0, min(0.05, deadline - time.monotonic()))
            self._readAvailable(sliceTimeout)

            if self.finished:
                return self._proc.poll()
            if deadline is not None and time.monotonic() >= deadline:
                return None

    def write(self, data: bytes):
        """Write bytes to the child's stdin (needs ``stdin=True``).

        A child that stopped reading makes the write fail with
        ``BrokenPipeError``; the input side is then closed and the call is
        ignored instead of raising into the pump loop.
        """
        if self._proc is None:
            raise RuntimeError("process is not started")

        stream = self._proc.stdin
        if stream is None:
            raise RuntimeError("process has no stdin")

        try:
            stream.write(data)
            stream.flush()
        except (BrokenPipeError, OSError, ValueError):
            self.closeStdin()

    def closeStdin(self):
        """Close the child's stdin, signalling end of input. Idempotent."""
        if self._proc is None:
            return

        stream = self._proc.stdin
        self._proc.stdin = None
        if stream is not None:
            try:
                stream.close()
            except (OSError, ValueError):
                pass

    def kill(self):
        """Kill the child process if it is still running."""
        if self._proc is not None and self._proc.poll() is None:
            try:
                self._proc.kill()
            except OSError:
                pass

    def close(self, terminateTimeout=0.1):
        """Stop the child and release every handle.

        The child gets ``terminateTimeout`` seconds to exit on SIGTERM (or a
        Windows ``TerminateProcess``) before it is killed.
        """
        proc = self._proc
        if proc is None:
            return

        self.closeStdin()

        if proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass
            try:
                proc.wait(timeout=terminateTimeout)
            except subprocess.TimeoutExpired:
                self.kill()
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    pass

        self._readAvailable(0)
        self._release()

    # --- platform specific readers ------------------------------------

    def _startSelector(self):
        self._selector = selectors.DefaultSelector()
        for stream in (self._proc.stdout, self._proc.stderr):
            self._selector.register(
                stream.fileno(), selectors.EVENT_READ, stream)

    def _startReaders(self):
        self._queue = queue.Queue()
        for stream, kind in ((self._proc.stdout, "stdout"),
                             (self._proc.stderr, "stderr")):
            thread = threading.Thread(
                target=self._readLoop, args=(stream, kind), daemon=True)
            thread.start()
            self._readers.append(thread)

    def _readLoop(self, stream, kind):
        fd = stream.fileno()
        while True:
            try:
                chunk = os.read(fd, _CHUNK_SIZE)
            except (OSError, ValueError):
                chunk = b""
            if not chunk:
                self._queue.put((kind, None))
                return
            self._queue.put((kind, chunk))

    def _readAvailable(self, timeout):
        if self._proc is None:
            return
        if os.name == "nt":
            if self._queue is not None:
                self._readQueue(timeout)
        elif self._selector is not None:
            self._readSelector(timeout)

    def _readSelector(self, timeout):
        if self._selector.get_map():
            events = self._selector.select(max(0.0, timeout))
        else:
            if timeout > 0:
                time.sleep(min(timeout, 0.05))
            events = []

        for key, _ in events:
            stream = key.data
            try:
                chunk = os.read(stream.fileno(), _CHUNK_SIZE)
            except OSError:
                chunk = b""
            self._accept(key.data, chunk)

    def _readQueue(self, timeout):
        end = time.monotonic() + max(0.0, timeout)
        while True:
            try:
                kind, chunk = self._queue.get_nowait()
            except queue.Empty:
                remaining = end - time.monotonic()
                if remaining <= 0:
                    return
                try:
                    kind, chunk = self._queue.get(timeout=remaining)
                except queue.Empty:
                    return
            self._acceptKind(kind, chunk)

    def _accept(self, stream, chunk):
        kind = "stdout" if stream is self._proc.stdout else "stderr"
        self._acceptKind(kind, chunk)

    def _acceptKind(self, kind, chunk):
        # b"" from os.read() and None from the reader threads both mean EOF
        if not chunk:
            if kind not in self._eof:
                self._eof.add(kind)
                if self._selector is not None:
                    stream = self._proc.stdout if kind == "stdout" \
                        else self._proc.stderr
                    try:
                        self._selector.unregister(stream.fileno())
                    except (KeyError, ValueError):
                        pass
            return

        if kind == "stdout":
            self._pendingOut += chunk
        else:
            self._pendingErr += chunk

    def _release(self):
        # every handle is gone, so nothing more can arrive
        self._eof.update(("stdout", "stderr"))

        if self._selector is not None:
            try:
                self._selector.close()
            except (OSError, ValueError):
                pass
            self._selector = None

        for stream in (self._proc.stdout, self._proc.stderr):
            try:
                stream.close()
            except (OSError, ValueError):
                pass

        for thread in self._readers:
            thread.join(0.5)
        self._readers = []
