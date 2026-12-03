# -*- coding: utf-8 -*-
import os
import shutil

from PySide6.QtTest import QSignalSpy

from qgitc.difffetcher import DiffFetcher
from qgitc.diffutils import DiffType, FileState
from qgitc.gitutils import Git, GitProcess
from tests.base import TemporaryDirectory, TestBase, createEmptyRepo


class TestDiffFetcherEmptyRepo(TestBase):
    """Viewing the staged diff of a repository without any commit."""

    def doCreateRepo(self):
        self.gitDir = TemporaryDirectory()
        self.submoduleDir = None
        os.chdir(self.gitDir.name)
        GitProcess.GIT_BIN = shutil.which("git")
        createEmptyRepo(self.gitDir.name)

    def testStagedDiffWithoutCommit(self):
        with open("a.txt", "w", encoding="utf-8") as f:
            f.write("hello\n")
        self.assertIsNone(Git.addFiles(None, ["a.txt"]))

        fetcher = DiffFetcher()
        fetcher.cwd = self.gitDir.name

        lines = []
        files = {}

        def onDiff(lineItems, fileItems):
            lines.extend(lineItems)
            files.update(fileItems)

        fetcher.diffAvailable.connect(onDiff)
        spyFinished = QSignalSpy(fetcher.fetchFinished)

        fetcher.fetch(Git.LCC_SHA1, ["a.txt"], None)
        self.wait(10000, lambda: spyFinished.count() == 0)

        self.assertEqual(spyFinished.count(), 1)
        self.assertEqual(spyFinished.at(0)[0], 0)
        self.assertIn("a.txt", files)
        self.assertEqual(files["a.txt"].state, FileState.Added)

        diffLines = [line for lineType, line in lines
                     if lineType == DiffType.Diff]
        fileLines = [line for lineType, line in lines
                     if lineType == DiffType.File]
        self.assertIn(b"a.txt", fileLines)
        self.assertTrue(any(line.startswith(b"+hello") for line in diffLines))
