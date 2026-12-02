# -*- coding: utf-8 -*-
from PySide6.QtTest import QSignalSpy

from qgitc.common import FIND_EXTACT, FindField, FindParameter
from qgitc.difffinder import FindWorker
from qgitc.gitutils import Git, GitProcess
from tests.base import TestBase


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
