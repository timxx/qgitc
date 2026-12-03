# -*- coding: utf-8 -*-

import os
import shlex
from typing import Union

from PySide6.QtCore import QObject, Signal

from qgitc.common import logger
from qgitc.qtstreamingprocess import QtStreamingProcess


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

    def __init__(self, separator=b'\n', parent=None):
        super().__init__(parent)
        # Pump often enough that a chatty command keeps the UI ticking without
        # spending a whole frame in poll().
        self._runner = QtStreamingProcess(self, interval=20)
        self._runner.dataAvailable.connect(self._emitStdout)
        self._runner.errorAvailable.connect(self._emitStderr)
        self._runner.finished.connect(self._onProcessFinished)
        self._stdoutChunk = None
        self._stderrChunk = None
        self._separator = separator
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

    def _onProcessFinished(self, exitCode):
        self.onRunFinished(exitCode)

    def onRunFinished(self, exitCode):
        if self._stdoutChunk:
            self.stdoutAvailable.emit(self._stdoutChunk)
        if self._stderrChunk:
            self.stderrAvailable.emit(self._stderrChunk)

        self._stdoutChunk = None
        self._stderrChunk = None
        if exitCode is None:
            exitCode = -1
        self.exitCode = exitCode
        self.finished.emit(exitCode)

    def cancel(self):
        if self._runner.running:
            self._runner.kill()
            logger.warning("Kill action process")

        self._runner.cancel()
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

        # The start failure is reported asynchronously by the runner: the
        # caller is usually still setting up its event loop when run() returns.
        if not self._runner.start(args, cwd=cwd, stdin=True):
            logger.warning("Failed to start action process: %s",
                           self._runner.startError)
