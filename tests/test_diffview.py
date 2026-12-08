# -*- coding: utf-8 -*-
"""Unit tests for DiffView's incremental per-file diff accumulation."""

import os
import sys
from unittest.mock import patch

from PySide6.QtCore import Qt

from qgitc.applicationbase import ApplicationBase
from qgitc.common import Commit
from qgitc.diffutils import (
    DiffType,
    FileInfo,
    FileState,
)
from qgitc.diffview import DiffView, FileListModel
from qgitc.gitutils import Git
from qgitc.patchviewer import InfoTextLine
from tests.base import TestBase, createRepo


class TestDiffViewChunkedDiff(TestBase):
    """With sorting off, each buffered block is rendered as it arrives, so a
    file's diff shows up while git is still producing output. A block that
    spans several parse() chunks (QProcess delivers stdout in multiple
    readyRead chunks) must not be dropped."""

    def doCreateRepo(self):
        """No repo needed for these unit-level tests."""
        pass

    def setUp(self):
        super().setUp()
        self._view = DiffView()
        # Mirror _doShowCommit, which captures the setting when the fetch starts
        self._view._sortByFile = \
            ApplicationBase.instance().settings().sortDiffByFile()

    def tearDown(self):
        self._view.deleteLater()
        self.processEvents()
        super().tearDown()

    def _emitChunk(self, lineItems, fileItems):
        self._view._DiffView__onDiffAvailable(lineItems, fileItems)

    def _renderedFiles(self):
        return [f for f, _ in self._view.fileListModel._fileList]

    def testBlockRenderedAsSoonAsItArrives(self):
        """The block is rendered on arrival — no waiting for the next file's
        marker nor for the fetch to finish."""
        self._emitChunk(
            [(DiffType.File, b"a.txt"),
             (DiffType.FileInfo, b"index 9122d00..da719d5 100644"),
             (DiffType.Diff, b"@@ -1 +1 @@"),
             (DiffType.Diff, b"+first")],
            {"a.txt": FileInfo(3)})

        self.assertEqual(["a.txt"], self._renderedFiles())
        self.assertEqual(4, self._view.viewer.textLineCount())

    def testMultipleChunksRenderedIncrementally(self):
        """Each readyRead chunk appends to the viewer as it is parsed."""
        self._emitChunk(
            [(DiffType.File, b"a.txt"),
             (DiffType.Diff, b"+first")],
            {"a.txt": FileInfo(1)})
        self.assertEqual(2, self._view.viewer.textLineCount())

        # Continuation chunk of the same file plus the next file's marker
        self._emitChunk(
            [(DiffType.Diff, b"+second"),
             (DiffType.File, b"b.txt"),
             (DiffType.Diff, b"+third")],
            {"b.txt": FileInfo(3)})

        self.assertEqual(["a.txt", "b.txt"], self._renderedFiles())
        self.assertEqual(5, self._view.viewer.textLineCount(),
                         "no line may be dropped or duplicated")

    def testFileLinesComeFromTheSectionBlocks(self):
        """A file's viewer line is its section block's anchor, so nothing in
        the file list has to be renumbered when a section is inserted."""
        self._emitChunk(
            [(DiffType.File, b"a.txt"),
             (DiffType.Diff, b"+a1"),
             (DiffType.Diff, b"+a2")],
            {"a.txt": FileInfo(0)})
        self._emitChunk(
            [(DiffType.File, b"b.txt"),
             (DiffType.Diff, b"+b1")],
            {"b.txt": FileInfo(3)})
        self._view.viewer.endReading()

        viewer = self._view.viewer
        self.assertEqual(0, viewer.fileLineForPath("a.txt"))
        self.assertEqual(3, viewer.fileLineForPath("b.txt"))
        # a.txt: marker + 2 lines, b.txt: marker + 1 line
        self.assertEqual(5, viewer.textLineCount())

    def testStateUpdateReachesRenderedFile(self):
        """State lines arrive right after a file's marker, i.e. after the block
        has been rendered, so the file list entry picks the state up."""
        info = FileInfo(0)
        self._emitChunk(
            [(DiffType.File, b"new.txt"),
             (DiffType.Diff, b"+content")],
            {"new.txt": info})
        self._view._DiffView__onDiffFileStateChanged("new.txt", FileState.Added)

        self.assertEqual(FileState.Added, info.state)
        self.assertEqual(FileState.Added,
                         self._view.fileListModel._fileList[0][1].state)

    def testClearResetsSplitState(self):
        self._emitChunk(
            [(DiffType.File, b"a.txt"),
             (DiffType.Diff, b"+x")],
            {"a.txt": FileInfo(1)})

        self._view.clear()

        self.assertIsNone(self._view._splitFile)
        self.assertIsNone(self._view._splitInfo)
        self.assertEqual([], self._view._splitLines)
        self.assertEqual(0, self._view.fileListModel.rowCount())
        self.assertFalse(self._view._sortByFile)


class TestDiffViewSortedMode(TestBase):
    """With 'sort files by name' on, a finished file is inserted at its
    sorted position as soon as the next marker arrives, so the diff fills
    in while the fetch is still running and the file list stays ordered."""

    def doCreateRepo(self):
        """No repo needed for these unit-level tests."""
        pass

    def setUp(self):
        super().setUp()
        self._view = DiffView()
        self._view._sortByFile = True
        # the commit's "Comments" pseudo row is always the first one
        self._view._DiffView__addToFileListView(
            self._view.tr("Comments"), 0)

    def tearDown(self):
        self._view.deleteLater()
        self.processEvents()
        super().tearDown()

    def _emitChunk(self, lineItems, fileItems):
        self._view._DiffView__onDiffAvailable(lineItems, fileItems)

    def _renderedFiles(self):
        return [f for f, _ in self._view.fileListModel._fileList]

    def _viewerTexts(self):
        viewer = self._view.viewer
        return [viewer.textLineAt(i).text()
                for i in range(viewer.textLineCount())]

    def _rows(self):
        """Viewer line of each listed file, read from its section block."""
        viewer = self._view.viewer
        return {f: viewer.fileLineForPath(f)
                for f, _ in self._view.fileListModel._fileList}

    def testFileDiffSpanningChunks(self):
        """Continuation chunks (no DiffType.File marker) must not be dropped."""
        # Chunk 1: the file marker, its info line and the first hunk lines.
        self._emitChunk(
            [(DiffType.File, b"include/shell/et.h"),
             (DiffType.FileInfo, b"index 9122d00ef..da719d5f5 100644"),
             (DiffType.Diff, b"@@ -2122,6 +2122,39 @@ struct ShellEtFindOptions"),
             (DiffType.Diff, b"+struct ShellEtFindResult")],
            {"include/shell/et.h": FileInfo(3)})

        # Chunk 2: continuation of the same file's diff — no file marker.
        self._emitChunk(
            [(DiffType.Diff, b"+{"),
             (DiffType.Diff, b"+       std::u16string searchText;"),
             (DiffType.Diff, b"+};")],
            {})

        self._view._flushSortedFile()

        # marker + info + hunk header + 4 content lines = 7
        self.assertEqual(7, len(self._viewerTexts()),
                         "all lines from both chunks must be kept")
        self.assertEqual(["Comments", "include/shell/et.h"],
                         self._renderedFiles())

    def testFileIsRenderedAsSoonAsTheNextMarkerArrives(self):
        self._emitChunk(
            [(DiffType.File, b"a.txt"),
             (DiffType.Diff, b"+first")],
            {"a.txt": FileInfo(1)})
        # a.txt may still be streaming, so nothing is rendered yet
        self.assertEqual(["Comments"], self._renderedFiles())
        self.assertEqual([], self._viewerTexts())

        self._emitChunk(
            [(DiffType.File, b"b.txt"),
             (DiffType.Diff, b"+second")],
            {"b.txt": FileInfo(3)})

        self.assertEqual(["a.txt", "+first"], self._viewerTexts())
        self.assertEqual(0, self._rows()["a.txt"])

    def testLaterFileIsInsertedBeforeEarlierOnes(self):
        self._emitChunk(
            [(DiffType.File, b"zebra.txt"),
             (DiffType.Diff, b"+z")],
            {"zebra.txt": FileInfo(1)})
        self._emitChunk(
            [(DiffType.File, b"alpha.txt"),
             (DiffType.Diff, b"+a")],
            {"alpha.txt": FileInfo(2)})
        # the last file has no following marker yet: the end of the fetch
        # is what completes it
        self.assertEqual(["Comments", "zebra.txt"], self._renderedFiles())

        self._view._flushSortedFile()

        self.assertEqual(["Comments", "alpha.txt", "zebra.txt"],
                         self._renderedFiles())
        self.assertEqual(["alpha.txt", "+a", "zebra.txt", "+z"],
                         self._viewerTexts())

    def testRowsFollowTheInsertedLines(self):
        self._emitChunk(
            [(DiffType.File, b"zebra.txt"),
             (DiffType.Diff, b"+z")],
            {"zebra.txt": FileInfo(1)})
        self._emitChunk(
            [(DiffType.File, b"alpha.txt"),
             (DiffType.Diff, b"+a")],
            {"alpha.txt": FileInfo(2)})
        self._view._flushSortedFile()

        rows = self._rows()
        self.assertEqual(0, rows["alpha.txt"])
        self.assertEqual(2, rows["zebra.txt"])
        viewer = self._view.viewer
        self.assertEqual("alpha.txt", viewer.textLineAt(0).text())
        self.assertEqual("zebra.txt",
                         viewer.textLineAt(rows["zebra.txt"]).text())

    def testInsertedSectionFoldsOnItsOwn(self):
        self._emitChunk(
            [(DiffType.File, b"zebra.txt"),
             (DiffType.Diff, b"+z")],
            {"zebra.txt": FileInfo(1)})
        self._emitChunk(
            [(DiffType.File, b"alpha.txt"),
             (DiffType.Diff, b"+a")],
            {"alpha.txt": FileInfo(2)})
        self._view._flushSortedFile()

        viewer = self._view.viewer
        viewer.toggleFoldAt(0)

        self.assertTrue(viewer._blockModel.isLineVisible(0))
        self.assertFalse(viewer._blockModel.isLineVisible(1))
        self.assertTrue(viewer._blockModel.isLineVisible(2))

    def testStateUpdateAppliedToFileStillStreaming(self):
        """fileStateChanged arrives right after the marker, while the file
        is still being split and thus not in the list yet."""
        info = FileInfo(1)
        self._emitChunk(
            [(DiffType.File, b"new.txt"),
             (DiffType.Diff, b"+content")],
            {"new.txt": info})

        self._view._DiffView__onDiffFileStateChanged("new.txt", FileState.Added)

        self.assertEqual(FileState.Added, info.state)

        self._view._flushSortedFile()
        self.assertEqual(FileState.Added,
                         self._view.fileListModel._fileList[1][1].state)


class TestDiffViewFileOrder(TestBase):
    """File order in the diff view follows the sortDiffByFile setting."""

    def doCreateRepo(self):
        """No repo needed for these unit-level tests."""
        pass

    def setUp(self):
        super().setUp()
        self._view = DiffView()
        # Mirror _doShowCommit, which captures the setting when the fetch starts
        self._view._sortByFile = \
            ApplicationBase.instance().settings().sortDiffByFile()
        # ... and which registers the "Comments" pseudo row first
        self._view._DiffView__addToFileListView(
            self._view.tr("Comments"), 0)

    def tearDown(self):
        self._view.deleteLater()
        self.processEvents()
        super().tearDown()

    def _addFiles(self, *names):
        """Feed one file's block per name, in the given (git output) order."""
        for i, name in enumerate(names):
            self._view._DiffView__onDiffAvailable(
                [(DiffType.File, name.encode()),
                 (DiffType.Diff, b"+content")],
                {name: FileInfo(i)})

    def _renderedFileOrder(self):
        return [f for f, _ in self._view.fileListModel._fileList]

    def testDefaultIsUnsorted(self):
        """The setting defaults to off: keep the git output order."""
        settings = ApplicationBase.instance().settings()
        self.assertFalse(settings.sortDiffByFile())

        self._addFiles("zebra.txt", "alpha.txt", "mid.txt")
        self.assertEqual(["Comments", "zebra.txt", "alpha.txt", "mid.txt"],
                         self._renderedFileOrder())

    def testSortedWhenEnabled(self):
        settings = ApplicationBase.instance().settings()
        settings.setSortDiffByFile(True)
        try:
            self._view._sortByFile = True
            self._addFiles("zebra.txt", "alpha.txt", "mid.txt")
            # every file but the last is complete once the next marker
            # arrives, so it is already in the list — in name order
            self.assertEqual(["Comments", "alpha.txt", "zebra.txt"],
                             self._renderedFileOrder())

            self._view._flushSortedFile()
            self.assertEqual(
                ["Comments", "alpha.txt", "mid.txt", "zebra.txt"],
                self._renderedFileOrder())
        finally:
            settings.setSortDiffByFile(False)

    def testRenderedBeforeFetchCompletesWhenUnsorted(self):
        """With sorting off each block is rendered as soon as it arrives,
        instead of waiting for the whole commit."""
        self._addFiles("a.txt")

        self.assertEqual(["Comments", "a.txt"], self._renderedFileOrder())
        self.assertEqual(2, self._view.viewer.textLineCount())


class TestDiffViewCommentsBlock(TestBase):
    """The commit header and message fold as a single "Comments" block —
    the file list's first row already anchors there."""

    def doCreateRepo(self):
        """No repo needed for these unit-level tests."""
        pass

    def setUp(self):
        super().setUp()
        self._view = DiffView()

    def tearDown(self):
        self._view.deleteLater()
        self.processEvents()
        super().tearDown()

    def _commit(self, comments):
        return Commit(sha1="a" * 40,
                      comments=comments,
                      author="me", authorDate="2020-05-27",
                      committer="me", committerDate="2020-05-27")

    def testCommentsRegionFoldsAsOneBlock(self):
        self._view._DiffView__commitToTextLines(
            self._commit("subject\n\nbody line"))

        viewer = self._view.viewer
        blocks = viewer._blockModel.blocks()
        self.assertEqual(1, len(blocks))
        self.assertEqual(0, blocks[0].startLine)
        self.assertEqual(viewer.textLineCount() - 1, blocks[0].endLine)
        self.assertEqual("comments", blocks[0].meta["kind"])
        self.assertTrue(viewer.canFoldAt(0))

    def testFoldHidesTheMessageButKeepsTheHeaderAnchor(self):
        self._view._DiffView__commitToTextLines(
            self._commit("subject\n\nbody line"))

        viewer = self._view.viewer
        viewer.toggleFoldAt(0)

        self.assertTrue(viewer._blockModel.isLineVisible(0))
        self.assertFalse(viewer._blockModel.isLineVisible(1))


class TestDiffViewFileNavigation(TestBase):
    """The file list and the diff view locate each other through the file
    sections registered as blocks: neither side keeps or scans a copy of
    the other's line numbers."""

    def doCreateRepo(self):
        """No repo needed for these unit-level tests."""
        pass

    def setUp(self):
        super().setUp()
        self._view = DiffView()
        self._view._sortByFile = True
        # the commit's "Comments" pseudo row is always the first one
        self._view._DiffView__addToFileListView(
            self._view.tr("Comments"), 0)

    def tearDown(self):
        self._view.deleteLater()
        self.processEvents()
        super().tearDown()

    def _addFile(self, name, *body):
        items = [(DiffType.File, name.encode())]
        items += [(DiffType.Diff, line.encode()) for line in body]
        self._view._DiffView__onDiffAvailable(items, {name: FileInfo(0)})

    def _listedFiles(self):
        return [f for f, _ in self._view.fileListModel._fileList]

    def _selectListRow(self, row):
        self._view._DiffView__onFileListViewCurrentRowChanged(
            self._view.fileListProxy.index(row, 0), None)

    def testSelectingAFileJumpsToItsSection(self):
        # zebra arrives first, alpha is inserted above it: alpha's block
        # anchor moved, and no FileInfo had to be renumbered
        self._addFile("zebra.txt", "+z")
        self._addFile("alpha.txt", "+a")
        self._view._flushSortedFile()

        self.assertEqual(["Comments", "alpha.txt", "zebra.txt"],
                         self._listedFiles())
        self.assertEqual(0, self._view.viewer.fileLineForPath("alpha.txt"))
        self.assertEqual(2, self._view.viewer.fileLineForPath("zebra.txt"))

        self._selectListRow(2)
        self.assertEqual("zebra.txt",
                         self._view.viewer.textLineAt(
                             self._view.viewer.firstVisibleLine()).text())

        self._selectListRow(1)
        self.assertEqual("alpha.txt",
                         self._view.viewer.textLineAt(
                             self._view.viewer.firstVisibleLine()).text())

    def testSelectingTheCommentsRowJumpsToTheHeader(self):
        self._view._DiffView__commitToTextLines(
            Commit(sha1="a" * 40, comments="subject",
                   author="me", authorDate="2020-05-27",
                   committer="me", committerDate="2020-05-27"))
        self._addFile("a.txt", "+a")
        self._view._flushSortedFile()

        self.assertEqual(["Comments", "a.txt"], self._listedFiles())

        self._selectListRow(1)
        self.assertGreater(self._view.viewer.verticalScrollBar().value(), 0)

        self._selectListRow(0)
        self.assertEqual(0, self._view.viewer.verticalScrollBar().value())

    def testOnlyTheCommentsRowCarriesTheCommentRole(self):
        self._addFile("a.txt", "+a")
        self._view._flushSortedFile()

        model = self._view.fileListModel
        self.assertTrue(model.index(0, 0).data(FileListModel.CommentRole))
        self.assertFalse(model.index(1, 0).data(FileListModel.CommentRole))

    def testHeaderRegionHighlightsTheCommentsRow(self):
        self._addFile("a.txt", "+a")
        self._view._flushSortedFile()
        self._selectListRow(1)

        self._view._DiffView__onFileRowChanged(None)

        self.assertEqual(0, self._view.fileListView.currentIndex().row())
        self.assertTrue(
            self._view.fileListView.currentIndex().data(
                FileListModel.CommentRole))

    def testScrollingHighlightsTheOwningFileRow(self):
        self._addFile("zebra.txt", "+z")
        self._addFile("alpha.txt", "+a")
        self._view._flushSortedFile()

        self._view._DiffView__onFileRowChanged("zebra.txt")

        self.assertEqual("zebra.txt",
                         self._view.fileListView.currentIndex().data())

    def testHighlightingDoesNotReadEveryRow(self):
        """The old lookup walked the proxy and read a role off every row;
        the row now comes from the file list's own index."""
        for i in range(5):
            self._addFile("f%02d.txt" % i, "+x")
        self._view._flushSortedFile()

        model = self._view.fileListModel
        original = model.data

        def counting(index, role=Qt.DisplayRole):
            raise AssertionError("row %d was read to locate a file"
                                 % index.row())

        model.data = counting
        try:
            self._view._DiffView__onFileRowChanged("f03.txt")
        finally:
            model.data = original

        self.assertEqual(
            "f03.txt", self._view.fileListView.currentIndex().data())

    def testRowIndexIsReusedUntilTheListChanges(self):
        for i in range(3):
            self._addFile("f%02d.txt" % i, "+x")
        self._view._flushSortedFile()

        # row 0 is the "Comments" pseudo entry
        model = self._view.fileListModel
        self.assertEqual(3, model.rowForFile("f02.txt"))
        cached = model._rowByFile
        self.assertEqual(1, model.rowForFile("f00.txt"))
        self.assertIs(cached, model._rowByFile,
                      "a lookup must not rebuild the index")

        model.insertFile(1, "faa.txt", FileInfo(0))
        self.assertIsNone(model._rowByFile,
                          "a structural change must invalidate the index")
        self.assertEqual(3, model.rowForFile("f01.txt"))

    def testRemovingRowsInvalidatesTheRowIndex(self):
        self._addFile("a.txt", "+a")
        self._addFile("b.txt", "+b")
        self._view._flushSortedFile()

        model = self._view.fileListModel
        self.assertEqual(2, model.rowForFile("b.txt"))
        model.removeRows(1, 1)

        self.assertEqual(-1, model.rowForFile("a.txt"))
        self.assertEqual(1, model.rowForFile("b.txt"))

    def testUnknownFileLeavesTheSelectionAlone(self):
        self._addFile("a.txt", "+a")
        self._view._flushSortedFile()
        self._selectListRow(0)
        current = self._view.fileListView.currentIndex()

        self._view._DiffView__onFileRowChanged("not-listed.txt")

        self.assertEqual(current, self._view.fileListView.currentIndex())


class TestDiffViewDiffToolPump(TestBase):
    """The external difftool child is pumped instead of using QProcess."""

    def doCreateRepo(self):
        pass

    def setUp(self):
        super().setUp()
        self._view = DiffView()

    def tearDown(self):
        self._view._difftool.cancel()
        self._view.deleteLater()
        super().tearDown()

    def _startFakeTool(self, code: str):
        self._done = []
        self._view._difftool.finished.connect(self._done.append)
        self._view._difftoolError = bytearray()
        self.assertTrue(
            self._view._difftool.start([sys.executable, "-c", code],
                                       stdin=True))

    def _waitForTool(self):
        self.wait(10000, lambda: not self._done)

    def testPumpReportsStderrOnFailure(self):
        self._startFakeTool(
            "import sys; sys.stderr.write('boom'); sys.exit(2)")

        with patch("qgitc.diffview.QMessageBox") as box:
            self._waitForTool()

        self.assertFalse(self._view._difftool.running)
        self.assertEqual(self._done, [2])
        box.critical.assert_called_once()
        self.assertIn("boom", box.critical.call_args[0][2])

    def testPumpIsSilentOnSuccess(self):
        self._startFakeTool("print('ok')")

        with patch("qgitc.diffview.QMessageBox") as box:
            self._waitForTool()

        self.assertFalse(self._view._difftool.running)
        self.assertEqual(self._done, [0])
        box.critical.assert_not_called()

    def testFailedStartWarnsInsteadOfReportingACrash(self):
        """A missing executable is a start failure, not a crashed difftool."""
        self._done = []
        self._view._difftool.finished.connect(self._done.append)

        self.assertFalse(self._view._difftool.start(
            ["definitely-not-a-program"], stdin=True))

        with patch("qgitc.diffview.QMessageBox") as box:
            self._waitForTool()

        self.assertEqual(self._done, [-1])
        box.warning.assert_called_once()
        box.critical.assert_not_called()
        self.assertIn("Failed to start", box.warning.call_args[0][2])


class TestDiffViewUntrackedDirectory(TestBase):
    """`git status` collapses an untracked directory holding another git
    repository (a copied submodule work tree) into one trailing-slash entry.
    It must stay listed, but handing it to `git diff --no-index /dev/null`
    makes git fail with "Could not access '<dir>/null'"."""

    def doCreateRepo(self):
        super().doCreateRepo()
        # An untracked directory with its own .git: status reports "?? ksmallteam/"
        createRepo(os.path.join(self.gitDir.name, "ksmallteam"))

    def setUp(self):
        super().setUp()
        self._view = DiffView()
        self._view.setBranchDir(self.gitDir.name)

    def tearDown(self):
        self._view.deleteLater()
        self.processEvents()
        super().tearDown()

    def _untrackedCommit(self, path):
        commit = Commit()
        commit.sha1 = None
        commit.comments = path
        commit.repoDir = None
        return commit

    def _chain(self, commits):
        self._view._commitList = list(commits)
        with patch.object(self._view.fetcher, "fetch") as fetch, \
                patch("qgitc.diffview.QMessageBox") as box:
            self._view._DiffView__onFetchFinished(0)
        return fetch, box

    def _renderedFiles(self):
        return [f for f, _ in self._view.fileListModel._fileList]

    def _viewerTexts(self):
        viewer = self._view.viewer
        return [viewer.textLineAt(i).text()
                for i in range(viewer.textLineCount())]

    def testDirectoryListedButNotFetched(self):
        fetch, box = self._chain([self._untrackedCommit("ksmallteam/")])

        fetch.assert_not_called()
        box.critical.assert_not_called()
        self.assertEqual(["ksmallteam/"], self._renderedFiles())
        # The path alone: git has no patch for a directory, and any
        # invented line would read as its contents.
        self.assertEqual(["ksmallteam/"], self._viewerTexts())
        self.assertIsInstance(self._view.viewer.textLineAt(0), InfoTextLine)

    def testDirectoryListedButNotFetchedWhenSorting(self):
        self._view._sortByFile = True
        fetch, box = self._chain([self._untrackedCommit("ksmallteam/")])

        fetch.assert_not_called()
        box.critical.assert_not_called()
        self.assertEqual(["ksmallteam/"], self._renderedFiles())
        self.assertEqual(["ksmallteam/"], self._viewerTexts())

    def testUntrackedFileAfterDirectoryStillFetched(self):
        with open(os.path.join(self.gitDir.name, "a.txt"), "w") as f:
            f.write("a\n")

        fetch, box = self._chain([self._untrackedCommit("ksmallteam/"),
                                  self._untrackedCommit("a.txt")])

        fetch.assert_called_once_with(None, ["a.txt"], self._view.gitArgs)
        box.critical.assert_not_called()
        self.assertEqual(["ksmallteam/"], self._renderedFiles())


class TestDiffViewUntrackedDirectoryEndToEnd(TestBase):
    """Drive the real fetch chain from selecting the LUC row: the untracked
    directory must be listed and must not make git fail."""

    def doCreateRepo(self):
        super().doCreateRepo()
        createRepo(os.path.join(self.gitDir.name, "ksmallteam"))
        with open(os.path.join(self.gitDir.name, "a.txt"), "w") as f:
            f.write("a\n")

    def testLocalChangesWithUntrackedDirectory(self):
        view = DiffView()
        view.setBranchDir(self.gitDir.name)
        commit = Commit()
        commit.sha1 = Git.LUC_SHA1
        commit.parents = []
        commit.subCommits = []
        commit.untrackedFiles = ["ksmallteam/", "a.txt"]
        done = []
        view.endFetch.connect(lambda: done.append(1))

        try:
            with patch("qgitc.diffview.QMessageBox") as box:
                view._doShowCommit(commit)
                self.wait(10000, lambda: not done)

            box.critical.assert_not_called()
            files = [f for f, _ in view.fileListModel._fileList]
            self.assertIn("ksmallteam/", files)
            self.assertIn("a.txt", files)
            row = view.viewer.fileLineForPath("ksmallteam/")
            self.assertEqual("ksmallteam/", view.viewer.textLineAt(row).text())
            # Nothing follows the path: no invented patch header, no
            # prose that would read as the directory's contents.
            self.assertEqual(row + 1, view.viewer.textLineCount())
        finally:
            view.deleteLater()
            self.processEvents()
