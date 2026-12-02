# -*- coding: utf-8 -*-

import pathlib
import re
import unittest

# QProcess::start() does not release the Python GIL on PySide6 while it waits
# for one of Qt's shared connection mutexes, so a thread that holds that mutex
# and then needs the GIL deadlocks against it.  qgitc runs every git command
# through qgitc.subprocessrunner instead; QProcess.startDetached() is still
# fine because it never waits for the child.
_QPROCESS_CONSTRUCTION = re.compile(r"\bQProcess\s*\(")


class TestNoQProcess(unittest.TestCase):

    def testSourcesNeverConstructAProcess(self):
        root = pathlib.Path(__file__).resolve().parent.parent / "qgitc"
        offenders = []
        for path in sorted(root.rglob("*.py")):
            text = path.read_text(encoding="utf-8", errors="replace")
            for lineno, line in enumerate(text.splitlines(), 1):
                if line.lstrip().startswith("#"):
                    continue
                if _QPROCESS_CONSTRUCTION.search(line):
                    rel = path.relative_to(root).as_posix()
                    offenders.append(f"{rel}:{lineno}: {line.strip()}")

        self.assertEqual([], offenders)
