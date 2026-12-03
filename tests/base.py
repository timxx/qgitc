# -*- coding: utf-8 -*-
import faulthandler
import logging
import os
import shutil
import stat
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime
from functools import partial
from unittest.mock import patch

from PySide6.QtCore import (
    QElapsedTimer,
    QMessageLogContext,
    QThread,
    QtMsgType,
    qInstallMessageHandler,
)
from shiboken6 import delete

from qgitc.application import Application
from qgitc.common import logger
from qgitc.gitutils import Git, GitProcess

knownQtWarnings = [
    "This plugin does not support propagateSizeHints()",
    "This plugin does not support raise()",
]


def _timeoutHandler(testId: str, timeoutSeconds: float):
    """Force exit when test timeout fires."""
    msg = f"\nTEST TIMEOUT: {testId} exceeded {timeoutSeconds}s\n"
    sys.stderr.write(msg)
    # a frozen test is only debuggable with the stacks that froze it
    faulthandler.dump_traceback()
    sys.stderr.flush()
    os._exit(1)


def _armHangWatchdog(timeoutSeconds: float):
    """Arm the watchdog that survives a GIL-bound freeze.

    faulthandler's watchdog runs in a C thread, so unlike the
    threading.Timer used alongside it, it fires even when no Python thread
    can run. It dumps every thread's stack and exits non-zero, which turns a
    silent hang (until the whole CI job times out) into a failed test run
    with a diagnosis.
    """
    if not faulthandler.is_enabled():
        faulthandler.enable()
    faulthandler.dump_traceback_later(timeoutSeconds, exit=True)


def _cancelHangWatchdog():
    faulthandler.cancel_dump_traceback_later()


def _qt_message_handler(type: QtMsgType, context: QMessageLogContext, msg: str):
    if type == QtMsgType.QtWarningMsg and msg in knownQtWarnings:
        return

    if msg.startswith("QApplication::regClass: Registering window class"):
        return

    if msg.startswith("QFontDatabase: Cannot find font directory"):
        return

    print(msg)


def _setup_logging():
    rootLogger = logging.getLogger()
    rootLogger.setLevel(logging.WARNING)

    handler = logging.StreamHandler()
    formatter = logging.Formatter(
        "[%(levelname)s][%(asctime)s]%(filename)s:%(lineno)d - %(message)s")
    handler.setFormatter(formatter)

    rootLogger.addHandler(handler)

    qInstallMessageHandler(_qt_message_handler)


def createRepo(dir, url="https://foo.com/bar/test.git"):
    if not os.path.exists(dir):
        os.makedirs(dir)

    Git.checkOutput(["init", "-bmain"], repoDir=dir)
    Git.checkOutput(["config", "--local", "user.name", "foo"], repoDir=dir)
    Git.checkOutput(["config", "--local", "user.email",
                    "foo@bar.com"], repoDir=dir)
    Git.checkOutput(["config", "--local", "remote.origin.url",
                    url], repoDir=dir)

    with open(os.path.join(dir, "README.md"), "w") as f:
        f.write("# Test Submodule Repo\n")

    date = datetime.fromtimestamp(
        datetime.now().timestamp() - 3600).strftime("%Y-%m-%d %H:%M:%S")

    Git.addFiles(repoDir=dir, files=["README.md"])
    Git.commit("Initial commit", repoDir=dir, date=date)

    with open(os.path.join(dir, "test.py"), "w") as f:
        f.write("#!/usr/bin/python3\n")
        f.write("print('Hello, World!')\n")

    date = datetime.fromtimestamp(
        datetime.now().timestamp() - 1800).strftime("%Y-%m-%d %H:%M:%S")
    Git.addFiles(repoDir=dir, files=["test.py"])
    Git.commit("Add test.py", repoDir=dir, date=date)


def createEmptyRepo(dir):
    """Create a repository with no commit yet (unborn HEAD)."""
    if not os.path.exists(dir):
        os.makedirs(dir)

    Git.checkOutput(["init", "-bmain"], repoDir=dir)
    Git.checkOutput(["config", "--local", "user.name", "foo"], repoDir=dir)
    Git.checkOutput(["config", "--local", "user.email",
                    "foo@bar.com"], repoDir=dir)


def addSubmoduleRepo(dir, submoduleDir, subdir):
    Git.checkOutput(["-c", "protocol.file.allow=always",
                    "submodule", "add", submoduleDir, subdir], repoDir=dir)
    Git.commit("Add submodule", repoDir=dir)


class TemporaryDirectory:
    def __init__(self):
        self.name = tempfile.mkdtemp()

    def __repr__(self):
        return "<{} {!r}>".format(self.__class__.__name__, self.name)

    def __enter__(self):
        return self.name

    def __exit__(self, exc, value, tb):
        self.cleanup()

    def cleanup(self):
        def removeReadonly(func, path, _):
            os.chmod(path, stat.S_IWRITE)
            func(path)

        try:
            if os.path.exists(self.name):
                if sys.version_info < (3, 12):
                    shutil.rmtree(self.name, onerror=removeReadonly)
                else:
                    shutil.rmtree(self.name, onexc=removeReadonly)
        except:
            pass


_setup_logging()


# see https://github.com/nedbat/coveragepy/issues/686
_original_qthread_init = QThread.__init__


def _run_with_trace(instance):
    logger.info("run Thread %s", instance)
    if "coverage" in sys.modules:
        sys.settrace(threading._trace_hook)
    instance._base_run()
    logger.info("finished QThread %s", instance)


def _init_with_trace(instance, *args, **kwargs):
    _original_qthread_init(instance, *args, **kwargs)
    instance._base_run = instance.run
    instance.run = partial(_run_with_trace, instance)
    logger.info("create QThread %s, parent %s", instance, instance.parent())


class TestBase(unittest.TestCase):
    TEST_TIMEOUT_SECONDS = 60

    def run(self, result=None):
        timeoutSeconds = self.TEST_TIMEOUT_SECONDS
        if timeoutSeconds <= 0:
            return super().run(result)

        watchdog = threading.Timer(
            timeoutSeconds,
            _timeoutHandler,
            args=(self.id(), timeoutSeconds),
        )
        watchdog.daemon = True
        watchdog.start()
        # The Timer above is a Python thread and needs the GIL, which is
        # exactly what a Qt/GIL deadlock takes away: a worker thread destroying
        # a QObject holds a Qt lock while waiting for the GIL, and the GUI
        # thread holds the GIL while waiting for that lock. The C-level
        # watchdog below still reports in that case.
        _armHangWatchdog(timeoutSeconds)
        try:
            return super().run(result)
        finally:
            _cancelHangWatchdog()
            watchdog.cancel()

    def setUp(self):
        self.oldDir = Git.REPO_DIR or os.getcwd()
        self.gitDir = None
        self.submoduleDir = None
        self.doCreateRepo()

        self._oldEnv = os.environ.copy()
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        self.app = Application(sys.argv, testing=True)
        # clear settings to avoid test interference
        self.app.settings().remove("")

        self._threadPatcher = patch.object(
            QThread, "__init__", new=_init_with_trace)
        self._threadPatcher.start()

    def tearDown(self):
        self._threadPatcher.stop()
        self.app.settings().clear()
        self.processEvents()
        self.app.aboutToQuit.emit()
        self.processEvents()
        self.app.quit()
        # FIXME: `RuntimeError: Please destroy the Application singleton before creating a new Application instance`
        delete(self.app)
        del self.app
        os.environ.clear()
        os.environ.update(self._oldEnv)

        os.chdir(self.oldDir)
        Git.REPO_DIR = self.oldDir
        Git.REF_MAP = {}
        Git.REV_HEAD = None

        if self.gitDir:
            time.sleep(0.1)
            self.gitDir.cleanup()
            if self.submoduleDir:
                self.submoduleDir.cleanup()

    def processEvents(self):
        self.app.sendPostedEvents()
        self.app.processEvents()

    def wait(self, timeout: int, condition: callable = None):
        # QTest.qWait is not working as expected in the test
        timer = QElapsedTimer()
        timer.start()
        while timer.elapsed() < timeout and (condition is None or condition()):
            self.processEvents()

    def createSubmodule(self):
        return False

    def createSubRepo(self):
        return False

    def doCreateRepo(self):
        self.gitDir = TemporaryDirectory()
        self.submoduleDir = None
        os.chdir(self.gitDir.name)

        # HACK: do not depend on application
        GitProcess.GIT_BIN = shutil.which("git")

        createRepo(self.gitDir.name)
        if self.createSubmodule():
            self.submoduleDir = TemporaryDirectory()
            createRepo(self.submoduleDir.name,
                       "https://foo.com/bar/submodule.git")
            addSubmoduleRepo(self.gitDir.name,
                             self.submoduleDir.name, "submodule")
        if self.createSubRepo():
            with open(os.path.join(self.gitDir.name, ".gitignore"), "w+") as f:
                f.write("/subRepo/\n")
            Git.addFiles(repoDir=self.gitDir.name, files=[".gitignore"])
            Git.commit("Add .gitignore", repoDir=self.gitDir.name)

            subRepoDir = os.path.join(self.gitDir.name, "subRepo")
            createRepo(subRepoDir, "https://foo.com/bar/subRepo.git")
