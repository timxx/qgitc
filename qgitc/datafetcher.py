# -*- coding: utf-8 -*-

import os

from PySide6.QtCore import QObject, QProcess, QProcessEnvironment, Signal

from qgitc.common import logger
from qgitc.gitutils import Git, GitProcess
from qgitc.subprocessrunner import StreamingProcess


class DataFetcher(QObject):

    fetchFinished = Signal(int)

    def __init__(self, parent=None):
        super(DataFetcher, self).__init__(parent)
        self._process = None
        self._dataChunk = None
        self._separator = b'\n'
        self._errorData = b''
        self._cwd = None
        self._exitCode = 0
        self._active = False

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

    def _ensureProcess(self):
        if self._process is not None:
            return

        # Reuse one QProcess; deleteLater after finished crashes PySide
        self._process = QProcess(self)
        self._process.readyReadStandardOutput.connect(self.onDataAvailable)
        self._process.readyReadStandardError.connect(self.onProcessError)
        self._process.finished.connect(self.onDataFinished)

    def onDataAvailable(self):
        if not self._active or not self._process:
            return
        self._appendData(self._process.readAllStandardOutput().data())

    def onProcessError(self):
        if not self._active or not self._process:
            return
        data = self._process.readAllStandardError().data()
        self._errorData += data

    def onDataFinished(self, exitCode, exitStatus):
        if not self._active:
            return
        # Stale finished from cancel/kill after the next start()
        if self._process.state() != QProcess.NotRunning:
            return

        self._active = False
        if self._dataChunk:
            self.parse(self._dataChunk)
            self._dataChunk = None

        self._exitCode = exitCode
        self.fetchFinished.emit(exitCode)

    def deactivate(self):
        """Mark the fetcher inactive without waiting for the process to stop.
        The running process (if any) will be terminated on the next fetch() call.
        Use this from the GUI thread to avoid blocking; use cancel() when you need
        the process fully stopped before proceeding.
        """
        self._active = False
        self._dataChunk = None

    def cancel(self):
        if self._process:
            logger.info("Cancel git process")
            self._active = False
            if self._process.state() != QProcess.NotRunning:
                self._process.close()
                self._process.waitForFinished(100)
                if self._process.state() == QProcess.Running:
                    logger.warning("Kill git process")
                    self._process.kill()

        self._dataChunk = None

    def makeArgs(self, args):
        """Implement in subclass"""
        return []

    def reset(self):
        self._errorData = b''

    def fetch(self, *args):
        self.cancel()
        self.reset()

        git_args = self.makeArgs(args)

        self._ensureProcess()
        cwd = self._cwd if self._cwd else Git.REPO_DIR
        self._process.setWorkingDirectory(cwd)

        env = QProcessEnvironment.systemEnvironment()
        env.insert("LANGUAGE", "en_US")
        self._process.setProcessEnvironment(env)

        self._process.start(GitProcess.GIT_BIN, git_args)
        self._active = True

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


class SubprocessDataFetcher(DataFetcher):
    """Data fetcher backed by a Qt-free subprocess (see subprocessrunner).

    QProcess::start() does not release the Python GIL on PySide6 (the binding
    lacks allow-thread for it), so starting a QProcess from a worker thread
    can deadlock: the worker holds the GIL while waiting for a Qt connection
    lock, while the GUI thread holds that lock inside ~QObject and waits for
    the GIL (see 451e73a9/50b04e8d). This class runs git through
    subprocess.Popen instead and is driven by pump() from the owning thread's
    event loop, so no Qt object is created or destroyed in the worker thread.
    """

    def __init__(self, parent=None):
        super(SubprocessDataFetcher, self).__init__(parent)
        self._startError = None

    def pump(self, timeout: float = 0.0) -> bool:
        """Read available output; return True while the process still runs."""
        if not self._active:
            return False

        if self._startError is not None:
            logger.warning("Failed to start git: %s", self._startError)
            self._startError = None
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

    def _finishProcess(self, exitCode):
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

    def cancel(self):
        process = self._process
        self._process = None
        self._active = False
        self._dataChunk = None
        if process is not None:
            logger.info("Cancel git process")
            process.close()

    def fetch(self, *args):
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
            return

        try:
            process = StreamingProcess([gitBin] + git_args, cwd=cwd, env=env)
            process.start()
        except OSError as e:
            self._startError = e
            return

        self._process = process
