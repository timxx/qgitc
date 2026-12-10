# -*- coding: utf-8 -*-
from PySide6.QtCore import QRect

from qgitc.textviewer import TextViewer
from tests.base import TestBase


class TestTextViewerSelectionRepaint(TestBase):
    """A selection repaints the band it covers, not the whole viewport.

    The viewport holds one screen of lines, so repainting it on every mouse
    move of a drag is wasted work. Only a conversion that moved the content
    under the last paint has to widen the repaint: a band repaint then starts
    at a moved line top and the rows between the old and the new position keep
    the first pixel row of that line -- the diff view showed a band of
    repeated scanlines exactly that way.
    """

    def doCreateRepo(self):
        pass

    def setUp(self):
        super().setUp()
        self.viewer = TextViewer()
        self.viewer.resize(300, 200)
        self.viewer.show()
        self.viewer.appendLines(["line %d" % i for i in range(100)])
        self.processEvents()
        self.wait(1000, lambda: self.viewer._convertTimerId is not None)

    def repaints(self, invalidate):
        viewport = self.viewer.viewport()
        updateCalls = []
        originalUpdate = viewport.update
        viewport.update = lambda *args: updateCalls.append(args)
        try:
            invalidate()
        finally:
            viewport.update = originalUpdate
        return updateCalls

    def testSelectionRepaintsTheBand(self):
        cursor = self.viewer._cursor
        cursor.moveTo(10, 0)
        cursor.selectTo(20, 0)

        updateCalls = self.repaints(self.viewer._invalidateSelection)

        self.assertEqual(len(updateCalls), 1)
        self.assertEqual(len(updateCalls[0]), 1,
                         "the selection repainted more than the band")
        rect = updateCalls[0][0]
        self.assertIsInstance(rect, QRect)
        self.assertLessEqual(rect.top(), 10 * self.viewer.lineHeight)
        self.assertGreaterEqual(rect.bottom(), 21 * self.viewer.lineHeight)

    def testSelectionRepaintsWholeViewportWhenDirty(self):
        cursor = self.viewer._cursor
        cursor.moveTo(10, 0)
        cursor.selectTo(20, 0)
        self.viewer.markDirty()

        updateCalls = self.repaints(self.viewer._invalidateSelection)

        self.assertEqual(updateCalls, [()],
                         "the stale pixels were kept")
        self.assertFalse(self.viewer._dirty,
                         "the stale pixels were not consumed")


class TestTextViewerScrollAnchor(TestBase):
    """Reserved line heights keep the visible content where it is.

    The conversion reserves the height a line draws while the document is on
    screen, so every line below it moves down by that pixel. Without keeping
    the scroll anchor the content slides under the pointer while it converts,
    and a running selection then repaints a band that moves with it.
    """

    def doCreateRepo(self):
        pass

    def testReservedHeightKeepsTheVisibleContentStill(self):
        viewer = TextViewer()
        viewer.resize(400, 200)
        viewer.show()
        viewer.appendLines(["line %d" % i for i in range(200)])
        model = viewer._blockModel
        vbar = viewer.verticalScrollBar()
        viewer._adjustScrollbars()
        vbar.setValue(40 * viewer.lineHeight)

        anchor = viewer.firstVisibleLine()
        startTop = model.lineTop(anchor)
        before = startTop - vbar.value()

        # stand in for the taller font metrics: every line built reserves one
        # pixel more than the model had for it
        originalReserve = TextViewer._reserveDrawnHeight

        def reserveOnePixel(self, lineNo, textLine):
            model.setLineHeight(lineNo, model.lineHeight(lineNo) + 1)
            return True

        TextViewer._reserveDrawnHeight = reserveOnePixel
        try:
            self.wait(5000, lambda: viewer._convertTimerId is not None)
        finally:
            TextViewer._reserveDrawnHeight = originalReserve

        self.assertGreater(model.lineTop(anchor), startTop,
                           "no height was reserved above the anchor")
        self.assertEqual(model.lineTop(anchor) - vbar.value(), before,
                         "the content slid down under the conversion")


class TestTextViewerConversionRefresh(TestBase):
    """A conversion step repaints when it moved what is on screen.

    The reserved heights move the lines below them by a pixel each, the
    selected band included, so the pixels of the last paint stop matching the
    model while the conversion runs. Refreshing on the step that moved them
    keeps the screen in sync without repainting when nothing moved.
    """

    def doCreateRepo(self):
        pass

    def setUp(self):
        super().setUp()
        self.viewer = TextViewer()
        self.viewer.resize(400, 200)
        self.viewer.show()
        self.viewer.appendLines(["line %d" % i for i in range(200)])
        self.viewer._adjustScrollbars()
        self.model = self.viewer._blockModel

    def reserveOnly(self, lineNos):
        originalReserve = TextViewer._reserveDrawnHeight

        def reserveOnePixel(self, lineNo, textLine):
            if lineNo not in lineNos:
                return False
            self._blockModel.setLineHeight(
                lineNo, self._blockModel.lineHeight(lineNo) + 1)
            return True

        TextViewer._reserveDrawnHeight = reserveOnePixel
        self.addCleanup(setattr, TextViewer, "_reserveDrawnHeight",
                        originalReserve)

    def repaintsDuringConversion(self):
        viewport = self.viewer.viewport()
        updateCalls = []
        originalUpdate = viewport.update
        viewport.update = lambda *args: updateCalls.append(args)
        try:
            self.wait(5000, lambda: self.viewer._convertTimerId is not None)
        finally:
            viewport.update = originalUpdate
        return updateCalls

    def testReservedHeightInsideTheSelectionRepaintsOnceDone(self):
        cursor = self.viewer._cursor
        cursor.moveTo(5, 0)
        cursor.selectTo(7, 0)
        self.reserveOnly({6})

        updateCalls = self.repaintsDuringConversion()

        # one repaint, after the document finished converting: repainting on
        # every conversion step would repaint the viewport all the time
        self.assertEqual(updateCalls, [()],
                         "the moved selection kept the stale pixels")
        self.assertFalse(self.viewer._dirty)

    def testReservedHeightBelowTheViewDoesNotRepaint(self):
        vbar = self.viewer.verticalScrollBar()
        vbar.setValue(50 * self.viewer.lineHeight)
        self.reserveOnly(set(range(150, 200)))

        updateCalls = self.repaintsDuringConversion()

        self.assertEqual(updateCalls, [],
                         "the still content was repainted for nothing")

    def testDirtyContentSkipsTheGeometryCheck(self):
        self.viewer.markDirty()
        geometryCalls = []
        originalGeometry = TextViewer._shownGeometry

        def countingGeometry(viewer):
            geometryCalls.append(viewer)
            return originalGeometry(viewer)

        TextViewer._shownGeometry = countingGeometry
        try:
            self.repaintsDuringConversion()
        finally:
            TextViewer._shownGeometry = originalGeometry

        self.assertEqual(geometryCalls, [],
                         "the stale content was measured again")
