# -*- coding: utf-8 -*-

import os

from PySide6.QtCore import QThread

from qgitc.common import logger
from qgitc.gitutils import Git, GitProcess
from qgitc.subprocessrunner import StreamingProcess


class FindSubmoduleThread(QThread):
    BUILD_DIR_NAMES = {"build", "debug", "release"}

    def __init__(self, repoDir, parent=None):
        super(FindSubmoduleThread, self).__init__(parent)

        self.setRepoDir(repoDir)
        self._submodules = []
        # The git child process is Qt-free (see qgitc.subprocessrunner) so
        # nothing in this worker thread creates, starts or destroys a Qt
        # object: QProcess::start() holds the Python GIL while PySide does not
        # release it, and ~QObject needs the GIL while holding a Qt lock, which
        # deadlocks against the GUI thread. Keep the runner on the instance so
        # run() does not rely on garbage collection inside this thread.
        self._process = None

    def setRepoDir(self, repoDir):
        self._repoDir = os.path.normcase(os.path.normpath(repoDir))

    @property
    def submodules(self):
        if self.isFinished() and not self.isInterruptionRequested():
            return self._submodules
        return []

    def _isIgnoredPath(self, relPath):
        if not relPath:
            return False

        relPath = relPath.replace("\\", "/")
        data = Git.checkOutput(["check-ignore", "--", relPath],
                               text=True, repoDir=self._repoDir)
        return bool(data and data.strip())

    def _isBuildDirPath(self, relPath):
        if not relPath:
            return False

        parts = [p.lower() for p in relPath.replace("\\", "/").split("/") if p]
        return any(
            part.startswith(name) or part.endswith(name)
            for part in parts
            for name in self.BUILD_DIR_NAMES
        )

    def _filterIgnoredSubdirs(self, root, subdirs):
        if not subdirs:
            return []

        relRoot = os.path.relpath(root, self._repoDir)
        if relRoot == ".":
            relRoot = ""

        filteredSubdirs = []
        for subdir in subdirs:
            relPath = subdir if not relRoot else os.path.join(relRoot, subdir)
            if self._isBuildDirPath(relPath) and self._isIgnoredPath(relPath):
                continue
            filteredSubdirs.append(subdir)
        return filteredSubdirs

    def _runGitSubmodule(self):
        """Run ``git submodule foreach`` and return (exitCode, stdout)."""
        gitBin = GitProcess.GIT_BIN
        if not gitBin:
            return None, b""

        process = StreamingProcess(
            [gitBin, "submodule", "foreach", "--quiet", "echo $name"],
            cwd=self._repoDir)
        self._process = process

        data = b""
        exitCode = None
        try:
            process.start()
        except OSError as e:
            # A failed start simply falls back to the file walk below (e.g.
            # broken git binary), so it must not block the thread.
            logger.warning("Failed to start git submodule: %s", e)
            return None, b""

        try:
            while True:
                stdout, _stderr, done = process.pump(0.05)
                data += stdout
                if done:
                    exitCode = process.poll()
                    break
                if self.isInterruptionRequested():
                    break
        finally:
            process.close()

        return exitCode, data

    def run(self):
        self._submodules.clear()
        if self.isInterruptionRequested():
            return

        # try git submodule first
        exitCode, data = self._runGitSubmodule()

        if self.isInterruptionRequested():
            return

        if exitCode == 0 and data:
            self._submodules = data.decode("utf-8").rstrip().split('\n')
            self._submodules.insert(0, ".")
            return

        submodules = []
        # some projects may not use submodule or subtree
        max_level = 5 + self._repoDir.count(os.path.sep)
        for root, subdirs, files in os.walk(self._repoDir, topdown=True):
            if self.isInterruptionRequested():
                return
            isRepoRoot = os.path.normcase(root) == self._repoDir

            if not isRepoRoot and (".git" in subdirs or ".git" in files):
                directory = root.replace(self._repoDir + os.sep, "")
                if directory and Git.isRepoRoot(root):
                    submodules.append(directory)

            if root.count(os.path.sep) >= max_level or root.endswith(".git"):
                del subdirs[:]
            else:
                # ignore all '.dir'
                visibleSubdirs = [d for d in subdirs if not d.startswith(".")]
                subdirs[:] = self._filterIgnoredSubdirs(root, visibleSubdirs)

        if submodules:
            submodules.insert(0, '.')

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
