# -*- coding: utf-8 -*-

from PySide6.QtCore import QObject, QTimer, Signal

from qgitc.subprocessrunner import StreamingProcess


class QtStreamingProcess(QObject):
    """Drive a :class:`StreamingProcess` from the Qt event loop.

    Every caller used to own a ``QTimer``, a pump interval and the same
    start/pump/finish bookkeeping.  This keeps that in one place: create the
    runner, connect the signals, ``start()`` the child, and the timer drains it
    between event loop iterations so the GUI stays responsive.

    The child itself is Qt-free (see :mod:`qgitc.subprocessrunner`), so this
    class is only used from the GUI thread; a worker that owns an event loop
    can pass ``autoPump=False`` and call :meth:`pump` from its own loop.
    """

    dataAvailable = Signal(bytes)
    errorAvailable = Signal(bytes)
    finished = Signal(int)

    PUMP_INTERVAL_MS = 20
    # How long one timer tick may block waiting for output.  Short enough to
    # keep the event loop responsive, long enough not to spin.
    PUMP_TIMEOUT_SECONDS = 0.01

    def __init__(self, parent=None, interval: int = None, autoPump: bool = True):
        super().__init__(parent)
        self._interval = self.PUMP_INTERVAL_MS if interval is None else interval
        self._autoPump = autoPump
        self._process: StreamingProcess = None
        self._startError: OSError = None
        self._failedStart = False
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(self._interval)
        self._timer.timeout.connect(self._onTimeout)

    @property
    def process(self):
        return self._process

    @property
    def startError(self):
        return self._startError

    @property
    def running(self):
        return self._process is not None

    def start(self, args, cwd: str = None, env: dict = None, stdin=False) -> bool:
        """Start the child and begin pumping it.

        Returns False when the executable cannot be started; the failure is
        then reported asynchronously through ``finished(-1)`` so the caller
        never resumes an event loop that was already quit by the signal.
        """
        self.cancel()
        self._startError = None
        self._failedStart = False

        process = StreamingProcess(args, cwd=cwd, env=env, stdin=stdin)
        try:
            process.start()
        except OSError as e:
            self._startError = e
            self._failedStart = True
        else:
            self._process = process

        if self._autoPump:
            self._timer.start(0)

        return not self._failedStart

    def failToStart(self, error: OSError):
        """Report a start failure the runner could not hit itself.

        Used when the caller notices the problem before the child exists (for
        example a missing git executable); the signal is emitted from the next
        pump so it matches :meth:`start`'s asynchronous behaviour.
        """
        self.cancel()
        self._startError = error
        self._failedStart = True
        if self._autoPump:
            self._timer.start(0)

    def pump(self, timeout: float = 0.0) -> bool:
        """Drain the child once, return True while it is still running."""
        if self._failedStart:
            self._failedStart = False
            self._timer.stop()
            self.finished.emit(-1)
            return False

        process = self._process
        if process is None:
            return False

        stdout, stderr, done = process.pump(timeout)
        if stdout:
            self.dataAvailable.emit(stdout)
        if stderr:
            self.errorAvailable.emit(stderr)

        if not done:
            return True

        code = process.poll()
        self._process = None
        process.close()
        self.finished.emit(code if code is not None else -1)
        return False

    def stop(self):
        """Stop pumping but leave the child running (see ``cancel``)."""
        self._timer.stop()

    def cancel(self):
        """Stop pumping and close the child, without emitting ``finished``."""
        self._timer.stop()
        self._failedStart = False

        process, self._process = self._process, None
        if process is not None:
            process.close()

    def write(self, data: bytes):
        process = self._process
        if process is None:
            raise RuntimeError("process is not running")

        process.write(data)

    def closeStdin(self):
        process = self._process
        if process is not None:
            process.closeStdin()

    def kill(self):
        process = self._process
        if process is not None:
            process.kill()

    def poll(self):
        process = self._process
        return None if process is None else process.poll()

    def _onTimeout(self):
        if self.pump(self.PUMP_TIMEOUT_SECONDS) and self._autoPump:
            self._timer.start(self._interval)
