# -*- coding: utf-8 -*-

from typing import Dict, List

from PySide6.QtCore import Signal

from qgitc.common import toSubmodulePath
from qgitc.datafetcher import DataFetcher
from qgitc.diffutils import *
from qgitc.gitutils import Git


class DiffFetcher(DataFetcher):

    diffAvailable = Signal(list, dict)
    # Emits (filename, state) for state updates
    fileStateChanged = Signal(str, FileState)
    # Emits (path, sha1, cwd, repoDir) when a file marker is parsed. The
    # image diff view uses it to bind a section to the fetch that produced
    # it: by the time the section closes, the next sub-commit may already
    # be the active fetch.
    fileStarted = Signal(str, object, str, object)

    def __init__(self, parent=None):
        super(DiffFetcher, self).__init__(parent)
        self._isDiffContent = False
        self._row = 0
        self._firstPatch = True
        self._repoDir = None
        self.repoDirBytes = None
        # Track file states across incremental parse calls
        self._fileStates = {}
        # Track current file being processed (for metadata in next chunk)
        self._currentFileA = None
        self._currentFileB = None
        self._fetchSha1 = None
        # Flag set by makeArgs when sha1 is None (untracked file diff)
        self._isUntrackedDiff = False

    def parse(self, data: bytes):
        lineItems = []
        fileItems: Dict[str, FileInfo] = {}

        if data[-1] == ord(self.separator):
            data = data[:-1]

        lines = data.split(self.separator)
        fullFileAStr = None
        fullFileBStr = None
        fullDisplayFileStr = None
        fileState = FileState.Normal

        def _updateFileState():
            nonlocal fullFileAStr, fullFileBStr, fullDisplayFileStr, fileState
            if fileState != FileState.Normal:
                fileToUpdate = fullDisplayFileStr or fullFileBStr or fullFileAStr
                if fileToUpdate:
                    self._fileStates[fileToUpdate] = fileState
                    if fileToUpdate in fileItems:
                        fileItems[fileToUpdate].state = fileState
            fullFileAStr = None
            fullFileBStr = None
            fullDisplayFileStr = None
            fileState = FileState.Normal

        for line in lines:
            match = diff_re.search(line)
            if match:
                # maybe renamed only
                _updateFileState()
                if match.group(4):  # diff --cc
                    fileA = match.group(4)
                    fileB = None
                else:
                    fileA = match.group(2)
                    fileB = match.group(3)

                if not self._firstPatch:
                    lineItems.append((DiffType.Diff, b''))
                    self._row += 1
                self._firstPatch = False

                fullFileA = self.makeFilePath(fileA)
                fullFileAStr = fullFileA.decode(diff_encoding)

                # renames, keep new file name only
                if fileB and fileB != fileA:
                    fullFileB = self.makeFilePath(fileB)
                    lineItems.append((DiffType.File, fullFileB))
                    fullFileBStr = fullFileB.decode(diff_encoding)
                    fileItems[fullFileBStr] = FileInfo(self._row)
                    if fullFileBStr in self._fileStates:
                        fileItems[fullFileBStr].state = self._fileStates[fullFileBStr]
                    fullDisplayFileStr = fullFileBStr
                    self._currentFileA = fullFileAStr
                    self._currentFileB = fullFileBStr
                    self.fileStarted.emit(
                        fullFileBStr, self._fetchSha1, self.cwd, self._repoDir)
                else:
                    lineItems.append((DiffType.File, fullFileA))
                    fileItems[fullFileAStr] = FileInfo(self._row)
                    # Apply previously tracked state from earlier parse calls
                    if fullFileAStr in self._fileStates:
                        fileItems[fullFileAStr].state = self._fileStates[fullFileAStr]
                    fullDisplayFileStr = fullFileAStr
                    self._currentFileA = fullFileAStr
                    self._currentFileB = None
                    self.fileStarted.emit(
                        fullFileAStr, self._fetchSha1, self.cwd, self._repoDir)

                self._row += 1
                self._isDiffContent = False

                continue

            match = submodule_re.match(line)
            if match:
                if not self._firstPatch:
                    lineItems.append((DiffType.Diff, b''))
                    self._row += 1
                self._firstPatch = False

                submodule = match.group(1)
                lineItems.append((DiffType.File, submodule))
                submoduleStr = submodule.decode(diff_encoding)
                fileItems[submoduleStr] = FileInfo(self._row)
                oldOid = match.group(2)
                newOid = match.group(3)
                oldIsNull = not oldOid.strip(b"0")
                newIsNull = not newOid.strip(b"0")
                if oldIsNull and newIsNull:
                    state = FileState.Normal
                elif oldIsNull:
                    state = FileState.Added
                elif newIsNull:
                    state = FileState.Deleted
                else:
                    state = FileState.Modified
                if state != FileState.Normal:
                    fileItems[submoduleStr].state = state
                    self._fileStates[submoduleStr] = state
                self._row += 1

                lineItems.append((DiffType.FileInfo, line))
                self._row += 1

                self._isDiffContent = True
                continue

            if self._isDiffContent:
                itemType = DiffType.Diff
            elif diff_begin_bre.search(line):
                self._isDiffContent = True
                itemType = DiffType.Diff
                _updateFileState()
            elif line.startswith(b"--- ") or line.startswith(b"+++ "):
                continue
            elif not line:  # ignore the empty info line
                continue
            else:
                itemType = DiffType.FileInfo
                fileToUpdate = fullDisplayFileStr or fullFileBStr or \
                    fullFileAStr or self._currentFileB or self._currentFileA
                currentState = fileState
                if currentState == FileState.Normal and fileToUpdate:
                    currentState = self._fileStates.get(
                        fileToUpdate, FileState.Normal)

                if line.startswith(b"new file mode "):
                    fileState = FileState.Untracked if self._isUntrackedDiff else FileState.Added
                elif line.startswith(b"deleted file mode "):
                    fileState = FileState.Deleted
                elif line.startswith(b"new mode "):
                    fileState = currentState
                    if currentState == FileState.Normal:
                        fileState = FileState.Modified
                    elif currentState == FileState.Renamed:
                        fileState = FileState.RenamedModified
                elif line.startswith(b"rename "):
                    fileState = currentState
                    if currentState == FileState.Normal:
                        fileState = FileState.Renamed
                    elif currentState == FileState.Modified:
                        fileState = FileState.RenamedModified
                elif line.startswith(b"copy to "):
                    fileState = FileState.Added
                elif line.startswith(b"index "):
                    fileState = currentState
                    if currentState == FileState.Renamed:
                        fileState = FileState.RenamedModified
                    elif currentState == FileState.Normal:
                        fileState = FileState.Modified

                if fileState != FileState.Normal:
                    if fileToUpdate:
                        oldState = self._fileStates.get(fileToUpdate)
                        self._fileStates[fileToUpdate] = fileState
                        # If file not in fileItems yet (metadata from previous chunk)
                        if fileToUpdate not in fileItems:
                            if oldState != fileState:
                                self.fileStateChanged.emit(
                                    fileToUpdate, fileState)
                        else:
                            fileItems[fileToUpdate].state = fileState

            if itemType != DiffType.Diff:
                line = line.rstrip(b'\r')
            lineItems.append((itemType, line))
            self._row += 1

        # maybe no diff (added blank file)
        _updateFileState()

        if lineItems:
            self.diffAvailable.emit(lineItems, fileItems)

    def resetRow(self, row):
        self._row = row
        self._isDiffContent = False
        self._firstPatch = True
        self._fileStates.clear()
        self._currentFileA = None
        self._currentFileB = None
        self._isUntrackedDiff = False

    def cancel(self):
        self._isDiffContent = False
        super(DiffFetcher, self).cancel()

    def makeArgs(self, args):
        sha1: str = args[0]
        filePaths: List[str] = args[1]
        gitArgs = args[2]
        self._fetchSha1 = sha1

        git_args = ["-c", "core.quotePath=false"]

        if sha1 == Git.LCC_SHA1:
            git_args.extend(["diff-index", "--cached",
                             Git.headTree(self.cwd)])
        elif sha1 == Git.LUC_SHA1:
            git_args.extend(["diff-files"])
        elif sha1 == None:  # untracked files
            assert len(filePaths) == 1
            git_args.extend(["diff", "-p", "--no-index", "/dev/null"])
            self._isUntrackedDiff = True
        else:
            git_args.extend(["diff-tree", "-r", "--root", sha1])
            self._isUntrackedDiff = False

        if sha1 is not None:
            git_args.extend(["-p", "--textconv", "--submodule",
                             "-C", "--no-commit-id", "-U3"])
            if Git.supportsCC():
                git_args.append("--cc")

        if gitArgs:
            git_args.extend(gitArgs)

        if filePaths:
            git_args.append("--")
            if self._repoDir and self._repoDir != ".":
                for path in filePaths:
                    git_args.append(toSubmodulePath(self._repoDir, path))
            else:
                git_args.extend(filePaths)

        return git_args

    @property
    def repoDir(self):
        return self._repoDir

    @repoDir.setter
    def repoDir(self, repoDir):
        self._repoDir = repoDir
        if repoDir:
            self.repoDirBytes = self.repoDir.replace(
                "\\", "/").encode("utf-8") + b"/"
        else:
            self.repoDirBytes = None

    def makeFilePath(self, file):
        if not self.repoDirBytes:
            return file
        return self.repoDirBytes + file
