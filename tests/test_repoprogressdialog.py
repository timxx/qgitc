# -*- coding: utf-8 -*-

from PySide6.QtCore import Qt

from qgitc.repoprogressdialog import RepoProgressDialog
from tests.base import TestBase


class _FakeUnit:

    def __init__(self, relativePath: str):
        self.relativePath = relativePath
        self.absolutePath = "/repo/" + relativePath
        self.displayName = relativePath


class _TestProgressDialog(RepoProgressDialog):
    """A dialog whose units are set by the test instead of discovered."""

    _successStatuses = ("success",)

    def _resolveRepoPaths(self):
        # the test provides the units, nothing has to be discovered
        pass

    def _buildUnits(self, repoPaths):
        return []

    def _runUnitAction(self, unit, isCancelled, onOutput):
        return "success", ""

    def _statusText(self, status: str) -> str:
        return status

    def _nothingText(self) -> str:
        return "nothing"

    def _startText(self, total: int) -> str:
        return "starting"

    def _progressText(self, doneCount: int, total: int) -> str:
        return "progress"

    def _finishedText(self, done: int, failed: int) -> str:
        return "finished"

    def _abortedText(self, done: int, failed: int) -> str:
        return "aborted"

    def _finishedAllText(self, done: int) -> str:
        return "finished all"

    def _abortButtonText(self) -> str:
        return "Abort"

    def _abortingText(self) -> str:
        return "Aborting..."

    def _scanningText(self) -> str:
        return "Scanning..."

    def setUnits(self, units):
        self._units = list(units)
        self._indexOf = {unit.relativePath: index
                         for index, unit in enumerate(self._units)}
        self._populateUnits()


class TestRepoProgressDialogLog(TestBase):

    TEST_TIMEOUT_SECONDS = 30

    def doCreateRepo(self):
        pass

    def setUp(self):
        super().setUp()
        self.dialog = _TestProgressDialog()
        self.dialog.setUnits([_FakeUnit("alpha"), _FakeUnit("beta")])
        self.dialog.show()

    def tearDown(self):
        self.dialog._finished = True
        self.dialog.close()
        super().tearDown()

    def _appendAlphaLines(self, count: int):
        for index in range(count):
            self.dialog._onUnitOutput(0, "alpha line %d" % index)

    def _foregroundOfBlock(self, textPrefix: str):
        document = self.dialog._logView.document()
        block = document.begin()
        while block.isValid():
            if block.text().startswith(textPrefix):
                iterator = block.begin()
                if iterator.atEnd():
                    return None
                return iterator.fragment().charFormat().foreground()
            block = block.next()
        self.fail("no log block for %r" % textPrefix)

    def _locatedBackgroundOfBlock(self, textPrefix: str):
        selections = self.dialog._logView.extraSelections()
        self.assertEqual(len(selections), 1)
        block = selections[0].cursor.block()
        self.assertTrue(block.text().startswith(textPrefix), block.text())
        return selections[0].format.background().color()

    def testClickingAUnitScrollsToItsFirstOutput(self):
        self._appendAlphaLines(40)
        self.dialog._onUnitOutput(1, "beta line 0")
        self.processEvents()

        scrollBar = self.dialog._logView.verticalScrollBar()
        self.assertGreater(scrollBar.maximum(), 0)

        self.dialog._unitList.setCurrentRow(0)
        self.processEvents()

        self.assertEqual(
            self.dialog._logView.textCursor().block().text(),
            "[alpha] alpha line 0")
        self.assertLess(scrollBar.value(), scrollBar.maximum())

    def testClickingAUnitFindsItsFirstChunkAfterInterleaving(self):
        self.dialog._onUnitOutput(0, "alpha first")
        self.dialog._onUnitOutput(1, "beta first")
        self._appendAlphaLines(10)

        self.dialog._unitList.setCurrentRow(0)
        self.processEvents()

        self.assertEqual(
            self.dialog._logView.textCursor().block().text(),
            "[alpha] alpha first")

    def testClickingAUnitBringsItsOutputToTheTop(self):
        self._appendAlphaLines(20)
        self.dialog._onUnitOutput(1, "beta line 0")
        self._appendAlphaLines(20)
        self.processEvents()

        scrollBar = self.dialog._logView.verticalScrollBar()
        self.assertGreater(scrollBar.maximum(), 0)
        scrollBar.setValue(scrollBar.maximum())
        self.processEvents()

        self.dialog._unitList.setCurrentRow(1)
        self.processEvents()

        # beta's line is somewhere in the middle of the log, so locating it
        # must move the view instead of leaving it at the tail; the line also
        # gets a background so the eye can find it when the view cannot scroll
        cursor = self.dialog._logView.textCursor()
        self.assertEqual(cursor.block().text(), "[beta] beta line 0")
        expectedFirst = min(cursor.block().blockNumber(), scrollBar.maximum())
        self.assertEqual(scrollBar.value(), expectedFirst)
        self.assertEqual(
            self.dialog._logView.firstVisibleBlock().blockNumber(),
            expectedFirst)
        self.assertEqual(self._locatedBackgroundOfBlock("[beta] beta line 0"),
                         self.app.colorSchema().HighlightLineBg)

    def testClickingTheCurrentUnitAgainLocatesItAgain(self):
        self._appendAlphaLines(20)
        self.dialog._onUnitOutput(1, "beta line 0")
        self._appendAlphaLines(20)
        self.dialog._unitList.setCurrentRow(1)
        self.processEvents()

        # the user scrolls away without selecting another repository
        scrollBar = self.dialog._logView.verticalScrollBar()
        scrollBar.setValue(scrollBar.maximum())
        self.processEvents()

        item = self.dialog._unitList.item(1)
        self.dialog._unitList.itemClicked.emit(item)
        self.processEvents()

        cursor = self.dialog._logView.textCursor()
        self.assertEqual(cursor.block().text(), "[beta] beta line 0")
        self.assertEqual(scrollBar.value(),
                         min(cursor.block().blockNumber(), scrollBar.maximum()))
        self.assertEqual(self._locatedBackgroundOfBlock("[beta] beta line 0"),
                         self.app.colorSchema().HighlightLineBg)

    def testClickingAUnitWithoutOutputKeepsTheView(self):
        self._appendAlphaLines(20)
        self.processEvents()
        currentBlock = self.dialog._logView.textCursor().block()

        self.dialog._unitList.setCurrentRow(1)
        self.processEvents()

        self.assertEqual(self.dialog._logView.textCursor().block(),
                         currentBlock)
        self.assertEqual(self.dialog._logView.extraSelections(), [])

    def testFailedUnitOutputTurnsRed(self):
        self.dialog._onUnitOutput(0, "alpha one\nalpha two")
        self.dialog._onUnitOutput(1, "beta one")
        self.dialog._onUnitStatusChanged(0, "failed", "boom")

        red = self.app.colorSchema().ConflictFg
        for prefix in ("[alpha] alpha one", "[alpha] alpha two"):
            brush = self._foregroundOfBlock(prefix)
            self.assertIsNotNone(brush)
            self.assertEqual(brush.style(), Qt.SolidPattern, prefix)
            self.assertEqual(brush.color(), red, prefix)

    def testFailureWithoutOutputAppendsRedSummary(self):
        self.dialog._onUnitOutput(1, "beta one")
        self.dialog._onUnitStatusChanged(0, "failed", "boom")

        brush = self._foregroundOfBlock("[alpha] boom")
        self.assertEqual(brush.style(), Qt.SolidPattern)
        self.assertEqual(brush.color(), self.app.colorSchema().ConflictFg)

        # the summary is the only output of that repository, so clicking it
        # must locate the line too
        self.dialog._unitList.setCurrentRow(0)
        self.processEvents()
        self.assertEqual(self.dialog._logView.textCursor().block().text(),
                         "[alpha] boom")
        # locating a failure must not hide its error color behind a marker
        self.assertEqual(self._foregroundOfBlock("[alpha] boom").color(),
                         self.app.colorSchema().ConflictFg)
        self.assertEqual(self._locatedBackgroundOfBlock("[alpha] boom"),
                         self.app.colorSchema().HighlightLineBg)

    def testFailureColorDoesNotLeakToLaterOutput(self):
        self.dialog._onUnitOutput(0, "alpha one")
        self.dialog._onUnitStatusChanged(0, "failed", "boom")
        # locating the failed unit leaves the cursor inside its red output
        self.dialog._unitList.setCurrentRow(0)
        self.processEvents()

        self.dialog._onUnitOutput(1, "beta one")
        self.dialog._onUnitStatusChanged(1, "success", "")

        self.assertEqual(self._foregroundOfBlock("[beta] beta one").style(),
                         Qt.NoBrush)
        self.assertEqual(
            self._foregroundOfBlock("[alpha] alpha one").color(),
            self.app.colorSchema().ConflictFg)

    def testSuccessfulUnitOutputStaysDefault(self):
        self.dialog._onUnitOutput(0, "alpha one")
        self.dialog._onUnitStatusChanged(0, "success", "")

        brush = self._foregroundOfBlock("[alpha] alpha one")
        self.assertEqual(brush.style(), Qt.NoBrush)

    def testNestedRepositoryIsListedByItsDirectoryName(self):
        from qgitc.repoupdate import UpdateUnit

        self.dialog.setUnits(
            [UpdateUnit("group/child", "/tmp/root/group/child")])
        self.assertEqual(self.dialog._unitList.item(0).text(),
                         "child: pending")
