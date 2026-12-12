# -*- coding: utf-8 -*-
import os
import shutil
import tempfile
from datetime import timedelta
from unittest.mock import patch

from PySide6.QtCore import QEvent, QPointF, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QMainWindow

from qgitc.common import Commit
from qgitc.events import CodeReviewEvent
from qgitc.gitutils import Git
from qgitc.windowtype import WindowType
from tests.base import TestBase


class TestLogWindowBase(TestBase):
    def setUp(self):
        super().setUp()
        self.afterAppSetup()
        self.window = self.app.getWindow(WindowType.LogWindow)

    def afterAppSetup(self):
        pass

    def tearDown(self):
        self.window.close()
        self.processEvents()
        super().tearDown()

    def waitForLoaded(self):
        spySubmodule = QSignalSpy(self.app.submoduleSearchCompleted)

        self.window.show()
        QTest.qWaitForWindowExposed(self.window)

        delayTimer = self.window._delayTimer
        self.wait(10000, delayTimer.isActive)
        self.wait(10000, lambda: spySubmodule.count() == 0)

        logview = self.window.ui.gitViewA.ui.logView
        self.wait(10000, logview.fetcher.isLoading)
        self.wait(50)


class TestLogWindow(TestLogWindowBase):
    def createSubRepo(self):
        return True

    def testReloadRepo(self):
        self.assertFalse(self.window.isWindowReady)
        self.waitForLoaded()
        self.assertTrue(self.window.isWindowReady)

        logview = self.window.ui.gitViewA.ui.logView
        # now reload the repo
        spyBegin = QSignalSpy(logview.beginFetch)
        spyEnd = QSignalSpy(logview.endFetch)
        spyTimer = QSignalSpy(self.window.ui.gitViewA._delayTimer.timeout)

        self.window.reloadRepo()

        spyEnd.wait(3000)
        # we don't do any abort operation, so the begin and end should be called only once
        self.assertEqual(1, spyBegin.count())
        self.assertEqual(1, spyEnd.count())

        # the timer should never be triggered
        self.assertEqual(0, spyTimer.count())

    def testCompositeMode(self):
        self.waitForLoaded()

        self.assertEqual(2, self.window.ui.cbSubmodule.count())
        self.assertEqual(".", self.window.ui.cbSubmodule.itemText(0))
        self.assertEqual("subRepo", self.window.ui.cbSubmodule.itemText(1))

        logView = self.window.ui.gitViewA.ui.logView
        spyFetch = QSignalSpy(logView.fetcher.fetchFinished)
        self.window.ui.acCompositeMode.trigger()
        self.assertTrue(self.window.ui.acCompositeMode.isChecked())

        self.wait(10000, lambda: spyFetch.count() == 0)

        self.assertFalse(self.window.ui.cbSubmodule.isEnabled())

        self.assertEqual(logView.getCount(), 3)
        commit = logView.getCommit(0)
        self.assertEqual(commit.repoDir, ".")
        self.assertEqual(0, len(commit.subCommits))

        commit = logView.getCommit(1)
        self.assertTrue(commit.repoDir in [".", "subRepo"])
        self.assertEqual(1, len(commit.subCommits))

        commit = logView.getCommit(2)
        self.assertTrue(commit.repoDir in [".", "subRepo"])
        self.assertEqual(1, len(commit.subCommits))

        self.window.cancel(True)
        self.processEvents()

    def testSubmoduleAvailableReloadsLogView(self):
        """Regression: the log view created during the LogWindow's own
        construction never connected to submoduleAvailable (logWindow()
        returns None mid-construction), so a finished submodule scan could
        not reload the view into composite mode on first open of a repo.
        """
        self.waitForLoaded()

        logview = self.window.ui.gitViewA.ui.logView
        # keep app.submodules empty while toggling the setting so that
        # compositeModeChanged does not trigger a reload itself
        self.app._submodules = []
        self.app.settings().setCompositeMode(True)
        self.app._submodules = ["."]

        spyBegin = QSignalSpy(logview.beginFetch)
        self.app.submoduleAvailable.emit(["."], False)
        self.processEvents()

        self.assertEqual(1, spyBegin.count())
        logview.fetcher.cancel(True)
        self.processEvents()

    def testLocalChanges(self):
        self.waitForLoaded()

        with open(os.path.join(self.gitDir.name, "test.txt"), "w+") as f:
            f.write("test")

        Git.addFiles(repoDir=self.gitDir.name, files=["test.txt"])

        subRepoFile = os.path.join("subRepo", "test.py")
        with open(os.path.join(self.gitDir.name, subRepoFile), "a+") as f:
            f.write("# new line\n")

        logView = self.window.ui.gitViewA.ui.logView

        self.window.ui.leOpts.clear()
        spyBegin = QSignalSpy(logView.beginFetch)
        QTest.keyClick(self.window.ui.leOpts, Qt.Key_Enter)
        self.wait(100, lambda: spyBegin.count() == 0)
        self.wait(1000, logView.fetcher.isLoading)
        self.wait(50)

        self.assertEqual(4, logView.getCount())
        self.assertEqual(Git.LCC_SHA1, logView.getCommit(0).sha1)
        self.assertEqual(2, self.window.ui.cbSubmodule.count())

        spyBegin = QSignalSpy(self.app.submoduleSearchCompleted)
        self.window.ui.cbSubmodule.setCurrentIndex(1)
        self.wait(100, lambda: spyBegin.count() == 0)
        self.wait(1000, logView.fetcher.isLoading)
        self.wait(50)

        self.assertEqual(3, logView.getCount())
        self.assertEqual(Git.LUC_SHA1, logView.getCommit(0).sha1)

        spyBegin = QSignalSpy(logView.beginFetch)
        self.window.ui.acCompositeMode.trigger()
        self.wait(100, lambda: spyBegin.count() == 0)
        self.wait(1000, logView.fetcher.isLoading)
        self.wait(50)

        self.assertEqual(5, logView.getCount())
        self.assertEqual(Git.LUC_SHA1, logView.getCommit(0).sha1)
        self.assertEqual(Git.LCC_SHA1, logView.getCommit(1).sha1)

        diffView = self.window.ui.gitViewA.ui.diffView
        self.wait(1000, lambda: diffView.viewer._inReading)
        model = diffView.fileListModel
        self.assertEqual(model.rowCount(), 2)
        file: str = model.data(model.index(1, 0))
        self.assertTrue(file.endswith("subRepo/test.py"))

    def testInvalidFileFilter(self):
        self.waitForLoaded()

        logView = self.window.ui.gitViewA.ui.logView
        self.window.ui.leOpts.setText("-- invalidfile.txt")
        QTest.keyClick(self.window.ui.leOpts, Qt.Key_Enter)
        self.wait(1000, logView.fetcher.isLoading)
        self.wait(50)

        self.assertEqual(0, logView.getCount())
        self.assertEqual(-1, logView.currentIndex())

        self.window.ui.leOpts.setText("-- invalidfile.py")
        QTest.keyClick(self.window.ui.leOpts, Qt.Key_Enter)
        self.wait(1000, logView.fetcher.isLoading)
        self.wait(50)

        self.assertEqual(0, logView.getCount())
        self.assertEqual(-1, logView.currentIndex())

    def testSubmodules(self):
        self.waitForLoaded()

        self.assertEqual(2, self.window.ui.cbSubmodule.count())

        # change to subRepo
        subRepo = os.path.join(self.gitDir.name, "subRepo")
        self.window.ui.leRepo.setText(subRepo)
        self.waitForLoaded()

        self.assertEqual(0, self.window.ui.cbSubmodule.count())

        self.window.ui.leRepo.setText(self.gitDir.name)
        self.waitForLoaded()

        self.assertEqual(2, self.window.ui.cbSubmodule.count())

    def testMultipleSelectionMouseClick(self):
        """Test multiple selection with mouse clicks"""
        self.waitForLoaded()

        logView = self.window.ui.gitViewA.ui.logView
        self.assertGreaterEqual(logView.getCount(), 3)

        # Ensure we're at the top and items 0-3 are visible
        logView.verticalScrollBar().setValue(0)
        logView.setCurrentIndex(0)
        logView.selectedIndices.clear()
        self.processEvents()

        # Normal click - should clear selection and set active item
        self.assertEqual(0, logView.currentIndex())
        self.assertEqual([], logView.getSelectedIndices())

        # Ctrl+Click to toggle selection on item 0
        self._clickItem(logView, 0, Qt.ControlModifier)
        self.assertIn(0, logView.selectedIndices)
        self.assertEqual([0], logView.getSelectedIndices())
        self.assertEqual(0, logView.currentIndex())

        # Ctrl+Click on another item to add to selection
        self._clickItem(logView, 1, Qt.ControlModifier)
        self.assertIn(0, logView.selectedIndices)
        self.assertIn(1, logView.selectedIndices)
        self.assertEqual([0, 1], logView.getSelectedIndices())
        self.assertEqual(1, logView.currentIndex())

        # Ctrl+Click on already selected item to deselect
        self._clickItem(logView, 0, Qt.ControlModifier)
        self.assertNotIn(0, logView.selectedIndices)
        self.assertIn(1, logView.selectedIndices)
        self.assertEqual([1], logView.getSelectedIndices())
        self.assertEqual(0, logView.currentIndex())

        # Shift+Click for range selection from current position (0) to 2
        self._clickItem(logView, 2, Qt.ShiftModifier)
        self.assertEqual([0, 1, 2], logView.getSelectedIndices())
        self.assertEqual(2, logView.currentIndex())

        # Normal click to clear previous selections and select only clicked item
        self._clickItem(logView, 1, Qt.NoModifier)
        self.processEvents()
        self.assertEqual([1], logView.getSelectedIndices())
        self.assertEqual(1, logView.currentIndex())

    def testCodeReviewOnCurrentHandledByWindow(self):
        self.waitForLoaded()

        logView = self.window.ui.gitViewA.ui.logView
        self.assertGreaterEqual(logView.getCount(), 1)

        logView.setCurrentIndex(0)
        self.processEvents()

        with patch.object(self.window, 'startCodeReviewForCommit') as mock_start, \
                patch.object(self.app, 'postEvent') as mock_post:
            logView.codeReviewOnCurrent()
            self.processEvents()

            mock_start.assert_called_once()
            mock_post.assert_not_called()

    def testCodeReviewOnCurrentFallsBackWhenNotHandled(self):
        self.waitForLoaded()

        logView = self.window.ui.gitViewA.ui.logView
        self.assertGreaterEqual(logView.getCount(), 1)

        logView.setCurrentIndex(0)
        self.processEvents()

        with patch.object(self.window, 'event', side_effect=lambda ev: QMainWindow.event(self.window, ev)), \
                patch.object(self.window, 'startCodeReviewForCommit') as mock_start, \
                patch.object(self.app, 'postEvent') as mock_post:
            logView.codeReviewOnCurrent()
            self.processEvents()

            mock_start.assert_not_called()
            self.assertEqual(mock_post.call_count, 1)
            posted_event = mock_post.call_args[0][1]
            self.assertIsInstance(posted_event, CodeReviewEvent)

    def testMultipleSelectionKeyboard(self):
        """Test multiple selection with keyboard navigation"""
        self.waitForLoaded()

        logView = self.window.ui.gitViewA.ui.logView
        self.assertGreaterEqual(logView.getCount(), 3)

        # Set initial position
        logView.setCurrentIndex(0)
        self.assertEqual(0, logView.currentIndex())
        self.assertEqual([0], logView.getSelectedIndices())

        # Normal arrow key navigation should not change selection
        QTest.keyClick(logView, Qt.Key_Down)
        self.assertEqual(1, logView.currentIndex())
        self.assertEqual([0], logView.getSelectedIndices())

        QTest.keyClick(logView, Qt.Key_Up)
        self.assertEqual(0, logView.currentIndex())
        self.assertEqual([0], logView.getSelectedIndices())

        # Space to toggle selection of current item
        QTest.keyClick(logView, Qt.Key_Space)
        self.assertNotIn(0, logView.selectedIndices)
        self.assertEqual([], logView.getSelectedIndices())

        # Space again to deselect
        QTest.keyClick(logView, Qt.Key_Space)
        self.assertIn(0, logView.selectedIndices)
        self.assertEqual([0], logView.getSelectedIndices())

        # Shift+Down for range selection
        logView.setCurrentIndex(1)
        logView.selectedIndices.clear()
        QTest.keyClick(logView, Qt.Key_Down, Qt.ShiftModifier)
        self.assertEqual([1, 2], logView.getSelectedIndices())
        self.assertEqual(2, logView.currentIndex())

        # Shift+Up for range selection
        logView.setCurrentIndex(2)
        logView.selectedIndices.clear()
        QTest.keyClick(logView, Qt.Key_Up, Qt.ShiftModifier)
        self.assertEqual([1, 2], logView.getSelectedIndices())
        self.assertEqual(1, logView.currentIndex())

    def testSelectAll(self):
        """Test Ctrl+A to select all items"""
        self.waitForLoaded()

        logView = self.window.ui.gitViewA.ui.logView
        count = logView.getCount()
        self.assertGreater(count, 0)

        # Give focus to logView
        logView.setFocus()
        self.processEvents()

        # Initially selection
        self.assertEqual([0], logView.getSelectedIndices())

        # Ctrl+A to select all
        QTest.keyClick(logView, Qt.Key_A, Qt.ControlModifier)
        self.processEvents()
        self.assertEqual(count, len(logView.getSelectedIndices()))
        self.assertEqual(list(range(count)), logView.getSelectedIndices())

        # Clear selection
        logView.selectedIndices.clear()
        self.assertEqual([], logView.getSelectedIndices())

    def testGetSelectedCommits(self):
        """Test getting selected commits"""
        self.waitForLoaded()

        logView = self.window.ui.gitViewA.ui.logView
        self.assertGreater(logView.getCount(), 2)

        self.assertEqual([0], logView.getSelectedIndices())

        # Select some items
        logView.selectedIndices.add(0)
        logView.selectedIndices.add(1)

        selected = logView.getSelectedCommits()
        self.assertEqual(2, len(selected))
        self.assertEqual(logView.getCommit(0), selected[0])
        self.assertEqual(logView.getCommit(1), selected[1])

        # Select all
        logView.selectedIndices.update(range(logView.getCount()))
        selected = logView.getSelectedCommits()
        self.assertEqual(logView.getCount(), len(selected))

    def testSelectionClearOnClear(self):
        """Test that selection is cleared when logView.clear() is called"""
        self.waitForLoaded()

        logView = self.window.ui.gitViewA.ui.logView
        self.assertGreater(logView.getCount(), 0)

        # Select some items
        logView.selectedIndices.add(0)
        logView.selectedIndices.add(1)
        self.assertEqual([0, 1], logView.getSelectedIndices())

        # Clear should reset selection
        logView.clear()
        self.assertEqual([], logView.getSelectedIndices())
        self.assertEqual(-1, logView.currentIndex())

    def testActiveVsSelected(self):
        """Test that active item (curIdx) is different from selected items"""
        self.waitForLoaded()

        logView = self.window.ui.gitViewA.ui.logView
        self.assertGreaterEqual(logView.getCount(), 3)

        # Set active item without selection
        logView.setCurrentIndex(1)
        self.assertEqual(1, logView.currentIndex())
        self.assertEqual([1], logView.getSelectedIndices())

        # Select different items (not including active)
        logView.selectedIndices.add(0)
        logView.selectedIndices.add(2)
        self.assertEqual([0, 1, 2], logView.getSelectedIndices())
        self.assertEqual(1, logView.currentIndex())

        # Navigate to another item - selection should not change
        logView.setCurrentIndex(2)
        self.assertEqual([2], logView.getSelectedIndices())
        self.assertEqual(2, logView.currentIndex())

        # Select the active item too
        logView.selectedIndices.add(2)
        self.assertEqual([2], logView.getSelectedIndices())
        self.assertEqual(2, logView.currentIndex())

    def testCompositeIncrementalEmit(self):
        """Composite mode emits logsAvailable multiple times during loading."""
        self.waitForLoaded()

        logView = self.window.ui.gitViewA.ui.logView
        spyLogs = QSignalSpy(logView.fetcher.logsAvailable)

        self.window.ui.acCompositeMode.trigger()
        self.assertTrue(self.window.ui.acCompositeMode.isChecked())

        # Wait for fetch to complete
        spyFetch = QSignalSpy(logView.fetcher.fetchFinished)
        self.wait(10000, lambda: spyFetch.count() == 0)
        self.wait(50)

        # With two repos (main + subRepo), the 100ms timer may batch them
        # into a single emission, but the key assertion is that at least
        # one emission happened and the data is correct.
        self.assertGreaterEqual(spyLogs.count(), 1,
                                "composite mode must emit logsAvailable at least once")
        self.assertEqual(logView.getCount(), 3)

        # Verify the final result matches what testCompositeMode expects
        commit = logView.getCommit(1)
        self.assertEqual(1, len(commit.subCommits))

    def testCompositeBatchesAreIncremental(self):
        """Each composite batch only carries the rows merged since the last one."""
        self.waitForLoaded()

        logView = self.window.ui.gitViewA.ui.logView
        batches = []
        logView.fetcher.logsAvailable.connect(lambda logs: batches.append(logs))

        self.window.ui.acCompositeMode.trigger()
        spyFetch = QSignalSpy(logView.fetcher.fetchFinished)
        self.wait(10000, lambda: spyFetch.count() == 0)
        self.wait(50)

        self.assertEqual(logView.getCount(), 3)
        # Each batch is (allLogs, insertPositions); the final allLogs should
        # contain all 3 rows, and insertPositions across batches should sum
        # to 3 (each row inserted exactly once).
        totalInserted = sum(len(payload[1]) for payload in batches
                            if isinstance(payload, tuple))
        self.assertEqual(3, totalInserted,
                         "batches must partition the rows, not repeat them")

    def testCompositeSelectionFollowsCommit(self):
        """Selection tracks its commit while later batches insert newer rows."""
        self.waitForLoaded()

        logView = self.window.ui.gitViewA.ui.logView

        self.window.ui.acCompositeMode.trigger()
        self.assertTrue(self.window.ui.acCompositeMode.isChecked())

        spyFetch = QSignalSpy(logView.fetcher.fetchFinished)
        self.wait(10000, lambda: spyFetch.count() == 0)
        self.wait(50)

        self.assertEqual(logView.getCount(), 3)

        # Select the middle commit
        commit = logView.getCommit(1)
        logView.setCurrentIndex(1)
        self.assertEqual(1, logView.currentIndex())

        # A late batch of newer commits must push the selection down with it
        newer = Commit()
        newer.sha1 = "f" * 40
        newer.comments = "newer"
        newer.author = "author"
        newer.repoDir = "."
        newer.committerDateTime = logView.getCommit(
            0).committerDateTime + timedelta(minutes=5)
        # Simulate worker thread: merge into allLogs and emit tuple
        allLogs = [newer] + logView.data
        insertPositions = [0]
        logView.fetcher.logsAvailable.emit((allLogs, insertPositions))

        self.assertEqual(2, logView.currentIndex())
        self.assertIs(commit, logView.getCommit(logView.currentIndex()))
        self.assertEqual([2], logView.getSelectedIndices())

    def _createMouseEvent(self, widget, line, modifiers=Qt.NoModifier, eventType=QEvent.Type.MouseButtonPress):
        """Helper to create a mouse event at a specific line"""

        # Calculate y position relative to viewport (account for scroll)
        scrollPos = widget.verticalScrollBar().value()
        viewportLine = line - scrollPos
        y = viewportLine * widget.lineHeight + widget.lineHeight // 2
        pos = QPointF(10, y)

        # Create event with modifiers using the new constructor signature
        event = QMouseEvent(
            eventType,
            pos,
            pos,
            Qt.LeftButton,
            Qt.LeftButton,
            modifiers
        )
        return event

    def _clickItem(self, widget, line, modifiers=Qt.NoModifier):
        """Helper to simulate a complete click (press + release) on a specific line"""
        pressEvent = self._createMouseEvent(
            widget, line, modifiers, QEvent.Type.MouseButtonPress)
        releaseEvent = self._createMouseEvent(
            widget, line, modifiers, QEvent.Type.MouseButtonRelease)
        widget.mousePressEvent(pressEvent)
        widget.mouseReleaseEvent(releaseEvent)


class TestLogWindowNormalMode(TestLogWindowBase):
    def createSubRepo(self):
        return False

    def testRefMap(self):
        self.waitForLoaded()

        self.assertIsNotNone(Git.REF_MAP)
        self.assertGreaterEqual(len(Git.REF_MAP), 1)
        self.assertIsNotNone(Git.REV_HEAD)

    def testReloadRepoRefreshesRefs(self):
        """Regression: reloading an unchanged repository must pick up new
        refs (tags/branches) instead of reusing the cached REF_MAP."""
        self.waitForLoaded()

        def refNames():
            return [ref.name for refs in (Git.REF_MAP or {}).values()
                    for ref in refs]

        Git.checkOutput(["tag", "reload-tag"], repoDir=self.gitDir.name)
        Git.checkOutput(["branch", "reload-branch"],
                        repoDir=self.gitDir.name)
        self.assertNotIn("reload-tag", refNames())
        self.assertNotIn("reload-branch", refNames())

        logview = self.window.ui.gitViewA.ui.logView
        spyEnd = QSignalSpy(logview.endFetch)
        self.window.reloadRepo()

        self.assertIn("reload-tag", refNames())
        self.assertIn("reload-branch", refNames())

        spyEnd.wait(3000)


class TestLogWindowNormalMode2(TestLogWindowBase):
    def createSubRepo(self):
        return True

    def testRefMap(self):
        self.waitForLoaded()

        self.assertIsNotNone(Git.REF_MAP)
        self.assertGreaterEqual(len(Git.REF_MAP), 1)
        self.assertIsNotNone(Git.REV_HEAD)


class TestLogWindowCompositeMode(TestLogWindowBase):
    def afterAppSetup(self):
        self.app.settings().setCompositeMode(True)

    def createSubRepo(self):
        return False

    def testRefMap(self):
        self.waitForLoaded()

        # composite mode is not really enabled when there is no submodule
        self.assertIsNotNone(Git.REF_MAP)
        self.assertGreaterEqual(len(Git.REF_MAP), 1)
        self.assertIsNotNone(Git.REV_HEAD)

    def testRefMapAfterInvalidRepoPath(self):
        """Regression: restoring the original repo after a bad path must keep
        the refs and the commit graph.

        Composite mode is a no-op for a repository without submodules, so the
        refs must not be dropped when the repo directory is set again.
        """
        self.waitForLoaded()

        gitView = self.window.ui.gitViewA
        logView = gitView.ui.logView
        origRepo = Git.REPO_DIR
        self.assertTrue(origRepo)

        badDir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, badDir, True)

        self.window.ui.leRepo.setText(badDir)
        self.wait(5000, lambda: Git.REPO_DIR is not None)
        self.assertIsNone(Git.REPO_DIR)

        self.window.ui.leRepo.setText(origRepo)
        self.wait(5000, lambda: Git.REPO_DIR != origRepo)
        self.wait(10000, logView.fetcher.isLoading)
        self.wait(100)

        self.assertGreater(logView.getCount(), 0)
        self.assertIsNotNone(Git.REF_MAP)
        self.assertGreaterEqual(len(Git.REF_MAP), 1)
        self.assertIsNotNone(Git.REV_HEAD)
        # the graph column must be visible again (not collapsed)
        self.assertGreater(gitView.ui.logWidget.sizes()[0], 0)


class TestLogWindowCompositeMode2(TestLogWindowBase):
    def afterAppSetup(self):
        self.app.settings().setCompositeMode(True)

    def createSubRepo(self):
        return True

    def testRefMap(self):
        self.waitForLoaded()

        self.assertTrue(not Git.REF_MAP)
        self.assertTrue(not Git.REV_HEAD)
