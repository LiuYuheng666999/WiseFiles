"""Qt widgets for the read-only disk and duplicates module."""
from __future__ import annotations

from datetime import datetime
from html import escape
import os
import sqlite3
from pathlib import Path

from PySide6.QtCore import QObject, QRunnable, QRectF, Qt, QStandardPaths, QThreadPool, QTimer, Signal, Slot
from PySide6.QtGui import QColor, QDesktopServices, QPainter, QPen
from PySide6.QtCore import QUrl
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QFileDialog, QComboBox, QHeaderView, QHBoxLayout, QLabel, QLineEdit,
    QPushButton, QSpinBox, QTabWidget, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from .background_scope import scan_drive_snapshot, volume_identity
from .archive_plan import preview as archive_preview
from .block_archive_ui import BlockArchivePanel
from .duplicate_export import write_duplicate_report
from .smart_dedup_ui import SmartDedupPanel
from .work_pause import WorkPause
from .disk import ScanCancelled, analyze, find_duplicates, load_history, record_sample, tile_layout


def _size(value):
    if value is None:
        return "不可用"
    n = float(value)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if n < 1024 or unit == "TiB":
            return f"{n:,.0f} {unit}" if unit == "B" else f"{n:,.2f} {unit}"
        n /= 1024


def _time(value):
    try:
        return datetime.fromtimestamp(value).strftime("%Y-%m-%d %H:%M")
    except (OSError, ValueError, OverflowError):
        return "未知"


class _Signals(QObject):
    progress = Signal(object)
    finished = Signal(object)
    failure = Signal(str)
    paused = Signal()


class _Worker(QRunnable):
    def __init__(self, func):
        super().__init__()
        self.func = func
        self.signals = _Signals()
        self.cancel = WorkPause(self.signals.paused.emit)

    def run(self):
        try:
            result = self.func(self.cancel, self.signals.progress.emit)
        except ScanCancelled as exc:
            self.signals.failure.emit(str(exc))
        except Exception as exc:
            self.signals.failure.emit(f"操作失败：{exc}")
        else:
            self.signals.finished.emit(result)


class _Treemap(QWidget):
    selected = Signal(str)

    def __init__(self):
        super().__init__()
        self.entries = []
        self.rectangles = []
        self.setMinimumHeight(200)
        self.setMouseTracking(True)

    def set_entries(self, entries):
        self.entries = entries
        self.rectangles = []
        self.setToolTip("")
        self.update()

    def paintEvent(self, event):
        p = QPainter(self)
        width, height = self.width(), self.height()
        self.rectangles = []
        if not self.entries:
            p.setPen(self.palette().text().color())
            p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "没有可显示的已扫描文件容量")
            return
        for i, (item, x, y, w, h) in enumerate(tile_layout(self.entries, width, height)):
            rect = QRectF(x, y, w, h)
            self.rectangles.append((item, rect))
            color = QColor.fromHsv(220 if not item.path else (190 + i * 23) % 360, 150, 135 if item.path else 80)
            p.fillRect(rect.adjusted(0, 0, -0.5, -0.5), color)
            if w > 75 and h > 48:
                name = os.path.basename(item.path) or "其他"
                inner = rect.adjusted(6, 4, -6, -4)
                p.save()
                p.setClipRect(inner)
                p.setPen(QColor("white"))
                name = p.fontMetrics().elidedText(name, Qt.TextElideMode.ElideRight, max(1, int(inner.width())))
                p.drawText(inner, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop, name + "\n" + _size(item.size))
                p.restore()

    def mouseMoveEvent(self, event):
        for item, rect in self.rectangles:
            if rect.contains(event.position()):
                self.setToolTip(f"<qt>{escape(item.path or '其他项目')}<br>{_size(item.size)}</qt>")
                return
        self.setToolTip("")

    def mouseDoubleClickEvent(self, event):
        for item, rect in self.rectangles:
            if item.path and rect.contains(event.position()):
                self.selected.emit(item.path)
                return


class _Trend(QWidget):
    def __init__(self):
        super().__init__()
        self.rows = []
        self.setMinimumHeight(130)

    def set_rows(self, rows):
        self.rows = rows
        self.update()

    def paintEvent(self, event):
        p = QPainter(self)
        graph = self.rect().adjusted(14, 26, -14, -23)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        text_color = self.palette().text().color()
        p.setPen(text_color)
        if not self.rows:
            p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "完成一次分析后开始记录")
            return
        start, end = self.rows[0][0], self.rows[-1][0]
        high = max(1, *(max(n, used or 0) for _, n, used in self.rows))
        p.drawText(14, 18, "蓝：目录逻辑容量　绿：所在卷的已用容量　上限 " + _size(high))
        p.drawText(14, self.height() - 4, _time(start) + " → " + _time(end))
        p.setPen(self.palette().mid().color())
        p.drawRect(graph)
        for field, color in ((1, "#398ef5"), (2, "#38ae73")):
            p.setPen(QPen(QColor(color), 2))
            previous = None
            for row in self.rows:
                value = row[field]
                if value is None:
                    previous = None
                    continue
                x = graph.left() + (row[0] - start) * graph.width() / (end - start) if end != start else graph.left()
                y = graph.bottom() - value * graph.height() / high
                if previous is not None:
                    p.drawLine(int(previous[0]), int(previous[1]), int(x), int(y))
                else:
                    p.drawEllipse(QRectF(x - 2, y - 2, 4, 4))
                previous = x, y


class DiskPanel(QWidget):
    """Embeddable filesystem analysis. It never removes or changes source files."""
    reveal_requested = Signal(str)
    recycle_requested = Signal(object)

    def __init__(self, parent=None, *, history_path=None):
        super().__init__(parent)
        local = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppLocalDataLocation)
        self.history_path = Path(history_path) if history_path else Path(local or str(Path.home() / ".wisefiles")) / "disk-history.sqlite"
        self.hash_cache = self.history_path.with_name("duplicate-hashes.sqlite3")
        self.worker = None
        self.receiver = None
        self.closing = False
        self.pausable = False
        self.report = None
        self.duplicate_report = None
        self.selected_drives = {}
        self.space_results = []
        self.volume_roots = []
        self.volume_cursor = 0
        self.volume_results = {}
        self.volume_reports = {}
        self.volume_job = None
        self.volume_timer = QTimer(self)
        self.volume_timer.setInterval(15 * 60 * 1000)
        self.volume_timer.timeout.connect(self._scan_next_volume)
        self.path = QLineEdit(str(Path.home()))
        self.path.setPlaceholderText(r"例如 D:\ 或 \\主机\共享目录")
        choose = QPushButton("选择目录…")
        choose.clicked.connect(self._choose)
        self.this_pc = QPushButton("此电脑（全选）")
        self.this_pc.setToolTip("选中当前可访问的本地磁盘和外接存储；不自动扫描。")
        self.this_pc.clicked.connect(self._select_this_pc)
        self.start = QPushButton("分析空间")
        self.start.clicked.connect(self._scan)
        self.hash = QPushButton("查找完全重复（SHA-256）")
        self.hash.clicked.connect(lambda: self._duplicates("hash"))
        self.joint = QPushButton("联合查重…")
        self.joint.clicked.connect(self._joint_duplicates)
        self.names = QPushButton("查找同名")
        self.names.clicked.connect(lambda: self._duplicates("name"))
        self.pause = QPushButton("暂停")
        self.pause.setEnabled(False)
        self.pause.clicked.connect(self.toggle_pause)
        self.status = QLabel("请选择目录。扫描只读，不会自动清理任何文件。")
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        controls = QHBoxLayout()
        for w in (self.path, choose, self.this_pc, self.start, self.hash, self.joint, self.names, self.pause):
            controls.addWidget(w, 1 if w is self.path else 0)
        self.age = QSpinBox()
        self.age.setRange(1, 36_500)
        self.age.setValue(365)
        self.age.setSuffix(" 天")
        self.keep = QComboBox()
        self.keep.addItems(["优先保留较新", "优先保留路径较短"])
        self.preferred = QLineEdit()
        self.preferred.setPlaceholderText("可选：优先保留的目录")
        pick_keep = QPushButton("选择…")
        pick_keep.clicked.connect(lambda: self._choose(True))
        self.min_duplicate_size = QComboBox()
        self.min_duplicate_size.setAccessibleName("完全查重的最小文件大小")
        self.min_duplicate_size.setToolTip("只影响手动完全查重；默认不限制大小。不影响照片查重或智能去重。")
        self.min_duplicate_size.addItem("完全查重：全部大小", 0)
        for mib in (1, 10, 100):
            self.min_duplicate_size.addItem(f"完全查重：≥ {mib} MiB", mib * 1024**2)
        options = QHBoxLayout()
        for w in (QLabel("长期未修改："), self.age, self.keep, self.preferred, pick_keep, self.min_duplicate_size):
            options.addWidget(w, 1 if w is self.preferred else 0)
        self.scope_controls = (self.path, choose, self.age, self.keep, self.preferred, pick_keep, self.min_duplicate_size)
        self.tabs = QTabWidget()
        self.overview_tab = QWidget()
        layout = QVBoxLayout(self.overview_tab)
        self.summary = QLabel("尚未分析")
        self.summary.setWordWrap(True)
        self.summary.setTextFormat(Qt.TextFormat.PlainText)
        self.space_pick = QComboBox()
        self.space_pick.setAccessibleName("查看各盘空间结果")
        self.space_pick.currentIndexChanged.connect(self._show_space_drive)
        self.space_pick.hide()
        layout.addWidget(self.space_pick)
        layout.addWidget(self.summary)
        map_nav = QHBoxLayout()
        self.map_back = QPushButton("返回容量总图")
        self.map_back.clicked.connect(self._reset_map_focus)
        self.map_back.hide()
        self.map_focus = QLabel("双击较大的文件夹可展开容量图。")
        self.map_focus.setTextFormat(Qt.TextFormat.PlainText)
        self.map_focus.setWordWrap(True)
        map_nav.addWidget(self.map_back)
        map_nav.addWidget(self.map_focus, 1)
        layout.addLayout(map_nav)
        self.map = _Treemap()
        self.map.selected.connect(self._map_tile_open)
        self.map_focused = False
        layout.addWidget(self.map, 1)
        self.trend = _Trend()
        layout.addWidget(self.trend)
        self.tabs.addTab(self.overview_tab, "容量地图与趋势")
        self.detail_tab = QWidget()
        layout = QVBoxLayout(self.detail_tab)
        self.mode = QComboBox()
        self.mode.addItems(["最大文件", "最大目录", "按类型", "空目录", "临时文件", "长期未修改", "跳过项"])
        self.mode.currentIndexChanged.connect(self._details)
        layout.addWidget(self.mode)
        self.detail = self._table()
        self.detail.cellDoubleClicked.connect(lambda row, col: self._reveal_row(self.detail, row))
        layout.addWidget(self.detail)
        self.tabs.addTab(self.detail_tab, "详细排行")
        self.duplicates_tab = QWidget()
        layout = QVBoxLayout(self.duplicates_tab)
        self.dup_summary = QLabel("尚未扫描。同名不代表内容相同；保留建议不是删除命令。")
        self.dup_summary.setWordWrap(True)
        self.dup_summary.setTextFormat(Qt.TextFormat.PlainText)
        volume_actions = QHBoxLayout()
        self.volume_add = QPushButton("添加目录并后台扫描…")
        self.volume_add.clicked.connect(self._choose_volume_root)
        self.volume_stop = QPushButton("停止后台扫描")
        self.volume_stop.setEnabled(False)
        self.volume_stop.clicked.connect(self.stop_volume_scans)
        self.volume_now = QPushButton("现在扫描")
        self.volume_now.setEnabled(False)
        self.volume_now.clicked.connect(self._scan_next_volume)
        volume_actions.addWidget(self.volume_add)
        volume_actions.addWidget(self.volume_now)
        volume_actions.addWidget(self.volume_stop)
        self.volume_pick = QComboBox()
        self.volume_pick.setAccessibleName("选择省空间预览目录")
        self.volume_view = QPushButton("查看预览")
        self.volume_view.setEnabled(False)
        self.volume_view.clicked.connect(self._show_volume_preview)
        self.volume_pick.currentIndexChanged.connect(self._volume_pick_changed)
        volume_actions.addWidget(self.volume_pick, 1)
        volume_actions.addWidget(self.volume_view)
        layout.addLayout(volume_actions)
        self.volume_info = QLabel("同盘省空间预览：只扫描手动添加的目录。不会合并、移动或删除文件。")
        self.volume_info.setTextFormat(Qt.TextFormat.PlainText)
        self.volume_info.setWordWrap(True)
        layout.addWidget(self.volume_info)
        layout.addWidget(self.dup_summary)
        explanation = QLabel("只想省空间并保持原路径时，不要用回收站。"
            "回收会移走所选文件，原路径不再可用，不会留下快捷方式；软件按原路径找图可能失败。"
            "本页的同盘预览不改动文件，软件透明压缩请用「软件压缩」页。")
        explanation.setWordWrap(True)
        explanation.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(explanation)
        self.dup = self._table()
        self.dup.cellDoubleClicked.connect(lambda row, col: self._reveal_row(self.dup, row))
        self.dup.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.dup.itemSelectionChanged.connect(self._update_recycle_enabled)
        layout.addWidget(self.dup)
        actions = QHBoxLayout()
        copy = QPushButton("复制所选路径")
        copy.clicked.connect(self._copy_selected)
        self.remove_consent = QCheckBox("允许从原路径移走副本（不是压缩）")
        self.remove_consent.setEnabled(False)
        self.remove_consent.toggled.connect(self._update_recycle_enabled)
        layout.addWidget(self.remove_consent)
        self.recycle = QPushButton("移入回收站（原路径会消失）…")
        self.recycle.clicked.connect(self._request_recycle)
        self.recycle.setEnabled(False)
        self.recycle.setToolTip("不会留下快捷方式，按原路径打开可能失败。校验后还要确认；不会移走每组建议保留项。")
        actions.addWidget(copy)
        self.export_duplicates = QPushButton("导出当前查重结果…")
        self.export_duplicates.setToolTip("只导出本页已列出的分组和完整路径；不会读取或修改原文件。")
        self.export_duplicates.setEnabled(False)
        self.export_duplicates.clicked.connect(self._export_duplicates)
        actions.addWidget(self.export_duplicates)
        actions.addWidget(self.recycle)
        self.archive_plan = QPushButton("跨盘归档计划…")
        self.archive_plan.setEnabled(False)
        self.archive_plan.clicked.connect(self._request_archive_plan)
        actions.addWidget(self.archive_plan)
        actions.addStretch()
        layout.addLayout(actions)
        self.tabs.addTab(self.duplicates_tab, "重复文件")
        self.archive_tab = QWidget()
        archive_layout = QVBoxLayout(self.archive_tab)
        self.archive_summary = QLabel()
        self.archive_summary.setTextFormat(Qt.TextFormat.PlainText)
        self.archive_summary.setWordWrap(True)
        self.archive_summary.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        archive_layout.addWidget(self.archive_summary)
        self.archive_sources = self._table()
        archive_layout.addWidget(self.archive_sources)
        self.smart_dedup = SmartDedupPanel(self.history_path.parent, self._run, _size)
        self.tabs.addTab(self.smart_dedup, "智能去重")
        self.block_archive = BlockArchivePanel(
            lambda func, receiver, **opts: self._run(func, receiver, pausable=False, **opts), _size)
        self.tabs.addTab(self.block_archive, "分块备份")
        layout = QVBoxLayout(self)
        layout.addLayout(controls)
        layout.addLayout(options)
        layout.addWidget(self.status)
        layout.addWidget(self.tabs, 1)
        self.path.textChanged.connect(self._invalidate_scan_scope)
        self.min_duplicate_size.currentIndexChanged.connect(self._invalidate_duplicate_scope)

    def set_root(self, path):
        if self.worker is not None or self.closing:
            return False
        self.selected_drives = {}
        self.path.setReadOnly(False)
        self.path.setText(os.fspath(path))
        return True

    @Slot()
    def _invalidate_scan_scope(self):
        had_report = self.report is not None
        self._invalidate_duplicate_scope()
        if had_report:
            self._clear_space_report()
            self.status.setText("分析范围已更改，请重新分析空间。")

    @Slot()
    def _invalidate_duplicate_scope(self):
        if self._clear_duplicate_report():
            self.dup_summary.setText("扫描范围已更改，请重新查重。")
            self.status.setText("扫描范围已更改，请重新查重。")

    def _clear_duplicate_report(self):
        had_result = self.duplicate_report is not None
        self.duplicate_report = None
        self.remove_consent.setChecked(False)
        self.remove_consent.setEnabled(False)
        self.dup.setRowCount(0)
        self.archive_sources.setRowCount(0)
        index = self.tabs.indexOf(self.archive_tab)
        if index >= 0:
            self.tabs.removeTab(index)
        self._update_recycle_enabled()
        return had_result

    def _select_this_pc(self):
        if self.worker is not None or self.closing:
            return
        found = scan_drive_snapshot()
        if not found:
            self.status.setText("未找到可访问的本地盘。也可以手动选择目录。")
            return
        # A volume can change while retaining exactly the same drive letter and label.
        self._invalidate_scan_scope()
        self.selected_drives = found
        self.path.setReadOnly(True)
        self.path.setText("此电脑：" + "、".join(found))
        self.remove_consent.setChecked(False)
        self.remove_consent.setEnabled(False)
        self.status.setText(f"已选 {len(found)} 个盘。选择「分析空间」或「查找完全重复」开始；只读。")

    @staticmethod
    def _volume_guard(selected):
        identities = {os.path.normcase(root): guid for root, guid in selected.items()}

        def verify(path):
            root = Path(path).anchor or os.fspath(path)
            expected = identities.get(os.path.normcase(root))
            if expected is None:
                raise ValueError("扫描范围已变化，请重新选择。")
            if volume_identity(root) != expected:
                raise ValueError(f"{root} 已断开或换盘，请重新点击「此电脑（全选）」。")
        return verify

    def cancel_scan(self):
        if self.worker is not None:
            self.worker.cancel.set()
            self.pause.setEnabled(False)
            self.status.setText("正在安全结束当前任务…")

    def shutdown(self):
        self.closing = True
        self.volume_timer.stop()
        if self.worker is not None and not self.worker.cancel.is_set():
            self.cancel_scan()
        return self.worker is None

    @Slot()
    def toggle_pause(self):
        if self.worker is None or self.closing or not self.pausable:
            return
        token = self.worker.cancel
        wanted = not token.paused
        if token.set_paused(wanted):
            self.pause.setText("继续" if wanted else "暂停")
            self.status.setText("正在暂停，等待当前步骤安全结束…" if wanted else "已继续…")

    @Slot()
    def _paused(self):
        if self.worker is not None and self.worker.cancel.paused:
            self.status.setText("已暂停。点「继续」接着处理；关闭软件会结束本次任务。")

    def _choose(self, preferred=False):
        if self.worker is not None or self.closing:
            return
        field = self.preferred if preferred else self.path
        fallback = str(Path.home()) if self.selected_drives else self.path.text()
        path = QFileDialog.getExistingDirectory(self, "选择目录", (field.text() if preferred else "") or fallback)
        if path and self.worker is None and not self.closing:
            if preferred:
                field.setText(path)
            else:
                self.set_root(path)

    def _table(self):
        table = QTableWidget()
        table.verticalHeader().hide()
        table.horizontalHeader().setStretchLastSection(True)
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setAlternatingRowColors(True)
        return table

    def _populate(self, table, columns, rows):
        table.clear()
        table.setColumnCount(len(columns))
        table.setHorizontalHeaderLabels(columns)
        table.setRowCount(len(rows))
        for row, (values, path) in enumerate(rows):
            for col, value in enumerate(values):
                item = QTableWidgetItem(str(value))
                item.setToolTip("<qt>" + escape(str(value)).replace("\n", "<br>") + "</qt>")
                if col == 0:
                    item.setData(Qt.ItemDataRole.UserRole, path)
                table.setItem(row, col, item)
        table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
        table.setColumnWidth(0, max(185, min(575, int(table.width() * .48))))

    def _reveal_row(self, table, row):
        item = table.item(row, 0)
        if item is not None:
            self._reveal(item.data(Qt.ItemDataRole.UserRole))

    def _reveal(self, path):
        if path:
            self.reveal_requested.emit(path)

    def open_containing_folder(self, path):
        """Alternative to embedding reveal_requested in an existing file browser."""
        target = path if os.path.isdir(path) else os.path.dirname(path)
        return QDesktopServices.openUrl(QUrl.fromLocalFile(target))

    def _run(self, func, receiver, *, message="正在扫描…", progress_bytes=False, pausable=True):
        if self.worker is not None or self.closing:
            return
        self.worker = _Worker(func)
        self.progress_bytes = progress_bytes
        self.pausable = pausable
        self._busy(True)
        self.status.setText(message)
        self.worker.signals.progress.connect(self._progress)
        self.worker.signals.failure.connect(self._failed)
        self.worker.signals.paused.connect(self._paused)

        self.receiver = receiver
        self.worker.signals.finished.connect(self._finished)
        QThreadPool.globalInstance().start(self.worker)

    @Slot(object)
    def _finished(self, result):
        receiver = self.receiver
        self.receiver = None
        self._busy(False)
        if receiver is not None and not self.closing:
            message = receiver(result)
            if isinstance(message, str):
                self.status.setText(message)

    def _busy(self, value):
        for w in (self.start, self.hash, self.joint, self.names, self.this_pc, *self.scope_controls):
            w.setEnabled(not value and not self.closing)
        self.pause.setText("暂停")
        self.pause.setEnabled(value and self.pausable and not self.closing)
        if not value:
            self.worker = None
            self.volume_job = None
        self._update_recycle_enabled()
        self.smart_dedup.set_busy(value)
        self.block_archive.set_busy(value)

    @Slot(object)
    def _progress(self, count):
        if self.worker is not None and not self.worker.cancel.is_set() and not self.worker.cancel.paused:
            if isinstance(count, str):
                self.status.setText(count)
            elif self.progress_bytes:
                self.status.setText(f"已处理 {_size(count)}…")
            else:
                self.status.setText(f"扫描／校验已处理 {count:,} 项…")

    @Slot(str)
    def _failed(self, text):
        self.receiver = None
        if self.volume_job in self.volume_roots:
            self.volume_results[self.volume_job] = "扫描未完成，可再次扫描"
            self._update_volume_info()
        self._busy(False)
        if not self.closing and self.tabs.currentWidget() is self.smart_dedup:
            self.smart_dedup._load()
        self.status.setText(text)

    def _scan(self):
        if self.worker is not None or self.closing:
            return
        root = self.path.text()
        old_days = self.age.value()
        history_path = self.history_path
        selected = dict(self.selected_drives)
        self._clear_space_report()
        if selected:
            verify = self._volume_guard(selected)

            def scan_drives(cancel, progress):
                results = []
                offset = 0
                for drive in selected:
                    verify(drive)
                    report = analyze(drive, cancel=cancel, old_days=old_days,
                                     progress=lambda n: progress(offset + n), before_directory=verify)
                    verify(drive)
                    offset += report.file_count + report.directory_count
                    results.append((report, [], ""))
                if cancel.checkpoint():
                    raise ScanCancelled("扫描已取消")
                # An earlier drive may have disconnected while later drives ran.
                for drive in selected:
                    verify(drive)
                return results

            self._run(scan_drives, self._show_space_batch)
            return
        if not root:
            self._failed("请输入根目录。")
            return

        def run(cancel, progress):
            report = analyze(root, cancel=cancel, progress=progress, old_days=old_days)
            if cancel.is_set():
                raise ScanCancelled("扫描已取消")
            try:
                record_sample(history_path, report)
                history = load_history(history_path, root)
                return report, history, ""
            except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
                return report, [], f"；趋势无法保存：{exc}"

        self._run(run, self._show_report)

    def _clear_space_report(self):
        self.report = None
        self.space_results = []
        self.space_pick.clear()
        self.space_pick.hide()
        self.summary.setText("暂无本次分析结果")
        self._reset_map_focus()
        self.trend.set_rows([])
        self.trend.hide()
        self.detail.setRowCount(0)

    def _show_space_batch(self, results):
        self.space_results = results
        self.space_pick.blockSignals(True)
        self.space_pick.clear()
        self.space_pick.addItems([r.root for r, _, _ in results])
        self.space_pick.blockSignals(False)
        self.space_pick.show()
        self._show_space_drive(0)
        self.status.setText(f"已分析 {len(results)} 个盘。下拉切换各盘的容量结果。")

    def _show_space_drive(self, index):
        if 0 <= index < len(self.space_results):
            self._show_report(self.space_results[index], batch=True)

    def _show_report(self, result, *, batch=False):
        if not batch:
            self.space_results = []
            self.space_pick.hide()
        self.report, history, warning = result
        r = self.report
        self.status.setText(f"分析完成；跳过 {r.skipped_count:,} 项{warning}")
        self.summary.setText(
            f"{r.root}\n卷总容量 {_size(r.capacity)}  |  可用 {_size(r.free)}\n"
            f"{r.file_count:,} 个文件  /  {r.directory_count:,} 个子目录\n"
            f"逻辑容量 {_size(r.logical_bytes)}  |  硬链接去重后 {_size(r.unique_bytes)}（非物理空间）\n"
            f"空目录 {r.empty_count:,} 个  |  临时文件 {r.temporary_count:,} 个  |  长期未修改 {r.old_count:,} 个"
        )
        self._reset_map_focus()
        self.trend.setVisible(not batch)
        self.trend.set_rows(history)
        self._details()
        self.tabs.setCurrentWidget(self.overview_tab)

    def _reset_map_focus(self):
        self.map_focused = False
        self.map_back.hide()
        self.map_focus.setText("双击较大的文件夹可展开容量图。" if self.report and self.report.directory_maps
                               else "双击地图项目可定位到文件或文件夹。")
        self.map.set_entries(self.report.treemap if self.report else ())

    def _map_tile_open(self, path):
        if self.worker is not None or self.closing or self.report is None:
            return
        entries = self.report.directory_maps.get(path) if not self.map_focused else None
        if entries:
            self.map_focused = True
            self.map_back.show()
            self.map_focus.setText(f"容量图：{path}（上方总览和详细排行仍显示原扫描范围）")
            self.map.set_entries(entries)
        else:
            self._reveal(path)

    def _details(self, _index=None):
        r = self.report
        if r is None:
            return
        mode = self.mode.currentIndex()
        if mode == 2:
            total = r.logical_bytes or 1
            rows = [((name, f"{count:,}", _size(n), f"{n / total:.1%}"), None)
                    for name, (count, n) in sorted(r.categories.items(), key=lambda p: -p[1][1])]
            self._populate(self.detail, ["类型", "数量", "逻辑容量", "容量占比"], rows)
        elif mode == 6:
            rows = [((line,), None) for line in r.errors]
            self._populate(self.detail, ["跳过原因（最多显示 80 条）"], rows)
        else:
            files = {0: r.largest, 1: r.folders, 3: r.empty, 4: r.temporary, 5: r.old}[mode]
            rows = [((entry.path, _size(entry.size), _time(entry.modified)), entry.path) for entry in files]
            self._populate(self.detail, ["路径", "逻辑容量", "修改时间"], rows)

    def start_photo_duplicates(self, root, *, exclude=()):
        if not self.set_root(root):
            return False
        self._duplicates("hash", photos_only=True, exclude=exclude)
        return True

    def _duplicates(self, mode, *, photos_only=False, exclude=()):
        if self.worker is not None or self.closing:
            return
        self._clear_duplicate_report()
        self.dup_summary.setText("暂无本次查重结果。")
        root = self.path.text()
        keep = "shortest" if self.keep.currentIndex() else "newest"
        preferred = self.preferred.text() or None
        min_size = self.min_duplicate_size.currentData() if mode == "hash" and not photos_only else 0
        selected = dict(self.selected_drives)
        if selected:
            verify = self._volume_guard(selected)

            def scan_drives(cancel, progress):
                for drive in selected:
                    verify(drive)
                result = find_duplicates(
                    None, roots=tuple(selected), mode=mode, keep=keep, preferred=preferred,
                    cancel=cancel, progress=progress, limit=100, max_group_files=30,
                    photos_only=photos_only, exclude=exclude, hash_cache=self.hash_cache,
                    before_directory=verify, min_size=min_size)
                for drive in selected:
                    verify(drive)
                return result

            self._run(scan_drives, self._show_duplicates)
            return
        if not root:
            self._failed("请输入根目录。")
            return
        self._run(lambda cancel, progress: find_duplicates(
            root, mode=mode, keep=keep, preferred=preferred, cancel=cancel, progress=progress,
            limit=100, max_group_files=30, photos_only=photos_only, exclude=exclude,
            hash_cache=self.hash_cache, min_size=min_size), self._show_duplicates)

    def _joint_duplicates(self):
        from PySide6.QtWidgets import QInputDialog

        suggested = list(self.selected_drives) or (self.volume_roots if len(self.volume_roots) >= 2 else [self.path.text()])
        raw, accepted = QInputDialog.getMultiLineText(
            self, "联合查重", "每行填一个目录的绝对路径。可以比较不同盘，只生成报告。",
            "\n".join(suggested))
        if not accepted:
            return
        roots = tuple(dict.fromkeys(line.strip() for line in raw.splitlines() if line.strip()))
        if not 2 <= len(roots) <= 8 or not all(Path(path).is_absolute() for path in roots):
            self.status.setText("请选择 2–8 个不同的绝对目录路径。")
            return
        if self.worker is not None or self.closing:
            return
        self._clear_duplicate_report()
        self.dup_summary.setText("暂无本次查重结果。")
        min_size = self.min_duplicate_size.currentData()
        self._run(lambda cancel, progress: find_duplicates(
            None, roots=roots, cancel=cancel, progress=progress, limit=100, max_group_files=30,
            hash_cache=self.hash_cache, min_size=min_size), self._show_duplicates)

    def _choose_volume_root(self):
        chosen = QFileDialog.getExistingDirectory(self, "选择要后台扫描的目录",
                                                   str(Path.home()) if self.selected_drives else self.path.text())
        if chosen:
            self.add_volume_root(chosen)

    def add_volume_root(self, chosen):
        root = os.path.abspath(os.path.normpath(chosen))
        if len(self.volume_roots) >= 8:
            self.status.setText("最多添加 8 个扫描目录。")
            return
        if any(os.path.normcase(root) == os.path.normcase(old) for old in self.volume_roots):
            return
        self.volume_roots.append(root)
        self.volume_pick.addItem(root, root)
        self.volume_pick.setCurrentIndex(self.volume_pick.count() - 1)
        self.volume_stop.setEnabled(True)
        self.volume_now.setEnabled(True)
        if not self.volume_timer.isActive():
            self.volume_timer.start()
        self._update_volume_info()
        if self.worker is None:
            self.volume_cursor = len(self.volume_roots) - 1
            self._scan_next_volume()

    def _volume_pick_changed(self, *_):
        self.volume_view.setEnabled(self.volume_pick.currentData() in self.volume_reports)

    def _show_volume_preview(self):
        report = self.volume_reports.get(self.volume_pick.currentData())
        if report:
            self._show_duplicates(report)

    def stop_volume_scans(self):
        self.volume_timer.stop()
        self.volume_roots.clear()
        self.volume_results.clear()
        self.volume_reports.clear()
        self.volume_pick.clear()
        self.volume_cursor = 0
        if self.volume_job:
            self.cancel_scan()
        self.volume_stop.setEnabled(False)
        self.volume_now.setEnabled(False)
        self._update_volume_info()

    def _update_volume_info(self):
        if not self.volume_roots:
            self.volume_info.setText("同盘省空间预览：只扫描手动添加的目录。不会合并、移动或删除文件。")
            return
        self.volume_info.setText("\n".join(
            f"{root}：{self.volume_results.get(root, '尚未完成扫描')}" for root in self.volume_roots
        ) + "\n仅估算独立副本的文件大小，不代表已经释放空间。")

    def _scan_next_volume(self):
        if not self.volume_roots or self.worker is not None:
            return
        root = self.volume_roots[self.volume_cursor % len(self.volume_roots)]
        self.volume_cursor += 1
        self.volume_job = root
        self.volume_results[root] = "正在扫描"
        self._update_volume_info()

        def receive(report):
            if root not in self.volume_roots:
                return
            self.volume_results[root] = (f"{report.group_count:,} 组，估计可省 {_size(report.candidate_bytes)}"
                                         f"；复用 {report.hash_reused:,} 次哈希")
            self._update_volume_info()
            self.volume_reports[root] = report
            self._volume_pick_changed()

        self._run(lambda cancel, progress: find_duplicates(root, cancel=cancel, progress=progress,
                    limit=100, max_group_files=30, volume_only=True, hash_cache=self.hash_cache), receive)

    def _show_duplicates(self, report, *, focus=True):
        self.duplicate_report = report
        self.remove_consent.setChecked(False)
        self.remove_consent.setEnabled(report.mode == "hash" and not (report.volume_only or report.joint or self.selected_drives) and bool(report.groups))
        self.status.setText(f"重复扫描完成；跳过 {report.skipped_count:,} 项")
        label = "主内容相同（SHA-256 + 大小）；备用数据流和权限未参与分组；硬链接别名不算独立副本" if report.mode == "hash" else "名称相同并不代表内容相同"
        if report.mode == "hash":
            label += (f"。复用 {report.hash_reused:,} 次哈希，读取内容计算 {report.hash_read:,} 次"
                      "（大文件的抽样与完整哈希分别统计）")
        if report.min_size:
            label += f"。只检查大小至少为 {_size(report.min_size)} 的文件"
        problems = "\n" + "\n".join(report.errors[:3]) if report.errors else ""
        self.dup_summary.setText(
            f"{report.root}  |  找到 {report.group_count:,} 组（最多显示 100 组，每组 30 项）\n"
            f"{'跨目录只读。' if report.joint else '同盘只读预览。' if report.volume_only else ''}{'仅检查图片。' if report.photos_only else ''}{label}。双击路径定位文件；建议仅供参考。{problems}"
        )
        rows = []
        for group_no, group in enumerate(report.groups, 1):
            for file in group.files:
                advice = "建议保留" if group.mode == "hash" and file.path == group.keep else ""
                rows.append(((file.path, _size(file.size), _time(file.modified),
                              f"#{group_no} · {group.duplicate_count} 项", advice), file.path))
        self._populate(self.dup, ["路径", "大小", "修改时间", "分组", "建议"], rows)
        if focus:
            self.tabs.setCurrentWidget(self.duplicates_tab)
        self._update_recycle_enabled()

    def _selected_duplicates(self):
        return [self.dup.item(row.row(), 0).data(Qt.ItemDataRole.UserRole)
                for row in self.dup.selectionModel().selectedRows()
                if self.dup.item(row.row(), 0) is not None]

    def _copy_selected(self):
        selected = self._selected_duplicates()
        if selected:
            QApplication.clipboard().setText("\n".join(selected))

    def _export_duplicates(self):
        report = self.duplicate_report
        if self.worker is not None or self.closing or report is None or not report.groups:
            return
        filename, _ = QFileDialog.getSaveFileName(
            self, "保存查重结果（含完整路径）", "查重结果.txt", "文本文件 (*.txt)",
            options=QFileDialog.Option.DontConfirmOverwrite)
        if not filename or self.worker is not None or self.closing or report is not self.duplicate_report:
            return
        def work(cancel, _):
            try:
                target = write_duplicate_report(report, filename, cancel=cancel)
            except FileExistsError:
                return "未导出：同名文件已存在，请另取文件名。"
            return f"已导出本页查重结果：{target}"

        self._run(work, lambda status: status, message="正在保存查重结果…", pausable=False)

    def _eligible_duplicates(self):
        report = self.duplicate_report
        if self.selected_drives or report is None or report.mode != "hash" or report.volume_only or report.joint:
            return set()
        return {f.path for group in report.groups for f in group.files if f.path != group.keep}

    def _update_recycle_enabled(self):
        if not hasattr(self, "recycle"):
            return
        report = self.duplicate_report
        self.export_duplicates.setEnabled(not self.closing and self.worker is None
                                          and bool(report and report.groups))
        paths = self._selected_duplicates()
        self.recycle.setEnabled(self.worker is None and self.remove_consent.isChecked() and bool(paths)
                                and set(paths).issubset(self._eligible_duplicates()))
        self.archive_plan.setEnabled(os.name == "nt" and self.worker is None
                                     and self._archive_group(paths) is not None)

    def _archive_group(self, paths):
        report = self.duplicate_report
        if report is None or report.mode != "hash" or report.volume_only or not 2 <= len(paths) <= 30:
            return None
        selected = set(paths)
        return next((group for group in report.groups
                     if selected.issubset(file.path for file in group.files if file.identity_known)), None)

    def _request_archive_plan(self):
        paths = self._selected_duplicates()
        group = self._archive_group(paths)
        if self.worker is not None or group is None:
            return
        target = QFileDialog.getExistingDirectory(self, "选择用来估算容量的归档目录")
        if target:
            self._run(lambda cancel, progress: archive_preview(
                paths, target, digest=group.key, size=group.files[0].size, cancel=cancel, progress=progress),
                self._show_archive_plan, message="正在复核原文件与归档卷…")

    def _show_archive_plan(self, plan):
        checked = "；".join(plan.issues) or "所选文件已通过内容、身份、所有者、组和访问控制列表复核。"
        target = plan.target_volume or "卷身份未知"
        logical = _size(plan.logical_savings) if plan.logical_savings is not None else "待通过复核"
        per_volume = {}
        for item in plan.candidates:
            if not item.reason:
                drive = Path(item.path).anchor
                per_volume[drive] = per_volume.get(drive, 0) + plan.bytes_per_copy
        retained = "，".join(f"{drive} 保留 {_size(size)}" for drive, size in per_volume.items())
        self.archive_summary.setText(
            f"{checked}\n归档目录 {plan.target} · {target} · 可用 {_size(plan.free_bytes)}\n"
            f"暂存时目标卷新增约 {_size(plan.bytes_per_copy)}。"
            f"{'本地备份 ' + retained + '。' if retained else ''}"
            f"释放本地备份后的逻辑节省 {logical}。\n"
            "本页只生成计划。真正归档会让所选路径共享同一对象，归档卷离线时这些路径无法打开。"
            "要自动归档，请在「智能去重」页选择范围和归档位置后开始。")
        rows = [((item.path, item.volume or "未知", _size(plan.bytes_per_copy),
                  item.reason or "通过文件复核"), item.path) for item in plan.candidates]
        self._populate(self.archive_sources, ["原路径", "源卷", "各副本逻辑大小", "复核结果"], rows)
        if self.tabs.indexOf(self.archive_tab) < 0:
            self.tabs.addTab(self.archive_tab, "跨盘归档计划")
        self.tabs.setCurrentWidget(self.archive_tab)
        return "归档计划已生成"

    def _request_recycle(self):
        paths = self._selected_duplicates()
        if (not self.remove_consent.isChecked() or self.worker is not None or not paths
                or not set(paths).issubset(self._eligible_duplicates())):
            return
        self.remove_consent.setChecked(False)
        self.recycle_requested.emit(paths)
