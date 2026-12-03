# -*- coding: utf-8 -*-
from unittest.mock import patch

from PySide6.QtTest import QSignalSpy

from qgitc.common import FIND_EXTACT, FindField, FindParameter
from qgitc.difffinder import FindWorker
from qgitc.gitutils import Git, GitProcess
from tests.base import TestBase


class _RecordingProcess:
    """Stand-in for StreamingProcess that records how it is fed."""

    instances = []

    def __init__(self, args, cwd=None, env=None, stdin=False):
        self.args = list(args)
        self.stdin = stdin
        self.written = b""
        self.stdinClosed = False
        self.closed = False
        type(self).instances.append(self)

    def start(self):
        return self

    def write(self, data):
        self.written += data

    def closeStdin(self):
        self.stdinClosed = True

    def pump(self, timeout=0.0):
        return b"", b"", True

    def poll(self):
        return 0

    def close(self):
        self.closed = True


class TestFindWorker(TestBase):

    def createSubRepo(self):
        return True

    def _revList(self, *paths):
        args = ["rev-list", "HEAD"]
        if paths:
            args.extend(["--"] + list(paths))
        data = Git.checkOutput(args, text=True)
        return [line for line in (data or "").splitlines() if line]

    def testFindReportsChangedCommit(self):
        sha1s = self._revList()
        expected = self._revList("test.py")[0]

        worker = FindWorker(".")
        spyResult = QSignalSpy(worker.resultAvailable)
        spyFinished = QSignalSpy(worker.finished)

        param = FindParameter(range(0, len(sha1s)), "Hello",
                              FindField.AddOrDel, FIND_EXTACT)
        worker.find(sha1s, param)
        self.wait(10000, lambda: spyFinished.count() == 0)

        self.assertEqual(spyFinished.count(), 1)
        self.assertEqual(spyFinished.at(0)[0], 0)

        found = []
        for i in range(spyResult.count()):
            found.extend(spyResult.at(i)[0])
        self.assertEqual(found, [expected])

    def testFindQueuesTheCommitListWithoutWaiting(self):
        """git reads one commit at a time, so the write must not wait for it."""
        sha1s = self._revList()
        _RecordingProcess.instances = []

        worker = FindWorker(".")
        spyFinished = QSignalSpy(worker.finished)
        param = FindParameter(range(0, len(sha1s)), "Hello",
                              FindField.AddOrDel, FIND_EXTACT)

        with patch("qgitc.qtstreamingprocess.StreamingProcess", _RecordingProcess):
            worker.find(sha1s, param)
            self.wait(5000, lambda: spyFinished.count() == 0)

        self.assertEqual(spyFinished.count(), 1)
        self.assertEqual(len(_RecordingProcess.instances), 1)

        process = _RecordingProcess.instances[0]
        self.assertIn("--stdin", process.args)
        self.assertIs(process.stdin, True)
        self.assertEqual(process.written,
                         "\n".join(sha1s).encode("utf-8") + b"\n")
        self.assertTrue(process.stdinClosed)

    def testFailedStartFinishesTheSearch(self):
        """A broken git binary must not leave the finder running forever."""
        oldBin = GitProcess.GIT_BIN
        GitProcess.GIT_BIN = "definitely-not-a-git-binary.exe"
        try:
            worker = FindWorker(".")
            spyFinished = QSignalSpy(worker.finished)
            param = FindParameter(range(0, 1), "Hello",
                                  FindField.AddOrDel, FIND_EXTACT)
            worker.find(["deadbeef"], param)
            self.wait(5000, lambda: spyFinished.count() == 0)
        finally:
            GitProcess.GIT_BIN = oldBin

        self.assertEqual(spyFinished.count(), 1)
        self.assertNotEqual(spyFinished.at(0)[0], 0)

