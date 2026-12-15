# -*- coding: utf-8 -*-

import os

from PySide6.QtCore import QThread

from qgitc.repodiscovery import RepositoryDiscovery


class FindSubmoduleThread(QThread):
    BUILD_DIR_NAMES = RepositoryDiscovery.BUILD_DIR_NAMES

    def __init__(self, repoDir, parent=None):
        super(FindSubmoduleThread, self).__init__(parent)

        self.setRepoDir(repoDir)
        self._submodules = []
        # The git child process is Qt-free (see qgitc.subprocessrunner) so
        # nothing in this worker thread creates, starts or destroys a Qt
        # object: QProcess::start() holds the Python GIL while PySide does not
        # release it, and ~QObject needs the GIL while holding a Qt lock, which
        # deadlocks against the GUI thread. The attribute also backs
        # releaseProcessors(), which callers use to drop the child explicitly.
        self._process = None
        self._discovery = None

    def setRepoDir(self, repoDir):
        self._repoDir = os.path.normcase(os.path.normpath(repoDir))

    @property
    def submodules(self):
        if self.isFinished() and not self.isInterruptionRequested():
            return self._submodules
        return []

    def _onProcess(self, process):
        self._process = process

    def run(self):
        self._submodules.clear()
        if self.isInterruptionRequested():
            return

        # the scan itself is Qt-free and shared with the command line
        self._discovery = RepositoryDiscovery(
            self._repoDir, self.isInterruptionRequested, self._onProcess)
        submodules = self._discovery.discover()
        self._process = self._discovery.process

        if self.isInterruptionRequested():
            return
        self._submodules = submodules

    def requestInterruption(self):
        # run()'s pump polls isInterruptionRequested() every 50ms, so no
        # cross-thread Qt call is needed to wake it up.
        super().requestInterruption()

    def releaseProcessors(self):
        """Drop the runner created by run().

        The object is Qt-free, so this is only bookkeeping; it stays for the
        callers that release the thread's resources from the GUI thread.
        """
        self._process = None
