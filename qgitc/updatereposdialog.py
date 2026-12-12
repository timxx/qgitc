# -*- coding: utf-8 -*-
"""The dialog behind the "Update Repositories" action."""

import threading
from typing import Callable, List, Optional

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QFontDatabase
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QProgressBar,
    QVBoxLayout,
)

from qgitc.applicationbase import ApplicationBase
from qgitc.common import logger
from qgitc.gitutils import Git
from qgitc.repoupdate import (
    UPDATE_STATUS_ABORTED,
    UPDATE_STATUS_FAILED,
    UPDATE_STATUS_PENDING,
    UPDATE_STATUS_RUNNING,
    UPDATE_STATUS_SKIPPED,
    UPDATE_STATUS_SUCCESS,
    UPDATE_STATUS_UP_TO_DATE,
    UpdateCancelled,
    UpdateUnit,
    buildUpdateUnits,
    updateUnit,
)
from qgitc.submoduleexecutor import SubmoduleExecutor

_MAX_LOG_BLOCKS = 400


class UpdateReposDialog(QDialog):
    """Pull every repository of the working copy and report each result.

    The repository list comes from :attr:`ApplicationBase.submodules`, which
    QGitc already computed for the opened working copy;
    :func:`buildUpdateUnits` keeps the repositories that may be pulled on their
    own and :class:`SubmoduleExecutor` runs one action per unit, so the units
    are pulled concurrently. A repository that manages submodules runs as one
    unit - its recursive checkout covers every working tree below it.
    """

    # emitted from the executor thread, the connections are queued
    _unitStarted = Signal(int)
    _unitOutput = Signal(int, str)
    _unitStatusChanged = Signal(int, str, str)
    _progressChanged = Signal(int, int)

    def __init__(self, strategy: int, parent=None):
        super().__init__(parent)

        self.setWindowTitle(self.tr("Update Repositories"))
        self.setModal(True)
        self.setAttribute(Qt.WA_DeleteOnClose, True)
        self.resize(760, 520)

        self._rootDir = Git.REPO_DIR
        self._strategy = strategy
        self._units: List[UpdateUnit] = []
        self._indexOf = {}
        self._items: List[QListWidgetItem] = []
        self._statuses = {}
        self._aborted = False
        self._finished = False
        self._reloadCallback: Optional[Callable[[], None]] = None
        self._lastOutputIndex = -1
        self._unitsWithOutput = set()
        self._cancelEvent = threading.Event()
        self._progressLock = threading.Lock()
        self._doneCount = 0

        self._buildUi()
        self._unitStarted.connect(self._onUnitStarted)
        self._unitOutput.connect(self._onUnitOutput)
        self._unitStatusChanged.connect(self._onUnitStatusChanged)
        self._progressChanged.connect(self._onProgressChanged)

        self._executor = SubmoduleExecutor(self)
        self._executor.finished.connect(self._onExecutorFinished)
        self._submoduleSource = None
        self._resolveRepoPaths()

    def _buildUi(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.setSpacing(6)

        self._statusLabel = QLabel(self)
        layout.addWidget(self._statusLabel)

        self._progressBar = QProgressBar(self)
        self._progressBar.setRange(0, 0)
        self._progressBar.setFormat("%v/%m")
        layout.addWidget(self._progressBar)

        self._unitList = QListWidget(self)
        self._unitList.setMinimumHeight(110)
        layout.addWidget(self._unitList, 1)

        self._logView = QPlainTextEdit(self)
        self._logView.setReadOnly(True)
        self._logView.setMaximumBlockCount(_MAX_LOG_BLOCKS)
        self._logView.setFont(
            QFontDatabase.systemFont(QFontDatabase.FixedFont))
        layout.addWidget(self._logView, 2)

        self._buttonBox = QDialogButtonBox(self)
        self._abortButton = self._buttonBox.addButton(
            self.tr("Abort"), QDialogButtonBox.ActionRole)
        self._closeButton = self._buttonBox.addButton(
            QDialogButtonBox.Close)
        self._closeButton.setEnabled(False)
        self._abortButton.clicked.connect(self._onAbortClicked)
        self._closeButton.clicked.connect(self.reject)
        layout.addWidget(self._buttonBox)

    def _populateUnits(self):
        self._unitList.clear()
        self._items = []
        self._statuses = {}

        total = len(self._units)
        for index in range(total):
            item = QListWidgetItem(self._unitList)
            self._items.append(item)
            self._setStatus(index, UPDATE_STATUS_PENDING, "")

        self._progressBar.setRange(0, max(1, total))
        self._progressBar.setValue(0)
        if not total:
            self._statusLabel.setText(self.tr("Nothing to update."))
        elif total > 1:
            self._statusLabel.setText(
                self.tr("Updating %d repositories...") % total)
        else:
            self._statusLabel.setText(self.tr("Updating..."))

    def _submitUnits(self):
        self._executor.submit(
            {unit.relativePath: unit for unit in self._units},
            self._runUnit, self._onUnitResult)

    def _resolveRepoPaths(self):
        """Start with the repository list the application discovered."""
        repoPaths = list(ApplicationBase.instance().submodules or [])
        if repoPaths:
            self._startWithRepoPaths(repoPaths)
        else:
            self._waitForRepoPaths()

    def _waitForRepoPaths(self):
        """Wait for the repository list QGitc discovers asynchronously.

        :attr:`ApplicationBase.submodules` is empty until the scan of the
        opened working copy finishes, and a dialog opened right after the
        window would then update only the opened repository - silently
        skipping its submodules. The application reports the scan through
        ``submoduleAvailable`` (list grew) and ``submoduleSearchCompleted``
        (scan done), so no polling is needed.
        """
        app = ApplicationBase.instance()

        self._statusLabel.setText(self.tr("Scanning repositories..."))
        self._progressBar.setRange(0, 0)

        self._submoduleSource = app
        app.submoduleAvailable.connect(self._onSubmodulesAvailable)
        app.submoduleSearchCompleted.connect(self._onSubmoduleSearchCompleted)

        if not self._isDiscoveryRunning():
            # the scan already finished, its signals are not coming anymore
            self._disconnectSubmoduleSignals()
            self._startWithRepoPaths(list(app.submodules) or ["."])

    def _isDiscoveryRunning(self) -> bool:
        thread = self._submoduleSource._findSubmoduleThread
        return thread is not None and thread.isRunning()

    def _onSubmodulesAvailable(self, submodules, cached: bool):
        # a partial emission only holds the newly found repositories, the
        # complete list lives on the application
        repoPaths = list(self._submoduleSource.submodules or [])
        if not repoPaths:
            repoPaths = list(submodules or [])
        if not repoPaths:
            return

        self._disconnectSubmoduleSignals()
        self._startWithRepoPaths(repoPaths)

    def _onSubmoduleSearchCompleted(self):
        repoPaths = list(self._submoduleSource.submodules or [])
        self._disconnectSubmoduleSignals()
        # the scan found nothing below the opened repository, it can still be
        # updated on its own
        self._startWithRepoPaths(repoPaths or ["."])

    def _disconnectSubmoduleSignals(self):
        source = self._submoduleSource
        if source is None:
            return
        self._submoduleSource = None
        source.submoduleAvailable.disconnect(self._onSubmodulesAvailable)
        source.submoduleSearchCompleted.disconnect(
            self._onSubmoduleSearchCompleted)

    def _startWithRepoPaths(self, repoPaths: List[str]):
        repoPaths = list(repoPaths or [])
        if "." not in repoPaths:
            # the opened repository is always part of the update
            repoPaths.insert(0, ".")

        self._units = buildUpdateUnits(self._rootDir, repoPaths)
        self._indexOf = {unit.relativePath: index
                         for index, unit in enumerate(self._units)}
        self._populateUnits()

        if self._aborted or not self._units:
            self._onExecutorFinished()
            return
        self._submitUnits()

    def setReloadCallback(self, callback: Callable[[], None]):
        self._reloadCallback = callback

    def _isCancelled(self) -> bool:
        return self._cancelEvent.is_set()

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

    def _statusColor(self, status: str):
        app = ApplicationBase.instance()
        if not app:
            return None
        schema = app.colorSchema()
        if status == UPDATE_STATUS_SUCCESS:
            return schema.ResolvedFg
        if status == UPDATE_STATUS_FAILED:
            return schema.ConflictFg
        return None

    def _unitName(self, index: int) -> str:
        if 0 <= index < len(self._units):
            return self._units[index].displayName
        return ""

    def _setStatus(self, index: int, status: str, message: str):
        if not (0 <= index < len(self._items)):
            return

        self._statuses[index] = status
        item = self._items[index]
        item.setText("%s: %s" % (self._unitName(index),
                                 self._statusText(status)))
        color = self._statusColor(status)
        if color is not None:
            item.setForeground(color)
        item.setToolTip(message or "")

    def _runUnit(self, relativePath: str, unit: UpdateUnit, cancelEvent=None):
        """Executor action: pull one unit, runs in a worker thread."""
        index = self._indexOf.get(relativePath, -1)
        if index < 0:
            return None

        self._unitStarted.emit(index)
        if self._isCancelled():
            # the abort arrived before this unit could start: do not spend a
            # git process on it
            self._unitStatusChanged.emit(index, UPDATE_STATUS_ABORTED, "")
            return (relativePath, UPDATE_STATUS_ABORTED, "")

        try:
            status, message = updateUnit(
                unit, self._strategy, self._isCancelled,
                lambda text: self._unitOutput.emit(index, text))
        except UpdateCancelled:
            status, message = UPDATE_STATUS_ABORTED, ""
        except Exception as e:
            logger.exception("failed to update %s", unit.absolutePath)
            status, message = UPDATE_STATUS_FAILED, str(e)

        self._unitStatusChanged.emit(index, status, message)
        return (relativePath, status, message)

    def _onUnitResult(self, relativePath: str, status: str, message: str):
        """Executor result handler, also runs in the worker thread."""
        with self._progressLock:
            self._doneCount += 1
            doneCount = self._doneCount
        self._progressChanged.emit(doneCount, len(self._units))

    def _onUnitStarted(self, index: int):
        self._setStatus(index, UPDATE_STATUS_RUNNING, "")
        if index == self._lastOutputIndex:
            self._lastOutputIndex = -1
        if 0 <= index < len(self._items):
            self._unitList.scrollToItem(self._items[index])

    def _onUnitOutput(self, index: int, text: str):
        if text:
            self._unitsWithOutput.add(index)

        lines = []
        for rawLine in (text or "").replace("\r\n", "\n").split("\n"):
            # git progress updates a line with a carriage return
            line = rawLine.split("\r")[-1].rstrip()
            if line:
                lines.append(line)
        if not lines:
            return

        prefix = ""
        if index != self._lastOutputIndex:
            prefix = "[%s] " % self._unitName(index)
            self._lastOutputIndex = index
        self._logView.appendPlainText(prefix + ("\n" + prefix).join(lines))
        scrollBar = self._logView.verticalScrollBar()
        scrollBar.setValue(scrollBar.maximum())

    def _onUnitStatusChanged(self, index: int, status: str, message: str):
        self._setStatus(index, status, message)
        if status != UPDATE_STATUS_FAILED or not message:
            return
        if index in self._unitsWithOutput:
            # the log already holds git's own report, the summary belongs to
            # the row tooltip only
            return
        self._logView.appendPlainText(
            "[%s] %s" % (self._unitName(index), message))

    def _onProgressChanged(self, doneCount: int, total: int):
        self._progressBar.setRange(0, max(1, total))
        self._progressBar.setValue(doneCount)
        self._statusLabel.setText(
            self.tr("Updated %d of %d repositories") % (doneCount, total))

    def _onAbortClicked(self):
        if self._finished or self._aborted:
            return

        self._aborted = True
        self._cancelEvent.set()
        self._abortButton.setEnabled(False)
        self._statusLabel.setText(self.tr("Aborting..."))

        if self._submoduleSource is not None:
            # still waiting for the repository list, no unit started yet
            self._disconnectSubmoduleSignals()
            self._onExecutorFinished()

    def _failureCounts(self):
        updated = 0
        failed = 0
        pending = 0
        for status in self._statuses.values():
            if status in (UPDATE_STATUS_SUCCESS, UPDATE_STATUS_UP_TO_DATE):
                updated += 1
            elif status == UPDATE_STATUS_FAILED:
                failed += 1
            elif status in (UPDATE_STATUS_PENDING, UPDATE_STATUS_RUNNING,
                            UPDATE_STATUS_ABORTED):
                pending += 1
        return updated, failed, pending

    def _onExecutorFinished(self):
        if self._finished:
            return
        self._finished = True

        for index in range(len(self._items)):
            status = self._statuses.get(index, UPDATE_STATUS_PENDING)
            if status in (UPDATE_STATUS_PENDING, UPDATE_STATUS_RUNNING):
                self._setStatus(index, UPDATE_STATUS_ABORTED, "")

        updated, failed, pending = self._failureCounts()
        if self._aborted or pending:
            self._statusLabel.setText(
                self.tr("Aborted: %d updated, %d failed.") % (updated, failed))
        elif failed:
            self._statusLabel.setText(
                self.tr("Finished: %d updated, %d failed.") % (updated, failed))
        elif updated:
            self._statusLabel.setText(
                self.tr("Finished: %d repositories updated.") % updated)
        elif not self._units:
            self._statusLabel.setText(self.tr("Nothing to update."))
        else:
            self._statusLabel.setText(
                self.tr("Finished: %d repositories updated.") % updated)

        self._progressBar.setRange(0, max(1, self._progressBar.maximum()))
        self._abortButton.setEnabled(False)
        self._closeButton.setEnabled(True)

        if updated and self._reloadCallback:
            self._reloadCallback()

    def reject(self):
        if not self._finished:
            self._onAbortClicked()
            return
        super().reject()

    def closeEvent(self, event):
        if not self._finished:
            event.ignore()
            self._onAbortClicked()
            return
        super().closeEvent(event)
