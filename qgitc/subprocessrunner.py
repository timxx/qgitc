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

import logging
import os
import queue
import selectors
import signal
import subprocess
import threading
import time

logger = logging.getLogger(__name__)

_CHUNK_SIZE = 64 * 1024

if os.name == "nt":
    import ctypes
    import ctypes.wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class _BasicLimitInformation(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", ctypes.wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", ctypes.wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", ctypes.wintypes.DWORD),
            ("SchedulingClass", ctypes.wintypes.DWORD),
        ]

    class _IoCounters(ctypes.Structure):
        _fields_ = [(name, ctypes.c_uint64) for name in (
            "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
            "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

    class _ExtendedLimitInformation(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _BasicLimitInformation),
            ("IoInfo", _IoCounters),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
    _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
    _kernel32.CreateJobObjectW.restype = ctypes.c_void_p
    _kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
    _kernel32.SetInformationJobObject.argtypes = [
        ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
    _kernel32.AssignProcessToJobObject.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p]
    _kernel32.TerminateJobObject.argtypes = [ctypes.c_void_p, ctypes.c_uint]
    _kernel32.CloseHandle.argtypes = [ctypes.c_void_p]

    def _createKillJob(handle):
        """Put *handle* into a job object that kills its members on close.

        ``git.exe`` on Windows is a launcher: killing it leaves the real
        ``git.exe`` it spawned alive, and that grandchild keeps the stdout
        pipe open.  Closing our read end while a read on it is still pending
        then blocks the caller - a GUI freeze.  The job object kills the
        whole tree instead.
        """
        job = _kernel32.CreateJobObjectW(None, None)
        if not job:
            logger.warning("Failed to create the kill job: error %s",
                           ctypes.get_last_error())
            return None

        info = _ExtendedLimitInformation()
        info.BasicLimitInformation.LimitFlags = \
            _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        ok = _kernel32.SetInformationJobObject(
            job, _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
            ctypes.byref(info), ctypes.sizeof(info))
        if not ok or not _kernel32.AssignProcessToJobObject(
                ctypes.c_void_p(job), ctypes.c_void_p(handle)):
            logger.warning(
                "Failed to assign the child to its kill job: error %s; "
                "grandchildren may survive", ctypes.get_last_error())
            _kernel32.CloseHandle(ctypes.c_void_p(job))
            return None
        return job

    def _terminateJob(job):
        _kernel32.TerminateJobObject(ctypes.c_void_p(job), 1)

    def _closeJob(job):
        _kernel32.CloseHandle(ctypes.c_void_p(job))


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
        # ``stdin`` is either False (no input), True (a pipe the owner writes
        # to) or a path whose contents become the child's stdin.  Writes to a
        # pipe are handed to a writer thread: a child that reads its input
        # lazily would otherwise block the caller for as long as it works.
        self._stdinWanted = stdin is True
        self._stdinPath = stdin if isinstance(stdin, str) else None
        self._stdinQueue = queue.Queue()
        self._stdinClosed = False
        self._stdinThread = None
        self._proc = None
        self._job = None
        self._selector = None
        self._queue = None
        self._readers = []
        self._eof = set()
        self._pendingOut = bytearray()
        self._pendingErr = bytearray()
        self._closed = False
        self._killed = False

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

    @property
    def crashed(self):
        """True when the child died from a crash, not from a normal exit.

        A signal death is negative on POSIX.  On Windows an unhandled
        exception yields a status code in the NTSTATUS range, which is
        positive (0xC0000005 for an access violation), so testing for a
        negative code there never matches.
        """
        code = self.returncode
        if code is None or self._killed:
            return False
        if os.name == "nt":
            return code >= 0x80000000
        return code < 0

    def start(self):
        """Start the child process.

        Raises :class:`FileNotFoundError` (or another ``OSError``) when the
        program cannot be started at all, so callers can report a friendly
        error instead of a silently dead fetcher.
        """
        if self._proc is not None:
            raise RuntimeError("process already started")

        stdin = subprocess.DEVNULL
        inputFile = None
        if self._stdinWanted:
            stdin = subprocess.PIPE
        elif self._stdinPath is not None:
            inputFile = open(self._stdinPath, "rb")
            stdin = inputFile

        kwargs = {
            "cwd": self._cwd,
            "env": self._env,
            "stdin": stdin,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "bufsize": 0,
        }
        if os.name == "nt":
            kwargs["creationflags"] = getattr(
                subprocess, "CREATE_NO_WINDOW", 0)
        else:
            # Own process group so kill() can reach the whole tree, not just
            # the direct child (``git submodule foreach`` spawns subshells).
            kwargs["start_new_session"] = True

        try:
            self._proc = subprocess.Popen(self._args, **kwargs)
        finally:
            if inputFile is not None:
                inputFile.close()
        if self._stdinWanted:
            self._stdinThread = threading.Thread(
                target=self._writeLoop, name="stdin-writer", daemon=True)
            self._stdinThread.start()
        if os.name == "nt":
            self._job = _createKillJob(int(self._proc._handle))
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
        """Queue bytes for the child's stdin (needs ``stdin=True``).

        The bytes are handed to a writer thread, so this never waits for the
        child to consume them: a child that reads its input lazily (``git
        diff-tree --stdin`` reads one commit per line) would otherwise block
        the caller for as long as it works.
        """
        if self._proc is None:
            raise RuntimeError("process is not started")
        if not self._stdinWanted:
            raise RuntimeError("process has no stdin")
        if self._stdinClosed:
            raise RuntimeError("stdin is closed")

        self._stdinQueue.put(bytes(data))

    def closeStdin(self):
        """Close the child's stdin, signalling end of input. Idempotent.

        Queued writes are still delivered; the writer thread closes the pipe
        once it reaches the end of the queue.
        """
        if self._proc is None or self._stdinClosed:
            return

        self._stdinClosed = True
        if self._stdinWanted:
            self._stdinQueue.put(None)
            return

        stream = self._proc.stdin
        self._proc.stdin = None
        if stream is not None:
            try:
                stream.close()
            except (OSError, ValueError):
                pass

    def _writeLoop(self):
        """Deliver queued writes from a thread of its own (see ``write``)."""
        proc = self._proc
        stream = proc.stdin
        try:
            while True:
                data = self._stdinQueue.get()
                if data is None:
                    break
                try:
                    stream.write(data)
                    stream.flush()
                except (BrokenPipeError, OSError, ValueError):
                    # The child stopped reading; dropping the rest is fine, it
                    # is gone or about to be.
                    break
        finally:
            try:
                stream.close()
            except (OSError, ValueError):
                pass
            proc.stdin = None

    def kill(self):
        """Kill the child process and everything it spawned."""
        proc = self._proc
        if proc is None:
            return

        self._killed = True
        if os.name == "nt":
            if self._job is not None:
                _terminateJob(self._job)
                try:
                    proc.wait(timeout=0.2)
                except subprocess.TimeoutExpired:
                    pass
                return
            if proc.poll() is None:
                try:
                    proc.kill()
                except OSError:
                    pass
            return

        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            if proc.poll() is None:
                try:
                    proc.kill()
                except OSError:
                    pass

    def terminate(self):
        """Ask the child (and its process group) to exit on its own."""
        proc = self._proc
        if proc is None or proc.poll() is not None:
            return

        self._killed = True
        if os.name == "nt":
            try:
                proc.terminate()
            except OSError:
                pass
            return

        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except OSError:
            try:
                proc.terminate()
            except OSError:
                pass

    def close(self, terminateTimeout=0.1):
        """Stop the child and release every handle.

        The child gets ``terminateTimeout`` seconds to exit on SIGTERM (or a
        Windows ``TerminateProcess``) before it is killed.
        """
        if self._closed:
            return
        self._closed = True
        proc = self._proc
        if proc is None:
            return

        self.closeStdin()

        if proc.poll() is None:
            self.terminate()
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
        # Every handle is about to go, so nothing more can arrive.  A process
        # the child left behind still holds the write end of the pipes though,
        # and closing our read end while a read is pending blocks the caller
        # (Windows: the CRT fd lock).  Remove the whole tree first.
        if os.name == "nt":
            if self._job is not None:
                _terminateJob(self._job)
        elif self._proc.poll() is None:
            # The child was already reaped: its pid (and process group) may
            # already belong to someone else by now.
            try:
                os.killpg(self._proc.pid, signal.SIGKILL)
            except OSError:
                pass

        for thread in self._readers:
            thread.join(0.5)
        self._readers = []

        if self._stdinThread is not None:
            self._stdinThread.join(0.2)
            self._stdinThread = None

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

        if os.name == "nt" and self._job is not None:
            _closeJob(self._job)
            self._job = None
