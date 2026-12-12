# -*- coding: utf-8 -*-
"""The dialog behind the "Update Repositories" action."""

from typing import List

from qgitc.repoprogressdialog import RepoProgressDialog
from qgitc.repoupdate import (
    UPDATE_STATUS_ABORTED,
    UPDATE_STATUS_FAILED,
    UPDATE_STATUS_PENDING,
    UPDATE_STATUS_RUNNING,
    UPDATE_STATUS_SKIPPED,
    UPDATE_STATUS_SUCCESS,
    UPDATE_STATUS_UP_TO_DATE,
    buildUpdateUnits,
    updateUnit,
)


class UpdateReposDialog(RepoProgressDialog):
    """Pull every repository of the working copy and report each result.

    A repository that manages submodules runs as one unit, because its
    recursive checkout covers every working tree below it, so
    :func:`buildUpdateUnits` drops the submodule working trees and only the
    submodules without a parent repository to recurse from stay on their own.
    """

    _pendingStatus = UPDATE_STATUS_PENDING
    _runningStatus = UPDATE_STATUS_RUNNING
    _abortedStatus = UPDATE_STATUS_ABORTED
    _failedStatus = UPDATE_STATUS_FAILED
    _successStatuses = (UPDATE_STATUS_SUCCESS, UPDATE_STATUS_UP_TO_DATE)

    def __init__(self, strategy: int, parent=None):
        self._strategy = strategy
        super().__init__(parent)
        self.setWindowTitle(self.tr("Update Repositories"))

    def _buildUnits(self, repoPaths: List[str]):
        return buildUpdateUnits(self._rootDir, repoPaths)

    def _runUnitAction(self, unit, isCancelled, onOutput):
        return updateUnit(unit, self._strategy, isCancelled, onOutput)

    def _statusText(self, status: str) -> str:
        if status == UPDATE_STATUS_SUCCESS:
            return self.tr("updated")
        if status == UPDATE_STATUS_UP_TO_DATE:
            return self.tr("up to date")
        if status == UPDATE_STATUS_SKIPPED:
            return self.tr("no remote")
        if status == UPDATE_STATUS_FAILED:
            return self.tr("failed")
        if status == UPDATE_STATUS_RUNNING:
            return self.tr("updating...")
        if status == UPDATE_STATUS_ABORTED:
            return self.tr("aborted")
        return self.tr("pending")

    def _abortButtonText(self) -> str:
        return self.tr("Abort")

    def _abortingText(self) -> str:
        return self.tr("Aborting...")

    def _scanningText(self) -> str:
        return self.tr("Scanning repositories...")

    def _nothingText(self) -> str:
        return self.tr("Nothing to update.")

    def _startText(self, total: int) -> str:
        if total > 1:
            return self.tr("Updating %d repositories...") % total
        return self.tr("Updating...")

    def _progressText(self, doneCount: int, total: int) -> str:
        return self.tr("Updated %d of %d repositories") % (doneCount, total)

    def _finishedText(self, done: int, failed: int) -> str:
        return self.tr("Finished: %d updated, %d failed.") % (done, failed)

    def _abortedText(self, done: int, failed: int) -> str:
        return self.tr("Aborted: %d updated, %d failed.") % (done, failed)

    def _finishedAllText(self, done: int) -> str:
        return self.tr("Finished: %d repositories updated.") % done
