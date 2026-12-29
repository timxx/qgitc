# -*- coding: utf-8 -*-
"""Tests for the headless ``qgitc pull`` and ``qgitc push`` commands."""

import contextlib
import io
import os
import sys
import threading
import unittest
from unittest import mock

from qgitc import repocli
from qgitc.gitutils import GitProcess
from qgitc.main import _setup_argument
from qgitc.repocli import initGitForCli
from qgitc.repopush import (
    PUSH_STATUS_ABORTED,
    PUSH_STATUS_FAILED,
    PUSH_STATUS_NEEDS_PUSH,
    PUSH_STATUS_PUSHED,
    PUSH_STATUS_UPDATED_AND_PUSHED,
)
from qgitc.repoupdate import (
    UPDATE_STATUS_FAILED,
    UPDATE_STATUS_SKIPPED,
    UPDATE_STATUS_UP_TO_DATE,
    UpdateUnit,
    inProgressOperation,
    pullCommandArgs,
)
from tests.base import TemporaryDirectory
from tests.test_repopush import (
    _clone,
    _commitFile,
    _conflictingDiverge,
    _diverge,
    _git,
    _head,
    _remoteHead,
    _seedOrigin,
    _writeFile,
)


def _parse(argv):
    argvBackup = list(sys.argv)
    try:
        sys.argv = ["qgitc.py"] + argv
        return _setup_argument("qgitc.py")
    finally:
        sys.argv = argvBackup


def _addRemoteCommit(seeder, origin, fileName):
    _writeFile(seeder, fileName, fileName + "\n")
    _git(["add", fileName], seeder)
    _git(["commit", "-m", "add " + fileName], seeder)
    _git(["push", "origin", "HEAD:refs/heads/main"], seeder)


class _CliTest(unittest.TestCase):

    def setUp(self):
        self._oldBin = GitProcess.GIT_BIN
        initGitForCli()

    def tearDown(self):
        GitProcess.GIT_BIN = self._oldBin

    def pull(self, rootDir, **kwargs):
        out = io.StringIO()
        code = repocli.runPull(rootDir, out=out, **kwargs)
        return code, out.getvalue()

    def push(self, rootDir, **kwargs):
        out = io.StringIO()
        code = repocli.runPush(rootDir, out=out, **kwargs)
        return code, out.getvalue()


class TestPullOptionParsing(unittest.TestCase):

    def testDefaultsLeaveOptionsOut(self):
        args = _parse(["pull"])
        self.assertIsNone(args.rebase)
        self.assertIsNone(args.autostash)

    def testShortRebase(self):
        args = _parse(["pull", "-r"])
        self.assertTrue(args.rebase)
        self.assertIsNone(args.autostash)

    def testLongRebase(self):
        args = _parse(["pull", "--rebase"])
        self.assertTrue(args.rebase)

    def testNoRebase(self):
        args = _parse(["pull", "--no-rebase"])
        self.assertFalse(args.rebase)

    def testRebaseAndNoRebaseConflict(self):
        with self.assertRaises(SystemExit) as ctx:
            with contextlib.redirect_stderr(io.StringIO()):
                _parse(["pull", "--rebase", "--no-rebase"])
        self.assertEqual(ctx.exception.code, 2)

    def testAutostash(self):
        args = _parse(["pull", "--autostash"])
        self.assertTrue(args.autostash)

    def testNoAutostash(self):
        args = _parse(["pull", "--no-autostash"])
        self.assertFalse(args.autostash)

    def testAutostashAndNoAutostashConflict(self):
        with self.assertRaises(SystemExit):
            with contextlib.redirect_stderr(io.StringIO()):
                _parse(["pull", "--autostash", "--no-autostash"])


class TestPushOptionParsing(unittest.TestCase):

    def testAutoUpdateIsDefault(self):
        args = _parse(["push"])
        self.assertTrue(args.autoUpdate)

    def testNoAutoUpdate(self):
        args = _parse(["push", "--no-auto-update"])
        self.assertFalse(args.autoUpdate)

    def testAutoUpdateExplicit(self):
        args = _parse(["push", "--auto-update"])
        self.assertTrue(args.autoUpdate)


class TestPullCommandArgs(unittest.TestCase):

    def testDefaultsMatchGit(self):
        self.assertEqual(pullCommandArgs(), ["pull", "--progress"])

    def testRebase(self):
        self.assertEqual(pullCommandArgs(True),
                         ["pull", "--progress", "--rebase"])

    def testNoRebase(self):
        self.assertEqual(pullCommandArgs(False),
                         ["pull", "--progress", "--no-rebase"])

    def testAutostash(self):
        self.assertEqual(pullCommandArgs(None, True),
                         ["pull", "--progress", "--autostash"])

    def testNoAutostash(self):
        self.assertEqual(pullCommandArgs(None, False),
                         ["pull", "--progress", "--no-autostash"])

    def testAllOptions(self):
        self.assertEqual(pullCommandArgs(True, True),
                         ["pull", "--progress", "--rebase", "--autostash"])


class TestPullCli(_CliTest):

    def testPullsRootAndNestedRepositories(self):
        with TemporaryDirectory() as tempDir:
            origin, seeder = _seedOrigin(tempDir, "root")
            root = _clone(origin, os.path.join(tempDir, "work"), tempDir)
            _addRemoteCommit(seeder, origin, "remote.txt")

            childOrigin, childSeeder = _seedOrigin(tempDir, "child")
            child = _clone(childOrigin, os.path.join(root, "child"), tempDir)
            _addRemoteCommit(childSeeder, childOrigin, "child-remote.txt")

            code, output = self.pull(root)
            self.assertEqual(code, 0, output)
            self.assertIn("[work] ", output)
            self.assertIn("[child] ", output)
            self.assertTrue(os.path.isfile(os.path.join(root, "remote.txt")))
            self.assertTrue(
                os.path.isfile(os.path.join(child, "child-remote.txt")))
            self.assertEqual(_head(root), _remoteHead(origin))
            self.assertEqual(_head(child), _remoteHead(childOrigin))

    def testNestedRepositoryIsShownByItsDirectoryName(self):
        with TemporaryDirectory() as tempDir:
            origin, _seeder = _seedOrigin(tempDir, "root")
            root = _clone(origin, os.path.join(tempDir, "work"), tempDir)
            childOrigin, childSeeder = _seedOrigin(tempDir, "child")
            _clone(childOrigin, os.path.join(root, "group", "child"), tempDir)
            _addRemoteCommit(childSeeder, childOrigin, "child-remote.txt")

            code, output = self.pull(root)
            self.assertEqual(code, 0, output)
            self.assertIn("[child] ", output)
            self.assertNotIn("group/child", output)

    def testReportsFailureAndExitCode(self):
        with TemporaryDirectory() as tempDir:
            origin, _seeder, root = _conflictingDiverge(tempDir, "root")

            code, output = self.pull(root, rebase=True, autostash=False)
            self.assertEqual(code, 1, output)
            self.assertIn("failed", output)

    def testPullFailureOfOneRepoDoesNotStopOthers(self):
        with TemporaryDirectory() as tempDir:
            _origin, _seeder, root = _conflictingDiverge(tempDir, "root")
            goodOrigin, goodSeeder = _seedOrigin(tempDir, "good")
            good = _clone(goodOrigin, os.path.join(root, "good"), tempDir)
            _addRemoteCommit(goodSeeder, goodOrigin, "new.txt")

            code, output = self.pull(root, rebase=True)
            self.assertEqual(code, 1, output)
            self.assertIn("failed", output)
            self.assertEqual(_head(good), _remoteHead(goodOrigin))

    def testUpToDateIsSuccess(self):
        with TemporaryDirectory() as tempDir:
            origin, _seeder = _seedOrigin(tempDir, "root")
            root = _clone(origin, os.path.join(tempDir, "work"), tempDir)

            code, output = self.pull(root)
            self.assertEqual(code, 0, output)
            self.assertIn("up to date", output)
            self.assertEqual(output.count("[work]"), 1, output)

    def testNoRemoteIsSkipped(self):
        with TemporaryDirectory() as tempDir:
            root = os.path.join(tempDir, "local")
            _git(["init", "-b", "main", root], tempDir)

            code, output = self.pull(root)
            self.assertEqual(code, 0, output)
            self.assertIn("skipped", output)

    def testAutostashKeepsDirtyChanges(self):
        with TemporaryDirectory() as tempDir:
            origin, seeder = _seedOrigin(tempDir, "root")
            root = _clone(origin, os.path.join(tempDir, "work"), tempDir)
            _addRemoteCommit(seeder, origin, "remote.txt")
            _writeFile(root, "README.md", "# dirty\n")

            code, output = self.pull(root, rebase=True, autostash=True)
            self.assertEqual(code, 0, output)
            self.assertTrue(os.path.isfile(os.path.join(root, "remote.txt")))
            with open(os.path.join(root, "README.md")) as f:
                self.assertEqual(f.read(), "# dirty\n")

    def testNoAutostashFailsWithDirtyTree(self):
        with TemporaryDirectory() as tempDir:
            origin, seeder = _seedOrigin(tempDir, "root")
            root = _clone(origin, os.path.join(tempDir, "work"), tempDir)
            _addRemoteCommit(seeder, origin, "remote.txt")
            _writeFile(root, "README.md", "# dirty\n")

            code, output = self.pull(root, rebase=True, autostash=False)
            self.assertEqual(code, 1, output)
            self.assertFalse(os.path.isfile(os.path.join(root, "remote.txt")))

    def testDefaultLeavesRebaseToGitConfig(self):
        with TemporaryDirectory() as tempDir:
            origin, seeder = _seedOrigin(tempDir, "root")
            root = _clone(origin, os.path.join(tempDir, "work"), tempDir)
            _git(["config", "pull.rebase", "true"], root)
            _addRemoteCommit(seeder, origin, "remote.txt")

            code, output = self.pull(root)
            self.assertEqual(code, 0, output)
            self.assertTrue(os.path.isfile(os.path.join(root, "remote.txt")))

    def testTerminalPreservesGitDiffstatColors(self):
        with TemporaryDirectory() as tempDir:
            origin, seeder = _seedOrigin(tempDir, "root")
            root = _clone(origin, os.path.join(tempDir, "work"), tempDir)
            _writeFile(seeder, "README.md", "# updated\n")
            _git(["add", "README.md"], seeder)
            _git(["commit", "-m", "update readme"], seeder)
            _git(["push", "origin", "HEAD:refs/heads/main"], seeder)

            with _colorEnv():
                out = _TtyStream()
                code = repocli.runPull(root, out=out)
            output = out.getvalue()
            self.assertEqual(code, 0, output)
            self.assertIn("\x1b[32m+\x1b[m", output)
            self.assertIn("\x1b[31m-\x1b[m", output)


class TestPushCli(_CliTest):

    def testPushesAllRepos(self):
        with TemporaryDirectory() as tempDir:
            rootOrigin, _seeder = _seedOrigin(tempDir, "root")
            root = _clone(rootOrigin, os.path.join(tempDir, "work"), tempDir)
            _commitFile(root, "root-new.txt")
            childOrigin, _childSeeder = _seedOrigin(tempDir, "child")
            child = _clone(childOrigin, os.path.join(root, "child"), tempDir)
            _commitFile(child, "child-new.txt")

            code, output = self.push(root)
            self.assertEqual(code, 0, output)
            self.assertEqual(_remoteHead(rootOrigin), _head(root))
            self.assertEqual(_remoteHead(childOrigin), _head(child))

    def testAutoUpdatePushesRejectedRepo(self):
        with TemporaryDirectory() as tempDir:
            origin, _seeder, root = _diverge(tempDir, "root")

            code, output = self.push(root)
            self.assertEqual(code, 0, output)
            self.assertEqual(_remoteHead(origin), _head(root))
            self.assertTrue(os.path.isfile(os.path.join(root, "remote.txt")))
            self.assertTrue(os.path.isfile(os.path.join(root, "local.txt")))

    def testNoAutoUpdateLeavesRejectedRepoBehind(self):
        with TemporaryDirectory() as tempDir:
            origin, _seeder, root = _diverge(tempDir, "root")
            remoteHead = _remoteHead(origin)

            code, output = self.push(root, autoUpdate=False)
            self.assertEqual(code, 1, output)
            self.assertIn("failed", output)
            self.assertEqual(output.count("failed to push some refs"), 1,
                             output)
            self.assertEqual(_remoteHead(origin), remoteHead)

    def testNothingToPushIsQuiet(self):
        with TemporaryDirectory() as tempDir:
            origin, _seeder = _seedOrigin(tempDir, "root")
            root = _clone(origin, os.path.join(tempDir, "work"), tempDir)

            code, output = self.push(root)
            self.assertEqual(code, 0, output)
            self.assertNotIn("[work]", output)
            self.assertIn("0 repositories pushed", output)

    def testOnlyPushedRepositoriesAreListed(self):
        with TemporaryDirectory() as tempDir:
            rootOrigin, _seeder = _seedOrigin(tempDir, "root")
            root = _clone(rootOrigin, os.path.join(tempDir, "work"), tempDir)
            childOrigin, _childSeeder = _seedOrigin(tempDir, "child")
            child = _clone(childOrigin, os.path.join(root, "child"), tempDir)
            _commitFile(child, "child-new.txt")

            code, output = self.push(root)
            self.assertEqual(code, 0, output)
            self.assertNotIn("[work]", output)
            self.assertIn("[child]", output)
            self.assertIn("1 repositories pushed", output)

    def testSkippedRepositoriesAreNotListed(self):
        with TemporaryDirectory() as tempDir:
            origin, _seeder = _seedOrigin(tempDir, "root")
            root = _clone(origin, os.path.join(tempDir, "work"), tempDir)
            local = os.path.join(root, "local")
            _git(["init", "-b", "main", local], tempDir)
            detached = os.path.join(root, "detached")
            _clone(origin, detached, tempDir)
            _git(["checkout", "--detach"], detached)

            code, output = self.push(root)
            self.assertEqual(code, 0, output)
            self.assertNotIn("[work]", output)
            self.assertNotIn("[local]", output)
            self.assertNotIn("[detached]", output)
            self.assertIn("0 repositories pushed", output)

    def testPushFailureOfOneRepoDoesNotStopOthers(self):
        with TemporaryDirectory() as tempDir:
            _origin, _seeder, root = _conflictingDiverge(tempDir, "root")
            goodOrigin, _goodSeeder = _seedOrigin(tempDir, "good")
            good = _clone(goodOrigin, os.path.join(root, "good"), tempDir)
            _commitFile(good, "good-new.txt")

            code, output = self.push(root)
            self.assertEqual(code, 1, output)
            self.assertEqual(_remoteHead(goodOrigin), _head(good))
            self.assertIsNone(inProgressOperation(root))


class TestCliConcurrency(unittest.TestCase):

    def testPullRunsRepositoriesInParallel(self):
        """A barrier proves that two units are running at the same time."""
        entered = []
        barrier = threading.Barrier(2, timeout=10)

        def fakeDiscover(rootDir):
            return [".", "a", "b"]

        def fakeBuild(rootDir, repoPaths):
            return [UpdateUnit(p, os.path.join(rootDir, p))
                    for p in ("a", "b")]

        def fakeUpdate(unit, strategy, isCancelled=None, onOutput=None,
                       **kwargs):
            entered.append(unit.relativePath)
            barrier.wait()
            return "success", ""

        with mock.patch.object(repocli, "discoverRepositories", fakeDiscover), \
                mock.patch.object(repocli, "buildUpdateUnits", fakeBuild), \
                mock.patch.object(repocli, "updateUnit", fakeUpdate):
            out = io.StringIO()
            code = repocli.runPull("/tmp", out=out)
        self.assertEqual(code, 0, out.getvalue())
        self.assertEqual(sorted(entered), ["a", "b"])
        self.assertEqual(out.getvalue().count("Finished:"), 1)
        self.assertNotIn("[qgitc]", out.getvalue())
        self.assertTrue(out.getvalue().endswith(
            "Finished: 2 repositories updated.\n"), out.getvalue())


class _FakeUnit:

    relativePath = "."
    absolutePath = "/tmp/fakeRepo"
    displayName = "fakeRepo"


class _NamedUnit:

    def __init__(self, relativePath):
        self.relativePath = relativePath
        self.absolutePath = "/tmp/" + relativePath
        self.displayName = relativePath


class _TtyStream(io.StringIO):

    def isatty(self):
        return True


@contextlib.contextmanager
def _colorEnv():
    with mock.patch.dict(os.environ, {}, clear=False):
        os.environ.pop("NO_COLOR", None)
        os.environ["TERM"] = "xterm-256color"
        yield


class TestCliFailureOutput(unittest.TestCase):

    def testStreamedPushErrorIsReportedOnce(self):
        rawError = ("error: src refspec refs/heads/master does not match any\n"
                    "error: failed to push some refs to 'origin'\n")

        def fakePush(unit, autoUpdate, isCancelled, onOutput, color=False):
            onOutput(rawError)
            return PUSH_STATUS_FAILED, \
                "error: src refspec refs/heads/master does not match any " \
                "error: failed to push some refs to 'origin'"

        with mock.patch.object(repocli, "discoverRepositories",
                               lambda rootDir: ["."]), \
                mock.patch.object(repocli, "buildPushUnits",
                                  lambda rootDir, repoPaths: [_FakeUnit()]), \
                mock.patch.object(repocli, "inspectPushUnit",
                                  lambda unit: (PUSH_STATUS_NEEDS_PUSH, 1)), \
                mock.patch.object(repocli, "pushUnit", fakePush):
            out = io.StringIO()
            code = repocli.runPush("/tmp", out=out)
        output = out.getvalue()
        self.assertEqual(code, 1, output)
        self.assertEqual(output.count("does not match any"), 1, output)
        self.assertEqual(output.count("failed to push some refs"), 1, output)
        self.assertIn("[fakeRepo] failed\n", output)
        self.assertNotIn("[fakeRepo] failed: error", output)
        self.assertNotIn("[qgitc]", output)
        self.assertTrue(output.endswith("Finished: 0 pushed, 1 failed.\n"),
                        output)

    def testPushFailureWithoutOutputKeepsMessage(self):
        def fakePush(unit, autoUpdate, isCancelled, onOutput, color=False):
            return PUSH_STATUS_FAILED, "boom"

        with mock.patch.object(repocli, "discoverRepositories",
                               lambda rootDir: ["."]), \
                mock.patch.object(repocli, "buildPushUnits",
                                  lambda rootDir, repoPaths: [_FakeUnit()]), \
                mock.patch.object(repocli, "inspectPushUnit",
                                  lambda unit: (PUSH_STATUS_NEEDS_PUSH, 1)), \
                mock.patch.object(repocli, "pushUnit", fakePush):
            out = io.StringIO()
            code = repocli.runPush("/tmp", out=out)
        output = out.getvalue()
        self.assertEqual(code, 1, output)
        self.assertIn("[fakeRepo] failed: boom\n", output)

    def testStreamedPullErrorIsReportedOnce(self):
        rawError = ("error: could not apply 1234567\n"
                    "hint: Resolve all conflicts manually\n")

        def fakeUpdate(unit, strategy, isCancelled=None, onOutput=None,
                       **kwargs):
            onOutput(rawError)
            return UPDATE_STATUS_FAILED, \
                "error: could not apply 1234567 hint: Resolve all conflicts"

        with mock.patch.object(repocli, "discoverRepositories",
                               lambda rootDir: ["."]), \
                mock.patch.object(repocli, "buildUpdateUnits",
                                  lambda rootDir, repoPaths: [_FakeUnit()]), \
                mock.patch.object(repocli, "updateUnit", fakeUpdate):
            out = io.StringIO()
            code = repocli.runPull("/tmp", out=out)
        output = out.getvalue()
        self.assertEqual(code, 1, output)
        self.assertEqual(output.count("could not apply"), 1, output)
        self.assertIn("[fakeRepo] failed\n", output)
        self.assertNotIn("[fakeRepo] failed: error", output)
        self.assertNotIn("[qgitc]", output)
        self.assertTrue(output.endswith("Finished: 0 updated, 1 failed.\n"),
                        output)


class TestCliColor(unittest.TestCase):

    def testOnlyTerminalsSupportColor(self):
        with _colorEnv():
            self.assertTrue(repocli.supportsColor(_TtyStream()))
            self.assertFalse(repocli.supportsColor(io.StringIO()))

    def testNoColorDisablesColor(self):
        with _colorEnv():
            with mock.patch.dict(os.environ, {"NO_COLOR": "1"}):
                self.assertFalse(repocli.supportsColor(_TtyStream()))

    def testDumbTerminalDisablesColor(self):
        with _colorEnv():
            with mock.patch.dict(os.environ, {"TERM": "dumb"}):
                self.assertFalse(repocli.supportsColor(_TtyStream()))

    def testPushedRepositoryPrefixIsColored(self):
        def fakePush(unit, autoUpdate, isCancelled, onOutput, color=False):
            onOutput("To origin\n")
            return PUSH_STATUS_PUSHED, ""

        with _colorEnv(), \
                mock.patch.object(repocli, "discoverRepositories",
                                  lambda rootDir: ["."]), \
                mock.patch.object(repocli, "buildPushUnits",
                                  lambda rootDir, repoPaths: [_FakeUnit()]), \
                mock.patch.object(repocli, "inspectPushUnit",
                                  lambda unit: (PUSH_STATUS_NEEDS_PUSH, 1)), \
                mock.patch.object(repocli, "pushUnit", fakePush):
            out = _TtyStream()
            code = repocli.runPush("/tmp", out=out)
        output = out.getvalue()
        self.assertEqual(code, 0, output)
        self.assertIn("\x1b[36m[fakeRepo]\x1b[0m To origin\n", output)
        self.assertNotIn("\x1b[31m", output)
        self.assertTrue(output.endswith(
            "Finished: \x1b[32m1\x1b[0m repositories pushed.\n"), output)

    def testFailedPushOutputIsRed(self):
        def fakePush(unit, autoUpdate, isCancelled, onOutput, color=False):
            onOutput("error: failed to push some refs\n")
            return PUSH_STATUS_FAILED, "error: failed to push some refs"

        with _colorEnv(), \
                mock.patch.object(repocli, "discoverRepositories",
                                  lambda rootDir: ["."]), \
                mock.patch.object(repocli, "buildPushUnits",
                                  lambda rootDir, repoPaths: [_FakeUnit()]), \
                mock.patch.object(repocli, "inspectPushUnit",
                                  lambda unit: (PUSH_STATUS_NEEDS_PUSH, 1)), \
                mock.patch.object(repocli, "pushUnit", fakePush):
            out = _TtyStream()
            code = repocli.runPush("/tmp", out=out)
        output = out.getvalue()
        self.assertEqual(code, 1, output)
        self.assertIn(
            "\x1b[36m[fakeRepo]\x1b[0m "
            "\x1b[31merror: failed to push some refs\x1b[0m\n",
            output)
        self.assertIn(
            "\x1b[36m[fakeRepo]\x1b[0m \x1b[31mfailed\x1b[0m\n", output)
        self.assertTrue(output.endswith(
            "Finished: 0 pushed, \x1b[31m1\x1b[0m failed.\n"), output)

    def testFailedPullBodyIsRedAndTagStaysCyan(self):
        def fakeUpdate(unit, strategy, isCancelled=None, onOutput=None,
                       **kwargs):
            return UPDATE_STATUS_FAILED, "boom"

        with _colorEnv(), \
                mock.patch.object(repocli, "discoverRepositories",
                                  lambda rootDir: ["."]), \
                mock.patch.object(repocli, "buildUpdateUnits",
                                  lambda rootDir, repoPaths: [_FakeUnit()]), \
                mock.patch.object(repocli, "updateUnit", fakeUpdate):
            out = _TtyStream()
            code = repocli.runPull("/tmp", out=out)
        output = out.getvalue()
        self.assertEqual(code, 1, output)
        self.assertIn(
            "\x1b[36m[fakeRepo]\x1b[0m \x1b[31mfailed: boom\x1b[0m\n", output)

    def testPullRepositoryTagsShareOneColor(self):
        def fakeUpdate(unit, strategy, isCancelled=None, onOutput=None,
                       **kwargs):
            if unit.displayName == "first":
                return UPDATE_STATUS_UP_TO_DATE, ""
            onOutput("progress from %s\n" % unit.displayName)
            return UPDATE_STATUS_SKIPPED, "no remote"

        units = [_NamedUnit("first"), _NamedUnit("second")]
        with _colorEnv(), \
                mock.patch.object(repocli, "discoverRepositories",
                                  lambda rootDir: ["."]), \
                mock.patch.object(repocli, "buildUpdateUnits",
                                  lambda rootDir, repoPaths: units), \
                mock.patch.object(repocli, "updateUnit", fakeUpdate):
            out = _TtyStream()
            code = repocli.runPull("/tmp", out=out)
        output = out.getvalue()
        self.assertEqual(code, 0, output)
        self.assertIn("\x1b[36m[second]\x1b[0m progress from second\n", output)
        self.assertIn("\x1b[36m[first]\x1b[0m up to date\n", output)
        self.assertIn("\x1b[36m[second]\x1b[0m no remote\n", output)
        self.assertNotIn("\x1b[35m", output)
        self.assertNotIn("\x1b[33m", output)

    def testUpToDateGitOutputIsNotRepeatedBySummary(self):
        def fakeUpdate(unit, strategy, isCancelled=None, onOutput=None,
                       **kwargs):
            onOutput("Already up to date.\n")
            return UPDATE_STATUS_UP_TO_DATE, ""

        with _colorEnv(), \
                mock.patch.object(repocli, "discoverRepositories",
                                  lambda rootDir: ["."]), \
                mock.patch.object(repocli, "buildUpdateUnits",
                                  lambda rootDir, repoPaths: [_FakeUnit()]), \
                mock.patch.object(repocli, "updateUnit", fakeUpdate):
            out = _TtyStream()
            code = repocli.runPull("/tmp", out=out)
        output = out.getvalue()
        self.assertEqual(code, 0, output)
        self.assertEqual(output.count("up to date"), 1, output)
        self.assertIn("\x1b[36m[fakeRepo]\x1b[0m Already up to date.\n",
                      output)
        self.assertNotIn("[fakeRepo] up to date", output)

    def testPushSummaryLinesKeepRepositoryColor(self):
        def fakePush(unit, autoUpdate, isCancelled, onOutput, color=False):
            return PUSH_STATUS_UPDATED_AND_PUSHED, ""

        with _colorEnv(), \
                mock.patch.object(repocli, "discoverRepositories",
                                  lambda rootDir: ["."]), \
                mock.patch.object(repocli, "buildPushUnits",
                                  lambda rootDir, repoPaths: [_FakeUnit()]), \
                mock.patch.object(repocli, "inspectPushUnit",
                                  lambda unit: (PUSH_STATUS_NEEDS_PUSH, 1)), \
                mock.patch.object(repocli, "pushUnit", fakePush):
            out = _TtyStream()
            code = repocli.runPush("/tmp", out=out)
        output = out.getvalue()
        self.assertEqual(code, 0, output)
        self.assertIn("\x1b[36m[fakeRepo]\x1b[0m updated and pushed\n",
                      output)

    def testAbortedPushKeepsRepositoryColor(self):
        def fakePush(unit, autoUpdate, isCancelled, onOutput, color=False):
            return PUSH_STATUS_ABORTED, ""

        with _colorEnv(), \
                mock.patch.object(repocli, "discoverRepositories",
                                  lambda rootDir: ["."]), \
                mock.patch.object(repocli, "buildPushUnits",
                                  lambda rootDir, repoPaths: [_FakeUnit()]), \
                mock.patch.object(repocli, "inspectPushUnit",
                                  lambda unit: (PUSH_STATUS_NEEDS_PUSH, 1)), \
                mock.patch.object(repocli, "pushUnit", fakePush):
            out = _TtyStream()
            code = repocli.runPush("/tmp", out=out)
        output = out.getvalue()
        self.assertEqual(code, 130, output)
        self.assertIn("\x1b[36m[fakeRepo]\x1b[0m aborted\n", output)

    def testNonTerminalOutputHasNoAnsiEscapes(self):
        def fakePush(unit, autoUpdate, isCancelled, onOutput, color=False):
            self.assertFalse(color)
            onOutput("\x1b[31merror:\x1b[m failed to push some refs\n")
            return PUSH_STATUS_FAILED, "error: failed to push some refs"

        with _colorEnv(), \
                mock.patch.object(repocli, "discoverRepositories",
                                  lambda rootDir: ["."]), \
                mock.patch.object(repocli, "buildPushUnits",
                                  lambda rootDir, repoPaths: [_FakeUnit()]), \
                mock.patch.object(repocli, "inspectPushUnit",
                                  lambda unit: (PUSH_STATUS_NEEDS_PUSH, 1)), \
                mock.patch.object(repocli, "pushUnit", fakePush):
            out = io.StringIO()
            code = repocli.runPush("/tmp", out=out)
        output = out.getvalue()
        self.assertEqual(code, 1, output)
        self.assertNotIn("\x1b[", output)
        self.assertIn("[fakeRepo] error: failed to push some refs\n", output)
        self.assertIn("[fakeRepo] failed\n", output)

    def testTerminalPreservesGitColors(self):
        def fakePush(unit, autoUpdate, isCancelled, onOutput, color=False):
            self.assertTrue(color)
            onOutput(" sample.txt | 2 \x1b[32m+\x1b[m\x1b[31m-\x1b[m\n")
            return PUSH_STATUS_PUSHED, ""

        with _colorEnv(), \
                mock.patch.object(repocli, "discoverRepositories",
                                  lambda rootDir: ["."]), \
                mock.patch.object(repocli, "buildPushUnits",
                                  lambda rootDir, repoPaths: [_FakeUnit()]), \
                mock.patch.object(repocli, "inspectPushUnit",
                                  lambda unit: (PUSH_STATUS_NEEDS_PUSH, 1)), \
                mock.patch.object(repocli, "pushUnit", fakePush):
            out = _TtyStream()
            code = repocli.runPush("/tmp", out=out)
        output = out.getvalue()
        self.assertEqual(code, 0, output)
        self.assertIn(
            "\x1b[36m[fakeRepo]\x1b[0m "
            " sample.txt | 2 \x1b[32m+\x1b[m\x1b[31m-\x1b[m\n", output)

    def testGitColoredErrorUsesConsistentRedText(self):
        def fakeUpdate(unit, strategy, isCancelled=None, onOutput=None,
                       **kwargs):
            self.assertTrue(kwargs["color"])
            onOutput("\x1b[31merror:\x1b[m cannot pull with rebase\n")
            return UPDATE_STATUS_FAILED, "error: cannot pull with rebase"

        with _colorEnv(), \
                mock.patch.object(repocli, "discoverRepositories",
                                  lambda rootDir: ["."]), \
                mock.patch.object(repocli, "buildUpdateUnits",
                                  lambda rootDir, repoPaths: [_FakeUnit()]), \
                mock.patch.object(repocli, "updateUnit", fakeUpdate):
            out = _TtyStream()
            code = repocli.runPull("/tmp", out=out)
        output = out.getvalue()
        self.assertEqual(code, 1, output)
        self.assertIn(
            "\x1b[36m[fakeRepo]\x1b[0m "
            "\x1b[31merror: cannot pull with rebase\x1b[0m\n", output)

    def testOnlyErrorLinesAreRedWhileARepositoryRecovers(self):
        def fakePush(unit, autoUpdate, isCancelled, onOutput, color=False):
            onOutput(" ! [rejected] main -> main (fetch first)\n"
                     "error: failed to push some refs\n"
                     "hint: Updates were rejected\n"
                     "Successfully rebased and updated refs/heads/main.\n")
            return PUSH_STATUS_UPDATED_AND_PUSHED, ""

        with _colorEnv(), \
                mock.patch.object(repocli, "discoverRepositories",
                                  lambda rootDir: ["."]), \
                mock.patch.object(repocli, "buildPushUnits",
                                  lambda rootDir, repoPaths: [_FakeUnit()]), \
                mock.patch.object(repocli, "inspectPushUnit",
                                  lambda unit: (PUSH_STATUS_NEEDS_PUSH, 1)), \
                mock.patch.object(repocli, "pushUnit", fakePush):
            out = _TtyStream()
            code = repocli.runPush("/tmp", out=out)
        output = out.getvalue()
        self.assertEqual(code, 0, output)
        self.assertIn(
            "\x1b[36m[fakeRepo]\x1b[0m "
            "\x1b[31merror: failed to push some refs\x1b[0m\n",
            output)
        self.assertIn(
            "\x1b[36m[fakeRepo]\x1b[0m hint: Updates were rejected\n",
            output)
        self.assertIn(
            "\x1b[36m[fakeRepo]\x1b[0m "
            "Successfully rebased and updated refs/heads/main.\n",
            output)

    def testFailedPullKeepsTagCyanAndOnlyErrorTextRed(self):
        def fakeUpdate(unit, strategy, isCancelled=None, onOutput=None,
                       **kwargs):
            onOutput("error: cannot pull with rebase\n")
            return UPDATE_STATUS_FAILED, "error: cannot pull with rebase"

        with _colorEnv(), \
                mock.patch.object(repocli, "discoverRepositories",
                                  lambda rootDir: ["."]), \
                mock.patch.object(repocli, "buildUpdateUnits",
                                  lambda rootDir, repoPaths: [_FakeUnit()]), \
                mock.patch.object(repocli, "updateUnit", fakeUpdate):
            out = _TtyStream()
            code = repocli.runPull("/tmp", out=out)
        output = out.getvalue()
        self.assertEqual(code, 1, output)
        self.assertIn(
            "\x1b[36m[fakeRepo]\x1b[0m "
            "\x1b[31merror: cannot pull with rebase\x1b[0m\n", output)
        self.assertIn(
            "\x1b[36m[fakeRepo]\x1b[0m \x1b[31mfailed\x1b[0m\n", output)
        self.assertTrue(output.endswith(
            "Finished: 0 updated, \x1b[31m1\x1b[0m failed.\n"), output)

    def testFinishedCountsUseSuccessAndFailureColors(self):
        def fakeUpdate(unit, strategy, isCancelled=None, onOutput=None,
                       **kwargs):
            if unit.displayName == "ok":
                return UPDATE_STATUS_UP_TO_DATE, ""
            return UPDATE_STATUS_FAILED, "boom"

        units = [_NamedUnit("ok"), _NamedUnit("bad")]
        with _colorEnv(), \
                mock.patch.object(repocli, "discoverRepositories",
                                  lambda rootDir: ["."]), \
                mock.patch.object(repocli, "buildUpdateUnits",
                                  lambda rootDir, repoPaths: units), \
                mock.patch.object(repocli, "updateUnit", fakeUpdate):
            out = _TtyStream()
            code = repocli.runPull("/tmp", out=out)
        output = out.getvalue()
        self.assertEqual(code, 1, output)
        self.assertTrue(output.endswith(
            "Finished: \x1b[32m1\x1b[0m updated, "
            "\x1b[31m1\x1b[0m failed.\n"), output)

    def testFailedPushFinishedCountsAreColored(self):
        def fakePush(unit, autoUpdate, isCancelled, onOutput, color=False):
            if unit.displayName == "ok":
                return PUSH_STATUS_PUSHED, ""
            return PUSH_STATUS_FAILED, "boom"

        units = [_NamedUnit("ok"), _NamedUnit("bad")]
        with _colorEnv(), \
                mock.patch.object(repocli, "discoverRepositories",
                                  lambda rootDir: ["."]), \
                mock.patch.object(repocli, "buildPushUnits",
                                  lambda rootDir, repoPaths: units), \
                mock.patch.object(repocli, "inspectPushUnit",
                                  lambda unit: (PUSH_STATUS_NEEDS_PUSH, 1)), \
                mock.patch.object(repocli, "pushUnit", fakePush):
            out = _TtyStream()
            code = repocli.runPush("/tmp", out=out)
        output = out.getvalue()
        self.assertEqual(code, 1, output)
        self.assertTrue(output.endswith(
            "Finished: \x1b[32m1\x1b[0m pushed, "
            "\x1b[31m1\x1b[0m failed.\n"), output)


class TestCliEntryPoint(unittest.TestCase):

    def testPullOutsideRepositoryFails(self):
        with TemporaryDirectory() as tempDir:
            args = _parse(["pull"])
            err = io.StringIO()
            with mock.patch.object(repocli.os, "getcwd",
                                   return_value=tempDir):
                with contextlib.redirect_stderr(err):
                    code = repocli.runPullCommand(args)
        self.assertEqual(code, 1)
        self.assertIn("not inside a git repository", err.getvalue())

    def testMissingGitFails(self):
        args = _parse(["pull"])
        err = io.StringIO()
        with mock.patch.object(repocli, "initGitForCli", return_value=None):
            with contextlib.redirect_stderr(err):
                code = repocli.runPullCommand(args)
        self.assertEqual(code, 1)
        self.assertIn("git executable not found", err.getvalue())
