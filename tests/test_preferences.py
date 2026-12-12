# -*- coding: utf-8 -*-
from PySide6.QtCore import QEvent, Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QDialog, QDialogButtonBox, QWidget
from shiboken6 import Shiboken

from qgitc.preferences import Preferences
from qgitc.repoupdate import (
    PULL_STRATEGY_MERGE,
    PULL_STRATEGY_REBASE_AUTOSTASH,
)
from tests.base import TestBase


class TestPreferences(TestBase):
    def setUp(self):
        super().setUp()
        self.preferences = Preferences(self.app.settings())

    def testCommitPage(self):
        self.preferences.ui.tabWidget.setCurrentWidget(
            self.preferences.ui.tabCommitMessage)

        QTimer.singleShot(0, self._testCommitPage)
        # avoid dialog not closing
        QTimer.singleShot(10000, self.preferences.reject)

        oldValue = self.preferences.ui.cbIgnoreComment.isChecked()
        ret = self.preferences.exec()
        self.assertEqual(ret, QDialog.Accepted)

        self.assertNotEqual(
            oldValue, self.preferences.ui.cbIgnoreComment.isChecked())
        self.assertEqual(self.preferences.ui.cbIgnoreComment.isChecked(),
                         self.app.settings().ignoreCommentLine())

    def _testCommitPage(self):
        self.assertEqual(self.preferences.ui.cbIgnoreComment.isChecked(),
                         self.app.settings().ignoreCommentLine())
        # not working
        # QTest.mouseClick(self.preferences.ui.cbIgnoreComment, Qt.LeftButton)
        self.preferences.ui.cbIgnoreComment.setChecked(
            not self.preferences.ui.cbIgnoreComment.isChecked())

        QTest.mouseClick(self.preferences.ui.buttonBox.button(
            QDialogButtonBox.Ok), Qt.LeftButton)
    def testPullStrategyIsPersisted(self):
        """The General tab combo selects how "Update Repositories" pulls."""
        self.preferences.ui.tabWidget.setCurrentWidget(
            self.preferences.ui.tabGeneral)
        self.processEvents()

        combo = self.preferences.ui.cbPullStrategy
        self.assertGreater(combo.count(), 1)
        self.assertEqual(combo.currentData(),
                         self.app.settings().pullStrategy())

        index = combo.findData(PULL_STRATEGY_MERGE)
        self.assertNotEqual(index, -1)
        self.assertNotEqual(index, combo.currentIndex())
        combo.setCurrentIndex(index)
        self.preferences.save()

        self.assertEqual(self.app.settings().pullStrategy(),
                         PULL_STRATEGY_MERGE)
        self.app.settings().setPullStrategy(PULL_STRATEGY_REBASE_AUTOSTASH)

    def testPullStrategyUsesGitVocabulary(self):
        """The options read like the git pull options they map to."""
        self.preferences.ui.tabWidget.setCurrentWidget(
            self.preferences.ui.tabGeneral)
        self.processEvents()

        combo = self.preferences.ui.cbPullStrategy
        texts = [combo.itemText(index) for index in range(combo.count())]
        self.assertEqual(texts, ["rebase and autostash", "rebase", "merge",
                                 "fast-forward only"])
        for index in range(combo.count()):
            self.assertTrue(combo.itemData(index, Qt.ToolTipRole))

    def testSortDiffByFileDefaultsOff(self):
        """The checkbox on the General tab defaults to unchecked and
        saving the dialog persists its state."""
        self.assertFalse(self.app.settings().sortDiffByFile())

        # General tab is lazily initialized on first visit
        self.preferences.ui.tabWidget.setCurrentWidget(
            self.preferences.ui.tabGeneral)
        self.processEvents()

        self.assertFalse(self.preferences.ui.cbSortDiffByFile.isChecked())

        self.preferences.ui.cbSortDiffByFile.setChecked(True)
        self.preferences.save()

        self.assertTrue(self.app.settings().sortDiffByFile())
        self.app.settings().setSortDiffByFile(False)

    def testPushAutoStartDefaultsOff(self):
        """The push waits for the Push button unless the General tab option
        "start pushing when the push dialog opens" is enabled."""
        self.assertFalse(self.app.settings().pushAutoStart())

        self.preferences.ui.tabWidget.setCurrentWidget(
            self.preferences.ui.tabGeneral)
        self.processEvents()

        self.assertFalse(self.preferences.ui.cbPushAutoStart.isChecked())

        self.preferences.ui.cbPushAutoStart.setChecked(True)
        self.preferences.save()

        self.assertTrue(self.app.settings().pushAutoStart())
        self.app.settings().setPushAutoStart(False)

    def testExecDestroysDialogInGuiThread(self):
        # exec() leaves the dialog owned by Python even when it has a parent,
        # so anything left to the cyclic collector is destroyed by whichever
        # thread happens to run the collection.
        parent = QWidget()
        preferences = Preferences(self.app.settings(), parent)

        QTimer.singleShot(0, preferences.reject)
        preferences.exec()
        # processEvents() never delivers deferred deletions
        self.app.sendPostedEvents(None, QEvent.DeferredDelete)

        self.assertFalse(Shiboken.isValid(preferences))

    def testBugPatternModelOwnedByWidget(self):
        model = self.preferences.ui.linkEditWidget.tableView.model()

        self.assertIsNotNone(model.parent())
        self.assertFalse(Shiboken.ownedByPython(model))
