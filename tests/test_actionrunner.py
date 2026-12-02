# -*- coding: utf-8 -*-

import sys
import unittest
from unittest.mock import MagicMock, patch

from qgitc.actionrunner import ActionRunner
from tests.base import TestBase


class TestActionRunner(unittest.TestCase):
    def setUp(self):
        self.runner = ActionRunner()
        self.runner._timer = MagicMock()
        self.stdoutSpy = MagicMock()
        self.stderrSpy = MagicMock()
        self.finishedSpy = MagicMock()
        self.runner.stdoutAvailable.connect(self.stdoutSpy)
        self.runner.stderrAvailable.connect(self.stderrSpy)
        self.runner.finished.connect(self.finishedSpy)

    @patch('qgitc.actionrunner.logger')
    def testCancelRunningProcess(self, mock_logger):
        mock_process = MagicMock()
        self.runner._process = mock_process
        self.runner._stdoutChunk = b'some'
        self.runner._stderrChunk = b'err'
        self.runner.exitCode = 123

        self.runner.cancel()

        self.assertIsNone(self.runner._process)
        self.assertIsNone(self.runner._stdoutChunk)
        self.assertIsNone(self.runner._stderrChunk)
        self.assertEqual(self.runner.exitCode, 0)
        mock_process.kill.assert_called_once()
        mock_process.close.assert_called_once()
        mock_logger.warning.assert_called_once_with("Kill action process")

    def testCancelNoProcess(self):
        self.runner._process = None
        self.runner._stdoutChunk = b'data'
        self.runner._stderrChunk = b'data'
        self.runner.exitCode = 42

        self.runner.cancel()

        self.assertIsNone(self.runner._process)
        self.assertIsNone(self.runner._stdoutChunk)
        self.assertIsNone(self.runner._stderrChunk)
        self.assertEqual(self.runner.exitCode, 0)

    @patch('qgitc.actionrunner.StreamingProcess')
    def testRunCommand(self, mock_runner):
        mock_runner.return_value.start.return_value = mock_runner.return_value

        self.runner.run("echo hello", "/tmp")

        mock_runner.assert_called_once_with(["echo", "hello"], cwd="/tmp",
                                            stdin=True)
        self.assertIs(self.runner._process, mock_runner.return_value)
        self.runner._timer.start.assert_called_once_with(0)

    @patch('qgitc.actionrunner.StreamingProcess')
    def testRunArgs(self, mock_runner):
        mock_runner.return_value.start.return_value = mock_runner.return_value

        self.runner.run(["ls", "-l"], "/tmp")

        mock_runner.assert_called_once_with(["ls", "-l"], cwd="/tmp",
                                            stdin=True)
        self.assertIs(self.runner._process, mock_runner.return_value)

    def testQuotedCommandWithSpaces(self):
        command = '"C:\\Program Files\\pre-commit.exe" --all-files'

        parts = self.runner._splitCommand(command)

        self.assertEqual(parts[1:], ["--all-files"])
        self.assertTrue(parts[0].startswith("C:"))
        self.assertTrue(parts[0].endswith("pre-commit.exe"))

    @patch('qgitc.actionrunner.StreamingProcess')
    def testFailedStartFinishesWithError(self, mock_runner):
        mock_runner.return_value.start.side_effect = FileNotFoundError("nope")

        self.runner.run(["no-such-command"])

        # Not emitted from run(): the caller sets up its loop afterwards.
        self.finishedSpy.assert_not_called()

        self.runner._pump()

        self.finishedSpy.assert_called_once_with(-1)
        self.assertIsNone(self.runner._process)
        self.assertEqual(self.runner.exitCode, -1)

    def testPumpStreamsOutputAndFinishes(self):
        mock_process = MagicMock()
        mock_process.pump.side_effect = [
            (b'line1\nline2\npart', b'warn\n', False),
            (b'ial', b'', True),
        ]
        mock_process.poll.return_value = 0
        self.runner._process = mock_process

        self.runner._pump()
        self.stdoutSpy.assert_called_once_with(b'line1\nline2\n')
        self.stderrSpy.assert_called_once_with(b'warn\n')
        self.runner._timer.start.assert_called_with(20)
        self.finishedSpy.assert_not_called()

        self.runner._pump()
        self.stderrSpy.assert_called_once_with(b'warn\n')
        self.assertEqual(self.stdoutSpy.call_args_list[-1],
                         unittest.mock.call(b'partial'))
        self.finishedSpy.assert_called_once_with(0)
        self.assertIsNone(self.runner._process)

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
        self.runner._process = MagicMock()

        self.runner.onRunFinished(5)

        self.stdoutSpy.assert_called_once_with(b'leftover')
        self.stderrSpy.assert_called_once_with(b'errleft')
        self.assertIsNone(self.runner._process)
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
        self.wait(5000, lambda: runner._process is None)
        self.assertIsNotNone(runner._process)

        runner.cancel()

        self.assertIsNone(runner._process)
        self.assertEqual(done, [])
