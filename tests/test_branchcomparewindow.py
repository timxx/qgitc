import os

from PySide6.QtCore import QItemSelectionModel, QModelIndex, QPoint
from PySide6.QtGui import QColor, QImage
from PySide6.QtTest import QSignalSpy

from qgitc.branchcomparewindow import FileStatusEvent
from qgitc.gitutils import Git
from qgitc.imagediff import ImageDiffLine
from qgitc.windowtype import WindowType
from tests.base import TestBase


class TestBranchCompareWindow(TestBase):

    def setUp(self):
        super().setUp()
        self.window = self.app.getWindow(WindowType.BranchCompareWindow)
        self.window.show()

    def tearDown(self):
        self.window.close()
        self.processEvents()
        super().tearDown()

    def testDefaultState(self):
        self.assertTrue(self.window._isBranchDiff)
        self.assertTrue(self.window.ui.cbMergeBase.isChecked())
        self.assertEqual(self.window.ui.cbBaseBranch.currentText(), "")

    def test_compareBranches_sets_branches(self):
        # Add some branches to the comboboxes
        self.window.ui.cbBaseBranch.addItem("main")
        self.window.ui.cbBaseBranch.addItem("dev")
        self.window.ui.cbTargetBranch.addItem("main")
        self.window.ui.cbTargetBranch.addItem("dev")

        self.window.compareBranches(targetBranch="dev", baseBranch="main")
        self.assertEqual(self.window.ui.cbTargetBranch.currentText(), "dev")
        self.assertEqual(self.window.ui.cbBaseBranch.currentText(), "main")

    def test_setBranch_sets_existing_branch(self):
        combo = self.window.ui.cbBaseBranch
        combo.addItem("main")
        self.window._setBranch(combo, "main")
        self.assertEqual(combo.currentText(), "main")

    def test_setBranch_sets_non_existing_branch(self):
        combo = self.window.ui.cbBaseBranch
        self.window._setBranch(combo, "nonexistent")
        self.assertEqual(combo.currentText(), "nonexistent")

    def test_handleFileStatusEvent_adds_file_and_mergebase(self):
        event = FileStatusEvent("file.txt", "repo", "M", "old.txt", "mergebase123")
        self.window._handleFileStatusEvent(event)
        self.assertIn("repo", self.window._repoMergeBase)
        self.assertEqual(self.window._repoMergeBase["repo"], "mergebase123")

    def test_restoreState_and_saveState(self):
        # Save state should return True if super().saveState() returns True
        self.assertTrue(self.window.saveState())
        self.assertTrue(self.window.restoreState())

    def test_onSelectFileChanged_invalid_index(self):
        # Should not raise if index is invalid
        self.window._onSelectFileChanged(QModelIndex(), QModelIndex())

    def test_onFilesContextMenuRequested_does_nothing(self):
        # Should not raise
        self.window._onFilesContextMenuRequested(QPoint())

    def test_event_handles_FileStatusEvent(self):
        event = FileStatusEvent("file.txt", "repo", "M")
        result = self.window.event(event)
        self.assertTrue(result)


class TestBranchCompareWindowImageDiff(TestBase):

    def setUp(self):
        super().setUp()
        self.window = self.app.getWindow(WindowType.BranchCompareWindow)
        self.window.show()
        self.processEvents()

    def tearDown(self):
        self.window.close()
        self.processEvents()
        super().tearDown()

    def _writeImage(self, color):
        image = QImage(12, 8, QImage.Format_ARGB32)
        image.fill(color)
        self.assertTrue(image.save(os.path.join(self.gitDir.name,
                                                "image.png")))

    def _commitImage(self, color, message):
        self._writeImage(color)
        Git.addFiles(repoDir=self.gitDir.name, files=["image.png"])
        Git.commit(message, repoDir=self.gitDir.name)

    def _prepareBranches(self):
        self._commitImage(QColor(0, 255, 0), "base image")
        Git.checkOutput(["checkout", "-b", "feature"],
                        repoDir=self.gitDir.name)
        self._commitImage(QColor(255, 0, 0), "red image")
        self._commitImage(QColor(0, 0, 255), "blue image")
        Git.checkOutput(["checkout", "main"], repoDir=self.gitDir.name)

    def _imageLines(self):
        return [line for line in
                self.window.ui.diffViewer._textLines.values()
                if isinstance(line, ImageDiffLine)]

    def _imagesReady(self):
        lines = self._imageLines()
        return bool(lines) and all(not line._loading for line in lines)

    def _showBranchDiff(self):
        self.window.compareBranches(baseBranch="main",
                                    targetBranch="feature")
        self.wait(10000, lambda: self.window._filesModel.rowCount() == 0)
        self.processEvents()
        self.assertEqual(1, self.window._filesModel.rowCount())
        spy = QSignalSpy(self.window._diffFetcher.fetchFinished)
        logSpy = QSignalSpy(
            self.window.ui.commitPanel.logView.fetcher.fetchFinished)
        lvFiles = self.window.ui.lvFiles
        lvFiles.selectionModel().setCurrentIndex(
            lvFiles.model().index(0, 0),
            QItemSelectionModel.ClearAndSelect)
        self.processEvents()
        self.wait(10000, lambda: spy.count() == 0)
        self.assertGreater(spy.count(), 0)
        self.wait(10000, lambda: logSpy.count() == 0)
        self.assertGreater(logSpy.count(), 0)
        return lvFiles

    def test_branch_diff_shows_image_preview(self):
        self._prepareBranches()

        self._showBranchDiff()
        self.wait(5000, lambda: not self._imagesReady())

        lines = self._imageLines()
        self.assertEqual(1, len(lines))
        self.assertTrue(lines[0].hasBothImages())
        self.assertEqual(lines[0]._oldImage.pixelColor(0, 0),
                         QColor(0, 255, 0))
        self.assertEqual(lines[0]._newImage.pixelColor(0, 0),
                         QColor(0, 0, 255))

    def test_branch_diff_shows_added_image_preview(self):
        Git.checkOutput(["checkout", "-b", "feature"],
                        repoDir=self.gitDir.name)
        self._commitImage(QColor(0, 0, 255), "add image")
        Git.checkOutput(["checkout", "main"], repoDir=self.gitDir.name)

        self._showBranchDiff()
        self.wait(5000, lambda: not self._imagesReady())

        lines = self._imageLines()
        self.assertEqual(1, len(lines))
        self.assertTrue(self._imagesReady())
        self.assertTrue(lines[0]._isAdded)
        self.assertIsNone(lines[0]._oldImage)
        self.assertIsNotNone(lines[0]._newImage)
        self.assertEqual(lines[0]._newImage.pixelColor(0, 0),
                         QColor(0, 0, 255))

    def test_commit_diff_shows_image_preview(self):
        self._prepareBranches()

        self._showBranchDiff()
        self.wait(5000, lambda: not self._imagesReady())
        self.assertTrue(self._imagesReady())
        logView = self.window.ui.commitPanel.logView
        self.wait(10000, lambda: (logView.getCount() == 0 or
                                  logView.fetcher.isLoading()))
        self.assertGreater(logView.getCount(), 0)
        spy = QSignalSpy(self.window._diffFetcher.fetchFinished)
        logView.setCurrentIndex(0)
        self.wait(10000, lambda: spy.count() == 0)
        self.assertGreater(spy.count(), 0)
        self.wait(5000, lambda: not self._imagesReady())

        lines = self._imageLines()
        self.assertEqual(1, len(lines))
        self.assertTrue(lines[0].hasBothImages())
        self.assertEqual(lines[0]._oldImage.pixelColor(0, 0),
                         QColor(255, 0, 0))
        self.assertEqual(lines[0]._newImage.pixelColor(0, 0),
                         QColor(0, 0, 255))
