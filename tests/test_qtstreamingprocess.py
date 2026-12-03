# -*- coding: utf-8 -*-
import sys

from PySide6.QtTest import QSignalSpy

from qgitc.qtstreamingprocess import QtStreamingProcess
from tests.base import TestBase


class TestQtStreamingProcess(TestBase):

    def doCreateRepo(self):
        pass

    def _python(self, code: str):
        return [sys.executable, "-u", "-c", code]

    def _createRunner(self, interval=5, autoPump=True) -> QtStreamingProcess:
        self._runner = QtStreamingProcess(self.app, interval=interval,
                                          autoPump=autoPump)
        return self._runner

    @staticmethod
    def _collected(spy) -> bytes:
        return b"".join(bytes(spy.at(i)[0]) for i in range(spy.count()))

    def testStreamsOutputAndFinishes(self):
        runner = self._createRunner()
        spyOut = QSignalSpy(runner.dataAvailable)
        spyFinished = QSignalSpy(runner.finished)

        self.assertTrue(runner.start(self._python(
            "import sys; sys.stdout.buffer.write(b'a\\n'); sys.stdout.buffer.flush(); "
            "sys.stdout.buffer.write(b'b\\n')")))

        self.wait(10000, lambda: spyFinished.count() == 0)
        self.assertEqual(spyFinished.count(), 1)
        self.assertEqual(spyFinished.at(0)[0], 0)
        self.assertEqual(self._collected(spyOut), b"a\nb\n")

    def testReportsStderr(self):
        runner = self._createRunner()
        spyErr = QSignalSpy(runner.errorAvailable)
        spyFinished = QSignalSpy(runner.finished)

        runner.start(self._python(
            "import sys; sys.stderr.write('boom\\n'); sys.exit(3)"))

        self.wait(10000, lambda: spyFinished.count() == 0)
        self.assertEqual(spyFinished.count(), 1)
        self.assertEqual(spyFinished.at(0)[0], 3)
        self.assertIn(b"boom", self._collected(spyErr))

    def testFailedStartFinishesAsynchronously(self):
        runner = self._createRunner()
        spyFinished = QSignalSpy(runner.finished)

        self.assertFalse(runner.start(["definitely-not-a-program"]))
        self.assertIsNotNone(runner.startError)
        # Nothing is emitted from inside start(): the owner may still be about
        # to enter its event loop.
        self.assertEqual(spyFinished.count(), 0)

        self.wait(10000, lambda: spyFinished.count() == 0)
        self.assertEqual(spyFinished.count(), 1)
        self.assertEqual(spyFinished.at(0)[0], -1)

    def testEmptyCommandLineFinishesAsynchronously(self):
        runner = self._createRunner()
        spyFinished = QSignalSpy(runner.finished)

        self.assertFalse(runner.start([]))
        self.assertIsInstance(runner.startError, ValueError)
        self.assertEqual(spyFinished.count(), 0)

        self.wait(10000, lambda: spyFinished.count() == 0)
        self.assertEqual(spyFinished.count(), 1)
        self.assertEqual(spyFinished.at(0)[0], -1)

    def testManualPumpDoesNotNeedATimer(self):
        runner = self._createRunner(autoPump=False)
        spyFinished = QSignalSpy(runner.finished)

        self.assertTrue(runner.start(self._python(
            "import sys; sys.stdout.buffer.write(b'manual\\n')")))

        # No timer is armed, the owner drives the child itself.
        while not spyFinished.count():
            if not runner.pump(0.05):
                break

        self.assertEqual(spyFinished.count(), 1)
        self.assertEqual(spyFinished.at(0)[0], 0)

    def testCancelEmitsNothing(self):
        runner = self._createRunner()
        spyFinished = QSignalSpy(runner.finished)

        runner.start(self._python("import time; time.sleep(30)"))
        self.assertTrue(runner.running)

        runner.cancel()
        self.assertFalse(runner.running)
        self.wait(200)
        self.assertEqual(spyFinished.count(), 0)

    def testStdinIsDelivered(self):
        runner = self._createRunner()
        spyOut = QSignalSpy(runner.dataAvailable)
        spyFinished = QSignalSpy(runner.finished)

        runner.start(self._python(
            "import sys\n"
            "data = sys.stdin.buffer.read()\n"
            "sys.stdout.buffer.write(data.upper())\n"), stdin=True)
        runner.write(b"hello")
        runner.closeStdin()

        self.wait(10000, lambda: spyFinished.count() == 0)
        self.assertEqual(spyFinished.count(), 1)
        self.assertEqual(self._collected(spyOut), b"HELLO")
