# -*- coding: utf-8 -*-

import time
from typing import List

from PySide6.QtCore import QMetaObject, QObject, Qt, QThread, Signal

from qgitc.applicationbase import ApplicationBase
from qgitc.common import Commit, logger
from qgitc.logsfetcherqprocessworker import LogsFetcherQProcessWorker
from qgitc.logsfetcherworkerbase import LogsFetcherWorkerBase


class LogsFetcher(QObject):

    localChangesAvailable = Signal(Commit, Commit)
    # see LogsFetcherWorkerBase.logsAvailable for why this is `object`
    logsAvailable = Signal(object)
    fetchFinished = Signal(int)
    fetchTooSlow = Signal(int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._worker: LogsFetcherWorkerBase = None
        self._thread: QThread = None
        self._submodules: List[str] = []
        self._errorData = b''
        self._threads: List[QThread] = []
        self._beginTime = None
        self._pendingWorkers: dict = {}  # thread → worker, keeps ref alive until thread.finished

    def setSubmodules(self, submodules: List[str]):
        # Snapshot the list: the application clears its shared submodule list
        # in place when the repository changes, and a running fetch must keep
        # the mode it was started with.
        self._submodules = list(submodules) if submodules else []

    def fetch(self, *args, branchDir=None):
        self.cancel()
        self._errorData = b''
        # always detect local changes for single repo
        noLocalChanges = len(self._submodules) > 0 and not ApplicationBase.instance(
        ).settings().detectLocalChanges()

        self._worker = LogsFetcherQProcessWorker(
            self._submodules, branchDir, noLocalChanges, *args)
        self._worker.logsAvailable.connect(self._onLogsAvailable)
        self._worker.fetchFinished.connect(self._onFetchFinished)
        self._worker.localChangesAvailable.connect(
            self._onLocalChangesAvailable)

        self._thread = QThread()
        self._thread.finished.connect(self._onThreadFinished)
        self._thread.started.connect(self._worker.run)
        self._worker.moveToThread(self._thread)
        self._thread.start()

        self._threads.append(self._thread)
        self._pendingWorkers[self._thread] = self._worker
        if self._worker.needReportSlowFetch():
            self._beginTime = time.time()

    def cancel(self, force=False):
        if self._worker:
            self._worker.logsAvailable.disconnect(self._onLogsAvailable)
            self._worker.fetchFinished.disconnect(self._onFetchFinished)
            self._worker.localChangesAvailable.disconnect(
                self._onLocalChangesAvailable)
            self._worker.requestInterruption()
            self._worker = None

        if self._thread:
            if self._thread.isRunning():
                self._thread.quit()
                if force and ApplicationBase.instance().terminateThread(self._thread):
                    self._threads.remove(self._thread)
                    worker = self._pendingWorkers.pop(self._thread, None)
                    if worker:
                        worker.releaseFinishedFetchers()
                        worker.deleteLater()
                    logger.warning("Terminating logs fetcher thread")
            # If thread is not running, _onThreadFinished should have
            # already cleaned up _threads and _pendingWorkers.
            self._thread = None

        if not force:
            return

        for thread in self._threads:
            worker = self._pendingWorkers.pop(thread, None)
            if worker:
                worker.releaseFinishedFetchers()
                worker.deleteLater()
            ApplicationBase.instance().terminateThread(thread)
        self._threads.clear()

    def isLoading(self):
        return self._thread is not None and \
            self._thread.isRunning()

    def _onLogsAvailable(self, logs: List[Commit]):
        worker = self.sender()
        if worker == self._worker:
            self.logsAvailable.emit(logs)
            # receivers are called synchronously, so the batch is done by now;
            # let the worker queue the next one
            QMetaObject.invokeMethod(
                worker, "logsConsumed", Qt.QueuedConnection)
        else:
            logger.info("_onLogsAvailable but thread changed")

    def _onFetchFinished(self, exitCode):
        worker: LogsFetcherWorkerBase = self.sender()
        if not worker:
            return

        if worker == self._worker:
            report = worker.needReportSlowFetch()
            self._errorData = self._worker.errorData
            # Capture the thread before emitting: a slot connected to
            # fetchFinished may synchronously cancel() or start a new fetch,
            # which clears or replaces _thread (and already quits this one).
            thread = self._thread
            self.fetchFinished.emit(exitCode)
            # Defer _worker cleanup until thread.finished fires —
            # setting _worker=None here would release the Python
            # reference while the thread is still alive, letting GC
            # destroy the worker's Qt objects (its fetchers own timers)
            # cross-thread.
            if thread is not None and thread is self._thread:
                thread.quit()
            if report:
                seconds = int(time.time() - self._beginTime)
                if seconds > 15:
                    self.fetchTooSlow.emit(seconds)
        else:
            logger.info("_onFetchFinished but thread changed")

    def _onLocalChangesAvailable(self, lccCommit: Commit, lucCommit: Commit):
        worker = self.sender()
        if worker == self._worker:
            self.localChangesAvailable.emit(lccCommit, lucCommit)
        else:
            logger.info("_onLocalChangesAvailable but thread changed")

    def _onThreadFinished(self):
        thread = self.sender()
        if thread in self._threads:
            self._threads.remove(thread)
        # Clean up the worker now that its thread has fully stopped.
        # This avoids releasing Python wrappers for Qt objects owned by the
        # worker while the thread is still running.
        worker = self._pendingWorkers.pop(thread, None)
        if worker:
            # Destroy the fetchers in the GUI thread. Destroying QObjects in
            # the worker thread deadlocks: the worker holds Qt object locks
            # and waits for the Python GIL, while the GUI thread holds the
            # GIL and waits for those Qt locks.
            worker.releaseFinishedFetchers()
            # The thread has fully stopped, so dropping the worker's
            # retained data cannot race with it. This is the safety net for
            # paths that skip the end-of-fetch release (e.g. a run() that
            # raised); without it a lingering worker wrapper would retain
            # the whole commit set.
            worker.releaseData()
            worker.deleteLater()
        if thread is self._thread:
            self._worker = None
            self._thread = None

    @property
    def errorData(self):
        return self._errorData
