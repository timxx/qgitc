# -*- coding: utf-8 -*-
"""Headless pull and push of every repository in one working copy.

``qgitc pull`` and ``qgitc push`` reuse what the GUI actions run: the
repository discovery of :mod:`qgitc.repodiscovery`, the units and per-unit
actions of :mod:`qgitc.repoupdate` and :mod:`qgitc.repopush`, and one worker
thread per repository. Nothing here creates a QApplication, so the commands
can run in a terminal or from a hook.
"""

import os
import shutil
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed

from qgitc.common import logger
from qgitc.gitutils import Git
from qgitc.repodiscovery import discoverRepositories
from qgitc.repopush import (
    PUSH_STATUS_ABORTED,
    PUSH_STATUS_DETACHED,
    PUSH_STATUS_FAILED,
    PUSH_STATUS_NO_NEED,
    PUSH_STATUS_PUSHED,
    PUSH_STATUS_SKIPPED,
    PUSH_STATUS_UP_TO_DATE,
    PUSH_STATUS_UPDATED_AND_PUSHED,
    buildPushUnits,
    inspectPushUnit,
    pushUnit,
)
from qgitc.repoupdate import (
    UPDATE_STATUS_ABORTED,
    UPDATE_STATUS_FAILED,
    UPDATE_STATUS_SKIPPED,
    UPDATE_STATUS_UP_TO_DATE,
    UpdateCancelled,
    buildUpdateUnits,
    pullCommandArgs,
    updateUnit,
)


def initGitForCli():
    """Select the git binary QGitc is configured to use, like the GUI.

    Returns the git path, or ``None`` when no git executable is available.
    """
    try:
        from qgitc.settings import Settings
        gitBin = Settings(testing=False).gitBinPath()
    except Exception:
        gitBin = ""
    gitBin = gitBin or shutil.which("git")
    if not gitBin or not os.path.exists(gitBin):
        return None
    Git.initGit(gitBin)
    return gitBin


class _Output:
    """Thread-safe writer that prefixes every output line with its repo."""

    def __init__(self, stream):
        self._stream = stream
        self._lock = threading.Lock()
        # keyed by repository, so two repositories with the same label never
        # share a pending progress line
        self._pending = {}
        # repositories whose git output was already shown; a failure summary
        # must not repeat the error lines that were just printed
        self._written = set()

    def writeLine(self, name, text, key=None):
        with self._lock:
            if key is not None:
                self._written.add(key)
            self._stream.write("[%s] %s\n" % (name, text))
            self._stream.flush()

    def writeSummary(self, text):
        """Write a closing line that belongs to no repository."""
        with self._lock:
            self._stream.write(text + "\n")
            self._stream.flush()

    def writeChunk(self, key, name, text):
        if not text:
            return
        # git progress uses a carriage return to redraw one line; keep the
        # last state of such a line instead of replaying every redraw
        pending = self._pending.get(key, "") + text
        lines = pending.replace("\r\n", "\n").split("\n")
        self._pending[key] = lines.pop()
        with self._lock:
            for rawLine in lines:
                line = rawLine.split("\r")[-1].rstrip()
                if line:
                    self._written.add(key)
                    self._stream.write("[%s] %s\n" % (name, line))
            self._stream.flush()

    def flushPending(self, key, name):
        rest = self._pending.pop(key, "")
        rest = rest.split("\r")[-1].strip()
        if rest:
            self.writeLine(name, rest, key)

    def hasOutput(self, key):
        with self._lock:
            return key in self._written


def _runUnits(units, action, output, aborted, abortedStatus, failedStatus):
    """Run *action(unit, isCancelled, onOutput)* once per unit concurrently.

    Returns a dict mapping the unit index to the returned ``(status,
    message)`` tuple. Workers stop at the next git poll once *aborted* is set.
    """
    statuses = {}
    if not units:
        return statuses

    def runOne(index, unit):
        key = unit.absolutePath
        name = unit.displayName
        if aborted.is_set():
            return index, (abortedStatus, "")
        try:
            status, message = action(
                unit, aborted.is_set,
                lambda text: output.writeChunk(key, name, text))
        except UpdateCancelled:
            status, message = abortedStatus, ""
        except Exception as e:
            logger.exception("failed to run the action for %s", key)
            status, message = failedStatus, str(e)
        output.flushPending(key, name)
        return index, (status, message)

    maxWorkers = max(2, os.cpu_count() or 1)
    maxWorkers = min(len(units), maxWorkers)
    executor = ThreadPoolExecutor(max_workers=maxWorkers)
    futures = []
    try:
        for index, unit in enumerate(units):
            futures.append(executor.submit(runOne, index, unit))
        for future in as_completed(futures):
            index, result = future.result()
            statuses[index] = result
    except BaseException:
        # Ctrl+C: let the workers stop between two git polls before the
        # executor is shut down, so no child is left running
        aborted.set()
        for future in futures:
            future.cancel()
        raise
    finally:
        executor.shutdown(wait=True)
    return statuses


def runPull(rootDir, rebase=None, autostash=None, out=None, aborted=None):
    """Pull every repository of *rootDir*, returning the process exit code.

    *rebase* and *autostash* are tri-state: ``None`` leaves the option out so
    the repository's git configuration decides, exactly like ``git pull``
    without the flag. Returns 0 when every unit succeeded or had nothing to
    pull, 1 when a repository failed and 130 when aborted.
    """
    out = out or sys.stdout
    output = _Output(out)
    aborted = aborted or threading.Event()
    command = pullCommandArgs(rebase, autostash)
    try:
        repoPaths = discoverRepositories(rootDir)
        units = buildUpdateUnits(rootDir, repoPaths)

        def action(unit, isCancelled, onOutput):
            return updateUnit(unit, None, isCancelled, onOutput,
                              pullCommand=command)

        statuses = _runUnits(units, action, output, aborted,
                             UPDATE_STATUS_ABORTED, UPDATE_STATUS_FAILED)
    except KeyboardInterrupt:
        output.writeSummary("aborted")
        return 130
    except Exception as e:
        logger.exception("pull failed in %s", rootDir)
        output.writeSummary("pull failed: %s" % e)
        return 1

    failed = 0
    done = 0
    skipped = 0
    wasAborted = aborted.is_set()
    for index in sorted(statuses):
        status, message = statuses[index]
        name = units[index].displayName
        key = units[index].absolutePath
        if status == UPDATE_STATUS_FAILED:
            failed += 1
            if output.hasOutput(key):
                # git already printed its own error lines with the repo prefix;
                # repeating the summarized message would duplicate them
                output.writeLine(name, "failed")
            else:
                output.writeLine(name, "failed: %s" % message)
        elif status == UPDATE_STATUS_ABORTED:
            wasAborted = True
            output.writeLine(name, "aborted")
        elif status == UPDATE_STATUS_SKIPPED:
            skipped += 1
            output.writeLine(name, "no remote")
        elif status == UPDATE_STATUS_UP_TO_DATE:
            done += 1
            output.writeLine(name, "up to date")
        else:
            done += 1

    if wasAborted:
        output.writeSummary("Aborted: %d updated, %d failed."
                            % (done, failed))
        return 130
    if failed:
        output.writeSummary("Finished: %d updated, %d failed."
                            % (done, failed))
        return 1
    text = "Finished: %d repositories updated." % done
    if skipped:
        text += " %d skipped." % skipped
    output.writeSummary(text)
    return 0


def runPush(rootDir, autoUpdate=True, out=None, aborted=None):
    """Push every repository of *rootDir*, returning the process exit code.

    When *autoUpdate* is true, a rejected push updates only the repository
    that was rejected (``pull --rebase --autostash``) and retries it once.
    Repositories without commits to push are not pushed. Only repositories
    that were actually pushed (or failed to push) are printed; repositories
    with nothing to push, no remote or a detached HEAD stay silent and are
    counted in the closing line. Returns 0 when every unit succeeded or was
    skipped, 1 when one failed and 130 when aborted.
    """
    out = out or sys.stdout
    output = _Output(out)
    aborted = aborted or threading.Event()
    try:
        repoPaths = discoverRepositories(rootDir)
        units = buildPushUnits(rootDir, repoPaths)

        def action(unit, isCancelled, onOutput):
            status, _count = inspectPushUnit(unit)
            if status == PUSH_STATUS_NO_NEED:
                return PUSH_STATUS_NO_NEED, ""
            return pushUnit(unit, autoUpdate, isCancelled, onOutput)

        statuses = _runUnits(units, action, output, aborted,
                             PUSH_STATUS_ABORTED, PUSH_STATUS_FAILED)
    except KeyboardInterrupt:
        output.writeSummary("aborted")
        return 130
    except Exception as e:
        logger.exception("push failed in %s", rootDir)
        output.writeSummary("push failed: %s" % e)
        return 1

    failed = 0
    done = 0
    skipped = 0
    wasAborted = aborted.is_set()
    for index in sorted(statuses):
        status, message = statuses[index]
        name = units[index].displayName
        key = units[index].absolutePath
        if status == PUSH_STATUS_FAILED:
            failed += 1
            if output.hasOutput(key):
                # git already printed its own error lines with the repo prefix;
                # repeating the summarized message would duplicate them
                output.writeLine(name, "failed")
            else:
                output.writeLine(name, "failed: %s" % message)
        elif status == PUSH_STATUS_ABORTED:
            wasAborted = True
            output.writeLine(name, "aborted")
        elif status == PUSH_STATUS_NO_NEED:
            skipped += 1
        elif status == PUSH_STATUS_SKIPPED:
            skipped += 1
        elif status == PUSH_STATUS_DETACHED:
            skipped += 1
        elif status == PUSH_STATUS_UP_TO_DATE:
            skipped += 1
        elif status in (PUSH_STATUS_PUSHED, PUSH_STATUS_UPDATED_AND_PUSHED):
            done += 1
            if status == PUSH_STATUS_UPDATED_AND_PUSHED:
                output.writeLine(name, "updated and pushed")

    if wasAborted:
        output.writeSummary("Aborted: %d pushed, %d failed."
                            % (done, failed))
        return 130
    if failed:
        output.writeSummary("Finished: %d pushed, %d failed."
                            % (done, failed))
        return 1
    text = "Finished: %d repositories pushed." % done
    if skipped:
        text += " %d skipped." % skipped
    output.writeSummary(text)
    return 0


def runPullCommand(args):
    """Entry point for ``qgitc pull``; returns the process exit code."""
    if initGitForCli() is None:
        sys.stderr.write("qgitc: git executable not found\n")
        return 1
    rootDir = Git.repoTopLevelDir(os.getcwd())
    if not rootDir:
        sys.stderr.write("qgitc: not inside a git repository\n")
        return 1
    return runPull(rootDir, args.rebase, args.autostash)


def runPushCommand(args):
    """Entry point for ``qgitc push``; returns the process exit code."""
    if initGitForCli() is None:
        sys.stderr.write("qgitc: git executable not found\n")
        return 1
    rootDir = Git.repoTopLevelDir(os.getcwd())
    if not rootDir:
        sys.stderr.write("qgitc: not inside a git repository\n")
        return 1
    return runPush(rootDir, args.autoUpdate)
