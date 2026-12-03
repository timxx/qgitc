# -*- coding: utf-8 -*-

import os

from PySide6.QtCore import QObject, Signal

from qgitc.common import logger
from qgitc.gitutils import Git, GitProcess
from qgitc.qtstreamingprocess import QtStreamingProcess


class DataFetcher(QObject):

    fetchFinished = Signal(int)

    # Fetchers whose owner runs an event loop (the GUI thread) start their own
    # pump timer in QtStreamingProcess.start(); fetchers driven by a worker's
    # pump loop (see logsfetcherqprocessworker) set this to False and are
    # pumped from there.
    autoPump = True

    def __init__(self, parent=None):
        super(DataFetcher, self).__init__(parent)
        # Diff and blame output is appended to a view as it arrives, so drain
        # the child often enough to keep that smooth.
        self._runner = QtStreamingProcess(
            self, interval=10, autoPump=self.autoPump)
        self._runner.dataAvailable.connect(self._appendData)
        self._runner.errorAvailable.connect(self._appendError)
        self._runner.finished.connect(self._onFinished)
        self._dataChunk = None
        self._separator = b'\n'
        self._errorData = b''
        self._cwd = None
        self._exitCode = 0
        self._active = False

    @property
    def process(self):
        return self._runner.process if self._active else None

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

        gitArgs = self.makeArgs(args)
        cwd = self._cwd if self._cwd else Git.REPO_DIR

        env = os.environ.copy()
        env["LANGUAGE"] = "en_US"

        self._active = True

        gitBin = GitProcess.GIT_BIN
        if not gitBin:
            # Reported by the first pump()/timer tick, so a failed start still
            # finishes the fetch asynchronously.
            error = FileNotFoundError("git executable not found")
            self._runner.failToStart(error)
            logger.warning("Failed to start git: %s", error)
            return

        if not self._runner.start([gitBin] + gitArgs, cwd=cwd, env=env):
            logger.warning("Failed to start git: %s", self._runner.startError)

    def pump(self, timeout: float = 0.0) -> bool:
        """Drain the child and return True while it is still running.

        Must be called from the thread that owns the fetcher. Fetchers whose
        ``autoPump`` is False are driven from the worker loop this way; the
        output is parsed as it arrives either way.
        """
        if not self._active:
            return False

        return self._runner.pump(timeout)

    def deactivate(self):
        """Mark the fetcher inactive without blocking on the child process.

        The child is detached and stopped on a background thread, so its pipes
        are still drained and it cannot keep running unnoticed.  cancel() does
        the same but also logs the cancellation.
        """
        self._runner.abandon()
        self._active = False
        self._dataChunk = None

    def cancel(self):
        """Stop the fetcher's child without blocking the caller.

        The child is terminated on a background thread; callers that need it
        gone synchronously must wait for the process themselves.
        """
        hadProcess = self._runner.process is not None
        self._runner.abandon()
        if hadProcess:
            logger.info("Cancel git process")

        self._active = False
        self._dataChunk = None

    def _appendError(self, data: bytes):
        if data:
            self._errorData += data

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

    def _onFinished(self, exitCode):
        self._active = False
        if self._dataChunk:
            self.parse(self._dataChunk)
            self._dataChunk = None

        self._exitCode = 0 if exitCode is None else exitCode
        self.fetchFinished.emit(self._exitCode)
