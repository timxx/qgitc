# -*- coding: utf-8 -*-
"""The dialog behind the "Push" action."""

from typing import List

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QCheckBox, QDialogButtonBox

from qgitc.applicationbase import ApplicationBase
from qgitc.common import logger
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
from qgitc.submoduleexecutor import SubmoduleExecutor


class PushReposDialog(RepoProgressDialog):
    """Push every repository of the working copy and report each result.

    Unlike the update dialog the action is confirmed by the user: pushing
    changes the remotes and every unit is pushed on its own, so the dialog
    first lists the repositories and lets the user decide whether a rejected
    push may update the repository before the retry.

    Listing a repository runs a few git processes (remote, detached HEAD,
    rev-list). Doing that on the GUI thread froze the dialog for a couple of
    seconds with a dozen repositories - and much longer on a slow or network
    working copy - which is what made the multi-repository push look hung. The
    classification therefore runs in worker threads, through the same
    :class:`SubmoduleExecutor` that runs the push itself.
    """

    # index, status and commits to push (None when it cannot be counted);
    # emitted from an inspection worker thread, so the connection is queued
    _unitInspected = Signal(int, str, object)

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
        # the executor that classifies the units, see _inspectUnits()
        self._inspectExecutor = None
        # whether _unitInspected is already bound to its slot, see
        # _inspectUnits()
        self._inspectedConnected = False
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
        # List what each repository is going to send before the user pushes.
        # The inspection runs a few git processes per repository, so it must
        # not run on the GUI thread: doing it here froze the dialog for the
        # whole scan.
        self._stopInspection()
        self._pendingCommitCounts = {}
        self._pushableCount = None
        self._pushButton.setEnabled(False)
        self._autoUpdateCheck.setEnabled(False)
        # the scan can be cancelled like the action itself
        self._abortButton.setEnabled(True)
        self._statusLabel.setText(self._checkingText())
        self._progressBar.setRange(0, max(1, len(self._units)))
        self._progressBar.setValue(0)

        self._inspectUnits()

    # ------------------------------------------------------------------
    # unit inspection
    # ------------------------------------------------------------------

    def _inspectUnits(self):
        """Classify every unit concurrently, off the GUI thread.

        :class:`SubmoduleExecutor` already owns the "run one action per
        repository" lifecycle - the worker pool, the cancellation and the
        handing over of a thread that does not stop in time - so the scan
        reuses it instead of keeping a thread of its own.
        """
        # the connection must exist before the submission: a result emitted
        # by a worker before it would be dropped, and the scan would never
        # complete
        if not self._inspectedConnected:
            self._unitInspected.connect(self._onUnitInspected)
            self._inspectedConnected = True

        executor = SubmoduleExecutor(self)
        executor.finished.connect(self._onInspectionCompleted)
        self._inspectExecutor = executor
        executor.submit({unit.relativePath: unit for unit in self._units},
                        self._inspectUnit, self._onInspectionResult)

    def _inspectUnit(self, relativePath: str, unit, cancelEvent=None):
        """Executor action: classify one unit, in a worker thread."""
        if cancelEvent is not None and cancelEvent.isSet():
            return None

        index = self._indexOf.get(relativePath, -1)
        if index < 0:
            return None

        try:
            status, count = inspectPushUnit(unit)
        except Exception:
            logger.exception("failed to inspect %s", unit.absolutePath)
            status, count = PUSH_STATUS_FAILED, 0
        return index, status, count

    def _onInspectionResult(self, *result):
        """Executor result handler, runs in the worker thread.

        The widgets belong to the GUI thread, so a result is handed over with
        a queued signal instead of being applied here.
        """
        if not result or result[0] is None:
            # the unit was interrupted before it could be classified
            return
        self._unitInspected.emit(*result)

    def _onUnitInspected(self, index: int, status: str, count):
        self._pendingCommitCounts[index] = count
        self._setStatus(index, status, "")
        if not (0 <= index < len(self._items)):
            return
        self._progressBar.setValue(self._progressBar.value() + 1)

    def _onInspectionCompleted(self):
        if self._finished or self._aborted:
            # the dialog was closed or aborted while the scan was running
            return

        needsPushCount = sum(
            1 for index in range(len(self._units))
            if self._statuses.get(index) == PUSH_STATUS_NEEDS_PUSH)
        self._pushableCount = needsPushCount
        if not needsPushCount:
            self._statusLabel.setText(self._nothingText())
            self._pushButton.setEnabled(False)
            # nothing will run, so the dialog must offer a way out
            self._abortButton.setEnabled(False)
            self._closeButton.setEnabled(True)
            return

        self._statusLabel.setText(self._readyText(needsPushCount))
        self._pushButton.setEnabled(True)
        self._autoUpdateCheck.setEnabled(True)
        self._abortButton.setEnabled(False)
        if self._startRequested:
            # the option "start pushing when the dialog opens" was enabled
            self._pushButton.setEnabled(False)
            self._autoUpdateCheck.setEnabled(False)
            self._submitUnits()

    def _stopInspection(self):
        """Stop the inspection before the dialog may be destroyed.

        The classification runs git processes in worker threads, and a thread
        must never be destroyed while it still runs. The executor is handed
        over for that: it interrupts the workers, drops the results and gives
        the application whatever does not stop in time, so closing the dialog
        cannot take a running thread down with it.
        """
        executor = self._inspectExecutor
        self._inspectExecutor = None
        if executor is None:
            return

        for signal, slot in ((executor.finished, self._onInspectionCompleted),
                             (self._unitInspected, self._onUnitInspected)):
            try:
                signal.disconnect(slot)
            except RuntimeError:
                pass
        self._inspectedConnected = False

        app = ApplicationBase.instance()
        if app is not None and hasattr(app, "terminateThread"):
            # cancel(force=True) hands a worker that does not stop over to the
            # application, which keeps it alive after the dialog is gone
            executor.cancel(force=True)
            return

        # No application to take the workers over (tests): they stop between
        # two repositories, so waiting here is bounded by the running git
        # process of the current unit.
        executor.cancelAndWait()

    def _checkingText(self) -> str:
        return self.tr("Checking repositories...")

    def _readyText(self, total: int) -> str:
        if total > 1:
            return self.tr(
                "%d repositories have commits to push, press Push to start."
            ) % total
        return self.tr(
            "1 repository has commits to push, press Push to start.")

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

    def _hasStarted(self) -> bool:
        # closing the dialog while the list is still being checked must not run
        # anything, but it must still stop the check (see _stopInspection)
        return self._started

    def _onAbortClicked(self):
        self._stopInspection()
        super()._onAbortClicked()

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
            if self._pushableCount is None:
                # still checking the repositories: _onInspectionCompleted
                # starts the push once the scan knows what to send
                self._statusLabel.setText(
                    self._startText(len(self._units)))
            else:
                self._submitUnits()

    def _onExecutorFinished(self):
        super()._onExecutorFinished()
        self._autoUpdateCheck.setEnabled(False)
        self._pushButton.setEnabled(False)

    def reject(self):
        if not self._finished:
            self._stopInspection()
        super().reject()

    def closeEvent(self, event):
        self._stopInspection()
        super().closeEvent(event)
