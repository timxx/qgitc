# -*- coding: utf-8 -*-

from PySide6.QtCore import QRect, Qt, Signal
from PySide6.QtGui import QPainter, QPen

from qgitc.applicationbase import ApplicationBase
from qgitc.blameline import BlameLine
from qgitc.common import decodeFileData
from qgitc.events import BlameEvent, ShowCommitEvent
from qgitc.revisionpanel import RevisionPanel
from qgitc.sourceviewer import SourceViewer


class BlameSourceViewer(SourceViewer):

    revisionActivated = Signal(BlameLine)
    currentLineChanged = Signal(int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setPanel(RevisionPanel(self))

        self._panel.revisionActivated.connect(
            self.revisionActivated)
        self._panel.linkActivated.connect(
            self.linkActivated)

        self._curIndexForMenu = -1
        self._preferEncoding = "utf-8"
        self._detected = False
        self.repoDir: str = None

    def clear(self):
        super().clear()
        self._panel.clear()
        self._detected = False

    def beginReading(self):
        super().beginReading()
        self._panel.beginReading()

    def endReading(self):
        super().endReading()
        self._panel.endReading()

    def toTextLine(self, data):
        if not self._detected:
            self._preferEncoding = self._detectEncoding(data)
            self._detected = True

        text, encoding = decodeFileData(data, self._preferEncoding)
        if encoding:
            self._preferEncoding = encoding
        return super().toTextLine(text)

    def createContextMenu(self):
        menu = super().createContextMenu()
        menu.addSeparator()
        menu.addAction(
            self.tr("Show commit log"),
            self._onMenuShowCommitLog)
        self._acBlamePrev = menu.addAction(
            self.tr("Blame previous commit"),
            self._onMenuBlamePrevCommit)
        return menu

    def updateContextMenu(self, pos):
        super().updateContextMenu(pos)

        enabled = False
        textLine = self.textLineForPos(pos)
        if textLine:
            self._curIndexForMenu = textLine.lineNo()
            rev = self._panel.revisions[textLine.lineNo()]
            enabled = rev.previous is not None
        else:
            self._curIndexForMenu = -1
        self._acBlamePrev.setEnabled(enabled)

    def appendBlameLines(self, lines):
        texts = []
        for line in lines:
            texts.append(line.text)
            # to save memory as revision panel no need text
            line.text = None

        self._panel.appendRevisions(lines)
        self.appendLines(texts)

    def _onMenuShowCommitLog(self):
        if self._curIndexForMenu == -1:
            return

        rev = self._panel.revisions[self._curIndexForMenu]
        event = ShowCommitEvent(rev.sha1, self.repoDir)
        ApplicationBase.instance().postEvent(ApplicationBase.instance(), event)

    def _onMenuBlamePrevCommit(self):
        if self._curIndexForMenu == -1:
            return

        rev = self._panel.revisions[self._curIndexForMenu]
        if rev.previous:
            pass

        file = self._panel.getFileBySHA1(rev.previous)
        event = BlameEvent(file, rev.previous, rev.oldLineNo, self.repoDir)
        ApplicationBase.instance().postEvent(ApplicationBase.instance(), event)

    def _lineRect(self, lineNo):
        offset = self.contentOffset()
        # the target line's own pixel top: a line may span several
        # visual rows (word wrap) and folded blocks collapse lines
        offset.setY(self._blockModel.lineTop(lineNo) -
                    self.verticalScrollBar().value())

        textLine = self.textLineAt(lineNo)
        if textLine is None:
            return QRect()
        lineRect = textLine.boundingRect()
        lineRect.translate(offset)
        lineRect.setRight(self.viewport().rect().width()
                          - offset.x()
                          - 1)

        return lineRect.toRect()

    def _detectEncoding(self, data):
        if len(data) < 4:
            return "utf-8"

        b1 = data[0]
        b2 = data[1]
        b3 = data[2]
        b4 = data[3]
        if b1 == 0xFE and b2 == 0xFF:
            return "utf-16be"
        elif b1 == 0xFF and b2 == 0xFE:
            return "utf-16le"
        elif b1 == 0xEF and b2 == 0xBB and b3 == 0xBF:
            return "utf-8"
        elif b1 == 0x00 and b2 == 0x00 and b3 == 0xFE and b4 == 0xFF:
            return "utf-32be"
        elif b1 == 0xFF and b2 == 0xFE and b3 == 0x00 and b4 == 0x00:
            return "utf-32le"

        return "utf-8"

    def mousePressEvent(self, event):
        oldLine = self._cursor.beginLine()
        super().mousePressEvent(event)
        if not self._cursor.isValid():
            return
        if self._cursor.hasSelection():
            return

        newLine = self._cursor.endLine()
        if newLine == oldLine:
            return
        r = self._lineRect(oldLine)
        # if line contains invalid char
        # offset <= 2 is not working as the paintEvent rect
        # is not high enough for repaint
        # even if the update rect seems OK LoL
        offset = 3
        self.viewport().update(r.adjusted(-offset, -offset, offset, offset))
        r = self._lineRect(newLine)
        offset = 1
        self.viewport().update(r.adjusted(-offset, -offset, offset, offset))

        self.currentLineChanged.emit(newLine)

    def _cursorRect(self):
        """The box around the current line, kept inside the viewport.

        The current line is often the partly visible one at the bottom:
        its rect runs past the viewport there, so drawing it as is drops
        the bottom edge and the box looks open.
        """
        if not self._cursor.isValid() or self._cursor.hasSelection():
            return QRect()

        lineRect = self._lineRect(self._cursor.beginLine())
        if not lineRect.isValid():
            return QRect()

        rect = lineRect.adjusted(1, 0, 0, 0)
        # drawRect() paints the bottom edge one row below the rect's last
        # row, so the rect has to stop there to keep that edge visible
        viewportHeight = self.viewport().height()
        if rect.top() + rect.height() > viewportHeight - 1:
            rect.setHeight(max(1, viewportHeight - 1 - rect.top()))

        return rect.intersected(self.viewport().rect())

    def paintEvent(self, event):
        super().paintEvent(event)
        lineRect = self._cursorRect()
        if not lineRect.isValid():
            return

        painter = QPainter(self.viewport())
        pen = QPen(Qt.gray)
        pen.setCosmetic(True)
        painter.setPen(pen)
        painter.drawRect(lineRect)
