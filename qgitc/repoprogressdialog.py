# -*- coding: utf-8 -*-
"""The shared dialog that runs one git action per repository.

The "Update Repositories" and the "Push" actions both walk the repository list
of the opened working copy, run one git command per repository and report the
result of each. This module owns that flow - the wait for the asynchronously
discovered repository list, the concurrent execution through
:class:`SubmoduleExecutor`, the progress bar, the per-repository list and the
streaming log - while the dialogs supply their units, their action and their
texts.
"""

import threading
from typing import Callable, List, Optional

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import (
    QFontDatabase,
    QTextBlock,
    QTextCharFormat,
    QTextCursor,
    QTextFormat,
)
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QProgressBar,
    QTextEdit,
    QVBoxLayout,
)

from qgitc.applicationbase import ApplicationBase
from qgitc.common import logger
from qgitc.gitutils import Git
from qgitc.repoupdate import UpdateCancelled
from qgitc.submoduleexecutor import SubmoduleExecutor

_MAX_LOG_BLOCKS = 400


class RepoProgressDialog(QDialog):
    """Run one action per repository and report every result.

    The repository list comes from :attr:`ApplicationBase.submodules`, which
    QGitc computed for the opened working copy; :meth:`_buildUnits` turns it
    into units and :class:`SubmoduleExecutor` runs :meth:`_runUnitAction` for
    every unit concurrently. A dialog whose action changes the remotes asks
    for a confirmation first by setting :attr:`_autoStart` to ``False`` and
    starting the execution from :meth:`_submitUnits` instead.

    Subclasses supply the units, the action and the texts. The shared texts
    are returned by methods instead of being literals so every :meth:`tr`
    call stays in the translation context of the dialog that shows it.
    """

    # emitted from the executor thread, the connections are queued
    _unitStarted = Signal(int)
    _unitOutput = Signal(int, str)
    _unitStatusChanged = Signal(int, str, str)
    _progressChanged = Signal(int, int)

    # statuses of the subclass that mark the lifecycle of one unit
    _pendingStatus = "pending"
    _runningStatus = "running"
    _abortedStatus = "aborted"
    _failedStatus = "failed"
    # the statuses counted as a successful result, also used for the reload
    _successStatuses = ()
    # whether the action starts as soon as the units are known
    _autoStart = True

    def __init__(self, parent=None):
        super().__init__(parent)

        self.setModal(True)
        self.setAttribute(Qt.WA_DeleteOnClose, True)
        self.resize(760, 520)

        self._rootDir = Git.REPO_DIR
        self._units: List = []
        self._indexOf = {}
        self._items: List[QListWidgetItem] = []
        self._statuses = {}
        self._aborted = False
        self._finished = False
        self._started = False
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

    # ------------------------------------------------------------------
    # subclass hooks
    # ------------------------------------------------------------------

    def _buildUnits(self, repoPaths: List[str]):
        raise NotImplementedError()

    def _runUnitAction(self, unit, isCancelled, onOutput):
        raise NotImplementedError()

    def _statusText(self, status: str) -> str:
        raise NotImplementedError()

    def _nothingText(self) -> str:
        raise NotImplementedError()

    def _startText(self, total: int) -> str:
        raise NotImplementedError()

    def _progressText(self, doneCount: int, total: int) -> str:
        raise NotImplementedError()

    def _finishedText(self, done: int, failed: int) -> str:
        raise NotImplementedError()

    def _abortedText(self, done: int, failed: int) -> str:
        raise NotImplementedError()

    def _finishedAllText(self, done: int) -> str:
        raise NotImplementedError()

    def _abortButtonText(self) -> str:
        raise NotImplementedError()

    def _abortingText(self) -> str:
        raise NotImplementedError()

    def _scanningText(self) -> str:
        raise NotImplementedError()

    def _readyText(self, total: int) -> str:
        """Return the status text shown before the action starts."""
        if not total:
            return self._nothingText()
        return self._startText(total)

    def _addExtraControls(self, layout):
        """Add the dialog specific widgets above the button box."""

    def _addExtraButtons(self, buttonBox):
        """Add the dialog specific buttons to the button box."""

    def _onUnitsReady(self):
        """Called after the units were populated by a non automatic start."""

    def _hasStarted(self) -> bool:
        """Return whether the action already started.

        A dialog that waits for the user before it starts overrides this so
        that closing it before the confirmation does not abort anything.
        """
        return True

    # ------------------------------------------------------------------
    # ui
    # ------------------------------------------------------------------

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
        self._unitList.currentRowChanged.connect(self._onUnitRowChanged)
        # currentRowChanged does not fire when the user clicks the row that is
        # already current, so re-clicking a repository needs its own signal
        self._unitList.itemClicked.connect(self._onUnitItemClicked)
        layout.addWidget(self._unitList, 1)

        self._logView = QPlainTextEdit(self)
        self._logView.setReadOnly(True)
        self._logView.setMaximumBlockCount(_MAX_LOG_BLOCKS)
        self._logView.setFont(
            QFontDatabase.systemFont(QFontDatabase.FixedFont))
        layout.addWidget(self._logView, 2)

        self._addExtraControls(layout)

        self._buttonBox = QDialogButtonBox(self)
        self._abortButton = self._buttonBox.addButton(
            self._abortButtonText(), QDialogButtonBox.ActionRole)
        self._closeButton = self._buttonBox.addButton(
            QDialogButtonBox.Close)
        self._closeButton.setEnabled(False)
        self._abortButton.clicked.connect(self._onAbortClicked)
        self._closeButton.clicked.connect(self.reject)
        self._addExtraButtons(self._buttonBox)
        layout.addWidget(self._buttonBox)

    def _populateUnits(self):
        self._unitList.clear()
        self._items = []
        self._statuses = {}
        self._lastOutputIndex = -1
        self._unitsWithOutput = set()

        total = len(self._units)
        for index in range(total):
            item = QListWidgetItem(self._unitList)
            self._items.append(item)
            self._setStatus(index, self._pendingStatus, "")

        self._progressBar.setRange(0, max(1, total))
        self._progressBar.setValue(0)
        self._statusLabel.setText(self._readyText(total))

    def _submitUnits(self):
        self._started = True
        self._abortButton.setEnabled(True)
        self._statusLabel.setText(self._startText(len(self._units)))
        self._executor.submit(
            {unit.relativePath: unit for unit in self._units},
            self._runUnit, self._onUnitResult)

    # ------------------------------------------------------------------
    # repository discovery
    # ------------------------------------------------------------------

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
        window would then act on the opened repository only - silently
        skipping its submodules. The application reports the scan through
        ``submoduleAvailable`` (list grew) and ``submoduleSearchCompleted``
        (scan done), so no polling is needed.
        """
        app = ApplicationBase.instance()

        self._statusLabel.setText(self._scanningText())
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
        # pushed or updated on its own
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
            # the opened repository is always part of the action
            repoPaths.insert(0, ".")

        self._units = self._buildUnits(repoPaths)
        self._indexOf = {unit.relativePath: index
                         for index, unit in enumerate(self._units)}
        self._populateUnits()

        if self._aborted or not self._units:
            self._onExecutorFinished()
            return
        if self._autoStart:
            self._submitUnits()
        else:
            self._onUnitsReady()

    def setReloadCallback(self, callback: Callable[[], None]):
        self._reloadCallback = callback

    # ------------------------------------------------------------------
    # unit execution
    # ------------------------------------------------------------------

    def _isCancelled(self) -> bool:
        return self._cancelEvent.is_set()

    def _unitName(self, index: int) -> str:
        if 0 <= index < len(self._units):
            return self._units[index].displayName
        return ""

    def _runUnit(self, relativePath: str, unit, cancelEvent=None):
        """Executor action: run the subclass action, in a worker thread."""
        index = self._indexOf.get(relativePath, -1)
        if index < 0:
            return None

        self._unitStarted.emit(index)
        if self._isCancelled():
            # the abort arrived before this unit could start: do not spend a
            # git process on it
            self._unitStatusChanged.emit(index, self._abortedStatus, "")
            return (relativePath, self._abortedStatus, "")

        try:
            status, message = self._runUnitAction(
                unit, self._isCancelled,
                lambda text: self._unitOutput.emit(index, text))
        except UpdateCancelled:
            status, message = self._abortedStatus, ""
        except Exception as e:
            logger.exception("failed to run the action for %s",
                             unit.absolutePath)
            status, message = self._failedStatus, str(e)

        self._unitStatusChanged.emit(index, status, message)
        return (relativePath, status, message)

    def _onUnitResult(self, relativePath: str, status: str, message: str):
        """Executor result handler, also runs in the worker thread."""
        with self._progressLock:
            self._doneCount += 1
            doneCount = self._doneCount
        self._progressChanged.emit(doneCount, len(self._units))

    # ------------------------------------------------------------------
    # unit status presentation
    # ------------------------------------------------------------------

    def _statusColor(self, status: str):
        app = ApplicationBase.instance()
        if not app:
            return None
        schema = app.colorSchema()
        if status in self._successStatuses:
            return schema.ResolvedFg
        if status == self._failedStatus:
            return schema.ConflictFg
        return None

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

    def _onUnitStarted(self, index: int):
        self._setStatus(index, self._runningStatus, "")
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
        self._appendLogText(prefix + ("\n" + prefix).join(lines), index)

    def _onUnitStatusChanged(self, index: int, status: str, message: str):
        self._setStatus(index, status, message)
        if status != self._failedStatus:
            return
        if message and index not in self._unitsWithOutput:
            # a unit that failed before printing anything has no output to
            # paint red, so surface git's own failure message instead
            self._appendLogText(
                "[%s] %s" % (self._unitName(index), message), index)
        self._colorUnitOutput(index)

    def _appendLogText(self, text: str, index: int):
        """Append *text* to the log and tag its blocks with *index*.

        The tag is a block user state, so clicking a repository in the list
        can find its output again without searching the visible prefixes:
        consecutive output of one repository only prefixes its first chunk.
        """
        scrollBar = self._logView.verticalScrollBar()
        # keep a position the user scrolled to; only follow the tail while the
        # view is already at the bottom
        followTail = scrollBar.value() >= scrollBar.maximum()

        # Insert through a document cursor with an explicit format instead of
        # appendPlainText: appending inherits the character format under the
        # widget cursor, so once a failed unit has been located (and painted
        # red) every later line would be red as well.
        document = self._logView.document()
        cursor = QTextCursor(document)
        cursor.movePosition(QTextCursor.End)
        cursor.beginEditBlock()
        if not document.isEmpty():
            cursor.insertBlock()
        cursor.insertText(text, QTextCharFormat())
        cursor.endEditBlock()

        block = self._logView.document().lastBlock()
        for _ in range(text.count("\n") + 1):
            if not block.isValid():
                break
            block.setUserState(index + 1)
            block = block.previous()

        if followTail:
            scrollBar.setValue(scrollBar.maximum())

    def _unitOutputBlocks(self, index: int):
        """Yield every log block that holds output of the unit at *index*."""
        state = index + 1
        block = self._logView.document().begin()
        while block.isValid():
            if block.userState() == state:
                yield block
            block = block.next()

    def _findUnitOutputBlock(self, index: int):
        for block in self._unitOutputBlocks(index):
            return block
        return None

    def _onUnitRowChanged(self, row: int):
        if row < 0:
            return
        self._scrollLogToUnit(row)

    def _onUnitItemClicked(self, item: QListWidgetItem):
        row = self._unitList.row(item)
        if row < 0:
            return
        self._scrollLogToUnit(row)

    def _scrollLogToUnit(self, index: int):
        """Move the log view to the first line the unit at *index* wrote.

        The view is positioned explicitly instead of relying on
        ``ensureCursorVisible`` alone: that only scrolls the minimal amount,
        so a line that already is on screen does not move at all, which made
        clicking a repository look like it did nothing.  The located line is
        also marked with a background so it stays findable when the view
        cannot scroll (the line already is at the top or the log ends right
        there).  The marker only paints the background, so a failed line keeps
        its error color.
        """
        block = self._findUnitOutputBlock(index)
        if block is None:
            # the unit has not written anything yet; drop a marker left by the
            # previously located repository instead of pointing at its output
            self._logView.setExtraSelections([])
            return
        blockCursor = QTextCursor(block)
        self._logView.setTextCursor(blockCursor)
        self._logView.ensureCursorVisible()
        # scrolling the rest of the way up makes the located line the first
        # visible one; the scroll bar counts visual lines (wrapped lines count
        # more than once), so the remaining distance is measured in line
        # heights instead of block numbers
        lineHeight = self._logView.fontMetrics().lineSpacing()
        if lineHeight <= 0:
            return
        steps = int(self._logView.cursorRect(blockCursor).top() // lineHeight)
        if steps > 0:
            bar = self._logView.verticalScrollBar()
            bar.setValue(bar.value() + steps)
        self._markUnitOutput(block)

    def _markUnitOutput(self, block: QTextBlock):
        """Paint a full-width background under the located output line."""
        app = ApplicationBase.instance()
        if not app:
            return
        color = app.colorSchema().HighlightLineBg
        if not color.isValid():
            return

        selection = QTextEdit.ExtraSelection()
        selection.format.setBackground(color)
        selection.format.setProperty(QTextFormat.FullWidthSelection, True)
        cursor = QTextCursor(block)
        cursor.clearSelection()
        selection.cursor = cursor
        self._logView.setExtraSelections([selection])

    def _colorUnitOutput(self, index: int):
        """Paint the whole output of a failed unit in the error color."""
        app = ApplicationBase.instance()
        if not app:
            return
        color = app.colorSchema().ConflictFg
        if not color.isValid():
            return

        fmt = QTextCharFormat()
        fmt.setForeground(color)
        for block in self._unitOutputBlocks(index):
            cursor = QTextCursor(block)
            cursor.select(QTextCursor.BlockUnderCursor)
            cursor.mergeCharFormat(fmt)

    def _onProgressChanged(self, doneCount: int, total: int):
        self._progressBar.setRange(0, max(1, total))
        self._progressBar.setValue(doneCount)
        self._statusLabel.setText(self._progressText(doneCount, total))

    # ------------------------------------------------------------------
    # finishing
    # ------------------------------------------------------------------

    def _onAbortClicked(self):
        if self._finished or self._aborted:
            return

        self._aborted = True
        self._cancelEvent.set()
        self._abortButton.setEnabled(False)
        self._statusLabel.setText(self._abortingText())

        if self._submoduleSource is not None:
            # still waiting for the repository list, no unit started yet
            self._disconnectSubmoduleSignals()
            self._onExecutorFinished()
        elif not self._started:
            self._onExecutorFinished()

    def _failureCounts(self):
        done = 0
        failed = 0
        pending = 0
        for status in self._statuses.values():
            if status in self._successStatuses:
                done += 1
            elif status == self._failedStatus:
                failed += 1
            elif status in (self._pendingStatus, self._runningStatus,
                            self._abortedStatus):
                pending += 1
        return done, failed, pending

    def _onExecutorFinished(self):
        if self._finished:
            return
        self._finished = True

        for index in range(len(self._items)):
            status = self._statuses.get(index, self._pendingStatus)
            if status in (self._pendingStatus, self._runningStatus):
                self._setStatus(index, self._abortedStatus, "")

        done, failed, pending = self._failureCounts()
        if self._aborted or pending:
            self._statusLabel.setText(self._abortedText(done, failed))
        elif failed:
            self._statusLabel.setText(self._finishedText(done, failed))
        elif not self._units:
            self._statusLabel.setText(self._nothingText())
        else:
            self._statusLabel.setText(self._finishedAllText(done))

        self._progressBar.setRange(0, max(1, self._progressBar.maximum()))
        self._abortButton.setEnabled(False)
        self._closeButton.setEnabled(True)

        if done and self._reloadCallback:
            self._reloadCallback()

    def reject(self):
        if not self._finished and self._hasStarted():
            self._onAbortClicked()
            return
        super().reject()

    def closeEvent(self, event):
        if not self._finished and self._hasStarted():
            event.ignore()
            self._onAbortClicked()
            return
        super().closeEvent(event)
