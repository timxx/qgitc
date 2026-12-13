# -*- coding: utf-8 -*-

import os
import re
from enum import Enum
from typing import Callable, Dict, List, Tuple

from PySide6.QtCore import (
    QAbstractListModel,
    QDateTime,
    QElapsedTimer,
    QEvent,
    QEventLoop,
    QFileInfo,
    QModelIndex,
    QProcess,
    QSize,
    QSortFilterProxyModel,
    Qt,
    QThread,
    QTimer,
    QUrl,
)
from PySide6.QtGui import (
    QDesktopServices,
    QIcon,
    QKeySequence,
    QTextBlockFormat,
    QTextCharFormat,
    QTextCursor,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QHBoxLayout,
    QLabel,
    QListView,
    QMenu,
    QMessageBox,
    QStyle,
    QWidget,
)

from qgitc.actionrunner import ActionRunner
from qgitc.aichatdockwidget import AiChatDockWidget
from qgitc.aicommitmessage import AiCommitMessage
from qgitc.amendcommitmodel import AmendCommitInfo, AmendCommitListModel
from qgitc.applicationbase import ApplicationBase
from qgitc.cancelevent import CancelEvent
from qgitc.colorediconlabel import ColoredIconLabel
from qgitc.coloredlabel import ColoredLabel
from qgitc.commitactiontablemodel import ActionCondition, CommitAction
from qgitc.commitcontextprovider import CommitContextProvider
from qgitc.common import dataDirPath, fullRepoDir, logger, pathsEqual, toSubmodulePath
from qgitc.difffetcher import DiffFetcher
from qgitc.diffutils import (
    isDirectoryPath,
    makeUntrackedDirectoryItems,
)
from qgitc.diffview import DiffView
from qgitc.events import CodeReviewEvent, LocalChangesCommittedEvent, ShowCommitEvent
from qgitc.filestatus import StatusFileItemDelegate, StatusFileListModel
from qgitc.findconstants import FindFlags
from qgitc.gitutils import Git
from qgitc.imagediff import ImageDiffController
from qgitc.ntpdatetime import getNtpDateTime
from qgitc.preferences import Preferences
from qgitc.settings import Settings
from qgitc.statewindow import StateWindow
from qgitc.statusfetcher import StatusFetcher
from qgitc.submoduleexecutor import SubmoduleExecutor
from qgitc.templatemanager import TemplateManageDialog, TemplateScope, loadTemplates
from qgitc.ui_commitwindow import Ui_CommitWindow


class FileStatus(Enum):

    Untracked = 0
    Unstaged = 1
    Staged = 2


class GitErrorEvent(QEvent):
    Type = QEvent.User + 2

    def __init__(self, error: str):
        super().__init__(QEvent.Type(GitErrorEvent.Type))
        self.error = error


class RepoInfo:

    def __init__(self):
        self.userName: str = None
        self.userEmail: str = None
        self.branch: str = None
        self.repoUrl: str = None


class RepoInfoEvent(QEvent):
    Type = QEvent.User + 3

    def __init__(self, info: RepoInfo):
        super().__init__(QEvent.Type(RepoInfoEvent.Type))
        self.info = info


class TemplateReadyEvent(QEvent):
    Type = QEvent.User + 4

    def __init__(self, template: str, updateMessage: bool = False, templateFile: str = None):
        super().__init__(QEvent.Type(TemplateReadyEvent.Type))
        self.template = template
        self.updateMessage = updateMessage
        self.templateFile = templateFile


class UpdateCommitProgressEvent(QEvent):
    Type = QEvent.User + 5

    def __init__(self, submodule: str, out: str, error: str, updateProgress: bool = True, action: str = None):
        super().__init__(QEvent.Type(UpdateCommitProgressEvent.Type))
        self.submodule = submodule
        self.out = out
        self.error = error
        self.updateProgress = updateProgress
        self.action = action


class FileRestoreEvent(QEvent):
    Type = QEvent.User + 6

    def __init__(self, submodule: str, files: List[str], error: str = None):
        super().__init__(QEvent.Type(FileRestoreEvent.Type))
        self.submodule = submodule
        self.files = files
        self.error = error


class NtpDateTimeReadyEvent(QEvent):
    Type = QEvent.User + 7

    def __init__(self, ntpDateTime: QDateTime, localDateTime: QDateTime):
        super().__init__(QEvent.Type(NtpDateTimeReadyEvent.Type))
        self.ntpDateTime = ntpDateTime
        self.localDateTime = localDateTime


class FileDeleteEvent(QEvent):
    Type = QEvent.User + 8

    def __init__(self, submodule: str, files: List[str], error: str = None):
        super().__init__(QEvent.Type(FileDeleteEvent.Type))
        self.submodule = submodule
        self.files = files
        self.error = error


class AmendCommitDetectedEvent(QEvent):
    Type = QEvent.User + 9

    def __init__(self, commitInfo: AmendCommitInfo):
        super().__init__(QEvent.Type(AmendCommitDetectedEvent.Type))
        self.commitInfo = commitInfo


class CommitWindow(StateWindow):

    def __init__(self, parent=None):
        super().__init__(parent)

        self.ui = Ui_CommitWindow()
        self.ui.setupUi(self)
        self.ui.teMessage.setFocus()

        width = self.ui.splitterMain.sizeHint().width()
        sizes = [width * 2 / 5, width * 3 / 5]
        self.ui.splitterMain.setSizes(sizes)

        height = self.ui.splitterRight.sizeHint().height()
        sizes = [height * 3 / 5, height * 2 / 5]
        self.ui.splitterRight.setSizes(sizes)

        self.setWindowTitle(self.tr("QGitc Commit"))

        self._statusFetcher = StatusFetcher(self)
        self._statusFetcher.resultAvailable.connect(self._onStatusAvailable)
        self._statusFetcher.finished.connect(self._onStatusFetchFinished)
        self._statusFetcher.branchInfoAvailable.connect(
            self._onBranchInfoAvailable)

        self._repoBranch = {}

        self._diffFetcher = DiffFetcher(self)
        self._diffFetcher.diffAvailable.connect(
            self._onDiffAvailable)
        self._diffFetcher.fetchFinished.connect(
            self._onDiffFetchFinished)
        # Image previews in the per-file diff view; the controller follows
        # the fetcher and resets itself when the viewer is cleared.
        self._imageDiffs = ImageDiffController(
            self.ui.viewer, self._diffFetcher, self)

        self._filesModel = StatusFileListModel(self)
        filesProxyModel = QSortFilterProxyModel(self)
        filesProxyModel.setSourceModel(self._filesModel)
        self.ui.lvFiles.setModel(filesProxyModel)
        self.ui.lvFiles.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.ui.lvFiles.selectionModel().currentRowChanged.connect(
            self._onSelectFileChanged)
        self.ui.lvFiles.clicked.connect(
            self._onFileClicked)
        self.ui.lvFiles.setEmptyStateText(
            self.tr("There are no unstaged changes"))
        self.ui.lvFiles.setContextMenuPolicy(Qt.CustomContextMenu)
        self.ui.lvFiles.customContextMenuRequested.connect(
            self._onFilesContextMenuRequested)
        self.ui.lvFiles.setItemDelegate(StatusFileItemDelegate(self))

        self._stagedModel = StatusFileListModel(self)
        stagedProxyModel = QSortFilterProxyModel(self)
        stagedProxyModel.setSourceModel(self._stagedModel)
        self.ui.lvStaged.setModel(stagedProxyModel)
        self.ui.lvStaged.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.ui.lvStaged.selectionModel().currentRowChanged.connect(
            self._onStagedSelectFileChanged)
        self.ui.lvStaged.clicked.connect(
            self._onStagedFileClicked)
        self.ui.lvStaged.setEmptyStateText(
            self.tr("There are no staged changes"))
        self.ui.lvStaged.setContextMenuPolicy(Qt.CustomContextMenu)
        self.ui.lvStaged.customContextMenuRequested.connect(
            self._onStagedContextMenuRequested)
        self.ui.lvStaged.setItemDelegate(StatusFileItemDelegate(self))

        self._stagedModel.rowsInserted.connect(self._onStagedFilesChanged)
        self._stagedModel.rowsRemoved.connect(self._onStagedFilesChanged)

        # Setup amend commits list
        self._amendCommitsModel = AmendCommitListModel(self)
        self.ui.lvAmendCommits.setModel(self._amendCommitsModel)
        self.ui.lvAmendCommits.setEditTriggers(
            QAbstractItemView.NoEditTriggers)
        self._updateAmendRepoLabelSetting()

        self.ui.btnCommit.setEnabled(False)
        self.ui.btnGenMessage.setEnabled(False)

        iconsPath = dataDirPath() + "/icons/"
        self.ui.tbUnstage.setIcon(QIcon(iconsPath + "unstage.svg"))
        self.ui.tbUnstage.clicked.connect(
            self._onUnstageClicked)

        self.ui.tbUnstageAll.setIcon(QIcon(iconsPath + "unstage-all.svg"))
        self.ui.tbUnstageAll.setToolTip(self.tr("Unstage all"))
        self.ui.tbUnstageAll.clicked.connect(
            self._onUnstageAllClicked)

        self.ui.tbStage.setIcon(QIcon(iconsPath + "stage.svg"))
        self.ui.tbStage.clicked.connect(
            self._onStageClicked)

        self.ui.tbStageAll.setIcon(QIcon(iconsPath + "stage-all.svg"))
        self.ui.tbStageAll.setToolTip(self.tr("Stage all"))
        self.ui.tbStageAll.clicked.connect(
            self._onStageAllClicked)

        self.ui.tbRefresh.setIcon(QIcon(iconsPath + "refresh.svg"))
        refreshShortcut = QKeySequence(QKeySequence.Refresh)
        self.ui.tbRefresh.setToolTip(
            self.tr("Refresh ({0})").format(refreshShortcut.toString()))
        self.ui.tbRefresh.clicked.connect(self.reloadLocalChanges)
        self.ui.tbRefresh.setShortcut(refreshShortcut)

        self.ui.tbTemplate.setText(self.tr("📝 Template"))
        self.ui.tbTemplate.setToolTip(self.tr("Select commit template"))

        self._threads: List[QThread] = []

        self._curFile: str = None
        self._curFileStatus: FileStatus = None

        self._setupSpinner(self.ui.spinnerUnstaged)
        self._setupSpinner(self.ui.spinnerDiff)

        self._diffSpinnerDelayTimer = QTimer(self)
        self._diffSpinnerDelayTimer.setSingleShot(True)
        self._diffSpinnerDelayTimer.timeout.connect(self.ui.spinnerDiff.start)

        self._amendUpdateTimer = QTimer(self)
        self._amendUpdateTimer.setSingleShot(True)
        self._amendUpdateTimer.timeout.connect(self._detectAmendCommits)

        self.ui.teMessage.setPlaceholderText(
            self.tr("Enter commit message here..."))
        self.ui.teMessage.textChanged.connect(
            self._onMessageChanged)

        self.ui.btnCommit.clicked.connect(self._onCommitClicked)

        self._amendDetectExecutor = SubmoduleExecutor(self)
        self._amendDetectExecutor.finished.connect(self._onAmendDetectFinished)
        self._amendDetectionResults: List[AmendCommitInfo] = []
        self._amendDetectOnlyMine = False

        # no UI tasks
        self._submoduleExecutor = SubmoduleExecutor(self)
        self._submoduleExecutor.finished.connect(
            self._onNonUITaskFinished)

        self._committedActions = []
        self._commitExecutor = SubmoduleExecutor(self)
        self._commitExecutor.finished.connect(
            self._onCommitFinished)

        self._infoFetcher = SubmoduleExecutor(self)
        self._repoInfo: RepoInfo = None

        # Template management
        self._currentTemplateFile: str = None
        self._templateMenu: QMenu = None

        self._setupWDMenu()
        self._setupTemplateMenu()
        self._setupStatusBar()

        self.ui.tbOptions.setIcon(QIcon(iconsPath + "settings.svg"))
        self.ui.tbOptions.clicked.connect(self._onOptionsClicked)

        self.ui.btnAction.clicked.connect(
            self._onCommitActionClicked)

        self.ui.cbRunAction.setChecked(
            ApplicationBase.instance().settings().runCommitActions())
        self.ui.cbRunAction.toggled.connect(
            self._onToggleRunCommitActions)

        self.ui.leFilterFiles.textChanged.connect(
            self._onFilterFilesChanged)
        self.ui.leFilterFiles.findFlagsChanged.connect(
            self._onFilterFilesFlagsChanged)
        self.ui.leFilterStaged.textChanged.connect(
            self._onFilterStagedChanged)
        self.ui.leFilterStaged.findFlagsChanged.connect(
            self._onFilterStagedFlagsChanged)

        self.ui.cbAmend.toggled.connect(
            self._onAmendToggled)
        self.ui.cbOnlyMyCommits.setEnabled(self.ui.cbAmend.isChecked())
        self.ui.cbOnlyMyCommits.toggled.connect(
            self._onOnlyMyCommitsToggled)

        if not ApplicationBase.instance().style().styleHint(QStyle.SH_ItemView_ActivateItemOnSingleClick):
            self.ui.lvFiles.activated.connect(
                self._onFilesDoubleClicked)
            self.ui.lvStaged.activated.connect(
                self._onStagedDoubleClicked)
        else:
            self.ui.lvFiles.doubleClicked.connect(
                self._onFilesDoubleClicked)
            self.ui.lvStaged.doubleClicked.connect(
                self._onStagedDoubleClicked)

        icon = QIcon(iconsPath + "/wand-stars.svg")
        self.ui.btnGenMessage.setIcon(icon)
        self.ui.btnGenMessage.setIconSize(QSize(16, 16))
        self.ui.btnGenMessage.clicked.connect(
            self._onGenMessageClicked)

        icon = QIcon(iconsPath + "/stop.svg")
        self.ui.btnCancelGen.setIcon(icon)
        self.ui.btnCancelGen.setIconSize(QSize(16, 16))
        self.ui.btnCancelGen.clicked.connect(
            self._onCancelGenMessageClicked)
        self.ui.btnCancelGen.hide()

        icon = QIcon(iconsPath + "/wand-shine.svg")
        self.ui.btnRefineMsg.setIcon(icon)
        self.ui.btnRefineMsg.setIconSize(QSize(16, 16))
        self.ui.btnRefineMsg.clicked.connect(
            self._onRefineMessageClicked)
        self.ui.btnRefineMsg.setEnabled(False)

        self._aiMessage = AiCommitMessage(self)
        self._aiMessage.messageAvailable.connect(
            self._onAiMessageAvailable)
        self._aiMessage.errorOccurred.connect(
            self._onAiMessageError)

        icon = QIcon(iconsPath + "/reviews.svg")
        self.ui.btnCodeReview.setIcon(icon)
        self.ui.btnCodeReview.setIconSize(QSize(16, 16))
        self.ui.btnCodeReview.clicked.connect(
            self._onCodeReviewClicked)
        self.ui.btnCodeReview.setEnabled(False)

        self.ui.btnChat.setIcon(QIcon(iconsPath + "chat.svg"))
        self.ui.btnChat.setIconSize(QSize(16, 16))
        self.ui.btnChat.setToolTip(self.tr("Chat"))
        self.ui.btnChat.clicked.connect(self._onChatClicked)

        # Setup AI Chat dock widget
        self._aiChat: AiChatDockWidget = None
        self._setupAiChatDock()

        icon = QIcon(iconsPath + "/commit.svg")
        self.ui.btnShowLog.setIcon(icon)
        self.ui.btnShowLog.clicked.connect(
            self._onShowCommitClicked)

        self._setupContextMenu()

        self._outputBlocks: Dict[str, int] = {}

        self._ntpTimer = None
        self._ntpDateTime = None
        self._ntpElapsed = None

        app = ApplicationBase.instance()
        app.repoDirChanged.connect(self._onRepoDirChanged)
        app.settings().useNtpTimeChanged.connect(self._onUseNtpTimeChanged)
        app.submoduleAvailable.connect(self._onSubmoduleAvailable)

        if Git.REPO_DIR:
            self._onRepoDirChanged()

    def _setupSpinner(self, spinner):
        height = self.ui.tbRefresh.height() // 7
        spinner.setLineLength(height)
        spinner.setInnerRadius(height)
        spinner.setNumberOfLines(14)

    def _setupAiChatDock(self):
        """Setup AI Chat dock widget with embedded mode"""
        self._aiChat = AiChatDockWidget(self)

        # Setup context provider for commit window
        aiChatContextProvider = CommitContextProvider(
            self, parent=self)
        self._aiChat.chatWidget().setContextProvider(aiChatContextProvider)

        # Add dock widget to commit window
        self.addDockWidget(Qt.RightDockWidgetArea, self._aiChat)
        self._aiChat.hide()

    def _onChatClicked(self):
        """Toggle the AI chat dock visibility"""
        self._aiChat.setVisible(not self._aiChat.isVisible())
        if self._aiChat.isVisible():
            self._aiChat.chatWidget().contextPanel.setFocus()
        ApplicationBase.instance().trackFeatureUsage(
            "commit.toggle_chat", {
                "visible": self._aiChat.isVisible()
            }
        )

    def _loadLocalChanges(self):
        submodules = ApplicationBase.instance().settings().submodulesCache(Git.REPO_DIR)
        self._statusFetcher.fetch(submodules)
        self.ui.tbRefresh.setEnabled(False)
        self.ui.tbWDChanges.setEnabled(False)
        self.ui.spinnerUnstaged.start()
        logger.debug("Begin fetch status")

    def clear(self):
        self.clearModels()
        self._repoBranch.clear()
        self._branchMessage.clear()
        self._branchWidget.setVisible(False)
        self._outputBlocks.clear()
        self._currentTemplateFile = None

    def clearModels(self):
        self._filesModel.clear()
        self._stagedModel.clear()
        self._curFile = None
        self._curFileStatus = None

    def _onSubmoduleAvailable(self, submodules: List[str], fromCache: bool):
        if fromCache:
            return

        if "." in submodules:
            # do not reload for main repo
            submodules.remove(".")

        if not submodules:
            return

        self._updateAmendRepoLabelSetting()

        if self._statusFetcher.isRunning():
            self._statusFetcher.addTask(submodules)
        else:
            self._statusFetcher.fetch(submodules)

    def _onStatusAvailable(self, repoDir: str, fileList: List[Tuple[str, str, str]]):
        logger.debug("Status available %s -> %s", repoDir, fileList)
        ignoredUntrackedFiles = self._ignoredUntrackedFilesSet()
        hiddenDirs = self._ignoredDirectoriesSet()
        for status, file, oldFile in fileList:
            # `file` keeps the spelling git used, so compare paths through
            # normpath; only the display keeps git's separators.
            normalizedPath = os.path.normpath(file)
            if status[1] == "?":
                if normalizedPath in ignoredUntrackedFiles:
                    logger.debug("Ignore untracked file: %s", file)
                    continue
                isHidden = False
                for hiddenDir in hiddenDirs:
                    if normalizedPath.startswith(hiddenDir + os.sep):
                        logger.debug(
                            "Ignore untracked file in hidden directory: %s", file)
                        isHidden = True
                        break
                if isHidden:
                    continue

            if status[0] != " " and status[0] not in ["?", "!"]:
                self._stagedModel.addFile(file, repoDir, status[0], oldFile)
            if status[1] != " ":
                self._filesModel.addFile(file, repoDir, status[1])

        self._updateAmendCommitsIfNeeded()

    def _onBranchInfoAvailable(self, repoDir: str, branch: str):
        self._repoBranch.setdefault(repoDir, branch)

    def _onStatusFetchFinished(self):
        logger.debug("End fetch status")

        self.ui.spinnerUnstaged.stop()
        self.ui.tbRefresh.setEnabled(True)
        self.ui.tbWDChanges.setEnabled(True)

        # check if all branch in self._repoBranch are same
        branches = set(self._repoBranch.values())
        if len(branches) > 1:
            msg = self.tr("Inconsistent branches")
            self._branchMessage.setText(msg)
            self._branchWidget.setVisible(True)

            tooltip = self.tr("You have different branches in submodules:")
            for repoDir, branch in self._repoBranch.items():
                if not repoDir or repoDir == ".":
                    repoDir = "<main>"
                tooltip += "\n  {}: {}".format(repoDir, branch)
            self._branchMessage.setToolTip(tooltip)

        self._updateAmendCommitsIfNeeded()

    def _onSelectFileChanged(self, current: QModelIndex, previous: QModelIndex):
        self.ui.viewer.clear()
        if not current.isValid():
            return

        self._showIndexDiff(current)

    def _onStagedSelectFileChanged(self, current: QModelIndex, previous: QModelIndex):
        self.ui.viewer.clear()
        if not current.isValid():
            return

        file = self._stagedModel.data(current, Qt.DisplayRole)
        repoDir = self._stagedModel.data(
            current, StatusFileListModel.RepoDirRole)

        self._showDiff(file, repoDir, FileStatus.Staged)

    def _showIndexDiff(self, index: QModelIndex, fromStaged=False):
        model = self.ui.lvStaged.model() if fromStaged else self.ui.lvFiles.model()

        file = model.data(index, Qt.DisplayRole)
        repoDir = model.data(index, StatusFileListModel.RepoDirRole)

        if fromStaged:
            fileStatus = FileStatus.Staged
        elif model.data(index, StatusFileListModel.StatusCodeRole) in ["?", "!"]:
            fileStatus = FileStatus.Untracked
        else:
            fileStatus = FileStatus.Unstaged

        self._showDiff(file, repoDir, fileStatus)

    def _showDiff(self, file: str, repoDir: str, status: FileStatus):
        if file == self._curFile and status == self._curFileStatus:
            return

        self.ui.viewer.clear()
        self._diffFetcher.resetRow(0)

        if repoDir and repoDir != ".":
            self._diffFetcher.cwd = os.path.join(Git.REPO_DIR, repoDir)
            self._diffFetcher.repoDir = repoDir
        else:
            self._diffFetcher.cwd = Git.REPO_DIR
            self._diffFetcher.repoDir = None

        if status == FileStatus.Unstaged:
            sha1 = Git.LUC_SHA1
        elif status == FileStatus.Staged:
            sha1 = Git.LCC_SHA1
        else:
            sha1 = None

        self.ui.viewer.beginReading()
        self._curFile = file
        self._curFileStatus = status

        if status == FileStatus.Untracked and isDirectoryPath(file):
            # Mirror the log window: git cannot diff a directory, and no
            # content line we invented would be truthful, so the section
            # carries the path alone.
            # A previous file's fetch may still be running for this viewer.
            self._diffFetcher.cancel()
            self._diffSpinnerDelayTimer.stop()
            self.ui.spinnerDiff.stop()
            lineItems, _ = makeUntrackedDirectoryItems(file, 0)
            self._onDiffAvailable(lineItems, None)
            self.ui.viewer.endReading()
            return

        self._diffFetcher.fetch(sha1, [file], None)
        self._diffSpinnerDelayTimer.start(1000)

    def _onDiffAvailable(self, lineItems, fileItems):
        self.ui.viewer.appendLines(lineItems)

    def _onDiffFetchFinished(self, exitCode):
        self._diffSpinnerDelayTimer.stop()
        self.ui.spinnerDiff.stop()
        self.ui.viewer.endReading()

    def _onFileClicked(self, index: QModelIndex):
        self._showIndexDiff(index)

    def _onStagedFileClicked(self, index: QModelIndex):
        self._showIndexDiff(index, True)

    def _collectCommitActions(self, commitActions: List[CommitAction], filterActions: List[CommitAction], committedActions: List[CommitAction]):
        for action in commitActions:
            if not action.enabled:
                continue
            if not action.command:
                continue
            if action.condition == ActionCondition.AllCommitted:
                committedActions.append(action)
            else:
                filterActions.append(action)

    def _repoName(self):
        if not self._repoInfo or not self._repoInfo.repoUrl:
            return ApplicationBase.instance().repoName()

        repoUrl = self._repoInfo.repoUrl
        index = repoUrl.rfind('/')
        if index == -1:
            return repoUrl
        return repoUrl[index+1:]

    def _onCommitClicked(self):
        doc = self.ui.teMessage.document()
        if not doc.isEmpty() and not doc.isUndoAvailable():
            r = QMessageBox.question(
                self,
                self.tr("Confirm commit"),
                self.tr(
                    "You did not edit the message template. Do you want to use the template as commit message?"),
                QMessageBox.Yes | QMessageBox.No)
            if r == QMessageBox.No:
                self.ui.teMessage.setFocus()
                return

        if not self._checkMessage():
            return

        ApplicationBase.instance().trackFeatureUsage("commit.commit", {
            "runCommitActions": self.ui.cbRunAction.isChecked(),
            "amend": self.ui.cbAmend.isChecked(),
        })

        amend = self.ui.cbAmend.isChecked()
        message = self._filterMessage(
            self.ui.teMessage.toPlainText().strip())

        settings: Settings = ApplicationBase.instance().settings()

        if self.ui.cbRunAction.isChecked():
            actions = []
            self._committedActions = []

            self._collectCommitActions(
                settings.commitActions(self._repoName()),
                actions,
                self._committedActions)

            if settings.useGlobalCommitActions():
                self._collectCommitActions(
                    settings.globalCommitActions(),
                    actions,
                    self._committedActions)
        else:
            actions = []
            self._committedActions = []

        date = None
        if settings.useNtpTime():
            if not self._ntpDateTime:
                logger.warning("NTP time is not available, using local time")
            else:
                ntpDateTime = self._ntpDateTime.addMSecs(
                    self._ntpElapsed.elapsed())
                date = ntpDateTime.toString(Qt.ISODate)

        onlyMine = self.ui.cbOnlyMyCommits.isChecked()
        hasStagedFiles = self._stagedModel.rowCount() > 0

        submodules = {}
        for row in range(self._stagedModel.rowCount()):
            index = self._stagedModel.index(row, 0)
            repoDir = self._stagedModel.data(
                index, StatusFileListModel.RepoDirRole)
            submodules.setdefault(repoDir, (message, amend, actions, date))

        # If amending and no staged files, use selected amend commits
        if amend and not hasStagedFiles:
            for commitInfo in self._amendCommitsModel.getAmendCommits():
                submodules[commitInfo.repoDir] = (
                    message, amend, actions, date)

        # Fallback: amend to main repo if nothing else
        if amend and not submodules:
            if onlyMine and not hasStagedFiles:
                QMessageBox.information(
                    self,
                    self.tr("Nothing to amend"),
                    self.tr("No commits authored by you were found to amend."))
                return
            submodules[None] = (message, amend, actions, date)

        self.ui.progressBar.setRange(
            0, len(submodules) + len(self._committedActions))
        self.ui.progressBar.setValue(0)
        self.ui.teOutput.clear()
        self._updateCommitStatus(True)
        self.ui.stackedWidget.setCurrentWidget(self.ui.pageProgress)
        self._commitExecutor.submit(submodules, self._doCommit)

    def _checkMessage(self):
        if self.ui.cbAmend.isChecked() and self.ui.lvStaged.model().rowCount() > 0:
            return True

        if not self._isMessageValid():
            content = self.tr("Please enter a valid commit message.")
            message = self.ui.teMessage.toPlainText().strip()
            message = self._filterMessage(message)
            if not message:
                content += "\n" + self.tr("Commit message cannot be empty.")
            QMessageBox.critical(
                self,
                self.tr("Invalid commit message"),
                content,
                QMessageBox.Ok)
            return False

        return True

    def _isMessageValid(self):
        message = self.ui.teMessage.toPlainText().strip()
        if not message:
            return False

        message = self._filterMessage(message)
        if not message:
            return False

        # TODO: verify with template or other rules
        return True

    def _filterMessage(self, message: str):
        ignoreCommentLine = ApplicationBase.instance().settings().ignoreCommentLine()
        if not ignoreCommentLine:
            return message

        lines = message.splitlines()
        newMessage = ""
        for line in lines:
            if line.startswith("#"):
                continue
            newMessage += line + "\n"
        newMessage = newMessage.rstrip()

        return newMessage

    def _onStagedFilesChanged(self, parent: QModelIndex, first, last):
        self._updateCommitButtonState()

    def _updateCommitButtonState(self):
        hasStagedFiles = self._stagedModel.rowCount() > 0
        enabled = hasStagedFiles or self.ui.cbAmend.isChecked()
        self.ui.btnCommit.setEnabled(enabled)

        # The author filter only applies when no staged files define the
        # commit targets.
        self.ui.cbOnlyMyCommits.setVisible(not hasStagedFiles)

        # do not enable generate button if it is running
        if not self.ui.btnCancelGen.isVisible():
            self.ui.btnGenMessage.setEnabled(hasStagedFiles)

        self.ui.btnCodeReview.setEnabled(hasStagedFiles)

    def _doCommit(self, submodule: str, userData: Tuple[str, bool, list, str], cancelEvent: CancelEvent):
        amend = userData[1]
        message = userData[0]

        actions: List[CommitAction] = userData[2]
        date = userData[3]

        repoDir = fullRepoDir(submodule)
        out, error = Git.commit(message, amend, repoDir, date=date)
        if cancelEvent.isSet():
            return

        self._updateCommitProgress(submodule, out, error, not actions)
        if not actions:
            return

        out, error = None, None
        for action in actions:
            if cancelEvent.isSet():
                return
            self._runCommitAction(submodule, action, cancelEvent)

    def _collectSectionFiles(self, view: QListView, filter: Callable = None):
        indexes = view.selectionModel().selectedRows()
        if not indexes:
            return {}

        model = view.model()
        submoduleFiles = {}
        for index in indexes:
            if filter and filter(model, index):
                continue
            file = model.data(index, Qt.DisplayRole)
            repoDir = model.data(
                index, StatusFileListModel.RepoDirRole)
            submoduleFiles.setdefault(repoDir, []).append(file)

        return submoduleFiles

    @staticmethod
    def _isFileIgnored(file: str, extsToExclude: List[str] = []):
        if not extsToExclude:
            return False

        lowerFile = file.lower()
        for ext in extsToExclude:
            if lowerFile.endswith(ext.lower()):
                return True

        return False

    def _collectModelFiles(self, model: QAbstractListModel, extsToExclude=[]):
        submoduleFiles = {}
        for row in range(model.rowCount()):
            index = model.index(row, 0)
            file = model.data(index, Qt.DisplayRole)
            if CommitWindow._isFileIgnored(file, extsToExclude):
                continue
            repoDir = model.data(
                index, StatusFileListModel.RepoDirRole)
            submoduleFiles.setdefault(repoDir, []).append(file)

        return submoduleFiles

    def _updateSubmoduleFiles(self, submoduleFiles: Dict[str, List[str]], model: QAbstractListModel):
        for row in range(model.rowCount()):
            index = model.index(row, 0)
            repoDir = model.data(
                index, StatusFileListModel.RepoDirRole)
            if repoDir not in submoduleFiles:
                submoduleFiles[repoDir] = []

    def _onUnstageClicked(self):
        ApplicationBase.instance().trackFeatureUsage("commit.unstage")
        submoduleFiles = self._collectSectionFiles(self.ui.lvStaged)
        if not submoduleFiles:
            return

        self._updateSubmoduleFiles(submoduleFiles, self.ui.lvFiles.model())
        self._updateSubmoduleFiles(submoduleFiles, self.ui.lvStaged.model())

        self._blockUI()
        self.ui.spinnerUnstaged.start()
        self._submoduleExecutor.submit(submoduleFiles, self._doUnstage)
        self.clearModels()

    def _onUnstageAllClicked(self):
        ApplicationBase.instance().trackFeatureUsage("commit.unstage_all")
        submoduleFiles = self._collectModelFiles(self.ui.lvStaged.model())
        if not submoduleFiles:
            return

        self._updateSubmoduleFiles(submoduleFiles, self.ui.lvFiles.model())

        self._blockUI()
        self.ui.spinnerUnstaged.start()
        self._submoduleExecutor.submit(submoduleFiles, self._doUnstage)
        self.clearModels()

    def _onStageClicked(self):
        ApplicationBase.instance().trackFeatureUsage("commit.stage")
        submoduleFiles = self._collectSectionFiles(self.ui.lvFiles)
        if not submoduleFiles:
            return

        self._updateSubmoduleFiles(submoduleFiles, self.ui.lvFiles.model())
        self._updateSubmoduleFiles(submoduleFiles, self.ui.lvStaged.model())

        self._blockUI()
        self.ui.spinnerUnstaged.start()
        self._submoduleExecutor.submit(submoduleFiles, self._doStage)
        self.clearModels()

    def _onStageAllClicked(self):
        ApplicationBase.instance().trackFeatureUsage("commit.stage_all")
        submoduleFiles = self._collectModelFiles(self.ui.lvFiles.model())
        if not submoduleFiles:
            return

        self._updateSubmoduleFiles(submoduleFiles, self.ui.lvStaged.model())

        self._blockUI()
        self.ui.spinnerUnstaged.start()
        self._submoduleExecutor.submit(submoduleFiles, self._doStage)
        self.clearModels()

    def _doUnstage(self, submodule: str, files: List[str], cancelEvent: CancelEvent):
        ApplicationBase.instance().trackFeatureUsage("commit.unstage")
        repoDir = fullRepoDir(submodule)
        if files:
            repoFiles = [toSubmodulePath(submodule, file) for file in files]
            error, _ = Git.restoreStagedFiles(repoDir, repoFiles)
            if error:
                ApplicationBase.instance().postEvent(self, GitErrorEvent(error))
        self._statusFetcher.fetchStatus(submodule, cancelEvent)

    def _doStage(self, submodule: str, files: List[str], cancelEvent: CancelEvent):
        repoDir = fullRepoDir(submodule)
        if files:
            repoFiles = [toSubmodulePath(submodule, file) for file in files]
            error = Git.addFiles(repoDir, repoFiles)
            if error:
                ApplicationBase.instance().postEvent(self, GitErrorEvent(error))
        self._statusFetcher.fetchStatus(submodule, cancelEvent)

    def _onNonUITaskFinished(self):
        self._blockUI(False)
        self.ui.spinnerUnstaged.stop()
        self._updateAmendCommitsIfNeeded()

    def _onAmendDetectFinished(self):
        """Called when amend commit detection completes"""
        commits = self._amendDetectionResults
        mainCommit = None
        if commits:
            mainCommit = self._selectAmendAnchor(commits)

            ApplicationBase.instance().postEvent(
                self, TemplateReadyEvent(mainCommit.body, True))

        hasStagedFiles = self._stagedModel.rowCount() > 0

        # The commit message is shared by all amended repositories, so keep
        # only the commits belonging to the selected change.
        if not hasStagedFiles and commits:
            commits = [c for c in commits if c.subject == mainCommit.subject]

        # Determine if unchecking is allowed
        allowUncheck = not hasStagedFiles and len(commits) > 1

        # Update model with commits
        self._amendCommitsModel.setAllowUncheck(allowUncheck)
        self._amendCommitsModel.setCommits(commits)
        self._updateAmendHintText(len(commits), allowUncheck)

    def _selectAmendAnchor(self, commits: List[AmendCommitInfo]) -> AmendCommitInfo:
        if self._amendDetectOnlyMine:
            # Amend the newest change; on a tie prefer the main repository.
            return max(commits,
                       key=lambda c: (c.timestamp, self._isMainRepoDir(c.repoDir)))

        for commit in commits:
            if self._isMainRepoDir(commit.repoDir):
                return commit

        return commits[0]

    @staticmethod
    def _isMainRepoDir(repoDir: str):
        return not repoDir or repoDir == "."

    def _updateAmendHintText(self, commitCount: int, allowUncheck: bool):
        baseText = self.tr("Amending commits")

        if allowUncheck:
            hintText = self.tr("{0} (uncheck to skip):").format(baseText)
        else:
            hintText = self.tr("{0}:").format(baseText)

        self.ui.lbAmendHint.setText(hintText)

    def _blockUI(self, blocked=True):
        self.ui.tbUnstage.setEnabled(not blocked)
        self.ui.tbUnstageAll.setEnabled(not blocked)
        self.ui.tbStage.setEnabled(not blocked)
        self.ui.tbStageAll.setEnabled(not blocked)
        self.ui.tbRefresh.setEnabled(not blocked)
        self.ui.cbAmend.setEnabled(not blocked)
        self.ui.cbOnlyMyCommits.setEnabled(
            not blocked and self.ui.cbAmend.isChecked())

    def event(self, evt: QEvent):
        if evt.type() == GitErrorEvent.Type:
            # TODO: merge the same error and report at end
            QMessageBox.critical(
                self,
                self.tr("Git Error"),
                evt.error,
                QMessageBox.Ok)
            return True

        if evt.type() == RepoInfoEvent.Type:
            self._repoInfo = evt.info
            self._commiterLabel.setText("{} <{}>".format(
                self._repoInfo.userName, self._repoInfo.userEmail))
            self._branchLabel.setText(self._repoInfo.branch)
            return True

        if evt.type() == TemplateReadyEvent.Type:
            doc = self.ui.teMessage.document()
            if evt.templateFile is not None:
                self._currentTemplateFile = evt.templateFile

            if evt.updateMessage:
                if self._canUpdateMessage():
                    self.replaceMessage(evt.template)
            elif evt.template and not doc.isUndoAvailable() and not doc.isRedoAvailable():
                # only set template if user has not modified the message
                self.ui.teMessage.setPlainText(evt.template)

            return True

        if evt.type() == UpdateCommitProgressEvent.Type:
            self._handleUpdateCommitProgress(
                evt.submodule, evt.out, evt.error, evt.updateProgress, evt.action)
            return True

        if evt.type() == FileRestoreEvent.Type:
            self._handleFileRestoreEvent(evt.submodule, evt.files, evt.error)
            return True

        if evt.type() == FileDeleteEvent.Type:
            self._handleFileDeleteEvent(evt.submodule, evt.files, evt.error)
            return True

        if evt.type() == NtpDateTimeReadyEvent.Type:
            self._handleNtpDateTimeReadyEvent(
                evt.ntpDateTime, evt.localDateTime)
            return True

        if evt.type() == AmendCommitDetectedEvent.Type:
            self._handleAmendCommitDetectedEvent(evt.commitInfo)
            return True

        return super().event(evt)

    def _addBlock(self, key: str, title: str):
        cursor = self.ui.teOutput.textCursor()
        cursor.movePosition(QTextCursor.End)
        cursor.insertBlock()

        blockFmt = QTextBlockFormat()
        blockFmt.topMargin = 8

        charFmt = QTextCharFormat()
        charFmt.setBackground(
            ApplicationBase.instance().colorSchema().RepoTagBg)
        charFmt.setForeground(
            ApplicationBase.instance().colorSchema().RepoTagFg)

        cursor.setBlockFormat(blockFmt)
        cursor.insertText(f"{title}\n", charFmt)
        self._outputBlocks[key] = cursor.position()
        cursor.setCharFormat(QTextCharFormat())
        self.ui.teOutput.setTextCursor(cursor)

    def _updateBlockOutput(self, repoName: str, content: str, isError: bool = False, action: str = None):
        cursor = self.ui.teOutput.textCursor()
        blockKey = f"{repoName}.{action}" if action else repoName
        pos = self._outputBlocks.get(blockKey)
        if pos is None:
            if action:
                title = self.tr("Action: ") + action + f" ({repoName})"
            else:
                title = self.tr("Repo: ") + repoName

            self._addBlock(blockKey, title)
            pos = self._outputBlocks[blockKey]

        if not content:
            return

        cursor.setPosition(pos)
        cursor.movePosition(QTextCursor.EndOfBlock)
        format = QTextCharFormat()
        if isError:
            format.setForeground(
                ApplicationBase.instance().colorSchema().ErrorText)
        cursor.insertText(content if content.endswith("\n")
                          else (content + "\n"), format)
        cursor.setCharFormat(QTextCharFormat())
        self._outputBlocks[blockKey] = cursor.position()
        self.ui.teOutput.setTextCursor(cursor)
        self.ui.teOutput.ensureCursorVisible()

    def _handleUpdateCommitProgress(self, submodule: str, out: str, error: str, updateProgress: bool = True, action: str = None):
        if updateProgress:
            self.ui.progressBar.setValue(self.ui.progressBar.value() + 1)

        if not submodule or submodule == ".":
            repoName = "<main>"
        else:
            repoName = submodule

        if out:
            self._updateBlockOutput(repoName, out, False, action)
        if error:
            self._updateBlockOutput(repoName, error, True, action)

        if not out and not error:
            # add title only
            self._updateBlockOutput(repoName, "", False, action)

    def _handleAmendCommitDetectedEvent(self, commitInfo: AmendCommitInfo):
        """Handle single commit detected from worker thread"""
        if commitInfo:
            self._amendDetectionResults.append(commitInfo)

    def reloadLocalChanges(self):
        self._statusFetcher.cancel()
        self.clear()
        self._loadLocalChanges()
        self._updateAmendCommitsIfNeeded()

    def _setupWDMenu(self):
        self._wdMenu = QMenu(self)
        self._acShowUntrackedFiles = self._wdMenu.addAction(
            self.tr("Show untracked files"),
            self._onShowUntrackedFiles)
        self._acShowUntrackedFiles.setCheckable(True)

        settings = ApplicationBase.instance().settings()
        checked = settings.showUntrackedFiles()
        self._acShowUntrackedFiles.setChecked(checked)
        self._statusFetcher.setShowUntrackedFiles(checked)

        self._acShowIgnoredFiles = self._wdMenu.addAction(
            self.tr("Show ignored files"),
            self._onShowIgnoredFiles)
        self._acShowIgnoredFiles.setCheckable(True)

        checked = settings.showIgnoredFiles()
        self._acShowIgnoredFiles.setChecked(checked)
        self._statusFetcher.setShowIgnoredFiles(checked)

        self._wdMenu.addSeparator()
        self._hiddenUntrackedMenu = QMenu(self)
        self._hiddenUntrackedMenu.setTitle(self.tr("Hidden untracked files"))
        self._hiddenUntrackedMenu.aboutToShow.connect(
            self._updateHiddenUntrackedMenu)
        self._wdMenu.addMenu(self._hiddenUntrackedMenu)

        self._hiddenDirectoryMenu = QMenu(self)
        self._hiddenDirectoryMenu.setTitle(self.tr("Hidden directories"))
        self._hiddenDirectoryMenu.aboutToShow.connect(
            self._updateHiddenDirectoryMenu)
        self._wdMenu.addMenu(self._hiddenDirectoryMenu)

        self.ui.tbWDChanges.setMenu(self._wdMenu)

    def _setupTemplateMenu(self):
        """Setup template management menu button"""
        self._templateMenu = QMenu(self)
        self._templateMenu.aboutToShow.connect(self._updateTemplateMenuItems)
        self.ui.tbTemplate.setMenu(self._templateMenu)

    def _onShowUntrackedFiles(self):
        checked = self._acShowUntrackedFiles.isChecked()
        self._statusFetcher.setShowUntrackedFiles(checked)
        ApplicationBase.instance().settings().setShowUntrackedFiles(checked)
        self.reloadLocalChanges()

    def _onShowIgnoredFiles(self):
        checked = self._acShowIgnoredFiles.isChecked()
        self._statusFetcher.setShowIgnoredFiles(checked)
        ApplicationBase.instance().settings().setShowIgnoredFiles(checked)
        self.reloadLocalChanges()

    def _updateHiddenUntrackedMenu(self):
        self._hiddenUntrackedMenu.clear()
        entries = self._getHiddenUntrackedEntries()
        if not entries:
            action = self._hiddenUntrackedMenu.addAction(
                self.tr("(No hidden files)"))
            action.setEnabled(False)
            return

        maxItems = 20
        visibleEntries = entries[:maxItems]
        for file in visibleEntries:
            action = self._hiddenUntrackedMenu.addAction(file)
            action.triggered.connect(
                lambda checked, f=file: self._onShowHiddenUntrackedFile(f))

        if len(entries) > maxItems:
            remaining = len(entries) - maxItems
            moreAction = self._hiddenUntrackedMenu.addAction(
                self.tr("... and {} more").format(remaining))
            moreAction.setEnabled(False)

        self._hiddenUntrackedMenu.addSeparator()
        self._hiddenUntrackedMenu.addAction(
            self.tr("Show all hidden untracked files"),
            self._onShowAllHiddenUntrackedFiles)

    def _onShowHiddenUntrackedFile(self, file: str):
        files = self._ignoredUntrackedFilesSet()
        normalizedFile = os.path.normpath(file)
        if normalizedFile in files:
            files.remove(normalizedFile)
            self._saveIgnoredUntrackedFiles(files)
            self.reloadLocalChanges()
        ApplicationBase.instance().trackFeatureUsage(
            "commit.show_untracked_file")

    def _onShowAllHiddenUntrackedFiles(self):
        self._saveIgnoredUntrackedFiles(set())
        self.reloadLocalChanges()
        ApplicationBase.instance().trackFeatureUsage(
            "commit.show_all_untracked_files")

    def _onShowHiddenDirectory(self, directory: str):
        """Show a specific hidden directory."""
        directories = self._ignoredDirectoriesSet()
        normalizedDir = os.path.normpath(directory)
        if normalizedDir in directories:
            directories.remove(normalizedDir)
            self._saveIgnoredDirectories(directories)
            self.reloadLocalChanges()
        ApplicationBase.instance().trackFeatureUsage(
            "commit.show_directory")

    def _onShowAllHiddenDirectories(self):
        """Show all hidden directories."""
        self._saveIgnoredDirectories(set())
        self.reloadLocalChanges()
        ApplicationBase.instance().trackFeatureUsage(
            "commit.show_all_directories")

    def _updateHiddenDirectoryMenu(self):
        """Update the hidden directories menu."""
        self._hiddenDirectoryMenu.clear()
        entries = self._getHiddenDirectoryEntries()
        if not entries:
            action = self._hiddenDirectoryMenu.addAction(
                self.tr("(No hidden directories)"))
            action.setEnabled(False)
            return

        maxItems = 20
        visibleEntries = entries[:maxItems]
        for directory in visibleEntries:
            action = self._hiddenDirectoryMenu.addAction(directory)
            action.triggered.connect(
                lambda checked, d=directory: self._onShowHiddenDirectory(d))

        if len(entries) > maxItems:
            remaining = len(entries) - maxItems
            moreAction = self._hiddenDirectoryMenu.addAction(
                self.tr("... and {} more").format(remaining))
            moreAction.setEnabled(False)

        self._hiddenDirectoryMenu.addSeparator()
        self._hiddenDirectoryMenu.addAction(
            self.tr("Show all hidden directories"),
            self._onShowAllHiddenDirectories)

    def _onHideDirectory(self):
        """Hide a selected directory."""
        ApplicationBase.instance().trackFeatureUsage("commit.hide_directory")
        # This will be called from context menu on a selected file
        # We need to extract the directory from the file path
        listView: QListView = self._acHideDirectory.data()
        indexes = listView.selectedIndexes()
        if not indexes:
            return

        # Get the directory from the first selected file
        model = listView.model()
        index = indexes[0]
        fileName = model.data(index, Qt.DisplayRole)

        # Get the directory part of the file path
        dirPath = os.path.dirname(fileName)
        if not dirPath:
            # If no directory (file at root), use the filename as directory
            # For now, we'll just return
            return

        directories = self._ignoredDirectoriesSet()
        directories.add(os.path.normpath(dirPath))
        self._saveIgnoredDirectories(directories)
        self.reloadLocalChanges()

    def _updateTemplateMenuItems(self):
        """Populate template menu with available templates and management options"""
        self._templateMenu.clear()
        useTemplateAction = self._templateMenu.addAction(
            self.tr("Generate using Template"))
        useTemplateAction.setCheckable(True)
        settings = ApplicationBase.instance().settings()
        useTemplateAction.setChecked(settings.useTemplateForAi())
        useTemplateAction.toggled.connect(self._onUseTemplateForAiToggled)
        self._templateMenu.addSeparator()
        templates = loadTemplates()

        # Add template selection actions
        if templates:
            for template in templates:
                displayName = template.name
                if template.scope == TemplateScope.Global:
                    displayName = self.tr("{} (Global)").format(template.name)
                elif template.scope == TemplateScope.Local:
                    displayName = self.tr("{} (Local)").format(template.name)
                action = self._templateMenu.addAction(displayName)
                action.setCheckable(True)
                if pathsEqual(self._currentTemplateFile, template.path):
                    action.setChecked(True)
                action.triggered.connect(
                    lambda checked, p=template.path, n=template.name: self._onSelectTemplate(p, n))
            self._templateMenu.addSeparator()
        else:
            noTemplateAction = self._templateMenu.addAction(
                self.tr("(No templates)"))
            noTemplateAction.setEnabled(False)
            self._templateMenu.addSeparator()

        # Add management options
        self._templateMenu.addAction(
            self.tr("Manage Templates..."),
            self._onManageTemplates)

    def _onSelectTemplate(self, templatePath: str, templateName: str):
        """Select a template and load its content"""
        try:
            settings = ApplicationBase.instance().settings()
            settings.setDefaultTemplateFile(templatePath)
            self._currentTemplateFile = templatePath
            with open(templatePath, "r", encoding="utf-8") as f:
                template = f.read().rstrip()
            if template:
                # Use setPlainText to avoid undo history
                self.ui.teMessage.setPlainText(template)
                self.ui.teMessage.moveCursor(QTextCursor.End)

            logger.info(f"Selected template: {templateName}")
        except Exception as e:
            logger.error(f"Error selecting template: {e}")
            QMessageBox.critical(
                self,
                self.tr("Error"),
                self.tr("Error selecting template: {}").format(str(e)))

    def _onUseTemplateForAiToggled(self, checked: bool):
        app = ApplicationBase.instance()
        app.settings().setUseTemplateForAi(checked)

    def _onManageTemplates(self):
        """Open template management dialog"""
        dialog = TemplateManageDialog(self._currentTemplateFile, self)
        dialog.exec()
        app = ApplicationBase.instance()
        app.trackFeatureUsage("commit.manage_templates")

    def _fetchRepoInfo(self, submodule: str, userData: any, cancelEvent: CancelEvent):
        templateFile = userData
        if cancelEvent.isSet():
            return

        if not templateFile or not os.path.exists(templateFile):
            templateFile = Git.getConfigValue("commit.template", False)
            if cancelEvent.isSet():
                return
            if not templateFile or not os.path.exists(templateFile):
                templateFile = None

        resolvedTemplateFile = ""
        template = None
        if templateFile:
            try:
                with open(templateFile, "r", encoding="utf-8") as f:
                    template = f.read().rstrip()
                if cancelEvent.isSet():
                    return
                resolvedTemplateFile = os.path.realpath(templateFile)
            except (OSError, IOError):
                pass

        ApplicationBase.instance().postEvent(self, TemplateReadyEvent(
            template, templateFile=resolvedTemplateFile))

        info = RepoInfo()
        info.userName = Git.userName()
        if cancelEvent.isSet():
            return

        info.userEmail = Git.userEmail()
        if cancelEvent.isSet():
            return

        info.branch = Git.activeBranch()
        if cancelEvent.isSet():
            return

        info.repoUrl = Git.repoUrl()
        if cancelEvent.isSet():
            return

        ApplicationBase.instance().postEvent(self, RepoInfoEvent(info))

        dt = getNtpDateTime()
        localDt = QDateTime.currentDateTime()
        if cancelEvent.isSet():
            return

        if dt is not None:
            ApplicationBase.instance().postEvent(
                self, NtpDateTimeReadyEvent(dt, localDt))

    def _setupStatusBar(self):
        widget = QWidget(self)
        hbox = QHBoxLayout(widget)
        hbox.setContentsMargins(0, 0, 0, 0)
        hbox.setSpacing(3)
        hbox.addWidget(QLabel(self.tr("Committer:")))
        self._commiterLabel = QLabel(widget)
        hbox.addWidget(self._commiterLabel)
        self.ui.statusbar.addPermanentWidget(widget)

        widget = QWidget(self)
        hbox = QHBoxLayout(widget)
        hbox.setContentsMargins(0, 0, 0, 0)
        hbox.setSpacing(3)
        hbox.addWidget(QLabel(self.tr("Branch:")))
        self._branchLabel = QLabel(widget)
        hbox.addWidget(self._branchLabel)
        self.ui.statusbar.addPermanentWidget(widget)

        self._branchWidget = QWidget(self)
        hbox = QHBoxLayout(self._branchWidget)
        hbox.setContentsMargins(0, 0, 0, 0)
        hbox.setSpacing(3)
        warningIcon = ColoredIconLabel(self)
        warningIcon.setIcon(
            QIcon(dataDirPath() + "/icons/warning.svg"), "ErrorText")
        hbox.addWidget(warningIcon)

        self._branchMessage = ColoredLabel("ErrorText", self)
        hbox.addWidget(self._branchMessage)

        self.ui.statusbar.addWidget(self._branchWidget)
        self._branchWidget.setVisible(False)

        self._ntpDateTimeLabel = ColoredLabel("ErrorText", self)
        self.ui.statusbar.addWidget(self._ntpDateTimeLabel)
        self._ntpDateTimeLabel.setVisible(False)

    def isMaximizedByDefault(self):
        return False

    def restoreState(self):
        if not super().restoreState():
            return False

        sett = ApplicationBase.instance().settings()
        state = sett.getSplitterState("cw.splitterMain")
        if state:
            self.ui.splitterMain.restoreState(state)

        state = sett.getSplitterState("cw.splitterLeft")
        if state:
            self.ui.splitterLeft.restoreState(state)

        state = sett.getSplitterState("cw.splitterRight")
        if state:
            self.ui.splitterRight.restoreState(state)

        return True

    def saveState(self):
        if not super().saveState():
            return False

        sett = ApplicationBase.instance().settings()

        sett.saveSplitterState(
            "cw.splitterLeft", self.ui.splitterLeft.saveState())
        sett.saveSplitterState(
            "cw.splitterRight", self.ui.splitterRight.saveState())
        sett.saveSplitterState(
            "cw.splitterMain", self.ui.splitterMain.saveState())

        return True

    def _onOptionsClicked(self):
        preferences = Preferences(ApplicationBase.instance().settings(), self)
        preferences.ui.tabWidget.setCurrentWidget(
            preferences.ui.tabCommitMessage)
        preferences.exec()

    def _onCommitFinished(self):
        # we're not really done yet
        if self._committedActions:
            submodules = {None: self._committedActions}
            self._committedActions = []
            self._commitExecutor.submit(submodules, self._runCommittedAction)
            return

        self._outputBlocks.clear()
        if self.ui.cbAmend.isChecked():
            self.ui.cbAmend.setChecked(False)
        self.reloadLocalChanges()
        self._updateCommitStatus(False)
        ApplicationBase.instance().postEvent(
            ApplicationBase.instance(), LocalChangesCommittedEvent())

    def _updateCommitProgress(self, submodule, out: str, error: str, updateProgress=True, action: str = None):
        ApplicationBase.instance().postEvent(self, UpdateCommitProgressEvent(
            submodule, out, error, updateProgress, action))

    def _updateCommitStatus(self, isRunning: bool):
        text = self.tr("&Abort") if isRunning else self.tr("&Back")
        self.ui.btnAction.setText(text)

        text = self.tr("Working on commit...") if isRunning else self.tr(
            "Commit finished")
        self.ui.lbStatus.setText(text)

    def _onCommitActionClicked(self):
        if self._commitExecutor.isRunning():
            self._commitExecutor.cancel()
            self._committedActions.clear()
            self._updateCommitStatus(False)
            self.ui.lbStatus.setText(self.tr("Commit aborted"))
        else:
            self.ui.stackedWidget.setCurrentWidget(self.ui.pageMessage)
            self.ui.teMessage.setFocus()
            btnCommit = self.ui.btnCommit
            if not btnCommit.isEnabled():
                btnCommit.setAttribute(Qt.WA_UnderMouse, False)

    def _runCommitAction(self, submodule: str, action: CommitAction, cancelEvent: CancelEvent):
        if action.condition == ActionCondition.MainRepoOnly:
            # not main repo, ignore it
            if not (not submodule or submodule == "."):
                return

        repoDir = fullRepoDir(submodule)

        def _quote(path):
            if " " in path:
                return '"' + path + '"'
            return path

        args = _quote(action.command)
        if action.args:
            args += " " + action.args

        # Update status as soon as we start the action
        self._updateCommitProgress(submodule, None, None, False, args)

        eventLoop = QEventLoop()
        runner = ActionRunner()

        def _update(data: bytes, isError: bool):
            if cancelEvent.isSet():
                runner.cancel()
                return

            if isError:
                self._updateCommitProgress(
                    submodule, None, data.decode("utf-8"), False, args)
            else:
                self._updateCommitProgress(
                    submodule, data.decode("utf-8"), None, False, args)

        runner.stdoutAvailable.connect(lambda data: _update(data, False))
        runner.stderrAvailable.connect(lambda data: _update(data, True))
        runner.finished.connect(eventLoop.quit)
        runner.run(args, repoDir)
        eventLoop.exec()

        self._updateCommitProgress(submodule, None, None, True, args)

    def _runCommittedAction(self, submodule: str, actions: List[CommitAction], cancelEvent: CancelEvent):
        for action in actions:
            if cancelEvent and cancelEvent.isSet():
                return
            self._runCommitAction(submodule, action, cancelEvent)

    def _doFilterFiles(self, model: QSortFilterProxyModel, text: str, flags: FindFlags):
        caseSensitive = Qt.CaseInsensitive
        if flags & FindFlags.CaseSenitively:
            caseSensitive = Qt.CaseSensitive
        model.setFilterCaseSensitivity(caseSensitive)

        if not (flags & FindFlags.UseRegExp):
            text = re.escape(text)
        if (flags & FindFlags.WholeWords):
            text = r"\b" + text + r"\b"
        model.setFilterRegularExpression(text)

    def _onFilterFilesChanged(self, text: str):
        model: QSortFilterProxyModel = self.ui.lvFiles.model()
        flags = self.ui.leFilterFiles.findFlags
        self._doFilterFiles(model, text, flags)

        ApplicationBase.instance().trackFeatureUsage("commit.filter_files", {
            "caseSensitive": bool(flags & FindFlags.CaseSenitively),
            "wholeWords": bool(flags & FindFlags.WholeWords),
            "useRegExp": bool(flags & FindFlags.UseRegExp),
        })

    def _onFilterFilesFlagsChanged(self, flags: FindFlags):
        self._onFilterFilesChanged(self.ui.leFilterFiles.text())

    def _onFilterStagedChanged(self, text: str):
        model: QSortFilterProxyModel = self.ui.lvStaged.model()
        flags = self.ui.leFilterStaged.findFlags
        self._doFilterFiles(model, text, flags)

        ApplicationBase.instance().trackFeatureUsage("commit.filter_staged", {
            "caseSensitive": bool(flags & FindFlags.CaseSenitively),
            "wholeWords": bool(flags & FindFlags.WholeWords),
            "useRegExp": bool(flags & FindFlags.UseRegExp),
        })

    def _onFilterStagedFlagsChanged(self, flags: FindFlags):
        self._onFilterStagedChanged(self.ui.leFilterStaged.text())

    def _onFilesDoubleClicked(self, index: QModelIndex):
        statusCode = index.data(StatusFileListModel.StatusCodeRole)
        if statusCode in ["?", "!"]:
            fileStatus = FileStatus.Untracked
        else:
            fileStatus = FileStatus.Unstaged
        self._runDiffTool(index, fileStatus)

    def _onStagedDoubleClicked(self, index: QModelIndex):
        self._runDiffTool(index, FileStatus.Staged)

    def _runDiffTool(self, index: QModelIndex, fileStatus: FileStatus):
        if not index.isValid():
            return

        submodule = index.data(StatusFileListModel.RepoDirRole)
        file = toSubmodulePath(submodule, index.data(Qt.DisplayRole))

        tool = DiffView.diffToolForFile(file)

        args = ["difftool", "--no-prompt"]
        if fileStatus == FileStatus.Unstaged:
            pass
        elif fileStatus == FileStatus.Staged:
            args.append("--cached")
        else:
            args.append("--no-index")
            args.append("/dev/null")

        if tool:
            args.append("--tool={}".format(tool))

        args.append("--")
        args.append(file)

        repoDir = fullRepoDir(submodule)
        try:
            process = Git.run(args, repoDir=repoDir)
        except Exception as e:
            QMessageBox.critical(
                self,
                self.tr("Run External Diff Tool Error"),
                str(e),
                QMessageBox.Ok)

    def _onGenMessageClicked(self):
        settings = ApplicationBase.instance().settings()
        exts = settings.aiExcludedFileExtensions()
        submoduleFiles = self._collectModelFiles(self._stagedModel, exts)
        if not submoduleFiles:
            return

        ApplicationBase.instance().trackFeatureUsage(
            "commit.ai_gen", {
                "useTemplate": settings.useTemplateForAi()
            })

        self.ui.btnGenMessage.hide()
        self.ui.btnCancelGen.show()
        self.ui.btnRefineMsg.setEnabled(False)
        if settings.useTemplateForAi():
            template = self._loadSelectedTemplateForAi()
            if template is None:
                self._restoreAiMessageButtons()
                return
            self._aiMessage.generate(submoduleFiles, template, True)
        else:
            self._aiMessage.generate(submoduleFiles)
        logger.debug("Begin generate commit message")

    def _loadSelectedTemplateForAi(self):
        if not self._currentTemplateFile:
            QMessageBox.information(
                self,
                self.tr("Commit Template"),
                self.tr("Please select a commit template first."))
            return None

        try:
            with open(self._currentTemplateFile, "r", encoding="utf-8") as f:
                template = f.read().rstrip()
        except Exception as e:
            logger.error(f"Error reading template: {e}")
            QMessageBox.critical(
                self,
                self.tr("Error"),
                self.tr("Error reading template: {}").format(str(e)))
            return None

        if not template:
            QMessageBox.information(
                self,
                self.tr("Commit Template"),
                self.tr("The selected template is empty."))
            return None

        return template

    def _onRefineMessageClicked(self):
        self.ui.btnRefineMsg.hide()
        self.ui.btnCancelGen.show()
        self.ui.btnGenMessage.setEnabled(False)

        ApplicationBase.instance().trackFeatureUsage("commit.ai_refine")
        self._aiMessage.refine(self.ui.teMessage.toPlainText().strip())
        logger.debug("Begin refine commit message")

    def _collectStagedRepos(self):
        model = self.ui.lvStaged.model()
        submodules = set()
        for row in range(model.rowCount()):
            index = model.index(row, 0)
            repoDir = model.data(
                index, StatusFileListModel.RepoDirRole)
            submodules.add(repoDir)

        return submodules

    def _restoreAiMessageButtons(self):
        self.ui.btnCancelGen.hide()
        if self.ui.btnGenMessage.isHidden():
            self.ui.btnGenMessage.show()
            doc = self.ui.teMessage.document()
            isEmpty = doc.isEmpty() or not doc.toPlainText().strip()
            self.ui.btnRefineMsg.setEnabled(not isEmpty)
        else:
            self.ui.btnGenMessage.setEnabled(self._stagedModel.rowCount() > 0)
            self.ui.btnRefineMsg.show()

    def _onAiMessageAvailable(self, message: str):
        self._restoreAiMessageButtons()
        if not message:
            logger.debug("No message generated")
            return

        oldMessage = self.ui.teMessage.toPlainText().strip()
        if oldMessage == message:
            return

        self.replaceMessage(message)

    def _onAiMessageError(self, message: str):
        self._restoreAiMessageButtons()
        logger.debug("AI message error: %s", message)
        QMessageBox.critical(
            self,
            self.tr("AI Message Generation Error"),
            message,
            QMessageBox.Ok
        )

    def replaceMessage(self, message: str):
        cursor = self.ui.teMessage.textCursor()
        cursor.beginEditBlock()
        cursor.select(QTextCursor.Document)
        cursor.insertText(message)
        cursor.endEditBlock()
        self.ui.teMessage.moveCursor(QTextCursor.End)

    def _onCancelGenMessageClicked(self):
        self._aiMessage.cancel()
        self._restoreAiMessageButtons()

    def _onShowCommitClicked(self):
        ApplicationBase.instance().postEvent(
            ApplicationBase.instance(), ShowCommitEvent(None))

    def _onCodeReviewClicked(self):
        exts = ApplicationBase.instance().settings().aiExcludedFileExtensions()
        submoduleFiles = self._collectModelFiles(self._stagedModel, exts)
        if not submoduleFiles:
            return

        ApplicationBase.instance().trackFeatureUsage("commit.ai_cr")

        chat = self._aiChat.chatWidget()
        if chat.isBusyForCodeReview():
            msg = QMessageBox(self)
            msg.setIcon(QMessageBox.Warning)
            msg.setWindowTitle(self.tr("Code Review"))
            msg.setText(self.tr("AI chat is busy."))
            msg.setInformativeText(self.tr(
                "The chat is currently generating a response or waiting for a tool confirmation.\n\n"
                "To avoid interrupting it, you can run the review in the standalone window instead."))

            btnStandalone = msg.addButton(
                self.tr("Review in Standalone Window"), QMessageBox.YesRole)
            btnAbort = msg.addButton(
                self.tr("Abort current chat"), QMessageBox.NoRole)
            msg.setDefaultButton(btnStandalone)
            msg.exec()

            if msg.clickedButton() == btnStandalone:
                event = CodeReviewEvent(submoduleFiles)
                ApplicationBase.instance().postEvent(ApplicationBase.instance(), event)
                return

        self._aiChat.setVisible(True)
        chat.codeReviewForStagedFiles(submoduleFiles)

    def cancel(self, force=False):
        self._aiMessage.cancel(force)
        self._amendDetectExecutor.cancel(force)
        self._submoduleExecutor.cancel(force)
        self._commitExecutor.cancel(force)
        self._statusFetcher.cancel(force)
        self._infoFetcher.cancel(force)

        if force:
            for thread in self._threads:
                thread.finished.disconnect(self._onThreadFinished)
                ApplicationBase.instance().terminateThread(thread)
            self._threads.clear()

    def closeEvent(self, event):
        logger.debug("Before cancel")
        self.cancel(True)
        logger.debug("After cancel")
        self._aiChat.queryClose()
        return super().closeEvent(event)

    def _onFilesContextMenuRequested(self, pos):
        self._showStatusContextMenu(pos, self.ui.lvFiles)

    def _onStagedContextMenuRequested(self, pos):
        self._showStatusContextMenu(pos, self.ui.lvStaged)

    def _showStatusContextMenu(self, pos, listView: QListView):
        if self._submoduleExecutor.isRunning():
            return

        indexes = listView.selectedIndexes()
        if not indexes:
            return

        text = self.tr("&Restore these files") if len(
            indexes) > 1 else self.tr("&Restore this file")
        self._acRestoreFiles.setText(text)
        self._acRestoreFiles.setData(listView)

        # Only show checkout for lvFiles (unstaged files)
        isUnstagedList = (listView == self.ui.lvFiles)
        checkoutText = self.tr("&Checkout these files") if len(
            indexes) > 1 else self.tr("&Checkout this file")
        self._acCheckoutFiles.setText(checkoutText)
        self._acCheckoutFiles.setData(listView)
        self._acCheckoutFiles.setVisible(isUnstagedList)

        deleteText = self.tr("&Delete these files") if len(
            indexes) > 1 else self.tr("&Delete this file")
        self._acDeleteFiles.setText(deleteText)
        self._acDeleteFiles.setData(listView)

        untrackedFiles = self._collectSectionFiles(
            listView, CommitWindow._filterNonUntrackedFiles)
        untrackedCount = sum(len(files) for files in untrackedFiles.values())
        hideUntrackedText = self.tr("&Hide these untracked files") if untrackedCount > 1 \
            else self.tr("&Hide this untracked file")
        self._acHideUntrackedFiles.setText(hideUntrackedText)
        self._acHideUntrackedFiles.setData(listView)
        self._acHideUntrackedFiles.setVisible(
            isUnstagedList and untrackedCount > 0)

        # Show hide directory option for files in subdirectories
        selectedFile = indexes[0].data(Qt.DisplayRole)
        hasDirectory = os.path.dirname(selectedFile) != ""
        hideDirectoryText = self.tr("&Hide this directory")
        self._acHideDirectory.setText(hideDirectoryText)
        self._acHideDirectory.setData(listView)
        self._acHideDirectory.setVisible(
            isUnstagedList and hasDirectory and untrackedCount > 0)

        self._contextMenu.exec(listView.mapToGlobal(pos))

    def _setupContextMenu(self):
        self._contextMenu = QMenu(self)
        self._acRestoreFiles = self._contextMenu.addAction(
            self.tr("&Restore this file"),
            self._onRestoreFiles)
        self._acCheckoutFiles = self._contextMenu.addAction(
            self.tr("&Checkout this file"),
            self._onCheckoutFiles)
        self._acDeleteFiles = self._contextMenu.addAction(
            self.tr("&Delete this file"),
            self._onDeleteFiles)
        self._acDeleteFiles.setShortcut(QKeySequence(QKeySequence.Delete))
        self._acDeleteFiles.setShortcutContext(Qt.WidgetShortcut)
        self.ui.lvFiles.addAction(self._acDeleteFiles)
        self.ui.lvStaged.addAction(self._acDeleteFiles)
        self._acHideUntrackedFiles = self._contextMenu.addAction(
            self.tr("&Hide this untracked file"),
            self._onHideUntrackedFiles)
        self._acHideDirectory = self._contextMenu.addAction(
            self.tr("&Hide this directory"),
            self._onHideDirectory)
        self._contextMenu.addSeparator()
        self._contextMenu.addAction(self.tr("External &diff"),
                                    self._onExternalDiff)
        self._contextMenu.addSeparator()
        self._contextMenu.addAction(self.tr("&Open Containing Folder"),
                                    self._onOpenContainingFolder)
        self._contextMenu.addAction(self.tr("&Copy File Path"),
                                    self._onCopyFilePath)

    @staticmethod
    def _filterUntrackedFiles(model: QAbstractListModel, index: QModelIndex):
        statusCode = model.data(index, StatusFileListModel.StatusCodeRole)
        return statusCode in ["?", "!"]

    @staticmethod
    def _filterNonUntrackedFiles(model: QAbstractListModel, index: QModelIndex):
        statusCode = model.data(index, StatusFileListModel.StatusCodeRole)
        return statusCode != "?"

    def _ignoredUntrackedFilesSet(self):
        """Get the set of hidden untracked files for the top repo."""
        files = self._getIgnoredUntrackedFiles()
        return set(files)

    def _getIgnoredUntrackedFiles(self):
        """Get list of hidden untracked files for the top repo."""
        settings = ApplicationBase.instance().settings()
        files = settings.ignoredUntrackedFiles(self._repoName())
        return [os.path.normpath(file) for file in files if file]

    def _saveIgnoredUntrackedFiles(self, files: set):
        """Save hidden untracked files for the top repo."""
        settings = ApplicationBase.instance().settings()
        sortedFiles = sorted(files, key=lambda path: path.lower())
        settings.setIgnoredUntrackedFiles(self._repoName(), sortedFiles)

    def _getHiddenUntrackedEntries(self):
        """Get list of hidden untracked files sorted for display in menu."""
        files = self._getIgnoredUntrackedFiles()
        return sorted(files, key=lambda f: f.lower())

    def _ignoredDirectoriesSet(self):
        """Get the set of hidden directories for the top repo."""
        directories = self._getIgnoredDirectories()
        return set(directories)

    def _getIgnoredDirectories(self):
        """Get list of hidden directories for the top repo."""
        settings = ApplicationBase.instance().settings()
        directories = settings.ignoredDirectories(self._repoName())
        normalized = [os.path.normpath(directory)
                      for directory in directories if directory]
        return sorted(normalized, key=lambda d: d.lower())

    def _saveIgnoredDirectories(self, directories: set):
        """Save hidden directories for the top repo."""
        settings = ApplicationBase.instance().settings()
        sortedDirectories = sorted(directories, key=lambda path: path.lower())
        settings.setIgnoredDirectories(self._repoName(), sortedDirectories)

    def _getHiddenDirectoryEntries(self):
        """Get list of hidden directories sorted for display in menu."""
        directories = self._getIgnoredDirectories()
        return sorted(directories, key=lambda d: d.lower())

    def _onRestoreFiles(self):
        ApplicationBase.instance().trackFeatureUsage("commit.restore_files")
        listView: QListView = self._acRestoreFiles.data()
        repoFiles = self._collectSectionFiles(
            listView, CommitWindow._filterUntrackedFiles)
        if not repoFiles:
            return

        # Show confirmation if enabled
        settings = ApplicationBase.instance().settings()
        if settings.confirmRestoreFiles():
            msgBox = QMessageBox(self)
            msgBox.setIcon(QMessageBox.Warning)
            msgBox.setWindowTitle(self.tr("Restore Files"))
            msgBox.setText(
                self.tr("Are you sure you want to restore the selected files?"))
            msgBox.setInformativeText(self.tr(
                "This will discard all local changes (both staged and unstaged) and restore files to HEAD state."))
            msgBox.setStandardButtons(QMessageBox.Yes | QMessageBox.No)
            msgBox.setDefaultButton(QMessageBox.No)

            checkBox = QCheckBox(self.tr("Don't show this message again"))
            msgBox.setCheckBox(checkBox)

            reply = msgBox.exec()

            if checkBox.isChecked():
                settings.setConfirmRestoreFiles(False)

            if reply != QMessageBox.Yes:
                return

        self._updateSubmoduleFiles(repoFiles, self.ui.lvFiles.model())
        self._updateSubmoduleFiles(repoFiles, self.ui.lvStaged.model())

        self._blockUI()
        self.ui.spinnerUnstaged.start()
        self._submoduleExecutor.submit(repoFiles, self._doRestoreStaged)
        self.clearModels()
        self._curFile = None
        self._curFileStatus = None

    def _onHideUntrackedFiles(self):
        ApplicationBase.instance().trackFeatureUsage("commit.hide_untracked")
        listView: QListView = self._acHideUntrackedFiles.data()
        repoFiles = self._collectSectionFiles(
            listView, CommitWindow._filterNonUntrackedFiles)
        if not repoFiles:
            return

        # Collect all untracked files from all repos into a single set
        files = self._ignoredUntrackedFilesSet()
        for repoDir, fileList in repoFiles.items():
            for file in fileList:
                # Store paths relative to top repo
                files.add(os.path.normpath(file))
        self._saveIgnoredUntrackedFiles(files)
        self.reloadLocalChanges()

    def _onCheckoutFiles(self):
        ApplicationBase.instance().trackFeatureUsage("commit.checkout_files")
        listView: QListView = self._acCheckoutFiles.data()
        repoFiles = self._collectSectionFiles(
            listView, CommitWindow._filterUntrackedFiles)
        if not repoFiles:
            return

        # Show confirmation if enabled
        settings = ApplicationBase.instance().settings()
        if settings.confirmCheckoutFiles():
            msgBox = QMessageBox(self)
            msgBox.setIcon(QMessageBox.Warning)
            msgBox.setWindowTitle(self.tr("Checkout Files"))
            msgBox.setText(
                self.tr("Are you sure you want to checkout the selected files?"))
            msgBox.setInformativeText(
                self.tr("This will discard unstaged changes."))
            msgBox.setStandardButtons(QMessageBox.Yes | QMessageBox.No)
            msgBox.setDefaultButton(QMessageBox.No)

            checkBox = QCheckBox(self.tr("Don't show this message again"))
            msgBox.setCheckBox(checkBox)

            reply = msgBox.exec()

            if checkBox.isChecked():
                settings.setConfirmCheckoutFiles(False)

            if reply != QMessageBox.Yes:
                return

        self._updateSubmoduleFiles(repoFiles, self.ui.lvFiles.model())
        self._updateSubmoduleFiles(repoFiles, self.ui.lvStaged.model())

        self._blockUI()
        self.ui.spinnerUnstaged.start()
        self._submoduleExecutor.submit(repoFiles, self._doCheckoutFiles)
        self.clearModels()
        self._curFile = None
        self._curFileStatus = None

    def _doRestore(self, submodule: str, files: List[str], cancelEvent: CancelEvent):
        self._doRestoreFiles(submodule, files, cancelEvent, False)

    def _doRestoreStaged(self, submodule: str, files: List[str], cancelEvent: CancelEvent):
        self._doRestoreFiles(submodule, files, cancelEvent, True)

    def _doRestoreFiles(self, submodule: str, files: List[str], cancelEvent: CancelEvent, isStaged: bool):
        if cancelEvent.isSet():
            return

        if files:
            repoDir = fullRepoDir(submodule)
            repoFiles = [toSubmodulePath(submodule, file) for file in files]
            error = Git.restoreFiles(repoDir, repoFiles, isStaged)
        else:
            error = None

        self._statusFetcher.fetchStatus(submodule, cancelEvent)

        ApplicationBase.instance().postEvent(
            self, FileRestoreEvent(submodule, files, error))

    def _doCheckoutFiles(self, submodule: str, files: List[str], cancelEvent: CancelEvent):
        if cancelEvent.isSet():
            return

        if files:
            repoDir = fullRepoDir(submodule)
            repoFiles = [toSubmodulePath(submodule, file) for file in files]

            # Execute git checkout -- <files>
            args = ["checkout", "--"]
            args.extend(repoFiles)
            process = Git.run(args, text=True, repoDir=repoDir)
            _, error = process.communicate()

            if cancelEvent.isSet():
                return
        else:
            error = None

        self._statusFetcher.fetchStatus(submodule, cancelEvent)

        ApplicationBase.instance().postEvent(
            self, FileRestoreEvent(submodule, files, error))

    def _onDeleteFiles(self):
        ApplicationBase.instance().trackFeatureUsage("commit.delete_files")
        listView = None
        if self.ui.lvFiles.hasFocus():
            listView = self.ui.lvFiles
        elif self.ui.lvStaged.hasFocus():
            listView = self.ui.lvStaged

        # Fallback to stored data only if called from context menu
        if not listView:
            listView = self._acDeleteFiles.data()
        if not listView:
            return
        repoFiles = self._collectSectionFiles(listView)
        if not repoFiles:
            return

        # Show confirmation if enabled
        settings = ApplicationBase.instance().settings()
        if settings.confirmDeleteFiles():
            msgBox = QMessageBox(self)
            msgBox.setIcon(QMessageBox.Warning)
            msgBox.setWindowTitle(self.tr("Delete Files"))
            msgBox.setText(
                self.tr("Are you sure you want to delete the selected files?"))
            msgBox.setInformativeText(self.tr(
                "This will permanently delete the files from disk. This action cannot be undone."))
            msgBox.setStandardButtons(QMessageBox.Yes | QMessageBox.No)
            msgBox.setDefaultButton(QMessageBox.No)

            checkBox = QCheckBox(self.tr("Don't show this message again"))
            msgBox.setCheckBox(checkBox)

            reply = msgBox.exec()

            if checkBox.isChecked():
                settings.setConfirmDeleteFiles(False)

            if reply != QMessageBox.Yes:
                return

        self._updateSubmoduleFiles(repoFiles, self.ui.lvFiles.model())
        self._updateSubmoduleFiles(repoFiles, self.ui.lvStaged.model())

        self._blockUI()
        self.ui.spinnerUnstaged.start()
        self._submoduleExecutor.submit(repoFiles, self._doDeleteFiles)
        self.clearModels()
        self._curFile = None
        self._curFileStatus = None

    def _doDeleteFiles(self, submodule: str, files: List[str], cancelEvent: CancelEvent):
        if cancelEvent.isSet():
            return

        repoDir = fullRepoDir(submodule)
        error = None

        for file in files:
            if cancelEvent.isSet():
                break

            repoFile = toSubmodulePath(submodule, file)
            fullPath = os.path.join(repoDir, repoFile)
            try:
                if os.path.exists(fullPath):
                    os.remove(fullPath)
            except Exception as e:
                error = str(e)
                break

        self._statusFetcher.fetchStatus(submodule, cancelEvent)

        ApplicationBase.instance().postEvent(
            self, FileDeleteEvent(submodule, files, error))

    def _handleFileRestoreEvent(self, submodule: str, files: List[str], error: str):
        if error:
            QMessageBox.critical(
                self,
                self.tr("Restore File Failed"),
                error,
                QMessageBox.Ok)
            return

    def _handleFileDeleteEvent(self, submodule: str, files: List[str], error: str):
        if error:
            QMessageBox.critical(
                self,
                self.tr("Delete File Failed"),
                error,
                QMessageBox.Ok)
            return

    def _onAmendToggled(self, checked: bool):
        self._updateCommitButtonState()
        self._updateAmendCommitsIfNeeded()
        self.ui.cbOnlyMyCommits.setEnabled(checked)

        # Show/hide the amend commits list
        self.ui.lvAmendCommits.setVisible(checked)
        self.ui.lbAmendHint.setVisible(checked)

        if not checked:
            self._amendCommitsModel.clear()
            return

        self._updateAmendHintText(0, False)

        # Detect commits to amend
        self._updateAmendCommitsIfNeeded()
        ApplicationBase.instance().trackFeatureUsage("commit.amend", {
            "hasStagedFiles": self._stagedModel.rowCount() > 0,
            "onlyMyCommits": (self.ui.cbOnlyMyCommits.isChecked()
                              and self._stagedModel.rowCount() == 0)
        })

    def _onOnlyMyCommitsToggled(self, checked: bool):
        self._updateAmendCommitsIfNeeded()

    def _detectAmendCommits(self):
        """Detect which commits will be amended based on staged files or HEAD"""
        # Cancel any running detection
        if self._amendDetectExecutor.isRunning():
            self._amendDetectExecutor.cancel()

        # Collect repos that have staged files
        submoduleFiles = self._collectModelFiles(self._stagedModel)

        # Clear previous results
        self._amendDetectionResults.clear()

        if submoduleFiles:
            # If there are staged files, detect commits from those repos
            repoDirs = list(submoduleFiles.keys())
        else:
            # No staged files - detect from HEAD of main repo + matching submodules
            app = ApplicationBase.instance()
            repoDirs = app.submodules

        # The submodule list can still be empty while it is being discovered;
        # detection always covers the main repository.
        if not repoDirs:
            repoDirs = [None]

        # With staged files the commit targets are the staged repositories, so
        # the author filter does not apply.
        onlyMine = self.ui.cbOnlyMyCommits.isChecked() and not submoduleFiles
        self._amendDetectOnlyMine = onlyMine

        userName = None
        userEmail = None
        if onlyMine:
            repoInfo = self._repoInfo
            if repoInfo:
                userName = repoInfo.userName
                userEmail = repoInfo.userEmail
            if not userName and not userEmail:
                userName = Git.userName()
                userEmail = Git.userEmail()

        userData = (onlyMine, userName, userEmail)
        submodules = {repoDir: userData for repoDir in repoDirs}
        self._amendDetectExecutor.submit(submodules, self._doDetectAmendCommits)

    def _doDetectAmendCommits(self, submodule: str, userData: any, cancelEvent: CancelEvent):
        if cancelEvent.isSet():
            return

        onlyMine, userName, userEmail = userData or (False, None, None)

        fullPath = fullRepoDir(submodule)
        commitInfo = self._getCommitInfo("HEAD", fullPath, submodule)
        if not commitInfo or cancelEvent.isSet():
            return

        if onlyMine and not self._isMineCommit(commitInfo, userName, userEmail):
            return

        ApplicationBase.instance().postEvent(
            self, AmendCommitDetectedEvent(commitInfo))

    def _isMineCommit(self, commitInfo: AmendCommitInfo, userName: str, userEmail: str):
        """Check whether the commit was authored by the current user"""
        # Without a configured identity there is nothing to compare against,
        # so do not hide the commit.
        if not userName and not userEmail:
            return True

        if userEmail and commitInfo.email:
            if userEmail.lower() == commitInfo.email.lower():
                return True

        if userName and commitInfo.author:
            if userName.lower() == commitInfo.author.lower():
                return True

        return False

    def _normalizeRepoDirDisplay(self, repoDir: str):
        if not repoDir or repoDir == ".":
            return None
        return repoDir

    def _getCommitInfo(self, sha1: str, repoDir: str, repoDirDisplay: str) -> AmendCommitInfo:
        """Get commit information for a specific commit"""
        summary = Git.commitSummary(sha1, repoDir, includeFullMessage=True)
        if not summary:
            return None

        return AmendCommitInfo(
            repoDir=self._normalizeRepoDirDisplay(repoDirDisplay),
            sha1=summary["sha1"],
            subject=summary["subject"],
            body=summary["body"],
            author=summary["author"],
            email=summary.get("email"),
            timestamp=summary.get("timestamp", 0),
            date=summary["date"],
            willAmend=True
        )

    def _canUpdateMessage(self):
        doc = self.ui.teMessage.document()

        # should be template if no undo
        if not doc.isUndoAvailable():
            return True

        isEmpty = doc.isEmpty() or not doc.toPlainText().strip()
        if isEmpty:
            return True

        return False

    def _onExternalDiff(self):
        ApplicationBase.instance().trackFeatureUsage("commit.external_diff")
        listView: QListView = self._acRestoreFiles.data()
        index = listView.currentIndex()
        if not index.isValid():
            return
        if listView == self.ui.lvFiles:
            self._onFilesDoubleClicked(index)
        else:
            self._onStagedDoubleClicked(index)

    def _onOpenContainingFolder(self):
        ApplicationBase.instance().trackFeatureUsage("commit.open_folder")
        listView: QListView = self._acRestoreFiles.data()
        index = listView.currentIndex()
        if not index.isValid():
            return

        fullPath = os.path.join(Git.REPO_DIR, index.data())
        if os.name == "nt":
            args = ["/select,", fullPath.replace("/", "\\")]
            QProcess.startDetached("explorer", args)
        else:
            dir = QFileInfo(fullPath).absolutePath()
            QDesktopServices.openUrl(QUrl.fromLocalFile(dir))

    def _onCopyFilePath(self):
        ApplicationBase.instance().trackFeatureUsage("commit.copy_file_path")
        listView: QListView = self._acRestoreFiles.data()
        index = listView.currentIndex()
        if not index.isValid():
            return

        fullPath = os.path.normpath(os.path.join(Git.REPO_DIR, index.data()))
        clipboard = ApplicationBase.instance().clipboard()
        clipboard.setText(fullPath)

    def _onRepoDirChanged(self):
        self.clear()
        self._branchLabel.clear()
        self.cancel()
        if not Git.REPO_DIR:
            return

        settings = ApplicationBase.instance().settings()
        templateFile = settings.defaultTemplateFile()
        self._infoFetcher.submit({None: templateFile}, self._fetchRepoInfo)
        self._loadLocalChanges()
        self._updateAmendRepoLabelSetting()
        self._updateAmendCommitsIfNeeded()

    def _updateAmendCommitsIfNeeded(self):
        if not self.ui.cbAmend.isChecked():
            if self._amendUpdateTimer.isActive():
                self._amendUpdateTimer.stop()
            return

        # debounce frequent updates during status changes
        self._amendUpdateTimer.start(150)

    def _updateAmendRepoLabelSetting(self):
        self._amendCommitsModel.setShowRepoName(self._hasSubmodules())

    def _hasSubmodules(self):
        app = ApplicationBase.instance()
        return len(app.submodules) > 1

    def _onMessageChanged(self):
        if self.ui.btnCancelGen.isVisible():
            return

        doc = self.ui.teMessage.document()
        isEmpty = doc.isEmpty() or not doc.toPlainText().strip()
        self.ui.btnRefineMsg.setEnabled(not isEmpty)

    def _onThreadFinished(self):
        thread = self.sender()
        if thread in self._threads:
            self._threads.remove(thread)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape:
            findWidget = self.ui.viewer.findWidget
            if findWidget and findWidget.isVisible():
                findWidget.hideAnimate()
                return

        super().keyPressEvent(event)

    def _handleNtpDateTimeReadyEvent(self, ntpDateTime: QDateTime, localDateTime: QDateTime):
        # ms elapsed since last local time
        ms = localDateTime.msecsTo(QDateTime.currentDateTime())
        self._ntpDateTime = ntpDateTime.addMSecs(ms)

        self._ntpElapsed = QElapsedTimer()
        self._ntpElapsed.start()

        # 10 seconds difference is acceptable
        outOfSync = abs(ntpDateTime.secsTo(localDateTime)) > 10
        if outOfSync or ApplicationBase.instance().settings().useNtpTime():
            self._showNtpTime(outOfSync)
        else:
            self._clearNtpTime()

    def _onUpdateNtpTime(self):
        self._ntpDateTime = self._ntpDateTime.addMSecs(
            self._ntpElapsed.elapsed())
        self._ntpElapsed.restart()
        self._ntpDateTimeLabel.setText(
            self._ntpDateTime.toString("yyyy/MM/dd hh:mm:ss"))

        interval = 1000 - self._ntpDateTime.toMSecsSinceEpoch() % 1000
        self._ntpTimer.start(interval)

    def _showNtpTime(self, outOfSync=False):
        self._ntpTimer = QTimer(self)
        self._ntpTimer.setSingleShot(True)
        self._ntpTimer.timeout.connect(self._onUpdateNtpTime)
        self._onUpdateNtpTime()

        self._ntpDateTimeLabel.setVisible(True)
        if outOfSync:
            self._ntpDateTimeLabel.setColorSchema("ErrorText")
            self._ntpDateTimeLabel.setToolTip(
                self.tr("Local time is not synchronized with the network time"))
        else:
            self._ntpDateTimeLabel.setColorSchema(None)
            self._ntpDateTimeLabel.setToolTip("")

    def _clearNtpTime(self):
        if self._ntpTimer:
            self._ntpTimer.stop()
            self._ntpTimer = None
        self._ntpDateTimeLabel.setVisible(False)

    def _isDateTimeOutOfSync(self) -> bool:
        if not self._ntpDateTime:
            return False

        # 10 seconds difference is acceptable
        return abs(self._ntpDateTime.secsTo(QDateTime.currentDateTime())) > 10

    def _onUseNtpTimeChanged(self, use: bool):
        if not use:
            if not self._isDateTimeOutOfSync():
                self._clearNtpTime()
            return

        if not self._ntpDateTime:
            # TODO: maybe NTP unavailable
            pass
        elif not self._ntpTimer:
            self._showNtpTime(self._isDateTimeOutOfSync())

    def _onToggleRunCommitActions(self, checked: bool):
        ApplicationBase.instance().settings().setRunCommitActions(checked)

    def currentBranch(self) -> str:
        return self._branchLabel.text()
