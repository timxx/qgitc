# -*- coding: utf-8 -*-

import os
import shutil

from PySide6.QtCore import QEvent, QPoint, QPointF, QSize, QSizeF, Qt
from PySide6.QtGui import QColor, QImage, QKeyEvent, QMouseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QToolTip

from qgitc.common import Commit
from qgitc.difffetcher import DiffFetcher
from qgitc.diffutils import DiffType
from qgitc.diffview import DiffView
from qgitc.gitutils import Git
from qgitc.imagediff import (
    ImageDiffController,
    ImageDiffLine,
    ImagePair,
    ImagePreviewDialog,
    ImageRequest,
    createDifferenceOverlay,
    isImagePath,
    loadImagePair,
)
from qgitc.patchviewer import PatchViewer
from tests.base import TestBase


def _makeImage(path, color):
    image = QImage(8, 8, QImage.Format_ARGB32)
    image.fill(color)
    assert image.save(path)


class ImageDiffTest(TestBase):

    def doCreateRepo(self):
        super().doCreateRepo()

    def _commitImage(self, name, color, message):
        path = os.path.join(self.gitDir.name, name)
        _makeImage(path, color)
        Git.addFiles(repoDir=self.gitDir.name, files=[name])
        Git.commit(message, repoDir=self.gitDir.name)
        return Git.checkOutput(["rev-parse", "HEAD"],
                               repoDir=self.gitDir.name).decode().strip()

    def _request(self, sha1, name="image.png", added=False, deleted=False):
        return ImageRequest(
            sha1=sha1,
            cwd=self.gitDir.name,
            revPath=name,
            localPath=os.path.join(self.gitDir.name, name),
            isAdded=added,
            isDeleted=deleted)

    def _showImageSection(self, viewer, fetcher, name, added=True):
        fetcher.fileStarted.emit(
            name, None if added else Git.LUC_SHA1, self.gitDir.name, ".")
        if added:
            header = b"new file mode 100644"
            footer = "Binary files /dev/null and b/%s differ" % name
        else:
            header = b"index 0000000..1111111 100644"
            footer = "Binary files a/%s and b/%s differ" % (name, name)
        viewer.beginReading()
        viewer.appendLines([
            (DiffType.File, name.encode()),
            (DiffType.FileInfo, header),
            (DiffType.FileInfo, footer.encode()),
            (DiffType.Diff, b""),
        ])
        viewer.endReading()
        viewer.show()
        self.processEvents()

    def _previewDialogs(self, viewer):
        return [dialog for dialog in
                viewer.window().findChildren(ImagePreviewDialog)
                if dialog.isVisible()]

    def _doubleClickPane(self, viewer, line, index=0):
        point = line._previewLayout().panes[index].imageRect.center()
        pos = QPoint(int(viewer._gutterWidth + point.x()),
                     int(viewer.lineTop(line.lineNo()) -
                         viewer.verticalScrollBar().value() + point.y()))
        globalPos = viewer.viewport().mapToGlobal(pos)
        event = QMouseEvent(
            QEvent.Type.MouseButtonDblClick, QPointF(pos), QPointF(pos),
            QPointF(globalPos),
            Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier)
        QApplication.sendEvent(viewer.viewport(), event)
        self.processEvents()

    def _panePoint(self, viewer, line, index):
        point = line._previewLayout().panes[index].imageRect.center()
        return QPoint(int(viewer._gutterWidth + point.x()),
                      int(viewer.lineTop(line.lineNo()) -
                          viewer.verticalScrollBar().value() + point.y()))

    def _showHoverImageViewer(self):
        viewer = PatchViewer()
        viewer.resize(600, 400)
        viewer.appendLines([
            (DiffType.File, b"image.png"),
            (DiffType.FileInfo,
             b"Binary files a/image.png and b/image.png differ"),
        ])
        viewer.endReading()

        line = ImageDiffLine(viewer, "image.png",
                             viewer.textLineAt(1).text())
        viewer.replaceTextLine(1, line)
        old = QImage(20, 10, QImage.Format_ARGB32)
        old.fill(QColor(255, 0, 0))
        new = QImage(40, 30, QImage.Format_ARGB32)
        new.fill(QColor(0, 0, 255))
        line.setResult(ImagePair(oldImage=old, newImage=new,
                                 oldSize=old.size(), newSize=new.size()))
        viewer.show()
        self.processEvents()
        return viewer, line

    def _dragPreview(self, dialog, start: QPoint, end: QPoint):
        label = dialog._label
        globalStart = label.mapToGlobal(start)
        globalEnd = globalStart + (end - start)
        events = [
            (QEvent.Type.MouseButtonPress, start, globalStart,
             Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton),
            (QEvent.Type.MouseMove, end, globalEnd,
             Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton),
            (QEvent.Type.MouseButtonRelease, end, globalEnd,
             Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton),
        ]
        for eventType, local, globalPos, button, buttons in events:
            event = QMouseEvent(
                eventType, QPointF(local), QPointF(local),
                QPointF(globalPos), button, buttons,
                Qt.KeyboardModifier.NoModifier)
            QApplication.sendEvent(label, event)
        self.processEvents()

    def test_is_image_path(self):
        self.assertTrue(isImagePath("docs/a.png"))
        self.assertTrue(isImagePath("docs/a.PNG"))
        self.assertTrue(isImagePath("docs/a.jpeg"))
        self.assertTrue(isImagePath("docs/a.webp"))
        self.assertFalse(isImagePath("docs/a.py"))
        self.assertFalse(isImagePath("docs/a.png.txt"))
        self.assertFalse(isImagePath("docs/png"))

    def test_difference_overlay_marks_changed_pixels(self):
        old = QImage(4, 2, QImage.Format_ARGB32)
        old.fill(QColor(0, 0, 0))
        new = QImage(4, 2, QImage.Format_ARGB32)
        new.fill(QColor(0, 0, 0))
        new.setPixelColor(2, 1, QColor(255, 255, 255))

        overlay = createDifferenceOverlay(old, new)

        self.assertIsNotNone(overlay)
        self.assertEqual(overlay.size(), old.size())
        self.assertEqual(overlay.pixelColor(0, 0).alpha(), 0)
        self.assertGreater(overlay.pixelColor(2, 1).alpha(), 200)

    def test_difference_overlay_rejects_size_mismatch(self):
        old = QImage(4, 2, QImage.Format_ARGB32)
        old.fill(QColor(0, 0, 0))
        new = QImage(5, 2, QImage.Format_ARGB32)
        new.fill(QColor(0, 0, 0))

        self.assertIsNone(createDifferenceOverlay(old, new))

    def test_difference_overlay_accepts_float_size(self):
        old = QImage(4, 2, QImage.Format_ARGB32)
        old.fill(QColor(255, 0, 0))
        new = QImage(4, 2, QImage.Format_ARGB32)
        new.fill(QColor(0, 0, 255))

        overlay = createDifferenceOverlay(old, new, QSizeF(100, 80))

        self.assertIsNotNone(overlay)
        self.assertEqual(QSize(100, 80), overlay.size())

    def test_load_image_pair_from_commit(self):
        first = self._commitImage("image.png", QColor(255, 0, 255), "add image")
        second = self._commitImage("image.png", QColor(0, 0, 255),
                                   "update image")

        pair = loadImagePair(self._request(second))

        self.assertEqual(pair.error, "")
        self.assertIsNotNone(pair.oldImage)
        self.assertIsNotNone(pair.newImage)
        self.assertEqual(pair.oldSize, pair.newSize)
        self.assertEqual(pair.oldImage.pixelColor(0, 0), QColor(255, 0, 255))
        self.assertEqual(pair.newImage.pixelColor(0, 0), QColor(0, 0, 255))
        self.assertNotEqual(first, second)

    def test_load_image_pair_from_revision_range(self):
        base = self._commitImage("image.png", QColor(0, 255, 0), "add image")
        tip = self._commitImage("image.png", QColor(0, 0, 255),
                                "update image")

        pair = loadImagePair(self._request(f"{base}..{tip}"))

        self.assertEqual(pair.error, "")
        self.assertIsNotNone(pair.oldImage)
        self.assertIsNotNone(pair.newImage)
        self.assertEqual(pair.oldImage.pixelColor(0, 0), QColor(0, 255, 0))
        self.assertEqual(pair.newImage.pixelColor(0, 0), QColor(0, 0, 255))

    def test_load_image_pair_for_untracked_file(self):
        path = os.path.join(self.gitDir.name, "untracked.png")
        _makeImage(path, QColor(0, 255, 0))

        pair = loadImagePair(self._request(None, "untracked.png"))

        self.assertIsNone(pair.oldImage)
        self.assertIsNotNone(pair.newImage)

    def test_load_image_pair_for_added_file(self):
        sha1 = self._commitImage("added.png", QColor(1, 2, 3), "add image")

        pair = loadImagePair(self._request(sha1, "added.png", added=True))

        self.assertIsNone(pair.oldImage)
        self.assertIsNotNone(pair.newImage)

    def test_load_image_pair_for_unstaged_change(self):
        self._commitImage("image.png", QColor(255, 0, 0), "add image")
        _makeImage(os.path.join(self.gitDir.name, "image.png"),
                   QColor(0, 0, 255))

        pair = loadImagePair(self._request(Git.LUC_SHA1))

        self.assertEqual(pair.error, "")
        self.assertEqual(pair.oldImage.pixelColor(0, 0), QColor(255, 0, 0))
        self.assertEqual(pair.newImage.pixelColor(0, 0), QColor(0, 0, 255))

    def test_load_image_pair_for_staged_change(self):
        self._commitImage("image.png", QColor(255, 0, 0), "add image")
        _makeImage(os.path.join(self.gitDir.name, "image.png"),
                   QColor(0, 0, 255))
        Git.addFiles(repoDir=self.gitDir.name, files=["image.png"])

        pair = loadImagePair(self._request(Git.LCC_SHA1))

        self.assertEqual(pair.error, "")
        self.assertEqual(pair.oldImage.pixelColor(0, 0), QColor(255, 0, 0))
        self.assertEqual(pair.newImage.pixelColor(0, 0), QColor(0, 0, 255))

    def _trackImagesWithLfs(self):
        if not shutil.which("git-lfs"):
            self.skipTest("git-lfs is not installed")
        Git.run(["lfs", "install", "--local"],
                repoDir=self.gitDir.name).communicate()
        process = Git.run(["lfs", "track", "*.png"],
                          repoDir=self.gitDir.name)
        process.communicate()
        self.assertEqual(0, process.returncode)

    def test_load_image_pair_for_staged_lfs_tracked_change(self):
        self._commitImage("image.png", QColor(255, 0, 0), "add image")
        self._trackImagesWithLfs()
        error = Git.addFiles(repoDir=self.gitDir.name,
                             files=[".gitattributes", "image.png"])
        self.assertIsNone(error)
        pointer = Git.checkOutput(["cat-file", "-p", ":image.png"],
                                  repoDir=self.gitDir.name)
        self.assertTrue(
            pointer.startswith(b"version https://git-lfs.github.com/spec/v1"))

        pair = loadImagePair(self._request(Git.LCC_SHA1))

        self.assertEqual(pair.error, "")
        self.assertIsNotNone(pair.oldImage)
        self.assertIsNotNone(pair.newImage)
        self.assertEqual(pair.oldImage.pixelColor(0, 0), QColor(255, 0, 0))
        self.assertEqual(pair.newImage.pixelColor(0, 0), QColor(255, 0, 0))

    def test_load_image_pair_for_committed_lfs_change(self):
        self._commitImage("image.png", QColor(255, 0, 0), "add image")
        self._trackImagesWithLfs()
        error = Git.addFiles(repoDir=self.gitDir.name,
                             files=[".gitattributes", "image.png"])
        self.assertIsNone(error)
        Git.commit("track images with lfs", repoDir=self.gitDir.name)
        sha1 = self._commitImage("image.png", QColor(0, 0, 255),
                                 "update lfs image")

        pair = loadImagePair(self._request(sha1))

        self.assertEqual(pair.error, "")
        self.assertIsNotNone(pair.oldImage)
        self.assertIsNotNone(pair.newImage)
        self.assertEqual(pair.oldImage.pixelColor(0, 0), QColor(255, 0, 0))
        self.assertEqual(pair.newImage.pixelColor(0, 0), QColor(0, 0, 255))

    def test_load_image_pair_reports_missing_image(self):
        sha1 = self._commitImage("image.png", QColor(1, 2, 3), "add image")

        pair = loadImagePair(self._request(sha1, "missing.png"))

        self.assertIsNone(pair.oldImage)
        self.assertIsNone(pair.newImage)
        self.assertEqual(pair.error, "missing")

    def test_image_line_replaces_line_and_reserves_height(self):
        viewer = PatchViewer()
        viewer.resize(600, 400)
        viewer.appendLines([
            (DiffType.File, b"image.png"),
            (DiffType.FileInfo,
             b"Binary files a/image.png and b/image.png differ"),
        ])
        viewer.endReading()

        line = viewer.textLineAt(1)
        imageLine = ImageDiffLine(viewer, "image.png", line.text())
        self.assertTrue(viewer.replaceTextLine(1, imageLine))
        baseHeight = viewer.lineHeight
        self.assertGreaterEqual(viewer.lineHeightOf(1), baseHeight)

        old = QImage(100, 50, QImage.Format_ARGB32)
        old.fill(QColor(255, 0, 0))
        new = QImage(100, 50, QImage.Format_ARGB32)
        new.fill(QColor(0, 0, 255))
        imageLine.setResult(ImagePair(oldImage=old, newImage=new,
                                      oldSize=old.size(),
                                      newSize=new.size()))

        self.assertGreater(viewer.lineHeightOf(1), baseHeight)
        self.assertLessEqual(imageLine.drawnHeight(), 400)

    def test_added_file_has_no_caption(self):
        viewer = PatchViewer()
        line = ImageDiffLine(viewer, "added.png",
                             "Binary files /dev/null and b/added.png differ",
                             added=True)
        image = QImage(40, 30, QImage.Format_ARGB32)
        image.fill(QColor(1, 2, 3))
        line.setResult(ImagePair(newImage=image, newSize=image.size()))

        caption = line._caption(0, 1)
        self.assertNotIn("Added", caption)
        self.assertNotIn("新增", caption)
        self.assertNotIn("×", caption)
        self.assertEqual("", caption)

    def test_deleted_file_has_no_caption(self):
        viewer = PatchViewer()
        line = ImageDiffLine(viewer, "gone.png",
                             "Binary files a/gone.png and /dev/null differ",
                             deleted=True)
        image = QImage(20, 10, QImage.Format_ARGB32)
        image.fill(QColor(1, 2, 3))
        line.setResult(ImagePair(oldImage=image, oldSize=image.size()))

        caption = line._caption(0, 1)
        self.assertNotIn("Deleted", caption)
        self.assertNotIn("已删除", caption)
        self.assertNotIn("×", caption)
        self.assertEqual("", caption)

    def test_caption_is_empty_and_hover_names_the_sides(self):
        viewer = PatchViewer()
        viewer.resize(600, 400)
        line = ImageDiffLine(viewer, "image.png", "Binary files differ")
        image = QImage(40, 30, QImage.Format_ARGB32)
        image.fill(QColor(1, 2, 3))
        line.setResult(ImagePair(oldImage=image, newImage=image,
                                 oldSize=image.size(),
                                 newSize=image.size()))

        # nothing is painted above the panes; the side names are hover-only
        self.assertEqual("", line._caption(0, 2))
        self.assertEqual("", line._caption(1, 2))
        layout = line._previewLayout()
        self.assertEqual(0, layout.panes[0].captionRect.height())

        oldInfo = line.hoverInfo(layout.panes[0].imageRect.center())
        newInfo = line.hoverInfo(layout.panes[1].imageRect.center())
        self.assertTrue(oldInfo[0].startswith(ImageDiffLine.tr("Old") + ": "))
        self.assertTrue(newInfo[0].startswith(ImageDiffLine.tr("New") + ": "))
        self.assertNotIn("×", line._caption(0, 2))
        self.assertNotIn("Ctrl+D", line._caption(1, 2))

    def test_size_mismatch_is_the_only_painted_caption(self):
        viewer = PatchViewer()
        viewer.resize(600, 400)
        line = ImageDiffLine(viewer, "image.png", "Binary files differ")
        old = QImage(20, 10, QImage.Format_ARGB32)
        old.fill(QColor(255, 0, 0))
        new = QImage(40, 30, QImage.Format_ARGB32)
        new.fill(QColor(0, 0, 255))
        line.setResult(ImagePair(oldImage=old, newImage=new,
                                 oldSize=old.size(), newSize=new.size()))

        self.assertEqual("", line._caption(0, 2))
        self.assertEqual(ImageDiffLine.tr("sizes differ"), line._caption(1, 2))
        layout = line._previewLayout()
        self.assertGreater(layout.panes[0].captionRect.height(), 0)

    def test_hover_reports_pane_size_and_arrow_cursor(self):
        viewer = PatchViewer()
        viewer.resize(600, 400)
        line = ImageDiffLine(viewer, "image.png", "Binary files differ")
        old = QImage(20, 10, QImage.Format_ARGB32)
        old.fill(QColor(255, 0, 0))
        new = QImage(40, 30, QImage.Format_ARGB32)
        new.fill(QColor(0, 0, 255))
        line.setResult(ImagePair(oldImage=old, newImage=new,
                                 oldSize=old.size(), newSize=new.size()))

        layout = line._previewLayout()
        oldInfo = line.hoverInfo(layout.panes[0].imageRect.center())
        self.assertIsNotNone(oldInfo)
        self.assertIn("20×10", oldInfo[0])
        self.assertNotIn("\n", oldInfo[0])
        self.assertEqual(Qt.CursorShape.ArrowCursor, oldInfo[1])

        newInfo = line.hoverInfo(layout.panes[1].imageRect.center())
        self.assertIsNotNone(newInfo)
        self.assertIn("40×30", newInfo[0])
        self.assertEqual(Qt.CursorShape.ArrowCursor, newInfo[1])

        self.assertIsNone(line.hoverInfo(QPointF(-1, -1)))

    def test_double_click_opens_full_resolution_preview(self):
        viewer = PatchViewer()
        viewer.resize(600, 400)
        fetcher = DiffFetcher()
        ImageDiffController(viewer, fetcher, viewer)
        fullSize = QSize(2600, 1800)
        image = QImage(fullSize, QImage.Format_ARGB32)
        image.fill(QColor(20, 40, 60))
        self.assertTrue(
            image.save(os.path.join(self.gitDir.name, "large.png")))
        self._showImageSection(viewer, fetcher, "large.png", added=True)

        line = next(tl for tl in viewer._textLines.values()
                    if isinstance(tl, ImageDiffLine))
        self.wait(10000, lambda: line._loading)
        self.assertFalse(line._loading)
        self.assertLess(line._newImage.width(), fullSize.width())

        self._doubleClickPane(viewer, line)
        self.wait(10000, lambda: not self._previewDialogs(viewer))

        dialogs = self._previewDialogs(viewer)
        self.assertEqual(1, len(dialogs))
        dialog = dialogs[0]
        self.assertTrue(dialog.isWindow())
        self.assertEqual(fullSize, dialog.image().size())
        self.assertEqual(QColor(20, 40, 60),
                         dialog.image().pixelColor(100, 100))
        self.assertIn("large.png", dialog.windowTitle())
        self.assertIn("2600×1800", dialog.windowTitle())
        dialog.close()
        self.processEvents()
        self.assertEqual([], self._previewDialogs(viewer))

    def test_double_click_previews_the_clicked_side(self):
        self._commitImage("image.png", QColor(255, 0, 0), "add image")
        _makeImage(os.path.join(self.gitDir.name, "image.png"),
                   QColor(0, 0, 255))
        viewer = PatchViewer()
        viewer.resize(600, 400)
        fetcher = DiffFetcher()
        ImageDiffController(viewer, fetcher, viewer)
        self._showImageSection(viewer, fetcher, "image.png", added=False)

        line = next(tl for tl in viewer._textLines.values()
                    if isinstance(tl, ImageDiffLine))
        self.wait(10000, lambda: line._loading)
        self.assertIsNotNone(line._oldImage)
        self.assertIsNotNone(line._newImage)

        self._doubleClickPane(viewer, line, 0)
        self.wait(10000, lambda: not self._previewDialogs(viewer))
        oldDialog = self._previewDialogs(viewer)[0]
        self.assertEqual(QColor(255, 0, 0),
                         oldDialog.image().pixelColor(0, 0))
        oldDialog.close()
        self.processEvents()
        self.assertEqual([], self._previewDialogs(viewer))

        self._doubleClickPane(viewer, line, 1)
        self.wait(10000, lambda: not self._previewDialogs(viewer))
        newDialog = self._previewDialogs(viewer)[0]
        self.assertIsNot(oldDialog, newDialog)
        self.assertEqual(QColor(0, 0, 255),
                         newDialog.image().pixelColor(0, 0))
        newDialog.close()

    def test_ctrl_d_toggles_image_diff(self):
        viewer = PatchViewer()
        triggered = []
        viewer.imageDiffToggleRequested.connect(
            lambda: triggered.append(True))
        line = ImageDiffLine(viewer, "image.png", "Binary files differ")
        viewer.registerImageLine(line)

        override = QKeyEvent(QEvent.Type.ShortcutOverride, Qt.Key.Key_D,
                             Qt.KeyboardModifier.ControlModifier)
        self.assertTrue(viewer.event(override))
        key = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_D,
                        Qt.KeyboardModifier.ControlModifier)
        viewer.keyPressEvent(key)

        self.assertEqual(1, len(triggered))

    def test_viewer_hover_shows_size_and_arrow_cursor(self):
        viewer = PatchViewer()
        viewer.resize(600, 400)
        viewer.appendLines([
            (DiffType.File, b"image.png"),
            (DiffType.FileInfo,
             b"Binary files a/image.png and b/image.png differ"),
        ])
        viewer.endReading()

        line = ImageDiffLine(viewer, "image.png",
                             viewer.textLineAt(1).text())
        viewer.replaceTextLine(1, line)
        old = QImage(20, 10, QImage.Format_ARGB32)
        old.fill(QColor(255, 0, 0))
        line.setResult(ImagePair(oldImage=old, newImage=old,
                                 oldSize=old.size(), newSize=old.size()))

        pane = line._previewLayout().panes[0]
        point = pane.imageRect.center()
        x = int(viewer._gutterWidth + point.x())
        y = int(viewer.lineTop(1) - viewer.verticalScrollBar().value() +
                point.y())
        QTest.mouseMove(viewer.viewport(), QPointF(x, y).toPoint())

        self.assertEqual(Qt.CursorShape.ArrowCursor,
                         viewer.viewport().cursor().shape())
        hover = viewer._hoverInfoForLine(line, QPointF(x, y))
        self.assertIsNotNone(hover)
        self.assertIn("20×10", hover[0])
        self.assertNotIn("\n", hover[0])

    def test_viewer_hover_tooltip_is_delayed_and_stable(self):
        QToolTip.hideText()
        self.processEvents()
        viewer, line = self._showHoverImageViewer()
        try:
            oldPoint = self._panePoint(viewer, line, 0)
            QTest.mouseMove(viewer.viewport(), oldPoint)
            self.processEvents()
            self.assertFalse(QToolTip.isVisible(),
                             "tooltip should wait before showing")
            QTest.qWait(300)
            self.assertFalse(QToolTip.isVisible())
            QTest.qWait(550)
            self.assertTrue(QToolTip.isVisible())
            oldText = QToolTip.text()
            self.assertIn("20×10", oldText)
            self.assertTrue(oldText.startswith(
                ImageDiffLine.tr("Old") + ": "))

            # Moving within the same pane must keep the tip visible and stable.
            QTest.mouseMove(viewer.viewport(), oldPoint + QPoint(2, 1))
            self.processEvents()
            self.assertTrue(QToolTip.isVisible())
            self.assertEqual(oldText, QToolTip.text())

            # Moving to the other pane hides the old tip and starts a new delay.
            newPoint = self._panePoint(viewer, line, 1)
            QTest.mouseMove(viewer.viewport(), newPoint)
            self.processEvents()
            QTest.qWait(400)
            self.assertFalse(QToolTip.isVisible())
            QTest.qWait(450)
            self.assertTrue(QToolTip.isVisible())
            newText = QToolTip.text()
            self.assertIn("40×30", newText)
            self.assertTrue(newText.startswith(
                ImageDiffLine.tr("New") + ": "))

            # Leaving the image region hides the tip promptly.
            QTest.mouseMove(viewer.viewport(),
                            QPoint(5, viewer.viewport().height() - 5))
            self.processEvents()
            QTest.qWait(400)
            self.assertFalse(QToolTip.isVisible())
        finally:
            QToolTip.hideText()
            viewer.close()
            self.processEvents()

    def test_viewer_hover_tooltip_is_cancelled_when_leaving(self):
        viewer, line = self._showHoverImageViewer()
        try:
            point = self._panePoint(viewer, line, 0)
            QTest.mouseMove(viewer.viewport(), point)
            QTest.qWait(200)
            self.assertFalse(QToolTip.isVisible())
            QTest.mouseMove(viewer.viewport(),
                            QPoint(5, viewer.viewport().height() - 5))
            QTest.qWait(650)
            self.assertFalse(QToolTip.isVisible())

            QTest.mouseMove(viewer.viewport(), point)
            QTest.qWait(850)
            self.assertTrue(QToolTip.isVisible())
            viewer.clear()
            self.processEvents()
            QTest.qWait(400)
            self.assertFalse(QToolTip.isVisible())
        finally:
            QToolTip.hideText()
            viewer.close()
            self.processEvents()

    def test_preview_drag_pans_horizontal_and_vertical_scrollbars(self):
        image = QImage(1600, 1200, QImage.Format_ARGB32)
        image.fill(QColor(20, 40, 60))
        dialog = ImagePreviewDialog(image, "large.png")
        dialog.show()
        self.processEvents()
        try:
            hBar = dialog._scrollArea.horizontalScrollBar()
            vBar = dialog._scrollArea.verticalScrollBar()
            self.assertGreater(hBar.maximum(), 100)
            self.assertGreater(vBar.maximum(), 100)
            hBar.setValue(hBar.maximum() // 4)
            vBar.setValue(vBar.maximum() // 4)
            hStart = hBar.value()
            vStart = vBar.value()

            self._dragPreview(dialog, QPoint(hStart + 100, vStart + 100),
                              QPoint(hStart + 20, vStart + 40))
            self.assertEqual(hStart + 80, hBar.value())
            self.assertEqual(vStart + 60, vBar.value())
            self.assertNotEqual(Qt.CursorShape.ClosedHandCursor,
                                dialog._label.cursor().shape())

            hNow = hBar.value()
            vNow = vBar.value()
            self._dragPreview(dialog, QPoint(hNow + 100, vNow + 100),
                              QPoint(hNow + 220, vNow + 180))
            self.assertEqual(hNow - 120, hBar.value())
            self.assertEqual(vNow - 80, vBar.value())
        finally:
            dialog.close()
            self.processEvents()

    def test_only_visible_image_line_starts_loading(self):
        viewer = PatchViewer()
        viewer.resize(600, 160)
        fetcher = DiffFetcher()
        ImageDiffController(viewer, fetcher, viewer)

        names = ["image%02d.png" % i for i in range(8)]
        items = []
        for i, name in enumerate(names):
            _makeImage(os.path.join(self.gitDir.name, name),
                       QColor(i, 0, 0))
            fetcher.fileStarted.emit(name, None, self.gitDir.name, ".")
            items.extend([
                (DiffType.File, name.encode()),
                (DiffType.FileInfo, b"new file mode 100644"),
                (DiffType.FileInfo,
                 ("Binary files /dev/null and b/%s differ" % name).encode()),
                (DiffType.Diff, b""),
            ])
        viewer.beginReading()
        viewer.appendLines(items)
        viewer.endReading()
        viewer.show()
        self.processEvents()

        def imageLines():
            return [tl for tl in viewer._textLines.values()
                    if isinstance(tl, ImageDiffLine)]

        self.wait(10000, lambda: len(imageLines()) < len(names))
        imageLines = imageLines()
        self.assertEqual(len(names), len(imageLines))
        first = imageLines[0]
        last = imageLines[-1]

        self.wait(10000, lambda: first._loading)
        self.assertFalse(first._loading)
        self.assertIsNotNone(first._newImage)
        self.assertTrue(last._loading)
        # The off-screen preview must stay unloaded, not merely lose a race.
        self.wait(200, lambda: last._loading)
        self.assertTrue(last._loading)

        viewer.verticalScrollBar().setValue(viewer.lineTop(last.lineNo()))
        viewer.viewport().repaint()
        self.wait(10000, lambda: last._loading)
        self.assertFalse(last._loading)
        self.assertIsNotNone(last._newImage)

    def test_context_menu_offers_image_diff_toggle(self):
        viewer = PatchViewer()
        # the menu is built lazily on first use
        menu = viewer.contextMenu
        viewer.updateContextMenu(None)
        self.assertFalse(viewer._acImageDiff.isVisible())

        line = ImageDiffLine(viewer, "image.png", "Binary files differ")
        viewer.registerImageLine(line)
        viewer.updateContextMenu(None)

        action = viewer._acImageDiff
        self.assertTrue(action.isVisible())
        self.assertTrue(action.isCheckable())
        self.assertFalse(action.isChecked())
        self.assertIn("Ctrl+D", action.text())

        triggered = []
        viewer.imageDiffToggleRequested.connect(
            lambda: triggered.append(True))
        action.trigger()
        self.assertEqual(1, len(triggered))
        self.assertIs(menu, viewer.contextMenu)


class ImageDiffViewTest(TestBase):
    """Drive a real fetch through DiffView and wait for the preview to load."""

    def _commitImage(self, name, color, message):
        path = os.path.join(self.gitDir.name, name)
        _makeImage(path, color)
        Git.addFiles(repoDir=self.gitDir.name, files=[name])
        Git.commit(message, repoDir=self.gitDir.name)
        return Git.checkOutput(["rev-parse", "HEAD"],
                               repoDir=self.gitDir.name).decode().strip()

    def _commitImageWithTrailingText(self, color, text):
        _makeImage(os.path.join(self.gitDir.name, "image.png"), color)
        with open(os.path.join(self.gitDir.name, "ztext.txt"), "w") as f:
            f.write(text)
        Git.addFiles(repoDir=self.gitDir.name,
                     files=["image.png", "ztext.txt"])
        Git.commit("commit", repoDir=self.gitDir.name)
        return Git.checkOutput(["rev-parse", "HEAD"],
                               repoDir=self.gitDir.name).decode().strip()

    def _showCommit(self, commit):
        view = DiffView()
        view.setBranchDir(self.gitDir.name)
        view.show()
        self.processEvents()
        done = []
        view.endFetch.connect(lambda: done.append(1))
        view._doShowCommit(commit)
        self.wait(10000, lambda: not done)
        return view

    def test_commit_previews_image_before_other_file(self):
        """An image section followed by another file still shows its preview.

        The diff parser keeps one blank separator line just before every file
        marker, so a finished section normally ends with that blank line instead
        of its binary footer -- only the last section of a fetch used to end
        with the footer itself.
        """
        first = self._commitImageWithTrailingText(QColor(255, 0, 0), "one")
        second = self._commitImageWithTrailingText(QColor(0, 0, 255), "two")

        commit = Commit()
        commit.sha1 = second
        commit.comments = "commit"
        commit.parents = [first]
        commit.subCommits = []

        settings = self.app.settings()
        sortByFile = settings.sortDiffByFile()
        try:
            for sort in (False, True):
                with self.subTest(sortByFile=sort):
                    settings.setSortDiffByFile(sort)
                    self._checkNonLastImageSection(commit)
        finally:
            settings.setSortDiffByFile(sortByFile)

    def _checkNonLastImageSection(self, commit):
        view = self._showCommit(commit)
        try:
            def imageLines():
                return [tl for tl in view.viewer._textLines.values()
                        if isinstance(tl, ImageDiffLine)]

            self.wait(10000, lambda: not imageLines() or
                      not imageLines()[0].hasBothImages())
            lines = imageLines()
            self.assertEqual(1, len(lines))
            self.assertTrue(lines[0].hasBothImages())

            # Every line has to come from the document API: with sorting on, a
            # file section is inserted as raw text and converted one line per
            # event-loop turn, so _textLines can still be a prefix of the
            # document when the preview finishes loading before the sweep does.
            ordered = [view.viewer.textLineAt(n)
                       for n in range(view.viewer.textLineCount())]
            index = ordered.index(lines[0])
            # the separator blank and the next file section stay untouched
            self.assertEqual("", ordered[index + 1].text())
            nextMarker = view.viewer.fileLineForPath("ztext.txt")
            self.assertIsNotNone(nextMarker)
            self.assertIs(ordered[index + 2],
                          view.viewer.textLineAt(nextMarker))
        finally:
            view.deleteLater()
            self.processEvents()

    def test_commit_shows_side_by_side_preview(self):
        first = self._commitImage("image.png", QColor(255, 0, 0), "add")
        second = self._commitImage("image.png", QColor(0, 0, 255), "update")

        commit = Commit()
        commit.sha1 = second
        commit.comments = "update"
        commit.parents = [first]
        commit.subCommits = []

        view = DiffView()
        view.setBranchDir(self.gitDir.name)
        view.show()
        self.processEvents()
        done = []
        view.endFetch.connect(lambda: done.append(1))
        try:
            view._doShowCommit(commit)
            self.wait(10000, lambda: not done)

            def imageLines():
                return [tl for tl in view.viewer._textLines.values()
                        if isinstance(tl, ImageDiffLine)]

            self.wait(10000, lambda: not imageLines() or
                      not imageLines()[0].hasBothImages())
            lines = imageLines()
            self.assertEqual(1, len(lines))
            line = lines[0]
            self.assertTrue(line.hasBothImages())
            self.assertTrue(line.canCompare())
            self.assertGreater(line.drawnHeight(), view.viewer.lineHeight)

            view.viewer.imageDiffToggleRequested.emit()
            self.assertTrue(line.showDifference())
            view.viewer.imageDiffToggleRequested.emit()
            self.assertFalse(line.showDifference())
        finally:
            view.deleteLater()
            self.processEvents()
