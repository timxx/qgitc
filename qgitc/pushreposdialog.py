# -*- coding: utf-8 -*-
"""The dialog behind the "Push" action."""

from typing import List

from PySide6.QtWidgets import QCheckBox, QDialogButtonBox

from qgitc.applicationbase import ApplicationBase
from qgitc.repoprogressdialog import RepoProgressDialog
from qgitc.repopush import (
    PUSH_STATUS_ABORTED,
    PUSH_STATUS_DETACHED,
    PUSH_STATUS_FAILED,
    PUSH_STATUS_NEEDS_PUSH,
    PUSH_STATUS_NO_NEED,
    PUSH_STATUS_PENDING,
    PUSH_STATUS_PUSHED,
    PUSH_STATUS_RUNNING,
    PUSH_STATUS_SKIPPED,
    PUSH_STATUS_UP_TO_DATE,
    PUSH_STATUS_UPDATED_AND_PUSHED,
    buildPushUnits,
    inspectPushUnit,
    pushUnit,
)


class PushReposDialog(RepoProgressDialog):
    """Push every repository of the working copy and report each result.

    Unlike the update dialog the action is confirmed by the user: pushing
    changes the remotes and every unit is pushed on its own, so the dialog
    first lists the repositories and lets the user decide whether a rejected
    push may update the repository before the retry.
    """

    _pendingStatus = PUSH_STATUS_PENDING
    _runningStatus = PUSH_STATUS_RUNNING
    _abortedStatus = PUSH_STATUS_ABORTED
    _failedStatus = PUSH_STATUS_FAILED
    _successStatuses = (
        PUSH_STATUS_PUSHED,
        PUSH_STATUS_UP_TO_DATE,
        PUSH_STATUS_UPDATED_AND_PUSHED,
    )
    _autoStart = False

    def __init__(self, autoUpdate: bool = True, autoStart: bool = False,
                 parent=None):
        self._autoUpdate = autoUpdate
        self._autoStartRequested = autoStart
        # set before the base constructor, which may scan the repositories and
        # report their status while this subclass is still being built
        self._pushRequested = False
        # None until the list is scanned, then the number of repositories that
        # have commits to push
        self._pushableCount = None
        self._pendingCommitCounts = {}
        super().__init__(parent)
        self.setWindowTitle(self.tr("Push Repositories"))

    # ------------------------------------------------------------------
    # subclass hooks
    # ------------------------------------------------------------------

    def _buildUnits(self, repoPaths: List[str]):
        return buildPushUnits(self._rootDir, repoPaths)

    def _runUnitAction(self, unit, isCancelled, onOutput):
        index = self._indexOf.get(unit.relativePath, -1)
        if self._statuses.get(index) == PUSH_STATUS_NO_NEED:
            # the list already showed that this repository has nothing to send
            return PUSH_STATUS_NO_NEED, ""
        return pushUnit(unit, self._autoUpdate, isCancelled, onOutput)

    def _statusText(self, status: str) -> str:
        if status == PUSH_STATUS_PUSHED:
            return self.tr("pushed")
        if status == PUSH_STATUS_UP_TO_DATE:
            return self.tr("up to date")
        if status == PUSH_STATUS_UPDATED_AND_PUSHED:
            return self.tr("updated and pushed")
        if status == PUSH_STATUS_NEEDS_PUSH:
            return self.tr("commits to push")
        if status == PUSH_STATUS_NO_NEED:
            return self.tr("nothing to push")
        if status == PUSH_STATUS_SKIPPED:
            return self.tr("no remote")
        if status == PUSH_STATUS_DETACHED:
            return self.tr("detached HEAD")
        if status == PUSH_STATUS_FAILED:
            return self.tr("failed")
        if status == PUSH_STATUS_RUNNING:
            return self.tr("pushing...")
        if status == PUSH_STATUS_ABORTED:
            return self.tr("aborted")
        return self.tr("pending")

    def _setStatus(self, index: int, status: str, message: str):
        if status != PUSH_STATUS_NEEDS_PUSH:
            super()._setStatus(index, status, message)
            return

        if not (0 <= index < len(self._items)):
            return
        self._statuses[index] = status
        item = self._items[index]
        count = self._pendingCommitCounts.get(index)
        if count is None:
            text = self.tr("commits to push")
        else:
            text = self.tr("%d commits to push") % count
        item.setText("%s: %s" % (self._unitName(index), text))
        item.setToolTip(message or "")

    def _onUnitStarted(self, index: int):
        if self._statuses.get(index) == PUSH_STATUS_NO_NEED:
            return
        super()._onUnitStarted(index)

    def _addExtraControls(self, layout):
        self._autoUpdateCheck = QCheckBox(
            self.tr("Update the repository (rebase + autostash) and push "
                    "again when a push is rejected"), self)
        self._autoUpdateCheck.setChecked(self._autoUpdate)
        self._autoUpdateCheck.toggled.connect(self._onAutoUpdateToggled)
        layout.addWidget(self._autoUpdateCheck)

    def _addExtraButtons(self, buttonBox):
        self._abortButton.setEnabled(False)
        self._pushButton = buttonBox.addButton(
            self.tr("Push"), QDialogButtonBox.ActionRole)
        self._pushButton.clicked.connect(self._onPushClicked)

    def _onUnitsReady(self):
        # list what each repository is going to send before the user pushes
        self._pendingCommitCounts = {}
        needsPushCount = 0
        for index, unit in enumerate(self._units):
            status, count = inspectPushUnit(unit)
            self._pendingCommitCounts[index] = count
            if status == PUSH_STATUS_NEEDS_PUSH:
                needsPushCount += 1
            self._setStatus(index, status, "")

        self._pushableCount = needsPushCount
        if not needsPushCount:
            self._statusLabel.setText(self._nothingText())
            self._pushButton.setEnabled(False)
            return

        self._statusLabel.setText(self._readyText(needsPushCount))
        self._pushButton.setEnabled(True)
        if self._startRequested:
            # the option "start pushing when the dialog opens" was enabled
            self._pushButton.setEnabled(False)
            self._autoUpdateCheck.setEnabled(False)
            self._submitUnits()

    def _readyText(self, total: int) -> str:
        if total > 1:
            return self.tr(
                "%d repositories have commits to push, press Push to start."
            ) % total
        return self.tr(
            "1 repository has commits to push, press Push to start.")

    def _hasStarted(self) -> bool:
        # closing the dialog before Push was clicked must not run anything
        return self._started

    def _abortButtonText(self) -> str:
        return self.tr("Abort")

    def _abortingText(self) -> str:
        return self.tr("Aborting...")

    def _scanningText(self) -> str:
        return self.tr("Scanning repositories...")

    def _nothingText(self) -> str:
        return self.tr("Nothing to push.")

    def _startText(self, total: int) -> str:
        if total > 1:
            return self.tr("Pushing %d repositories...") % total
        return self.tr("Pushing...")

    def _progressText(self, doneCount: int, total: int) -> str:
        return self.tr("Pushed %d of %d repositories") % (doneCount, total)

    def _finishedText(self, done: int, failed: int) -> str:
        return self.tr("Finished: %d pushed, %d failed.") % (done, failed)

    def _abortedText(self, done: int, failed: int) -> str:
        return self.tr("Aborted: %d pushed, %d failed.") % (done, failed)

    def _finishedAllText(self, done: int) -> str:
        noNeed = sum(1 for status in self._statuses.values()
                     if status == PUSH_STATUS_NO_NEED)
        if noNeed:
            return self.tr("Finished: %d pushed, %d already up to date.") % (
                done, noNeed)
        return self.tr("Finished: %d repositories pushed.") % done

    # ------------------------------------------------------------------
    # interaction
    # ------------------------------------------------------------------

    @property
    def _startRequested(self) -> bool:
        return self._autoStartRequested or self._pushRequested

    def _onAutoUpdateToggled(self, checked: bool):
        app = ApplicationBase.instance()
        settings = app.settings() if app else None
        if settings:
            settings.setPushAutoUpdate(checked)

    def _onPushClicked(self):
        if self._started or self._finished:
            return
        # the list was scanned already and holds no commit to send; before the
        # scan the count is None and the click is remembered
        if self._pushableCount == 0:
            return

        self._autoUpdate = self._autoUpdateCheck.isChecked()
        self._autoUpdateCheck.setEnabled(False)
        self._pushButton.setEnabled(False)
        self._pushRequested = True
        if self._units:
            self._submitUnits()

    def _onExecutorFinished(self):
        super()._onExecutorFinished()
        self._autoUpdateCheck.setEnabled(False)
        self._pushButton.setEnabled(False)
