"""Qt controls for explicit version imports and verified restores."""
from datetime import datetime
from pathlib import Path
import sqlite3

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QAbstractItemView, QFileDialog, QHeaderView, QHBoxLayout,
                               QInputDialog, QLabel, QMessageBox, QPushButton, QTableWidget,
                               QTableWidgetItem, QVBoxLayout, QWidget)

from . import block_archive as archive
from .verify_vault import verify_version


class BlockArchivePanel(QWidget):
    def __init__(self, run, size_label):
        super().__init__()
        self.run, self.size_label = run, size_label
        self.library = None
        self.entries = ()
        self.busy = False
        layout = QVBoxLayout(self)
        layout.setSpacing(8)
        self.description = QLabel("为文件创建版本化备份。相同内容块在库里只存一份。"
                                  "恢复时会核验整个版本，再在所选目录里新建恢复文件夹。"
                                  "备份保存文件内容、名称和修改时间。")
        self.description.setWordWrap(True)
        layout.addWidget(self.description)
        libraries = QHBoxLayout()
        self.create = QPushButton("新建备份库…")
        self.create.clicked.connect(self._create)
        self.open = QPushButton("打开备份库…")
        self.open.clicked.connect(self._open)
        self.refresh = QPushButton("刷新")
        self.refresh.clicked.connect(self._refresh)
        libraries.addWidget(self.create)
        libraries.addWidget(self.open)
        libraries.addWidget(self.refresh)
        libraries.addStretch()
        layout.addLayout(libraries)
        self.path_label = QLabel("请选择备份库")
        self.path_label.setTextFormat(Qt.TextFormat.PlainText)
        self.path_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.path_label.setWordWrap(True)
        self.path_label.setProperty("glassSupporting", True)
        layout.addWidget(self.path_label)
        self.metrics = QLabel()
        self.metrics.setWordWrap(True)
        self.metrics.setProperty("glassSupporting", True)
        layout.addWidget(self.metrics)
        self.versions = QTableWidget(0, 4)
        self.versions.setAccessibleName("备份库版本列表")
        self.versions.setAlternatingRowColors(True)
        self.versions.setShowGrid(False)
        self.versions.setHorizontalHeaderLabels(["版本名称", "备份时间", "文件数", "逻辑大小"])
        self.versions.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.versions.verticalHeader().hide()
        self.versions.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.versions.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.versions.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.versions.itemSelectionChanged.connect(self._buttons)
        layout.addWidget(self.versions, 1)
        actions = QHBoxLayout()
        self.add = QPushButton("备份所选文件…")
        self.add.setProperty("glassPrimary", True)
        self.add.clicked.connect(self._import)
        self.verify = QPushButton("检查这份备份")
        self.verify.setToolTip("查找损坏或缺失的数据，不恢复文件，也不修改备份库。")
        self.verify.clicked.connect(self._verify)
        self.restore = QPushButton("恢复所选版本…")
        self.restore.clicked.connect(self._restore)
        self.remove = QPushButton("删除所选版本…")
        self.remove.clicked.connect(self._remove)
        actions.addWidget(self.add)
        actions.addWidget(self.verify)
        actions.addWidget(self.restore)
        actions.addWidget(self.remove)
        actions.addStretch()
        layout.addLayout(actions)
        self._buttons()

    def _selected(self):
        selection = self.versions.selectionModel().selectedRows()
        return self.entries[selection[0].row()] if selection and self.entries else None

    def set_busy(self, busy):
        self.busy = busy
        self._buttons()

    def _buttons(self):
        opened = self.library is not None and not self.busy
        ready = opened and self.entries is not None
        selected = ready and self._selected() is not None
        for button, enabled in ((self.create, not self.busy), (self.open, not self.busy),
                                (self.refresh, opened), (self.add, ready),
                                (self.verify, selected), (self.restore, selected), (self.remove, selected)):
            button.setEnabled(enabled)

    def _load(self, path, action=None, *, message="正在读取备份库…", progress_bytes=False):
        def work(cancel, progress):
            result = action(cancel, progress) if action else None
            # A mutation has already committed when action returns. Do not
            # present a later display refresh error as a rolled-back mutation.
            try:
                entries = archive.versions(path)
            except (sqlite3.Error, OSError, ValueError):
                if action is None:
                    raise
                return None, None, result, "版本列表暂未更新"
            try:
                usage = archive.usage(path)
            except (sqlite3.Error, OSError, ValueError):
                return entries, None, result, "空间统计暂未更新"
            return entries, usage, result, None

        def show(data):
            entries, usage, result, warning = data
            self.library = path
            self.entries = ()
            self.versions.clearContents()
            self.versions.setRowCount(len(entries or ()))
            self.entries = entries
            for row, version in enumerate(entries or ()):
                values = (version.label, datetime.fromtimestamp(version.created_ns / 1e9).strftime("%Y-%m-%d %H:%M"),
                          f"{version.files:,}", self.size_label(version.logical_bytes))
                for col, value in enumerate(values):
                    self.versions.setItem(row, col, QTableWidgetItem(value))
            self.path_label.setText(str(path))
            fmt = self.size_label
            if usage is None:
                self.metrics.setText(f"{warning}，请点「刷新」。")
            else:
                self.metrics.setText(
                    f"版本逻辑大小 {fmt(usage.logical_bytes)} · 唯一块 {fmt(usage.unique_bytes)} · "
                    f"已存块数据 {fmt(usage.payload_bytes)} · 库文件 {fmt(usage.database_bytes)} · "
                    f"磁盘占用 {fmt(usage.allocated_bytes)} · 库内可复用 {fmt(usage.reusable_bytes)}")
            self._buttons()
            if warning:
                return f"{result + '。' if result else ''}{warning}，请点「刷新」。"
            return result or "备份库已更新"

        self.run(work, show, message=message, progress_bytes=progress_bytes)

    def _create(self):
        filename, _ = QFileDialog.getSaveFileName(self, "新建分块备份库", "", "分块备份库 (*.wisevault)")
        if filename:
            path = Path(filename)
            if path.suffix.casefold() != archive.EXTENSION:
                path = path.with_name(path.name + archive.EXTENSION)
            def create(*_):
                archive.create_library(path)
                return "已新建备份库"

            self._load(path, create)

    def _open(self):
        filename, _ = QFileDialog.getOpenFileName(self, "打开分块备份库", "", "分块备份库 (*.wisevault)")
        if filename:
            self._load(Path(filename))

    def _refresh(self):
        self._load(self.library)

    def _import(self):
        paths, _ = QFileDialog.getOpenFileNames(self, "选择要备份的文件")
        if not paths:
            return
        label, ok = QInputDialog.getText(self, "备份版本", f"为所选 {len(paths)} 个文件的版本命名")
        if ok:
            library = self.library

            def backup(cancel, progress):
                version = archive.import_version(library, paths, label, cancel=cancel, progress=progress)
                return f"已备份 {version.files:,} 个文件，共 {self.size_label(version.logical_bytes)}"

            self._load(library, backup, message="正在分块、压缩和校验…", progress_bytes=True)

    def _verify(self):
        if self.busy or self.library is None or self.entries is None:
            return
        selected = self._selected()
        if selected is None:
            return
        library = self.library

        def work(cancel, progress):
            return verify_version(library, selected.id, cancel=cancel, progress=progress)

        def show(result):
            return (f"「{selected.label}」检查通过：{result.files:,} 个文件，"
                    f"共 {self.size_label(result.logical_bytes)}。未恢复文件，未改动备份库。")

        self.run(work, show, message=f"正在检查「{selected.label}」…", progress_bytes=True)

    def _restore(self):
        version = self._selected()
        if not version:
            return
        directory = QFileDialog.getExistingDirectory(self, "选择恢复文件夹的上级目录")
        if directory:
            library = self.library

            def restore(cancel, progress):
                return archive.restore_version(library, version.id, directory, cancel=cancel, progress=progress)

            def show(path):
                QMessageBox.information(self, "恢复完成", f"所有文件已核验并恢复到：\n{path}")
                return f"恢复完成 · {path}"

            self.run(restore, show, message="正在恢复并校验文件…", progress_bytes=True)

    def _remove(self):
        version = self._selected()
        if not version:
            return
        box = QMessageBox(QMessageBox.Icon.Question, "删除备份版本",
                          f"删除「{version.label}」的恢复记录？仍有其他版本引用的数据块会继续保留。",
                          QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, self)
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setDefaultButton(QMessageBox.StandardButton.No)
        if box.exec() == QMessageBox.StandardButton.Yes:
            library = self.library

            def remove(cancel, _):
                archive.remove_version(library, version.id, cancel=cancel)
                return "已删除所选版本"

            self._load(library, remove, message="正在删除所选版本…")
