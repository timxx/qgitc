# -*- coding: utf-8 -*-
"""Discover the repositories of one working copy without Qt.

The GUI scans the opened repository in a :class:`FindSubmoduleThread`; the
``qgitc pull`` / ``qgitc push`` commands need the same repository list
without creating a Qt application. The scan therefore lives here, free of any
Qt object, and both callers share it.
"""

import os

from qgitc.common import logger
from qgitc.gitutils import Git, GitProcess
from qgitc.subprocessrunner import StreamingProcess


class RepositoryDiscovery:
    """Find the opened repository and the repositories below it."""

    BUILD_DIR_NAMES = {"build", "debug", "release"}

    def __init__(self, repoDir, isCancelled=None, onProcess=None):
        self._repoDir = os.path.normcase(os.path.normpath(repoDir))
        self._isCancelled = isCancelled
        self._onProcess = onProcess
        # the git child currently (or last) driven by this scan
        self.process = None

    def _cancelled(self):
        return bool(self._isCancelled and self._isCancelled())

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

        parts = [p.lower() for p in relPath.replace("\\", "/").split("/")
                 if p]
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
        self.process = process
        if self._onProcess:
            self._onProcess(process)

        data = b""
        exitCode = None
        try:
            process.start()
        except OSError as e:
            # A failed start simply falls back to the file walk below (e.g.
            # broken git binary), so it must not block the scan.
            logger.warning("Failed to start git submodule: %s", e)
            return None, b""

        try:
            while True:
                stdout, _stderr, done = process.pump(0.05)
                data += stdout
                if done:
                    exitCode = process.poll()
                    break
                if self._cancelled():
                    break
        finally:
            process.close()

        return exitCode, data

    def discover(self):
        """Return ``"."`` plus the repo-relative paths below the root."""
        # try git submodule first
        exitCode, data = self._runGitSubmodule()

        if self._cancelled():
            return []

        if exitCode == 0 and data:
            submodules = data.decode("utf-8").rstrip().split('\n')
            submodules.insert(0, ".")
            return submodules

        submodules = []
        # some projects may not use submodule or subtree
        maxLevel = 6 + self._repoDir.count(os.path.sep)
        for root, subdirs, files in os.walk(self._repoDir, topdown=True):
            if self._cancelled():
                return []
            isRepoRoot = os.path.normcase(root) == self._repoDir

            if not isRepoRoot and (".git" in subdirs or ".git" in files):
                directory = root.replace(self._repoDir + os.sep, "")
                if directory and Git.isRepoRoot(root):
                    submodules.append(directory)

            if root.count(os.path.sep) >= maxLevel or root.endswith(".git"):
                del subdirs[:]
            else:
                # ignore all '.dir'
                visibleSubdirs = [d for d in subdirs if not d.startswith(".")]
                subdirs[:] = self._filterIgnoredSubdirs(root, visibleSubdirs)

        if submodules:
            submodules.insert(0, ".")
        return submodules


def discoverRepositories(repoDir, isCancelled=None, onProcess=None):
    """Return ``"."`` plus the repo-relative paths below *repoDir*.

    The scan first asks git for the submodule paths and falls back to a
    bounded directory walk for working copies that keep plain nested
    repositories. *onProcess* is called with every git child the scan starts,
    so a caller may keep it for interruption bookkeeping.
    """
    return RepositoryDiscovery(repoDir, isCancelled, onProcess).discover()
