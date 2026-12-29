# -*- coding: utf-8 -*-
"""Pull support for all repositories of one working copy.

QGitc supports two ways of keeping several repositories together:

* a repository that manages its children as git submodules. The commit a
  submodule lives on is the one recorded by its superproject, so a submodule
  working tree is never updated on its own - the superproject records which
  commit is newer;
* unrelated repositories kept in separate sub-directories below the opened
  one. Each of those is independent and is pulled on its own.

:func:`buildUpdateUnits` turns the repository list of a working copy into
``UpdateUnit`` objects that follow exactly those rules, and :func:`updateUnit`
pulls one of them, including the recursive submodule checkout when the unit
uses submodules.
"""

import configparser
import os
import re
from dataclasses import dataclass
from typing import Optional

from qgitc.common import logger
from qgitc.gitutils import Git, GitProcess
from qgitc.subprocessrunner import StreamingProcess

# pull strategies, stored in settings
PULL_STRATEGY_REBASE_AUTOSTASH = 0
PULL_STRATEGY_REBASE = 1
PULL_STRATEGY_MERGE = 2
PULL_STRATEGY_FF_ONLY = 3

PULL_STRATEGIES = (
    PULL_STRATEGY_REBASE_AUTOSTASH,
    PULL_STRATEGY_REBASE,
    PULL_STRATEGY_MERGE,
    PULL_STRATEGY_FF_ONLY,
)

# unit statuses
UPDATE_STATUS_PENDING = "pending"
UPDATE_STATUS_RUNNING = "running"
UPDATE_STATUS_SUCCESS = "success"
UPDATE_STATUS_UP_TO_DATE = "up-to-date"
UPDATE_STATUS_SKIPPED = "skipped"
UPDATE_STATUS_FAILED = "failed"
UPDATE_STATUS_ABORTED = "aborted"

_UP_TO_DATE_PATTERN = re.compile(
    r"Already up to date\.|Current branch .+ is up to date\.|is up to date\.")

_CONFLICT_MARKERS = (
    "CONFLICT",
    "could not apply",
    "Automatic merge failed",
    "needs merge",
)

_ANSI_ESCAPE_PATTERN = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]|[@-Z\\-_])")


def stripAnsi(text: str) -> str:
    """Remove ANSI escape sequences from terminal output."""
    return _ANSI_ESCAPE_PATTERN.sub("", text)


_ERROR_PREFIXES = ("error:", "fatal:", "remote: error", "CONFLICT")

_MAX_ERROR_LINES = 3
_MAX_ERROR_CHARS = 320

# `pull --autostash` appeared in Git 2.9; older releases only honor the
# `rebase.autoStash` configuration, which pullArgs() falls back to
_AUTOSTASH_PULL_VERSION = (2, 9, 0)


class UpdateCancelled(Exception):
    """Raised inside a unit update when the caller aborts the operation."""


@dataclass
class UpdateUnit:
    """One repository that the update-code action pulls."""

    relativePath: str
    absolutePath: str
    hasSubmodules: bool = False
    # resolved by updateUnit() when the caller did not look at it yet: probing
    # every repository costs a git process and the pull is going to run one
    # anyway
    hasRemote: Optional[bool] = None

    @property
    def isTopLevel(self) -> bool:
        return self.relativePath in ("", ".")

    @property
    def displayName(self) -> str:
        return repoDisplayName(self.relativePath, self.absolutePath)

    def __repr__(self):
        return "UpdateUnit(%r, submodules=%r, remote=%r)" % (
            self.relativePath, self.hasSubmodules, self.hasRemote)


def repoDisplayName(relativePath: str, absolutePath: str) -> str:
    """Return the short name shown for a repository in logs and dialogs.

    Only the repository's own directory is shown; its parent directories
    below the opened working copy are left out.
    """
    if relativePath in ("", "."):
        path = absolutePath
    else:
        path = relativePath
    name = os.path.basename(os.path.normpath(path))
    return name or path or absolutePath


def gitEnv():
    """The environment git children expect from QGitc."""
    env = os.environ.copy()
    env["LANGUAGE"] = "en_US"
    return env


def hasSubmodules(directory) -> bool:
    """Return whether the repository at *directory* manages submodules."""
    return os.path.isfile(os.path.join(directory, ".gitmodules"))


def hasRemote(directory) -> bool:
    """Return whether the repository at *directory* has a remote at all."""
    data = Git.checkOutput(["remote"], text=True, repoDir=directory)
    return bool(data and data.strip())


def _gitDirOfWorktreeFile(directory):
    """Return the git directory a ``.git`` *file* points at, or ``None``."""
    gitFile = os.path.join(directory, ".git")
    if not os.path.isfile(gitFile):
        return None

    try:
        with open(gitFile, "r", encoding="utf-8", errors="replace") as f:
            text = f.read()
    except OSError:
        return None

    match = re.match(r"\s*gitdir:\s*(.+)", text.strip())
    if not match:
        return None

    gitDir = match.group(1).strip()
    if not os.path.isabs(gitDir):
        gitDir = os.path.join(directory, gitDir)
    return os.path.abspath(gitDir)


def _pathSegments(path):
    """Return the lower-cased segments of *path* for layout comparisons."""
    return os.path.normcase(os.path.abspath(path)).replace("\\", "/").split("/")


def _isSubmoduleGitDir(gitDir) -> bool:
    """Return whether *gitDir* follows git's submodule layout.

    A submodule's git directory always lives below the superproject's
    ``.git/modules`` directory, wherever the submodule itself is checked out -
    ``3rdparty/tree-sitter`` has its git directory at
    ``.git/modules/3rdparty/tree-sitter``.
    """
    segments = _pathSegments(gitDir)
    for index in range(len(segments) - 1):
        if segments[index] == ".git" and segments[index + 1] == "modules":
            return True
    return False


def isSubmoduleRepo(directory) -> bool:
    """Return whether *directory* is an initialized submodule working tree.

    A submodule working tree has a ``.git`` *file* pointing into the
    superproject's ``.git/modules`` directory; a repository cloned on its own
    owns a ``.git`` directory, and a linked worktree points below
    ``.git/worktrees`` instead. Only layouts git does not produce fall back to
    asking git for the superproject.
    """
    if not directory or not os.path.isdir(directory):
        return False

    gitDir = _gitDirOfWorktreeFile(directory)
    if gitDir is None:
        # the repository owns its .git directory, so it is not a submodule
        return False

    if _isSubmoduleGitDir(gitDir):
        return True

    segments = _pathSegments(gitDir)
    if ".git" in segments and "worktrees" in segments:
        # a linked worktree is an independent repository
        return False

    if not Git.isRepoRoot(directory):
        return False

    data = Git.checkOutput(
        ["rev-parse", "--show-superproject-working-tree"], text=True,
        repoDir=directory)
    return bool(data and data.strip())


def _isInside(path, parentDir):
    """Return whether *path* is a strict sub-directory of *parentDir*."""
    path = os.path.normcase(os.path.abspath(path))
    parentDir = os.path.normcase(os.path.abspath(parentDir))
    return path.startswith(parentDir + os.sep)


def _isInWorkingCopy(path, rootDir):
    """Return whether *path* is *rootDir* itself or a directory below it."""
    return os.path.normcase(os.path.abspath(path)) == \
        os.path.normcase(os.path.abspath(rootDir)) or _isInside(path, rootDir)


def _superprojectOfGitDir(gitDir):
    """Return the working tree owning *gitDir* as a submodule, or ``None``.

    A submodule's git directory is ``<superproject>/.git/modules/<path>``, so
    the part before ``.git/modules`` names the superproject without running
    git.
    """
    normalized = os.path.abspath(gitDir).replace("\\", "/")
    marker = "/.git/modules/"
    index = normalized.lower().find(marker)
    if index < 0:
        return None
    return os.path.abspath(normalized[:index].replace("/", os.sep))


def _declaredSubmodulePaths(repoDir, cache):
    """Return the submodule paths *repoDir* declares in its ``.gitmodules``."""
    key = os.path.normcase(os.path.abspath(repoDir))
    paths = cache.get(key)
    if paths is not None:
        return paths

    paths = set()
    gitModules = os.path.join(repoDir, ".gitmodules")
    if os.path.isfile(gitModules):
        parser = configparser.RawConfigParser()
        try:
            with open(gitModules, "r", encoding="utf-8") as f:
                parser.read_file(f)
        except (OSError, UnicodeError, configparser.Error) as e:
            logger.warning("cannot read %s: %s", gitModules, e)
        else:
            for section in parser.sections():
                path = parser.get(section, "path", fallback="")
                if path:
                    paths.add(path.replace("\\", "/").strip("/"))
    cache[key] = paths
    return paths


def _declaredSubmoduleSuperproject(directory, rootDir, cache):
    """Return the ancestor repository declaring *directory* as a submodule.

    A submodule that was cloned by hand owns its ``.git`` directory, so the
    git directory layout does not tell that it is a submodule; the owning
    repository still lists it in its ``.gitmodules``.
    """
    rootKey = os.path.normcase(os.path.abspath(rootDir))
    parent = os.path.dirname(os.path.abspath(directory))
    while True:
        parentKey = os.path.normcase(parent)
        if parentKey != rootKey and not _isInside(parent, rootDir):
            return None
        if hasSubmodules(parent) and Git.isRepoRoot(parent):
            relative = os.path.relpath(directory, parent).replace("\\", "/")
            if relative in _declaredSubmodulePaths(parent, cache):
                return parent
        if parentKey == rootKey:
            return None
        parent = os.path.dirname(parent)


def superprojectOf(directory, rootDir=None, submoduleCache=None):
    """Return the working tree that owns *directory* as a submodule.

    Returns ``None`` for a repository that stands on its own. The git
    directory layout answers for submodules initialized by git, and the
    ``.gitmodules`` of the ancestors answers for a submodule the user cloned
    by hand, so *rootDir* and a shared *submoduleCache* keep the check free of
    git processes. Only a caller without a working copy asks git.
    """
    gitDir = _gitDirOfWorktreeFile(directory)
    if gitDir:
        if _isSubmoduleGitDir(gitDir):
            superproject = _superprojectOfGitDir(gitDir)
            if superproject:
                return superproject
        else:
            segments = _pathSegments(gitDir)
            if ".git" in segments and "worktrees" in segments:
                # a linked worktree is an independent repository
                return None

    if not Git.isRepoRoot(directory):
        return None

    if rootDir is not None and submoduleCache is not None:
        # a superproject of a directory below the working copy is inside the
        # working copy itself, so the ancestor walk covers every case
        return _declaredSubmoduleSuperproject(directory, rootDir,
                                              submoduleCache)

    data = Git.checkOutput(
        ["rev-parse", "--show-superproject-working-tree"], text=True,
        repoDir=directory)
    data = (data or "").strip()
    if data:
        return os.path.abspath(data)
    return None


def buildUpdateUnits(rootDir, repoPaths):
    """Return the units to pull for the working copy at *rootDir*.

    *repoPaths* is the repository list QGitc has already discovered for the
    working copy (see ``ApplicationBase.submodules``): ``"."`` for *rootDir*
    itself and repo-relative paths for the repositories below it. Submodule
    working trees are dropped - their superproject records the commit they
    have to be on - and repositories nested below such a working tree are
    dropped with it. Discovery walks a limited depth, so a superproject can be
    missing from *repoPaths*; it is added back so the pull still runs on the
    repository that owns the submodule.
    """
    rootDir = os.path.abspath(rootDir)

    if not repoPaths:
        # the repository list is filled asynchronously; when the dialog opens
        # before discovery finished the opened repository can still be updated
        repoPaths = ["."]

    candidates = []
    seen = set()
    for repoPath in repoPaths or []:
        relativePath = (repoPath or "").replace("\\", "/").strip().strip("/")
        if not relativePath:
            relativePath = "."
        absolutePath = rootDir if relativePath == "." else \
            os.path.abspath(os.path.join(rootDir, relativePath))

        key = os.path.normcase(absolutePath)
        if key in seen:
            continue
        seen.add(key)

        if not Git.isRepoRoot(absolutePath):
            continue
        candidates.append(UpdateUnit(relativePath, absolutePath,
                                     hasSubmodules(absolutePath)))

    submoduleCache = {}
    known = set()
    units = []
    queue = list(candidates)
    while queue:
        unit = queue.pop(0)
        key = os.path.normcase(unit.absolutePath)
        if key in known:
            continue
        known.add(key)

        if not unit.isTopLevel:
            superproject = superprojectOf(unit.absolutePath, rootDir,
                                          submoduleCache)
            if superproject and _isInWorkingCopy(superproject, rootDir):
                superKey = os.path.normcase(superproject)
                if superKey not in known:
                    relativePath = os.path.relpath(
                        superproject, rootDir).replace("\\", "/")
                    queue.append(UpdateUnit(relativePath, superproject,
                                            hasSubmodules(superproject)))
                continue

        units.append(unit)

    units.sort(key=lambda unit: unit.relativePath.lower())
    # the opened repository always comes first
    units.sort(key=lambda unit: not unit.isTopLevel)
    return units


def pullArgs(strategy: int, autostashSupported: bool = True):
    """Return the git arguments implementing *strategy*.

    ``--autostash`` needs a recent git, so a configured ``rebase.autoStash``
    is used instead when the installed git does not know the option.
    """
    prefix = []
    args = ["pull", "--progress"]

    if strategy == PULL_STRATEGY_REBASE_AUTOSTASH:
        args.append("--rebase")
        if autostashSupported:
            args.append("--autostash")
        else:
            prefix = ["-c", "rebase.autoStash=true"]
    elif strategy == PULL_STRATEGY_REBASE:
        args.append("--rebase")
        prefix = ["-c", "rebase.autoStash=false"]
    elif strategy == PULL_STRATEGY_MERGE:
        args.append("--no-rebase")
    elif strategy == PULL_STRATEGY_FF_ONLY:
        args.append("--ff-only")
    else:
        raise ValueError("unknown pull strategy: %r" % (strategy,))

    return prefix + args


def pullCommandArgs(rebase=None, autostash=None):
    """Return git arguments for the native pull options of the command line.

    The command line mirrors ``git pull`` itself: an option that was not
    given is left out, so the repository's git configuration decides. That
    differs from :func:`pullArgs`, whose strategies describe the explicit
    choices of the GUI dialog.
    """
    args = ["pull", "--progress"]
    if rebase is True:
        args.append("--rebase")
    elif rebase is False:
        args.append("--no-rebase")
    if autostash is True:
        args.append("--autostash")
    elif autostash is False:
        args.append("--no-autostash")
    return args


def supportsPullAutostash() -> bool:
    """Return whether ``git pull`` accepts ``--autostash``.

    Availability is a property of the git release, so the version probed
    once at startup decides it instead of parsing ``git pull -h``: the usage
    text is localized, truncated for narrow terminals, and missing entirely
    in some builds.
    """
    return Git.versionGE(*_AUTOSTASH_PULL_VERSION)


def runGitStreaming(repoDir, args, isCancelled=None, onOutput=None,
                    pumpInterval=0.1, color=False):
    """Run git in *repoDir*, returning ``(exitCode, output)``.

    The child is pumped instead of waited on, so output reaches *onOutput*
    while git still runs and *isCancelled* is polled between pumps. Raises
    :class:`UpdateCancelled` when the caller aborts. With *color*, git is
    forced to emit its native colors to *onOutput*; the returned output is
    always plain text so callers can inspect it safely.
    """
    gitBin = GitProcess.GIT_BIN
    if not gitBin:
        return 127, "git executable not found"

    command = [gitBin] + list(args)
    if color:
        command[1:1] = ["-c", "color.ui=always"]
    process = StreamingProcess(command, cwd=repoDir,
                               env=gitEnv())
    chunks = []
    try:
        process.start()
    except OSError as e:
        logger.warning("failed to start git %s: %s", args, e)
        return 127, str(e)

    try:
        while True:
            stdout, stderr, done = process.pump(pumpInterval)
            text = stdout.decode("utf-8", "replace") + \
                stderr.decode("utf-8", "replace")
            if text:
                chunks.append(stripAnsi(text))
                if onOutput:
                    onOutput(text)
            if done:
                break
            if isCancelled and isCancelled():
                process.kill()
                raise UpdateCancelled()
    finally:
        process.close()

    return process.returncode or 0, "".join(chunks)


def isUpToDateOutput(output: str) -> bool:
    """Return whether a pull reported that there was nothing to pull."""
    return bool(_UP_TO_DATE_PATTERN.search(output or ""))


def summarizeError(output: str, code=None) -> str:
    """Turn a failed git output into one short line for the UI.

    git puts the detail of a failure on the lines below its ``error:`` line -
    the list of files it refuses to overwrite, the hint how to fix it - so the
    error line alone would drop exactly the part the user needs.
    """
    lines = []
    for rawLine in (output or "").replace("\r", "\n").split("\n"):
        line = rawLine.strip()
        if line:
            lines.append(line)

    errorIndex = None
    for index, line in enumerate(lines):
        if line.startswith(_ERROR_PREFIXES):
            errorIndex = index
            break

    if errorIndex is None:
        errorLines = lines[-_MAX_ERROR_LINES:]
    else:
        errorLines = lines[errorIndex:errorIndex + _MAX_ERROR_LINES]

    text = " ".join(errorLines)
    if len(text) > _MAX_ERROR_CHARS:
        text = text[:_MAX_ERROR_CHARS - 3] + "..."
    if not text:
        text = "git exit code %s" % (code if code is not None else "unknown")
    return text


def hasConflictOutput(output: str) -> bool:
    return any(marker in (output or "") for marker in _CONFLICT_MARKERS)


def hasUnmergedPaths(repoDir) -> bool:
    """Return whether *repoDir* still has files with unresolved conflicts.

    ``git pull --autostash`` exits successfully even when restoring the
    stashed local changes conflicted, so the working copy has to be inspected
    instead of trusting the exit code.
    """
    data = Git.checkOutput(["ls-files", "--unmerged"], text=True,
                           repoDir=repoDir)
    return bool(data and data.strip())


def inProgressOperation(repoDir):
    """Return the operation git has in progress in *repoDir*, if any."""
    gitDir = Git.checkOutput(["rev-parse", "--git-dir"], text=True,
                             repoDir=repoDir)
    if not gitDir or not gitDir.strip():
        return None

    gitDir = gitDir.strip()
    if not os.path.isabs(gitDir):
        gitDir = os.path.join(repoDir, gitDir)

    markers = (
        ("rebase-merge", "rebase"),
        ("rebase-apply", "rebase"),
        ("MERGE_HEAD", "merge"),
        ("CHERRY_PICK_HEAD", "cherry-pick"),
        ("REVERT_HEAD", "revert"),
    )
    for name, operation in markers:
        if os.path.exists(os.path.join(gitDir, name)):
            return operation
    return None


def abortOperation(repoDir, operation, color=False) -> bool:
    """Abort *operation* in *repoDir*, returning whether that worked."""
    if not operation:
        return False
    code, output = runGitStreaming(
        repoDir, [operation, "--abort"], color=color)
    if code != 0:
        logger.warning("failed to abort %s in %s: %s", operation, repoDir,
                       summarizeError(output, code))
        return False
    return True


def updateUnit(unit: UpdateUnit, strategy: int, isCancelled=None,
               onOutput=None, autostashSupported=None, pullCommand=None,
               color=False):
    """Pull one unit, returning ``(status, message)``.

    Raises :class:`UpdateCancelled` when the caller aborts. A conflict caused
    by this pull is aborted before returning, so the working copy is left in
    the state it had before the update.

    *pullCommand* overrides the command built from *strategy*; the command
    line passes its native pull options through it (see
    :func:`pullCommandArgs`). With *color*, git's native colors are sent to
    *onOutput*.
    """
    upToDate = True
    code, output = 0, ""
    if unit.hasRemote is None:
        unit.hasRemote = hasRemote(unit.absolutePath)
    if unit.hasRemote:
        operationBefore = inProgressOperation(unit.absolutePath)
        if pullCommand is None:
            if autostashSupported is None:
                autostashSupported = supportsPullAutostash()
            pullCommand = pullArgs(strategy, autostashSupported)

        code, output = runGitStreaming(
            unit.absolutePath, pullCommand, isCancelled, onOutput,
            color=color)
        if code != 0:
            message = summarizeError(output, code)
            if operationBefore is None and hasConflictOutput(output):
                operationAfter = inProgressOperation(unit.absolutePath)
                if abortOperation(unit.absolutePath, operationAfter,
                                  color=color):
                    message = "%s (%s aborted)" % (message, operationAfter)
            return UPDATE_STATUS_FAILED, message
        upToDate = isUpToDateOutput(output)
    else:
        logger.debug("%s has no remote, submodules only", unit.absolutePath)

    if unit.hasSubmodules:
        code, output = runGitStreaming(
            unit.absolutePath,
            ["submodule", "update", "--init", "--recursive", "--progress"],
            isCancelled, onOutput, color=color)
        if code != 0:
            return UPDATE_STATUS_FAILED, summarizeError(output, code)

    if hasUnmergedPaths(unit.absolutePath):
        # a pull that restored stashed local changes can conflict while still
        # exiting successfully, the working copy is then left to the user
        return (UPDATE_STATUS_FAILED,
                "conflicts in the working copy, resolve them: %s"
                % summarizeError(output, code))

    if not unit.hasRemote:
        return UPDATE_STATUS_SKIPPED, ""
    if upToDate:
        return UPDATE_STATUS_UP_TO_DATE, ""
    return UPDATE_STATUS_SUCCESS, ""
