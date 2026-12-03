# -*- coding: utf-8 -*-

import sys
import unittest
from unittest.mock import patch

from qgitc.actionrunner import ActionRunner
from tests.base import TestBase


class _FakeProcess:
    """Stand-in for StreamingProcess feeding canned chunks to the runner."""

    instances = []

    def __init__(self, args, cwd=None, env=None, stdin=False):
        self.args = list(args)
        self.cwd = cwd
        self.stdin = stdin
        self.chunks = []
        self.pollCode = 0
        self.killed = False
        self.closed = False
        type(self).instances.append(self)

    def start(self):
        return self

    def pump(self, timeout=0.0):
        if self.chunks:
            return self.chunks.pop(0)
        return b"", b"", True

    def poll(self):
        return self.pollCode

    def close(self):
        self.closed = True

    def kill(self):
        self.killed = True

    def write(self, data):
        self.written = data

    def closeStdin(self):
        self.stdinClosed = True


class TestActionRunner(unittest.TestCase):
    def setUp(self):
        _FakeProcess.instances = []
        self.runner = ActionRunner()
        self.stdoutSpy = unittest.mock.MagicMock()
        self.stderrSpy = unittest.mock.MagicMock()
        self.finishedSpy = unittest.mock.MagicMock()
        self.runner.stdoutAvailable.connect(self.stdoutSpy)
        self.runner.stderrAvailable.connect(self.stderrSpy)
        self.runner.finished.connect(self.finishedSpy)

    def tearDown(self):
        # The runner owns a QTimer; this case has no QApplication, so stop it
        # before the interpreter tears the event dispatcher down.
        self.runner.cancel()

    def _fakeProcess(self):
        return _FakeProcess.instances[-1]

    @patch('qgitc.actionrunner.logger')
    @patch('qgitc.qtstreamingprocess.StreamingProcess', _FakeProcess)
    def testCancelRunningProcess(self, mock_logger):
        self.runner.run(["sleep", "30"])
        self.runner._stdoutChunk = b'some'
        self.runner._stderrChunk = b'err'
        self.runner.exitCode = 123

        self.runner.cancel()

        self.assertIsNone(self.runner._runner.process)
        self.assertIsNone(self.runner._stdoutChunk)
        self.assertIsNone(self.runner._stderrChunk)
        self.assertEqual(self.runner.exitCode, 0)
        self.assertTrue(self._fakeProcess().killed)
        mock_logger.warning.assert_called_once_with("Kill action process")

    def testCancelNoProcess(self):
        self.runner._stdoutChunk = b'data'
        self.runner._stderrChunk = b'data'
        self.runner.exitCode = 42

        self.runner.cancel()

        self.assertIsNone(self.runner._runner.process)
        self.assertIsNone(self.runner._stdoutChunk)
        self.assertIsNone(self.runner._stderrChunk)
        self.assertEqual(self.runner.exitCode, 0)

    @patch('qgitc.qtstreamingprocess.StreamingProcess', _FakeProcess)
    def testRunCommand(self):
        self.runner.run("echo hello", "/tmp")

        process = self._fakeProcess()
        self.assertEqual(process.args, ["echo", "hello"])
        self.assertEqual(process.cwd, "/tmp")
        self.assertIs(process.stdin, True)
        self.assertIs(self.runner._runner.process, process)

    @patch('qgitc.qtstreamingprocess.StreamingProcess', _FakeProcess)
    def testRunArgs(self):
        self.runner.run(["ls", "-l"], "/tmp")

        process = self._fakeProcess()
        self.assertEqual(process.args, ["ls", "-l"])
        self.assertEqual(process.cwd, "/tmp")

    def testQuotedCommandWithSpaces(self):
        command = '"C:\\Program Files\\pre-commit.exe" --all-files'

        parts = self.runner._splitCommand(command)

        self.assertEqual(parts[1:], ["--all-files"])
        self.assertTrue(parts[0].startswith("C:"))
        self.assertTrue(parts[0].endswith("pre-commit.exe"))

    @patch('qgitc.actionrunner.logger')
    def testFailedStartFinishesWithError(self, mock_logger):
        with patch('qgitc.qtstreamingprocess.StreamingProcess') as mockProcess:
            mockProcess.return_value.start.side_effect = FileNotFoundError("nope")
            self.runner.run(["no-such-command"])

        # Not emitted from run(): the caller sets up its loop afterwards.
        self.finishedSpy.assert_not_called()

        self.runner._runner.pump()

        self.finishedSpy.assert_called_once_with(-1)
        self.assertIsNone(self.runner._runner.process)
        self.assertEqual(self.runner.exitCode, -1)
        mock_logger.warning.assert_called_once()

    @patch('qgitc.qtstreamingprocess.StreamingProcess', _FakeProcess)
    def testPumpStreamsOutputAndFinishes(self):
        self.runner.run(["cmd"])
        process = self._fakeProcess()
        process.chunks = [
            (b'line1\nline2\npart', b'warn\n', False),
            (b'ial', b'', True),
        ]

        self.runner._runner.pump()
        self.stdoutSpy.assert_called_once_with(b'line1\nline2\n')
        self.stderrSpy.assert_called_once_with(b'warn\n')
        self.finishedSpy.assert_not_called()

        self.runner._runner.pump()
        self.stderrSpy.assert_called_once_with(b'warn\n')
        self.assertEqual(self.stdoutSpy.call_args_list[-1],
                         unittest.mock.call(b'partial'))
        self.finishedSpy.assert_called_once_with(0)
        self.assertIsNone(self.runner._runner.process)

    def testEmitStdoutSeparator(self):
        self.runner._stdoutChunk = b'prev'
        self.runner._separator = b'\n'

        self.runner._emitStdout(b'line1\nline2\npartial')

        self.stdoutSpy.assert_called_once_with(b'prevline1\nline2\n')
        self.assertEqual(self.runner._stdoutChunk, b'partial')

    def testEmitStdoutNoSeparator(self):
        data = b'output'
        self.runner._separator = None

        self.runner._emitStdout(data)
        self.stdoutSpy.assert_called_once_with(data)

    def testEmitStderrSeparator(self):
        self.runner._stderrChunk = b'prev'
        self.runner._separator = b'\n'

        self.runner._emitStderr(b'err1\nerr2\nerrpartial')

        self.stderrSpy.assert_called_once_with(b'preverr1\nerr2\n')
        self.assertEqual(self.runner._stderrChunk, b'errpartial')

    def testEmitStderrNoSeparator(self):
        data = b'error'
        self.runner._separator = None

        self.runner._emitStderr(data)
        self.stderrSpy.assert_called_once_with(data)

    def testFinishedWithChunks(self):
        self.runner._stdoutChunk = b'leftover'
        self.runner._stderrChunk = b'errleft'

        self.runner.onRunFinished(5)

        self.stdoutSpy.assert_called_once_with(b'leftover')
        self.stderrSpy.assert_called_once_with(b'errleft')
        self.assertEqual(self.runner.exitCode, 5)
        self.finishedSpy.assert_called_once_with(5)


class TestActionRunnerRun(TestBase):
    """Drive the runner with a real child while the Qt loop is running."""

    def doCreateRepo(self):
        pass

    def testStreamsStandardOutput(self):
        runner = ActionRunner()
        chunks = []
        done = []
        runner.stdoutAvailable.connect(chunks.append)
        runner.finished.connect(done.append)

        runner.run([sys.executable, "-c", "print('hello')"])

        self.wait(10000, lambda: not done)
        self.assertEqual(done, [0])
        self.assertIn(b"hello", b"".join(chunks))

    def testQuotedCommandLineRuns(self):
        runner = ActionRunner()
        chunks = []
        done = []
        runner.stdoutAvailable.connect(chunks.append)
        runner.finished.connect(done.append)

        runner.run('"{0}" -c "print(42)"'.format(sys.executable))

        self.wait(10000, lambda: not done)
        self.assertEqual(done, [0])
        self.assertIn(b"42", b"".join(chunks))

    def testCancelStopsChild(self):
        runner = ActionRunner()
        done = []
        runner.finished.connect(done.append)

        runner.run([sys.executable, "-c", "import time; time.sleep(30)"])
        self.wait(5000, lambda: runner._runner.process is None)
        self.assertIsNotNone(runner._runner.process)

        runner.cancel()

        self.assertIsNone(runner._runner.process)
        self.assertEqual(done, [])

    def testEmptyCommandFinishesWithFailure(self):
        runner = ActionRunner()
        done = []
        runner.finished.connect(done.append)

        runner.run("")

        self.wait(5000, lambda: not done)
        self.assertEqual(done, [-1])
        self.assertIsNotNone(runner._runner.startError)
