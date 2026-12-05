from pathlib import Path
from datetime import datetime
from PySide6.QtCore import QAbstractTableModel, QModelIndex, QItemSelection, QItemSelectionModel, Qt, QObject, Signal, QRunnable
from PySide6.QtWidgets import QWidget, QVBoxLayout, QHBoxLayout, QLabel, QLineEdit, QPushButton, QTableView, QHeaderView, QAbstractItemView


def human_size(value):
    size = float(value or 0)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if size < 1024 or unit == "TiB":
            return f"{int(size)} B" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024


class JobSignals(QObject):
    done = Signal(object)
    failed = Signal(str)
    progress = Signal(object)
    finished = Signal()


class Job(QRunnable):
    def __init__(self, callback):
        super().__init__()
        self.callback = callback
        self.signals = JobSignals()

    def run(self):
        try:
            self.signals.done.emit(self.callback(self.signals.progress.emit))
        except Exception as exc:
            self.signals.failed.emit(str(exc) or type(exc).__name__)
        finally:
            self.signals.finished.emit()


class Rows(QAbstractTableModel):
    columns = ("名称", "位置", "大小", "修改时间", "分类／说明")

    def __init__(self, parent=None):
        super().__init__(parent)
        self.rows = []

    def set_rows(self, rows):
        self.beginResetModel()
        self.rows = list(rows)
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.columns)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            return self.columns[section]

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or role not in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.ToolTipRole):
            return None
        row = self.rows[index.row()]
        path = Path(row["path"])
        if role == Qt.ItemDataRole.ToolTipRole:
            return str(path)
        col = index.column()
        if col == 0:
            return row.get("name", path.name)
        if col == 1:
            return str(path.parent)
        if col == 2:
            return "—" if row.get("is_dir") else human_size(row.get("size"))
        if col == 3 and row.get("mtime") is not None:
            try:
                return datetime.fromtimestamp(row["mtime"]).strftime("%Y-%m-%d  %H:%M")
            except (OverflowError, ValueError, OSError, TypeError):
                return ""
        if col == 4:
            return row.get("category", "")


class Results(QWidget):
    reveal = Signal(str)
    selection = Signal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        box = QVBoxLayout(self)
        self.note = QLabel("尚无结果。")
        self.note.setWordWrap(True)
        self.note.setTextFormat(Qt.TextFormat.PlainText)
        box.addWidget(self.note)
        self.table = QTableView()
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().setVisible(False)
        self.model = Rows(self)
        self.table.setModel(self.model)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
        header.resizeSection(0, 230)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.table.doubleClicked.connect(lambda ix: self.reveal.emit(str(self.model.rows[ix.row()]["path"])))
        self.table.selectionModel().selectionChanged.connect(lambda *_: self.selection.emit(self.paths()))
        box.addWidget(self.table, 1)

    def paths(self):
        return [Path(self.model.rows[ix.row()]["path"]) for ix in self.table.selectionModel().selectedRows()]

    def set_rows(self, rows, note, *, preserve_selection=False):
        rows = list(rows)
        before = set(self.paths())
        keep = before if preserve_selection else set()
        if preserve_selection and rows == self.model.rows:
            self.note.setText(note)
            return
        selected = self.table.selectionModel()
        current = self.table.currentIndex()
        current_path = Path(self.model.rows[current.row()]["path"]) if keep and current.isValid() else None
        scroll = self.table.verticalScrollBar().value()
        self.model.set_rows(rows)
        if keep:
            restored = QItemSelection()
            flags = QItemSelectionModel.SelectionFlag
            for i, row in enumerate(rows):
                path = Path(row["path"])
                if path in keep:
                    index = self.model.index(i, 0)
                    restored.select(index, index)
                    if path == current_path:
                        selected.setCurrentIndex(index, flags.NoUpdate)
            if not restored.isEmpty():
                selected.select(restored, flags.Select | flags.Rows)
                self.table.verticalScrollBar().setValue(scroll)
        if before and not self.paths():
            self.selection.emit([])
        self.note.setText(note)


def button(text, slot, layout):
    b = QPushButton(text)
    b.clicked.connect(slot)
    layout.addWidget(b)
    return b
