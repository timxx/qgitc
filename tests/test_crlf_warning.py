# -*- coding: utf-8 -*-
import unittest
from unittest.mock import patch

from qgitc.common import shouldShowGitError
from tests.base import TestBase

CRLF_WARNING = (b"warning: in the working copy of 'scripts/lib/ledger.py', "
                b"LF will be replaced by CRLF the next time Git touches it\r\n")
CRLF_WARNING_REVERSE = (b"warning: in the working copy of 'a.txt', "
                        b"CRLF will be replaced by LF the next time Git touches it\n")
SAFECRLF_FATAL = b"fatal: LF would be replaced by CRLF in a.py\n"


class TestShouldShowGitError(TestBase):
    def doCreateRepo(self):
        pass

    def testEmptyDataIsSilent(self):
        self.assertFalse(shouldShowGitError(b""))
        self.assertFalse(shouldShowGitError(None))

    def testCrlfWarningIsShownWhenEnabled(self):
        self.app.settings().setShowCrlfWarning(True)
        self.assertTrue(shouldShowGitError(CRLF_WARNING))
        self.assertTrue(shouldShowGitError(CRLF_WARNING_REVERSE))

    def testCrlfWarningIsHiddenWhenDisabled(self):
        self.app.settings().setShowCrlfWarning(False)

        self.assertFalse(shouldShowGitError(CRLF_WARNING))
        self.assertFalse(shouldShowGitError(CRLF_WARNING_REVERSE))
        # a warning repeated for several files is still only noise
        self.assertFalse(shouldShowGitError(CRLF_WARNING * 3))
        self.assertFalse(shouldShowGitError(
            CRLF_WARNING + CRLF_WARNING_REVERSE))

        self.app.settings().setShowCrlfWarning(True)

    def testRealErrorIsShownWhenDisabled(self):
        self.app.settings().setShowCrlfWarning(False)

        self.assertTrue(shouldShowGitError(b"fatal: not a git repository\n"))
        # mixed output keeps the real error visible
        self.assertTrue(shouldShowGitError(CRLF_WARNING + b"fatal: boom\n"))
        # `git add` with core.safecrlf=true is a real failure
        self.assertTrue(shouldShowGitError(SAFECRLF_FATAL))
        # text appended to the warning is not the warning any more
        self.assertTrue(shouldShowGitError(
            CRLF_WARNING.rstrip() + b" (see notes)"))

        self.app.settings().setShowCrlfWarning(True)


class TestCrlfWarningPreference(TestBase):
    def doCreateRepo(self):
        pass

    def testSettingsDefaultEnabled(self):
        self.assertTrue(self.app.settings().showCrlfWarning())

        try:
            self.app.settings().setShowCrlfWarning(False)
            self.assertFalse(self.app.settings().showCrlfWarning())
        finally:
            self.app.settings().setShowCrlfWarning(True)

    def testPreferencesCheckbox(self):
        from qgitc.preferences import Preferences

        self.assertTrue(self.app.settings().showCrlfWarning())

        preferences = Preferences(self.app.settings())
        preferences.ui.tabWidget.setCurrentWidget(preferences.ui.tabGeneral)
        self.processEvents()

        self.assertTrue(preferences.ui.cbShowCrlfWarning.isChecked())

        preferences.ui.cbShowCrlfWarning.setChecked(False)
        preferences.save()

        self.assertFalse(self.app.settings().showCrlfWarning())
        self.app.settings().setShowCrlfWarning(True)


class TestDiffViewCrlfWarningPopup(TestBase):
    """The real dialog site: an untracked file is shown through
    `git diff --no-index`, whose exit code is 1 and whose stderr carries the
    CRLF warning."""

    def doCreateRepo(self):
        pass

    def setUp(self):
        super().setUp()
        from qgitc.diffview import DiffView

        self.view = DiffView()

    def tearDown(self):
        self.view.deleteLater()
        super().tearDown()

    def _finishWithError(self, errorData):
        self.view.fetcher._errorData = errorData
        with patch("qgitc.diffview.QMessageBox.critical") as critical, \
                patch.object(self.view, "_flushSortedFile"):
            self.view._commitList.clear()
            self.view._DiffView__onFetchFinished(1)
        return critical

    def testWarningIsShownByDefault(self):
        critical = self._finishWithError(CRLF_WARNING)

        self.assertTrue(critical.called)
        self.assertIn("will be replaced by CRLF", critical.call_args[0][2])

    def testWarningIsHiddenWhenDisabled(self):
        try:
            self.app.settings().setShowCrlfWarning(False)
            critical = self._finishWithError(CRLF_WARNING)
        finally:
            self.app.settings().setShowCrlfWarning(True)

        self.assertFalse(critical.called)

    def testRealErrorIsStillShownWhenDisabled(self):
        try:
            self.app.settings().setShowCrlfWarning(False)
            critical = self._finishWithError(SAFECRLF_FATAL)
        finally:
            self.app.settings().setShowCrlfWarning(True)

        self.assertTrue(critical.called)
        self.assertIn("fatal:", critical.call_args[0][2])


if __name__ == '__main__':
    unittest.main()
