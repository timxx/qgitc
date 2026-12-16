# -*- coding: utf-8 -*-

import contextlib
import os
import unittest
from unittest import mock

from PySide6.QtCore import QObject, Signal

from qgitc.applicationbase import ApplicationBase
from qgitc.gitutils import Git
from qgitc.mainwindow import MainWindow
from qgitc.repoupdate import (
    PULL_STRATEGY_FF_ONLY,
    PULL_STRATEGY_MERGE,
    PULL_STRATEGY_REBASE,
    PULL_STRATEGY_REBASE_AUTOSTASH,
    UPDATE_STATUS_ABORTED,
    UPDATE_STATUS_FAILED,
    UPDATE_STATUS_SKIPPED,
    UPDATE_STATUS_SUCCESS,
    UPDATE_STATUS_UP_TO_DATE,
    UpdateUnit,
    buildUpdateUnits,
    hasRemote,
    inProgressOperation,
    isSubmoduleRepo,
    isUpToDateOutput,
    pullArgs,
    summarizeError,
    supportsPullAutostash,
    updateUnit,
)
from qgitc.updatereposdialog import UpdateReposDialog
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


def _advance(seeder, fileName):
    _writeFile(seeder, fileName, fileName)
    _git(["add", fileName], seeder)
    _git(["commit", "-m", "add " + fileName], seeder)
    _git(["push", "origin", "HEAD:refs/heads/main"], seeder)


class TestPullArgs(unittest.TestCase):

    def testRebaseAutostashUsesFlag(self):
        self.assertEqual(
            pullArgs(PULL_STRATEGY_REBASE_AUTOSTASH, True),
            ["pull", "--progress", "--rebase", "--autostash"])

    def testRebaseAutostashFallsBackToConfig(self):
        # --autostash is missing on old git, the config key is not
        self.assertEqual(
            pullArgs(PULL_STRATEGY_REBASE_AUTOSTASH, False),
            ["-c", "rebase.autoStash=true", "pull", "--progress", "--rebase"])

    def testRebaseDoesNotAutostash(self):
        self.assertEqual(
            pullArgs(PULL_STRATEGY_REBASE, True),
            ["-c", "rebase.autoStash=false", "pull", "--progress", "--rebase"])

    def testMerge(self):
        self.assertEqual(
            pullArgs(PULL_STRATEGY_MERGE, True),
            ["pull", "--progress", "--no-rebase"])

    def testFastForwardOnly(self):
        self.assertEqual(
            pullArgs(PULL_STRATEGY_FF_ONLY, True),
            ["pull", "--progress", "--ff-only"])

    def testUnknownStrategy(self):
        self.assertRaises(ValueError, pullArgs, 99)


class TestAutostashSupport(unittest.TestCase):

    def testVersionDecidesSupport(self):
        saved = (Git.VERSION_MAJOR, Git.VERSION_MINOR, Git.VERSION_PATCH)

        def setVersion(major, minor, patch):
            Git.VERSION_MAJOR = major
            Git.VERSION_MINOR = minor
            Git.VERSION_PATCH = patch

        try:
            setVersion(2, 8, 5)
            self.assertFalse(supportsPullAutostash())
            # --autostash was added to pull in 2.9
            setVersion(2, 9, 0)
            self.assertTrue(supportsPullAutostash())
            setVersion(1, 9, 0)
            self.assertFalse(supportsPullAutostash())
        finally:
            (Git.VERSION_MAJOR, Git.VERSION_MINOR,
             Git.VERSION_PATCH) = saved


class TestPullOutput(unittest.TestCase):

    def testUpToDate(self):
        self.assertTrue(isUpToDateOutput("Already up to date.\n"))
        self.assertTrue(
            isUpToDateOutput("Current branch main is up to date.\n"))
        self.assertFalse(
            isUpToDateOutput("Updating 1a2b..3c4d\nFast-forward\n"))

    def testSummarizeErrorPrefersErrorLines(self):
        output = ("Updating 1a2b..3c4d\n"
                  "Fast-forward\n"
                  "CONFLICT (content): Merge conflict in a.txt\n"
                  "error: could not apply 1234567\n")
        summary = summarizeError(output, 1)
        self.assertIn("CONFLICT", summary)
        self.assertIn("error: could not apply", summary)
        self.assertNotIn("Fast-forward", summary)

    def testSummarizeErrorWithoutOutput(self):
        self.assertEqual(summarizeError("", 3), "git exit code 3")

    def testSummarizeErrorKeepsErrorDetail(self):
        output = ("Created autostash: e96038d\n"
                  "error: The following untracked working tree files would be "
                  "overwritten by merge:\n"
                  "\tAGENTS.md\n"
                  "Please move or remove them before you merge.\n"
                  "Aborting\n"
                  "Applied autostash.\n")
        summary = summarizeError(output, 1)
        self.assertIn("would be overwritten by merge", summary)
        self.assertIn("AGENTS.md", summary)
        self.assertIn("Please move or remove them", summary)
        self.assertNotIn("Applied autostash", summary)


class TestDiscoverUpdateUnits(TestBase):

    def createSubmodule(self):
        return True

    def testSubmoduleFormIsOneUnit(self):
        units = buildUpdateUnits(self.gitDir.name, [".", "submodule"])
        self.assertEqual([unit.relativePath for unit in units], ["."])
        self.assertTrue(units[0].hasSubmodules)
        self.assertTrue(isSubmoduleRepo(
            os.path.join(self.gitDir.name, "submodule")))

    def testUnknownPathsAreIgnored(self):
        units = buildUpdateUnits(self.gitDir.name, [".", "missing"])
        self.assertEqual([unit.relativePath for unit in units], ["."])

    def testEmptyRepoListStillUpdatesTheOpenedRepo(self):
        # submodule discovery may not have finished when the dialog opens
        units = buildUpdateUnits(self.gitDir.name, [])
        self.assertEqual([unit.relativePath for unit in units], ["."])


class TestDiscoverSubmoduleBelowContainer(TestBase):

    def testSubmoduleInSubDirectoryIsNotAUnit(self):
        """Submodules below a container directory belong to the superproject.

        A repository keeping its submodules in ``3rdparty/<name>`` puts them
        below a directory without a ``.gitmodules`` of its own, which the
        detection must not take for an independent repository.
        """
        rootDir = self.gitDir.name
        with TemporaryDirectory() as subDir:
            createRepo(subDir)
            addSubmoduleRepo(rootDir, subDir, "3rdparty/tree-sitter")

            submoduleDir = os.path.join(rootDir, "3rdparty", "tree-sitter")
            self.assertTrue(isSubmoduleRepo(submoduleDir))

            units = buildUpdateUnits(rootDir, [".", "3rdparty/tree-sitter"])
            self.assertEqual([unit.relativePath for unit in units], ["."])
            self.assertTrue(units[0].hasSubmodules)


class TestDiscoverIndependentRepos(TestBase):

    def testIndependentReposBelowTopLevel(self):
        createRepo(os.path.join(self.gitDir.name, "libA"))
        createRepo(os.path.join(self.gitDir.name, "libs", "libB"))

        units = buildUpdateUnits(
            self.gitDir.name, [".", "libs/libB", "libA"])
        self.assertEqual([unit.relativePath for unit in units],
                         [".", "libA", "libs/libB"])
        self.assertFalse(units[0].hasSubmodules)

    def testDisplayNameKeepsOnlyTheRepositoryDirectory(self):
        createRepo(os.path.join(self.gitDir.name, "libs", "libB"))

        units = buildUpdateUnits(self.gitDir.name, [".", "libs/libB"])
        self.assertEqual([unit.displayName for unit in units],
                         [os.path.basename(self.gitDir.name), "libB"])

    def testContainerWithoutRepoIsNotAUnit(self):
        """A plain container directory must not show up as a repository."""
        container = os.path.join(self.gitDir.name, "container")
        os.makedirs(container)
        createRepo(os.path.join(container, "repoA"))

        units = buildUpdateUnits(container, [".", "repoA"])
        self.assertEqual([unit.relativePath for unit in units], ["repoA"])


class TestDiscoverNestedSubmodule(TestBase):

    def testGrandchildSubmoduleIsNotAUnit(self):
        """A submodule of a nested repository belongs to that repository."""
        childDir = os.path.join(self.gitDir.name, "child")
        createRepo(childDir)

        with TemporaryDirectory() as subDir:
            createRepo(subDir)
            addSubmoduleRepo(childDir, subDir, "nested")

            units = buildUpdateUnits(
                self.gitDir.name, [".", "child", "child/nested"])
            paths = [unit.relativePath for unit in units]
            self.assertEqual(paths, [".", "child"])
            self.assertTrue(units[1].hasSubmodules)
            self.assertNotIn("child/nested", paths)


class TestDiscoverSubmoduleWithMissingSuperproject(TestBase):

    def testSubmoduleAddsItsSuperprojectWhenTheScanMissedIt(self):
        """A submodule stays with its superproject even when the scan of the
        working copy did not report the superproject itself.

        The submodule scan is asynchronous and only reports the repositories
        it saw; a submodule found without its owning repository must not be
        pulled on its own, it has to be updated through its superproject.
        """
        childDir = os.path.join(self.gitDir.name, "container", "child")
        createRepo(childDir)

        with TemporaryDirectory() as subDir:
            createRepo(subDir)
            addSubmoduleRepo(childDir, subDir, "nested")

            units = buildUpdateUnits(
                self.gitDir.name, [".", "container/child/nested"])
            paths = [unit.relativePath for unit in units]
            self.assertEqual(paths, [".", "container/child"])
            self.assertTrue(units[1].hasSubmodules)

    def testSubmoduleClonedOnItsOwnIsNotAUnit(self):
        """A submodule the user cloned by hand still belongs to the parent.

        Such a clone owns its ``.git`` directory, so only the ``.gitmodules``
        of the parent tells that it is not an independent repository.
        """
        childDir = os.path.join(self.gitDir.name, "child")
        createRepo(childDir)

        with TemporaryDirectory() as subDir:
            createRepo(subDir)
            addSubmoduleRepo(childDir, subDir, "nested")

            nestedDir = os.path.join(childDir, "nested")
            os.remove(os.path.join(nestedDir, ".git"))
            Git.checkOutput(["init", "-bmain"], repoDir=nestedDir)

            self.assertFalse(isSubmoduleRepo(nestedDir))

            units = buildUpdateUnits(
                self.gitDir.name, [".", "child", "child/nested"])
            paths = [unit.relativePath for unit in units]
            self.assertEqual(paths, [".", "child"])
            self.assertNotIn("child/nested", paths)


class TestUpdateUnit(TestBase):

    def testPullsNewCommit(self):
        with TemporaryDirectory() as tempDir:
            origin, seeder = _seedOrigin(tempDir, "repoA")
            clone = _clone(origin, os.path.join(tempDir, "clone"), tempDir)
            _advance(seeder, "new.txt")

            unit = UpdateUnit(".", clone)
            status, message = updateUnit(
                unit, PULL_STRATEGY_REBASE_AUTOSTASH)
            self.assertEqual(status, UPDATE_STATUS_SUCCESS, message)
            self.assertEqual(_head(clone), _head(seeder))

    def testSecondPullIsUpToDate(self):
        with TemporaryDirectory() as tempDir:
            origin, _seeder = _seedOrigin(tempDir, "repoA")
            clone = _clone(origin, os.path.join(tempDir, "clone"), tempDir)

            unit = UpdateUnit(".", clone)
            status, message = updateUnit(
                unit, PULL_STRATEGY_REBASE_AUTOSTASH)
            self.assertEqual(status, UPDATE_STATUS_UP_TO_DATE, message)

    def testAutostashKeepsLocalChanges(self):
        with TemporaryDirectory() as tempDir:
            origin, seeder = _seedOrigin(tempDir, "repoA")
            clone = _clone(origin, os.path.join(tempDir, "clone"), tempDir)
            _advance(seeder, "new.txt")

            _writeFile(clone, "README.md", "# local change\n")
            unit = UpdateUnit(".", clone)
            status, message = updateUnit(
                unit, PULL_STRATEGY_REBASE_AUTOSTASH)
            self.assertEqual(status, UPDATE_STATUS_SUCCESS, message)

            with open(os.path.join(clone, "README.md")) as f:
                self.assertIn("local change", f.read())

    def testConflictLeavesNoOperationBehind(self):
        with TemporaryDirectory() as tempDir:
            origin, seeder = _seedOrigin(tempDir, "repoA")
            clone = _clone(origin, os.path.join(tempDir, "clone"), tempDir)

            _writeFile(clone, "README.md", "# local change\n")
            _writeFile(seeder, "README.md", "# upstream change\n")
            _git(["add", "README.md"], seeder)
            _git(["commit", "-m", "change readme"], seeder)
            _git(["push", "origin", "HEAD:refs/heads/main"], seeder)

            unit = UpdateUnit(".", clone)
            status, message = updateUnit(
                unit, PULL_STRATEGY_REBASE_AUTOSTASH)
            self.assertEqual(status, UPDATE_STATUS_FAILED, message)
            self.assertIsNone(inProgressOperation(clone))

    def testNoRemoteIsSkipped(self):
        repoDir = os.path.join(self.gitDir.name, "local")
        createRepo(repoDir)
        Git.checkOutput(["remote", "remove", "origin"], repoDir=repoDir)
        self.assertFalse(hasRemote(repoDir))

        unit = UpdateUnit("local", repoDir, hasRemote=False)
        status, message = updateUnit(unit, PULL_STRATEGY_REBASE_AUTOSTASH)
        self.assertEqual(status, UPDATE_STATUS_SKIPPED, message)


class _FakeApplication(QObject):
    """The part of ApplicationBase the update dialog talks to."""

    submoduleAvailable = Signal(list, bool)
    submoduleSearchCompleted = Signal()

    def __init__(self, submodules, findSubmoduleThread=None):
        super().__init__()
        self.submodules = list(submodules)
        self._findSubmoduleThread = findSubmoduleThread
        self._app = ApplicationBase.instance()

    def colorSchema(self):
        return self._app.colorSchema()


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
        with mock.patch("qgitc.repoprogressdialog.ApplicationBase.instance",
                        return_value=fake):
            yield fake
    finally:
        Git.REPO_DIR = originalRepoDir


class TestUpdateReposDialog(TestBase):

    TEST_TIMEOUT_SECONDS = 120

    def testShowsProgressOfEveryUnit(self):
        with TemporaryDirectory() as tempDir:
            originA, seederA = _seedOrigin(tempDir, "root")
            originB, seederB = _seedOrigin(tempDir, "sub")
            root = _clone(originA, os.path.join(tempDir, "root-clone"), tempDir)
            _clone(originB, os.path.join(root, "sub-clone"), tempDir)
            _advance(seederA, "a.txt")
            _advance(seederB, "b.txt")

            with _fakeApplication([".", "sub-clone"], rootDir=root):
                dialog = UpdateReposDialog(PULL_STRATEGY_REBASE_AUTOSTASH)
                dialog.show()
                self.wait(90000, lambda: not dialog._finished)

                self.assertEqual(dialog._unitList.count(), 2)
                self.assertEqual(dialog._progressBar.maximum(), 2)
                self.assertTrue(dialog._logView.toPlainText().strip())
                for index in range(2):
                    self.assertEqual(dialog._statuses[index],
                                     UPDATE_STATUS_SUCCESS)
                dialog.close()

    def testAbortFinishesWithoutHanging(self):
        with TemporaryDirectory() as tempDir:
            originA, _ = _seedOrigin(tempDir, "root")
            root = _clone(originA, os.path.join(tempDir, "root-clone"), tempDir)

            with _fakeApplication(["."], rootDir=root):
                dialog = UpdateReposDialog(PULL_STRATEGY_REBASE_AUTOSTASH)
                dialog.show()
                # the executor starts asynchronously, so the single unit either
                # gets aborted before it starts or while its git child runs
                dialog._onAbortClicked()
                self.wait(60000, lambda: not dialog._finished)

                self.assertTrue(dialog._finished)
                self.assertIn(dialog._statuses[0],
                              (UPDATE_STATUS_ABORTED, UPDATE_STATUS_SUCCESS,
                               UPDATE_STATUS_UP_TO_DATE))
                self.assertTrue(dialog._closeButton.isEnabled())
                self.assertFalse(dialog._abortButton.isEnabled())
                dialog.close()

    def testLogShowsGitOutputOnly(self):
        with TemporaryDirectory() as tempDir:
            origin, seeder = _seedOrigin(tempDir, "root")
            root = _clone(origin, os.path.join(tempDir, "root-clone"), tempDir)
            # an untracked file git would have to overwrite makes the pull fail
            _writeFile(root, "late.txt", "untracked\n")
            _advance(seeder, "late.txt")

            with _fakeApplication(["."], rootDir=root):
                dialog = UpdateReposDialog(PULL_STRATEGY_REBASE_AUTOSTASH)
                dialog.show()
                self.wait(90000, lambda: not dialog._finished)

                self.assertEqual(dialog._statuses[0], UPDATE_STATUS_FAILED)
                logText = dialog._logView.toPlainText().lower()
                self.assertEqual(
                    logText.count("would be overwritten by merge"), 1)
                dialog.close()


class TestUpdateReposDialogDiscoveryWait(TestBase):

    TEST_TIMEOUT_SECONDS = 120

    def testUsesTheListReportedByTheApplication(self):
        with TemporaryDirectory() as tempDir:
            origin, _ = _seedOrigin(tempDir, "root")
            root = _clone(origin, os.path.join(tempDir, "root-clone"), tempDir)
            # the dialog must see a scan in flight, otherwise it updates the
            # opened repository right away
            with _fakeApplication([], _RunningThread(), rootDir=root) as fake:
                dialog = UpdateReposDialog(PULL_STRATEGY_REBASE_AUTOSTASH)
                dialog.show()
                fake.submodules = ["."]
                fake.submoduleAvailable.emit(["."], False)
                self.wait(60000, lambda: not dialog._finished)

                self.assertEqual(dialog._unitList.count(), 1)
                self.assertEqual(dialog._statuses[0],
                                 UPDATE_STATUS_UP_TO_DATE)
                dialog.close()

    def testRootIsAlwaysIncluded(self):
        with TemporaryDirectory() as tempDir:
            origin, _ = _seedOrigin(tempDir, "root")
            root = _clone(origin, os.path.join(tempDir, "root-clone"), tempDir)
            with _fakeApplication([], _RunningThread(), rootDir=root) as fake:
                dialog = UpdateReposDialog(PULL_STRATEGY_REBASE_AUTOSTASH)
                dialog.show()
                # a list that does not name the opened repository itself
                fake.submodules = ["missing"]
                fake.submoduleAvailable.emit(["missing"], False)
                self.wait(60000, lambda: not dialog._finished)

                self.assertEqual(dialog._unitList.count(), 1)
                self.assertEqual(dialog._units[0].relativePath, ".")
                dialog.close()

    def testFallsBackWhenTheScanAlreadyFinished(self):
        with TemporaryDirectory() as tempDir:
            origin, _ = _seedOrigin(tempDir, "root")
            root = _clone(origin, os.path.join(tempDir, "root-clone"), tempDir)
            with _fakeApplication([], rootDir=root):
                dialog = UpdateReposDialog(PULL_STRATEGY_REBASE_AUTOSTASH)
                dialog.show()
                self.wait(60000, lambda: not dialog._finished)

                self.assertEqual(dialog._unitList.count(), 1)
                self.assertEqual(dialog._statuses[0],
                                 UPDATE_STATUS_UP_TO_DATE)
                dialog.close()


class TestUpdateReposMenu(TestBase):

    def doCreateRepo(self):
        pass

    def testGitMenuActionOpensDialogAndReloads(self):
        window = MainWindow()
        try:
            action = window.ui.acUpdateRepos
            self.assertIn(action, window.ui.menu_Git.actions())

            created = {}

            class FakeDialog:
                def __init__(self, strategy, parent):
                    created["strategy"] = strategy
                    created["parent"] = parent
                    created["reloadCallback"] = None
                    created["executed"] = False

                def setReloadCallback(self, callback):
                    created["reloadCallback"] = callback

                def exec(self):
                    created["executed"] = True
                    return 0

            with mock.patch("qgitc.mainwindow.UpdateReposDialog", FakeDialog):
                window._onUpdateReposTriggered()

            self.assertTrue(created["executed"])
            self.assertEqual(created["strategy"],
                             self.app.settings().pullStrategy())
            self.assertEqual(created["reloadCallback"], window.reloadRepo)
        finally:
            window.close()
