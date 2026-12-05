"""Virtual, read-only photo grid for the local classification result view."""
from __future__ import annotations

import math
import os
import stat
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime
from html import escape
from itertools import chain
from pathlib import Path

from PySide6.QtCore import (
    QAbstractTableModel, QEvent, QModelIndex, QObject, QRect, QRunnable,
    QSize, Qt, QThreadPool, QTimer, Signal, Slot,
)
from PySide6.QtGui import QImage, QPalette, QPainter
from PySide6.QtWidgets import (
    QAbstractItemView, QStyle, QStyledItemDelegate, QTableView,
    QVBoxLayout, QWidget,
)

_TILE = 166
_CELL_MIN = 157
_THUMB = 224
_PREFETCH_ROWS = 2
_MAX_WINDOW = 64
_MAX_WORKERS = 2
_CACHE_BYTES = 24 * 1024**2
_CACHE_ENTRIES = 192
_ALLOWED = ("JPEG", "PNG", "WEBP", "BMP", "TIFF", "GIF", "ICO")
_MAX_ENCODED = 64 * 1024**2
_MAX_DECODED_PIXELS = 12_000_000
_REPARSE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


@dataclass(frozen=True, slots=True)
class _Row:
    path: str
    size: int | None
    mtime: float | None
    stamp: str

    @property
    def key(self):
        return os.path.normcase(self.path), self.size, self.mtime, self.stamp


def _source_version(st):
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _safe_regular(path: Path):
    if not path.is_absolute():
        raise ValueError("照片路径必须是绝对路径")
    for parent in path.parents:
        metadata = parent.lstat()
        if (not stat.S_ISDIR(metadata.st_mode)
                or getattr(metadata, "st_file_attributes", 0) & _REPARSE):
            raise ValueError("不读取重解析目录")
    st = path.lstat()
    if not stat.S_ISREG(st.st_mode) or getattr(st, "st_file_attributes", 0) & _REPARSE:
        raise ValueError("不读取链接、重解析点或特殊文件")
    return st


def _read_thumbnail(row: _Row) -> QImage:
    """Decode one bounded thumbnail, without modifying or upscaling the source."""
    from PIL import Image, ImageOps

    path = Path(row.path)
    expected = _safe_regular(path)
    if not 0 < expected.st_size <= _MAX_ENCODED:
        raise ValueError("照片超出预览大小上限")
    if row.size is not None and expected.st_size != row.size:
        raise ValueError("照片大小已变化")
    if row.mtime is not None and abs(expected.st_mtime - row.mtime) > 0.000001:
        raise ValueError("照片修改时间已变化")

    # O_NONBLOCK prevents a pathname swap into a FIFO from blocking on Unix.
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    with os.fdopen(fd, "rb") as stream:
        actual = os.fstat(stream.fileno())
        actual_version = _source_version(actual)
        expected_version = _source_version(expected)
        # Windows can return different ctime values for a path and an open handle.
        # Check the shared identity and write time here, then compare the same
        # handle (including ctime) before and after decoding.
        if os.name == "nt":
            same_source = actual_version[:4] == expected_version[:4]
        else:
            same_source = actual_version == expected_version
        if not same_source or not stat.S_ISREG(actual.st_mode):
            raise ValueError("照片已被替换")
        with Image.open(stream, formats=_ALLOWED) as source:
            if source.format == "JPEG":
                # JPEG draft decodes at reduced resolution where possible.
                source.draft("RGB", (_THUMB, _THUMB))
            width, height = source.size
            if not 0 < width * height <= _MAX_DECODED_PIXELS:
                raise ValueError("照片像素超过缩略图解码上限")
            source.thumbnail((_THUMB, _THUMB), Image.Resampling.LANCZOS)
            image = ImageOps.exif_transpose(source).convert("RGBA")
            width, height = image.size
            result = QImage(
                image.tobytes(), width, height, width * 4, QImage.Format.Format_RGBA8888
            ).copy()
        if _source_version(os.fstat(stream.fileno())) != actual_version:
            raise ValueError("生成缩略图期间文件已变化")
    return result


class _Signals(QObject):
    ready = Signal(int, int, object, object)


class _Decode(QRunnable):
    def __init__(self, job_id, generation, row):
        super().__init__()
        self.job_id, self.generation, self.row = job_id, generation, row
        self.signals = _Signals()

    def run(self):
        try:
            image = _read_thumbnail(self.row)
            if image.isNull():
                image = None
        except Exception:
            # Any unreadable, deleted, unsupported or corrupt photo is displayed
            # as a neutral placeholder; it must not interrupt the gallery.
            image = None
        try:
            self.signals.ready.emit(self.job_id, self.generation, self.row.key, image)
        except RuntimeError:
            # App teardown can destroy Qt objects before an in-flight decode settles.
            pass


class _GalleryModel(QAbstractTableModel):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.rows: list[_Row] = []
        self.columns = 1

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else (len(self.rows) + self.columns - 1) // self.columns

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else self.columns

    def item(self, index):
        flat = index.row() * self.columns + index.column()
        if index.isValid() and 0 <= flat < len(self.rows):
            return self.rows[flat]
        return None

    def index_for(self, flat):
        return self.index(flat // self.columns, flat % self.columns)

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        row = self.item(index)
        if row is None:
            return None
        name = os.path.basename(row.path) or row.path
        if role in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.AccessibleTextRole):
            return name
        if role == Qt.ItemDataRole.ToolTipRole:
            return f"<p>{escape(row.path)}</p>"
        if role == Qt.ItemDataRole.UserRole:
            return row.path
        return None

    def flags(self, index):
        if self.item(index) is None:
            return Qt.ItemFlag.NoItemFlags
        return Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable

    def reset(self, rows, columns):
        self.beginResetModel()
        self.rows, self.columns = rows, columns
        self.endResetModel()


class _PhotoDelegate(QStyledItemDelegate):
    def __init__(self, gallery):
        super().__init__(gallery)
        self.gallery = gallery

    def paint(self, painter: QPainter, option, index):
        row = self.gallery.model.item(index)
        if row is None:
            return
        painter.save()
        try:
            painter.setClipRect(option.rect)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            selected = bool(option.state & QStyle.StateFlag.State_Selected)
            p = option.palette
            card = option.rect.adjusted(4, 4, -4, -4)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(p.color(QPalette.ColorRole.Highlight if selected else
                                     QPalette.ColorRole.AlternateBase))
            painter.drawRoundedRect(card, 7, 7)

            frame = card.adjusted(8, 6, -8, -42)
            painter.setBrush(p.color(QPalette.ColorRole.Base))
            painter.drawRoundedRect(frame, 5, 5)
            image, known = self.gallery._cached(row.key)
            if image is not None:
                size = image.size().scaled(frame.size(), Qt.AspectRatioMode.KeepAspectRatio)
                target = QRect(frame.x() + (frame.width() - size.width()) // 2,
                               frame.y() + (frame.height() - size.height()) // 2,
                               size.width(), size.height())
                painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
                painter.drawImage(target, image)
            else:
                painter.setPen(p.color(QPalette.ColorRole.PlaceholderText))
                wait_text = "无法预览" if known else "缩略图"
                painter.drawText(frame, Qt.AlignmentFlag.AlignCenter, wait_text)

            painter.setPen(p.color(QPalette.ColorRole.HighlightedText if selected else
                                   QPalette.ColorRole.Text))
            name = index.data(Qt.ItemDataRole.DisplayRole) or ""
            flags = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
            title = QRect(card.x() + 8, card.bottom() - 37, max(1, card.width() - 16), 20)
            painter.drawText(title, flags, option.fontMetrics.elidedText(
                name, Qt.TextElideMode.ElideMiddle, title.width()))
            when = ""
            if row.mtime is not None:
                try:
                    when = datetime.fromtimestamp(row.mtime).strftime("%Y-%m-%d")
                except (ValueError, OverflowError, OSError):
                    pass
            subtitle = QRect(title.x(), title.bottom() + 1, title.width(), 15)
            painter.drawText(subtitle, flags, option.fontMetrics.elidedText(
                when, Qt.TextElideMode.ElideRight, subtitle.width()))
        finally:
            painter.restore()

    def sizeHint(self, option, index):
        return QSize(_CELL_MIN, _TILE)


class _Grid(QTableView):
    reveal_requested = Signal(QModelIndex)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and self.currentIndex().isValid():
            event.accept()
            self.reveal_requested.emit(self.currentIndex())
            return
        super().keyPressEvent(event)


class PhotoGallery(QWidget):
    """Bounded lazy thumbnails for the visible grid and a small prefetch window."""

    reveal = Signal(str)
    selection = Signal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._stopped = False
        self._generation = 0
        self._job_id = 0
        self._pending = {}
        self._cache = OrderedDict()
        self._cache_bytes = 0
        self._changing = False
        self._pool = QThreadPool.globalInstance()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.view = _Grid()
        self.view.setAccessibleName("照片缩略图网格")
        self.view.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.view.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectItems)
        self.view.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.view.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.view.setShowGrid(False)
        self.view.setWordWrap(False)
        self.view.horizontalHeader().hide()
        self.view.verticalHeader().hide()
        self.view.verticalHeader().setDefaultSectionSize(_TILE)
        self.model = _GalleryModel(self)
        self.view.setModel(self.model)
        self.view.setItemDelegate(_PhotoDelegate(self))
        layout.addWidget(self.view)
        self.view.selectionModel().selectionChanged.connect(self._selection_changed)
        self.view.doubleClicked.connect(self._reveal_index)
        self.view.reveal_requested.connect(self._reveal_index)
        self.view.verticalScrollBar().valueChanged.connect(self._schedule)
        self.view.viewport().installEventFilter(self)

        self._defer = QTimer(self)
        self._defer.setSingleShot(True)
        self._defer.setInterval(25)
        self._defer.timeout.connect(self._pump)

    @staticmethod
    def _row(value):
        path = os.fsdecode(value["path"])
        size = value.get("size")
        when = value.get("mtime")
        try:
            size = int(size) if size is not None else None
        except (ValueError, TypeError, OverflowError):
            size = None
        try:
            when = float(when) if when is not None else None
            if when is not None and not math.isfinite(when):
                when = None
        except (ValueError, TypeError, OverflowError):
            when = None
        return _Row(path, size, when, str(value.get("stamp", ""))[:256])

    def _columns(self):
        return max(1, self.view.viewport().width() // _CELL_MIN)

    def _resize_sections(self):
        n = self.model.columns
        width = max(1, self.view.viewport().width())
        for i in range(n):
            self.view.setColumnWidth(i, (i + 1) * width // n - i * width // n)

    def set_rows(self, rows):
        """Replace data; existing verified cache entries are keyed by version."""
        converted = [self._row(row) for row in rows]
        if converted != self.model.rows:
            self._generation += 1
            # Retry previously failed thumbnails after a refresh.
            for key in list(self._cache):
                if self._cache[key][0] is None:
                    del self._cache[key]
            self._changing = True
            try:
                self.model.reset(converted, self._columns())
                self._resize_sections()
                self.view.verticalScrollBar().setValue(0)
            finally:
                self._changing = False
            self.selection.emit([])
        self._schedule()

    def paths_selected(self):
        ordered = sorted(self.view.selectionModel().selectedIndexes(),
                         key=lambda index: (index.row(), index.column()))
        return list(dict.fromkeys(self.model.item(ix).path for ix in ordered
                                  if self.model.item(ix) is not None))

    def _selection_changed(self, *_):
        if not self._changing:
            self.selection.emit(self.paths_selected())

    def _reveal_index(self, index):
        row = self.model.item(index)
        if row is not None:
            self.reveal.emit(row.path)

    def eventFilter(self, watched, event):
        if watched is self.view.viewport() and event.type() == QEvent.Type.Resize:
            self._schedule()
        return super().eventFilter(watched, event)

    def showEvent(self, event):
        super().showEvent(event)
        self._schedule()

    def hideEvent(self, event):
        super().hideEvent(event)
        self._defer.stop()

    def _schedule(self, *_):
        if not self._stopped and self.isVisible() and not self._defer.isActive():
            self._defer.start()

    def _reshape(self):
        wanted = self._columns()
        if wanted != self.model.columns:
            from PySide6.QtCore import QItemSelectionModel
            selected = self.view.selectionModel()
            previous_columns = self.model.columns
            top = self.view.rowAt(0)
            current = selected.currentIndex()
            chosen = [ix.row() * previous_columns + ix.column()
                      for ix in selected.selectedIndexes() if self.model.item(ix) is not None]
            focus = current.row() * previous_columns + current.column() if current.isValid() else -1
            self._changing = True
            try:
                self.model.reset(self.model.rows, wanted)
                self._resize_sections()
                if top > 0 and self.model.rows:
                    self.view.scrollTo(self.model.index_for(top * previous_columns),
                        QAbstractItemView.ScrollHint.PositionAtTop)
                for flat in chosen:
                    selected.select(self.model.index_for(flat), QItemSelectionModel.SelectionFlag.Select)
                if focus >= 0:
                    selected.setCurrentIndex(self.model.index_for(focus),
                                             QItemSelectionModel.SelectionFlag.NoUpdate)
            finally:
                self._changing = False
        else:
            self._resize_sections()

    def _visible_items(self):
        count = self.model.rowCount()
        if not count or self.view.viewport().height() <= 0:
            return []
        first = max(0, self.view.rowAt(0))
        last = self.view.rowAt(self.view.viewport().height() - 1)
        if last < 0:
            # The viewport extends beyond the grid's last actual row.
            last = count - 1
        extra = []
        for delta in range(1, _PREFETCH_ROWS + 1):
            if last + delta < count:
                extra.append(last + delta)
            if first - delta >= 0:
                extra.append(first - delta)
        result = []
        for grid_row in chain(range(first, last + 1), extra):
            for flat in range(grid_row * self.model.columns,
                              min((grid_row + 1) * self.model.columns, len(self.model.rows))):
                result.append(flat)
                if len(result) >= _MAX_WINDOW:
                    return result
        return result

    def _cached(self, key):
        value = self._cache.get(key)
        if value is not None:
            self._cache.move_to_end(key)
            return value[0], True
        return None, False

    def _pump(self):
        if self._stopped or not self.isVisible():
            return
        self._reshape()
        self._fill_window()

    def _fill_window(self):
        spare = _MAX_WORKERS - len(self._pending)
        if spare <= 0:
            return
        keys = {row.key for _, row, _ in self._pending.values()}
        for flat in self._visible_items():
            row = self.model.rows[flat]
            key = row.key
            if key in keys or key in self._cache:
                continue
            keys.add(key)
            self._job_id += 1
            task = _Decode(self._job_id, self._generation, row)
            task.signals.ready.connect(self._done, Qt.ConnectionType.QueuedConnection)
            self._pending[self._job_id] = (self._generation, row, task)
            self._pool.start(task)
            spare -= 1
            if spare == 0:
                break

    @Slot(int, int, object, object)
    def _done(self, job_id, generation, key, image):
        self._pending.pop(job_id, None)
        if self._stopped:
            return
        if generation == self._generation:
            size = image.sizeInBytes() if image is not None else 0
            previous = self._cache.pop(key, None)
            if previous is not None:
                self._cache_bytes -= previous[1]
            self._cache[key] = (image, size)
            self._cache_bytes += size
            while len(self._cache) > _CACHE_ENTRIES or self._cache_bytes > _CACHE_BYTES:
                _, (_, old_size) = self._cache.popitem(last=False)
                self._cache_bytes -= old_size
            self.view.viewport().update()
        self._schedule()

    def stop(self):
        """Stop dispatching and discard pending results without blocking shutdown."""
        self._stopped = True
        self._generation += 1
        self._defer.stop()
        self._cache.clear()
        self._cache_bytes = 0

    def closeEvent(self, event):
        self.stop()
        super().closeEvent(event)
