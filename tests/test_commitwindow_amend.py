# -*- coding: utf-8 -*-

import os
from unittest.mock import Mock, patch

from PySide6.QtCore import Qt
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QMessageBox

from qgitc.amendcommitmodel import AmendCommitInfo
from qgitc.applicationbase import ApplicationBase
from qgitc.cancelevent import CancelEvent
from qgitc.commitwindow import AmendCommitDetectedEvent, CommitWindow
from qgitc.gitutils import Git
from qgitc.windowtype import WindowType
from tests.base import TestBase


class TestCommitWindowAmend(TestBase):
    """Test amend commit detection background processing"""

    def setUp(self):
        super().setUp()
        self.window = self.app.getWindow(WindowType.CommitWindow)
        self.window.show()
        self.processEvents()
        self.waitForLoaded()

    def tearDown(self):
        if self.window:
            self.window.close()
            self.window = None
        super().tearDown()

    def createSubRepo(self):
        return True

    def createSubmodule(self):
        return True

    def waitForLoaded(self):
        self.wait(10000, self.window._statusFetcher.isRunning)
        self.wait(10000, self.window._infoFetcher.isRunning)
        self.wait(10000, self.window._submoduleExecutor.isRunning)
        self.wait(50)

    def test_amendDetectExecutorInitialized(self):
        """Test that the amend detect executor is properly initialized"""
        self.assertIsNotNone(self.window._amendDetectExecutor)
        self.assertIsInstance(self.window._amendDetectionResults, list)
        self.assertEqual(len(self.window._amendDetectionResults), 0)

    def test_detectAmendCommits_noStagedFiles(self):
        """Test amend detection with no staged files (detects from HEAD)"""
        self.assertEqual(self.window._stagedModel.rowCount(), 0)

        # Execute detection
        spyFinished = QSignalSpy(self.window._amendDetectExecutor.finished)
        self.window._detectAmendCommits()

        # Results should be cleared initially
        self.assertEqual(len(self.window._amendDetectionResults), 0)
        self.wait(1000, lambda: spyFinished.count() == 0)
        self.processEvents()

        self.assertGreaterEqual(len(self.window._amendDetectionResults), 1)

    def test_detectAmendCommits_withStagedFiles(self):
        """Test amend detection with staged files"""
        stagedFile = "staged.txt"
        with open(os.path.join(self.gitDir.name, stagedFile), "w") as f:
            f.write("staged")

        Git.addFiles(repoDir=self.gitDir.name, files=[stagedFile])

        QTest.mouseClick(self.window.ui.tbRefresh, Qt.LeftButton)
        self.waitForLoaded()
        self.wait(5000, lambda: self.window._stagedModel.rowCount() == 0)
        self.assertGreater(self.window._stagedModel.rowCount(), 0)

        spyFinished = QSignalSpy(self.window._amendDetectExecutor.finished)
        self.window._detectAmendCommits()
        self.wait(1000, lambda: spyFinished.count() == 0)
        self.processEvents()

        self.assertGreaterEqual(len(self.window._amendDetectionResults), 1)
        self.assertTrue(
            any(commit.repoDir is None for commit in self.window._amendDetectionResults))

    def test_doDetectAmendCommits_withValidCommit(self):
        """Test the worker method that detects a single commit"""
        submodule = "."
        # Create a mock thread for CancelEvent
        mockThread = Mock()
        mockThread.isInterruptionRequested.return_value = False
        cancelEvent = CancelEvent(mockThread)

        # Mock Git.commitSummary to return commit data
        mockSummary = {
            "sha1": "abc123",
            "subject": "Test commit",
            "body": "Test body",
            "author": "Test Author",
            "date": "2024-01-01 12:00:00"
        }

        with patch.object(Git, "commitSummary", return_value=mockSummary):
            with patch.object(ApplicationBase.instance(), "postEvent") as mockPost:
                # Execute the worker method
                self.window._doDetectAmendCommits(submodule, None, cancelEvent)

                # Verify event was posted
                mockPost.assert_called_once()
                args = mockPost.call_args[0]
                self.assertEqual(args[0], self.window)
                self.assertIsInstance(args[1], AmendCommitDetectedEvent)
                self.assertEqual(args[1].commitInfo.sha1, "abc123")
                self.assertEqual(args[1].commitInfo.subject, "Test commit")

    def test_doDetectAmendCommits_cancelled(self):
        """Test that worker respects cancel event"""
        submodule = "."
        # Create a mock thread for CancelEvent
        mockThread = Mock()
        mockThread.isInterruptionRequested.return_value = True
        cancelEvent = CancelEvent(mockThread)

        with patch.object(Git, "commitSummary") as mockSummary:
            with patch.object(ApplicationBase.instance(), "postEvent") as mockPost:
                # Execute the worker method
                self.window._doDetectAmendCommits(submodule, None, cancelEvent)

                # Verify Git was not called and no event posted
                mockSummary.assert_not_called()
                mockPost.assert_not_called()

    def test_doDetectAmendCommits_noCommit(self):
        """Test worker when no commit is found"""
        submodule = "."
        # Create a mock thread for CancelEvent
        mockThread = Mock()
        mockThread.isInterruptionRequested.return_value = False
        cancelEvent = CancelEvent(mockThread)

        with patch.object(Git, "commitSummary", return_value=None):
            with patch.object(ApplicationBase.instance(), "postEvent") as mockPost:
                # Execute the worker method
                self.window._doDetectAmendCommits(submodule, None, cancelEvent)

                # Verify no event was posted
                mockPost.assert_not_called()

    def test_handleAmendCommitDetectedEvent(self):
        """Test event handler accumulates results on UI thread"""
        commitInfo1 = AmendCommitInfo(
            repoDir=None,
            sha1="abc123",
            subject="Main commit",
            body="Body1",
            author="Author1",
            date="2024-01-01",
            willAmend=True
        )
        commitInfo2 = AmendCommitInfo(
            repoDir="submodule1",
            sha1="def456",
            subject="Sub commit",
            body="Body2",
            author="Author2",
            date="2024-01-02",
            willAmend=True
        )

        # Clear results
        self.window._amendDetectionResults.clear()

        # Handle events
        self.window._handleAmendCommitDetectedEvent(commitInfo1)
        self.window._handleAmendCommitDetectedEvent(commitInfo2)

        # Verify accumulation
        self.assertEqual(len(self.window._amendDetectionResults), 2)
        self.assertEqual(self.window._amendDetectionResults[0].sha1, "abc123")
        self.assertEqual(self.window._amendDetectionResults[1].sha1, "def456")

    def test_onAmendDetectFinished_withMainCommit(self):
        """Test finished handler with main repo commit"""
        # Prepare detection results
        mainCommit = AmendCommitInfo(
            repoDir=None,
            sha1="abc123",
            subject="Main commit",
            body="Main body",
            author="Author",
            date="2024-01-01",
            willAmend=True
        )
        subCommit = AmendCommitInfo(
            repoDir="submodule1",
            sha1="def456",
            subject="Sub commit",
            body="Sub body",
            author="Author",
            date="2024-01-02",
            willAmend=True
        )

        self.window._amendDetectionResults = [mainCommit, subCommit]
        self.window._stagedModel = Mock()
        self.window._stagedModel.rowCount.return_value = 1  # Has staged files

        with patch.object(ApplicationBase.instance(), "postEvent") as mockPost:
            # Execute finished handler
            self.window._onAmendDetectFinished()

            # Verify template event was posted with main commit body
            mockPost.assert_called_once()
            args = mockPost.call_args[0]
            self.assertEqual(args[0], self.window)

            # Verify model was updated with both commits
            commits = self.window._amendCommitsModel.getAllCommits()
            self.assertEqual(len(commits), 2)

    def test_onAmendDetectFinished_noStagedFiles_filtersByMessage(self):
        """Test finished handler filters by message when no staged files"""
        # Create commits with different subjects
        mainCommit = AmendCommitInfo(
            repoDir=None,
            sha1="abc123",
            subject="Matching commit",
            body="Main body",
            author="Author",
            date="2024-01-01",
            willAmend=True
        )
        subCommit1 = AmendCommitInfo(
            repoDir="submodule1",
            sha1="def456",
            subject="Matching commit",  # Same subject
            body="Sub body 1",
            author="Author",
            date="2024-01-02",
            willAmend=True
        )
        subCommit2 = AmendCommitInfo(
            repoDir="submodule2",
            sha1="ghi789",
            subject="Different commit",  # Different subject
            body="Sub body 2",
            author="Author",
            date="2024-01-03",
            willAmend=True
        )

        self.window._amendDetectionResults = [mainCommit, subCommit1, subCommit2]
        self.window._stagedModel = Mock()
        self.window._stagedModel.rowCount.return_value = 0  # No staged files

        with patch.object(ApplicationBase.instance(), "postEvent"):
            # Execute finished handler
            self.window._onAmendDetectFinished()

            # Verify only commits with matching subject are in model
            commits = self.window._amendCommitsModel.getAllCommits()
            self.assertEqual(len(commits), 2)
            self.assertEqual(commits[0].subject, "Matching commit")
            self.assertEqual(commits[1].subject, "Matching commit")

            self.assertTrue(self.window._amendCommitsModel._allowUncheck)

    def test_onAmendDetectFinished_noCommits(self):
        """Test finished handler with no detected commits"""
        self.window._amendDetectionResults = []
        self.window._stagedModel = Mock()
        self.window._stagedModel.rowCount.return_value = 0

        with patch.object(ApplicationBase.instance(), "postEvent") as mockPost:
            # Execute finished handler
            self.window._onAmendDetectFinished()

            # Verify no template event was posted
            mockPost.assert_not_called()

            # Verify model was cleared
            commits = self.window._amendCommitsModel.getAllCommits()
            self.assertEqual(len(commits), 0)

    def test_onAmendDetectFinished_onlyMineNewestBeatsMainRepo(self):
        """When filtering by author, the newest own commit anchors the amend"""
        mainCommit = AmendCommitInfo(
            repoDir=None, sha1="main", subject="Yesterday",
            body="Main body", author="foo", email="foo@bar.com",
            date="2024-01-01", timestamp=1000)
        subCommit = AmendCommitInfo(
            repoDir="submodule", sha1="sub", subject="Today",
            body="Sub body", author="foo", email="foo@bar.com",
            date="2024-01-02", timestamp=2000)

        self.window._amendDetectOnlyMine = True
        self.window._amendDetectionResults = [mainCommit, subCommit]
        self.window._stagedModel = Mock()
        self.window._stagedModel.rowCount.return_value = 0

        with patch.object(ApplicationBase.instance(), "postEvent") as mockPost:
            self.window._onAmendDetectFinished()

        commits = self.window._amendCommitsModel.getAllCommits()
        self.assertEqual([c.sha1 for c in commits], ["sub"])

        templateEvent = mockPost.call_args[0][1]
        self.assertEqual(templateEvent.template, "Sub body")

    def test_onAmendDetectFinished_withoutOnlyMinePrefersMainRepo(self):
        """Without the filter the main repository still anchors the amend"""
        mainCommit = AmendCommitInfo(
            repoDir=None, sha1="main", subject="Yesterday",
            body="Main body", author="foo", email="foo@bar.com",
            date="2024-01-01", timestamp=1000)
        subCommit = AmendCommitInfo(
            repoDir="submodule", sha1="sub", subject="Today",
            body="Sub body", author="foo", email="foo@bar.com",
            date="2024-01-02", timestamp=2000)

        self.window._amendDetectOnlyMine = False
        self.window._amendDetectionResults = [mainCommit, subCommit]
        self.window._stagedModel = Mock()
        self.window._stagedModel.rowCount.return_value = 0

        with patch.object(ApplicationBase.instance(), "postEvent") as mockPost:
            self.window._onAmendDetectFinished()

        commits = self.window._amendCommitsModel.getAllCommits()
        self.assertEqual([c.sha1 for c in commits], ["main"])

        templateEvent = mockPost.call_args[0][1]
        self.assertEqual(templateEvent.template, "Main body")

    def test_amendCommitDetectedEvent_eventPosting(self):
        """Test that AmendCommitDetectedEvent can be posted and received"""
        commitInfo = AmendCommitInfo(
            repoDir=None,
            sha1="abc123",
            subject="Test commit",
            body="Test body",
            author="Test Author",
            date="2024-01-01",
            willAmend=True
        )

        # Clear results
        self.window._amendDetectionResults.clear()

        # Post event
        event = AmendCommitDetectedEvent(commitInfo)
        ApplicationBase.instance().postEvent(self.window, event)

        # Process events
        self.processEvents()

        # Verify event was handled (results should be accumulated)
        self.assertEqual(len(self.window._amendDetectionResults), 1)
        self.assertEqual(self.window._amendDetectionResults[0].sha1, "abc123")

    def test_onlyMyCommitsCheckboxDefaultsChecked(self):
        """The only-my-commits filter is enabled by default"""
        self.assertTrue(self.window.ui.cbOnlyMyCommits.isChecked())

    def test_doDetectAmendCommits_onlyMineIncludesOwnCommit(self):
        """A HEAD commit authored by the current user is detected"""
        submodule = "."
        mockThread = Mock()
        mockThread.isInterruptionRequested.return_value = False
        cancelEvent = CancelEvent(mockThread)

        mockSummary = {
            "sha1": "abc123",
            "subject": "My commit",
            "body": "My body",
            "author": "foo",
            "email": "foo@bar.com",
            "date": "2024-01-01 12:00:00"
        }

        with patch.object(Git, "commitSummary", return_value=mockSummary):
            with patch.object(ApplicationBase.instance(), "postEvent") as mockPost:
                self.window._doDetectAmendCommits(
                    submodule, (True, "foo", "foo@bar.com"), cancelEvent)

                mockPost.assert_called_once()
                args = mockPost.call_args[0]
                self.assertIsInstance(args[1], AmendCommitDetectedEvent)
                self.assertEqual(args[1].commitInfo.sha1, "abc123")

    def test_doDetectAmendCommits_onlyMineSkipsOtherCommit(self):
        """A HEAD commit authored by someone else is not detected"""
        submodule = "."
        mockThread = Mock()
        mockThread.isInterruptionRequested.return_value = False
        cancelEvent = CancelEvent(mockThread)

        mockSummary = {
            "sha1": "abc123",
            "subject": "Other commit",
            "body": "Other body",
            "author": "someone",
            "email": "someone@example.com",
            "date": "2024-01-01 12:00:00"
        }

        with patch.object(Git, "commitSummary", return_value=mockSummary):
            with patch.object(ApplicationBase.instance(), "postEvent") as mockPost:
                self.window._doDetectAmendCommits(
                    submodule, (True, "foo", "foo@bar.com"), cancelEvent)

                mockPost.assert_not_called()

    def test_doDetectAmendCommits_withoutOnlyMineKeepsOtherCommit(self):
        """Without the filter, another author's HEAD commit is detected"""
        submodule = "."
        mockThread = Mock()
        mockThread.isInterruptionRequested.return_value = False
        cancelEvent = CancelEvent(mockThread)

        mockSummary = {
            "sha1": "abc123",
            "subject": "Other commit",
            "body": "Other body",
            "author": "someone",
            "email": "someone@example.com",
            "date": "2024-01-01 12:00:00"
        }

        with patch.object(Git, "commitSummary", return_value=mockSummary):
            with patch.object(ApplicationBase.instance(), "postEvent") as mockPost:
                self.window._doDetectAmendCommits(
                    submodule, (False, None, None), cancelEvent)

                mockPost.assert_called_once()

    def test_detectAmendCommits_passesOnlyMineFlag(self):
        """Detection passes the only-my-commits state to the worker"""
        self.window.ui.cbOnlyMyCommits.setChecked(True)
        with patch.object(self.window, "_collectModelFiles", return_value={}):
            with patch.object(self.window._amendDetectExecutor, "submit") as mockSubmit:
                self.window._detectAmendCommits()

        self.assertTrue(mockSubmit.called)
        submodules = mockSubmit.call_args[0][0]
        self.assertIsInstance(submodules, dict)
        self.assertTrue(all(data[0] for data in submodules.values()))
        self.assertTrue(all(data[1] == "foo" for data in submodules.values()))
        self.assertTrue(all(data[2] == "foo@bar.com"
                            for data in submodules.values()))

    def test_detectAmendCommits_passesDisabledOnlyMineFlag(self):
        """Detection passes False when the only-my-commits filter is unchecked"""
        self.window.ui.cbOnlyMyCommits.setChecked(False)
        with patch.object(self.window, "_collectModelFiles", return_value={}):
            with patch.object(self.window._amendDetectExecutor, "submit") as mockSubmit:
                self.window._detectAmendCommits()

        self.assertTrue(mockSubmit.called)
        submodules = mockSubmit.call_args[0][0]
        self.assertIsInstance(submodules, dict)
        self.assertFalse(any(data[0] for data in submodules.values()))
        self.assertTrue(all(data[1:] == (None, None)
                            for data in submodules.values()))

    def test_detectAmendCommits_withStagedFiles_ignoresOnlyMineFilter(self):
        """Staged repositories define the targets, so the author filter is off"""
        stagedFile = "staged-only-mine.txt"
        with open(os.path.join(self.gitDir.name, stagedFile), "w") as f:
            f.write("staged")

        Git.addFiles(repoDir=self.gitDir.name, files=[stagedFile])
        QTest.mouseClick(self.window.ui.tbRefresh, Qt.LeftButton)
        self.waitForLoaded()
        self.wait(5000, lambda: self.window._stagedModel.rowCount() == 0)
        self.assertGreater(self.window._stagedModel.rowCount(), 0)

        self.window.ui.cbOnlyMyCommits.setChecked(True)
        with patch.object(self.window._amendDetectExecutor, "submit") as mockSubmit:
            self.window._detectAmendCommits()

        self.assertTrue(mockSubmit.called)
        submodules = mockSubmit.call_args[0][0]
        self.assertIsInstance(submodules, dict)
        self.assertFalse(any(data[0] for data in submodules.values()))
        self.assertTrue(all(data[1:] == (None, None)
                            for data in submodules.values()))

    def test_detectAmendCommits_fallsBackToMainRepo(self):
        """An empty submodule list still detects the main repository"""
        self.window.ui.cbOnlyMyCommits.setChecked(True)
        app = ApplicationBase.instance()
        with patch.object(self.window, "_collectModelFiles", return_value={}):
            with patch.object(app, "_submodules", []):
                with patch.object(self.window._amendDetectExecutor, "submit") as mockSubmit:
                    self.window._detectAmendCommits()

        self.assertTrue(mockSubmit.called)
        submodules = mockSubmit.call_args[0][0]
        self.assertEqual(list(submodules.keys()), [None])
        self.assertTrue(submodules[None][0])

    def test_isMineCommit_usesUserIdentity(self):
        """Authorship is compared against the current user's identity"""
        ownCommit = AmendCommitInfo(
            repoDir="subRepo", sha1="abc123", subject="Mine",
            author="bar", email="bar@bar.com", date="2024-01-01")
        otherCommit = AmendCommitInfo(
            repoDir="subRepo", sha1="def456", subject="Other",
            author="foo", email="foo@bar.com", date="2024-01-01")

        self.assertTrue(self.window._isMineCommit(
            ownCommit, "bar", "bar@bar.com"))
        self.assertFalse(self.window._isMineCommit(
            otherCommit, "bar", "bar@bar.com"))

    def test_isMineCommit_withoutIdentityKeepsCommit(self):
        """Without a configured identity there is nothing to filter"""
        commit = AmendCommitInfo(
            repoDir="subRepo", sha1="abc123", subject="Other",
            author="foo", email="foo@bar.com", date="2024-01-01")

        self.assertTrue(self.window._isMineCommit(commit, "", ""))

    def test_onCommitClicked_onlyMineWithoutCommitsDoesNotAmendMain(self):
        """No fallback to the main repo's foreign HEAD when filtering"""
        self.window.ui.cbAmend.setChecked(True)
        self.window.ui.cbOnlyMyCommits.setChecked(True)
        self.window._amendUpdateTimer.stop()
        self.window.ui.teMessage.setPlainText("Updated message")
        self.window._amendCommitsModel.clear()

        self.window._stagedModel = Mock()
        self.window._stagedModel.rowCount.return_value = 0

        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            with patch.object(QMessageBox, "information") as mockInfo:
                with patch.object(self.window._commitExecutor, "submit") as mockSubmit:
                    self.window._onCommitClicked()

        mockInfo.assert_called_once()
        mockSubmit.assert_not_called()

    def test_onlyMyCommitsVisibleWithoutStagedFiles(self):
        """The author filter is shown when no staged files define the targets"""
        self.assertEqual(self.window._stagedModel.rowCount(), 0)
        self.assertFalse(self.window.ui.cbOnlyMyCommits.isHidden())

    def test_onlyMyCommitsHiddenWithStagedFiles(self):
        """The author filter is hidden while staged files define the targets"""
        stagedFile = "staged-visibility.txt"
        with open(os.path.join(self.gitDir.name, stagedFile), "w") as f:
            f.write("staged")

        Git.addFiles(repoDir=self.gitDir.name, files=[stagedFile])
        QTest.mouseClick(self.window.ui.tbRefresh, Qt.LeftButton)
        self.waitForLoaded()
        self.wait(5000, lambda: self.window._stagedModel.rowCount() == 0)

        self.assertGreater(self.window._stagedModel.rowCount(), 0)
        self.assertTrue(self.window.ui.cbOnlyMyCommits.isHidden())

    def test_normalizeRepoDirDisplay(self):
        """Test repo dir display normalization"""
        # "." should normalize to None
        self.assertIsNone(self.window._normalizeRepoDirDisplay("."))

        # Empty/None should normalize to None
        self.assertIsNone(self.window._normalizeRepoDirDisplay(""))
        self.assertIsNone(self.window._normalizeRepoDirDisplay(None))

        # Submodule paths should remain unchanged
        self.assertEqual(self.window._normalizeRepoDirDisplay("submodule1"), "submodule1")
        self.assertEqual(self.window._normalizeRepoDirDisplay("path/to/submodule"), "path/to/submodule")
