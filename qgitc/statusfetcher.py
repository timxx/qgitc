# -*- coding: utf-8 -*-

from PySide6.QtCore import Signal

from qgitc.applicationbase import ApplicationBase
from qgitc.cancelevent import CancelEvent
from qgitc.common import fullRepoDir, logger
from qgitc.gitutils import Git
from qgitc.submoduleexecutor import SubmoduleExecutor


def _joinRepoPath(submodule, path: str) -> str:
    """Prefix a git-reported path with its top-level submodule name."""
    if not submodule or submodule == '.':
        return path

    if submodule.endswith('/'):
        return submodule + path

    return submodule + '/' + path


def _fetchStatusGit(submodule, cancelEvent: CancelEvent, showUntrackedFiles=True, showIgnoredFiles=False):
    repoDir = fullRepoDir(submodule)
    if not Git.isRepoRoot(repoDir):
        return None, None

    try:
        data = Git.status(repoDir, showUntrackedFiles, showIgnoredFiles)
        if not data:
            return None, None
    except Exception:
        logger.exception("Error fetching status for `%s`", repoDir)
        return None, None

    if cancelEvent.isSet():
        logger.debug(
            "Cancel event set, aborting status fetch for `%s`", repoDir)
        return None, None

    lines = data.rstrip(b'\0').split(b'\0')
    result = []
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1

        assert (len(line) > 3)
        if line[2] != 32:
            logger.warning("Unexpected status line `%s`", line.decode())
            continue

        status = line[:2].decode()
        file = line[3:].decode()
        # Keep the path as git spelled it: git always separates with '/'
        # and marks an untracked directory with a trailing '/'. normpath
        # would drop that mark and mix separators on Windows.
        repoFile = _joinRepoPath(submodule, file)

        oldRepoFile = None
        # rename followed by old name
        if status[0] == 'R' and i < len(lines):
            oldFile = lines[i].decode()
            oldRepoFile = _joinRepoPath(submodule, oldFile)
            i += 1

        result.append((status, repoFile, oldRepoFile))

    logger.debug("Status fetch result for `%s`: %s", repoDir, result)

    return submodule, result


class StatusFetcher(SubmoduleExecutor):
    resultAvailable = Signal(str, list)
    branchInfoAvailable = Signal(str, str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._delayedTask = []
        self._showUntrackedFiles = True
        self._showIgnoredFiles = False
        self._needCheckBranch = False
        self._span = None

    def fetch(self, submodules):
        self._needCheckBranch = len(submodules) > 1
        self.submit(submodules, self._fetchStatus, self._onResultAvailable)
        logger.debug("Begin fetch submodules: %s", ",".join(
            submodules) if submodules else "None")

        self._span = ApplicationBase.instance().telemetry().startTrace("fetchStatus")
        self._span.addTag("sm_count", len(submodules))

    def cancel(self, force=False):
        super().cancel(force)
        # do not use clear, as we don't copy the list
        self._delayedTask = []
        if self._span:
            self._span.setStatus(False, "Cancelled")
            self._span.end()
            self._span = None

    def addTask(self, submodules):
        self._delayedTask.extend(submodules)

    def onFinished(self):
        # Same rule as SubmoduleExecutor.onFinished(): a late finished() from
        # a thread that was already detached must not complete the fetch that
        # replaced it, or CommitWindow re-enables its reload button while the
        # status is still being fetched.
        if self.sender() is not self._thread:
            return

        self._thread = None
        if self._delayedTask:
            self.fetch(self._delayedTask)
        else:
            self.finished.emit()
        if self._span:
            self._span.setStatus(True)
            self._span.end()
            self._span = None

    def _onResultAvailable(self, repoDir, result):
        if not result:
            return
        self.resultAvailable.emit(repoDir, result)

        if self._needCheckBranch:
            branch = Git.activeBranch(fullRepoDir(repoDir))
            self.branchInfoAvailable.emit(repoDir, branch)

    def setShowUntrackedFiles(self, showUntrackedFiles: bool):
        self._showUntrackedFiles = showUntrackedFiles

    def setShowIgnoredFiles(self, showIgnoredFiles: bool):
        self._showIgnoredFiles = showIgnoredFiles

    def fetchStatus(self, submodule, cancelEvent: CancelEvent):
        _, result = self._fetchStatus(submodule, None, cancelEvent)
        if result:
            self.resultAvailable.emit(submodule, result)

    def _fetchStatus(self, submodule, userData, cancelEvent: CancelEvent):
        return _fetchStatusGit(
            submodule, cancelEvent, self._showUntrackedFiles, self._showIgnoredFiles)
