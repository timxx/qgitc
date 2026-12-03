# -*- coding: utf-8 -*-

import ast
import pathlib
import unittest

# QProcess::start() does not release the Python GIL on PySide6 while it waits
# for one of Qt's shared connection mutexes, so a thread that holds that mutex
# and then needs the GIL deadlocks against it.  qgitc runs every git command
# through qgitc.subprocessrunner instead; QProcess.startDetached() is still
# fine because it never waits for the child.
_ALLOWED_ATTRIBUTES = {"startDetached"}


class _QProcessVisitor(ast.NodeVisitor):

    def __init__(self):
        self.offenders = []

    def visit_Call(self, node):
        func = node.func
        if isinstance(func, ast.Name) and func.id == "QProcess":
            self.offenders.append(node.lineno)
        elif isinstance(func, ast.Attribute) and \
                isinstance(func.value, ast.Name) and \
                func.value.id == "QProcess" and \
                func.attr not in _ALLOWED_ATTRIBUTES:
            self.offenders.append(node.lineno)
        else:
            self.generic_visit(node)


class TestNoQProcess(unittest.TestCase):

    def testSourcesNeverConstructAProcess(self):
        root = pathlib.Path(__file__).resolve().parent.parent / "qgitc"
        offenders = []
        for path in sorted(root.rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"),
                             filename=str(path))
            visitor = _QProcessVisitor()
            visitor.visit(tree)
            rel = path.relative_to(root).as_posix()
            offenders.extend(f"{rel}:{lineno}" for lineno in visitor.offenders)

        self.assertEqual([], offenders)
