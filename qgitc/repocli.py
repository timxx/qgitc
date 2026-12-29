# -*- coding: utf-8 -*-
"""Headless pull and push of every repository in one working copy.

``qgitc pull`` and ``qgitc push`` reuse what the GUI actions run: the
repository discovery of :mod:`qgitc.repodiscovery`, the units and per-unit
actions of :mod:`qgitc.repoupdate` and :mod:`qgitc.repopush`, and one worker
thread per repository. Nothing here creates a QApplication, so the commands
can run in a terminal or from a hook.
"""

import os
import re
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
    stripAnsi,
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


_ANSI_RESET = "\x1b[0m"
_ANSI_RED = "\x1b[31m"
_ANSI_GREEN = "\x1b[32m"
# one color for every repository tag; red is reserved for error lines
_ANSI_REPO = "\x1b[36m"
_ERROR_LINE_PATTERN = re.compile(
    r"(?:^|\s)(?i:error|fatal):"
    r"|^\s*CONFLICT\b"
    r"|Automatic merge failed"
    r"|^\s*!\s+\[(?:remote )?rejected\]")


def supportsColor(stream) -> bool:
    """Return whether ANSI colors may be written to *stream*."""
    if os.environ.get("NO_COLOR"):
        return False
    if os.environ.get("TERM", "").lower() == "dumb":
        return False
    isatty = getattr(stream, "isatty", None)
    if not isatty:
        return False
    try:
        if not isatty():
            return False
    except (OSError, ValueError):
        return False
    return True


class _Output:
    """Thread-safe writer that prefixes every output line with its repo.

    On a color terminal every repository tag is cyan, while error text is red.
    Without color support the output is plain text.
    """

    def __init__(self, stream):
        self._stream = stream
        self._color = supportsColor(stream)
        self._lock = threading.Lock()
        # keyed by repository, so two repositories with the same label never
        # share a pending progress line
        self._pending = {}
        # repositories whose git output was already shown; a failure summary
        # must not repeat the error lines that were just printed
        self._written = set()

    @property
    def color(self):
        return self._color

    def _formatLine(self, name, text, isError=False):
        plainText = stripAnsi(text)
        if not self._color:
            return "[%s] %s" % (name, plainText)
        tag = "%s[%s]%s" % (_ANSI_REPO, name, _ANSI_RESET)
        if isError:
            # Replace git's partial error coloring so the whole line is red
            # without an embedded reset ending it halfway through.
            return "%s %s%s%s" % (tag, _ANSI_RED, plainText, _ANSI_RESET)
        return "%s %s" % (tag, text)

    def writeLine(self, name, text, key=None, isError=False):
        with self._lock:
            if key is not None:
                self._written.add(key)
            if _ERROR_LINE_PATTERN.search(stripAnsi(text)):
                isError = True
            self._stream.write(
                self._formatLine(name, text, isError) + "\n")
            self._stream.flush()

    def writeSummary(self, text, isError=False):
        """Write a closing line that belongs to no repository."""
        with self._lock:
            if self._color and isError:
                text = _ANSI_RED + text + _ANSI_RESET
            self._stream.write(text + "\n")
            self._stream.flush()

    def _formatCount(self, count, color):
        text = str(count)
        if self._color and count > 0:
            return "%s%s%s" % (color, text, _ANSI_RESET)
        return text

    def writeFinished(self, done, action, failed=None, skipped=0):
        """Write the closing count, coloring successful and failed counts."""
        doneText = self._formatCount(done, _ANSI_GREEN)
        if failed is None:
            text = "Finished: %s repositories %s." % (doneText, action)
        else:
            failedText = self._formatCount(failed, _ANSI_RED)
            text = "Finished: %s %s, %s failed." % (
                doneText, action, failedText)
        if skipped:
            text += " %d skipped." % skipped
        self.writeSummary(text)

    def writeChunk(self, key, name, text):
        if not text:
            return
        with self._lock:
            # git progress uses a carriage return to redraw one line; keep the
            # last state of such a line instead of replaying every redraw
            pending = self._pending.get(key, "") + text
            lines = pending.replace("\r\n", "\n").split("\n")
            self._pending[key] = lines.pop()
            for rawLine in lines:
                line = rawLine.split("\r")[-1].rstrip()
                if line:
                    self._written.add(key)
                    isError = bool(
                        _ERROR_LINE_PATTERN.search(stripAnsi(line)))
                    self._stream.write(
                        self._formatLine(name, line, isError) + "\n")
            self._stream.flush()

    def flushPending(self, key, name):
        with self._lock:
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
                              pullCommand=command, color=output.color)

        statuses = _runUnits(units, action, output, aborted,
                             UPDATE_STATUS_ABORTED, UPDATE_STATUS_FAILED)
    except KeyboardInterrupt:
        output.writeSummary("aborted")
        return 130
    except Exception as e:
        logger.exception("pull failed in %s", rootDir)
        output.writeSummary("pull failed: %s" % e, isError=True)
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
                output.writeLine(name, "failed", key, isError=True)
            else:
                output.writeLine(name, "failed: %s" % message, key,
                                 isError=True)
        elif status == UPDATE_STATUS_ABORTED:
            wasAborted = True
            output.writeLine(name, "aborted", key)
        elif status == UPDATE_STATUS_SKIPPED:
            skipped += 1
            output.writeLine(name, "no remote", key)
        elif status == UPDATE_STATUS_UP_TO_DATE:
            done += 1
            # git already printed "Already up to date." (or the branch
            # variant); only add the tag when the pull printed nothing
            if not output.hasOutput(key):
                output.writeLine(name, "up to date", key)
        else:
            done += 1

    if wasAborted:
        output.writeSummary("Aborted: %d updated, %d failed."
                            % (done, failed))
        return 130
    if failed:
        output.writeFinished(done, "updated", failed=failed)
        return 1
    output.writeFinished(done, "updated", skipped=skipped)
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
            return pushUnit(unit, autoUpdate, isCancelled, onOutput,
                            color=output.color)

        statuses = _runUnits(units, action, output, aborted,
                             PUSH_STATUS_ABORTED, PUSH_STATUS_FAILED)
    except KeyboardInterrupt:
        output.writeSummary("aborted")
        return 130
    except Exception as e:
        logger.exception("push failed in %s", rootDir)
        output.writeSummary("push failed: %s" % e, isError=True)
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
                output.writeLine(name, "failed", key, isError=True)
            else:
                output.writeLine(name, "failed: %s" % message, key,
                                 isError=True)
        elif status == PUSH_STATUS_ABORTED:
            wasAborted = True
            output.writeLine(name, "aborted", key)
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
                output.writeLine(name, "updated and pushed", key)

    if wasAborted:
        output.writeSummary("Aborted: %d pushed, %d failed."
                            % (done, failed))
        return 130
    if failed:
        output.writeFinished(done, "pushed", failed=failed)
        return 1
    output.writeFinished(done, "pushed", skipped=skipped)
    return 0


def runPullCommand(args):
    """Entry point for ``qgitc pull``; returns the process exit code."""
    if initGitForCli() is None:
        _writeCliError("qgitc: git executable not found")
        return 1
    rootDir = Git.repoTopLevelDir(os.getcwd())
    if not rootDir:
        _writeCliError("qgitc: not inside a git repository")
        return 1
    return runPull(rootDir, args.rebase, args.autostash)


def runPushCommand(args):
    """Entry point for ``qgitc push``; returns the process exit code."""
    if initGitForCli() is None:
        _writeCliError("qgitc: git executable not found")
        return 1
    rootDir = Git.repoTopLevelDir(os.getcwd())
    if not rootDir:
        _writeCliError("qgitc: not inside a git repository")
        return 1
    return runPush(rootDir, args.autoUpdate)


def _writeCliError(text):
    if supportsColor(sys.stderr):
        text = _ANSI_RED + text + _ANSI_RESET
    sys.stderr.write(text + "\n")
