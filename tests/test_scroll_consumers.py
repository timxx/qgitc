# -*- coding: utf-8 -*-
from PySide6.QtCore import QPointF, QRect, Qt
from PySide6.QtGui import QColor

from qgitc.blameline import BlameLine
from qgitc.blamesourceviewer import BlameSourceViewer
from tests.base import TestBase


class TestPixelScrollConsumers(TestBase):
    """Consumers that historically read the scrollbar value as a line
    number must follow logical-line semantics after the pixel-scroll
    switch."""

    def doCreateRepo(self):
        pass

    def setUp(self):
        super().setUp()
        self.viewer = BlameSourceViewer()
        # the revision panel takes a fixed chunk of the width; keep the
        # window wide enough that the main viewport stays usable
        self.viewer.resize(800, 200)
        self.viewer.show()
        self.processEvents()

        revs = []
        texts = []
        for i in range(30):
            rev = BlameLine()
            rev.sha1 = "abcdef0%d" % (i // 10)
            rev.author = "author"
            rev.authorTime = "2020-05-27 10:00:00"
            rev.oldLineNo = i + 1
            revs.append(rev)
            texts.append(("line %d" % i).encode())
        # appendBlameLines consumes line.text
        for rev, text in zip(revs, texts):
            rev.text = text
        self.viewer.beginReading()
        self.viewer.appendBlameLines(revs)
        self.viewer.endReading()
        self.processEvents()
        self.lineH = self.viewer.lineHeight
        self.panel = self.viewer._panel

    def scrollMidLine(self, lineNo, third=1):
        value = lineNo * self.lineH + self.lineH // 3 * third
        self.viewer.verticalScrollBar().setValue(value)
        return value

    def testFirstVisibleLineFollowsFractionalScroll(self):
        self.scrollMidLine(3)
        self.assertEqual(self.viewer.firstVisibleLine(), 3)

    def testContentOffsetReflectsFraction(self):
        value = self.scrollMidLine(3)
        offset = self.viewer.contentOffset()
        expected = 3 * self.lineH - value
        self.assertEqual(int(offset.y()), expected)
        self.assertLess(int(offset.y()), 0)

    def testPanelClickRowMatchesViewerGeometry(self):
        # a click 2px below the top of the viewport must hit the same
        # logical line the viewer paints there, not line 2
        self.scrollMidLine(3)
        expected = self.viewer.textRowForPos(QPointF(5, 2))
        self.assertEqual(expected, 3)
        self.assertEqual(self.panel.textRowForPos(QPointF(5, 2)),
                         expected)

    def testLineRectTracksFractionalScroll(self):
        value = self.scrollMidLine(3)
        rect = self.viewer._lineRect(3)
        self.assertTrue(rect.isValid())
        self.assertEqual(rect.top(), 3 * self.lineH - value)

    def testLineRectFollowsLineHeights(self):
        # a line spanning two visual rows must push the following line's
        # rect down by two rows, not by one
        self.viewer.clear()
        longText = " ".join("word%02d" % i for i in range(200))
        self.viewer.beginReading()
        self.viewer.appendLines(["short".encode(), longText.encode(),
                                 "after".encode()])
        self.viewer.endReading()

        line = self.viewer.textLineAt(1)
        line.setWrap(True)
        self.viewer.initTextLine(line, 1)
        self.processEvents()
        self.assertGreater(line.visualLineCount(), 1)

        rect = self.viewer._lineRect(2)
        self.assertTrue(rect.isValid())
        self.assertEqual(rect.top(), self.viewer._blockModel.lineTop(2))
        # the stale lineNo * lineHeight arithmetic would land one row early
        self.assertNotEqual(rect.top(), 2 * self.lineH)

    def testPanelPaintsRowItHasNoTextFor(self):
        # appendLines can run ahead of appendBlameLines; the panel still
        # numbers every row the code view shows instead of crashing
        self.viewer.appendLines([b"tail"])
        self.processEvents()
        self.assertEqual(self.viewer.textLineCount(), 31)
        self.assertEqual(self.panel.textLineCount(), 30)

        image = self.panel.viewport().grab().toImage()
        self.assertTrue(image.isNull() or image.width() > 0)

    def testPanelNumbersFollowTallLines(self):
        # the code view paints a wrapped line over several rows: the
        # number of the next line has to move down with it instead of
        # staying on the uniform lineHeight grid
        self.viewer.clear()
        longText = " ".join("word%02d" % i for i in range(200))
        self.viewer.beginReading()
        self.viewer.appendLines([b"short", longText.encode(), b"after"])
        self.viewer.endReading()

        line = self.viewer.textLineAt(1)
        line.setWrap(True)
        self.viewer.initTextLine(line, 1)
        self.processEvents()
        self.assertGreater(self.viewer.lineHeightOf(1), self.lineH)

        rect = self.panel.lineNumberRect(2)
        self.assertEqual(rect.top(), self.viewer.lineTop(2))
        self.assertNotEqual(rect.top(), 2 * self.lineH)
        self.assertEqual(rect.height(), self.viewer.lineHeightOf(2))

    def testPanelHeightTracksViewport(self):
        # a viewport that grows without the widget resizing (scrollbar
        # hidden) used to leave the panel too short to number the last
        # visible rows
        self.viewer.resize(800, 420)
        self.processEvents()
        expected = self.viewer.viewport().height() + self.viewer._margin * 2
        self.assertEqual(self.panel.height(), expected)

        self.viewer.resize(800, 560)
        self.processEvents()
        expected = self.viewer.viewport().height() + self.viewer._margin * 2
        self.assertEqual(self.panel.height(), expected)

    def testPanelViewportFollowsThePanel(self):
        # SourceViewer's event filter used to eat the panel's resize event,
        # so the panel's own viewport kept the height it had when the window
        # was last big: paint requests stopped at that old bottom edge and
        # every row below it lost its number
        self.viewer.resize(800, 300)
        self.processEvents()
        small = self.panel.viewport().height()

        self.viewer.resize(800, 600)
        self.processEvents()
        self.assertGreater(self.panel.viewport().height(), small + 200)
        self.assertLessEqual(self.panel.viewport().height(),
                             self.panel.height())

    def testEmptyDocumentPaintsWithoutNumbers(self):
        # an empty blame (firstVisibleLine() == -1) must not be turned
        # into a paint of line -1, which used to wrap around to the last
        # line and paint a stale number
        self.viewer.clear()
        self.processEvents()
        self.assertEqual(self.viewer.textLineCount(), 0)
        self.assertEqual(self.viewer.firstVisibleLine(), -1)
        self.assertEqual(self.panel._rowGeometry(QRect(0, 0, 800, 400)),
                         (0, 0, 0))
        image = self.panel.viewport().grab().toImage()
        self.assertTrue(image.isNull() or image.width() > 0)

    def testCursorBoxKeepsBottomEdgeInsideViewport(self):
        # the current line can be the partly visible one at the bottom of
        # the code view: the box around it has to paint its bottom edge on
        # the last visible pixel instead of losing it below the viewport
        self.viewer.resize(800, 150)
        self.processEvents()
        viewport = self.viewer.viewport()

        self.viewer.gotoLine(20)
        value = self.viewer.lineTop(20) - (viewport.height() - 5)
        self.viewer.verticalScrollBar().setValue(value)
        self.processEvents()

        lineRect = self.viewer._lineRect(20)
        self.assertTrue(lineRect.isValid())
        self.assertGreater(lineRect.bottom(), viewport.rect().bottom())

        cursorRect = self.viewer._cursorRect()
        self.assertTrue(cursorRect.isValid())
        self.assertTrue(viewport.rect().contains(cursorRect))
        # drawRect() paints the bottom edge one row below the rect, so the
        # box has to stop on the last visible row
        self.assertEqual(cursorRect.top() + cursorRect.height(),
                         viewport.rect().bottom())

        image = viewport.grab().toImage()
        grey = QColor(Qt.gray).rgb()
        rows = [sum(1 for x in range(image.width())
                    if image.pixelColor(x, y).rgb() == grey)
                for y in range(image.height() - 2, image.height())]
        self.assertGreater(max(rows), image.width() // 2)

    def testPanelContentStartsOnTheCodeRow(self):
        # the panel keeps its own viewport a few pixels inside the widget;
        # placing the widget by its edges left the whole gutter 1px above
        # the code rows
        self.viewer._updatePanelGeo()
        self.processEvents()
        self.assertEqual(
            self.panel.y() + self.panel.viewport().geometry().top(),
            self.viewer.viewport().geometry().top())

