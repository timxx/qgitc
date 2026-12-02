# -*- coding: utf-8 -*-
from qgitc import findsubmodules
from qgitc.findsubmodules import FindSubmoduleThread
from qgitc.gitutils import GitProcess
from qgitc.subprocessrunner import StreamingProcess
from tests.base import TestBase


class TestFindSubmoduleThread(TestBase):

    def createSubRepo(self):
        return True

    def testStartFailureFallsBackToFileWalk(self):
        """A failed process start must not hang the thread forever.

        Without a running child the thread used to block until interrupted and
        submodules were never discovered (e.g. broken git binary); a failed
        start must fall back to the file walk instead.
        """
        oldBin = GitProcess.GIT_BIN
        GitProcess.GIT_BIN = "definitely-not-a-git-binary.exe"
        try:
            thread = FindSubmoduleThread(self.gitDir.name)
            thread.start()
            self.wait(5000, thread.isRunning)
        finally:
            GitProcess.GIT_BIN = oldBin

        self.assertFalse(thread.isRunning())
        self.assertIn("subRepo", thread.submodules)

    def testRunnerIsQtFree(self):
        """run() must not start a QProcess in the worker thread.

        ``QProcess::start()`` holds the Python GIL on PySide6 while it waits
        for a Qt connection lock, and destroying a QObject in this thread needs
        the GIL while holding that same lock, so the two sides deadlock against
        the GUI thread (see 451e73a9/50b04e8d). run() therefore drives a plain
        subprocess runner and only keeps it as bookkeeping.
        """
        thread = FindSubmoduleThread(self.gitDir.name)
        thread.start()
        self.wait(5000, thread.isRunning)

        self.assertFalse(thread.isRunning())
        self.assertIsNotNone(thread._process)
        self.assertIsInstance(thread._process, StreamingProcess)
        self.assertTrue(thread.submodules)

        thread.releaseProcessors()
        self.assertIsNone(thread._process)

    def testWorkerImportsNoQProcess(self):
        self.assertFalse(hasattr(findsubmodules, "QProcess"))
