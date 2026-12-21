# -*- coding: utf-8 -*-
from unittest.mock import patch

from PySide6.QtTest import QSignalSpy

from qgitc.common import (
    FIND_CANCELED,
    FIND_EXTACT,
    FIND_NOTFOUND,
    FindField,
    FindParameter,
)
from qgitc.difffinder import DiffFinder, FindWorker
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

    def _writeFile(self, name, content):
        with open(name, "w", encoding="utf-8") as f:
            f.write(content)

    def _find(self, sha1s, pattern, field):
        worker = FindWorker(".")
        spyResult = QSignalSpy(worker.resultAvailable)
        spyFinished = QSignalSpy(worker.finished)

        param = FindParameter(range(0, len(sha1s)), pattern,
                              field, FIND_EXTACT)
        worker.find(sha1s, param)
        self.wait(10000, lambda: spyFinished.count() == 0)
        self.assertEqual(spyFinished.count(), 1)
        self.assertEqual(spyFinished.at(0)[0], 0)

        found = []
        for i in range(spyResult.count()):
            found.extend(spyResult.at(i)[0])
        return found

    def testMergeSearchOnlyMatchesVisibleCombinedDiff(self):
        sideOnlyToken = "SideOnlyMergeToken"
        conflictToken = "ConflictResolvedToken"

        Git.checkOutput(["checkout", "-b", "side"])
        self._writeFile("conflict.txt", "base\nside\n")
        self._writeFile("sideOnly.txt", sideOnlyToken + "\n")
        Git.addFiles(repoDir=self.gitDir.name,
                     files=["conflict.txt", "sideOnly.txt"])
        Git.commit("Side change", repoDir=self.gitDir.name)
        sideSha1 = Git.checkOutput(
            ["rev-parse", "HEAD"], text=True).strip()

        Git.checkOutput(["checkout", "main"])
        self._writeFile("conflict.txt", "base\nmain\n")
        Git.addFiles(repoDir=self.gitDir.name, files=["conflict.txt"])
        Git.commit("Main change", repoDir=self.gitDir.name)

        Git.checkOutput(["merge", "--no-commit", "side"])
        self._writeFile("conflict.txt", "base\n" + conflictToken + "\n")
        Git.addFiles(repoDir=self.gitDir.name, files=["conflict.txt"])
        Git.commit("Resolve conflict", repoDir=self.gitDir.name)
        mergeSha1 = Git.checkOutput(
            ["rev-parse", "HEAD"], text=True).strip()

        sha1s = self._revList()
        for field in (FindField.AddOrDel, FindField.Changes):
            with self.subTest(field=field):
                sideOnlyFound = self._find(sha1s, sideOnlyToken, field)
                self.assertIn(sideSha1, sideOnlyFound)
                self.assertNotIn(
                    mergeSha1, sideOnlyFound,
                    "merge reported for a change that its combined diff "
                    "does not show")

                conflictFound = self._find(sha1s, conflictToken, field)
                self.assertIn(
                    mergeSha1, conflictFound,
                    "conflict resolution made in the merge was not found")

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


class TestDiffFinder(TestBase):

    def doCreateRepo(self):
        pass

    def _attach(self, finder):
        finder.finished.connect(self._diffFinder._onFindFinished)
        self._diffFinder._finders.append(finder)

    def testFailedFinderWaitsForPendingFinders(self):
        self._diffFinder = DiffFinder(None)
        spy = QSignalSpy(self._diffFinder.findFinished)

        first = FindWorker(".")
        self._attach(first)
        self._diffFinder._pendingFinders.append((".", ["deadbeef"]))

        first.finished.emit(1)
        self.assertEqual(spy.count(), 0,
                         "reported a result while finders were still queued")

        self._diffFinder._pendingFinders.clear()
        second = FindWorker(".")
        self._attach(second)
        second.finished.emit(-1)

        self.assertEqual(spy.count(), 1)
        self.assertEqual(spy.at(0)[0], FIND_NOTFOUND)

        # A duplicate finish from the same worker must not emit twice.
        second.finished.emit(-1)
        self.assertEqual(spy.count(), 1)

    def testCrashedFinderReportsCanceled(self):
        self._diffFinder = DiffFinder(None)
        spy = QSignalSpy(self._diffFinder.findFinished)

        finder = FindWorker(".")
        self._attach(finder)
        finder._crashed = True
        finder.finished.emit(1)

        self.assertEqual(spy.count(), 1)
        self.assertEqual(spy.at(0)[0], FIND_CANCELED)

    def testRemapIndicesShiftsResultsAndPendingLookups(self):
        self._diffFinder = DiffFinder(None)
        param = FindParameter(range(2, 5), "Hello",
                              FindField.AddOrDel, FIND_EXTACT)
        self._diffFinder.updateParameters(param, None, [])
        self._diffFinder._result.extend([2, 4])
        self._diffFinder._sha1IndexMap.update({"a": 2, "b": 4})

        # two rows inserted at the front, one before the old row 4
        self._diffFinder.remapIndices([0, 0, 4])

        self.assertEqual([4, 7], self._diffFinder.findResult)
        self.assertEqual({"a": 4, "b": 7}, self._diffFinder._sha1IndexMap)
        self.assertEqual(range(4, 8), self._diffFinder._param.range)

    def testRemapIndicesKeepsBackwardRangeStart(self):
        self._diffFinder = DiffFinder(None)
        param = FindParameter(range(5, -1, -1), "Hello",
                              FindField.AddOrDel, FIND_EXTACT)
        self._diffFinder.updateParameters(param, None, [])
        self._diffFinder._result.append(3)

        self._diffFinder.remapIndices([0, 1])

        self.assertEqual([5], self._diffFinder.findResult)
        self.assertEqual(range(7, -1, -1), self._diffFinder._param.range)

    def testRemapIndicesWithoutInsertsIsNoOp(self):
        self._diffFinder = DiffFinder(None)
        param = FindParameter(range(0, 2), "Hello",
                              FindField.AddOrDel, FIND_EXTACT)
        self._diffFinder.updateParameters(param, None, [])
        self._diffFinder._result.append(1)

        self._diffFinder.remapIndices([])

        self.assertEqual([1], self._diffFinder.findResult)
        self.assertEqual(range(0, 2), self._diffFinder._param.range)
