# -*- coding: utf-8 -*-

import contextlib
import os
import threading
import unittest
from unittest import mock

from PySide6.QtCore import QObject, Signal

from qgitc import repopush
from qgitc.applicationbase import ApplicationBase
from qgitc.gitutils import Git
from qgitc.mainwindow import MainWindow
from qgitc.pushreposdialog import PushReposDialog
from qgitc.repopush import (
    PUSH_STATUS_ABORTED,
    PUSH_STATUS_DETACHED,
    PUSH_STATUS_FAILED,
    PUSH_STATUS_NEEDS_PUSH,
    PUSH_STATUS_NO_NEED,
    PUSH_STATUS_PUSHED,
    PUSH_STATUS_SKIPPED,
    PUSH_STATUS_UP_TO_DATE,
    PUSH_STATUS_UPDATED_AND_PUSHED,
    PushUnit,
    buildPushUnits,
    inspectPushUnit,
    isPushRejected,
    isPushUpToDateOutput,
    pushArgs,
    pushUnit,
)
from qgitc.repoupdate import inProgressOperation
from tests.base import TemporaryDirectory, TestBase, addSubmoduleRepo, createRepo


def _git(args, repoDir):
    return Git.checkOutput(args, text=True, repoDir=repoDir)


def _writeFile(directory, fileName, content):
    with open(os.path.join(directory, fileName), "w") as f:
        f.write(content)


def _configureUser(repoDir):
    _git(["config", "user.name", "foo"], repoDir)
    _git(["config", "user.email", "foo@bar.com"], repoDir)


def _head(repoDir):
    return _git(["rev-parse", "HEAD"], repoDir).strip()


def _remoteHead(origin):
    return _git(["rev-parse", "refs/heads/main"], origin).strip()


def _seedOrigin(tempDir, name):
    """Create a bare origin and a seeder clone that pushed the first commit."""
    origin = os.path.join(tempDir, name + ".git")
    _git(["init", "--bare", "-b", "main", origin], tempDir)

    seeder = os.path.join(tempDir, name + "-seeder")
    _git(["clone", origin, seeder], tempDir)
    _configureUser(seeder)
    _writeFile(seeder, "README.md", "# %s\n" % name)
    _git(["add", "README.md"], seeder)
    _git(["commit", "-m", "initial"], seeder)
    _git(["push", "origin", "HEAD:refs/heads/main"], seeder)
    return origin, seeder


def _clone(origin, dest, workDir):
    _git(["clone", origin, dest], workDir)
    _configureUser(dest)
    return dest


def _commitFile(repoDir, fileName, content=None):
    _writeFile(repoDir, fileName, fileName if content is None else content)
    _git(["add", fileName], repoDir)
    _git(["commit", "-m", "add " + fileName], repoDir)


def _diverge(tempDir, name):
    """Return a clone that is one commit ahead and one commit behind."""
    origin, seeder = _seedOrigin(tempDir, name)
    clone = _clone(origin, os.path.join(tempDir, name + "-clone"), tempDir)
    _commitFile(clone, "local.txt")
    _commitFile(seeder, "remote.txt")
    _git(["push", "origin", "HEAD:refs/heads/main"], seeder)
    return origin, seeder, clone


def _conflictingDiverge(tempDir, name):
    """Return a clone whose commit conflicts with the pushed remote commit."""
    origin, seeder = _seedOrigin(tempDir, name)
    clone = _clone(origin, os.path.join(tempDir, name + "-clone"), tempDir)
    _commitFile(clone, "README.md", "# local change\n")
    _commitFile(seeder, "README.md", "# remote change\n")
    _git(["push", "origin", "HEAD:refs/heads/main"], seeder)
    return origin, seeder, clone


class TestPushArgs(unittest.TestCase):

    def testPushStreamsProgress(self):
        self.assertEqual(pushArgs(), ["push", "--progress"])


class TestPushOutput(unittest.TestCase):

    def testEverythingUpToDate(self):
        output = "Everything up-to-date\n"
        self.assertTrue(isPushUpToDateOutput(output))

    def testRejectedBehindIsDetected(self):
        output = (
            "To /tmp/foo.git\n"
            " ! [rejected]        main -> main (fetch first)\n"
            "error: failed to push some refs to '/tmp/foo.git'\n"
            "hint: Updates were rejected because the remote contains work "
            "that you do not\n"
            "hint: have locally. This is usually caused by another "
            "repository pushing to\n"
            "hint: the same ref.\n")
        self.assertTrue(isPushRejected(output))

    def testNonFastForwardIsDetected(self):
        output = (
            " ! [rejected]        main -> main (non-fast-forward)\n"
            "error: failed to push some refs to 'origin'\n")
        self.assertTrue(isPushRejected(output))

    def testHookRejectionIsNotABehindBranch(self):
        output = (
            " ! [remote rejected] main -> main (pre-receive hook declined)\n"
            "error: failed to push some refs to 'origin'\n")
        self.assertFalse(isPushRejected(output))

    def testRegularFailureIsNotARejection(self):
        output = ("fatal: The current branch main has no upstream branch.\n"
                  "To push the current branch and set the remote as "
                  "upstream, use\n")
        self.assertFalse(isPushRejected(output))


class TestInspectPushUnit(TestBase):

    def testRepositoryWithoutCommitsNeedsNoPush(self):
        with TemporaryDirectory() as tempDir:
            origin, _seeder = _seedOrigin(tempDir, "root")
            root = _clone(origin, os.path.join(tempDir, "root-clone"), tempDir)

            status, count = inspectPushUnit(buildPushUnits(root, ["."])[0])
            self.assertEqual(status, PUSH_STATUS_NO_NEED)
            self.assertEqual(count, 0)

    def testAheadRepositoryReportsItsCommits(self):
        with TemporaryDirectory() as tempDir:
            origin, _seeder = _seedOrigin(tempDir, "root")
            root = _clone(origin, os.path.join(tempDir, "root-clone"), tempDir)
            _commitFile(root, "a.txt")
            _commitFile(root, "b.txt")

            status, count = inspectPushUnit(buildPushUnits(root, ["."])[0])
            self.assertEqual(status, PUSH_STATUS_NEEDS_PUSH)
            self.assertEqual(count, 2)

    def testRepositoryWithoutRemoteIsSkipped(self):
        with TemporaryDirectory() as tempDir:
            repo = os.path.join(tempDir, "local")
            createRepo(repo)
            _git(["remote", "remove", "origin"], repo)

            status, _count = inspectPushUnit(buildPushUnits(repo, ["."])[0])
            self.assertEqual(status, PUSH_STATUS_SKIPPED)

    def testDetachedHeadIsReported(self):
        with TemporaryDirectory() as tempDir:
            origin, _seeder = _seedOrigin(tempDir, "root")
            root = _clone(origin, os.path.join(tempDir, "root-clone"), tempDir)
            _git(["checkout", "--detach", "HEAD"], root)

            status, _count = inspectPushUnit(buildPushUnits(root, ["."])[0])
            self.assertEqual(status, PUSH_STATUS_DETACHED)


class TestDiscoverPushUnits(TestBase):

    def testSubmoduleWorkingTreeIsPushedOnItsOwn(self):
        """A submodule working tree is a repository of its own."""
        with TemporaryDirectory() as subDir:
            createRepo(subDir)
            addSubmoduleRepo(self.gitDir.name, subDir, "submodule")

            units = buildPushUnits(self.gitDir.name, [".", "submodule"])
            paths = [unit.relativePath for unit in units]
            self.assertEqual(paths, [".", "submodule"])
            self.assertEqual(units[1].absolutePath,
                             os.path.join(self.gitDir.name, "submodule"))

    def testIndependentNestedRepoIsPushedOnItsOwn(self):
        childDir = os.path.join(self.gitDir.name, "child")
        createRepo(childDir)

        units = buildPushUnits(self.gitDir.name, [".", "child"])
        self.assertEqual([unit.relativePath for unit in units], [".", "child"])

    def testDisplayNameKeepsOnlyTheRepositoryDirectory(self):
        createRepo(os.path.join(self.gitDir.name, "group", "child"))

        units = buildPushUnits(self.gitDir.name, [".", "group/child"])
        self.assertEqual([unit.displayName for unit in units],
                         [os.path.basename(self.gitDir.name), "child"])

    def testGrandchildSubmoduleIsAlsoPushed(self):
        """Every repository gets its own push, even below a submodule."""
        childDir = os.path.join(self.gitDir.name, "child")
        createRepo(childDir)

        with TemporaryDirectory() as subDir:
            createRepo(subDir)
            addSubmoduleRepo(childDir, subDir, "nested")

            units = buildPushUnits(
                self.gitDir.name, [".", "child", "child/nested"])
            paths = [unit.relativePath for unit in units]
            self.assertEqual(paths, [".", "child", "child/nested"])

    def testTopLevelComesFirstAndNamesAreSorted(self):
        for name in ("b-repo", "a-repo"):
            createRepo(os.path.join(self.gitDir.name, name))

        units = buildPushUnits(
            self.gitDir.name, ["b-repo", ".", "a-repo"])
        self.assertEqual([unit.relativePath for unit in units],
                         [".", "a-repo", "b-repo"])

    def testDropsDuplicatesAndNonRepositories(self):
        units = buildPushUnits(
            self.gitDir.name, [".", "./", "missing", "missing"])
        self.assertEqual([unit.relativePath for unit in units], ["."])


class TestPushUnit(TestBase):

    def testPushesLocalCommit(self):
        with TemporaryDirectory() as tempDir:
            origin, _seeder = _seedOrigin(tempDir, "repoA")
            clone = _clone(origin, os.path.join(tempDir, "clone"), tempDir)
            _commitFile(clone, "new.txt")

            status, message = pushUnit(PushUnit(".", clone))
            self.assertEqual(status, PUSH_STATUS_PUSHED, message)
            self.assertEqual(_remoteHead(origin), _head(clone))

    def testNothingToPushIsUpToDate(self):
        with TemporaryDirectory() as tempDir:
            origin, _seeder = _seedOrigin(tempDir, "repoA")
            clone = _clone(origin, os.path.join(tempDir, "clone"), tempDir)

            status, message = pushUnit(PushUnit(".", clone))
            self.assertEqual(status, PUSH_STATUS_UP_TO_DATE, message)

    def testRejectedPushFailsWithoutAutoUpdate(self):
        with TemporaryDirectory() as tempDir:
            origin, _seeder, clone = _diverge(tempDir, "repoA")
            localHead = _head(clone)
            remoteHead = _remoteHead(origin)

            status, message = pushUnit(PushUnit(".", clone), autoUpdate=False)
            self.assertEqual(status, PUSH_STATUS_FAILED, message)
            self.assertIn("not in the local branch", message)
            self.assertEqual(_head(clone), localHead)
            self.assertEqual(_remoteHead(origin), remoteHead)

    def testAutoUpdateRebasesAndPushes(self):
        with TemporaryDirectory() as tempDir:
            origin, _seeder, clone = _diverge(tempDir, "repoA")

            status, message = pushUnit(PushUnit(".", clone), autoUpdate=True)
            self.assertEqual(status, PUSH_STATUS_UPDATED_AND_PUSHED, message)
            self.assertEqual(_remoteHead(origin), _head(clone))
            self.assertTrue(os.path.isfile(os.path.join(clone, "local.txt")))
            self.assertTrue(os.path.isfile(os.path.join(clone, "remote.txt")))

    def testAutoUpdateKeepsDirtyChanges(self):
        with TemporaryDirectory() as tempDir:
            origin, _seeder, clone = _diverge(tempDir, "repoA")
            _writeFile(clone, "README.md", "# local dirty change\n")

            status, message = pushUnit(PushUnit(".", clone), autoUpdate=True)
            self.assertEqual(status, PUSH_STATUS_UPDATED_AND_PUSHED, message)
            with open(os.path.join(clone, "README.md")) as f:
                self.assertEqual(f.read(), "# local dirty change\n")

    def testAutoUpdateConflictFailsWithoutLeavingTheRebaseBehind(self):
        with TemporaryDirectory() as tempDir:
            origin, _seeder, clone = _conflictingDiverge(tempDir, "repoA")
            localHead = _head(clone)
            remoteHead = _remoteHead(origin)

            status, message = pushUnit(PushUnit(".", clone), autoUpdate=True)
            self.assertEqual(status, PUSH_STATUS_FAILED, message)
            self.assertIn("rebase aborted", message)
            self.assertIsNone(inProgressOperation(clone))
            self.assertEqual(_head(clone), localHead)
            self.assertEqual(_remoteHead(origin), remoteHead)

    def testDetachedHeadIsSkipped(self):
        with TemporaryDirectory() as tempDir:
            origin, _seeder = _seedOrigin(tempDir, "repoA")
            clone = _clone(origin, os.path.join(tempDir, "clone"), tempDir)
            _git(["checkout", "--detach", "HEAD"], clone)

            status, message = pushUnit(PushUnit(".", clone))
            self.assertEqual(status, PUSH_STATUS_DETACHED, message)

    def testNoRemoteIsSkipped(self):
        repoDir = os.path.join(self.gitDir.name, "local")
        createRepo(repoDir)
        _git(["remote", "remove", "origin"], repoDir)

        status, message = pushUnit(PushUnit("local", repoDir))
        self.assertEqual(status, PUSH_STATUS_SKIPPED, message)

    def testMissingUpstreamIsReported(self):
        with TemporaryDirectory() as tempDir:
            origin, _seeder = _seedOrigin(tempDir, "repoA")
            clone = _clone(origin, os.path.join(tempDir, "clone"), tempDir)
            _git(["checkout", "-b", "feature"], clone)

            status, message = pushUnit(PushUnit(".", clone))
            self.assertEqual(status, PUSH_STATUS_FAILED, message)
            self.assertIn("upstream", message)


class _FakeApplication(QObject):
    """The part of ApplicationBase the push dialog talks to."""

    submoduleAvailable = Signal(list, bool)
    submoduleSearchCompleted = Signal()

    def __init__(self, submodules, findSubmoduleThread=None):
        super().__init__()
        self.submodules = list(submodules)
        self._findSubmoduleThread = findSubmoduleThread
        self._app = ApplicationBase.instance()

    def colorSchema(self):
        return self._app.colorSchema()

    def settings(self):
        return self._app.settings()


class _RunningThread:

    def isRunning(self):
        return True


@contextlib.contextmanager
def _fakeApplication(submodules, findSubmoduleThread=None, rootDir=None):
    fake = _FakeApplication(submodules, findSubmoduleThread)
    originalRepoDir = Git.REPO_DIR
    if rootDir:
        Git.REPO_DIR = rootDir
    try:
        with mock.patch("qgitc.applicationbase.ApplicationBase.instance",
                        return_value=fake):
            yield fake
    finally:
        Git.REPO_DIR = originalRepoDir


class TestPushReposDialog(TestBase):

    TEST_TIMEOUT_SECONDS = 120

    def _waitForScan(self, dialog, timeout=60000):
        """Wait for the background inspection of the repositories.

        The dialog classifies every repository in a worker thread so the
        window stays responsive, so its statuses are not ready right after the
        constructor returned.
        """
        self.wait(timeout, lambda: dialog._pushableCount is None)
        self.assertTrue(dialog._pushableCount is not None,
                        "the repository scan did not finish")

    def testDoesNotPushBeforeTheActionIsConfirmed(self):
        with TemporaryDirectory() as tempDir:
            origin, _seeder = _seedOrigin(tempDir, "root")
            root = _clone(origin, os.path.join(tempDir, "root-clone"), tempDir)
            _commitFile(root, "local.txt")
            remoteHead = _remoteHead(origin)

            with _fakeApplication(["."], rootDir=root):
                dialog = PushReposDialog(True)
                dialog.show()
                self._waitForScan(dialog)
                self.assertFalse(dialog._finished)
                # the dialog lists the pending commit instead of pushing
                self.assertEqual(dialog._statuses[0], PUSH_STATUS_NEEDS_PUSH)
                self.assertTrue(dialog._pushButton.isEnabled())
                dialog.close()
                self.assertEqual(_remoteHead(origin), remoteHead)

    def testInspectsTheRepositoriesOffTheGuiThread(self):
        # The scan runs a few git processes per repository. It used to run on
        # the GUI thread, which froze the dialog for seconds with a dozen
        # repositories - the multi-repository push looked hung.
        with TemporaryDirectory() as tempDir:
            origin, _seeder = _seedOrigin(tempDir, "root")
            root = _clone(origin, os.path.join(tempDir, "root-clone"), tempDir)
            _commitFile(root, "a.txt")

            threads = []
            realInspect = repopush.inspectPushUnit

            def recordingInspect(unit):
                threads.append(threading.current_thread())
                return realInspect(unit)

            with _fakeApplication(["."], rootDir=root):
                with mock.patch("qgitc.pushreposdialog.inspectPushUnit",
                                recordingInspect):
                    dialog = PushReposDialog(True)
                    dialog.show()
                    # the window stays usable while the scan runs
                    self.assertFalse(dialog._pushButton.isEnabled())
                    self.assertEqual(dialog._statusLabel.text(),
                                     dialog._checkingText())
                    self._waitForScan(dialog)
                    dialog.close()

            self.assertTrue(threads, "the repositories were never inspected")
            self.assertNotIn(threading.main_thread(), threads)

    def testListsRepositoriesWithoutCommitsToPush(self):
        with TemporaryDirectory() as tempDir:
            originA, _seederA = _seedOrigin(tempDir, "root")
            originB, _seederB = _seedOrigin(tempDir, "sub")
            root = _clone(originA, os.path.join(tempDir, "root-clone"),
                          tempDir)
            _clone(originB, os.path.join(root, "sub-clone"), tempDir)
            _commitFile(root, "a.txt")
            remoteHeadA = _remoteHead(originA)
            remoteHeadB = _remoteHead(originB)

            with _fakeApplication([".", "sub-clone"], rootDir=root):
                dialog = PushReposDialog(True)
                dialog.show()
                self._waitForScan(dialog)
                self.assertEqual(dialog._statuses[0], PUSH_STATUS_NEEDS_PUSH)
                self.assertEqual(dialog._statuses[1], PUSH_STATUS_NO_NEED)
                self.assertIn("1", dialog._statusLabel.text())
                self.assertIn("push", dialog._statusLabel.text().lower())
                dialog.close()
                # listing must not push anything
                self.assertEqual(_remoteHead(originA), remoteHeadA)
                self.assertEqual(_remoteHead(originB), remoteHeadB)

    def testNothingToPushDisablesTheAction(self):
        with TemporaryDirectory() as tempDir:
            origin, _seeder = _seedOrigin(tempDir, "root")
            root = _clone(origin, os.path.join(tempDir, "root-clone"), tempDir)
            remoteHead = _remoteHead(origin)

            with _fakeApplication(["."], rootDir=root):
                dialog = PushReposDialog(True)
                dialog.show()
                self._waitForScan(dialog)
                self.assertEqual(dialog._statuses[0], PUSH_STATUS_NO_NEED)
                self.assertFalse(dialog._pushButton.isEnabled())
                self.assertIn("Nothing to push", dialog._statusLabel.text())
                dialog.close()
                self.assertEqual(_remoteHead(origin), remoteHead)

    def testPushingSkipsRepositoriesWithoutCommits(self):
        with TemporaryDirectory() as tempDir:
            originA, _seederA = _seedOrigin(tempDir, "root")
            originB, _seederB = _seedOrigin(tempDir, "sub")
            root = _clone(originA, os.path.join(tempDir, "root-clone"),
                          tempDir)
            _clone(originB, os.path.join(root, "sub-clone"), tempDir)
            _commitFile(root, "a.txt")
            remoteHeadB = _remoteHead(originB)

            with _fakeApplication([".", "sub-clone"], rootDir=root):
                dialog = PushReposDialog(True)
                dialog.show()
                dialog._onPushClicked()
                self.wait(90000, lambda: not dialog._finished)

                self.assertEqual(dialog._statuses[0], PUSH_STATUS_PUSHED)
                self.assertEqual(dialog._statuses[1], PUSH_STATUS_NO_NEED)
                self.assertEqual(_remoteHead(originB), remoteHeadB)
                dialog.close()

    def testPushesEveryUnit(self):
        with TemporaryDirectory() as tempDir:
            originA, _seederA = _seedOrigin(tempDir, "root")
            originB, _seederB = _seedOrigin(tempDir, "sub")
            root = _clone(originA, os.path.join(tempDir, "root-clone"),
                          tempDir)
            sub = _clone(originB, os.path.join(root, "sub-clone"), tempDir)
            _commitFile(root, "a.txt")
            _commitFile(sub, "b.txt")

            with _fakeApplication([".", "sub-clone"], rootDir=root):
                dialog = PushReposDialog(True)
                dialog.show()
                dialog._onPushClicked()
                self.wait(90000, lambda: not dialog._finished)

                self.assertEqual(dialog._unitList.count(), 2)
                self.assertEqual(dialog._progressBar.maximum(), 2)
                self.assertEqual(
                    [dialog._statuses[index] for index in range(2)],
                    [PUSH_STATUS_PUSHED, PUSH_STATUS_PUSHED])
                self.assertEqual(_remoteHead(originA), _head(root))
                self.assertEqual(_remoteHead(originB), _head(sub))
                self.assertTrue(dialog._logView.toPlainText().strip())
                dialog.close()

    def testStartsPushingRightAwayWhenConfigured(self):
        with TemporaryDirectory() as tempDir:
            origin, _seeder = _seedOrigin(tempDir, "root")
            root = _clone(origin, os.path.join(tempDir, "root-clone"), tempDir)
            _commitFile(root, "a.txt")

            with _fakeApplication(["."], rootDir=root):
                # the second flag is the "start pushing when the dialog opens"
                dialog = PushReposDialog(True, True)
                dialog.show()
                self.wait(90000, lambda: not dialog._finished)

                self.assertEqual(dialog._statuses[0], PUSH_STATUS_PUSHED)
                self.assertEqual(_remoteHead(origin), _head(root))
                dialog.close()

    def testAutoStartLeavesNothingToPushToTheUser(self):
        with TemporaryDirectory() as tempDir:
            origin, _seeder = _seedOrigin(tempDir, "root")
            root = _clone(origin, os.path.join(tempDir, "root-clone"), tempDir)
            remoteHead = _remoteHead(origin)

            with _fakeApplication(["."], rootDir=root):
                dialog = PushReposDialog(True, True)
                dialog.show()
                self._waitForScan(dialog)
                self.assertEqual(dialog._statuses[0], PUSH_STATUS_NO_NEED)
                self.assertFalse(dialog._pushButton.isEnabled())
                self.assertFalse(dialog._finished)
                dialog.close()
                self.assertEqual(_remoteHead(origin), remoteHead)

    def testAutoUpdateRecoversARejectedPush(self):
        with TemporaryDirectory() as tempDir:
            origin, _seeder, clone = _diverge(tempDir, "root")

            with _fakeApplication(["."], rootDir=clone):
                dialog = PushReposDialog(True)
                dialog.show()
                dialog._onPushClicked()
                self.wait(90000, lambda: not dialog._finished)

                self.assertEqual(dialog._statuses[0],
                                 PUSH_STATUS_UPDATED_AND_PUSHED)
                self.assertEqual(_remoteHead(origin), _head(clone))
                dialog.close()

    def testUncheckedOptionLeavesThePushRejected(self):
        with TemporaryDirectory() as tempDir:
            origin, _seeder, clone = _diverge(tempDir, "root")
            remoteHead = _remoteHead(origin)

            with _fakeApplication(["."], rootDir=clone):
                dialog = PushReposDialog(True)
                dialog.show()
                dialog._autoUpdateCheck.setChecked(False)
                dialog._onPushClicked()
                self.wait(90000, lambda: not dialog._finished)

                self.assertEqual(dialog._statuses[0], PUSH_STATUS_FAILED)
                self.assertEqual(_remoteHead(origin), remoteHead)
                dialog.close()

    def testAutoUpdateOptionIsPersisted(self):
        with TemporaryDirectory() as tempDir:
            origin, _seeder = _seedOrigin(tempDir, "root")
            root = _clone(origin, os.path.join(tempDir, "root-clone"), tempDir)

            with _fakeApplication(["."], rootDir=root):
                dialog = PushReposDialog(self.app.settings().pushAutoUpdate())
                self.assertTrue(dialog._autoUpdateCheck.isChecked())
                dialog._autoUpdateCheck.setChecked(False)
                self.assertFalse(self.app.settings().pushAutoUpdate())
                dialog.close()

    def testAbortFinishesWithoutHanging(self):
        with TemporaryDirectory() as tempDir:
            origin, _seeder = _seedOrigin(tempDir, "root")
            root = _clone(origin, os.path.join(tempDir, "root-clone"), tempDir)
            _commitFile(root, "local.txt")

            with _fakeApplication(["."], rootDir=root):
                dialog = PushReposDialog(True)
                dialog.show()
                dialog._onPushClicked()
                dialog._onAbortClicked()
                self.wait(60000, lambda: not dialog._finished)

                self.assertTrue(dialog._finished)
                self.assertIn(dialog._statuses[0],
                              (PUSH_STATUS_ABORTED, PUSH_STATUS_PUSHED,
                               PUSH_STATUS_UP_TO_DATE))
                self.assertTrue(dialog._closeButton.isEnabled())
                self.assertFalse(dialog._abortButton.isEnabled())
                dialog.close()

    def testWaitsForTheDiscoveredRepositoryList(self):
        with TemporaryDirectory() as tempDir:
            origin, _seeder = _seedOrigin(tempDir, "root")
            root = _clone(origin, os.path.join(tempDir, "root-clone"), tempDir)
            _commitFile(root, "local.txt")

            with _fakeApplication([], _RunningThread(), rootDir=root) as fake:
                dialog = PushReposDialog(True)
                dialog.show()
                # the action is confirmed while the scan is still running, so
                # it must start as soon as the repository list arrives
                dialog._onPushClicked()
                fake.submodules = ["."]
                fake.submoduleAvailable.emit(["."], False)
                self.wait(60000, lambda: not dialog._finished)

                self.assertEqual(dialog._unitList.count(), 1)
                self.assertEqual(dialog._statuses[0], PUSH_STATUS_PUSHED)
                dialog.close()


class TestPushReposMenu(TestBase):

    def doCreateRepo(self):
        pass

    def testGitMenuActionOpensDialogAndReloads(self):
        window = MainWindow()
        try:
            action = window.ui.acPush
            self.assertIn(action, window.ui.menu_Git.actions())

            created = {}

            class FakeDialog:
                def __init__(self, autoUpdate, autoStart, parent):
                    created["autoUpdate"] = autoUpdate
                    created["autoStart"] = autoStart
                    created["parent"] = parent
                    created["reloadCallback"] = None
                    created["executed"] = False

                def setReloadCallback(self, callback):
                    created["reloadCallback"] = callback

                def exec(self):
                    created["executed"] = True
                    return 0

            with mock.patch("qgitc.mainwindow.PushReposDialog", FakeDialog):
                window._onPushTriggered()

            self.assertTrue(created["executed"])
            self.assertEqual(created["autoUpdate"],
                             self.app.settings().pushAutoUpdate())
            self.assertEqual(created["autoStart"],
                             self.app.settings().pushAutoStart())
            self.assertEqual(created["reloadCallback"], window.reloadRepo)
        finally:
            window.close()


if __name__ == "__main__":
    unittest.main()
