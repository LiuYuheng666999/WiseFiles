"""Whole-computer scope and recovery controls for smart deduplication."""
import os
from pathlib import Path
import sqlite3

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView, QFileDialog, QFrame, QGridLayout, QHBoxLayout, QHeaderView, QLabel, QListWidget,
    QListWidgetItem, QMessageBox, QPlainTextEdit, QPushButton, QTableWidget, QTableWidgetItem,
    QVBoxLayout, QWidget,
)

from .archive_win_probe import _split_guid_path
from .background_scope import scan_drive_snapshot, volume_identity
from .smart_dedup import Journal, restore, resume_release, run
from .smart_dedup_win import display_path

_PAGE = 100
_PHASE = {
    "preparing": "准备中断", "staging": "暂存中断", "staged": "已暂存",
    "committing": "已部分释放", "archived": "已归档", "restoring": "待恢复", "cleaning": "待清理归档库",
}
_STATE = {
    "original": "原件待核对", "linked": "链接与本地备份已登记", "releasing": "备份待核对",
    "released": "已保留链接", "restored": "已恢复成独立文件",
}


class SmartDedupPanel(QWidget):
    def __init__(self, home, start_job, format_size):
        super().__init__()
        self.home = Path(home)
        self.destination = str(home)
        self.start_job = start_job
        self.format_size = format_size
        self.journal = Journal(home)
        self.busy = False
        self.offset = 0
        self.records = ()
        layout = QVBoxLayout(self)
        layout.setSpacing(8)
        note = QLabel("整台电脑默认全选。每组符合条件的完全重复文件会保留一份，"
                      "各原路径使用文件链接。编辑前可恢复独立文件。")
        note.setWordWrap(True)
        layout.addWidget(note)

        scope_panel = QFrame(self)
        scope_panel.setObjectName("glassInset")
        scope = QGridLayout(scope_panel)
        scope.setContentsMargins(9, 8, 9, 9)
        scope.setHorizontalSpacing(9)
        for column, title in enumerate(("扫描范围", "排除目录")):
            heading = QLabel(title)
            heading.setObjectName("glassSectionCaption")
            scope.addWidget(heading, 0, column)
            scope.setColumnStretch(column, 1)
        self.roots, self.excluded = QListWidget(), QListWidget()
        self.roots.setAccessibleName("智能去重扫描范围")
        self.excluded.setAccessibleName("智能去重排除目录")
        scope.addWidget(self.roots, 1, 0)
        scope.addWidget(self.excluded, 1, 1)
        self.all_drives = self._button("此电脑（全选）", self._select_all)
        self.add = self._button("添加目录…", lambda: self._choose_scope(self.roots))
        self.remove = self._button("移除所选范围", lambda: self._remove_scope(self.roots))
        self.exclude = self._button("排除目录…", lambda: self._choose_scope(self.excluded))
        self.unexclude = self._button("取消所选排除", lambda: self._remove_scope(self.excluded))
        for column, buttons in enumerate(((self.all_drives, self.add, self.remove),
                                          (self.exclude, self.unexclude))):
            row = QHBoxLayout()
            for button in buttons:
                row.addWidget(button)
            row.addStretch()
            scope.addLayout(row, 2, column)
        layout.addWidget(scope_panel)

        actions = QHBoxLayout()
        self.vault = self._button("选择归档位置…", self._choose_vault)
        self.start = self._button("开始智能去重…", self._start)
        self.start.setProperty("glassPrimary", True)
        self.vault_label = QLabel()
        self.vault_label.setTextFormat(Qt.TextFormat.PlainText)
        self.vault_label.setWordWrap(True)
        self.vault_label.setProperty("glassSupporting", True)
        actions.addWidget(self.vault)
        actions.addWidget(self.vault_label, 1)
        actions.addWidget(self.start)
        layout.addLayout(actions)
        self._show_vault()

        self.summary = QLabel()
        self.summary.setTextFormat(Qt.TextFormat.PlainText)
        self.summary.setWordWrap(True)
        layout.addWidget(self.summary)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setVisible(False)
        self.log.setMaximumHeight(100)
        layout.addWidget(self.log)
        self.table = QTableWidget(0, 4)
        self.table.setAccessibleName("智能去重恢复记录")
        self.table.setAlternatingRowColors(True)
        self.table.setShowGrid(False)
        self.table.setHorizontalHeaderLabels(["原路径示例", "状态", "文件数", "单份大小"])
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.table.verticalHeader().hide()
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.itemSelectionChanged.connect(self._buttons)
        layout.addWidget(self.table, 1)

        pages = QHBoxLayout()
        self.reload = self._button("刷新记录", self._load)
        self.prev = self._button("上一页", lambda: self._turn_page(-1))
        self.next = self._button("下一页", lambda: self._turn_page(1))
        self.details = self._button("查看原路径…", self._paths)
        self.resume = self._button("继续释放…", self._resume)
        self.restore = self._button("恢复所选组…", lambda: self._restore(False))
        self.restore_all = self._button("恢复全部…", lambda: self._restore(True))
        for button in (self.reload, self.prev, self.next, self.details):
            pages.addWidget(button)
        pages.addStretch()
        layout.addLayout(pages)
        recovery = QHBoxLayout()
        recovery.addStretch()
        for button in (self.resume, self.restore, self.restore_all):
            recovery.addWidget(button)
        layout.addLayout(recovery)
        self.roots.itemChanged.connect(self._buttons)
        if os.name == "nt":
            self._select_all()
        self._load()

    @staticmethod
    def _button(label, action):
        button = QPushButton(label)
        button.clicked.connect(action)
        return button

    def _insert(self, listing, path, volume=None):
        normalized = os.path.normcase(os.path.abspath(path))
        for index in range(listing.count()):
            item = listing.item(index)
            if os.path.normcase(os.path.abspath(item.text())) == normalized:
                break
        else:
            item = QListWidgetItem(path)
            listing.addItem(item)
        if listing is self.roots:
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Checked)
            if volume:
                item.setData(Qt.ItemDataRole.UserRole, volume)

    def _select_all(self):
        for root, token in scan_drive_snapshot().items():
            volume, _ = _split_guid_path(token)
            self._insert(self.roots, root, volume)
        for index in range(self.roots.count()):
            self.roots.item(index).setCheckState(Qt.CheckState.Checked)
        self._buttons()

    def _choose_scope(self, listing):
        folder = QFileDialog.getExistingDirectory(self, "选择目录")
        if folder:
            token = volume_identity(folder)
            guid = _split_guid_path(token)[0] if token else None
            self._insert(listing, os.path.normpath(folder), guid)
            self._buttons()

    def _remove_scope(self, listing):
        if listing.currentRow() >= 0:
            listing.takeItem(listing.currentRow())
            self._buttons()

    def _show_vault(self):
        self.vault_label.setText("归档位置 " + self.destination)

    def _choose_vault(self):
        folder = QFileDialog.getExistingDirectory(self, "选择归档库的上级目录", self.destination)
        if folder:
            self.destination = os.path.normpath(folder)
            self._show_vault()

    def _checked(self):
        return tuple(self.roots.item(index) for index in range(self.roots.count())
                     if self.roots.item(index).checkState() == Qt.CheckState.Checked)

    def _selected(self):
        selection = self.table.selectionModel().selectedRows()
        if selection and selection[0].row() < min(_PAGE, len(self.records)):
            return self.records[selection[0].row()]
        return None

    def _buttons(self):
        usable = os.name == "nt" and not self.busy
        selected = self._selected()
        for control in (self.all_drives, self.add, self.remove, self.exclude, self.unexclude,
                        self.roots, self.excluded, self.vault, self.reload):
            control.setEnabled(usable)
        self.start.setEnabled(usable and bool(self._checked()))
        self.details.setEnabled(usable and bool(selected))
        self.restore.setEnabled(usable and bool(selected))
        self.restore_all.setEnabled(usable and bool(self.records))
        self.resume.setEnabled(usable and selected is not None and selected[1] in ("staged", "committing"))
        self.prev.setEnabled(usable and self.offset > 0)
        self.next.setEnabled(usable and len(self.records) > _PAGE)

    def set_busy(self, busy):
        self.busy = busy
        self._buttons()

    def _confirm(self, title, message):
        box = QMessageBox(QMessageBox.Icon.Question, title, message,
                          QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, self)
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setDefaultButton(QMessageBox.StandardButton.No)
        return box.exec() == QMessageBox.StandardButton.Yes

    def _start(self):
        selected = self._checked()
        if not selected:
            return
        roots = tuple(item.text() for item in selected)
        exclude = tuple(self.excluded.item(i).text() for i in range(self.excluded.count()))
        volumes = {item.text(): item.data(Qt.ItemDataRole.UserRole)
                   for item in selected if item.data(Qt.ItemDataRole.UserRole)}
        target = self.destination
        if not self._confirm("开始智能去重",
                             f"扫描范围：{len(roots)} 个目录或磁盘。归档位置：{target}\n\n"
                             "系统会自动归档符合条件的重复文件，在原路径建立链接，核验后释放本地备份。"
                             "归档卷离线时，链接暂时无法打开。编辑某组文件前，可以把该组恢复成独立副本。"
                             "系统目录、现有链接和权限不兼容的文件会跳过。\n\n现在开始？"):
            return
        self.start_job(lambda cancel, progress: run(self.home, roots, target, exclude=exclude,
                                                    expected_volumes=volumes, cancel=cancel, progress=progress),
                       self._show_run, message="正在扫描完全重复文件…")

    def _load(self):
        try:
            records = self.journal.history(limit=_PAGE + 1, offset=self.offset)
            while not records and self.offset:
                self.offset = max(0, self.offset - _PAGE)
                records = self.journal.history(limit=_PAGE + 1, offset=self.offset)
            self.records = records
        except (OSError, ValueError, sqlite3.Error) as exc:
            self.records = ()
            self.summary.setText(f"无法打开智能去重记录：{exc}")
        self.table.clearContents()
        self.table.setRowCount(min(_PAGE, len(self.records)))
        for index, (_, phase, size, count, path) in enumerate(self.records[:_PAGE]):
            for column, value in enumerate((path, _PHASE[phase], f"{count:,}", self.format_size(size))):
                self.table.setItem(index, column, QTableWidgetItem(value))
        self._buttons()

    def _turn_page(self, direction):
        self.offset = max(0, self.offset + direction * _PAGE)
        self._load()

    def _paths(self):
        record = self._selected()
        if record:
            record_id = record[0]
            self.start_job(lambda *_: self.journal.get(record_id), self._show_paths, message="正在读取原路径…", pausable=False)

    def _show_paths(self, group):
        lines = [f"{_STATE[item.state]} · {display_path(item.volume, item.relative, item.path)}"
                 for item in group.items]
        self.log.setPlainText("\n".join(lines))
        self.log.setVisible(True)
        return f"已显示 {len(group.items):,} 个原路径"

    def _resume(self):
        record = self._selected()
        if record and self._confirm("继续释放暂存备份", "核对现有链接与归档对象后，释放这组剩余的暂存备份？"):
            record_id = record[0]
            self.start_job(lambda cancel, _: resume_release(self.home, record_id, cancel=cancel),
                           self._show_run, message="正在核对并释放暂存备份…")

    def _restore(self, all_groups):
        record = self._selected()
        if not all_groups and not record:
            return
        scope = "全部已登记的组" if all_groups else "所选组"
        if self._confirm("恢复独立文件", f"把{scope}恢复为独立文件？恢复需要原卷上有足够的可用空间。"):
            record_id = None if all_groups else record[0]
            self.start_job(lambda cancel, progress: restore(self.home, record_id, cancel=cancel, progress=progress),
                           self._show_restored, message="正在恢复独立文件…")

    def _show_run(self, result):
        size = self.format_size(abs(result.allocated_delta))
        impact = "净减少" if result.allocated_delta >= 0 else "净增加"
        state = "已停止" if result.cancelled else "处理完成"
        message = f"{state} · 归档 {result.groups:,} 组、{result.paths:,} 个原路径，数据占用{impact} {size}。"
        return self._show_result(result, message)

    def _show_restored(self, result):
        return self._show_result(result, f"已恢复 {result.groups:,} 组、{result.paths:,} 个原路径。")

    def _show_result(self, result, message):
        if result.skipped:
            message += f" 跳过或待核对 {result.skipped:,} 项。"
        self.summary.setText(message)
        self.log.setPlainText("\n".join(result.issues))
        self.log.setVisible(bool(result.issues))
        self.offset = 0
        self._load()
        return message
