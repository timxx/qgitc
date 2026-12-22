# -*- coding: utf-8 -*-

import re

diff_re = re.compile(b"^diff --(git a/(.*) b/(.*)|cc (.*))")
diff_begin_re = re.compile(r"^@{2,}( (\+|\-)[0-9]+(,[0-9]+)?)+ @{2,}")
diff_begin_bre = re.compile(rb"^@{2,}( (\+|\-)[0-9]+(,[0-9]+)?)+ @{2,}")

submodule_re = re.compile(
    rb"^Submodule (.*) ([0-9a-f]{7,})\.{2,3}([0-9a-f]{7,}).*$")

diff_encoding = "utf-8"


class DiffType:
    File = 0
    FileInfo = 1
    Diff = 2


class FileState:
    Normal = 0
    Added = 1
    Modified = 2
    Deleted = 3
    Renamed = 4
    RenamedModified = 5
    Untracked = 6


class FileInfo:

    def __init__(self, row: int):
        self.row = row
        self.state = FileState.Normal


def isDirectoryPath(path: str) -> bool:
    """Return True for a path git reported as a directory.

    `git status` collapses a directory holding another git repository into
    a single entry spelled with a trailing '/', and a trailing slash is
    kept all the way to the file list, so no filesystem call is needed.
    `git diff --no-index /dev/null <dir>` fails on such an entry with
    "Could not access '<dir>/null'".
    """
    return path.endswith("/")


def makeUntrackedDirectoryItems(path: str, row: int):
    """Build the stand-in diff section shown for an untracked directory.

    git has no patch to produce for a directory, and expanding a
    not-yet-initialized submodule into its files would be wrong, so the
    section carries the path alone: any extra line would read either as the
    contents of the file or as a patch header git never produced.
    """
    info = FileInfo(row)
    info.state = FileState.Untracked

    return [(DiffType.File, path.encode("utf-8"))], {path: info}
