# -*- coding: utf-8 -*-

import os

from PySide6.QtCore import QObject, QTimer, Signal

from qgitc.common import logger
from qgitc.gitutils import Git, GitProcess
from qgitc.subprocessrunner import StreamingProcess

# How often a GUI-thread fetcher drains its child. Diff and blame output is
# appended to a view as it arrives, so a short interval keeps it smooth without
# spinning the event loop.
_PUMP_INTERVAL_MS = 10


class DataFetcher(QObject):

    fetchFinished = Signal(int)

    # Fetchers whose owner runs an event loop (the GUI thread) start their own
    # pump timer in fetch(); fetchers that are driven by a worker's pump loop
    # (see logsfetcherqprocessworker) set this to False and are pumped from
    # there.
    autoPump = True

    def __init__(self, parent=None):
        super(DataFetcher, self).__init__(parent)
        self._process: StreamingProcess = None
        self._dataChunk = None
        self._separator = b'\n'
        self._errorData = b''
        self._cwd = None
        self._exitCode = 0
        self._active = False
        self._startError = None
        self._pumpTimer = None

    @property
    def process(self):
        return self._process if self._active else None

    @property
    def dataChunk(self):
        return self._dataChunk

    @property
    def separator(self):
        return self._separator

    @separator.setter
    def separator(self, sep):
        self._separator = sep

    @property
    def errorData(self):
        return self._errorData

    @property
    def cwd(self):
        return self._cwd

    @cwd.setter
    def cwd(self, cwd):
        self._cwd = cwd

    def parse(self, data):
        """Implement in subclass"""
        pass

    def makeArgs(self, args):
        """Implement in subclass"""
        return []

    def reset(self):
        self._errorData = b''

    def fetch(self, *args):
        """Start git with the arguments built by :meth:`makeArgs`.

        The child runs through the Qt-free runner: ``QProcess::start()`` holds
        the Python GIL on PySide6 while it waits for a Qt connection lock, and
        any thread that holds that lock and needs the GIL (``~QObject`` of a
        Python owned object) deadlocks against it (451e73a9, 50b04e8d).
        """
        self.cancel()
        self.reset()

        git_args = self.makeArgs(args)
        cwd = self._cwd if self._cwd else Git.REPO_DIR

        env = os.environ.copy()
        env["LANGUAGE"] = "en_US"

        self._startError = None
        self._active = True

        gitBin = GitProcess.GIT_BIN
        if not gitBin:
            self._startError = FileNotFoundError("git executable not found")
        else:
            try:
                process = StreamingProcess(
                    [gitBin] + git_args, cwd=cwd, env=env)
                process.start()
            except OSError as e:
                # Reported by the first pump()/timer tick, so a failed start
                # still finishes the fetch asynchronously.
                self._startError = e
            else:
                self._process = process

        if self.autoPump:
            self._startPumpTimer()

    def pump(self, timeout: float = 0.0) -> bool:
        """Drain the child and return True while it is still running.

        Must be called from the thread that owns the fetcher. The output is
        parsed as it arrives, which keeps the streaming behaviour of the
        QProcess based fetchers.
        """
        if not self._active:
            return False

        if self._startError is not None:
            error = self._startError
            self._startError = None
            logger.warning("Failed to start git: %s", error)
            self._finishProcess(-1)
            return False

        if self._process is None:
            return False

        stdout, stderr, done = self._process.pump(timeout)
        if stderr:
            self._errorData += stderr
        if stdout:
            self._appendData(stdout)

        if done:
            self._finishProcess(self._process.poll())
            return False

        return True

    def deactivate(self):
        """Mark the fetcher inactive without waiting for the process to stop.

        Use this from the GUI thread to avoid blocking; use cancel() when you
        need the process fully stopped before proceeding. A running child is
        closed lazily on the next fetch() call.
        """
        self._stopPumpTimer()
        self._active = False
        self._dataChunk = None

    def cancel(self):
        self._stopPumpTimer()
        self._startError = None
        self._active = False

        process = self._process
        self._process = None
        if process is not None:
            logger.info("Cancel git process")
            process.close()

        self._dataChunk = None

    def _appendData(self, data: bytes):
        if not data:
            return
        if self._dataChunk:
            data = self._dataChunk + data
            self._dataChunk = None

        if data[-1] != ord(self.separator):
            idx = data.rfind(self.separator)

            if idx != -1:
                idx += 1
                self._dataChunk = data[idx:]
                data = data[:idx]
            else:
                self._dataChunk = data
                data = None

        if data:
            self.parse(data)

    def _finishProcess(self, exitCode):
        self._stopPumpTimer()
        self._active = False
        if self._dataChunk:
            self.parse(self._dataChunk)
            self._dataChunk = None

        process = self._process
        self._process = None
        if process is not None:
            process.close()

        self._exitCode = 0 if exitCode is None else exitCode
        self.fetchFinished.emit(self._exitCode)

    def _startPumpTimer(self):
        if self._pumpTimer is None:
            self._pumpTimer = QTimer(self)
            self._pumpTimer.setSingleShot(True)
            self._pumpTimer.timeout.connect(self._onPumpTimeout)
        self._pumpTimer.start(0)

    def _stopPumpTimer(self):
        if self._pumpTimer is not None:
            self._pumpTimer.stop()

    def _onPumpTimeout(self):
        if not self._active:
            return
        if self.pump(_PUMP_INTERVAL_MS / 1000.0):
            self._pumpTimer.start(_PUMP_INTERVAL_MS)
