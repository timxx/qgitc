# -*- coding: utf-8 -*-
"""Push support for all repositories of one working copy.

QGitc keeps several repositories together in two ways (see
:mod:`qgitc.repoupdate`): a repository that manages submodules, and unrelated
repositories kept in separate sub-directories. Pulling can leave the submodule
working trees to their superproject, but pushing cannot: the superproject
records which commit a submodule has to be on, yet that commit only reaches the
submodule's own remote through a push started inside the submodule. Every
repository discovered for the working copy is therefore pushed on its own.

A push fails when the local branch is behind its remote. :func:`pushUnit` can
then update that repository (``pull --rebase --autostash``) and retry the push
once - only the repository that was rejected is updated, its siblings are not
touched.
"""

import os
from dataclasses import dataclass
from typing import List, Optional

from qgitc.gitutils import Git
from qgitc.repoupdate import (
    PULL_STRATEGY_REBASE_AUTOSTASH,
    abortOperation,
    hasConflictOutput,
    hasRemote,
    hasUnmergedPaths,
    inProgressOperation,
    pullArgs,
    repoDisplayName,
    runGitStreaming,
    summarizeError,
    supportsPullAutostash,
)

# push statuses
PUSH_STATUS_PENDING = "pending"
PUSH_STATUS_NEEDS_PUSH = "needs-push"
PUSH_STATUS_NO_NEED = "no-need"
PUSH_STATUS_RUNNING = "running"
PUSH_STATUS_PUSHED = "pushed"
PUSH_STATUS_UP_TO_DATE = "up-to-date"
PUSH_STATUS_UPDATED_AND_PUSHED = "updated-and-pushed"
PUSH_STATUS_SKIPPED = "skipped"
PUSH_STATUS_DETACHED = "detached"
PUSH_STATUS_FAILED = "failed"
PUSH_STATUS_ABORTED = "aborted"

_UP_TO_DATE_PATTERN = "Everything up-to-date"

# Git reports a branch that is behind its remote with these hints; a remote
# hook that declines the push must not trigger an update of the local branch,
# so the generic "failed to push some refs" line is not enough
_PUSH_REJECTED_MARKERS = (
    "non-fast-forward",
    "fetch first",
    "Updates were rejected because the remote contains work",
    "Updates were rejected because the tip of your current branch is behind",
)


@dataclass
class PushUnit:
    """One repository that the push action pushes."""

    relativePath: str
    absolutePath: str
    # resolved by pushUnit() when the caller did not look at it yet: probing
    # every repository costs a git process and the push is going to run one
    # anyway
    hasRemote: Optional[bool] = None

    @property
    def isTopLevel(self) -> bool:
        return self.relativePath in ("", ".")

    @property
    def displayName(self) -> str:
        return repoDisplayName(self.relativePath, self.absolutePath)

    def __repr__(self):
        return "PushUnit(%r, remote=%r)" % (self.relativePath, self.hasRemote)


def pushArgs():
    """Return the git arguments that push the current branch of a unit."""
    return ["push", "--progress"]


def isPushUpToDateOutput(output: str) -> bool:
    """Return whether a push reported that everything was already pushed."""
    return _UP_TO_DATE_PATTERN in (output or "")


def isPushRejected(output: str) -> bool:
    """Return whether a push was rejected because the branch is behind."""
    return any(marker in (output or "") for marker in _PUSH_REJECTED_MARKERS)


def isDetachedHead(repoDir) -> bool:
    """Return whether *repoDir* has a detached HEAD.

    A submodule working tree is normally checked out at the commit its
    superproject records, so it has no branch to push.
    """
    data = Git.checkOutput(["symbolic-ref", "-q", "--short", "HEAD"],
                           text=True, repoDir=repoDir)
    return not (data and data.strip())


def buildPushUnits(rootDir, repoPaths) -> List[PushUnit]:
    """Return the units to push for the working copy at *rootDir*.

    *repoPaths* is the repository list QGitc has already discovered for the
    working copy (see ``ApplicationBase.submodules``): ``"."`` for *rootDir*
    itself and repo-relative paths for the repositories below it. Unlike
    :func:`qgitc.repoupdate.buildUpdateUnits`, every repository is a unit of
    its own - a submodule working tree is not covered by a push of its
    superproject.
    """
    rootDir = os.path.abspath(rootDir)

    if not repoPaths:
        # the repository list is filled asynchronously; when the dialog opens
        # before discovery finished the opened repository can still be pushed
        repoPaths = ["."]

    units = []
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
        units.append(PushUnit(relativePath, absolutePath))

    units.sort(key=lambda unit: unit.relativePath.lower())
    # the opened repository always comes first
    units.sort(key=lambda unit: not unit.isTopLevel)
    return units


def _revListCount(repoDir, revisionRange) -> Optional[int]:
    data = Git.checkOutput(["rev-list", "--count"] + revisionRange,
                           text=True, repoDir=repoDir)
    if not data:
        return None
    try:
        return int(data.strip())
    except ValueError:
        return None


def inspectPushUnit(unit: PushUnit):
    """Classify *unit* before it is pushed, returning ``(status, count)``.

    The count is the number of commits that the push would send to the remote,
    ``None`` when it cannot be counted, and 0 when there is nothing to push.
    Repositories that cannot be pushed at all are classified up front, so the
    dialog can list them without starting the action.
    """
    if unit.hasRemote is None:
        unit.hasRemote = hasRemote(unit.absolutePath)
    if not unit.hasRemote:
        return PUSH_STATUS_SKIPPED, 0
    if isDetachedHead(unit.absolutePath):
        return PUSH_STATUS_DETACHED, 0

    count = _revListCount(unit.absolutePath, ["@{u}..HEAD"])
    if count is None:
        # no upstream configured: count what no remote branch holds yet
        count = _revListCount(unit.absolutePath, ["HEAD", "--not", "--remotes"])
    if count == 0:
        return PUSH_STATUS_NO_NEED, 0
    return PUSH_STATUS_NEEDS_PUSH, count


def summarizePushError(output: str, code=None) -> str:
    """Turn a failed push output into one short line for the UI."""
    if isPushRejected(output):
        # git's own error line only says "failed to push some refs", the
        # reason lives in the hint lines below it
        return "the remote branch has commits that are not in the local branch"
    return summarizeError(output, code)


def _pullForPush(unit: PushUnit, isCancelled=None, onOutput=None,
                 color=False):
    """Update *unit* before retrying its rejected push.

    Returns ``(ok, message)``. A conflict caused by this update is aborted, so
    the working copy is left in the state it had before it.
    """
    autostashSupported = supportsPullAutostash()
    operationBefore = inProgressOperation(unit.absolutePath)

    code, output = runGitStreaming(
        unit.absolutePath,
        pullArgs(PULL_STRATEGY_REBASE_AUTOSTASH, autostashSupported),
        isCancelled, onOutput, color=color)
    if code != 0:
        message = summarizeError(output, code)
        if operationBefore is None and hasConflictOutput(output):
            operationAfter = inProgressOperation(unit.absolutePath)
            if abortOperation(unit.absolutePath, operationAfter,
                              color=color):
                message = "%s (%s aborted)" % (message, operationAfter)
        return False, message

    if hasUnmergedPaths(unit.absolutePath):
        # restoring the stashed changes can conflict while the update still
        # exits successfully, the working copy is then left to the user
        return (False,
                "conflicts in the working copy, resolve them: %s"
                % summarizeError(output, code))
    return True, ""


def pushUnit(unit: PushUnit, autoUpdate=False, isCancelled=None,
             onOutput=None, color=False):
    """Push one unit, returning ``(status, message)``.

    When the push is rejected because the local branch is behind and
    *autoUpdate* is true, the unit is updated with ``pull --rebase
    --autostash`` and pushed again. Raises :class:`UpdateCancelled` when the
    caller aborts.
    """
    if unit.hasRemote is None:
        unit.hasRemote = hasRemote(unit.absolutePath)
    if not unit.hasRemote:
        return PUSH_STATUS_SKIPPED, "no remote"

    if isDetachedHead(unit.absolutePath):
        return PUSH_STATUS_DETACHED, "detached HEAD, nothing to push"

    code, output = runGitStreaming(
        unit.absolutePath, pushArgs(), isCancelled, onOutput, color=color)
    if code == 0:
        if isPushUpToDateOutput(output):
            return PUSH_STATUS_UP_TO_DATE, ""
        return PUSH_STATUS_PUSHED, ""

    if not autoUpdate or not isPushRejected(output):
        return PUSH_STATUS_FAILED, summarizePushError(output, code)

    updated, message = _pullForPush(unit, isCancelled, onOutput,
                                    color=color)
    if not updated:
        return PUSH_STATUS_FAILED, message

    code, output = runGitStreaming(
        unit.absolutePath, pushArgs(), isCancelled, onOutput, color=color)
    if code != 0:
        return PUSH_STATUS_FAILED, summarizePushError(output, code)
    return PUSH_STATUS_UPDATED_AND_PUSHED, ""
