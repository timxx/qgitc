# -*- coding: utf-8 -*-

import bisect
import re
from typing import List

from PySide6.QtCore import (
    QBasicTimer,
    QElapsedTimer,
    QEvent,
    QPoint,
    QPointF,
    QRect,
    QRectF,
    QRegularExpression,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QBrush,
    QCursor,
    QFontMetrics,
    QIcon,
    QKeySequence,
    QMouseEvent,
    QPainter,
    QPolygonF,
    QTextCharFormat,
    QTextOption,
)
from PySide6.QtWidgets import (
    QAbstractScrollArea,
    QAbstractSlider,
    QApplication,
    QMenu,
    QScrollBar,
    QToolTip,
)

from qgitc.applicationbase import ApplicationBase
from qgitc.blockmodel import BlockModel
from qgitc.findconstants import FindFlags, FindPart
from qgitc.findwidget import FindWidget
from qgitc.textcursor import TextCursor
from qgitc.textline import Link, TextLine, createFormatRange

__all__ = ["TextViewer"]

#: already built lines one conversion event may re-scan
_MAX_RESCAN_PER_EVENT = 500

#: how long the pointer must rest on a hoverable line before showing its tip
_HOVER_TOOLTIP_DELAY = 700


class TextViewer(QAbstractScrollArea):

    textLineClicked = Signal(TextLine)
    linkActivated = Signal(Link)
    findResultAvailable = Signal(list, int)
    findFinished = Signal()
    selectionChanged = Signal()
    cleared = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        # raw text lines
        self._lines = None
        # TextLine instances
        self._textLines = {}
        self._inReading = False

        self._convertIndex = 0
        self._convertTimerId = None
        # the pixels of the last paint no longer match the model
        self._dirty = False

        # logical line <-> pixel geometry (wrap + fold aware); created
        # first because reloadSettings() below already feeds it fonts
        self._blockModel = BlockModel()
        self._font = None
        # logical line numbers of opted-in wrapped lines
        self._wrappedLineNos = set()
        # fold interaction state
        self._gutterWidth = 0
        self._openBlockStart = None
        self._openBlockMeta = None
        self._pressFoldLine = None
        self._pressOnGutter = False
        self._contextLine = -1

        self._option = QTextOption()
        self._option.setWrapMode(QTextOption.NoWrap)

        self.reloadSettings()

        self._maxWidth = 0
        self._highlightLines = []
        self._highlightFind: List[TextCursor] = []

        self._cursor = TextCursor(self)
        self._lastSelectionKey = None
        self._clickTimer = QElapsedTimer()
        self._hoverTooltipTimer = QTimer(self)
        self._hoverTooltipTimer.setSingleShot(True)
        self._hoverTooltipTimer.timeout.connect(self._showHoverTooltip)
        self._hoverTooltipLine = None
        self._hoverTooltipText = ""
        self._hoverTooltipPos = QPoint()
        self._hoverTooltipShown = False

        self.viewport().setMouseTracking(True)
        # the scroll range depends on the viewport size, which Qt may
        # change without resizing the scroll area itself
        self.viewport().installEventFilter(self)

        self._clickOnLink = False
        self._link = None

        self._contextMenu = None

        self._findTimerId = None
        self._findIndex = 0
        self._findPattern = None
        self._findCurPageRange = None

        self._settingsTimer = None
        ApplicationBase.instance().settings().bugPatternChanged.connect(
            self.delayUpdateSettings)
        ApplicationBase.instance().settings().fallbackGlobalChanged.connect(
            self.delayUpdateSettings)

        self._similarWordPattern = None

        self.setTextMargins(4)

        self._autoScrollTimer = QBasicTimer(self)

        self._findWidget: FindWidget = None

        self.horizontalScrollBar().setSingleStep(20)

        self.findResultAvailable.connect(self._onFindResultAvailable)

    def _selectionKey(self):
        if not self._cursor.hasSelection():
            return None
        return (
            self._cursor.beginLine(),
            self._cursor.beginPos(),
            self._cursor.endLine(),
            self._cursor.endPos(),
        )

    def _maybeEmitSelectionChanged(self):
        key = self._selectionKey()
        if key == self._lastSelectionKey:
            return
        self._lastSelectionKey = key
        self.selectionChanged.emit()

    def updateFont(self, font):
        if font == self._font:
            # a settings change that leaves the font alone has nothing to
            # rebuild: the reserved heights and the geometry still hold
            return

        self._font = font
        fm = QFontMetrics(self._font)
        self._lineHeight = fm.height()
        # heights measured with the old font must not survive it
        self._blockModel.clearLineHeights()
        self._blockModel.setDefaultHeight(self._lineHeight)
        self.verticalScrollBar().setSingleStep(self._lineHeight)
        for lineNo in self._wrappedLineNos:
            textLine = self._textLines.get(lineNo)
            if textLine:
                self._applyWrapHeight(textLine)
        self._syncGutter()

    def wrapWidth(self):
        """Pixel width wrapped lines lay out to."""
        return max(1, self.viewport().width() - self._gutterWidth)

    def gutterWidth(self):
        """Reserved left strip for fold indicators; 0 without blocks.

        Only as wide as the painted indicator needs, so wrapped and
        unwrapped text keep as much of the left edge as it allows.
        """
        return self._gutterWidth

    def _syncGutter(self):
        desired = 0
        # a block that is still streaming already reserves the strip: the
        # lines appended next have to be laid out, and painted, in the
        # geometry they keep instead of being shifted right and re-wrapped
        # once the section closes
        if self._openBlockStart is not None or self._blockModel.blocks():
            # only the fold indicator plus its padding: a whole line height
            # left a strip the small control never filled, pushing the text
            # further right than the fold affordance needs
            desired = min(self._lineHeight, self._foldStripWidth())
        if desired == self._gutterWidth:
            return
        self._gutterWidth = desired
        self._reflowWrappedLines()
        self._adjustScrollbars()
        self.viewport().update()

    def _applyWrapHeight(self, textLine):
        # a wrapped row takes the metrics of the fallback font its characters
        # resolve to, so the drawn rows can add up to more than lineHeight each
        self._blockModel.setLineHeight(
            textLine.lineNo(),
            max(textLine.visualLineCount() * self._lineHeight,
                textLine.drawnHeight()))

    def _reserveDrawnHeight(self, lineNo, textLine):
        """Reserve the height the line's own layout draws, if that is more.

        A row is as tall as the fallback font its characters resolve to, so a
        line holding CJK draws a pixel taller than `QFontMetrics.height()`.
        Reserving the font's line height for it would let the line below draw
        over its bottom -- a selection background there wipes out its
        descenders and link underline.

        Returns True when the reserved height changed.
        """
        drawn = textLine.drawnHeight()
        if drawn <= self._blockModel.lineHeight(lineNo):
            return False

        self._blockModel.setLineHeight(lineNo, drawn)
        return True

    def _reserveLineHeight(self, lineNo, textLine):
        """Reserve what one line draws after its font changed."""
        if textLine.wrap():
            self._applyWrapHeight(textLine)
        else:
            self._reserveDrawnHeight(lineNo, textLine)

    def _reflowWrappedLines(self):
        width = self.wrapWidth()
        for lineNo in self._wrappedLineNos:
            textLine = self._textLines.get(lineNo)
            if textLine is None:
                continue
            textLine.setWrapWidth(width)
            self._applyWrapHeight(textLine)

    def reloadSettings(self):
        self.updateFont(self.font())
        self._bugPatterns = TextViewer.reloadBugPattern()

    @staticmethod
    def reloadBugPattern():
        repoName = ApplicationBase.instance().repoName()
        sett = ApplicationBase.instance().settings()
        patterns = sett.bugPatterns(repoName)
        globalPatterns = sett.bugPatterns(
            None) if sett.fallbackGlobalLinks(repoName) else None

        bugPatterns = []
        filtered = set()

        def _combine(patterns):
            if not patterns:
                return
            for pattern, url in patterns:
                if not pattern:
                    continue

                if pattern not in filtered:
                    filtered.add(pattern)
                    try:
                        re_pattern = re.compile(pattern)
                        bugPatterns.append((Link.BugId, re_pattern, url))
                    except re.error:
                        continue

        _combine(patterns)
        _combine(globalPatterns)

        return bugPatterns

    def toTextLine(self, text):
        return TextLine(text, self._font, self._option)

    def initTextLine(self, textLine, lineNo):
        textLine.setLineNo(lineNo)
        if textLine.useBuiltinPatterns and self._bugPatterns:
            textLine.setCustomLinkPatterns(self._bugPatterns)
        if textLine.wrap():
            self._wrappedLineNos.add(lineNo)
            textLine.setWrapWidth(self.wrapWidth())
            self._applyWrapHeight(textLine)

    def replaceTextLine(self, lineNo, textLine):
        """Replace an existing line after it was already appended.

        The diff view uses this to turn the ``Binary files ...`` line into an
        image preview once the whole file section is known. The document
        keeps its line count, so no block or selection has to be
        renumbered; only the painted height may change.
        """
        if lineNo < 0 or lineNo >= self.textLineCount():
            return False

        old = self._textLines.get(lineNo)
        if old is None:
            self.textLineAt(lineNo)
            old = self._textLines.get(lineNo)
        if old is None:
            return False

        self._textLines[lineNo] = textLine
        textLine.setLineNo(lineNo)
        if textLine.wrap():
            self._wrappedLineNos.add(lineNo)
            textLine.setWrapWidth(self.wrapWidth())
            self._applyWrapHeight(textLine)
        else:
            self._wrappedLineNos.discard(lineNo)
            self._blockModel.setLineHeight(lineNo, self._lineHeight)
            self._reserveDrawnHeight(lineNo, textLine)

        self._adjustScrollbars()
        self.viewport().update()
        return True

    def reflowTextLine(self, lineNo):
        """Recompute one line's painted height, keeping the view anchored.

        An image preview decodes asynchronously, and its height depends on
        the viewport. Keeping the content still avoids a jump when the
        reserved height grows or shrinks above the visible region.
        """
        textLine = self._textLines.get(lineNo)
        if textLine is None:
            return

        oldHeight = self._blockModel.lineHeight(lineNo)
        if textLine.wrap():
            textLine.setWrapWidth(self.wrapWidth())
            self._applyWrapHeight(textLine)
        else:
            self._reserveDrawnHeight(lineNo, textLine)
        newHeight = self._blockModel.lineHeight(lineNo)

        if newHeight != oldHeight and lineNo < self.firstVisibleLine():
            self._keepContentStill(newHeight - oldHeight)
        self._adjustScrollbars()
        self.viewport().update()

    # -- foldable blocks ---------------------------------------------------

    def beginBlock(self, meta=None):
        """Open a foldable block anchored at the next appended line.

        An unclosed block is closed automatically by the next beginBlock
        or clear().
        """
        self.endBlock()
        self._openBlockStart = self.textLineCount()
        self._openBlockMeta = meta
        # the anchor line is appended next: reserve its strip now so it is
        # never laid out in front of it and shifted when the block closes
        self._syncGutter()

    def endBlock(self):
        """Close the open block at the last appended line."""
        if self._openBlockStart is None:
            return
        start = self._openBlockStart
        meta = self._openBlockMeta
        self._openBlockStart = None
        self._openBlockMeta = None

        end = self.textLineCount() - 1
        if end < start:
            # nothing was appended: drop the empty block and the strip it
            # reserved while it was open
            self._syncGutter()
            return
        self.addBlock(start, end, meta=meta)

    def addBlock(self, startLine, endLine, meta=None):
        """Register a foldable block over lines that are already there.

        Used when the block boundaries are known up front, e.g. a whole
        file's diff that is inserted among the existing blocks.
        """
        if endLine < startLine:
            return None
        block = self._blockModel.addBlock(startLine, endLine, meta=meta)
        self._syncGutter()
        # the anchor line may already be painted -- a streamed section is
        # registered after its lines -- and it now carries a fold control,
        # so the view has to be rebuilt even when the strip is unchanged
        self.viewport().update()
        return block

    def canFoldAt(self, lineNo):
        block = self._blockModel.blockAtAnchor(lineNo)
        return block is not None and block.endLine > block.startLine

    def toggleFoldAt(self, lineNo):
        block = self._blockModel.toggleFold(lineNo)
        if block is not None:
            self._afterFoldChanged()
        return block

    def foldAllBlocks(self):
        self._blockModel.foldAll()
        self._afterFoldChanged()

    def expandAllBlocks(self):
        self._blockModel.expandAll()
        self._afterFoldChanged()

    def expandBlocksCovering(self, lineNo):
        """Unfold every folded block hiding lineNo; True if changed."""
        changed = False
        while self._blockModel.isLineHidden(lineNo):
            block = self._blockModel.foldedBlockCovering(lineNo)
            if block is None:
                break
            self._blockModel.setFolded(block, False)
            changed = True
        return changed

    def _afterFoldChanged(self):
        self._adjustScrollbars()
        self.viewport().update()

    def foldTipForLine(self, lineNo):
        """Hover hint for the fold control of an anchor line, or None."""
        block = self._blockModel.blockAtAnchor(lineNo)
        if block is None or block.endLine <= block.startLine:
            return None
        count = block.endLine - block.startLine
        if block.folded:
            tip = self.tr("Folded %d lines, click to expand") % count
        else:
            tip = self.tr("%d lines, click to fold") % count

        # blocks may carry a summary (file path, section name) to tell
        # apart the fold points of a long document
        title = block.meta.get("title")
        if title:
            tip = "%s: %s" % (title, tip)
        return tip

    def _foldChipX(self, textLine):
        """Viewport X of the folded-content chip on the anchor line."""
        drawX = self._gutterWidth
        if not textLine.wrap():
            drawX -= self.horizontalScrollBar().value()
        rows = textLine.visualLineCount()
        return drawX + textLine.rowWidth(rows - 1) + 6

    def _foldBlockAt(self, textLine):
        block = self._blockModel.blockAtAnchor(textLine.lineNo())
        if block is None or not block.folded \
                or block.endLine <= block.startLine:
            return None
        return block

    def _isOverFoldChip(self, textLine, viewportPos):
        if self._foldBlockAt(textLine) is None:
            return False
        chipX = self._foldChipX(textLine)
        return chipX <= viewportPos.x() <= chipX + 14

    def foldIndicatorSize(self):
        """Pixel size of the painted fold triangle.

        Taken from the line height instead of the font, so the control
        scales with the text as fonts and DPI change, and never shrinks
        to the speck a triangle glyph is at small point sizes.
        """
        width = max(6, round(self._lineHeight * 0.55))
        height = max(4, round(self._lineHeight * 0.4))
        return width, height

    def _foldStripWidth(self):
        """Left strip reserved for the fold indicator, in pixels."""
        width, _ = self.foldIndicatorSize()
        padding = max(2, round(self._lineHeight * 0.12))
        return width + padding * 2

    def _drawFoldIndicator(self, painter: QPainter, rect: QRectF,
                           folded, color):
        width, height = self.foldIndicatorSize()
        cx = rect.left() + rect.width() / 2
        cy = rect.top() + rect.height() / 2
        hw = width / 2
        hh = height / 2

        if folded:
            # the downward triangle rotated: same shape and the same tip
            # angle, so pointing sideways does not sharpen it into a spike
            points = (QPointF(cx - hh, cy - hw), QPointF(cx - hh, cy + hw),
                      QPointF(cx + hh, cy))
        else:
            # pointing down
            points = (QPointF(cx - hw, cy - hh), QPointF(cx + hw, cy - hh),
                      QPointF(cx, cy + hh))

        oldHints = painter.renderHints()
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.setPen(Qt.NoPen)
        painter.setBrush(color)
        painter.drawPolygon(QPolygonF(list(points)))
        painter.setBrush(Qt.NoBrush)
        painter.setRenderHints(oldHints)

    def appendLine(self, line: str):
        self.appendLines([line])

    def appendLines(self, lines: List[str]):
        if self._lines:
            self._lines.extend(lines)
        elif self._inReading:
            self._lines = lines
        else:
            for line in lines:
                textLine = self.toTextLine(line)
                self.appendTextLine(textLine)

        self._blockModel.setLineCount(self.textLineCount())

        if self._convertTimerId is None:
            self._convertTimerId = self.startTimer(0)

        self.viewport().update()

    def appendTextLine(self, textLine: TextLine):
        lineNo = self.textLineCount()
        self.initTextLine(textLine, lineNo)
        if self._lines is None:
            self._lines = []
        self._lines.append(None)
        self._textLines[lineNo] = textLine
        self._blockModel.setLineCount(self.textLineCount())

        if self._convertTimerId is None:
            self._convertTimerId = self.startTimer(0)

        self.viewport().update()

    def insertLines(self, index, lines):
        """Insert raw text lines before logical line `index`.

        Lines from `index` on are renumbered, so everything that keys off
        a line number (blocks, wrapped lines, cursor, find results) moves
        down with them. Inserting above the visible area keeps the scroll
        position anchored to what was on screen.
        """
        count = len(lines)
        if count <= 0:
            return

        index = max(0, min(index, self.textLineCount()))
        firstVisible = self.firstVisibleLine()
        scrollValue = self.verticalScrollBar().value()
        sweptTo = self._convertIndex

        self._shiftLineNumbers(index, count)

        if self._lines is None:
            # every line was built already: re-create the raw slots
            self._lines = [None] * self.textLineCount()
        self._lines[index:index] = list(lines)
        self._blockModel.insertLines(index, count)

        if sweptTo >= index:
            # the inserted lines are new: restart the sweep there so they
            # still get built and accounted (widths, links, wrap)
            self._convertIndex = index

        if self._convertTimerId is None:
            self._convertTimerId = self.startTimer(0)

        self._adjustScrollbars()
        if scrollValue > 0 and index <= firstVisible:
            # keep the lines that were on screen where they were
            self.verticalScrollBar().setValue(
                scrollValue + count * self._lineHeight)

        self.viewport().update()

    def _shiftLineNumbers(self, index, count):
        """Move every line-numbered piece of state down by `count`."""
        if self._textLines:
            shifted = {}
            for lineNo, textLine in self._textLines.items():
                if lineNo >= index:
                    lineNo += count
                    textLine.setLineNo(lineNo)
                shifted[lineNo] = textLine
            self._textLines = shifted

        if self._wrappedLineNos:
            self._wrappedLineNos = {
                lineNo + count if lineNo >= index else lineNo
                for lineNo in self._wrappedLineNos}

        if self._highlightLines:
            self._highlightLines = [
                lineNo + count if lineNo >= index else lineNo
                for lineNo in self._highlightLines]

        self._cursor.shiftLines(index, count)
        for cursor in self._highlightFind:
            cursor.shiftLines(index, count)

        if self._openBlockStart is not None and \
                self._openBlockStart >= index:
            self._openBlockStart += count
        if self._contextLine >= index:
            self._contextLine += count
        if self._convertIndex >= index:
            self._convertIndex += count
        if self._findIndex >= index:
            self._findIndex += count
        if self._findCurPageRange is not None:
            begin, end = self._findCurPageRange
            self._findCurPageRange = (
                begin + count if begin >= index else begin,
                end + count if end >= index else end)

    def beginReading(self):
        """ Call before reading lines to TextViewer """
        self._inReading = True

    def endReading(self):
        """ Call after reading finished """
        self._inReading = False
        if self._lines and \
                len(self._lines) == len(self._textLines):
            self._lines = None

        if self._findWidget and self._findWidget.isVisible():
            # redo a find
            self._onFind(self._findWidget.text, self._findWidget.flags)

    def clear(self):
        self._hideHoverTooltip()
        self._lines = None
        self._textLines.clear()
        self._inReading = False
        self._maxWidth = 0
        self._blockModel.clear()
        self._wrappedLineNos.clear()
        self._openBlockStart = None
        self._openBlockMeta = None
        self._pressFoldLine = None
        self._pressOnGutter = False
        self._gutterWidth = 0
        self._highlightLines.clear()
        self._cursor.clear()
        self._maybeEmitSelectionChanged()
        self._clickOnLink = False
        self._link = None
        self._similarWordPattern = None

        self._convertIndex = 0
        if self._convertTimerId is not None:
            self.killTimer(self._convertTimerId)
            self._convertTimerId = None

        self.cancelFind()

        if self._settingsTimer is not None:
            if self._settingsTimer.isActive():
                self.reloadSettings()
            self._settingsTimer.stop()
            self._settingsTimer = None

        self._adjustScrollbars()
        self.viewport().setCursor(Qt.IBeamCursor)
        self.viewport().update()

        if self._findWidget:
            self._findWidget.updateFindResult([])
        self.highlightFindResult([])
        self.cleared.emit()

    def hasTextLines(self):
        return self.textLineCount() > 0

    def textLineCount(self):
        if self._lines:
            return len(self._lines)

        return len(self._textLines)

    def textLineAt(self, n):
        if n < 0:
            return None

        # n already converted
        if n in self._textLines:
            return self._textLines[n]

        # all converted but no match
        if not self._lines:
            return None

        # convert one
        if n >= len(self._lines):
            return None

        textLine = self.toTextLine(self._lines[n])
        self.initTextLine(textLine, n)

        self._textLines[n] = textLine
        # free the memory
        self._lines[n] = None
        if not self._inReading and \
                len(self._lines) == len(self._textLines):
            self._lines = None

        return textLine

    def firstVisibleLine(self):
        return self._blockModel.lineAt(self.verticalScrollBar().value())

    @property
    def currentLineNo(self):
        return self.firstVisibleLine()

    def gotoLine(self, lineNo, centralOnView=True):
        if lineNo < 0 or lineNo >= self.textLineCount():
            return

        # a folded-away target unfolds instead of scrolling to its
        # anchor
        if self._blockModel.isLineHidden(lineNo) and \
                self.expandBlocksCovering(lineNo):
            self._adjustScrollbars()

        self._cursor.moveTo(lineNo, 0)

        # central the lineNo in view
        target = lineNo
        if centralOnView:
            halfOfPage = self._linesPerPage() // 2
            if target > halfOfPage:
                target -= halfOfPage

        vScrollBar = self.verticalScrollBar()
        newValue = self._blockModel.lineTop(target)
        if vScrollBar.value() != newValue:
            vScrollBar.setValue(newValue)
            self.viewport().update()

    def contentOffset(self):
        if not self.hasTextLines():
            return QPointF(0, 0)

        x = self.horizontalScrollBar().value()
        # the top line may be scrolled past its start: expose the
        # fractional offset so followers (revision panel, line
        # highlight rects) paint on the same pixel grid
        value = self.verticalScrollBar().value()
        y = self._blockModel.lineTop(self.firstVisibleLine()) - value

        return QPointF(-x, y)

    def mapToContents(self, pos):
        x = pos.x() + self.horizontalScrollBar().value()
        y = pos.y() + 0
        return QPoint(x, y)

    def lineTop(self, lineNo):
        """Pixel offset of a logical line's top in content coordinates."""
        return self._blockModel.lineTop(lineNo)

    def lineHeightOf(self, lineNo):
        """Painted height of a logical line, including wrapped rows."""
        return self._blockModel.lineHeight(lineNo)

    def lineAtPos(self, pos):
        """Logical line covering a content-coordinate pixel offset."""
        return self._blockModel.lineAt(pos)

    @property
    def lineHeight(self):
        return self._lineHeight

    def textRowForPos(self, pos):
        if not self.hasTextLines():
            return -1

        y = max(0, pos.y())
        n = self._blockModel.lineAt(
            self.verticalScrollBar().value() + y)
        n = max(0, min(n, self.textLineCount() - 1))
        return n

    def textLineForPos(self, pos):
        n = self.textRowForPos(pos)
        if n == -1:
            return None
        return self.textLineAt(n)

    def _visualRowForPos(self, pos, lineNo):
        """Visual row of viewport pos within the logical line."""
        y = self.verticalScrollBar().value() + max(0, pos.y()) - \
            self._blockModel.lineTop(lineNo)
        return max(0, int(y / self.lineHeight))

    def _hitOffsetForPos(self, textLine, viewportPos):
        """Character offset of a viewport position inside textLine."""
        row = self._visualRowForPos(viewportPos, textLine.lineNo())
        if textLine.wrap():
            # wrapped rows ignore horizontal scrolling
            x = viewportPos.x() - self._gutterWidth
        else:
            x = self.mapToContents(viewportPos).x() - self._gutterWidth
        return textLine.offsetForPos(QPoint(int(x), int(viewportPos.y())),
                                     row)

    def highlightLines(self, lines):
        self._highlightLines = lines

        self.viewport().update()

    def highlightFindResult(self, result, findPart=FindPart.All):
        if not result:
            self._highlightFind.clear()
        elif findPart in [FindPart.CurrentPage, FindPart.All]:
            self._highlightFind = result[:]
        elif findPart == FindPart.BeforeCurPage:
            low = bisect.bisect_left(self._highlightFind, result[0])
            # FIXME: how to improve performance?
            for i in range(0, len(result)):
                self._highlightFind.insert(low + i, result[i])
        else:
            self._highlightFind.extend(result)

        needUpdate = True
        if result:
            firstVisibleLine = self.firstVisibleLine()
            lastVisibleLine = firstVisibleLine + self._linesPerPage()
            firstLine = result[0].beginLine()
            lastLine = result[-1].endLine()
            if firstLine > lastVisibleLine or lastLine < firstVisibleLine:
                needUpdate = False
        if needUpdate:
            self.viewport().update()

    def selectAll(self):
        if not self.hasTextLines():
            return

        self._cursor.moveTo(0, 0)
        lastLine = self.textLineCount() - 1
        self._cursor.selectTo(lastLine, len(self.textLineAt(lastLine).text()))
        self._invalidateSelection()
        self._maybeEmitSelectionChanged()

    def select(self, cursor):
        if not cursor.isValid():
            return

        self._cursor.moveTo(cursor.beginLine(), cursor.beginPos())
        self._cursor.selectTo(cursor.endLine(), cursor.endPos())
        self.ensureCursorVisible()
        self.viewport().update()
        self._maybeEmitSelectionChanged()

    def ensureCursorVisible(self, lineOnly=False):
        if not self.hasTextLines():
            return
        if not self._cursor.isValid():
            return

        # targets inside folded blocks unfold first (find results,
        # programmatic selections)
        changed = self.expandBlocksCovering(self._cursor.beginLine())
        if self._cursor.hasSelection():
            changed = self.expandBlocksCovering(
                self._cursor.endLine()) or changed
        if changed:
            self._adjustScrollbars()

        startLine = self.firstVisibleLine()
        endLine = startLine + self._linesPerPage()
        endLine = min(self.textLineCount(), endLine)

        lineNo = self._cursor.beginLine()
        if lineNo < startLine or lineNo >= endLine:
            halfOfPage = self._linesPerPage() // 2
            newLineNo = lineNo
            if newLineNo > halfOfPage:
                newLineNo -= halfOfPage
            self.verticalScrollBar().setValue(
                self._blockModel.lineTop(newLineNo))

        if lineOnly:
            return

        hbar = self.horizontalScrollBar()

        start = self._cursor.beginPos()
        end = self._cursor.endPos()
        if start > end:
            start, end = end, start

        textLine = self.textLineAt(lineNo)
        x1 = textLine.offsetToX(start)
        x2 = textLine.offsetToX(end)

        viewWidth = self.viewport().width() - self._gutterWidth
        offset = hbar.value()

        if x1 < offset or x2 > (offset + viewWidth):
            hbar.setValue(x1)

    def ensureSelectionVisible(self):
        if not self.hasTextLines():
            return
        if not self._cursor.isValid():
            return

        model = self._blockModel
        viewHeight = self.viewport().height()
        endLine = self._cursor._endLine
        top = model.lineTop(endLine)
        bottom = model.lineBottom(endLine)

        vScrollBar = self.verticalScrollBar()
        if bottom > vScrollBar.value() + viewHeight:
            vScrollBar.setValue(bottom - viewHeight)
        elif top < vScrollBar.value():
            vScrollBar.setValue(top)

        textLine = self.textLineAt(endLine)
        x = textLine.offsetToX(self._cursor._endPos)

        hbar = self.horizontalScrollBar()
        viewWidth = self.viewport().width()
        offset = hbar.value()

        if x > (offset + viewWidth):
            hbar.setValue(x - viewWidth + offset)
        elif x < offset:
            hbar.setValue(x)

    def ensureLineVisible(self, lineNo: int, centralOnView=True):
        if lineNo < 0 or lineNo >= self.textLineCount():
            return

        # central the lineNo in view
        target = lineNo
        if centralOnView:
            halfOfPage = self._linesPerPage() // 2
            if target > halfOfPage:
                target -= halfOfPage

        needUpdate = False
        vScrollBar = self.verticalScrollBar()
        newValue = self._blockModel.lineTop(target)
        if vScrollBar.value() != newValue:
            vScrollBar.setValue(newValue)
            needUpdate = True

        hbar = self.horizontalScrollBar()
        if hbar.value() != 0:
            hbar.setValue(0)
            needUpdate = True

        if needUpdate:
            self.viewport().update()

    def findAll(self, text: str, flags: FindFlags = 0) -> List[TextCursor]:
        if not text or not self.hasTextLines():
            return []

        pattern = self._toFindPattern(text, flags)
        return self._findInRange(pattern, 0, self.textLineCount())

    def findAllAsync(self, text, flags=0):
        """ Find text in idle.
        False returned if search done without starting idle
        """

        if not text or not self.hasTextLines():
            return False

        self.cancelFind()

        # Always find current visible page first
        begin = self.firstVisibleLine()
        end = self._linesPerPage() + begin
        if end >= self.textLineCount():
            end = self.textLineCount()

        pattern = self._toFindPattern(text, flags)
        result = self._findInRange(pattern, begin, end)

        if result:
            self.findResultAvailable.emit(result, FindPart.CurrentPage)

        # no more lines
        if begin == 0 and end == self.textLineCount():
            return False

        self._findPattern = pattern
        self._findCurPageRange = (begin, end - 1)
        self._findIndex = end  # search from next page
        self._findTimerId = self.startTimer(0)

        return True

    def cancelFind(self):
        if self._findTimerId is not None:
            self.killTimer(self._findTimerId)
            self._findTimerId = None
            self._findPattern = None
            self.findFinished.emit()

    @property
    def selectedText(self):
        return self._cursor.selectedText()

    def copy(self):
        text = self._cursor.selectedText()
        if not text:
            return

        app = ApplicationBase.instance()
        app.trackFeatureUsage("viwer.copy")

        clipboard = QApplication.clipboard()
        # setText() rather than a hand-built QMimeData: the clipboard takes
        # ownership of a QMimeData set with setMimeData(), and shiboken then
        # destroys its Python wrapper while Qt's exit-time cleanup runs — after
        # the interpreter is gone, which segfaults the process on exit.
        clipboard.setText(text)

    @property
    def textCursor(self):
        return self._cursor

    def updateLinkData(self, link, lineNo):
        """ Implement in subclass"""
        pass

    def createContextMenu(self):
        menu = QMenu(self)
        self._acCopy = menu.addAction(
            self.tr("&Copy"),
            self.copy,
            QKeySequence(QKeySequence.Copy))
        self._acCopy.setIcon(QIcon.fromTheme("edit-copy"))
        self._acSelectAll = menu.addAction(
            self.tr("Select &All"),
            self.selectAll,
            QKeySequence(QKeySequence.SelectAll))
        self._acSelectAll.setIcon(QIcon.fromTheme("edit-select-all"))
        menu.addSeparator()
        acFind = menu.addAction(
            self.tr("&Find"),
            self.executeFind,
            QKeySequence(QKeySequence.Find))
        acFind.setIcon(QIcon.fromTheme("edit-find"))
        menu.addSeparator()
        self._acFoldBlock = menu.addAction(
            self.tr("Fold &Block"), self._onFoldBlockTriggered)
        self._acFoldAll = menu.addAction(
            self.tr("Fold All B&locks"), self.foldAllBlocks)
        self._acExpandAll = menu.addAction(
            self.tr("&Expand All Blocks"), self.expandAllBlocks)
        return menu

    @property
    def contextMenu(self):
        if not self._contextMenu:
            self._contextMenu = self.createContextMenu()
        return self._contextMenu

    def updateContextMenu(self, pos):
        self._acCopy.setEnabled(self._cursor.hasSelection())

        blocks = self._blockModel.blocks()
        block = self._blockModel.blockAtAnchor(self._contextLine) \
            if self._contextLine >= 0 else None
        foldable = block is not None and block.endLine > block.startLine
        self._acFoldBlock.setVisible(foldable)
        if foldable:
            self._acFoldBlock.setText(
                self.tr("&Unfold Block") if block.folded
                else self.tr("Fold &Block"))

        hasTopLevel = any(b.isTopLevel() and b.endLine > b.startLine
                          for b in blocks)
        self._acFoldAll.setVisible(hasTopLevel)
        self._acExpandAll.setVisible(hasTopLevel)

    def _onFoldBlockTriggered(self):
        if self._contextLine >= 0:
            self.toggleFoldAt(self._contextLine)

    def drawLineBackground(self, painter, textLine, lineRect):
        pass

    def drawLinesBorder(self, painter, rect):
        pass

    def canDrawLineBorder(self, textLine):
        return False

    def textLineFormatRange(self, textLine):
        return None

    def delayUpdateSettings(self):
        if self._settingsTimer:
            # restart
            self._settingsTimer.start(10)
        else:
            self._settingsTimer = QTimer(self)
            self._settingsTimer.timeout.connect(
                self._onUpdateSettings)
            self._settingsTimer.setSingleShot(True)
            self._settingsTimer.start(10)

    def _linesPerPage(self):
        return int(self.viewport().height() / self._lineHeight)

    def _adjustScrollbars(self):
        vScrollBar = self.verticalScrollBar()
        hScrollBar = self.horizontalScrollBar()
        if not self.hasTextLines():
            vScrollBar.setRange(0, 0)
            hScrollBar.setRange(0, 0)
            return

        hScrollBar.setRange(0, self._maxWidth - self.viewport().width())
        hScrollBar.setPageStep(self.viewport().width())

        viewHeight = self.viewport().height()
        contentHeight = self._blockModel.contentHeight()

        vScrollBar.setRange(0, max(0, contentHeight - viewHeight))
        vScrollBar.setPageStep(viewHeight)

    def _invalidateSelection(self):
        if not self._cursor.hasSelection():
            return

        if self._repaintIfDirty():
            # a change left stale pixels behind the band as well, and a band
            # repaint starting at a moved line top keeps the rows above it
            return

        model = self._blockModel
        begin = self._cursor.beginLine()
        end = self._cursor.endLine()

        value = self.verticalScrollBar().value()
        top = model.lineTop(begin) - value
        height = model.lineBottom(end) - model.lineTop(begin)
        if height <= 0:
            # degenerate selection (e.g. hidden lines): repaint all
            self.viewport().update()
            return

        rect = QRect(0, int(top), self.viewport().width(), int(height))
        # offset for some odd fonts LoL
        offset = int(self.lineHeight / 2)
        rect.adjust(0, -offset, 0, offset)
        self.viewport().update(rect)

    def _selectionFormatRange(self, lineIndex):
        if not self._cursor.within(lineIndex):
            return None

        textLine = self.textLineAt(lineIndex)
        start = 0
        end = len(textLine.text())

        if self._cursor.beginLine() == lineIndex:
            start = self._cursor.beginPos()
        if self._cursor.endLine() == lineIndex:
            end = self._cursor.endPos()

        start = textLine.mapToUtf16(start)
        end = textLine.mapToUtf16(end)

        # select the new line if multiple lines selected
        if lineIndex < self._cursor.endLine():
            end += 1

        fmt = QTextCharFormat()

        def _hasFocus():
            if ApplicationBase.instance().applicationState() != Qt.ApplicationActive:
                return False
            if self.hasFocus():
                return True
            fw = ApplicationBase.instance().focusWidget()
            return fw and self.isAncestorOf(fw)

        if _hasFocus():
            fmt.setBackground(
                QBrush(ApplicationBase.instance().colorSchema().SelFocus))
        else:
            fmt.setBackground(
                QBrush(ApplicationBase.instance().colorSchema().SelNoFocus))

        return createFormatRange(start, end - start, fmt)

    def _findResultFormatRange(self, lineIndex, endLine):
        if not self._highlightFind:
            return None

        key = TextCursor()
        key.moveTo(lineIndex, 0)
        low = bisect.bisect_left(self._highlightFind, key)
        if low >= len(self._highlightFind):
            return None
        if self._highlightFind[low].beginLine() > lineIndex:
            return None

        result = []
        fmt = QTextCharFormat()
        fmt.setBackground(ApplicationBase.instance().colorSchema().FindResult)

        for i in range(low, len(self._highlightFind)):
            r = self._highlightFind[i]
            if r.beginLine() == lineIndex:
                startLine = self.textLineAt(r.beginLine())
                start = startLine.mapToUtf16(r.beginPos())
                end = startLine.mapToUtf16(r.endPos())
                rg = createFormatRange(start, end - start, fmt)
                result.append(rg)
            elif r.beginLine() > lineIndex or r.beginLine() > endLine:
                break

        return result

    def _similarWordRange(self, textLine: TextLine):
        if not self._similarWordPattern:
            return None

        result = []
        fmt = QTextCharFormat()
        fmt.setBackground(ApplicationBase.instance().colorSchema().SimilarWord)

        matches = self._similarWordPattern.globalMatch(textLine.text())
        while matches.hasNext():
            m = matches.next()
            start = m.capturedStart()
            end = m.capturedEnd()
            result.append(createFormatRange(start, end - start, fmt))

        return result

    def _isLetter(self, char):
        if char >= 'a' and char <= 'z':
            return True
        if char >= 'A' and char <= 'Z':
            return True

        if char == '_':
            return True

        if char.isdigit():
            return True

        return False

    def _reloadTextLine(self, textLine):
        if textLine.useBuiltinPatterns:
            textLine.setCustomLinkPatterns(self._bugPatterns)

    def _toFindPattern(self, text, flags):
        exp = text
        exp_flags = re.IGNORECASE

        if not (flags & FindFlags.UseRegExp):
            exp = re.escape(exp)
        if flags & FindFlags.CaseSenitively:
            exp_flags = 0
        if flags & FindFlags.WholeWords:
            exp = r'\b' + exp + r'\b'

        return re.compile(exp, exp_flags)

    def _findInRange(self, pattern, low, high) -> List[TextCursor]:
        result = []
        for i in range(low, high):
            text = self.textLineAt(i).text()
            if not text:
                continue

            iter = pattern.finditer(text)
            for m in iter:
                tc = TextCursor()
                tc.moveTo(i, m.start())
                tc.selectTo(i, m.end())
                result.append(tc)

        return result

    def _shownGeometry(self):
        """Where the painted content and the selection sit now.

        The scroll value alone does not say whether those pixels moved: a line
        that reserves the height it draws grows every line below it, and the
        conversion runs while the document is on screen. Comparing this before
        and after one conversion step tells whether the last paint still
        matches the model.
        """
        if not self.hasTextLines():
            return None

        model = self._blockModel
        value = self.verticalScrollBar().value()
        first = self.firstVisibleLine()
        last = model.lineAt(value + self.viewport().height())
        band = None
        if self._cursor.hasSelection():
            band = (model.lineTop(self._cursor.beginLine()) - value,
                    model.lineBottom(self._cursor.endLine()) - value)
        return (first, model.lineTop(first) - value,
                last, model.lineTop(last) - value, band)

    def markDirty(self):
        """Remember that the pixels of the last paint are stale.

        Painting again is deferred to whoever repaints next, so a change that
        happens many times in a row (a conversion step reserving a line
        height, say) asks for one repaint instead of one per change.
        """
        self._dirty = True

    def _repaintIfDirty(self):
        """Repaint the whole viewport when a change left it stale."""
        if not self._dirty:
            return False

        self._dirty = False
        self.viewport().update()
        return True

    def _keepContentStill(self, delta):
        """Scroll by `delta` so the visible content stays where it is.

        Reserving the height a line draws grows every line below it, and the
        conversion runs while the document is on screen: without this the
        content slides out from under the pointer, and a running selection
        repaints a band that moves with it.
        """
        if delta == 0:
            return

        vbar = self.verticalScrollBar()
        vbar.setValue(max(vbar.minimum(),
                          min(vbar.maximum(), vbar.value() + delta)))

    def _onConvertEvent(self):
        # wait for more text lines
        if self._inReading and self._convertIndex >= self.textLineCount():
            return

        viewHeight = self.viewport().height()
        needAdjust = self.verticalScrollBar().maximum() < \
            max(0, self._blockModel.contentHeight() - viewHeight)
        heightReserved = False
        reservedAbove = 0
        anchor = self.firstVisibleLine() if self.hasTextLines() else None
        scrollValue = self.verticalScrollBar().value()
        # a change that already left the pixels stale needs no second look:
        # measuring again would only repeat the work
        dirtyBefore = self._dirty
        shown = None if dirtyBefore else self._shownGeometry()

        # Only one new TextLine is built per event so that a huge document
        # cannot block the event loop, but lines that are built already
        # (painted, or built before an insertion moved them down) are
        # re-scanned in bulk: after a rewind they would otherwise cost one
        # event-loop turn each.
        scanned = 0
        built = False
        while not built and \
                self._convertIndex < self.textLineCount() and \
                scanned < _MAX_RESCAN_PER_EVENT:
            lineNo = self._convertIndex
            self._convertIndex += 1
            textLine = self._textLines.get(lineNo)
            if textLine is None:
                textLine = self.textLineAt(lineNo)
                built = True
            else:
                scanned += 1

            if textLine is not None:
                width = textLine.boundingRect().width()
                if width > self._maxWidth:
                    self._maxWidth = width
                    needAdjust = True
                # measuring here keeps reserving heights off the paint path,
                # and the layout this needs is the one boundingRect just built
                if not textLine.wrap():
                    oldHeight = self._blockModel.lineHeight(lineNo)
                    if self._reserveDrawnHeight(lineNo, textLine):
                        heightReserved = True
                        if anchor is not None and lineNo < anchor:
                            # every line below this one moves down
                            reservedAbove += self._blockModel.lineHeight(lineNo) \
                                - oldHeight

        if not self._inReading and self._convertIndex >= self.textLineCount():
            self.killTimer(self._convertTimerId)
            self._convertTimerId = None
            self._convertIndex = 0

        if needAdjust:
            self._adjustScrollbars()
            self.ensureCursorVisible(True)
        elif heightReserved:
            # a reserved height only moves the scroll range, not the caret
            self._adjustScrollbars()

        if self.verticalScrollBar().value() == scrollValue:
            self._keepContentStill(reservedAbove)

        if not dirtyBefore and self._shownGeometry() != shown:
            # the content moved under the last paint, the selected band
            # included. Repainting here would repaint the viewport on every
            # conversion event, so only mark it and let the next repaint cover
            # the whole area.
            self.markDirty()

        if self._convertTimerId is None:
            # the document is done: paint what the conversion moved
            self._repaintIfDirty()

    def _onUpdateSettings(self):
        oldFont = self._font
        self.reloadSettings()
        fontChanged = self._font != oldFont

        if self._settingsTimer:
            self._settingsTimer.disconnect(self)
            self._settingsTimer = None

        # TODO: move to background
        for lineNo, line in self._textLines.items():
            self._reloadTextLine(line)
            # a new font draws rows of a different height: reserve it here,
            # where the lines are re-fonted, instead of from the paint path
            if fontChanged:
                self._reserveLineHeight(lineNo, line)

        self._adjustScrollbars()
        self.viewport().update()

    def _onFindEvent(self):
        low, high = self._findCurPageRange
        if self._findIndex > high:
            findPart = FindPart.AfterCurPage
            # Search from beginning
            if self._findIndex == self.textLineCount():
                self._findIndex = 0
                findPart = FindPart.BeforeCurPage
        else:
            findPart = FindPart.BeforeCurPage

        assert (self._findIndex < low or high < self._findIndex)

        begin = self._findIndex
        end = begin + 1000
        pattern = self._findPattern
        if findPart == FindPart.AfterCurPage:
            if end >= self.textLineCount():
                end = self.textLineCount()
        else:
            if end >= low:
                end = low

        self._findIndex = end

        result = self._findInRange(pattern, begin, end)
        if result:
            self.findResultAvailable.emit(result, findPart)

        if findPart == FindPart.AfterCurPage:
            if low == 0 and self._findIndex == self.textLineCount():
                self.cancelFind()
        else:
            if self._findIndex == low:
                self.cancelFind()

    def paintEvent(self, event):
        if not self.hasTextLines():
            return

        painter = QPainter(self.viewport())
        eventRect = event.rect()
        model = self._blockModel
        scrollValue = self.verticalScrollBar().value()

        if eventRect.isValid():
            startLine = model.lineAt(scrollValue + eventRect.top())
            endLine = model.lineAt(scrollValue + eventRect.bottom()) + 1
        else:
            startLine = self.firstVisibleLine()
            endLine = startLine + self._linesPerPage() + 1
        endLine = min(self.textLineCount(), endLine)

        offset = self.contentOffset()
        y = model.lineTop(startLine) - scrollValue
        viewportRect = self.viewport().rect()
        gutter = self._gutterWidth

        painter.setClipRect(eventRect)
        painter.setFont(self._font)

        # content must not slide under the fold-indicator strip
        clipRg = QRectF(eventRect)
        if gutter:
            clipRg.setLeft(max(clipRg.left(), gutter))

        highlightLineBg = ApplicationBase.instance().colorSchema().HighlightLineBg
        foldColor = ApplicationBase.instance().colorSchema().Whitespace

        borderStartLine = -1
        borderRect = QRectF()
        for i in range(startLine, endLine):
            height = model.lineHeight(i)
            if height <= 0:
                # folded away: occupies no space
                continue

            textLine = self.textLineAt(i)
            # wrapped rows are laid out to the viewport width and must
            # not drift with horizontal scrolling; everything starts
            # right of the fold gutter
            drawX = gutter + (0.0 if textLine.wrap() else offset.x())

            br = textLine.boundingRect()
            r = br.translated(drawX, y)

            def lineRect():
                fr = QRectF(br)
                fr.moveTop(fr.top() + r.top())
                fr.setLeft(gutter)
                fr.setRight(viewportRect.width())
                return fr

            if i in self._highlightLines:
                painter.fillRect(lineRect(), highlightLineBg)
            else:
                self.drawLineBackground(painter, textLine, lineRect())

            # TODO: move to subclass???
            if self.canDrawLineBorder(textLine):
                if borderStartLine == -1:
                    borderStartLine = i
                    borderRect = lineRect()
                else:
                    borderRect.setBottom(lineRect().bottom())
            elif borderStartLine != -1:
                self.drawLinesBorder(painter, borderRect)
                borderStartLine = -1
                borderRect = QRectF()

            formats = []

            similarWordRg = self._similarWordRange(textLine)
            if similarWordRg:
                formats.extend(similarWordRg)

            # find result
            findRg = self._findResultFormatRange(i, endLine)
            if findRg:
                formats.extend(findRg)

            # TextLine format
            textLineRg = self.textLineFormatRange(textLine)
            if textLineRg:
                formats.extend(textLineRg)

            # selection
            selectionRg = self._selectionFormatRange(i)
            if selectionRg:
                formats.append(selectionRg)

            textLine.draw(painter, QPointF(drawX, y), formats, clipRg)

            # fold affordances on block anchor lines; the painter state is
            # restored because the indicator's pen and brush would otherwise
            # leak into every following line that has no explicit text format
            if gutter:
                block = model.blockAtAnchor(i)
                if block is not None and block.endLine > block.startLine:
                    painter.save()
                    self._drawFoldIndicator(
                        painter, QRectF(0, y, gutter, height), block.folded,
                        foldColor)
                    if block.folded:
                        rows = textLine.visualLineCount()
                        chipX = drawX + textLine.rowWidth(rows - 1) + 6
                        chipY = y + (rows - 1) * self._lineHeight
                        if chipX + 12 <= viewportRect.width():
                            painter.setPen(foldColor)
                            painter.drawText(
                                QRectF(chipX, chipY, 12, self._lineHeight),
                                int(Qt.AlignLeft | Qt.AlignVCenter),
                                "\u2026")
                    painter.restore()

            y += height

            if y > viewportRect.height():
                break

        if borderStartLine != -1:
            self.drawLinesBorder(painter, borderRect)

    def resizeEvent(self, event):
        self._reflowWrappedLines()
        self._adjustScrollbars()

    def showEvent(self, event):
        # the viewport only syncs its geometry once shown; wrap width
        # may be stale if content was appended while hidden
        super().showEvent(event)
        self._reflowWrappedLines()
        self._adjustScrollbars()
        self.viewport().update()

    def mousePressEvent(self, event: QMouseEvent):
        self._hideHoverTooltip()
        if event.button() != Qt.LeftButton:
            return
        if not self.hasTextLines():
            return

        self._clickOnLink = self._link is not None
        self._invalidateSelection()

        # FIXME: delay a while to avoid clearing by double click
        # Qt.MouseEventCreatedDoubleClick flag doesn't help
        if self._similarWordPattern is not None:
            self._similarWordPattern = None
            self.viewport().update()

        textLine = self.textLineForPos(event.position())
        if not textLine:
            return

        if event.position().x() < self._gutterWidth:
            # fold strip: only anchor lines respond, and only on release
            self._clickOnLink = False
            lineNo = textLine.lineNo()
            self._pressOnGutter = True
            self._pressFoldLine = lineNo if self.canFoldAt(lineNo) \
                else None
            return

        tripleClick = False
        if self._clickTimer.isValid():
            tripleClick = not self._clickTimer.hasExpired(
                QApplication.doubleClickInterval())
            self._clickTimer.invalidate()

        if tripleClick:
            self._cursor.moveTo(textLine.lineNo(), 0)
            self._cursor.selectTo(textLine.lineNo(), len(textLine.text()))
            self._invalidateSelection()
            self._maybeEmitSelectionChanged()
        else:
            offset = self._hitOffsetForPos(textLine, event.position())
            self._cursor.moveTo(textLine.lineNo(), offset)
            self._maybeEmitSelectionChanged()

    def mouseReleaseEvent(self, event: QMouseEvent):
        if event.source() == Qt.MouseEventNotSynthesized and \
                self._autoScrollTimer.isActive():
            self._autoScrollTimer.stop()

        if event.button() != Qt.LeftButton:
            return

        if self._pressOnGutter:
            # gutter press/drag: toggle only on a clean click on the
            # same anchor line, never after a drag; other gutter clicks
            # are swallowed
            lineNo = self._pressFoldLine
            self._pressFoldLine = None
            self._pressOnGutter = False
            textLine = self.textLineForPos(event.position())
            if lineNo is not None and textLine is not None and \
                    textLine.lineNo() == lineNo:
                self.toggleFoldAt(lineNo)
                self._maybeEmitSelectionChanged()
                self.textLineClicked.emit(textLine)
            return

        if self._link and self._clickOnLink:
            self.linkActivated.emit(self._link)

        self._clickOnLink = False
        if not self.hasTextLines() or \
                self._cursor.hasSelection():
            self._maybeEmitSelectionChanged()
            return

        textLine = self.textLineForPos(event.position())
        if not textLine:
            return

        if not self._cursor.hasSelection() and \
                self._isOverFoldChip(textLine, event.position()):
            # chip click expands the folded block
            self.toggleFoldAt(textLine.lineNo())

        self.textLineClicked.emit(textLine)
        self._maybeEmitSelectionChanged()

    def mouseDoubleClickEvent(self, event: QMouseEvent):
        self._hideHoverTooltip()
        if event.button() != Qt.LeftButton:
            return
        if not self.hasTextLines():
            return
        if event.position().x() < self._gutterWidth:
            return

        textLine = self.textLineForPos(event.position())
        if textLine is not None:
            doubleClickAt = getattr(textLine, "doubleClickAt", None)
            if doubleClickAt is not None and \
                    doubleClickAt(self._linePos(textLine, event.position())):
                return

        self._clickTimer.restart()
        self._invalidateSelection()
        self._cursor.clear()
        self._maybeEmitSelectionChanged()

        if not textLine:
            return

        offset = self._hitOffsetForPos(textLine, event.position())
        begin = offset
        end = offset

        # find the word
        isWord = False
        content = textLine.text()
        if offset < len(content) and self._isLetter(content[offset]):
            isWord = True
            for i in range(offset - 1, -1, -1):
                if self._isLetter(content[i]):
                    begin = i
                    continue
                break

            for i in range(offset + 1, len(content)):
                if self._isLetter(content[i]):
                    end = i
                    continue
                break

        end += 1
        word = content[begin:end]
        referWordPattern = None
        if word:
            self._cursor.moveTo(textLine.lineNo(), begin)
            self._cursor.selectTo(textLine.lineNo(), end)
            self._invalidateSelection()
            self._maybeEmitSelectionChanged()

            word = word.strip()
            if word:
                referWordPattern = QRegularExpression(r"\b{}\b".format(
                    word)) if isWord else QRegularExpression(r"{}".format(re.escape(word)))
        if self._similarWordPattern != referWordPattern:
            self._similarWordPattern = referWordPattern
            self.viewport().update()

    def mouseMoveEvent(self, event: QMouseEvent):
        if self._clickTimer.isValid():
            self._clickTimer.invalidate()

        self._clickOnLink = False
        self._link = None
        if event.buttons() != Qt.NoButton:
            self._hideHoverTooltip()
        if not self.hasTextLines():
            self._hideHoverTooltip()
            return
        if self._pressOnGutter:
            # press started in the fold strip: no caret, no drag select
            self._hideHoverTooltip()
            return

        pos = event.position().toPoint()
        textLine = self.textLineForPos(pos)
        if not textLine:
            self._hideHoverTooltip()
            return

        if event.buttons() == Qt.NoButton:
            hoverInfo = self._hoverInfoForLine(textLine, pos)
            if hoverInfo is not None:
                tooltip, cursorShape = hoverInfo
                self._updateHoverTooltip(
                    textLine, tooltip, event.globalPosition().toPoint())
                self.viewport().setCursor(cursorShape)
                return

        self._hideHoverTooltip()
        offset = self._hitOffsetForPos(textLine, pos)
        if event.buttons() == Qt.LeftButton:
            self._invalidateSelection()

            n = textLine.lineNo()
            self._cursor.selectTo(n, offset)

            self._invalidateSelection()

            self._maybeEmitSelectionChanged()

            if event.source() == Qt.MouseEventNotSynthesized:
                visibleRect = self.viewport().rect()
                if visibleRect.contains(pos):
                    self._autoScrollTimer.stop()
                elif not self._autoScrollTimer.isActive():
                    self._autoScrollTimer.start(100, self)
        elif event.buttons() == Qt.NoButton:
            x = pos.x() - self._gutterWidth
            if not textLine.wrap():
                x += self.horizontalScrollBar().value()
            if textLine.boundingRect().right() >= x:
                self._link = textLine.hitTest(offset)
                if self._link:
                    self.updateLinkData(self._link, textLine.lineNo())

        foldTip = None
        if self.canFoldAt(textLine.lineNo()) and (
                pos.x() < self._gutterWidth
                or self._isOverFoldChip(textLine, pos)):
            foldTip = self.foldTipForLine(textLine.lineNo())
        if foldTip:
            QToolTip.showText(event.globalPosition().toPoint(), foldTip)
        else:
            QToolTip.hideText()

        cursorShape = Qt.PointingHandCursor if (
            self._link or foldTip) else Qt.IBeamCursor
        self.viewport().setCursor(cursorShape)

    def _updateHoverTooltip(self, textLine, tooltip, globalPos):
        if not tooltip:
            self._hideHoverTooltip()
            return

        self._hoverTooltipPos = globalPos
        if textLine is self._hoverTooltipLine and \
                tooltip == self._hoverTooltipText:
            if not self._hoverTooltipShown and \
                    not self._hoverTooltipTimer.isActive():
                self._hoverTooltipTimer.start(_HOVER_TOOLTIP_DELAY)
            return

        self._hideHoverTooltip()
        self._hoverTooltipLine = textLine
        self._hoverTooltipText = tooltip
        self._hoverTooltipPos = globalPos
        self._hoverTooltipTimer.start(_HOVER_TOOLTIP_DELAY)

    def _showHoverTooltip(self):
        if self._hoverTooltipLine is None or not self._hoverTooltipText:
            return
        QToolTip.showText(self._hoverTooltipPos, self._hoverTooltipText)
        self._hoverTooltipShown = True

    def _hideHoverTooltip(self):
        if self._hoverTooltipTimer.isActive():
            self._hoverTooltipTimer.stop()
        if self._hoverTooltipShown:
            QToolTip.hideText()
            self._hoverTooltipShown = False
        self._hoverTooltipLine = None
        self._hoverTooltipText = ""

    def _hoverInfoForLine(self, textLine, pos):
        hoverInfo = getattr(textLine, "hoverInfo", None)
        if hoverInfo is None:
            return None

        return hoverInfo(self._linePos(textLine, pos))

    def _linePos(self, textLine, pos):
        x = pos.x() - self._gutterWidth
        if not textLine.wrap():
            x += self.horizontalScrollBar().value()
        y = pos.y() - (self.lineTop(textLine.lineNo()) -
                       self.verticalScrollBar().value())
        return QPointF(x, y)

    def contextMenuEvent(self, event):
        viewportPos = self.viewport().mapFromParent(event.pos())
        self._contextLine = self.textRowForPos(viewportPos)
        menu = self.contextMenu
        self.updateContextMenu(event.pos())
        menu.exec(event.globalPos())

    def keyPressEvent(self, event):
        if event.matches(QKeySequence.Copy):
            self.copy()
        elif event.matches(QKeySequence.SelectAll):
            self.selectAll()
        elif event.matches(QKeySequence.MoveToStartOfDocument):
            self.verticalScrollBar().triggerAction(
                QScrollBar.SliderToMinimum)
        elif event.matches(QKeySequence.MoveToEndOfDocument):
            self.verticalScrollBar().triggerAction(
                QScrollBar.SliderToMaximum)
        elif event.matches(QKeySequence.MoveToPreviousPage):
            self.verticalScrollBar().triggerAction(
                QScrollBar.SliderPageStepSub)
        elif event.matches(QKeySequence.MoveToNextPage):
            self.verticalScrollBar().triggerAction(
                QScrollBar.SliderPageStepAdd)
        elif event.matches(QKeySequence.StandardKey.SelectNextChar):
            self._cursor.selectNextChar()
            self.ensureSelectionVisible()
            self.viewport().update()
            self._maybeEmitSelectionChanged()
        elif event.matches(QKeySequence.StandardKey.SelectPreviousChar):
            self._cursor.selectPreviousChar()
            self.ensureSelectionVisible()
            self.viewport().update()
            self._maybeEmitSelectionChanged()
        elif event.matches(QKeySequence.StandardKey.SelectNextLine):
            self._cursor.selectNextLine()
            self.ensureSelectionVisible()
            self.viewport().update()
            self._maybeEmitSelectionChanged()
        elif event.matches(QKeySequence.StandardKey.SelectPreviousLine):
            self._cursor.selectPreviousLine()
            self.ensureSelectionVisible()
            self.viewport().update()
            self._maybeEmitSelectionChanged()
        elif event.matches(QKeySequence.StandardKey.Find):
            self.executeFind()
        else:
            super().keyPressEvent(event)

    def timerEvent(self, event):
        id = event.timerId()
        if id == self._convertTimerId:
            self._onConvertEvent()
        elif id == self._findTimerId:
            self._onFindEvent()
        elif id == self._autoScrollTimer.timerId():
            self._handleAutoScroll()

    def _handleAutoScroll(self):
        visible = self.viewport().rect()
        pos = QPoint()

        globalPos = QCursor.pos()
        pos = self.viewport().mapFromGlobal(globalPos)
        topPos = self.viewport().mapTo(self.topLevelWidget(), pos)
        ev = QMouseEvent(QEvent.MouseMove, pos, topPos, globalPos,
                         Qt.LeftButton, Qt.LeftButton, ApplicationBase.instance().keyboardModifiers())
        self.mouseMoveEvent(ev)

        deltaY = max(pos.y() - visible.top(), visible.bottom() -
                     pos.y()) - visible.height()
        deltaX = max(pos.x() - visible.left(),
                     visible.right() - pos.x()) - visible.width()
        delta = max(deltaX, deltaY)
        if delta >= 0:
            if delta < 7:
                delta = 7
            timeout = 4900 / (delta * delta)
            self._autoScrollTimer.start(timeout, self)

            if deltaY > 0:
                vbar = self.verticalScrollBar()
                vbar.triggerAction(QAbstractSlider.SliderSingleStepSub if pos.y(
                ) < visible.center().y() else QAbstractSlider.SliderSingleStepAdd)
            if deltaX > 0:
                hbar = self.horizontalScrollBar()
                hbar.triggerAction(QAbstractSlider.SliderSingleStepSub if pos.x(
                ) < visible.center().x() else QAbstractSlider.SliderSingleStepAdd)

    def event(self, evt):
        if evt.type() == QEvent.PaletteChange:
            self._onColorSchemeChanged()

        return super().event(evt)

    def _onColorSchemeChanged(self):
        for _, line in self._textLines.items():
            line.reapplyColorTheme()

        self.viewport().update()

    def setTextMargins(self, margin):
        self.setViewportMargins(margin, margin, margin, margin)

    def textMargins(self):
        return self.viewportMargins().left()

    def changeEvent(self, event):
        if event.type() == QEvent.ActivationChange:
            if not self.isActiveWindow():
                self._autoScrollTimer.stop()

    def eventFilter(self, obj, event):
        if obj is self.viewport():
            if event.type() == QEvent.Resize:
                self._adjustScrollbars()
            elif event.type() in (QEvent.Leave, QEvent.Hide, QEvent.Wheel):
                self._hideHoverTooltip()
        return super().eventFilter(obj, event)

    def executeFind(self):
        if not self._findWidget:
            self._findWidget = FindWidget(self.viewport(), self)
            self._findWidget.find.connect(self._onFind)
            self._findWidget.cursorChanged.connect(
                self._onFindCursorChanged)
            self._findWidget.afterHidden.connect(
                self._onFindHidden)
            self.findFinished.connect(
                self._findWidget.findFinished)

        text = self.selectedText
        if text:
            # first line only
            text = text.lstrip('\n')
            index = text.find('\n')
            if index != -1:
                text = text[:index]
            self._findWidget.setText(text)
        self._findWidget.showAnimate()

    def _onFind(self, text, flags):
        self._findWidget.updateFindResult([])
        self.highlightFindResult([])

        if self.textLineCount() > 3000:
            self.curIndexFound = False
            if self.findAllAsync(text, flags):
                self._findWidget.findStarted()
        else:
            findResult = self.findAll(text, flags)
            if findResult:
                self._onFindResultAvailable(findResult, FindPart.All)

    def _onFindCursorChanged(self, cursor):
        self.select(cursor)

    def _onFindHidden(self):
        self.highlightFindResult([])
        self.cancelFind()

    def _onFindResultAvailable(self, result, findPart):
        curFindIndex = 0 if findPart == FindPart.All else -1

        if findPart in [FindPart.CurrentPage, FindPart.All]:
            textCursor = self.textCursor
            if textCursor.isValid() and textCursor.hasSelection() \
                    and not textCursor.hasMultiLines():
                for i in range(0, len(result)):
                    r = result[i]
                    if r == textCursor:
                        curFindIndex = i
                        break
            else:
                curFindIndex = 0
        elif not self.curIndexFound:
            curFindIndex = 0

        if curFindIndex >= 0:
            self.curIndexFound = True

        self.highlightFindResult(result, findPart)
        if curFindIndex >= 0:
            self.select(result[curFindIndex])

        if self._findWidget:
            self._findWidget.updateFindResult(result, curFindIndex, findPart)

    def closeFindWidget(self):
        if self._findWidget and self._findWidget.isVisible():
            self._findWidget.hideAnimate()
            return True
        return False

    def canFindNext(self):
        if not self._findWidget:
            return False
        return self._findWidget.isVisible() and self._findWidget.canFindNext()

    def canFindPrevious(self):
        if not self._findWidget:
            return False
        return self._findWidget.isVisible() and self._findWidget.canFindPrevious()

    def findNext(self):
        if self._findWidget:
            self._findWidget.findNext()

    def findPrevious(self):
        if self._findWidget:
            self._findWidget.findPrevious()

    @property
    def findWidget(self):
        return self._findWidget
