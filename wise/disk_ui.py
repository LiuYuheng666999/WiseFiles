"""Qt widgets for the read-only disk and duplicates module."""
from __future__ import annotations

from datetime import datetime
from html import escape
import os
import sqlite3
from pathlib import Path
from threading import Event

from PySide6.QtCore import QObject, QRunnable, QRectF, Qt, QStandardPaths, QThreadPool, QTimer, Signal, Slot
from PySide6.QtGui import QColor, QDesktopServices, QPainter, QPen
from PySide6.QtCore import QUrl
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QFileDialog, QComboBox, QHeaderView, QHBoxLayout, QLabel, QLineEdit,
    QPushButton, QSpinBox, QTabWidget, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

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
    progress = Signal(int)
    finished = Signal(object)
    failure = Signal(str)


class _Worker(QRunnable):
    def __init__(self, func):
        super().__init__()
        self.func = func
        self.cancel = Event()
        self.signals = _Signals()

    def run(self):
        try:
            result = self.func(self.cancel, self.signals.progress.emit)
        except ScanCancelled as exc:
            self.signals.failure.emit(str(exc))
        except Exception as exc:
            self.signals.failure.emit(f"扫描失败：{exc}")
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
        self.report = None
        self.duplicate_report = None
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
        self.start = QPushButton("分析空间")
        self.start.clicked.connect(self._scan)
        self.hash = QPushButton("查找完全重复（SHA-256）")
        self.hash.clicked.connect(lambda: self._duplicates("hash"))
        self.joint = QPushButton("联合查重…")
        self.joint.clicked.connect(self._joint_duplicates)
        self.names = QPushButton("查找同名")
        self.names.clicked.connect(lambda: self._duplicates("name"))
        self.cancel = QPushButton("取消")
        self.cancel.setEnabled(False)
        self.cancel.clicked.connect(self.cancel_scan)
        self.status = QLabel("请选择目录。扫描只读，不会自动清理任何文件。")
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        controls = QHBoxLayout()
        for w in (self.path, choose, self.start, self.hash, self.joint, self.names, self.cancel):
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
        options = QHBoxLayout()
        for w in (QLabel("长期未修改："), self.age, self.keep, self.preferred, pick_keep):
            options.addWidget(w, 1 if w is self.preferred else 0)
        self.tabs = QTabWidget()
        self.overview_tab = QWidget()
        layout = QVBoxLayout(self.overview_tab)
        self.summary = QLabel("尚未分析")
        self.summary.setWordWrap(True)
        self.summary.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.summary)
        self.map = _Treemap()
        self.map.selected.connect(self._reveal)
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
        actions.addWidget(self.recycle)
        actions.addStretch()
        layout.addLayout(actions)
        self.tabs.addTab(self.duplicates_tab, "重复文件")
        layout = QVBoxLayout(self)
        layout.addLayout(controls)
        layout.addLayout(options)
        layout.addWidget(self.status)
        layout.addWidget(self.tabs, 1)

    def set_root(self, path):
        self.path.setText(os.fspath(path))

    def cancel_scan(self):
        if self.worker is not None:
            self.worker.cancel.set()
            self.status.setText("正在取消扫描…")

    def _choose(self, preferred=False):
        field = self.preferred if preferred else self.path
        path = QFileDialog.getExistingDirectory(self, "选择目录", field.text() or self.path.text())
        if path:
            field.setText(path)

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

    def _run(self, func, receiver):
        if self.worker is not None:
            return
        self.worker = _Worker(func)
        self._busy(True)
        self.status.setText("正在扫描…")
        self.worker.signals.progress.connect(self._progress)
        self.worker.signals.failure.connect(self._failed)

        self.receiver = receiver
        self.worker.signals.finished.connect(self._finished)
        QThreadPool.globalInstance().start(self.worker)

    @Slot(object)
    def _finished(self, result):
        receiver = self.receiver
        self.receiver = None
        self._busy(False)
        if receiver is not None:
            receiver(result)

    def _busy(self, value):
        for w in (self.start, self.hash, self.joint, self.names):
            w.setEnabled(not value)
        self.cancel.setEnabled(value)
        if not value:
            self.worker = None
            self.volume_job = None
        self._update_recycle_enabled()

    @Slot(int)
    def _progress(self, count):
        if self.worker is not None and not self.worker.cancel.is_set():
            self.status.setText(f"扫描／校验已处理 {count:,} 项…")

    @Slot(str)
    def _failed(self, text):
        self.receiver = None
        if self.volume_job in self.volume_roots:
            self.volume_results[self.volume_job] = "扫描未完成，可再次扫描"
            self._update_volume_info()
        self._busy(False)
        self.status.setText(text)

    def _scan(self):
        root = self.path.text()
        old_days = self.age.value()
        history_path = self.history_path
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

    def _show_report(self, result):
        self.report, history, warning = result
        r = self.report
        self.status.setText(f"分析完成；跳过 {r.skipped_count:,} 项{warning}")
        self.summary.setText(
            f"{r.root}\n卷总容量 {_size(r.capacity)}  |  可用 {_size(r.free)}\n"
            f"{r.file_count:,} 个文件  /  {r.directory_count:,} 个子目录\n"
            f"逻辑容量 {_size(r.logical_bytes)}  |  硬链接去重后 {_size(r.unique_bytes)}（非物理空间）\n"
            f"空目录 {r.empty_count:,} 个  |  临时文件 {r.temporary_count:,} 个  |  长期未修改 {r.old_count:,} 个"
        )
        self.map.set_entries(r.treemap)
        self.trend.set_rows(history)
        self._details()
        self.tabs.setCurrentWidget(self.overview_tab)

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
        if self.worker is not None:
            return False
        self.set_root(root)
        self._duplicates("hash", photos_only=True, exclude=exclude)
        return True

    def _duplicates(self, mode, *, photos_only=False, exclude=()):
        root = self.path.text()
        keep = "shortest" if self.keep.currentIndex() else "newest"
        preferred = self.preferred.text() or None
        if not root:
            self._failed("请输入根目录。")
            return
        self._run(lambda cancel, progress: find_duplicates(
            root, mode=mode, keep=keep, preferred=preferred, cancel=cancel, progress=progress,
            limit=100, max_group_files=30, photos_only=photos_only, exclude=exclude,
            hash_cache=self.hash_cache), self._show_duplicates)

    def _joint_duplicates(self):
        from PySide6.QtWidgets import QInputDialog

        suggested = self.volume_roots if len(self.volume_roots) >= 2 else [self.path.text()]
        raw, accepted = QInputDialog.getMultiLineText(
            self, "联合查重", "每行填一个目录的绝对路径。可以比较不同盘，只生成报告。",
            "\n".join(suggested))
        if not accepted:
            return
        roots = tuple(dict.fromkeys(line.strip() for line in raw.splitlines() if line.strip()))
        if not 2 <= len(roots) <= 8 or not all(Path(path).is_absolute() for path in roots):
            self.status.setText("请选择 2–8 个不同的绝对目录路径。")
            return
        self._run(lambda cancel, progress: find_duplicates(
            None, roots=roots, cancel=cancel, progress=progress, limit=100, max_group_files=30,
            hash_cache=self.hash_cache), self._show_duplicates)

    def _choose_volume_root(self):
        chosen = QFileDialog.getExistingDirectory(self, "选择要后台扫描的目录",
                                                   self.path.text() or str(Path.home()))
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
        self.remove_consent.setEnabled(report.mode == "hash" and not (report.volume_only or report.joint) and bool(report.groups))
        self.status.setText(f"重复扫描完成；跳过 {report.skipped_count:,} 项")
        label = "主内容相同（SHA-256 + 大小）；备用数据流和权限未参与分组；硬链接别名不算独立副本" if report.mode == "hash" else "名称相同并不代表内容相同"
        if report.mode == "hash":
            label += (f"。复用 {report.hash_reused:,} 次哈希，读取内容计算 {report.hash_read:,} 次"
                      "（大文件的抽样与完整哈希分别统计）")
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

    def _eligible_duplicates(self):
        report = self.duplicate_report
        if report is None or report.mode != "hash" or report.volume_only or report.joint:
            return set()
        return {f.path for group in report.groups for f in group.files if f.path != group.keep}

    def _update_recycle_enabled(self):
        if not hasattr(self, "recycle"):
            return
        paths = self._selected_duplicates()
        self.recycle.setEnabled(self.worker is None and self.remove_consent.isChecked() and bool(paths)
                                and set(paths).issubset(self._eligible_duplicates()))

    def _request_recycle(self):
        paths = self._selected_duplicates()
        if (not self.remove_consent.isChecked() or self.worker is not None or not paths
                or not set(paths).issubset(self._eligible_duplicates())):
            return
        self.remove_consent.setChecked(False)
        self.recycle_requested.emit(paths)
