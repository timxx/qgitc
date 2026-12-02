# -*- coding: utf-8 -*-

import os
import shlex
from typing import Union

from PySide6.QtCore import QObject, QTimer, Signal

from qgitc.common import logger
from qgitc.subprocessrunner import StreamingProcess


class ActionRunner(QObject):
    """Run a user configured command and stream its output.

    The child is started through the Qt-free :class:`StreamingProcess`
    runner: ``QProcess::start()`` keeps the Python GIL in PySide6 while it
    waits for a Qt connection lock, which can deadlock against a thread that
    holds that lock and waits for the GIL.  A single shot timer pumps the
    child so the owner's event loop stays responsive.
    """

    finished = Signal(int)
    stdoutAvailable = Signal(bytes)
    stderrAvailable = Signal(bytes)

    _PUMP_INTERVAL_MS = 20

    def __init__(self, separator=b'\n', parent=None):
        super().__init__(parent)
        self._process = None
        self._stdoutChunk = None
        self._stderrChunk = None
        self._separator = separator
        self._startError = None
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._pump)
        self.exitCode = 0

    def _emitStdout(self, data: bytes):
        if data and self._separator:
            if self._stdoutChunk:
                data = self._stdoutChunk + data
                self._stdoutChunk = None

            if data[-1] != ord(self._separator):
                idx = data.rfind(self._separator)

                if idx != -1:
                    idx += 1
                    self._stdoutChunk = data[idx:]
                    data = data[:idx]
                else:
                    self._stdoutChunk = data
                    data = None
        if data:
            self.stdoutAvailable.emit(data)

    def _emitStderr(self, data: bytes):
        if data and self._separator:
            if self._stderrChunk:
                data = self._stderrChunk + data
                self._stderrChunk = None

            if data[-1] != ord(self._separator):
                idx = data.rfind(self._separator)

                if idx != -1:
                    idx += 1
                    self._stderrChunk = data[idx:]
                    data = data[:idx]
                else:
                    self._stderrChunk = data
                    data = None
        if data:
            self.stderrAvailable.emit(data)

    def _pump(self):
        if self._process is None:
            return

        if self._startError is not None:
            logger.warning("Failed to start action process: %s", self._startError)
            self._startError = None
            self._process = None
            self.exitCode = -1
            self.finished.emit(-1)
            return

        stdout, stderr, done = self._process.pump(0.0)
        self._emitStdout(stdout)
        self._emitStderr(stderr)

        if not done:
            self._timer.start(self._PUMP_INTERVAL_MS)
            return

        self._process.close()
        self.onRunFinished(self._process.poll())

    def onRunFinished(self, exitCode):
        if self._stdoutChunk:
            self.stdoutAvailable.emit(self._stdoutChunk)
        if self._stderrChunk:
            self.stderrAvailable.emit(self._stderrChunk)

        self._process = None
        self._stdoutChunk = None
        self._stderrChunk = None
        if exitCode is None:
            exitCode = -1
        self.exitCode = exitCode
        self.finished.emit(exitCode)

    def cancel(self):
        self._timer.stop()

        if self._process:
            self._process.kill()
            self._process.close(terminateTimeout=0.0)
            logger.warning("Kill action process")
            self._process = None

        self._startError = None
        self._stdoutChunk = None
        self._stderrChunk = None
        self.exitCode = 0

    @staticmethod
    def _splitCommand(command: str) -> list:
        if os.name == "nt":
            # shlex in non-posix mode keeps the quotes in the tokens
            tokens = shlex.split(command, posix=False)
            return [token[1:-1] if len(token) >= 2 and token[0] == token[-1]
                    and token[0] in "\"'" else token
                    for token in tokens]
        return shlex.split(command)

    def run(self, args: Union[str, list], cwd=None):
        self.cancel()

        if isinstance(args, str):
            args = self._splitCommand(args)
        args = list(args)

        self._process = StreamingProcess(args, cwd=cwd, stdin=True)
        try:
            self._process.start()
        except OSError as e:
            self._startError = e
            # Finish asynchronously: the caller is usually still setting up
            # its event loop when run() returns.
            self._timer.start(0)
            return

        self._timer.start(0)
