# -*- coding: utf-8 -*-

import os
from dataclasses import dataclass
from typing import List, Optional

from PySide6.QtCore import (
    QBuffer,
    QCoreApplication,
    QIODevice,
    QObject,
    QPoint,
    QRectF,
    QRunnable,
    QSize,
    Qt,
    QThreadPool,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QFontMetrics,
    QGuiApplication,
    QImage,
    QImageReader,
    QPainter,
    QPalette,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import (
    QDialog,
    QFrame,
    QLabel,
    QMessageBox,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from qgitc.common import logger
from qgitc.gitutils import Git
from qgitc.textline import TextLine

# Files whose content is an image, by extension. A textconv driver may still
# turn one into a textual diff; in that case there is no "Binary files" line
# and the image line is not installed.
IMAGE_SUFFIXES = {
    ".png", ".jpg", ".jpeg", ".jpe", ".jfif", ".gif", ".bmp", ".webp",
    ".ico", ".tif", ".tiff", ".svg", ".avif",
}

# A single image is read into memory, so bound it before git hands it over.
MAX_IMAGE_BYTES = 32 * 1024 * 1024
# Decode large images down to this longest side; the display never needs more.
MAX_DECODE_DIMENSION = 2048

# The viewer paints an image line inside one content width. Keep the same
# padding as the caption row so the two panes line up with the text above.
_LINE_PADDING = 6
_PANE_GAP = 8

# The image is fitted into the pane, never enlarged: a small image stays
# crisp, and a big one still fits the viewport.
_MAX_VIEWPORT_RATIO = 0.65

# The detail window opens at the image's original size, bounded by a share of
# the screen so it stays manageable; the rest is one scroll away.
_PREVIEW_MIN_WIDTH = 400
_PREVIEW_MIN_HEIGHT = 300
_PREVIEW_SCREEN_RATIO = 0.85


def isImagePath(path: str) -> bool:
    if not path:
        return False
    return os.path.splitext(path)[1].lower() in IMAGE_SUFFIXES


@dataclass
class ImageRequest:
    """Everything needed to read the old/new side of one image section.

    All values are snapshotted when the section closes: the fetcher may
    already be moving on to the next sub-commit by the time the images are
    read on a worker thread.
    """

    sha1: Optional[str]
    cwd: str
    revPath: str
    localPath: str
    oldRevPath: str = ""
    isAdded: bool = False
    isDeleted: bool = False

    def __post_init__(self):
        if not self.oldRevPath:
            self.oldRevPath = self.revPath


@dataclass
class ImagePair:
    oldImage: Optional[QImage] = None
    newImage: Optional[QImage] = None
    oldSize: Optional[QSize] = None
    newSize: Optional[QSize] = None
    oldError: str = ""
    newError: str = ""
    error: str = ""


class _ImageTooLarge(Exception):
    pass


def _readGitBlob(cwd: str, rev: str, revPath: str) -> Optional[bytes]:
    process = Git.run(["cat-file", "-s", rev], repoDir=cwd)
    data, _ = process.communicate()
    if not data:
        return None
    try:
        size = int(data.strip())
    except ValueError:
        return None
    if size > MAX_IMAGE_BYTES:
        raise _ImageTooLarge()

    # The blob may be a pointer instead of the image itself (for example a
    # Git LFS pointer); ask Git to run the path's filters so we get the same
    # bytes a checkout would produce.
    process = Git.run(["cat-file", "--filters", "--path=" + revPath, rev],
                      repoDir=cwd)
    data, error = process.communicate()
    if process.returncode == 0 and data is not None:
        if len(data) > MAX_IMAGE_BYTES:
            raise _ImageTooLarge()
        return data

    # A missing filter driver or an older Git cannot smudge the blob; keep
    # the raw bytes so the caller still reports the decode failure.
    logger.warning("Failed to apply filters to %s: %s", rev,
                   (error or b"").decode("utf-8", errors="replace").strip())
    process = Git.run(["cat-file", "-p", rev], repoDir=cwd)
    data, _ = process.communicate()
    if data is None:
        return None
    if len(data) > MAX_IMAGE_BYTES:
        raise _ImageTooLarge()
    return data


def _readLocalFile(path: str) -> Optional[bytes]:
    if not os.path.isfile(path):
        return None
    if os.path.getsize(path) > MAX_IMAGE_BYTES:
        raise _ImageTooLarge()
    with open(path, "rb") as f:
        return f.read()


def _splitRevisionRange(rev: Optional[str]):
    if not rev or "..." in rev:
        return None
    left, separator, right = rev.partition("..")
    if not separator or not left or not right or ".." in right:
        return None
    return left, right


def _readOldSide(request: ImageRequest) -> Optional[bytes]:
    if request.sha1 is None:
        # Untracked file: there is no old side.
        return None
    if request.sha1 == Git.LUC_SHA1:
        # Unstaged change: compare the index against the work tree.
        return _readGitBlob(request.cwd, ":" + request.oldRevPath,
                            request.oldRevPath)
    if request.sha1 == Git.LCC_SHA1:
        # Staged change: compare HEAD against the index.
        oldRev = Git.headTree(request.cwd)
        if not oldRev or oldRev == Git.EMPTY_TREE:
            return None
        return _readGitBlob(request.cwd, oldRev + ":" + request.oldRevPath,
                            request.oldRevPath)

    revisionRange = _splitRevisionRange(request.sha1)
    if revisionRange:
        # Revision range (e.g. a branch diff): the old side is its start.
        return _readGitBlob(request.cwd,
                            revisionRange[0] + ":" + request.oldRevPath,
                            request.oldRevPath)

    # A normal commit is compared with its first parent. For a root commit
    # the revision does not resolve and the old side is simply absent.
    return _readGitBlob(request.cwd,
                        request.sha1 + "^:" + request.oldRevPath,
                        request.oldRevPath)


def _readNewSide(request: ImageRequest) -> Optional[bytes]:
    if request.sha1 is None or request.sha1 == Git.LUC_SHA1:
        return _readLocalFile(request.localPath)
    if request.sha1 == Git.LCC_SHA1:
        return _readGitBlob(request.cwd, ":" + request.revPath,
                            request.revPath)
    revisionRange = _splitRevisionRange(request.sha1)
    if revisionRange:
        # Revision range (e.g. a branch diff): the new side is its end.
        return _readGitBlob(request.cwd,
                            revisionRange[1] + ":" + request.revPath,
                            request.revPath)
    return _readGitBlob(request.cwd, request.sha1 + ":" + request.revPath,
                        request.revPath)


def _decodeImage(data: bytes,
                 maxDimension: Optional[int] = MAX_DECODE_DIMENSION):
    """Decode bytes into a QImage bounded by maxDimension.

    Returns (image, originalSize, errorCode); a size is returned even when
    decoding fails so the caller can still report what git held.
    A maxDimension of None decodes at the image's original resolution.
    """
    if not data:
        return None, QSize(), "decode"

    buffer = QBuffer()
    buffer.setData(data)
    if not buffer.open(QIODevice.OpenModeFlag.ReadOnly):
        return None, QSize(), "decode"

    reader = QImageReader(buffer)
    reader.setAutoTransform(True)
    size = reader.size()
    bounded = maxDimension is not None and maxDimension > 0
    if bounded and size.isValid() and size.width() > 0 and size.height() > 0:
        longest = max(size.width(), size.height())
        if longest > maxDimension:
            reader.setScaledSize(size.scaled(
                maxDimension, maxDimension,
                Qt.AspectRatioMode.KeepAspectRatio))
    image = reader.read()
    if image.isNull():
        return None, size, "decode"

    if not size.isValid() or size.isEmpty():
        size = image.size()
    # Some formats (SVG without an intrinsic size) report no size up front;
    # bound what was actually decoded as well.
    if bounded and (image.width() > maxDimension or
                    image.height() > maxDimension):
        image = image.scaled(
            maxDimension, maxDimension,
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation)
    return image, size, ""


def _loadSide(readFunc,
              maxDimension: Optional[int] = MAX_DECODE_DIMENSION) -> tuple:
    try:
        data = readFunc()
    except _ImageTooLarge:
        return None, QSize(), "too-large"
    except OSError:
        logger.exception("Failed to read image")
        return None, QSize(), "read"

    if data is None:
        return None, QSize(), ""
    return _decodeImage(data, maxDimension)


def loadImagePair(request: ImageRequest) -> ImagePair:
    oldImage, oldSize, oldError = _loadSide(lambda: _readOldSide(request))
    newImage, newSize, newError = _loadSide(lambda: _readNewSide(request))

    pair = ImagePair(oldImage=oldImage, newImage=newImage,
                     oldSize=oldSize, newSize=newSize,
                     oldError=oldError, newError=newError)
    if oldImage is None and newImage is None:
        pair.error = oldError or newError or "missing"
    return pair


def loadImagePreview(request: ImageRequest, side: str) -> tuple:
    """Load one side at its original resolution for the detail window.

    Returns (image, originalSize, errorCode). Unlike loadImagePair, decoding
    is not bounded by MAX_DECODE_DIMENSION.
    """
    if side == "old":
        return _loadSide(lambda: _readOldSide(request), maxDimension=None)
    return _loadSide(lambda: _readNewSide(request), maxDimension=None)


def createDifferenceOverlay(oldImage: QImage, newImage: QImage,
                            size: Optional[QSize] = None) -> Optional[QImage]:
    """Return a red image whose alpha marks pixels that differ.

    The overlay is drawn over the new image, so a changed pixel is tinted
    instead of replacing it: both the new pixels and the change stand out.
    Only images of the same size can be compared pixel by pixel.
    """
    if oldImage is None or newImage is None:
        return None
    if oldImage.isNull() or newImage.isNull():
        return None
    if oldImage.size() != newImage.size():
        return None

    if size is None:
        size = oldImage.size()
    if size.width() <= 0 or size.height() <= 0:
        return None

    scaledSize = QSize(int(round(size.width())), int(round(size.height())))
    if oldImage.size() != scaledSize:
        oldImage = oldImage.scaled(scaledSize,
                                   Qt.AspectRatioMode.IgnoreAspectRatio,
                                   Qt.TransformationMode.SmoothTransformation)
    if newImage.size() != scaledSize:
        newImage = newImage.scaled(scaledSize,
                                   Qt.AspectRatioMode.IgnoreAspectRatio,
                                   Qt.TransformationMode.SmoothTransformation)

    difference = QImage(scaledSize, QImage.Format_ARGB32)
    difference.fill(Qt.GlobalColor.black)
    painter = QPainter(difference)
    painter.setCompositionMode(
        QPainter.CompositionMode.CompositionMode_Difference)
    painter.drawImage(0, 0, oldImage)
    painter.drawImage(0, 0, newImage)
    painter.end()

    mask = difference.convertToFormat(QImage.Format_Grayscale8)
    overlay = QImage(scaledSize, QImage.Format_ARGB32)
    overlay.fill(QColor(255, 0, 0))
    overlay.setAlphaChannel(mask)
    return overlay


class ImageLoadSignals(QObject):
    finished = Signal(int, object)
    previewFinished = Signal(int, object)


class ImageLoadTask(QRunnable):
    def __init__(self, token: int, request: ImageRequest,
                 signals: ImageLoadSignals):
        super().__init__()
        self._token = token
        self._request = request
        self._signals = signals
        self.setAutoDelete(True)

    def run(self):
        try:
            pair = loadImagePair(self._request)
        except Exception:
            logger.exception("Failed to load image for %s", self._request.revPath)
            pair = ImagePair(error="read")
        self._signals.finished.emit(self._token, pair)


class ImagePreviewTask(QRunnable):
    def __init__(self, token: int, request: ImageRequest, side: str,
                 signals: ImageLoadSignals):
        super().__init__()
        self._token = token
        self._request = request
        self._side = side
        self._signals = signals
        self.setAutoDelete(True)

    def run(self):
        try:
            image, _, error = loadImagePreview(self._request, self._side)
        except Exception:
            logger.exception("Failed to load preview image for %s",
                             self._request.revPath)
            image, error = None, "read"
        self._signals.previewFinished.emit(
            self._token, (image, error))


class _PreviewImageLabel(QLabel):
    """The original-size image label, pannable by dragging it."""

    def __init__(self, scrollArea: QScrollArea, parent=None):
        super().__init__(parent)
        self._scrollArea = scrollArea
        self._dragStartPos: Optional[QPoint] = None
        self._dragStartH = 0
        self._dragStartV = 0

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._dragStartPos = event.globalPosition().toPoint()
            self._dragStartH = self._scrollArea.horizontalScrollBar().value()
            self._dragStartV = self._scrollArea.verticalScrollBar().value()
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._dragStartPos is not None and \
                event.buttons() & Qt.MouseButton.LeftButton:
            delta = event.globalPosition().toPoint() - self._dragStartPos
            self._scrollArea.horizontalScrollBar().setValue(
                self._dragStartH - delta.x())
            self._scrollArea.verticalScrollBar().setValue(
                self._dragStartV - delta.y())
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and \
                self._dragStartPos is not None:
            self._dragStartPos = None
            self.unsetCursor()
            event.accept()
            return
        super().mouseReleaseEvent(event)


class ImagePreviewDialog(QDialog):
    """Modeless window showing one image at its original resolution.

    The image is not fitted: a large image keeps every pixel and scrolls, so
    the details hidden by the inline preview stay visible.
    """

    def __init__(self, image: QImage, title: str, parent=None):
        super().__init__(parent)
        self._image = image
        self.setWindowTitle(title)
        self.setModal(False)
        self.setWindowFlags(
            self.windowFlags() | Qt.WindowType.WindowMinMaxButtonsHint |
            Qt.WindowType.WindowCloseButtonHint)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)

        self._scrollArea = QScrollArea(self)
        self._label = _PreviewImageLabel(self._scrollArea, self._scrollArea)
        self._label.setPixmap(QPixmap.fromImage(image))
        self._label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._label.setBackgroundRole(QPalette.ColorRole.Base)
        self._label.setAutoFillBackground(True)

        self._scrollArea.setFrameShape(QFrame.Shape.NoFrame)
        self._scrollArea.setWidget(self._label)
        self._scrollArea.setWidgetResizable(False)
        self._scrollArea.setAlignment(
            Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self._scrollArea)
        self._resizeForImage(image.size())

    def image(self) -> QImage:
        return self._image

    def _resizeForImage(self, size: QSize):
        screen = QGuiApplication.primaryScreen()
        if screen is not None:
            available = screen.availableGeometry()
            maxWidth = max(_PREVIEW_MIN_WIDTH,
                           int(available.width() * _PREVIEW_SCREEN_RATIO))
            maxHeight = max(_PREVIEW_MIN_HEIGHT,
                            int(available.height() * _PREVIEW_SCREEN_RATIO))
        else:
            maxWidth, maxHeight = 1280, 800
        width = min(max(size.width(), _PREVIEW_MIN_WIDTH), maxWidth)
        height = min(max(size.height(), _PREVIEW_MIN_HEIGHT), maxHeight)
        self.resize(width, height)


@dataclass
class _Pane:
    captionRect: QRectF
    imageRect: QRectF
    label: str  # side name, hover tooltip only
    caption: str  # painted warning, "" when there is none
    image: Optional[QImage]
    error: str
    size: Optional[QSize] = None


@dataclass
class _LineLayout:
    width: int
    height: int
    panes: List[_Pane]


class ImageDiffLine(TextLine):
    """One patch line replaced by a side-by-side image preview.

    TextLine's layout machinery is not used: the line reserves its own
    drawn height and paints the images itself. Heights are
    reported through drawnHeight()/visualLineCount() so the block model and
    the wrapped-line reflow keep working unchanged.
    """

    def __init__(self, viewer: QWidget, path: str, text: str,
                 added: bool = False, deleted: bool = False):
        super().__init__(text, viewer.font())
        self._viewer = viewer
        self._path = path
        self._isAdded = added
        self._isDeleted = deleted
        self._oldImage: Optional[QImage] = None
        self._newImage: Optional[QImage] = None
        self._oldSize: Optional[QSize] = None
        self._newSize: Optional[QSize] = None
        self._oldError = ""
        self._newError = ""
        self._pairError = ""
        self._loading = True
        self._loadRequested = False
        self._showDifference = False
        self._diffKey = None
        self._diffOverlay: Optional[QImage] = None
        self.setWrap(True)

    @staticmethod
    def tr(text: str) -> str:
        return QCoreApplication.translate("ImageDiffLine", text)

    def path(self):
        return self._path

    def setResult(self, pair: ImagePair):
        self._loading = False
        self._oldImage = pair.oldImage
        self._newImage = pair.newImage
        self._oldSize = pair.oldSize
        self._newSize = pair.newSize
        self._oldError = pair.oldError
        self._newError = pair.newError
        self._pairError = pair.error
        self._diffKey = None
        self._diffOverlay = None
        if self.lineNo() >= 0:
            self._viewer.reflowTextLine(self.lineNo())

    def setShowDifference(self, show: bool):
        if show == self._showDifference:
            return
        self._showDifference = show
        self._viewer.viewport().update()

    def showDifference(self):
        return self._showDifference

    def hasBothImages(self):
        return self._oldImage is not None and self._newImage is not None

    def canCompare(self):
        return self.hasBothImages() and self._oldSize == self._newSize

    # -- geometry ----------------------------------------------------------

    def visualLineCount(self):
        return 1

    def rowWidth(self, row):
        return self._availableWidth()

    def boundingRect(self):
        return QRectF(0, 0, self._availableWidth(), self.drawnHeight())

    def drawnHeight(self):
        return self._previewLayout().height

    def _availableWidth(self):
        width = self.wrapWidth()
        if not width:
            width = self._viewer.wrapWidth()
        return max(1, width)

    def _entries(self):
        if self._isAdded:
            return [(self._newImage, self._newError, self._newSize)]
        if self._isDeleted:
            return [(self._oldImage, self._oldError, self._oldSize)]
        return [(self._oldImage, self._oldError, self._oldSize),
                (self._newImage, self._newError, self._newSize)]

    def _sides(self):
        if self._isAdded:
            return ["new"]
        if self._isDeleted:
            return ["old"]
        return ["old", "new"]

    def _caption(self, index, count):
        """Warning painted above the preview, or "" when there is none.

        Old/New and the pixel sizes live in the hover tooltip: naming the two
        sides above every preview is noise, and the patch header already says
        whether a file is new or deleted. Only a size mismatch, which blocks
        the difference view, needs to be said out loud.
        """
        if self.hasBothImages() and not self.canCompare() \
                and index == count - 1:
            return self.tr("sizes differ")
        return ""

    def _hoverLabel(self, index):
        """Side name for the hover tooltip; never painted."""
        if self._isAdded or self._isDeleted:
            return ""
        return self.tr("Old") if index == 0 else self.tr("New")

    def sideLabel(self, side: str) -> str:
        return self._hoverLabel(0 if side == "old" else 1)

    def _errorText(self, code: str) -> str:
        if code == "too-large":
            return self.tr("Image too large")
        if code == "decode":
            return self.tr("Cannot decode image")
        if code == "read":
            return self.tr("Cannot read image")
        if code == "missing":
            return self.tr("Image not found")
        return self.tr("No image")

    def _previewLayout(self):
        width = self._availableWidth()
        lineHeight = self._viewer.lineHeight
        entries = self._entries()
        count = len(entries)
        labels = [self._hoverLabel(i) for i in range(count)]
        captions = [self._caption(i, count) for i in range(count)]

        available = width - 2 * _LINE_PADDING - _PANE_GAP * (count - 1)
        paneWidth = max(1, available // count)

        viewHeight = self._viewer.viewport().height()
        maxHeight = max(lineHeight * 4, int(viewHeight * _MAX_VIEWPORT_RATIO))

        imageSizes = []
        for image, _, _ in entries:
            if image is None or image.isNull():
                imageSizes.append(QSize(0, 0))
            else:
                imageSizes.append(image.size())

        maxWidth = max([s.width() for s in imageSizes] or [0])
        maxImgHeight = max([s.height() for s in imageSizes] or [0])
        scale = 1.0
        if maxWidth > 0 and maxImgHeight > 0:
            scale = min(1.0, paneWidth / maxWidth, maxHeight / maxImgHeight)
        scale = max(scale, 0.0)

        displaySizes = [
            QSize(max(1, round(s.width() * scale)),
                  max(1, round(s.height() * scale)))
            if s.width() > 0 and s.height() > 0 else QSize(0, 0)
            for s in imageSizes]

        captionHeight = lineHeight if any(captions) else 0
        top = captionHeight + _LINE_PADDING // 2
        if not captionHeight:
            top = _LINE_PADDING
        rowHeight = max(
            [s.height() for s in displaySizes] + [lineHeight * 2])
        height = top + rowHeight + _LINE_PADDING

        panes = []
        for i, (image, error, size) in enumerate(entries):
            paneX = _LINE_PADDING + i * (paneWidth + _PANE_GAP)
            captionRect = QRectF(paneX, 0, paneWidth, captionHeight)
            displaySize = displaySizes[i]
            imageX = paneX + (paneWidth - displaySize.width()) / 2
            imageRect = QRectF(imageX, top, displaySize.width(),
                               displaySize.height())
            if displaySize.isEmpty():
                imageRect = QRectF(paneX, top, paneWidth,
                                   lineHeight * 2)
            panes.append(_Pane(captionRect, imageRect,
                               labels[i], captions[i], image, error, size))

        return _LineLayout(width, height, panes)

    def hoverInfo(self, pos):
        """Tooltip and cursor for a point in line coordinates."""
        layout = self._previewLayout()
        for pane in layout.panes:
            if not pane.imageRect.contains(pos):
                continue
            if pane.size is None or pane.size.isEmpty():
                return "", Qt.CursorShape.ArrowCursor
            text = "{}×{}".format(pane.size.width(), pane.size.height())
            if pane.label:
                text = "{}: {}".format(pane.label, text)
            return text, Qt.CursorShape.ArrowCursor
        return None

    def doubleClickAt(self, pos) -> bool:
        """Request the original of the clicked side; return whether handled."""
        for pane, side in zip(self._previewLayout().panes, self._sides()):
            if not pane.imageRect.contains(pos):
                continue
            if pane.image is None or pane.image.isNull():
                return False
            self._viewer.imagePreviewRequested.emit(self, side)
            return True
        return False

    # -- painting ----------------------------------------------------------

    def draw(self, painter: QPainter, pos, selections=[], clip=QRectF()):
        if self._loading and not self._loadRequested:
            self._loadRequested = True
            self._viewer.imageLineShown.emit(self)

        layout = self._previewLayout()
        palette = self._viewer.palette()
        textColor = palette.color(QPalette.ColorRole.Text)
        disabledColor = palette.color(
            QPalette.ColorGroup.Disabled, QPalette.ColorRole.Text)
        borderColor = palette.color(QPalette.ColorRole.Mid)

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        painter.setFont(self._font)

        metrics = QFontMetrics(self._font)
        for pane in layout.panes:
            captionRect = pane.captionRect.translated(pos)
            imageRect = pane.imageRect.translated(pos)

            if pane.caption:
                painter.setPen(textColor)
                caption = metrics.elidedText(
                    pane.caption, Qt.TextElideMode.ElideRight,
                    int(captionRect.width()))
                painter.drawText(captionRect,
                                 Qt.AlignmentFlag.AlignLeft |
                                 Qt.AlignmentFlag.AlignVCenter,
                                 caption)

            painter.fillRect(imageRect, palette.color(
                QPalette.ColorRole.AlternateBase))
            if pane.image is not None and not pane.image.isNull():
                painter.setPen(QPen(borderColor, 1))
                painter.drawRect(imageRect.adjusted(0, 0, -1, -1))
                painter.drawImage(imageRect, pane.image,
                                  QRectF(pane.image.rect()))
            else:
                pen = QPen(borderColor, 1)
                pen.setStyle(Qt.PenStyle.DashLine)
                painter.setPen(pen)
                painter.drawRect(imageRect.adjusted(0, 0, -1, -1))
                if self._loading:
                    message = self.tr("Loading...")
                else:
                    message = self._errorText(pane.error or self._pairError)
                painter.setPen(disabledColor)
                painter.drawText(imageRect,
                                 Qt.AlignmentFlag.AlignCenter |
                                 Qt.TextFlag.TextWordWrap,
                                 message)

        if self._showDifference and self.canCompare():
            newPane = layout.panes[-1]
            imageRect = newPane.imageRect.translated(pos)
            overlay = self._differenceOverlay(newPane.imageRect.size())
            if overlay is not None:
                painter.drawImage(imageRect, overlay,
                                  QRectF(overlay.rect()))

        painter.restore()

    def _differenceOverlay(self, size: QSize) -> Optional[QImage]:
        if self._oldImage is None or self._newImage is None:
            return None
        if self._oldSize != self._newSize:
            return None

        key = (int(size.width()), int(size.height()))
        if self._diffKey == key:
            return self._diffOverlay

        self._diffKey = key
        self._diffOverlay = createDifferenceOverlay(
            self._oldImage, self._newImage, size)
        return self._diffOverlay


class ImageDiffController(QObject):
    """Turns binary file sections of a PatchViewer into image previews.

    The viewer announces every finished file section; the controller replaces
    its binary footer with an ImageDiffLine. A preview's two sides are loaded
    in the background pool when the line is first painted, so images that
    never come into view are not read. One controller owns the previews of one
    viewer/fetcher pair, so windows that embed a PatchViewer only have to
    create it.
    """

    def __init__(self, viewer, fetcher, parent=None):
        super().__init__(parent)
        self._viewer = viewer
        self._fetcher = fetcher
        self._lines = []
        self._pending = {}
        self._loads = {}
        self._requests = {}
        self._previews = {}
        self._previewLoads = {}
        self._previewPending = set()
        self._token = 0
        self._previewToken = 0
        self._showDifference = False
        # path -> (sha1, cwd, repoDir), bound when the file marker is parsed
        self._sections = {}
        self._signals = ImageLoadSignals(self)
        self._signals.finished.connect(self._onLoaded)
        self._signals.previewFinished.connect(self._onPreviewLoaded)
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(2)

        viewer.fileSectionAdded.connect(self._onSectionAdded)
        viewer.imageDiffToggleRequested.connect(self.toggleDifference)
        viewer.imageLineShown.connect(self._onImageLineShown)
        viewer.imagePreviewRequested.connect(self._onPreviewRequested)
        viewer.cleared.connect(self.clear)
        fetcher.fileStarted.connect(self._onFileStarted)

    def clear(self):
        self._lines.clear()
        self._pending.clear()
        self._loads.clear()
        self._requests.clear()
        self._previewLoads.clear()
        self._previewPending.clear()
        self._sections.clear()
        self._showDifference = False

    def _onFileStarted(self, path, sha1, cwd, repoDir):
        # The section itself is registered later; keep the fetch context that
        # produced the marker even if the next fetch starts in between.
        self._sections[path] = (sha1, cwd, repoDir)

    def _onSectionAdded(self, path, startLine, endLine):
        if not isImagePath(path):
            return
        info = self._sections.get(path)
        if info is None:
            return

        footerLineNo, lastLine = self._findBinaryFooter(startLine, endLine)
        if lastLine is None:
            return

        sha1, cwd, repoDir = info
        sectionTexts = []
        for lineNo in range(startLine, endLine + 1):
            textLine = self._viewer.textLineAt(lineNo)
            if textLine is not None:
                sectionTexts.append(textLine.text())
        request = self._makeRequest(path, sha1, cwd, repoDir, sectionTexts)

        line = ImageDiffLine(self._viewer, path, lastLine.text(),
                             request.isAdded, request.isDeleted)
        if not self._viewer.replaceTextLine(footerLineNo, line):
            return
        self._lines.append(line)
        self._viewer.registerImageLine(line)

        self._requests[line] = request
        self._pending[line] = request

    def _onImageLineShown(self, line):
        request = self._pending.pop(line, None)
        if request is None:
            return
        self._token += 1
        token = self._token
        self._loads[token] = line
        self._pool.start(ImageLoadTask(token, request, self._signals))

    def _findBinaryFooter(self, startLine, endLine):
        """Find the binary footer that closes a file section.

        The diff parser emits one blank separator line in front of every file
        marker (see DiffFetcher.parse), so a finished section usually ends with
        that blank line rather than with its footer: every section but the last
        one of a fetch would otherwise be rejected here. Empty lines between the
        footer and the section end are skipped, and a textconv-configured image
        keeps its textual patch since only a binary footer means no useful text
        is available.
        """
        for lineNo in range(endLine, startLine - 1, -1):
            textLine = self._viewer.textLineAt(lineNo)
            if textLine is None or isinstance(textLine, ImageDiffLine):
                return None, None
            text = textLine.text()
            if not text.strip():
                continue
            if text.startswith("Binary files "):
                return lineNo, textLine
            return None, None

        return None, None

    def _makeRequest(self, path, sha1, cwd, repoDir, sectionTexts):
        normalized = path.replace("\\", "/")
        revPath = normalized
        if repoDir and repoDir != ".":
            prefix = repoDir.replace("\\", "/").rstrip("/") + "/"
            if normalized.startswith(prefix):
                revPath = normalized[len(prefix):]

        oldRevPath = revPath
        isAdded = False
        isDeleted = False
        for text in sectionTexts:
            if text.startswith("new file mode"):
                isAdded = True
            elif text.startswith("deleted file mode"):
                isDeleted = True
            elif text.startswith("rename from "):
                oldRevPath = text[len("rename from "):]
            elif text.startswith("copy from "):
                oldRevPath = text[len("copy from "):]

        return ImageRequest(
            sha1=sha1,
            cwd=cwd,
            revPath=revPath,
            oldRevPath=oldRevPath,
            localPath=os.path.join(cwd, revPath),
            isAdded=isAdded,
            isDeleted=isDeleted)

    def _onLoaded(self, token, pair):
        line = self._loads.pop(token, None)
        if line is None:
            return
        # A new fetch may already have replaced the document, and an insertion
        # may have moved the line; only apply the result to the live line.
        if line.lineNo() < 0 or \
                self._viewer.textLineAt(line.lineNo()) is not line:
            return
        line.setResult(pair)

    def _onPreviewRequested(self, line, side):
        key = (line, side)
        dialog = self._previews.get(key)
        if dialog is not None:
            dialog.show()
            dialog.raise_()
            dialog.activateWindow()
            return
        if key in self._previewPending:
            return
        request = self._requests.get(line)
        if request is None:
            return
        self._previewPending.add(key)
        self._previewToken += 1
        token = self._previewToken
        self._previewLoads[token] = key
        self._pool.start(ImagePreviewTask(
            token, request, side, self._signals))

    def _onPreviewLoaded(self, token, result):
        key = self._previewLoads.pop(token, None)
        if key is None:
            return
        self._previewPending.discard(key)
        line, side = key
        # The document may have been replaced while the original was loading;
        # do not open a window for a line that is no longer shown.
        if line.lineNo() < 0 or \
                self._viewer.textLineAt(line.lineNo()) is not line:
            return
        image, error = result
        if image is None or image.isNull():
            logger.warning("Failed to load original image for %s: %s",
                           line.path(), error)
            QMessageBox.warning(
                self._viewer, self.tr("Image preview"),
                self.tr("Cannot load the original image"))
            return
        title = self._previewTitle(line, side, image)
        dialog = ImagePreviewDialog(image, title, self._viewer.window())
        self._previews[key] = dialog
        dialog.destroyed.connect(
            lambda _=None, key=key: self._previews.pop(key, None))
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    def _previewTitle(self, line, side, image):
        parts = [line.path()]
        label = line.sideLabel(side)
        if label:
            parts.append(label)
        parts.append("{}×{}".format(image.width(), image.height()))
        return " - ".join(parts)

    def toggleDifference(self):
        if not self._lines:
            return
        self._showDifference = not self._showDifference
        for line in self._lines:
            line.setShowDifference(self._showDifference)
