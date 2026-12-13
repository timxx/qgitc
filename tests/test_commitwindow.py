# -*- coding: utf-8 -*-
import os
from unittest import mock
from unittest.mock import MagicMock, patch

from PySide6.QtCore import QItemSelectionModel, Qt, QThread
from PySide6.QtGui import QColor, QImage
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QDialog, QMessageBox

from qgitc.aichatwindow import AiChatWidget
from qgitc.cancelevent import CancelEvent
from qgitc.commitwindow import FileStatus
from qgitc.events import CodeReviewEvent, LocalChangesCommittedEvent
from qgitc.gitutils import Git
from qgitc.imagediff import ImageDiffLine
from qgitc.llm import AiModelBase
from qgitc.patchviewer import InfoTextLine
from qgitc.windowtype import WindowType
from tests.base import TemporaryDirectory, TestBase, createRepo
from tests.mockgithubcopilot import MockGithubCopilot, MockGithubCopilotStep


def gitPath(path: str) -> str:
    """Normalize a path the way git reports it, always with '/'."""
    return path.replace(os.sep, "/")


class TestCommitWindow(TestBase):
    def setUp(self):
        super().setUp()
        self.window = self.app.getWindow(WindowType.CommitWindow)
        self.window.show()
        self.processEvents()

    def tearDown(self):
        self.window.close()
        self.processEvents()
        super().tearDown()

    def createSubRepo(self):
        return True

    def waitForLoaded(self):
        # Ensure submodule search is complete so the cache is populated
        # before refresh, otherwise files get repoDir=None instead of "."
        if self.app._findSubmoduleThread and self.app._findSubmoduleThread.isRunning():
            spySubmodules = QSignalSpy(self.app.submoduleSearchCompleted)
            self.wait(5000, lambda: spySubmodules.count() == 0)

        self.wait(10000, self.window._statusFetcher.isRunning)
        self.wait(10000, self.window._infoFetcher.isRunning)
        self.wait(10000, self.window._submoduleExecutor.isRunning)
        self.wait(50)
        # A fetch started by a queued submodule-available signal can still
        # turn tbRefresh off after the checks above. Wait for the button to
        # be enabled again instead of relying on a fixed sleep, whose 50 ms
        # only matched a local `git status` round trip and let the files
        # model stay empty on slower CI runners.
        self.wait(10000, lambda: not self.window.ui.tbRefresh.isEnabled())

    def testRepoChanged(self):
        self.waitForLoaded()

        with TemporaryDirectory() as dir:
            createRepo(dir)

            with patch("qgitc.commitwindow.CommitWindow._onRepoDirChanged") as mock:
                self.app.updateRepoDir(dir)
                self.processEvents()
                mock.assert_called_once()

    def testNoChanges(self):
        self.waitForLoaded()

        self.assertEqual(self.window._filesModel.rowCount(), 0)
        self.assertEqual(self.window._stagedModel.rowCount(), 0)

        self.window.cancel(True)
        self.processEvents()

    def testChanges(self):
        self.waitForLoaded()

        with open(os.path.join(self.gitDir.name, "test.txt"), "w+") as f:
            f.write("test")

        subRepoFile = os.path.join("subRepo", "test.py")
        with open(os.path.join(self.gitDir.name, subRepoFile), "a+") as f:
            f.write("# new line\n")

        QTest.mouseClick(self.window.ui.tbRefresh, Qt.LeftButton)
        self.waitForLoaded()

        lvFiles = self.window.ui.lvFiles
        filesModel = lvFiles.model()
        self.assertEqual(filesModel.rowCount(), 2)
        self.assertEqual(self.window._stagedModel.rowCount(), 0)

        changes = {
            filesModel.data(filesModel.index(0, 0)),
            filesModel.data(filesModel.index(1, 0)),
        }
        self.assertSetEqual(changes, {"test.txt", gitPath(subRepoFile)})

        self.processEvents()
        rc = lvFiles.visualRect(filesModel.index(0, 0))
        self.assertFalse(rc.isEmpty())

        QTest.mouseClick(lvFiles.viewport(), Qt.LeftButton, pos=rc.center())
        self.processEvents()

        indexes = lvFiles.selectedIndexes()
        self.assertEqual(len(indexes), 1)
        self.assertEqual(indexes[0].row(), 0)
        oldFile = filesModel.data(indexes[0])

        spyFinished = QSignalSpy(self.window._submoduleExecutor.finished)
        QTest.mouseClick(self.window.ui.tbStage, Qt.LeftButton)
        self.wait(10000, lambda: spyFinished.count() == 0)

        stagedModel = self.window.ui.lvStaged.model()
        self.assertEqual(stagedModel.rowCount(), 1)
        self.assertEqual(oldFile, stagedModel.data(stagedModel.index(0, 0)))
        self.assertEqual(filesModel.rowCount(), 1)

        spyFinished = QSignalSpy(self.window._submoduleExecutor.finished)
        QTest.mouseClick(self.window.ui.tbStageAll, Qt.LeftButton)
        self.processEvents()
        self.wait(10000, lambda: spyFinished.count() == 0)

        self.assertEqual(stagedModel.rowCount(), 2)
        self.assertEqual(filesModel.rowCount(), 0)

        lvStaged = self.window.ui.lvStaged
        rc = lvStaged.visualRect(stagedModel.index(1, 0))
        self.assertFalse(rc.isEmpty())

        QTest.mouseClick(lvStaged.viewport(), Qt.LeftButton, pos=rc.center())
        self.processEvents()

        spyFinished = QSignalSpy(self.window._submoduleExecutor.finished)
        oldFile = stagedModel.data(stagedModel.index(1, 0))
        QTest.mouseClick(self.window.ui.tbUnstage, Qt.LeftButton)
        self.wait(10000, lambda: spyFinished.count() == 0)

        self.assertEqual(stagedModel.rowCount(), 1)
        self.assertEqual(filesModel.rowCount(), 1)
        self.assertEqual(oldFile, filesModel.data(filesModel.index(0, 0)))

        spyFinished = QSignalSpy(self.window._submoduleExecutor.finished)
        QTest.mouseClick(self.window.ui.tbUnstageAll, Qt.LeftButton)
        self.wait(10000, lambda: spyFinished.count() == 0)

        self.assertEqual(stagedModel.rowCount(), 0)
        self.assertEqual(filesModel.rowCount(), 2)

        self.window.cancel(True)
        self.processEvents()

    def testOptions(self):
        self.waitForLoaded()

        # Patch exec at class level before dialog is instantiated
        with patch.object(QDialog, 'exec', return_value=QDialog.Rejected) as mock_exec:
            QTest.mouseClick(self.window.ui.tbOptions, Qt.LeftButton)
            self.processEvents()
            mock_exec.assert_called_once()

    def testAiMessage(self):
        self.waitForLoaded()

        # no local changes by default
        self.assertFalse(self.window.ui.btnGenMessage.isEnabled())
        self.assertTrue(self.window.ui.btnCancelGen.isHidden())

        with open(os.path.join(self.gitDir.name, "test.py"), "a+") as f:
            f.write("# new line\n")

        Git.addFiles(repoDir=self.gitDir.name, files=["test.py"])

        QTest.mouseClick(self.window.ui.tbRefresh, Qt.LeftButton)
        self.waitForLoaded()

        self.wait(500)
        self.assertTrue(self.window.ui.btnGenMessage.isEnabled())
        # no message by default
        self.assertTrue(self.window.ui.teMessage.document(
        ).isEmpty() or self.window.ui.btnRefineMsg.isEnabled())

        with MockGithubCopilot(self) as mock:
            spyError = QSignalSpy(self.window._aiMessage.messageAvailable)
            QTest.mouseClick(self.window.ui.btnGenMessage, Qt.LeftButton)
            self.processEvents()
            self.assertTrue(self.window.ui.btnCancelGen.isVisible())
            self.assertFalse(self.window.ui.btnGenMessage.isVisible())
            self.assertFalse(self.window.ui.btnRefineMsg.isEnabled())
            self.assertTrue(self.window.ui.btnRefineMsg.isVisible())

            self.wait(10000, lambda: spyError.count() == 0)
            self.assertEqual(spyError.at(0)[0], "This is a mock response")
            self.assertEqual(
                self.window.ui.teMessage.toPlainText(), "This is a mock response")
            self.assertTrue(self.window.ui.btnRefineMsg.isEnabled())

            mock.assertEverythingOK()

        self.processEvents()

        # clear the token for the next test
        self.app.settings().setGithubCopilotAccessToken("")
        self.app.settings().setGithubCopilotToken("")

        with MockGithubCopilot(self, MockGithubCopilotStep.LoginAccessDenied) as mock:
            spyError = QSignalSpy(self.window._aiMessage.errorOccurred)

            # mock QMessageBox.critical
            with patch("PySide6.QtWidgets.QMessageBox.critical") as mock_critical:
                QTest.mouseClick(self.window.ui.btnRefineMsg, Qt.LeftButton)
                self.wait(10000, lambda: spyError.count() == 0)
                mock_critical.assert_called_once()
            mock.assertEverythingOK()

        self.wait(50)
        self.window.cancel(True)

    def testCommit(self):
        self.waitForLoaded()

        # no files staged by default
        self.assertEqual(self.window._stagedModel.rowCount(), 0)
        self.assertFalse(self.window.ui.btnCommit.isEnabled())
        self.assertFalse(self.window.ui.cbAmend.isChecked())

        QTest.mouseClick(self.window.ui.cbAmend, Qt.LeftButton)
        self.processEvents()
        self.assertTrue(self.window.ui.btnCommit.isEnabled())
        self.assertTrue(self.window.ui.cbAmend.isChecked())

        QTest.mouseClick(self.window.ui.cbAmend, Qt.LeftButton)
        self.assertFalse(self.window.ui.cbAmend.isChecked())

        with open(os.path.join(self.gitDir.name, "test.txt"), "w+") as f:
            f.write("test")

        subRepoFile = os.path.join("subRepo", "test.py")
        with open(os.path.join(self.gitDir.name, subRepoFile), "a+") as f:
            f.write("# new line\n")

        branch = self.window._branchLabel.text()
        self.assertTrue(len(branch) > 0)

        QTest.mouseClick(self.window.ui.tbRefresh, Qt.LeftButton)
        self.waitForLoaded()

        self.assertEqual(branch, self.window._branchLabel.text())

        spyFinished = QSignalSpy(self.window._submoduleExecutor.finished)
        QTest.mouseClick(self.window.ui.tbStageAll, Qt.LeftButton)
        self.wait(10000, lambda: spyFinished.count() == 0)

        self.assertEqual(self.window._stagedModel.rowCount(), 2)
        self.assertTrue(self.window.ui.btnCommit.isEnabled())

        self.window.ui.teMessage.clear()
        # no message by default
        with patch("PySide6.QtWidgets.QMessageBox.critical") as mock_critical:
            QTest.mouseClick(self.window.ui.btnCommit, Qt.LeftButton)
            self.processEvents()
            mock_critical.assert_called_once()

        self.window.ui.teMessage.insertPlainText("# comment line\ntest commit")

        with patch("PySide6.QtWidgets.QMessageBox.critical") as mock_critical:
            spyFinished = QSignalSpy(self.window._commitExecutor.finished)
            spyReload = QSignalSpy(self.window._statusFetcher.finished)
            QTest.mouseClick(self.window.ui.btnCommit, Qt.LeftButton)
            self.wait(10000, lambda: spyFinished.count() == 0)
            self.wait(10000, lambda: spyReload.count() == 0)
            mock_critical.assert_not_called()
            self.assertEqual(
                self.window.ui.stackedWidget.currentWidget(), self.window.ui.pageProgress)
            self.assertEqual(self.window._stagedModel.rowCount(), 0)

            result = self.window.ui.teOutput.toPlainText()
            self.assertIn("create mode 100644 test.txt", result)
            self.assertIn("test commit", result)
            self.assertIn("1 file changed, 1 insertion", result)

            self.assertEqual(branch, self.window._branchLabel.text())

    def testCancelRunningCommit(self):
        self.waitForLoaded()
        # Simulate commit executor running
        self.window._commitExecutor.isRunning = lambda: True
        with patch.object(self.window._commitExecutor, "cancel") as mock_cancel, \
                patch.object(self.window, "_updateCommitStatus") as mock_update_status, \
                patch.object(self.window.ui.lbStatus, "setText") as mock_set_text:
            self.window._onCommitActionClicked()
            mock_cancel.assert_called_once()
            mock_update_status.assert_called_once_with(False)
            mock_set_text.assert_called_once_with(
                self.window.tr("Commit aborted"))

    def testCancelCommitNotRun(self):
        self.waitForLoaded()
        # Simulate commit executor not running
        self.window._commitExecutor.isRunning = lambda: False
        with patch.object(self.window.ui.stackedWidget, "setCurrentWidget") as mock_set_widget:
            self.window._onCommitActionClicked()
            mock_set_widget.assert_called_once_with(self.window.ui.pageMessage)

    def testCommitFinishedClearsAmend(self):
        self.waitForLoaded()

        self.window.ui.cbAmend.setChecked(True)
        self.assertTrue(self.window.ui.cbAmend.isChecked())

        with patch.object(self.window, "reloadLocalChanges") as mock_reload, \
                patch.object(self.window, "_updateCommitStatus") as mock_update_status, \
                patch.object(self.app, "postEvent") as mock_post_event:
            self.window._onCommitFinished()

            self.assertFalse(self.window.ui.cbAmend.isChecked())
            mock_reload.assert_called_once()
            mock_update_status.assert_called_once_with(False)
            self.assertEqual(mock_post_event.call_count, 1)
            posted_event = mock_post_event.call_args[0][1]
            self.assertIsInstance(posted_event, LocalChangesCommittedEvent)

    def testCodeReview(self):
        self.waitForLoaded()

        with open(os.path.join(self.gitDir.name, "test.py"), "w+") as f:
            f.write("# dummy change\n")

        error = Git.addFiles(repoDir=self.gitDir.name, files=["test.py"])
        self.assertIsNone(error)

        QTest.mouseClick(self.window.ui.tbRefresh, Qt.LeftButton)
        self.waitForLoaded()

        QTest.mouseClick(self.window.ui.tbStageAll, Qt.LeftButton)
        self.waitForLoaded()

        self.assertTrue(self.window.ui.btnCodeReview.isEnabled())

        chat = self.window._aiChat.chatWidget()
        with patch.object(self.app, 'trackFeatureUsage') as mock_track, \
                patch.object(self.app, 'postEvent') as mock_post_event, \
                patch.object(chat, 'isBusyForCodeReview', return_value=False), \
                patch.object(chat, 'codeReviewForStagedFiles') as mock_dock_review:

            QTest.mouseClick(self.window.ui.btnCodeReview, Qt.LeftButton)
            self.processEvents()

            mock_track.assert_called_once_with("commit.ai_cr")
            mock_post_event.assert_not_called()
            mock_dock_review.assert_called_once()

            submodule_files = mock_dock_review.call_args[0][0]
            self.assertIsInstance(submodule_files, dict)
            self.assertIn(".", submodule_files)
            self.assertIn("test.py", submodule_files["."])

    def testCodeReviewBusyFallbackToStandalone(self):
        self.waitForLoaded()

        with open(os.path.join(self.gitDir.name, "test.py"), "w+") as f:
            f.write("# dummy change\n")

        error = Git.addFiles(repoDir=self.gitDir.name, files=["test.py"])
        self.assertIsNone(error)

        QTest.mouseClick(self.window.ui.tbRefresh, Qt.LeftButton)
        self.waitForLoaded()

        QTest.mouseClick(self.window.ui.tbStageAll, Qt.LeftButton)
        self.waitForLoaded()

        self.assertTrue(self.window.ui.btnCodeReview.isEnabled())

        chat = self.window._aiChat.chatWidget()
        mock_msgbox = MagicMock()
        btn_standalone = object()
        btn_abort = object()
        mock_msgbox.addButton.side_effect = [btn_standalone, btn_abort]
        mock_msgbox.clickedButton.return_value = btn_standalone

        with patch.object(self.app, 'trackFeatureUsage') as mock_track, \
                patch.object(self.app, 'postEvent') as mock_post_event, \
                patch.object(chat, 'isBusyForCodeReview', return_value=True), \
                patch.object(chat, 'codeReviewForStagedFiles') as mock_dock_review, \
                patch('qgitc.commitwindow.QMessageBox') as mock_msgbox_class:

            mock_msgbox_class.return_value = mock_msgbox
            mock_msgbox_class.Warning = QMessageBox.Warning
            mock_msgbox_class.YesRole = QMessageBox.YesRole
            mock_msgbox_class.NoRole = QMessageBox.NoRole

            QTest.mouseClick(self.window.ui.btnCodeReview, Qt.LeftButton)
            self.processEvents()

            mock_track.assert_called_once_with("commit.ai_cr")
            mock_dock_review.assert_not_called()
            self.assertEqual(mock_post_event.call_count, 1)
            posted_event = mock_post_event.call_args[0][1]
            self.assertIsInstance(posted_event, CodeReviewEvent)
            self.assertIsInstance(posted_event.submodules, dict)
            self.assertIn(".", posted_event.submodules)
            self.assertIn("test.py", posted_event.submodules["."])

        # Test AI window creation and model setup with mock models
        mock_model = mock.MagicMock(spec=AiModelBase)
        mock_model.name = "Test AI Model"
        mock_model.history = []
        mock_model.queryAsync = mock.MagicMock()
        mock_model.isLocal.return_value = False
        mock_model.modelId = "test-model"

        # Mock lazy model creation to return our mock model
        with patch('qgitc.llmprovider.AiModelProvider.createSpecificModel', return_value=mock_model), \
                patch('qgitc.aichatwindow.AiChatWindow.codeReviewForStagedFiles') as mock_code_review:

            chatWindow = self.app.getWindow(WindowType.AiAssistant, False)
            self.assertIsNone(chatWindow)

            # Create CodeReviewEvent and simulate event processing
            test_event = CodeReviewEvent({".": ["test.py"]})

            # Process the event (this will create AI window and call codeReviewForStagedFiles)
            processed = self.app.event(test_event)
            self.assertTrue(processed)

            # Verify that codeReviewForStagedFiles was called
            mock_code_review.assert_called_once()
            called_args = mock_code_review.call_args[0][0]

            # Verify the staged files were passed correctly
            self.assertIsInstance(called_args, dict)
            self.assertIn(".", called_args)
            self.assertIn("test.py", called_args["."])

        with patch('qgitc.llmprovider.AiModelProvider.createSpecificModel', return_value=mock_model):

            chatWindow = self.app.getWindow(WindowType.AiAssistant, False)
            self.assertIsNotNone(chatWindow)

            chatWidget: AiChatWidget = chatWindow.centralWidget()
            # Prevent agent loop from starting - mock model can't handle
            # queryAsync properly, causing the thread to hang on close
            with patch.object(chatWidget, '_doRequest'):
                chatWindow.codeReviewForStagedFiles(test_event.submodules)
                spyFinished = QSignalSpy(chatWidget._codeReviewExecutor.finished)

                spyInitialized = QSignalSpy(chatWidget.initialized)
                self.assertFalse(chatWidget._isInitialized)

                self.wait(5000, lambda: spyInitialized.count()
                          == 0 or spyFinished.count() == 0)
                self.processEvents()

                self.assertEqual(spyInitialized.count(), 1)
                self.assertEqual(spyFinished.count(), 1)
                self.assertTrue(chatWidget._isInitialized)

                model = chatWidget.currentChatModel()
                self.assertIsNotNone(model)
                self.assertEqual(model.modelId, "test-model")

            chatWindow.close()

    def testDeleteSingleFile(self):
        self.waitForLoaded()

        # Create a test file
        testFile = os.path.join(self.gitDir.name, "delete_test.txt")
        with open(testFile, "w+") as f:
            f.write("test content")

        # Refresh to show the file
        QTest.mouseClick(self.window.ui.tbRefresh, Qt.LeftButton)
        self.waitForLoaded()

        lvFiles = self.window.ui.lvFiles
        filesModel = lvFiles.model()
        self.assertGreater(filesModel.rowCount(), 0)

        # Find and select the test file
        for row in range(filesModel.rowCount()):
            index = filesModel.index(row, 0)
            fileName = filesModel.data(index)
            if fileName == "delete_test.txt":
                lvFiles.setCurrentIndex(index)
                break

        # This is the default value
        self.assertTrue(self.app.settings().confirmDeleteFiles())

        # Mock the confirmation dialog and executor submission
        mock_msgbox = MagicMock()
        mock_msgbox.exec.return_value = QMessageBox.Yes
        mock_checkbox = MagicMock()
        mock_checkbox.isChecked.return_value = False
        mock_msgbox.checkBox.return_value = mock_checkbox

        with patch("qgitc.commitwindow.QMessageBox", return_value=mock_msgbox) as mock_msgbox_class, \
                patch("qgitc.commitwindow.QCheckBox", return_value=mock_checkbox), \
                patch.object(self.window._submoduleExecutor, 'submit') as mock_submit:
            mock_msgbox_class.Yes = QMessageBox.Yes
            mock_msgbox_class.No = QMessageBox.No

            self.window._acDeleteFiles.setData(lvFiles)
            self.window._onDeleteFiles()
            self.processEvents()

            # Verify confirmation dialog was shown
            mock_msgbox_class.assert_called_once()
            mock_msgbox.exec.assert_called_once()

            # Verify submit was called with the delete function
            mock_submit.assert_called_once()
            args = mock_submit.call_args[0]
            self.assertIn(".", args[0])  # Root submodule
            self.assertIn("delete_test.txt", args[0]["."])
            self.assertEqual(args[1], self.window._doDeleteFiles)

    def testDeleteMultipleFiles(self):
        self.waitForLoaded()

        # Create multiple test files
        testFiles = ["delete1.txt", "delete2.txt", "delete3.txt"]
        for fileName in testFiles:
            filePath = os.path.join(self.gitDir.name, fileName)
            with open(filePath, "w+") as f:
                f.write("test content")

        # Refresh to show the files
        QTest.mouseClick(self.window.ui.tbRefresh, Qt.LeftButton)
        self.waitForLoaded()

        lvFiles = self.window.ui.lvFiles
        filesModel = lvFiles.model()
        self.assertGreater(filesModel.rowCount(), 0)

        # Select all test files
        lvFiles.clearSelection()
        selectionModel = lvFiles.selectionModel()
        for row in range(filesModel.rowCount()):
            index = filesModel.index(row, 0)
            fileName = filesModel.data(index)
            if fileName in testFiles:
                selectionModel.select(index, QItemSelectionModel.Select)

        selectedIndexes = lvFiles.selectedIndexes()
        self.assertEqual(len(selectedIndexes), 3)

        self.assertTrue(self.app.settings().confirmDeleteFiles())

        # Mock the confirmation dialog and executor submission
        mock_msgbox = MagicMock()
        mock_msgbox.exec.return_value = QMessageBox.Yes
        mock_checkbox = MagicMock()
        mock_checkbox.isChecked.return_value = False
        mock_msgbox.checkBox.return_value = mock_checkbox

        with patch("qgitc.commitwindow.QMessageBox", return_value=mock_msgbox) as mock_msgbox_class, \
                patch("qgitc.commitwindow.QCheckBox", return_value=mock_checkbox), \
                patch.object(self.window._submoduleExecutor, 'submit') as mock_submit:
            mock_msgbox_class.Yes = QMessageBox.Yes
            mock_msgbox_class.No = QMessageBox.No

            self.window._acDeleteFiles.setData(lvFiles)
            self.window._onDeleteFiles()
            self.processEvents()

            # Verify confirmation dialog was shown
            mock_msgbox_class.assert_called_once()
            mock_msgbox.exec.assert_called_once()

            # Verify submit was called
            mock_submit.assert_called_once()

    def testDeleteMultipleFilesCancel(self):
        self.waitForLoaded()

        # Create multiple test files
        testFiles = ["delete_cancel1.txt", "delete_cancel2.txt"]
        for fileName in testFiles:
            filePath = os.path.join(self.gitDir.name, fileName)
            with open(filePath, "w+") as f:
                f.write("test content")

        # Refresh to show the files
        QTest.mouseClick(self.window.ui.tbRefresh, Qt.LeftButton)
        self.waitForLoaded()

        lvFiles = self.window.ui.lvFiles
        filesModel = lvFiles.model()

        # Select all test files
        lvFiles.clearSelection()
        selectionModel = lvFiles.selectionModel()
        for row in range(filesModel.rowCount()):
            index = filesModel.index(row, 0)
            fileName = filesModel.data(index)
            if fileName in testFiles:
                selectionModel.select(index, QItemSelectionModel.Select)

        # Mock the confirmation dialog to simulate user canceling
        mock_msgbox = MagicMock()
        mock_msgbox.exec.return_value = QMessageBox.No
        mock_checkbox = MagicMock()
        mock_checkbox.isChecked.return_value = False
        mock_msgbox.checkBox.return_value = mock_checkbox

        with patch("qgitc.commitwindow.QMessageBox", return_value=mock_msgbox) as mock_msgbox_class, \
                patch("qgitc.commitwindow.QCheckBox", return_value=mock_checkbox), \
                patch.object(self.window._submoduleExecutor, 'submit') as mock_submit:
            mock_msgbox_class.Yes = QMessageBox.Yes
            mock_msgbox_class.No = QMessageBox.No

            self.window._acDeleteFiles.setData(lvFiles)
            self.window._onDeleteFiles()
            self.processEvents()

            # Verify confirmation dialog was shown
            mock_msgbox_class.assert_called_once()
            mock_msgbox.exec.assert_called_once()

            # Verify submit was NOT called (user canceled)
            mock_submit.assert_not_called()

    def testDoDeleteFiles(self):
        """Test the actual file deletion worker function"""
        self.waitForLoaded()

        # Create test files
        testFiles = ["worker_delete1.txt", "worker_delete2.txt"]
        fullPaths = []
        for fileName in testFiles:
            filePath = os.path.join(self.gitDir.name, fileName)
            with open(filePath, "w+") as f:
                f.write("test content")
            fullPaths.append(filePath)
            self.assertTrue(os.path.exists(filePath))

        # Mock cancel event with a mock thread
        mockThread = mock.MagicMock(spec=QThread)
        mockThread.isInterruptionRequested.return_value = False
        cancelEvent = CancelEvent(mockThread)

        # Call the delete worker function
        self.window._doDeleteFiles(".", testFiles, cancelEvent)
        self.processEvents()

        # Verify files were deleted
        for filePath in fullPaths:
            self.assertFalse(os.path.exists(filePath))

    def testDeleteFileError(self):
        """Test error handling in file deletion"""
        self.waitForLoaded()

        # Try to delete a non-existent file
        mockThread = mock.MagicMock(spec=QThread)
        mockThread.isInterruptionRequested.return_value = False
        cancelEvent = CancelEvent(mockThread)

        # Mock a file that doesn't exist (should not cause error since we check existence)
        nonExistentFile = "this_file_does_not_exist.txt"

        with patch.object(self.window, '_statusFetcher'):
            # Call delete on non-existent file (should handle gracefully)
            self.window._doDeleteFiles(".", [nonExistentFile], cancelEvent)
            self.processEvents()

        # Test with an actual error (mock os.remove to raise exception)
        testFile = "error_test.txt"
        filePath = os.path.join(self.gitDir.name, testFile)
        with open(filePath, "w+") as f:
            f.write("test")

        with patch('os.remove', side_effect=PermissionError("Permission denied")), \
                patch.object(self.window._statusFetcher, 'fetchStatus'), \
                patch("PySide6.QtWidgets.QMessageBox.critical") as mock_critical:

            self.window._doDeleteFiles(".", [testFile], cancelEvent)
            self.processEvents()

            # Give time for event to be processed
            self.wait(100)

            # Verify error message box was shown
            mock_critical.assert_called_once()

            # File should still exist due to error
            self.assertTrue(os.path.exists(filePath))

    def testDeleteContextMenu(self):
        """Test delete action in context menu"""
        self.waitForLoaded()

        # Create a test file
        testFile = os.path.join(self.gitDir.name, "context_menu_test.txt")
        with open(testFile, "w+") as f:
            f.write("test content")

        # Refresh to show the file
        QTest.mouseClick(self.window.ui.tbRefresh, Qt.LeftButton)
        self.waitForLoaded()

        lvFiles = self.window.ui.lvFiles
        filesModel = lvFiles.model()

        # Find and select the test file
        for row in range(filesModel.rowCount()):
            index = filesModel.index(row, 0)
            fileName = filesModel.data(index)
            if fileName == "context_menu_test.txt":
                lvFiles.setCurrentIndex(index)
                break

        # Verify delete action exists and has correct text
        self.assertIsNotNone(self.window._acDeleteFiles)
        self.assertIn("Delete", self.window._acDeleteFiles.text())

    def testCheckoutSingleFile(self):
        """Test checkout action for a single file"""
        self.waitForLoaded()

        # Modify a tracked file in submodule
        subRepoFile = os.path.join("subRepo", "test.py")
        testFile = os.path.join(self.gitDir.name, subRepoFile)
        with open(testFile, "a") as f:
            f.write("# Modified content\n")

        # Refresh to show the modified file
        QTest.mouseClick(self.window.ui.tbRefresh, Qt.LeftButton)
        self.waitForLoaded()

        self.assertTrue(self.app.settings().confirmCheckoutFiles())

        lvFiles = self.window.ui.lvFiles
        filesModel = lvFiles.model()
        self.assertGreater(filesModel.rowCount(), 0)

        # Find and select the test file
        found = False
        for row in range(filesModel.rowCount()):
            index = filesModel.index(row, 0)
            fileName = filesModel.data(index)
            if gitPath(fileName) == gitPath(subRepoFile):
                lvFiles.setCurrentIndex(index)
                found = True
                break

        self.assertTrue(
            found, f"{subRepoFile} should be in the modified files list")

        # Mock the confirmation dialog and executor submission
        mock_msgbox = MagicMock()
        mock_msgbox.exec.return_value = QMessageBox.Yes
        mock_checkbox = MagicMock()
        mock_checkbox.isChecked.return_value = False
        mock_msgbox.checkBox.return_value = mock_checkbox

        with patch("qgitc.commitwindow.QMessageBox", return_value=mock_msgbox) as mock_msgbox_class, \
                patch("qgitc.commitwindow.QCheckBox", return_value=mock_checkbox), \
                patch.object(self.window._submoduleExecutor, 'submit') as mock_submit:
            mock_msgbox_class.Yes = QMessageBox.Yes
            mock_msgbox_class.No = QMessageBox.No

            self.window._acCheckoutFiles.setData(lvFiles)
            self.window._onCheckoutFiles()

            self.processEvents()

            # Verify confirmation dialog was shown
            mock_msgbox_class.assert_called_once()
            mock_msgbox.exec.assert_called_once()

            # Verify submit was called with the checkout function
            mock_submit.assert_called_once()
            args = mock_submit.call_args[0]
            self.assertIn("subRepo", args[0])  # Submodule
            self.assertIn(gitPath(f"subRepo{os.sep}test.py"), args[0]["subRepo"])

        self.waitForLoaded()

    def testCheckoutMultipleFiles(self):
        """Test checkout action for multiple files"""
        self.waitForLoaded()

        # Create and modify multiple tracked files
        testFiles = ["test.py", "README.md"]
        for fileName in testFiles:
            filePath = os.path.join(self.gitDir.name, fileName)
            with open(filePath, "w") as f:
                f.write(f"# Modified {fileName}\n")

        # Refresh to show the modified files
        QTest.mouseClick(self.window.ui.tbRefresh, Qt.LeftButton)
        self.waitForLoaded()

        lvFiles = self.window.ui.lvFiles
        filesModel = lvFiles.model()
        self.assertGreater(filesModel.rowCount(), 0)

        # Select all test files
        lvFiles.clearSelection()
        selectionModel = lvFiles.selectionModel()
        selectedCount = 0
        for row in range(filesModel.rowCount()):
            index = filesModel.index(row, 0)
            fileName = filesModel.data(index)
            if fileName in testFiles:
                selectionModel.select(index, QItemSelectionModel.Select)
                selectedCount += 1

        self.assertEqual(selectedCount, len(testFiles),
                         "All test files should be selected")

        # Mock the confirmation dialog and executor submission
        mock_msgbox = MagicMock()
        mock_msgbox.exec.return_value = QMessageBox.Yes
        mock_checkbox = MagicMock()
        mock_checkbox.isChecked.return_value = False
        mock_msgbox.checkBox.return_value = mock_checkbox

        with patch("qgitc.commitwindow.QMessageBox", return_value=mock_msgbox) as mock_msgbox_class, \
                patch("qgitc.commitwindow.QCheckBox", return_value=mock_checkbox), \
                patch.object(self.window._submoduleExecutor, 'submit') as mock_submit:
            mock_msgbox_class.Yes = QMessageBox.Yes
            mock_msgbox_class.No = QMessageBox.No

            self.window._acCheckoutFiles.setData(lvFiles)
            self.window._onCheckoutFiles()
            self.processEvents()

            # Verify confirmation dialog was shown
            mock_msgbox_class.assert_called_once()
            mock_msgbox.exec.assert_called_once()

            # Verify submit was called
            mock_submit.assert_called_once()
            args = mock_submit.call_args[0]
            self.assertIn(".", args[0])
            # Both files should be in the submission
            self.assertGreaterEqual(len(args[0]["."]), 2)

        self.waitForLoaded()

    def testCheckoutMultipleFilesCancel(self):
        """Test canceling checkout for multiple files"""
        self.waitForLoaded()

        # Create and modify multiple tracked files
        testFiles = ["test.py", "README.md"]
        for fileName in testFiles:
            filePath = os.path.join(self.gitDir.name, fileName)
            with open(filePath, "w") as f:
                f.write(f"# Modified for cancel test: {fileName}\n")

        # Refresh to show the modified files
        QTest.mouseClick(self.window.ui.tbRefresh, Qt.LeftButton)
        self.waitForLoaded()

        lvFiles = self.window.ui.lvFiles
        filesModel = lvFiles.model()

        # Select test files
        lvFiles.clearSelection()
        selectionModel = lvFiles.selectionModel()
        selectedCount = 0
        for row in range(filesModel.rowCount()):
            index = filesModel.index(row, 0)
            fileName = filesModel.data(index)
            if fileName in testFiles:
                if selectedCount == 0:
                    selectionModel.setCurrentIndex(
                        index,
                        QItemSelectionModel.ClearAndSelect | QItemSelectionModel.Current,
                    )
                else:
                    selectionModel.select(index, QItemSelectionModel.Select)
                selectedCount += 1

        self.assertEqual(selectedCount, len(testFiles),
                         "All test files should be selected")
        self.processEvents()

        # Mock the confirmation dialog to simulate user canceling
        mock_msgbox = MagicMock()
        mock_msgbox.exec.return_value = QMessageBox.No
        mock_checkbox = MagicMock()
        mock_checkbox.isChecked.return_value = False
        mock_msgbox.checkBox.return_value = mock_checkbox

        with patch("qgitc.commitwindow.QMessageBox", return_value=mock_msgbox) as mock_msgbox_class, \
                patch("qgitc.commitwindow.QCheckBox", return_value=mock_checkbox), \
                patch.object(self.window._submoduleExecutor, 'submit') as mock_submit:
            mock_msgbox_class.Yes = QMessageBox.Yes
            mock_msgbox_class.No = QMessageBox.No

            self.window._acCheckoutFiles.setData(lvFiles)
            self.window._onCheckoutFiles()
            self.processEvents()

            # Verify confirmation dialog was shown
            mock_msgbox_class.assert_called_once()
            mock_msgbox.exec.assert_called_once()

            # Verify submit was NOT called (user canceled)
            mock_submit.assert_not_called()

        self.waitForLoaded()

    def testDoCheckoutFiles(self):
        """Test the actual checkout worker function"""
        self.waitForLoaded()

        # Modify a tracked file
        testFile = "test.py"
        testFilePath = os.path.join(self.gitDir.name, testFile)

        # Read original content
        with open(testFilePath, "r") as f:
            originalContent = f.read()

        # Modify the file
        with open(testFilePath, "a+") as f:
            f.write("\n# This modification should be reverted\n")

        # Verify the file was modified
        with open(testFilePath, "r") as f:
            modifiedContent = f.read()
        self.assertNotEqual(originalContent, modifiedContent)

        # Mock cancel event with a mock thread
        mockThread = mock.MagicMock(spec=QThread)
        mockThread.isInterruptionRequested.return_value = False
        cancelEvent = CancelEvent(mockThread)

        # Call the checkout worker function
        with patch.object(self.window._statusFetcher, 'fetchStatus'):
            self.window._doCheckoutFiles(".", [testFile], cancelEvent)
            self.processEvents()

        # Verify file content was reverted
        with open(testFilePath, "r") as f:
            currentContent = f.read()
        self.assertEqual(originalContent, currentContent)

        self.waitForLoaded()

    def testCheckoutContextMenuVisibility(self):
        """Test that checkout action is visible only for lvFiles, not lvStaged"""
        self.waitForLoaded()

        # Create a test file and stage it
        testFile = os.path.join(self.gitDir.name, "stage_test.txt")
        with open(testFile, "w+") as f:
            f.write("test content")

        # Refresh and stage
        QTest.mouseClick(self.window.ui.tbRefresh, Qt.LeftButton)
        self.waitForLoaded()

        lvFiles = self.window.ui.lvFiles
        filesModel = lvFiles.model()
        self.assertEqual(filesModel.rowCount(), 1)

        # Select a file in lvFiles
        lvFiles.setCurrentIndex(filesModel.index(0, 0))

        # Mock the menu exec to prevent it from blocking
        with patch.object(self.window._contextMenu, 'exec'):
            # Test context menu for lvFiles (should show checkout)
            self.window._showStatusContextMenu(lvFiles.pos(), lvFiles)
            self.assertTrue(self.window._acCheckoutFiles.isVisible(),
                            "Checkout action should be visible for unstaged files")

        spyFinished = QSignalSpy(self.window._submoduleExecutor.finished)
        QTest.mouseClick(self.window.ui.tbStageAll, Qt.LeftButton)
        self.wait(10000, lambda: spyFinished.count() == 0)

        lvStaged = self.window.ui.lvStaged
        stagedModel = lvStaged.model()
        self.assertEqual(stagedModel.rowCount(), 1)

        # Select a file in lvStaged
        lvStaged.setCurrentIndex(stagedModel.index(0, 0))

        # Mock the menu exec to prevent it from blocking
        with patch.object(self.window._contextMenu, 'exec'):
            # Test context menu for lvStaged (should NOT show checkout)
            self.window._showStatusContextMenu(lvStaged.pos(), lvStaged)
            self.assertFalse(self.window._acCheckoutFiles.isVisible(),
                             "Checkout action should NOT be visible for staged files")

    def testCheckoutActionExists(self):
        """Test that checkout action is properly initialized"""
        self.waitForLoaded()

        # Verify checkout action exists and has correct text
        self.assertIsNotNone(self.window._acCheckoutFiles)
        self.assertIn("Checkout", self.window._acCheckoutFiles.text())

    def testCheckoutFeatureTracking(self):
        """Test that checkout feature usage is tracked"""
        self.waitForLoaded()

        # Create and modify a tracked file
        testFile = os.path.join(self.gitDir.name, "test.py")
        with open(testFile, "a+") as f:
            f.write("\n# Modified content\n")

        # Refresh to show the modified file
        QTest.mouseClick(self.window.ui.tbRefresh, Qt.LeftButton)
        self.waitForLoaded()

        lvFiles = self.window.ui.lvFiles
        filesModel = lvFiles.model()

        # Find and select the test file
        for row in range(filesModel.rowCount()):
            index = filesModel.index(row, 0)
            fileName = filesModel.data(index)
            if fileName == "test.py":
                lvFiles.setCurrentIndex(index)
                break

        mock_msgbox = MagicMock()
        mock_msgbox.exec.return_value = QMessageBox.No
        mock_checkbox = MagicMock()
        mock_checkbox.isChecked.return_value = False
        mock_msgbox.checkBox.return_value = mock_checkbox

        with patch.object(self.app, 'trackFeatureUsage') as mock_track, \
            patch("qgitc.commitwindow.QMessageBox", return_value=mock_msgbox) as mock_msgbox_class, \
                patch("qgitc.commitwindow.QCheckBox", return_value=mock_checkbox), \
                patch.object(self.window._submoduleExecutor, 'submit'):
            mock_msgbox_class.Yes = QMessageBox.Yes
            mock_msgbox_class.No = QMessageBox.No

            self.window._acCheckoutFiles.setData(lvFiles)
            self.window._onCheckoutFiles()
            self.processEvents()

            # Verify feature usage was tracked
            mock_track.assert_called_once_with("commit.checkout_files")

    def testRestoreFile(self):
        self.waitForLoaded()

        # Modify a tracked file in submodule
        subRepoFile = os.path.join("subRepo", "test.py")
        testFile = os.path.join(self.gitDir.name, subRepoFile)
        with open(testFile, "a") as f:
            f.write("# Modified content\n")

        # Refresh to show the modified file
        QTest.mouseClick(self.window.ui.tbRefresh, Qt.LeftButton)
        self.waitForLoaded()

        self.assertTrue(self.app.settings().confirmRestoreFiles())

        lvFiles = self.window.ui.lvFiles
        filesModel = lvFiles.model()
        self.assertGreater(filesModel.rowCount(), 0)

        lvFiles.selectAll()

        # Mock the confirmation dialog and executor submission
        mock_msgbox = MagicMock()
        mock_msgbox.exec.return_value = QMessageBox.Yes
        mock_checkbox = MagicMock()
        mock_checkbox.isChecked.return_value = False
        mock_msgbox.checkBox.return_value = mock_checkbox

        with patch("qgitc.commitwindow.QMessageBox", return_value=mock_msgbox) as mock_msgbox_class:
            mock_msgbox_class.Yes = QMessageBox.Yes
            mock_msgbox_class.No = QMessageBox.No

            self.window._acRestoreFiles.setData(lvFiles)
            self.window._onRestoreFiles()
            self.processEvents()

            mock_msgbox_class.assert_called_once()

        self.waitForLoaded()

    def testDeleteFilesInSubmoduleWithCorrectPath(self):
        """Test bug fix: File removal in submodules uses correct submodule path
        
        Bug: Previously, when deleting files in submodules, the code was not
        resolving the correct submodule path before deletion, causing files
        to not be found and deleted.
        
        Fix (commit abe1373): Use toSubmodulePath() to resolve the correct
        path relative to the submodule before constructing the full path.
        """
        self.waitForLoaded()

        # Create a test file in submodule
        subRepoFile = os.path.join("subRepo", "delete_test.txt")
        testFilePath = os.path.join(self.gitDir.name, subRepoFile)
        with open(testFilePath, "w+") as f:
            f.write("content to delete")

        # Verify file exists
        self.assertTrue(os.path.exists(testFilePath))

        # Mock cancel event
        mockThread = mock.MagicMock(spec=QThread)
        mockThread.isInterruptionRequested.return_value = False
        cancelEvent = CancelEvent(mockThread)

        # Mock the status fetcher to avoid actual git operations
        with patch.object(self.window._statusFetcher, 'fetchStatus'):
            # Call _doDeleteFiles with submodule path
            self.window._doDeleteFiles(
                "subRepo", ["subRepo/delete_test.txt"], cancelEvent)
            self.processEvents()

        # Verify the file was actually deleted (this proves toSubmodulePath was used correctly)
        self.assertFalse(os.path.exists(testFilePath),
                         "File in submodule should be deleted using correct path")

    def _assertModelUpdateCalledBeforeClear(self, action, lvFiles):
        """Helper method to verify _updateSubmoduleFiles is called before clearModels"""
        with patch.object(self.window, '_updateSubmoduleFiles') as mock_update, \
                patch.object(self.window, 'clearModels') as mock_clear, \
                patch("qgitc.commitwindow.QMessageBox") as mock_msgbox_class:

            mock_msgbox = MagicMock()
            mock_msgbox.exec.return_value = QMessageBox.Yes
            mock_checkbox = MagicMock()
            mock_checkbox.isChecked.return_value = False
            mock_msgbox.checkBox.return_value = mock_checkbox
            mock_msgbox_class.return_value = mock_msgbox
            mock_msgbox_class.Yes = QMessageBox.Yes
            mock_msgbox_class.No = QMessageBox.No

            action.setData(lvFiles)
            action.trigger()
            self.processEvents()

            # Verify _updateSubmoduleFiles was called twice (for both models)
            self.assertEqual(mock_update.call_count, 2,
                             "_updateSubmoduleFiles should be called twice for both models")

            # Verify clearModels was called
            mock_clear.assert_called_once()

    def testRestoreFilesUpdatesSubmoduleFilesBeforeClearingModels(self):
        """Test bug fix: Missing file status after restore operation
        
        Bug: After restoring files, the file status was missing because
        clearModels() was called without first updating the submodule files
        in the models.
        
        Fix (commit b93af54): Call _updateSubmoduleFiles() on both models
        before clearing them to ensure all repositories are properly tracked.
        """
        self.waitForLoaded()

        # Modify a tracked file (not untracked, since restore filters those out)
        testFile = "test.py"
        testFilePath = os.path.join(self.gitDir.name, testFile)
        with open(testFilePath, "a+") as f:
            f.write("\n# Modification for restore test\n")

        # Refresh to show the modified file
        QTest.mouseClick(self.window.ui.tbRefresh, Qt.LeftButton)
        self.waitForLoaded()

        lvFiles = self.window.ui.lvFiles
        filesModel = lvFiles.model()
        self.assertGreater(filesModel.rowCount(), 0,
                           "Should have modified files")
        lvFiles.selectAll()

        self._assertModelUpdateCalledBeforeClear(
            self.window._acRestoreFiles, lvFiles)

    def testCheckoutFilesUpdatesSubmoduleFilesBeforeClearingModels(self):
        """Test bug fix: Missing file status after checkout operation
        
        Bug: After checking out files, the file status was missing because
        clearModels() was called without first updating the submodule files
        in the models.
        
        Fix (commit b93af54): Call _updateSubmoduleFiles() on both models
        before clearing them to ensure all repositories are properly tracked.
        """
        self.waitForLoaded()

        # Create and modify a tracked file
        testFile = "test.py"
        testFilePath = os.path.join(self.gitDir.name, testFile)
        with open(testFilePath, "a+") as f:
            f.write("\n# Modification for checkout test\n")

        # Refresh to show changes
        QTest.mouseClick(self.window.ui.tbRefresh, Qt.LeftButton)
        self.waitForLoaded()

        lvFiles = self.window.ui.lvFiles
        lvFiles.selectAll()

        self._assertModelUpdateCalledBeforeClear(
            self.window._acCheckoutFiles, lvFiles)

    def testDeleteFilesUpdatesSubmoduleFilesBeforeClearingModels(self):
        """Test bug fix: Missing file status after delete operation
        
        Bug: After deleting files, the file status was missing because
        clearModels() was called without first updating the submodule files
        in the models.
        
        Fix (commit b93af54): Call _updateSubmoduleFiles() on both models
        before clearing them to ensure all repositories are properly tracked.
        """
        self.waitForLoaded()

        # Create an untracked file
        testFile = os.path.join(self.gitDir.name, "delete_model_test.txt")
        with open(testFile, "w+") as f:
            f.write("content to delete")

        # Refresh to show the file
        QTest.mouseClick(self.window.ui.tbRefresh, Qt.LeftButton)
        self.waitForLoaded()

        lvFiles = self.window.ui.lvFiles
        lvFiles.selectAll()

        self._assertModelUpdateCalledBeforeClear(
            self.window._acDeleteFiles, lvFiles)

    def testSubmodulePathResolutionInDeleteFiles(self):
        """Test that toSubmodulePath correctly resolves paths in _doDeleteFiles
        
        This test verifies the fix from commit abe1373 by ensuring that
        the toSubmodulePath function is used to convert file paths relative
        to the submodule before constructing the full path for deletion.
        """
        self.waitForLoaded()

        # Create files in both main repo and submodule
        mainFile = "main_delete.txt"
        mainFilePath = os.path.join(self.gitDir.name, mainFile)
        with open(mainFilePath, "w+") as f:
            f.write("main repo file")

        subRepoFile = os.path.join("subRepo", "sub_delete.txt")
        subFilePath = os.path.join(self.gitDir.name, subRepoFile)
        with open(subFilePath, "w+") as f:
            f.write("submodule file")

        # Verify files exist
        self.assertTrue(os.path.exists(mainFilePath))
        self.assertTrue(os.path.exists(subFilePath))

        mockThread = mock.MagicMock(spec=QThread)
        mockThread.isInterruptionRequested.return_value = False
        cancelEvent = CancelEvent(mockThread)

        with patch.object(self.window._statusFetcher, 'fetchStatus'):
            # Delete file in main repo (submodule = ".")
            self.window._doDeleteFiles(".", [mainFile], cancelEvent)
            self.processEvents()

            # Delete file in submodule (path should be relative to submodule)
            self.window._doDeleteFiles(
                "subRepo", ["subRepo/sub_delete.txt"], cancelEvent)
            self.processEvents()

        # Verify both files were deleted
        self.assertFalse(os.path.exists(mainFilePath),
                         "File in main repo should be deleted")
        self.assertFalse(os.path.exists(subFilePath),
                         "File in submodule should be deleted using correct path resolution")

    def testFileChangesClearSearchHighlights(self):
        """Test that search highlights are cleared when changing selected file.
        
        This test verifies the fix for incorrect search highlights after 
        changing selected file. When switching between files, beginReading() 
        and endReading() should be called to clear old search results.
        """
        self.waitForLoaded()

        # Create two files with different content
        file1Path = os.path.join(self.gitDir.name, "test1.txt")
        file2Path = os.path.join(self.gitDir.name, "test2.txt")

        with open(file1Path, "w") as f:
            f.write("Hello world\nHello python\n")

        with open(file2Path, "w") as f:
            f.write("Hello Hello\nHello there\n")

        # Refresh to load the changes
        QTest.mouseClick(self.window.ui.tbRefresh, Qt.LeftButton)
        self.waitForLoaded()

        # Select first file
        lvFiles = self.window.ui.lvFiles
        filesModel = lvFiles.model()
        self.assertEqual(filesModel.rowCount(), 2)

        diffFetcher = self.window._diffFetcher
        spyDiffFinished = QSignalSpy(diffFetcher.fetchFinished)

        # Click on first file
        rc = lvFiles.visualRect(filesModel.index(0, 0))
        QTest.mouseClick(lvFiles.viewport(), Qt.LeftButton, pos=rc.center())
        self.processEvents()

        # Wait for diff to load
        self.wait(500, lambda: spyDiffFinished.count() == 0)

        # Verify viewer has content
        viewer = self.window.ui.viewer
        self.assertGreater(viewer.textLineCount(), 0)

        # Simulate a search (if find widget is available)
        viewer.executeFind()
        viewer.findWidget.setText("Hello")
        self.wait(250)  # Wait for search to process
        self.assertEqual(len(viewer._highlightFind), 2)

        # Click on second file - this should call beginReading() and endReading()
        rc = lvFiles.visualRect(filesModel.index(1, 0))
        QTest.mouseClick(lvFiles.viewport(), Qt.LeftButton, pos=rc.center())
        self.processEvents()

        # Wait for diff to load
        self.wait(500, lambda: spyDiffFinished.count() == 1)
        self.wait(50)

        # Verify the viewer was properly cleared and reloaded
        self.assertGreater(viewer.textLineCount(), 0)
        self.assertEqual(len(viewer._highlightFind), 3)


class TestHideUntrackedFiles(TestBase):
    """Test suite for hide untracked files feature"""

    def setUp(self):
        super().setUp()
        self.window = self.app.getWindow(WindowType.CommitWindow)
        self.window.show()
        self.processEvents()

    def tearDown(self):
        self.window.close()
        self.processEvents()
        super().tearDown()

    def createSubRepo(self):
        return True

    def waitForLoaded(self):
        self.wait(10000, self.window._statusFetcher.isRunning)
        self.wait(10000, self.window._infoFetcher.isRunning)
        self.wait(10000, self.window._submoduleExecutor.isRunning)
        self.wait(50)
        # See TestCommitWindow.waitForLoaded(): a queued fetch can still
        # disable tbRefresh after the checks above.
        self.wait(10000, lambda: not self.window.ui.tbRefresh.isEnabled())

    def testIgnoredUntrackedFilesSet(self):
        """Test _ignoredUntrackedFilesSet returns proper set of hidden files"""
        self.waitForLoaded()

        # Initially should be empty
        hidden = self.window._ignoredUntrackedFilesSet()
        self.assertIsInstance(hidden, set)
        self.assertEqual(len(hidden), 0)

        # Save some files
        settings = self.app.settings()
        testFiles = ["file1.txt", "file2.py", "subdir/file3.txt"]
        settings.setIgnoredUntrackedFiles(self.window._repoName(), testFiles)

        # Now should contain them
        hidden = self.window._ignoredUntrackedFilesSet()
        self.assertEqual(len(hidden), 3)
        for f in testFiles:
            self.assertIn(os.path.normpath(f), hidden)

    def testGetIgnoredUntrackedFiles(self):
        """Test _getIgnoredUntrackedFiles returns list of hidden files"""
        self.waitForLoaded()

        # Initially should be empty
        files = self.window._getIgnoredUntrackedFiles()
        self.assertIsInstance(files, list)
        self.assertEqual(len(files), 0)

        # Save some files
        settings = self.app.settings()
        testFiles = ["alpha.txt", "beta.py", "subdir/gamma.txt"]
        settings.setIgnoredUntrackedFiles(self.window._repoName(), testFiles)

        # Now should contain them
        files = self.window._getIgnoredUntrackedFiles()
        self.assertEqual(len(files), 3)
        # Files should be sorted
        normalized = [os.path.normpath(f) for f in testFiles]
        self.assertEqual(files, sorted(normalized, key=lambda f: f.lower()))

    def testSaveIgnoredUntrackedFiles(self):
        """Test _saveIgnoredUntrackedFiles persists files correctly"""
        self.waitForLoaded()

        # Save files with set
        files = {"file1.txt", "file2.py", "subdir/file3.txt"}
        self.window._saveIgnoredUntrackedFiles(files)

        # Verify they're saved in settings
        settings = self.app.settings()
        saved = settings.ignoredUntrackedFiles(self.window._repoName())
        self.assertEqual(len(saved), 3)

        # Create the set of normalized paths that we expect to be saved
        expectedSet = {os.path.normpath(f) for f in files}
        # The saved list should contain normalized paths
        savedSet = {os.path.normpath(f) for f in saved}
        self.assertEqual(savedSet, expectedSet)

        # Verify they're sorted regardless of the path separator
        expectedSorted = sorted(expectedSet, key=lambda f: f.lower())
        # Normalize the saved list for comparison
        savedNormalized = [os.path.normpath(f) for f in saved]
        self.assertEqual(savedNormalized, expectedSorted)

    def testGetHiddenUntrackedEntries(self):
        """Test _getHiddenUntrackedEntries returns sorted list for display"""
        self.waitForLoaded()

        # Initially should be empty
        entries = self.window._getHiddenUntrackedEntries()
        self.assertEqual(len(entries), 0)

        # Save some files
        settings = self.app.settings()
        testFiles = ["zebra.txt", "alpha.txt", "middle.py"]
        settings.setIgnoredUntrackedFiles(self.window._repoName(), testFiles)

        # Get entries - should be sorted case-insensitively
        entries = self.window._getHiddenUntrackedEntries()
        self.assertEqual(len(entries), 3)
        self.assertEqual(entries[0], "alpha.txt")
        self.assertEqual(entries[1], "middle.py")
        self.assertEqual(entries[2], "zebra.txt")

    def testHideUntrackedFiles(self):
        """Test hiding untracked files via _onHideUntrackedFiles"""
        self.waitForLoaded()

        # Create untracked files
        file1 = os.path.join(self.gitDir.name, "untracked1.txt")
        file2 = os.path.join(self.gitDir.name, "untracked2.txt")
        with open(file1, "w") as f:
            f.write("test")
        with open(file2, "w") as f:
            f.write("test")

        # Refresh to show files
        QTest.mouseClick(self.window.ui.tbRefresh, Qt.LeftButton)
        self.waitForLoaded()

        lvFiles = self.window.ui.lvFiles
        filesModel = lvFiles.model()

        # Select the files we want to hide
        count = filesModel.rowCount()
        self.assertGreater(count, 0)

        # Find and select untracked files
        for row in range(count):
            index = filesModel.index(row, 0)
            fileName = filesModel.data(index)
            if fileName in ["untracked1.txt", "untracked2.txt"]:
                lvFiles.selectionModel().select(
                    index, QItemSelectionModel.Select)

        # Hide the selected files
        self.window._acHideUntrackedFiles.setData(lvFiles)
        self.window._onHideUntrackedFiles()
        self.processEvents()

        # Verify files are in hidden list
        hidden = self.window._ignoredUntrackedFilesSet()
        self.assertIn(os.path.normpath("untracked1.txt"), hidden)
        self.assertIn(os.path.normpath("untracked2.txt"), hidden)

    def testShowHiddenUntrackedFile(self):
        """Test showing a specific hidden file"""
        self.waitForLoaded()

        # First save a hidden file
        settings = self.app.settings()
        testFile = "hidden_file.txt"
        settings.setIgnoredUntrackedFiles(self.window._repoName(), [testFile])

        # Verify it's hidden
        hidden = self.window._ignoredUntrackedFilesSet()
        self.assertIn(os.path.normpath(testFile), hidden)

        # Show the file
        self.window._onShowHiddenUntrackedFile(testFile)

        # Verify it's no longer hidden
        hidden = self.window._ignoredUntrackedFilesSet()
        self.assertEqual(len(hidden), 0)

    def testShowAllHiddenUntrackedFiles(self):
        """Test showing all hidden files at once"""
        self.waitForLoaded()

        # Save multiple hidden files
        settings = self.app.settings()
        testFiles = ["file1.txt", "file2.txt", "file3.txt"]
        settings.setIgnoredUntrackedFiles(self.window._repoName(), testFiles)

        # Verify they're hidden
        hidden = self.window._ignoredUntrackedFilesSet()
        self.assertEqual(len(hidden), 3)

        # Show all
        self.window._onShowAllHiddenUntrackedFiles()

        # Verify none are hidden
        hidden = self.window._ignoredUntrackedFilesSet()
        self.assertEqual(len(hidden), 0)

    def testUpdateHiddenUntrackedMenu(self):
        """Test _updateHiddenUntrackedMenu properly displays hidden files"""
        self.waitForLoaded()

        # Save several hidden files
        settings = self.app.settings()
        testFiles = [f"file{i}.txt" for i in range(5)]
        settings.setIgnoredUntrackedFiles(self.window._repoName(), testFiles)

        # Update menu
        self.window._updateHiddenUntrackedMenu()

        # Verify menu has actions
        actions = self.window._hiddenUntrackedMenu.actions()
        self.assertGreater(len(actions), 0)

        # Should have: 5 files + separator + "Show all" action
        # Filter out separators and disabled items for file entries
        fileActions = [a for a in actions if a.isEnabled() and not a.isSeparator()
                       and "more" not in a.text()]
        self.assertEqual(len(fileActions), 6)  # 5 files + "Show all"

    def testUpdateHiddenUntrackedMenuCapped(self):
        """Test _updateHiddenUntrackedMenu caps at 20 items"""
        self.waitForLoaded()

        # Save more than 20 hidden files
        settings = self.app.settings()
        testFiles = [f"file{i:03d}.txt" for i in range(25)]
        settings.setIgnoredUntrackedFiles(self.window._repoName(), testFiles)

        # Update menu
        self.window._updateHiddenUntrackedMenu()

        # Verify menu shows capped message
        actions = self.window._hiddenUntrackedMenu.actions()
        moreActions = [a for a in actions if "more" in a.text()]
        self.assertEqual(len(moreActions), 1)
        self.assertIn("5", moreActions[0].text())  # 25 - 20 = 5

    def testStatusFiltering(self):
        """Test that hidden untracked files are filtered in _onStatusAvailable"""
        self.waitForLoaded()

        # Create and hide an untracked file before refresh
        file1 = os.path.join(self.gitDir.name, "will_hide.txt")
        with open(file1, "w") as f:
            f.write("test")

        # Mark it as hidden before refresh
        settings = self.app.settings()
        settings.setIgnoredUntrackedFiles(
            self.window._repoName(), ["will_hide.txt"])

        # Refresh
        QTest.mouseClick(self.window.ui.tbRefresh, Qt.LeftButton)
        self.waitForLoaded()

        # The hidden file should NOT appear in the files list
        lvFiles = self.window.ui.lvFiles
        filesModel = lvFiles.model()

        for row in range(filesModel.rowCount()):
            index = filesModel.index(row, 0)
            fileName = filesModel.data(index)
            self.assertNotEqual(fileName, "will_hide.txt",
                                "Hidden file should not appear in files list")

    def testHideAndRehideOnReload(self):
        """Test that hidden files remain hidden after reload"""
        self.waitForLoaded()

        # Create untracked files
        file1 = os.path.join(self.gitDir.name, "temp1.txt")
        file2 = os.path.join(self.gitDir.name, "temp2.txt")
        with open(file1, "w") as f:
            f.write("test")
        with open(file2, "w") as f:
            f.write("test")

        # First refresh to see them
        QTest.mouseClick(self.window.ui.tbRefresh, Qt.LeftButton)
        self.waitForLoaded()

        lvFiles = self.window.ui.lvFiles
        filesModel = lvFiles.model()

        # Get the initial set of files
        initialFiles = set()
        for row in range(filesModel.rowCount()):
            index = filesModel.index(row, 0)
            initialFiles.add(filesModel.data(index))

        self.assertGreater(len(initialFiles), 0)
        self.assertIn("temp1.txt", initialFiles)
        self.assertIn("temp2.txt", initialFiles)

        # Hide first file
        settings = self.app.settings()
        settings.setIgnoredUntrackedFiles(
            self.window._repoName(), ["temp1.txt"])

        # Refresh again
        QTest.mouseClick(self.window.ui.tbRefresh, Qt.LeftButton)
        self.waitForLoaded()

        # Collect files after hiding temp1.txt
        newFiles = set()
        for row in range(filesModel.rowCount()):
            index = filesModel.index(row, 0)
            newFiles.add(filesModel.data(index))

        # temp1.txt should not be in the list anymore
        self.assertNotIn("temp1.txt", newFiles)
        self.assertIn("temp2.txt", newFiles)

        # Create another file and hide it too
        file3 = os.path.join(self.gitDir.name, "temp3.txt")
        with open(file3, "w") as f:
            f.write("test")

        settings.setIgnoredUntrackedFiles(
            self.window._repoName(), ["temp1.txt", "temp3.txt"])

        # Refresh
        QTest.mouseClick(self.window.ui.tbRefresh, Qt.LeftButton)
        self.waitForLoaded()

        # Collect files after hiding both temp1.txt and temp3.txt
        finalFiles = set()
        for row in range(filesModel.rowCount()):
            index = filesModel.index(row, 0)
            finalFiles.add(filesModel.data(index))

        # Both temp1.txt and temp3.txt should not be in the list
        self.assertNotIn("temp1.txt", finalFiles)
        self.assertNotIn("temp3.txt", finalFiles)
        self.assertIn("temp2.txt", finalFiles)

    def testNormalizationAcrossOS(self):
        """Test that file paths are normalized for cross-OS consistency"""
        self.waitForLoaded()

        # Test with various path formats
        testPaths = [
            "file.txt",
            "subdir/file.txt",
            "./subdir/file.txt",
        ]

        for path in testPaths:
            settings = self.app.settings()
            settings.setIgnoredUntrackedFiles(self.window._repoName(), [path])

            hidden = self.window._ignoredUntrackedFilesSet()
            self.assertEqual(len(hidden), 1)

            # Should have exactly one normalized version
            stored = list(hidden)[0]
            self.assertEqual(stored, os.path.normpath(path.lstrip("./")))

            # Clear for next iteration
            settings.setIgnoredUntrackedFiles(self.window._repoName(), [])


class TestCommitWindowUntrackedDirectory(TestBase):
    """Selecting an untracked directory (a copied submodule work tree) must
    show the path alone, like the log window, instead of running a
    doomed `git diff --no-index` and showing nothing. The file list
    row keeps the raw status mark and the trailing slash git uses
    for a directory."""

    def doCreateRepo(self):
        super().doCreateRepo()
        createRepo(os.path.join(self.gitDir.name, "ksmallteam"))

    def setUp(self):
        super().setUp()
        self.window = self.app.getWindow(WindowType.CommitWindow)
        self.window.show()
        self.processEvents()

    def tearDown(self):
        self.window.close()
        self.processEvents()
        super().tearDown()


    def _viewerTexts(self):
        viewer = self.window.ui.viewer
        return [viewer.textLineAt(i).text()
                for i in range(viewer.textLineCount())]

    def testUntrackedDirectoryShowsPathOnly(self):
        # git reports the directory with a trailing slash; the status
        # fetcher keeps that spelling, so the row shows it verbatim.
        self.window._onStatusAvailable(".", [("??", "ksmallteam/", None)])
        index = self.window._filesModel.index(0, 0)
        file = index.data(Qt.DisplayRole)
        self.assertEqual("ksmallteam/", file)
        self.assertEqual("?", index.data(Qt.DecorationRole))

        with patch.object(self.window._diffFetcher, "fetch") as fetch:
            self.window._showDiff(file, ".", FileStatus.Untracked)
            self.processEvents()

        fetch.assert_not_called()
        self.assertEqual(["ksmallteam/"], self._viewerTexts())
        self.assertIsInstance(self.window.ui.viewer.textLineAt(0), InfoTextLine)

    def testUntrackedFileIsStillFetched(self):
        with open(os.path.join(self.gitDir.name, "a.txt"), "w") as f:
            f.write("a\n")

        spy = QSignalSpy(self.window._diffFetcher.fetchFinished)
        self.window._showDiff("a.txt", ".", FileStatus.Untracked)
        self.wait(10000, lambda: spy.count() == 0)

        self.assertTrue(self.window.ui.viewer.textLineCount() > 0)
        self.assertIn("new file mode", "\n".join(self._viewerTexts()))


class TestCommitWindowImageDiff(TestBase):
    """The per-file diff view of the commit window previews binary images."""

    def setUp(self):
        super().setUp()
        self.window = self.app.getWindow(WindowType.CommitWindow)
        self.window.show()
        self.processEvents()

    def tearDown(self):
        self.window.close()
        self.processEvents()
        super().tearDown()

    def _imageLines(self):
        return [line for line in self.window.ui.viewer._textLines.values()
                if isinstance(line, ImageDiffLine)]

    def test_unstaged_image_shows_side_by_side_preview(self):
        path = os.path.join(self.gitDir.name, "image.png")
        image = QImage(16, 8, QImage.Format_ARGB32)
        image.fill(QColor(255, 0, 0))
        self.assertTrue(image.save(path))
        Git.addFiles(repoDir=self.gitDir.name, files=["image.png"])
        Git.commit("add image", repoDir=self.gitDir.name)

        image.fill(QColor(0, 0, 255))
        self.assertTrue(image.save(path))

        self.window._showDiff("image.png", ".", FileStatus.Unstaged)
        self.wait(10000, lambda: not self._imageLines() or
                  not self._imageLines()[0].hasBothImages())

        lines = self._imageLines()
        self.assertEqual(1, len(lines))
        self.assertTrue(lines[0].hasBothImages())
        self.assertTrue(lines[0].canCompare())
        self.assertGreater(lines[0].drawnHeight(),
                           self.window.ui.viewer.lineHeight)

        self.window.ui.viewer.imageDiffToggleRequested.emit()
        self.assertTrue(lines[0].showDifference())
