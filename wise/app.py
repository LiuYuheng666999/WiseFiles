from __future__ import annotations

import argparse
import sqlite3
import uuid
from datetime import datetime, timedelta
import os
from pathlib import Path
import stat
import sys
from threading import Event
from time import monotonic

from PySide6.QtCore import QMimeData, QSettings, QTimer, Qt, QThreadPool, QUrl, Signal
from PySide6.QtGui import QAction, QDesktopServices, QKeySequence, QShortcut
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QCheckBox, QComboBox, QDockWidget, QFileDialog, QFrame,
    QFormLayout, QHBoxLayout, QInputDialog, QLabel, QLineEdit, QListWidget, QMainWindow, QMenu,
    QMessageBox, QPlainTextEdit, QProgressBar, QSplitter, QTabWidget, QToolButton, QVBoxLayout, QWidget)

from .assistant import interpret, search_content
from .batch import convert_images, create_zip, extract_zip, file_metadata, plan_zip, sha256_file, write_manifest
from .background import forget_recycled_entries, verify_recycle_entry
from .browser import BrowserPane
from .background_ui import BackgroundPanel
from .background_watch import NativeChanges
from .people_ui import PeoplePanel
from . import DISPLAY_NAME, __version__
from .disk import category_for, duplicate_recycle_verifier, plan_duplicate_recycle
from .disk_ui import DiskPanel
from .cold_ui import ColdPanel
from .glass_ui import (apply_glass_theme, glass_file_icon, glass_icon, install_glass_font,
                       install_menu_chrome, module_navigation)
from .index import Index
from .ops import OperationError, Operations
from .photos import GemmaEncoder, search_photos
from .preview import Preview
from .state import State, data_directory, path_key
from .search_presets import CATEGORIES, MAX_PRESETS, advanced_filters, preset
from .widgets import Job, Results, button, human_size


APP_ID = "WiseFiles"
CUT = "application/x-wisefiles-cut"
DANGEROUS = {".exe", ".com", ".scr", ".msi", ".msp", ".bat", ".cmd", ".ps1", ".psm1",
             ".vbs", ".vbe", ".js", ".jse", ".wsf", ".wsh", ".hta", ".lnk", ".url", ".reg",
             ".cpl", ".pif", ".jar", ".appref-ms", ".application", ".msc", ".chm", ".sh", ".py"}
INSTALLERS = {"exe", "msi", "msix", "appx", "msixbundle", "appxbundle"}
PAGE = 250


def yes(widget, title, content):
    msg = QMessageBox(widget)
    msg.setWindowTitle(title)
    msg.setIcon(QMessageBox.Icon.Question)
    msg.setTextFormat(Qt.TextFormat.PlainText)
    msg.setText(content)
    msg.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
    msg.setDefaultButton(QMessageBox.StandardButton.No)
    return msg.exec() == QMessageBox.StandardButton.Yes


def plain(parent, title, content):
    msg = QMessageBox(parent)
    msg.setIcon(QMessageBox.Icon.Information)
    msg.setWindowTitle(title)
    msg.setTextFormat(Qt.TextFormat.PlainText)
    msg.setText(str(content))
    msg.exec()


def limit_text(items, n=12):
    return "\n".join(str(x) for x in items[:n]) + (f"\n… 还有 {len(items)-n} 项" if len(items) > n else "")


def is_link(path):
    s = path.lstat()
    return stat.S_ISLNK(s.st_mode) or bool(getattr(s, "st_file_attributes", 0) & 0x400)


class Window(QMainWindow):
    index_event = Signal(object)
    def __init__(self, home):
        super().__init__()
        self.setWindowTitle(f"{DISPLAY_NAME} {__version__}")
        self.resize(1460, 900)
        self.setMinimumSize(800, 550)
        self.state = State(home)
        self.appearance = QSettings(str(self.state.directory / "appearance.ini"), QSettings.Format.IniFormat, self)
        self.ops = Operations(home / "operations.jsonl")
        try:
            self.index = Index(home / "index.sqlite3")
        except sqlite3.DatabaseError as exc:
            if not any(k in str(exc).lower() for k in ("malformed", "not a database", "file is encrypted")):
                raise
            backup = home / ("damaged-index-" + uuid.uuid4().hex)
            backup.mkdir()
            for name in ("index.sqlite3", "index.sqlite3-wal", "index.sqlite3-shm"):
                path = home / name
                if path.is_file():
                    path.rename(backup / name)
            self.index = Index(home / "index.sqlite3")
        self.read_pool = QThreadPool(self)
        self.read_pool.setMaxThreadCount(4)
        self.op_pool = QThreadPool(self)
        self.op_pool.setMaxThreadCount(1)
        self.jobs = {}
        self.watchers = {}
        self.task_id = 0
        self.visible_result = None
        self.offset = 0
        self.search_generation = 0
        self.index_paused = False
        self.closing = False
        self._build()
        self.index_timer = QTimer(self); self.index_timer.setSingleShot(True); self.index_timer.setInterval(1000)
        self.index_timer.timeout.connect(self.refresh_current_search)
        self.index_event.connect(self.on_index_report, Qt.ConnectionType.QueuedConnection)
        self.apply_theme()
        self.refresh_locations()
        for root in self.state.settings["roots"]:
            if isinstance(root, str) and Path(root).is_dir():
                self.watch(root, report=False)

    def _build(self):
        self.setObjectName("glassWindow")
        self.setContentsMargins(8, 0, 8, 0)
        workspace = QFrame()
        workspace.setObjectName("glassWorkspace")
        workspace_layout = QVBoxLayout(workspace)
        workspace_layout.setContentsMargins(8, 8, 8, 8)
        self.pages = QTabWidget()
        workspace_layout.addWidget(self.pages)
        self.setCentralWidget(workspace)
        self.panes = [BrowserPane(category_rules=self.state.settings["rules"]) for _ in range(2)]
        self.active = self.panes[0]
        self.pair = QSplitter(Qt.Orientation.Horizontal)
        self.pair.setObjectName("glassFilePanes")
        self.pair.setHandleWidth(8)
        for p in self.panes:
            self.pair.addWidget(p)
            p.locationChanged.connect(lambda path, p=p: self.visited(p, path))
            p.selectionChanged.connect(lambda items, p=p: self.preview_paths(items) if p is self.active else None)
            p.activatedFile.connect(self.open_file)
            p.actionRequested.connect(lambda action, p=p: self.file_action(action, p))
            p.dropped.connect(self.drop)
            if hasattr(p, "focused"):
                p.focused.connect(self.activate_pane)
        self.pair.setSizes([600, 600])
        self.panes[1].setVisible(self.state.settings["dual"])
        self.pages.addTab(self.pair, "文件")
        self._build_search()
        self.disk = DiskPanel(history_path=self.state.directory / "disk-history.sqlite3")
        self.disk.reveal_requested.connect(self.reveal)
        if hasattr(self.disk, "recycle_requested"):
            self.disk.recycle_requested.connect(self.recycle_duplicates)
        self.pages.addTab(self.disk, "空间与重复")
        self.disk.tabs.addTab(ColdPanel(self.run_job, self.state.directory / "cold-compression"), "软件压缩")
        self._build_assistant()
        self._build_tasks()
        self._build_photo_search()
        self.background = BackgroundPanel(
            self.state, self.photo_encoder, location=lambda: self.active.location(),
            can_start=lambda: self.photo_cancel is None and not self.closing,
            hold_model=self.photo_idle.stop, release_model=self.photo_idle.start,
        )
        self.background.results.reveal.connect(self.reveal_classified)
        self.background.results.selection.connect(self.preview_paths)
        self.background.gallery.reveal.connect(self.reveal_classified)
        self.background.gallery.selection.connect(self.preview_paths)
        self.background.recycle_requested.connect(self.recycle_classified)
        self.background.photo_duplicates_requested.connect(self.find_classified_photo_duplicates)
        self.pages.addTab(self.background, "后台分类")
        self.people = PeoplePanel(self.state, self.background, reveal=self.reveal_classified)
        self.pages.addTab(self.people, "人物相册")
        self._build_locations()
        self.preview = Preview()
        self.preview.setObjectName("glassPreview")
        self.preview.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self.preview.message.setObjectName("glassPreviewMessage")
        self.preview.message.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview.detail.setProperty("glassSupporting", True)
        dock = QDockWidget("文件预览", self)
        dock.setObjectName("previewDock")
        dock.setWidget(self.preview)
        self.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, dock)
        self.preview_dock = dock
        self.resizeDocks([self.locations_dock, dock], [190, 280], Qt.Orientation.Horizontal)
        self._build_menus()
        self.pages.currentChanged.connect(lambda _: self.preview.set_path(None))
        self.statusBar().showMessage("就绪 · 本地处理 · 默认不扫描整盘")

    def _build_search(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        controls = QHBoxLayout()
        self.search_text = QLineEdit()
        self.search_text.setClearButtonEnabled(True)
        self.search_text.setAccessibleName("搜索文件名")
        self.search_text.setPlaceholderText("搜索已索引的文件名（多个词用空格分隔）")
        self.search_text.returnPressed.connect(self.start_search)
        controls.addWidget(self.search_text, 1)
        button("搜索", self.start_search, controls)
        button("索引此窗格", lambda: self.add_root(self.active.location()), controls)
        button("添加索引目录…", self.pick_root, controls)
        layout.addLayout(controls)
        filters = QHBoxLayout()
        self.search_ext = QLineEdit(); self.search_ext.setPlaceholderText("扩展名，如 pdf")
        self.search_dir = QLineEdit(); self.search_dir.setPlaceholderText("绝对目录")
        self.search_kind = QComboBox(); self.search_kind.addItems(["全部", "文件", "文件夹"])
        self.search_sort = QComboBox(); self.search_sort.addItems(["名称", "大小", "修改时间", "创建时间", "路径"])
        self.search_desc = QCheckBox("倒序")
        for w in (self.search_ext, self.search_dir, self.search_kind, self.search_sort, self.search_desc):
            filters.addWidget(w)
        button("更多筛选…", self.more_filters, filters)
        self.extra_filters = {}
        layout.addLayout(filters)
        quick = QHBoxLayout()
        button("仅当前目录", self.search_here, quick)
        self.search_recency = QComboBox()
        self.search_recency.setAccessibleName("修改时间快捷筛选")
        for label, days in (("任何时间",0),("最近 7 天",7),("最近 30 天",30)):
            self.search_recency.addItem(label, days)
        self.search_recency.activated.connect(lambda _: self.start_search())
        quick.addWidget(self.search_recency)
        button("清除筛选", self.clear_search_filters, quick)
        self.search_presets = QToolButton()
        self.search_presets.setText("常用搜索")
        self.search_presets.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.search_presets.setMenu(QMenu(self.search_presets))
        self.refresh_search_presets()
        quick.addWidget(self.search_presets)
        self.search_filter_note = QLabel()
        self.search_filter_note.setTextFormat(Qt.TextFormat.PlainText)
        quick.addWidget(self.search_filter_note, 1)
        layout.addLayout(quick)
        self.search_results = Results()
        self.bind_results(self.search_results)
        for key, action in (("Return", "open"), ("Enter", "open"),
                            ("Ctrl+Return", "reveal"), ("Ctrl+Enter", "reveal"),
                            ("Ctrl+Shift+C", "copy_path")):
            shortcut = QShortcut(QKeySequence(key), self.search_results.table)
            shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            shortcut.setAutoRepeat(False)
            shortcut.activated.connect(lambda a=action: self.search_result_action(a))
        self.search_results.table.setToolTip("Enter 打开文件；Ctrl+Enter 定位原文件；Ctrl+Shift+C 复制路径")
        layout.addWidget(self.search_results, 1)
        paging = QHBoxLayout()
        self.search_previous = button("上一页", lambda: self.page_by(-PAGE), paging)
        self.search_next = button("下一页", lambda: self.page_by(PAGE), paging)
        self.search_previous.setEnabled(False)
        self.search_next.setEnabled(False)
        button("索引设置…", self.index_settings, paging)
        button("按标签查找…", self.find_tag, paging)
        paging.addStretch()
        layout.addLayout(paging)
        self.pages.addTab(page, "索引搜索")

    def _build_assistant(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        help_text = QLabel("离线助手：试试「找出最大的 100 个文件」、「找出最近三个月没有使用的 PDF」或「整理当前文件夹」。只查找或提出建议，不直接改文件。")
        help_text.setWordWrap(True)
        layout.addWidget(help_text)
        row = QHBoxLayout()
        self.prompt = QLineEdit()
        self.prompt.setPlaceholderText("描述你要找的内容…")
        self.prompt.returnPressed.connect(self.assistant)
        row.addWidget(self.prompt, 1)
        button("分析", self.assistant, row)
        layout.addLayout(row)
        self.ai_results = Results()
        self.bind_results(self.ai_results)
        layout.addWidget(self.ai_results)
        self.pages.addTab(page, "离线助手")

    def _build_tasks(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        self.task_list = QListWidget()
        layout.addWidget(self.task_list, 1)
        self.task_status = QLabel("未运行任务")
        self.task_status.setWordWrap(True)
        layout.addWidget(self.task_status)
        row = QHBoxLayout()
        button("取消所选任务", self.cancel_selected, row)
        button("查看文件操作日志", self.show_log, row)
        row.addStretch()
        layout.addLayout(row)
        self.pages.addTab(page, "任务与日志")

    def _build_photo_search(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        scope = QHBoxLayout()
        self.photo_root = QLineEdit(self.state.settings["photo_root"])
        self.photo_root.setPlaceholderText("选择或输入照片文件夹")
        self.photo_root.setAccessibleName("照片文件夹")
        scope.addWidget(self.photo_root, 1)
        button("选择文件夹…", self.pick_photo_root, scope)
        layout.addLayout(scope)

        request = QHBoxLayout()
        self.photo_query = QLineEdit()
        self.photo_query.setPlaceholderText("例如：夕阳下海边的一只狗")
        self.photo_query.setAccessibleName("照片内容描述")
        self.photo_query.setMaxLength(300)
        self.photo_query.returnPressed.connect(self.start_photo_search)
        request.addWidget(self.photo_query, 1)
        self.photo_translate = QCheckBox("中文转英文")
        self.photo_translate.setChecked(self.state.settings["photo_translate"])
        self.photo_translate.setToolTip("开启后在本机将中文描述翻译成英文再检索")
        request.addWidget(self.photo_translate)
        self.photo_search_button = button("搜索已建库", self.start_photo_search, request)
        self.photo_build_button = button("后台继续建库", self.start_photo_index, request)
        self.photo_cancel_button = button("停止", self.cancel_photo_search, request)
        self.photo_cancel_button.setEnabled(False)
        self.photo_sources_button = button("打开其他位置…", self.open_photo_sources, request)
        self.photo_sources_button.setEnabled(False)
        layout.addLayout(request)

        self.photo_coverage = QLabel("选择相册后可在后台建库，处理进度会保留。")
        self.photo_coverage.setWordWrap(True)
        self.photo_coverage.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.photo_coverage)
        self.photo_results = Results()
        self.bind_results(self.photo_results)
        self.photo_results.selection.connect(lambda _: self.update_photo_sources())
        layout.addWidget(self.photo_results, 1)
        self.photo_cancel = None
        self.photo_job = None
        self.photo_watcher = None
        self.photo_scope = None
        self.photo_continue = False
        self.photo_pending = False
        self.photo_refresh = 0
        self.photo_queued_query = None
        self.photo_encoder = GemmaEncoder(keep_alive=True)
        self.photo_idle = QTimer(self, singleShot=True, interval=300_000)
        self.photo_idle.timeout.connect(self.photo_encoder.close)
        self.photo_poll = QTimer(self, interval=2000)
        self.photo_poll.timeout.connect(self.poll_photo_index)
        self.photo_poll.start()
        self.photo_root.textChanged.connect(self.reset_photo_scope)
        self.photo_page = page
        self.pages.addTab(page, "照片检索")

    def pick_photo_root(self):
        directory = QFileDialog.getExistingDirectory(
            self, "选择照片文件夹", self.photo_root.text() or str(self.active.location()))
        if directory:
            self.photo_root.setText(directory)

    def reset_photo_scope(self):
        self.cancel_photo_search()
        if self.photo_watcher is not None:
            self.photo_watcher.stop()
        self.photo_watcher = None
        self.photo_scope = None
        self.photo_results.set_rows([], "搜索结果将显示在这里。")
        self.photo_coverage.setText("已切换相册。可搜索已建库的照片或继续建库。")

    def selected_photo_sources(self):
        selected = self.photo_results.table.selectionModel().selectedRows()
        return self.photo_results.model.rows[selected[0].row()].get("locations", []) if len(selected) == 1 else []

    def update_photo_sources(self):
        self.photo_sources_button.setEnabled(len(self.selected_photo_sources()) > 1)

    def open_photo_sources(self):
        paths = self.selected_photo_sources()
        if len(paths) > 1:
            chosen, accepted = QInputDialog.getItem(self, "照片的原始位置", "选择要打开的照片", paths, editable=False)
            if accepted and chosen:
                self.open_file(Path(chosen))

    def cancel_photo_search(self):
        was_building = self.photo_continue
        self.photo_continue = False
        self.photo_queued_query = None
        self.photo_cancel_button.setEnabled(False)
        if self.photo_cancel is not None:
            self.photo_cancel.set()
            self.photo_coverage.setText("正在停止，已提交的照片会保留。")
        elif was_building:
            self.photo_coverage.setText("后台建库已暂停，已提交的照片会保留。")

    def prepare_photo_scope(self, root):
        if not Path(root).is_absolute():
            raise ValueError("请选择照片文件夹。")
        exclude = self.background.exclusions()
        key = (path_key(root), exclude)
        if key != self.photo_scope:
            if self.photo_watcher is not None:
                self.photo_watcher.stop()
            self.photo_scope = key
            self.photo_watcher = NativeChanges((root,), exclude)
            self.photo_refresh = 0
            self.photo_pending = True
            self.photo_results.set_rows([], "照片范围已更新。")
        return key

    def save_photo_settings(self, root):
        self.state.settings["photo_root"] = root
        self.state.settings["photo_translate"] = self.photo_translate.isChecked()
        self.state.save()

    def start_photo_index(self):
        root = self.photo_root.text().strip()
        try:
            self.prepare_photo_scope(root)
            self.save_photo_settings(root)
        except (OSError, ValueError) as exc:
            return plain(self, "无法建立照片索引", exc)
        self.photo_continue = True
        self.photo_cancel_button.setEnabled(True)
        self.photo_pending = True
        self.poll_photo_index()

    def poll_photo_index(self):
        if self.closing or not self.photo_continue or self.photo_cancel is not None:
            return
        if self.background.token is not None or self.background.recycling:
            return
        root = self.photo_root.text().strip()
        key = self.prepare_photo_scope(root)
        watcher = self.photo_watcher
        full, changes = watcher.inbox.drain()
        interval = 900 if watcher.healthy else 75
        refresh = bool(full) or monotonic() >= self.photo_refresh + interval
        if refresh or changes or self.photo_pending:
            if refresh:
                self.photo_refresh = monotonic()
            self.run_photo_job(root, key, "", build=True, refresh=refresh, changes=changes)

    def start_photo_search(self):
        root = self.photo_root.text().strip()
        query = self.photo_query.text().strip()
        if not query:
            return plain(self, "无法检索照片", "请输入要找的场景。")
        if self.photo_cancel is not None:
            if self.photo_job == "build":
                self.photo_queued_query = query
                self.photo_cancel.set()
            return
        try:
            key = self.prepare_photo_scope(root)
            self.save_photo_settings(root)
        except (OSError, ValueError) as exc:
            return plain(self, "无法检索照片", exc)
        if self.background.pause_for_search(self.start_photo_search):
            self.photo_results.note.setText("等待当前回收或分类批次结束，再开始检索…")
            return
        self.photo_continue = True
        self.run_photo_job(root, key, query, build=False)

    def run_photo_job(self, root, key, query, *, build, refresh=False, changes=()):
        cache = self.state.directory / "photo-vectors.sqlite3"
        token = self.photo_cancel = Event()
        self.photo_job = "build" if build else "search"
        self.photo_idle.stop()
        self.photo_search_button.setEnabled(build)
        self.photo_build_button.setEnabled(not build)
        self.photo_cancel_button.setEnabled(True)
        if build:
            self.photo_coverage.setText("正在后台核对相册并续建索引…")
        else:
            self.photo_results.note.setText("正在搜索已建库的照片…")

        def ready():
            self.photo_cancel = self.photo_job = None
            self.photo_search_button.setEnabled(True)
            self.photo_build_button.setEnabled(True)
            self.photo_cancel_button.setEnabled(self.photo_continue)
            self.photo_idle.start()
            queued, self.photo_queued_query = self.photo_queued_query, None
            if queued and queued == self.photo_query.text().strip():
                QTimer.singleShot(0, self.start_photo_search)

        def show(report):
            ready()
            if self.photo_scope != key:
                return
            self.photo_pending = bool(report.pending)
            if build and report.cancelled:
                self.photo_watcher.inbox.mark_full((root,))
            stats = (f"已发现 {report.discovered:,} 张 · 已建库 {report.indexed:,} 张 · 待处理 {report.pending:,} 张"
                     f" · 失败或跳过 {report.skipped:,} 项 · 离线 {report.offline:,} 张")
            self.photo_coverage.setText(("已停止 · " if report.cancelled else "") + stats)
            if not build:
                status = f"显示 {len(report.rows)} 条（最多 100）"
                if not report.rows and not report.offline and self.photo_continue:
                    status = "相册还没有可显示的匹配结果，后台会继续建库。"
                if report.translated_query:
                    status += f" · 英文检索词 {report.translated_query}"
                self.photo_results.set_rows(report.rows, status)
            elif not report.cancelled and report.generated and self.photo_query.text().strip() and not report.pending:
                QTimer.singleShot(0, self.start_photo_search)

        def fail(error):
            ready()
            if self.photo_scope != key:
                return
            self.photo_continue = False
            self.photo_cancel_button.setEnabled(False)
            self.photo_watcher.inbox.mark_full((root,))
            self.photo_coverage.setText(f"照片任务未完成 · {error}")

        def show_progress(message):
            if not token.is_set() and self.photo_scope == key:
                self.photo_coverage.setText(message)

        translate = self.photo_translate.isChecked()
        self.run_job("照片索引" if build else "照片检索", lambda progress: search_photos(
            root, query, self.photo_encoder, cache, cancel=token, progress=progress,
            translate_to_english=translate, build=build, refresh=refresh, changes=changes,
            exclude=key[1], fold=True), token=token, success=show, failure=fail,
            progress_update=show_progress, quiet=True)

    def _build_locations(self):
        pane = QWidget()
        pane.setObjectName("glassSidebar")
        pane.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        layout = QVBoxLayout(pane)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(5)
        layout.addWidget(module_navigation(self.pages, pane))
        self.locations = QListWidget()
        self.locations.setObjectName("glassLocations")
        self.locations.setAccessibleName("常用、收藏和最近访问")
        self.locations.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.locations.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.locations.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.locations.verticalScrollBar().setTracking(True)
        self.locations.itemActivated.connect(lambda item: self.navigate(item.data(Qt.ItemDataRole.UserRole))
                                               if item.data(Qt.ItemDataRole.UserRole) else None)
        self.locations.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.locations.customContextMenuRequested.connect(self.location_menu)
        layout.addWidget(self.locations, 1)
        button("收藏当前目录", lambda: self.add_favorite(self.active.location()), layout)
        dock = QDockWidget("位置", self)
        dock.setObjectName("locationsDock")
        dock.setWidget(pane)
        self.addDockWidget(Qt.DockWidgetArea.LeftDockWidgetArea, dock)
        self.locations_dock = dock

        def update_tab_bar(rail_visible):
            self.pages.tabBar().setVisible(not rail_visible or dock.isFloating())

        dock.visibilityChanged.connect(update_tab_bar)
        dock.topLevelChanged.connect(lambda _floating: update_tab_bar(dock.isVisible()))
        update_tab_bar(not dock.isHidden())

    def _build_menus(self):
        files = self.menuBar().addMenu("文件")
        edit = self.menuBar().addMenu("操作")
        view = self.menuBar().addMenu("视图")
        bulk = self.menuBar().addMenu("批量工具")
        tools = self.menuBar().addMenu("设置")
        def act(menu, title, callback, keys=None):
            item = QAction(title, self)
            if keys:
                item.setShortcut(QKeySequence(keys))
            item.triggered.connect(lambda checked=False: callback())
            menu.addAction(item)
            return item
        act(files, "新建标签页", lambda: self.active.new_tab(), "Ctrl+T")
        act(files, "打开目录…", self.choose_directory, "Ctrl+O")
        act(files, "索引搜索", self.focus_search, "Ctrl+F")
        act(files, "收藏当前目录", lambda: self.add_favorite(self.active.location()), "Ctrl+D")
        act(files, "退出", self.close)
        for label, name in (("新建文件", "new_file"), ("新建文件夹", "new_folder"),
            ("复制", "copy"), ("剪切", "cut"), ("粘贴", "paste"), ("重命名", "rename"),
            ("移入回收站", "trash"), ("设置标签", "tags"), ("显示属性", "properties"),
            ("复制路径", "copy_path"), ("打开所在目录", "reveal")):
            act(edit, label, lambda n=name: self.file_action(n))
        act(edit, "撤销上一项可撤销操作…", self.undo, "Ctrl+Shift+Z")
        self.dual_action = act(view, "双栏开关", self.toggle_dual, "Ctrl+Shift+2")
        self.dual_action.setCheckable(True)
        self.dual_action.setChecked(self.state.settings["dual"])
        act(view, "浅色／深色模式", self.toggle_theme)
        preview_action = self.preview_dock.toggleViewAction()
        view.addAction(preview_action)
        view.addAction(self.locations_dock.toggleViewAction())
        act(bulk, "批量重命名／扩展名", lambda: self.file_action("batch_rename"))
        act(bulk, "压缩为 ZIP…", self.zip_selected)
        act(bulk, "解压 ZIP 到新目录…", self.unzip_selected)
        act(bulk, "生成 CSV 清单…", self.manifest)
        act(bulk, "计算 SHA-256", lambda: self.metadata(True))
        act(bulk, "提取文件元数据", lambda: self.metadata(False))
        act(bulk, "批量转换图片…", self.images)
        act(bulk, "批量创建目录…", self.make_dirs)
        act(bulk, "按分类整理预览…", lambda: self.organize(self.active.location()))
        act(tools, "索引设置…", self.index_settings)
        act(tools, "自定义扩展名分类…", self.rule_settings)
        verify = act(tools, "复制／移动时校验 SHA-256", self.toggle_verify)
        verify.setCheckable(True)
        verify.setChecked(self.state.settings["verify"])
        install_menu_chrome(self.menuBar(), DISPLAY_NAME, (
            (self.dual_action, "dual", "双栏视图"), (preview_action, "preview", "文件预览"),
        ))

    def apply_theme(self):
        apply_glass_theme(self.appearance.value("glass/dark", False, type=bool))

    def toggle_theme(self):
        self.appearance.setValue("glass/dark", not self.appearance.value("glass/dark", False, type=bool))
        self.apply_theme()

    def toggle_verify(self):
        self.state.settings["verify"] = not self.state.settings["verify"]
        self.state.save()

    def toggle_dual(self):
        self.state.settings["dual"] = not self.state.settings["dual"]
        self.panes[1].setVisible(self.state.settings["dual"])
        self.dual_action.setChecked(self.state.settings["dual"])
        if not self.state.settings["dual"]:
            self.active = self.panes[0]
        self.state.save()

    def focus_search(self):
        self.pages.setCurrentIndex(1); self.search_text.setFocus(); self.search_text.selectAll()

    def choose_directory(self):
        path = QFileDialog.getExistingDirectory(self, "打开目录", str(self.active.location()))
        if path:
            self.navigate(path)

    def activate_pane(self, pane):
        if pane in self.panes:
            self.active = pane
            self.preview_paths(pane.selected())

    def navigate(self, path):
        self.pages.setCurrentIndex(0)
        self.active.navigate(path)

    def visited(self, pane, path):
        self.state.remember("recent", path)
        self.refresh_locations()

    def add_favorite(self, path):
        path = Path(path)
        if not path.is_dir():
            path = path.parent
        self.state.remember("favorites", path)
        self.refresh_locations()

    def refresh_locations(self):
        from PySide6.QtWidgets import QListWidgetItem
        from PySide6.QtCore import QDir
        scroll = self.locations.verticalScrollBar()
        previous_offset = scroll.value()
        self.locations.clear()
        specials = [("个人文件夹", str(Path.home())), ("下载", str(Path.home() / "Downloads"))]
        sections = {"常用": specials, "本地磁盘": [(x.absoluteFilePath(), x.absoluteFilePath()) for x in QDir.drives()],
                    "收藏": [(x,x) for x in self.state.settings["favorites"] if isinstance(x,str)],
                    "最近访问": [(x,x) for x in self.state.settings["recent"] if isinstance(x,str)]}
        drive_icon = glass_icon("drive")
        download_icon = glass_icon("download")
        folder_icon = glass_file_icon("folder")
        heading_font = self.locations.font()
        heading_font.setBold(True)
        for title, locations in sections.items():
            if not locations:
                continue
            heading = QListWidgetItem(title)
            heading.setFlags(Qt.ItemFlag.NoItemFlags)
            heading.setFont(heading_font)
            self.locations.addItem(heading)
            for label, path in locations:
                icon = drive_icon if title == "本地磁盘" else download_icon if label == "下载" else folder_icon
                item = QListWidgetItem(icon, label)
                item.setData(Qt.ItemDataRole.UserRole, path)
                item.setToolTip(path)
                self.locations.addItem(item)
        if previous_offset:
            self.locations.doItemsLayout()
            scroll.setValue(previous_offset)

    def location_menu(self, point):
        item = self.locations.itemAt(point)
        path = item.data(Qt.ItemDataRole.UserRole) if item else None
        if not path or path not in self.state.settings["favorites"]:
            return
        menu = QMenu(self)
        remove = menu.addAction("取消收藏")
        if menu.exec(self.locations.mapToGlobal(point)) == remove:
            self.state.settings["favorites"].remove(path)
            self.state.save()
            self.refresh_locations()

    def preview_paths(self, paths):
        if self.preview_dock.isVisible():
            self.preview.set_path(str(paths[0]) if len(paths) == 1 else None)

    def reveal(self, path):
        p = Path(path)
        self.navigate(p if p.is_dir() else p.parent)
        if p.is_file():
            self.preview_paths([p])

    def reveal_classified(self, path):
        file = Path(path)
        if not file.is_file():
            self.statusBar().showMessage("原文件已移动或不可访问。", 5000)
            return
        self.pages.setCurrentIndex(0)
        if self.active.reveal_file(file, self.categorize(file)):
            self.preview_paths([file])

    def open_file(self, path):
        p = Path(path)
        if not p.exists():
            self.statusBar().showMessage("原文件已移动或不可访问。", 5000)
            return
        if p.is_dir():
            self.navigate(p)
            return
        if p.suffix.casefold() in DANGEROUS or p.suffix.casefold() not in {
            ".jpg",".jpeg",".png",".bmp",".gif",".webp",".pdf",".mp4",".mkv",".mp3",".wav",".flac",".txt",".md",".csv",".json",".xml"}:
            if not yes(self, "打开外部应用", "这可能执行程序、宏或脚本。仅打开你信任的文件。\n\n" + str(p)):
                return
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(p))):
            plain(self, "无法打开", p)

    def bound_menu(self, widget, point):
        items = widget.paths()
        if not items:
            return
        menu = QMenu(self)
        for name, key in (("打开文件", "open"), ("复制", "copy"), ("剪切", "cut"), ("复制路径", "copy_path"), ("属性", "properties"),
                          ("批量重命名", "batch_rename"), ("设置标签", "tags"), ("打开所在目录", "reveal"),
                          ("移入回收站…", "trash")):
            menu.addAction(name, lambda checked=False, k=key: self.file_action(k, items=items))
        menu.exec(widget.table.mapToGlobal(point))

    def bind_results(self, widget):
        widget.reveal.connect(self.reveal)
        widget.selection.connect(self.preview_paths)
        widget.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        widget.table.customContextMenuRequested.connect(lambda p: self.bound_menu(widget,p))

    def selected_paths(self):
        page = self.pages.currentIndex()
        if page == 1:
            return self.search_results.paths()
        if page == 3:
            return self.ai_results.paths()
        if self.pages.currentWidget() is self.photo_page:
            return self.photo_results.paths()
        return self.active.selected() if page == 0 else []

    def file_action(self, action, pane=None, *, items=None):
        if action == "trash" and items is None and self.pages.currentWidget() is self.background:
            self.background.request_recycle()
            return
        pane = pane or self.active
        items = list(items if items is not None else (pane.selected() if self.pages.currentIndex() == 0 else self.selected_paths()))
        dest = pane.location()
        if action in {"new_file","new_folder"}:
            name, ok = QInputDialog.getText(self, "新建", "名称：")
            if ok and name:
                try:
                    target = self.direct_child(dest, name)
                except ValueError as exc:
                    return plain(self, "名称无效", exc)
                self.mutate("新建 " + name, lambda _: (self.ops.create_folder if action == "new_folder" else self.ops.create_file)(target))
            return
        if action == "paste":
            mime = QApplication.clipboard().mimeData()
            sources = [Path(u.toLocalFile()) for u in mime.urls() if u.isLocalFile() and u.toLocalFile()] if mime and mime.hasUrls() else []
            internal_cut = self.cut_paths if hasattr(self, "cut_paths") else ()
            move = mime is not None and mime.hasFormat(CUT) and tuple(map(str,sources)) == internal_cut
            if sources:
                self.transfer(sources, dest, move=move)
            return
        if not items:
            return
        if action in {"copy","cut"}:
            mime = QMimeData()
            mime.setUrls([QUrl.fromLocalFile(str(p)) for p in items])
            self.cut_paths = tuple(map(str,items)) if action == "cut" else ()
            if action == "cut":
                mime.setData(CUT, b"1")
            QApplication.clipboard().setMimeData(mime)
            self.statusBar().showMessage(f"已放入剪贴板：{len(items)} 项", 4000)
        elif action == "copy_path":
            QApplication.clipboard().setText("\n".join(map(str,items)))
        elif action == "open":
            self.open_file(items[0])
        elif action == "reveal":
            self.reveal(items[0])
        elif action == "favorite":
            self.add_favorite(items[0])
        elif action == "properties":
            self.metadata(False, items)
        elif action == "trash":
            if yes(self, "移入回收站", "将以下项目移入系统回收站？不会降级为永久删除。\n\n" + limit_text(items)):
                self.mutate(f"移入回收站（{len(items)} 项）", lambda _: self.ops.trash(items, confirmed=True))
        elif action == "rename":
            if len(items) > 1:
                return self.batch_rename(items)
            name, ok = QInputDialog.getText(self, "重命名", "新名称：", text=items[0].name)
            if ok and name and name != items[0].name:
                self.mutate("重命名 " + items[0].name, lambda _: self.ops.rename(items[0], name))
        elif action == "batch_rename":
            self.batch_rename(items)
        elif action == "tags":
            defaults = ", ".join(self.state.tags(items[0])) if len(items) == 1 else ""
            value, ok = QInputDialog.getText(self, "设置标签", "输入逗号分隔的标签。空白将清除所选项目的标签。", text=defaults)
            if ok:
                try:
                    self.state.set_tags(items, value.replace("，", ",").split(","))
                except ValueError as exc:
                    plain(self, "标签无效", exc)

    @staticmethod
    def direct_child(parent, name):
        if not name or name in {".",".."} or "/" in name or "\\" in name or ":" in name:
            raise ValueError("请输入单个文件名，不要输入路径。")
        return Path(parent) / name

    def transfer(self, items, destination, *, move=False):
        title = "移动" if move else "复制"
        if not yes(self, title + "确认", f"将以下 {len(items)} 项{title}到：\n{destination}\n\n" + limit_text(items)):
            return
        token = Event()
        operation = self.ops.move if move else self.ops.copy
        verify = self.state.settings["verify"]
        self.mutate(f"{title}（{len(items)} 项）",
                    lambda progress: operation(items, destination, progress=progress, cancel=token, verify=verify),
                    token=token)

    def drop(self, items, destination):
        self.transfer([Path(x) for x in items], Path(destination))

    def recycle_duplicates(self, paths):
        items = [Path(p) for p in paths]
        report = self.disk.duplicate_report
        if not report or report.volume_only or report.joint or report.mode != "hash" or not items:
            return
        try:
            plan = plan_duplicate_recycle(report.groups, paths)
        except ValueError as error:
            return plain(self, "无法回收副本", error)
        if not yes(self, "确认将副本移入回收站",
                   "逐项核对保留件和副本的主内容。含备用数据流或无法核对的副本会保留。"
                   "Windows 按路径回收，建议在执行期间暂停会改动这些文件的软件。"
                   "移入回收站后原路径会消失。\n\n" + limit_text(items)):
            return
        token = Event()

        def recycle(_):
            try:
                done = self.ops.trash(items, confirmed=True,
                                      verify_entry=duplicate_recycle_verifier(plan, token))
                return len(done), ""
            except OperationError as error:
                return len(error.completed), str(error)

        def show(result):
            done, reason = result
            self.refresh_browsers()
            self.disk.status.setText(f"已回收 {done} / {len(items)} 项" + (f" · {reason}" if reason else ""))

        self.run_job("回收重复文件", recycle, operation=True, token=token, success=show)

    def recycle_classified(self, rows):
        if self.closing or self.background.recycling:
            return
        if not self.plan_dialog("确认移入回收站（原路径会消失）", [row["path"] for row in rows],
                warning="这不是压缩，不会保留快捷方式。若软件还需要原路径，请取消。") or self.closing:
            return
        catalog = self.background.database
        entries = {path_key(row["path"]): row for row in rows}

        def verify(path, info):
            verify_recycle_entry(path, info, entries[path_key(path)]["stamp"])

        def recycle(_):
            problems = []
            try:
                done = self.ops.trash([row["path"] for row in rows], confirmed=True, verify_entry=verify)
            except OperationError as exc:
                done = exc.completed
                problems.append(str(exc))
            if done:
                try:
                    forget_recycled_entries(catalog, [entries[path_key(path)] for path in done])
                except sqlite3.Error as exc:
                    problems.append(f"分类列表暂未更新：{exc}")
            count = f"已移入回收站 {len(done)}/{len(rows)} 项"
            if problems:
                raise RuntimeError(" · ".join([count, *problems]))
            return count

        def finish(message):
            self.background.refresh()
            self.background.status.setText(message)
            self.background.finish_recycle()

        def start():
            self.preview.set_path(None)
            self.background.status.setText("正在将所选文件移入系统回收站…")
            self.run_job(f"回收分类文件（{len(rows)} 项）", recycle, operation=True, success=finish,
                         failure=lambda error: finish(f"回收未完成：{error}"), quiet=True)

        self.background.begin_recycle(start)

    def find_classified_photo_duplicates(self, root):
        path = Path(root)
        if path == Path(path.anchor) and not yes(self, "扫描整个磁盘", f"检查 {path} 中的重复照片？"):
            return
        if self.disk.start_photo_duplicates(root, exclude=self.background.exclusions()):
            self.pages.setCurrentWidget(self.disk)
        else:
            self.background.status.setText("空间与重复页正在扫描，请待扫描完成后再查重。")

    def undo(self):
        if yes(self, "撤销文件操作", "回滚最后一项可安全撤销的操作？撤销复制或新建时，会把未改变的结果移入回收站。"):
            self.mutate("撤销文件操作", lambda _: self.ops.undo(confirmed=True))

    def batch_rename(self, items):
        from PySide6.QtWidgets import QDialog, QDialogButtonBox, QSpinBox
        dialog = QDialog(self); dialog.setWindowTitle("批量重命名")
        form = QFormLayout(dialog)
        fields = {}
        for k,label,hint in (("prefix","前缀",""),("suffix","后缀",""),("find","查找",""),
                             ("replace","替换为",""),("date","日期格式","例如 %Y-%m-%d；空白不加"),
                             ("extension","扩展名","如 txt；空白保留；输入单个点删除扩展名")):
            field = QLineEdit()
            field.setPlaceholderText(hint)
            fields[k] = field
            form.addRow(label,field)
        number = QCheckBox(); regex = QCheckBox()
        start = QSpinBox(); start.setRange(0,999999); start.setValue(1)
        form.addRow("添加序号", number)
        form.addRow("起始序号", start)
        form.addRow("正则替换", regex)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(dialog.accept); buttons.rejected.connect(dialog.reject); form.addRow(buttons)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        args = {k:w.text() for k,w in fields.items()}
        args["extension"] = "" if args["extension"] == "." else args["extension"] or None
        args.update(number=number.isChecked(), regex=regex.isChecked(), start=start.value())
        def confirm(plans):
            if plans and self.plan_dialog("确认批量重命名", [f"{a}\n    → {b}" for a,b in plans]):
                self.mutate("批量重命名", lambda _: self.ops.batch_rename(plans, confirmed=True))
        self.run_job("计算重命名方案", lambda _: self.ops.preview_rename(items, **args), success=confirm)

    def plan_dialog(self, title, lines, *, warning=None):
        from PySide6.QtWidgets import QDialog, QDialogButtonBox
        if not lines:
            plain(self, title, "没有可执行的变更。")
            return False
        dlg = QDialog(self); dlg.setWindowTitle(title); dlg.resize(750, 490)
        box = QVBoxLayout(dlg)
        box.addWidget(QLabel(f"{len(lines)} 项。请审阅每一项，确认后才会修改。"))
        if warning:
            notice=QLabel(warning)
            notice.setWordWrap(True)
            notice.setTextFormat(Qt.TextFormat.PlainText)
            box.addWidget(notice)
        log = QPlainTextEdit(); log.setReadOnly(True); log.setPlainText("\n\n".join(lines)); box.addWidget(log)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setDefault(True)
        buttons.accepted.connect(dlg.accept); buttons.rejected.connect(dlg.reject)
        box.addWidget(buttons)
        return dlg.exec() == QDialog.DialogCode.Accepted

    def zip_selected(self):
        items = self.selected_paths()
        if not items:
            return
        path, _ = QFileDialog.getSaveFileName(self, "选择新的 ZIP 路径", str(self.active.location() / "归档.zip"), "ZIP (*.zip)")
        if path and yes(self, "创建 ZIP", str(path) + "\n\n" + limit_text(items)):
            self.mutate("压缩为 ZIP", lambda _: create_zip(items, path))

    def unzip_selected(self):
        items = self.selected_paths()
        if len(items) != 1 or items[0].suffix.casefold() != ".zip":
            return plain(self, "解压", "请只选中一个 ZIP 文件。")
        source = items[0]
        path = QFileDialog.getExistingDirectory(self, "选择新文件夹的上级目录", str(self.active.location()))
        if not path:
            return
        target = Path(path) / source.stem
        def confirm(entries):
            desc = [f"{entry.name} · {human_size(entry.size)}" for entry in entries]
            if self.plan_dialog(f"确认解压到新目录 {target}", desc):
                self.mutate("解压 ZIP", lambda _: extract_zip(source, target))
        self.run_job("读取 ZIP 目录", lambda _: plan_zip(source), success=confirm)

    def manifest(self):
        items = self.selected_paths()
        if not items:
            return
        path, _ = QFileDialog.getSaveFileName(self, "选择清单输出位置", str(self.active.location() / "文件清单.csv"), "CSV (*.csv)")
        if path:
            self.mutate("生成文件清单", lambda _: write_manifest(items, path))

    def metadata(self, sha=False, items=None):
        items = self.selected_paths() if items is None else items
        if not items:
            return
        def work(_):
            rows = []
            for p in items[:5000]:
                try:
                    value = sha256_file(p) if sha else file_metadata(p)
                    rows.append(f"{p}\n" + (value if sha else "\n".join(f"{k}：{v}" for k,v in value.items())))
                except (OSError, ValueError) as exc:
                    rows.append(f"{p}\n错误：{exc}")
            return "\n\n".join(rows)
        self.run_job("计算 SHA-256" if sha else "读取文件元数据", work, success=lambda report: self.report("文件报告", report))

    def images(self):
        items = self.selected_paths()
        if not items:
            return
        fmt, ok = QInputDialog.getItem(self, "批量图片转换", "输出格式", ["PNG","JPEG","WEBP","BMP","TIFF"], 0, False)
        if not ok:
            return
        directory = QFileDialog.getExistingDirectory(self, "选择输出目录", str(self.active.location()))
        if directory and yes(self, "确认转换", f"输出：{directory} · {fmt}\n\n" + limit_text(items)):
            self.mutate("批量图片转换", lambda _: convert_images(items, directory, fmt))

    def make_dirs(self):
        value, ok = QInputDialog.getMultiLineText(self, "批量创建目录", "每行一个名称：")
        if not ok:
            return
        try:
            paths = [self.direct_child(self.active.location(), x) for x in value.splitlines() if x]
        except ValueError as exc:
            return plain(self, "名称无效", exc)
        if self.plan_dialog("批量创建目录预览", list(map(str,paths))):
            self.mutate("批量创建目录", lambda _: [self.ops.create_folder(p) for p in paths])

    def categorize(self, p):
        return category_for(p, self.state.settings["rules"])

    def organize(self, directory, *, read_only=False):
        directory = Path(directory)
        def plan(_):
            result = []
            for p in directory.iterdir():
                if is_link(p) or not p.is_file():
                    continue
                result.append((p, directory / self.categorize(p) / p.name))
                if len(result) > 5000:
                    raise ValueError("目录内文件超过 5000 个。请先缩小处理范围。")
            return result
        def show(pairs):
            if read_only:
                self.ai_results.set_rows([{"path": str(p), "category": target.parent.name} for p,target in pairs[:1000]],
                    f"分类建议：{len(pairs)} 项（最多显示 1000 项）。未更改文件；可在「批量工具」中另行审阅并执行。")
                return
            if not self.plan_dialog("整理到分类子文件夹", [f"{p}\n    → {target}" for p,target in pairs]):
                return
            token = Event()
            def run(progress):
                for p, target in pairs:
                    if token.is_set():
                        raise RuntimeError("已取消，已完成项目保留在目标目录。")
                    if not target.parent.exists():
                        self.ops.create_folder(target.parent)
                    self.ops.move([p], target.parent, cancel=token, progress=progress, verify=self.state.settings["verify"])
            self.mutate("按分类整理", run, token=token)
        self.run_job("生成分类方案", plan, success=show)

    def rule_settings(self):
        initial = "\n".join(f"{k}={v}" for k,v in self.state.settings["rules"].items())
        text, ok = QInputDialog.getMultiLineText(self, "分类规则", "每行 扩展名=分类，例如 webp=设计素材。规则不修改文件。", initial)
        if not ok:
            return
        try:
            rules = {}
            for line in text.splitlines():
                if not line.strip():
                    continue
                key, value = map(str.strip,line.split("=",1))
                key = key.casefold().lstrip(".")
                if not key or not key.isalnum():
                    raise ValueError("扩展名只能包含字母或数字。")
                self.direct_child(Path("."), value)
                if any(c in '<>"|?*' or ord(c) < 32 for c in value) or value.endswith((" ", ".")):
                    raise ValueError("分类名称必须符合 Windows 文件夹名称规则。")
                rules[key] = value
            self.state.settings["rules"] = rules
            self.state.save()
            for pane in self.panes:
                pane.set_category_rules(rules)
            if self.background.enable.isChecked() and self.background.scopes:
                self.background.request_scan()
        except ValueError as exc:
            plain(self, "分类规则无效", exc)

    def report(self, title, text):
        from PySide6.QtWidgets import QDialog, QDialogButtonBox
        d = QDialog(self); d.setWindowTitle(title); d.resize(760, 500)
        box = QVBoxLayout(d)
        content = QPlainTextEdit(); content.setReadOnly(True); content.setPlainText(str(text)); box.addWidget(content)
        b = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        b.rejected.connect(d.reject); box.addWidget(b)
        d.exec()

    def show_log(self):
        import json
        self.run_job("读取操作日志", lambda _: self.ops.recent(150),
                     success=lambda records: self.report("操作日志", "\n".join(json.dumps(r, ensure_ascii=False) for r in records) or "暂无日志。"))

    def mutate(self, name, work, *, token=None):
        def after(_):
            self.refresh_browsers()
        return self.run_job(name, work, operation=True, token=token, success=after,
                            failure=lambda _: self.refresh_browsers())

    def refresh_browsers(self):
        # QFileSystemModel already monitors visible directories; avoid dropping selection on every change.
        self.statusBar().showMessage("文件操作队列已更新。", 2500)

    def run_job(self, name, work, *, operation=False, token=None, success=None, failure=None,
                progress_update=None, quiet=False):
        if self.closing:
            return
        from PySide6.QtWidgets import QListWidgetItem
        self.task_id += 1
        i = self.task_id
        item = QListWidgetItem(f"正在处理 · {name}")
        item.setData(Qt.ItemDataRole.UserRole, i)
        self.task_list.insertItem(0,item)
        if self.task_list.count() > 250:
            for row in reversed(range(self.task_list.count())):
                if self.task_list.item(row).data(Qt.ItemDataRole.UserRole) not in self.jobs and row > 249:
                    self.task_list.takeItem(row)
        job = Job(work)
        self.jobs[i] = (job, token)
        def done(value):
            item.setText(f"完成 · {name}")
            if not self.closing and success:
                success(value)
        def fail(error):
            item.setText(f"未完成 · {name}：{error}")
            if not self.closing:
                if failure:
                    failure(error)
                if not quiet:
                    plain(self, name + "未完成", error)
        def update(value):
            if not self.closing and progress_update:
                progress_update(value)
            if isinstance(value, dict):
                rate = value.get("speed", value.get("bytes_per_second", 0)) or 0
                completed = value.get("completed", value.get("files_done", 0))
                remaining = value.get("eta", value.get("eta_seconds"))
                snippet = f"{completed} 项，{human_size(rate)}/秒" + (f"，约 {remaining:.0f} 秒" if isinstance(remaining,(int,float)) else "")
            else:
                snippet = str(value)
            self.task_status.setText(f"{name}：{snippet}")
            self.statusBar().showMessage(f"{name}：{snippet}")
        def finished():
            self.jobs.pop(i, None)
            if not self.jobs:
                self.task_status.setText("未运行任务")
        # Qt dispatches callbacks from workers back to the GUI thread.
        job.signals.done.connect(done, Qt.ConnectionType.QueuedConnection)
        job.signals.failed.connect(fail, Qt.ConnectionType.QueuedConnection)
        job.signals.progress.connect(update, Qt.ConnectionType.QueuedConnection)
        job.signals.finished.connect(finished, Qt.ConnectionType.QueuedConnection)
        (self.op_pool if operation else self.read_pool).start(job)
        return i

    def cancel_selected(self):
        item = self.task_list.currentItem()
        info = self.jobs.get(item.data(Qt.ItemDataRole.UserRole)) if item else None
        if not info:
            return
        if info[1] is None:
            self.statusBar().showMessage("这项操作不能安全中止。", 4000)
        else:
            info[1].set()
            self.statusBar().showMessage("已请求取消。已完成的项目不会自动回滚。", 4000)

    def search_result_action(self, action):
        paths = self.search_results.paths()
        if action == "copy_path":
            if paths:
                self.file_action(action, items=paths)
                self.statusBar().showMessage(f"已复制 {len(paths)} 条文件路径", 4000)
            return
        if len(paths) != 1:
            if paths:
                self.statusBar().showMessage("请只选一个文件再打开或定位。", 4000)
            return
        path = paths[0]
        if action == "open":
            self.open_file(path)
        elif path.is_dir():
            self.pages.setCurrentIndex(0)
            self.navigate(path)
        else:
            self.reveal_classified(path)

    def search_here(self):
        self.search_dir.setText(str(self.active.location()))
        self.start_search()

    def clear_search_filters(self):
        self.search_ext.clear()
        self.search_dir.clear()
        self.search_kind.setCurrentIndex(0)
        self.search_recency.setCurrentIndex(0)
        self.extra_filters = {}
        self.start_search()

    def refresh_search_presets(self):
        menu = self.search_presets.menu()
        menu.clear()
        menu.addAction("保存当前搜索…", self.save_search_preset)
        entries = self.state.settings["search_presets"]
        if entries:
            menu.addSeparator()
            for item in entries:
                menu.addAction(item["name"].replace("&", "&&"),
                               lambda checked=False, p=item: self.load_search_preset(p))
            menu.addSeparator()
            menu.addAction("移除常用搜索…", self.remove_search_preset)

    def write_search_presets(self, items):
        old = self.state.settings["search_presets"]
        self.state.settings["search_presets"] = items
        try:
            self.state.save()
        except OSError as e:
            self.state.settings["search_presets"] = old
            plain(self, "无法保存常用搜索", e)
            return False
        self.refresh_search_presets()
        return True

    def save_search_preset(self):
        name, ok = QInputDialog.getText(self, "保存常用搜索",
            "名称（只在本机保存这一组条件，不自动记录历史）：", text=self.search_text.text().strip()[:40])
        if not ok:
            return
        try:
            filters = self.extra_filters
            item = preset(name, query=self.search_text.text().strip(), ext=self.search_ext.text().strip(),
                directory=self.search_dir.text().strip(), kind=self.search_kind.currentIndex(),
                sort=self.search_sort.currentIndex(), descending=self.search_desc.isChecked(),
                inputs={k[:-6]: v for k, v in filters.items() if k.endswith("_input")},
                category=filters.get("kind", ""), recency=self.search_recency.currentData())
        except (ValueError, OverflowError, OSError) as e:
            plain(self, "无法保存常用搜索", e)
            return
        entries = self.state.settings["search_presets"]
        matching = any(p["name"].casefold() == item["name"].casefold() for p in entries)
        if matching and not yes(self, "更新常用搜索", f"替换「{item['name']}」原有的筛选条件？"):
            return
        if not matching and len(entries) >= MAX_PRESETS:
            plain(self, "常用搜索已满", f"最多保存 {MAX_PRESETS} 项，请先移除一项。")
            return
        if self.write_search_presets([item, *(p for p in entries if p["name"].casefold() != item["name"].casefold())]):
            self.statusBar().showMessage(f"已保存常用搜索：{item['name']}", 4500)

    def load_search_preset(self, item):
        self.search_text.setText(item["query"])
        self.search_ext.setText(item["ext"])
        self.search_dir.setText(item["directory"])
        self.search_kind.setCurrentIndex(item["kind"])
        self.search_sort.setCurrentIndex(item["sort"])
        self.search_desc.setChecked(item["descending"])
        self.search_recency.setCurrentIndex(self.search_recency.findData(item["recency"]))
        self.extra_filters = advanced_filters(item["inputs"], item["category"])
        self.start_search()

    def remove_search_preset(self):
        entries = self.state.settings["search_presets"]
        name, ok = QInputDialog.getItem(self, "移除常用搜索", "只移除筛选条件，不改动文件：",
                                       [item["name"] for item in entries], 0, False)
        if ok:
            self.write_search_presets([p for p in entries if p["name"] != name])

    def more_filters(self):
        from PySide6.QtWidgets import QDialog, QDialogButtonBox
        d = QDialog(self); d.setWindowTitle("大小、时间和分类筛选")
        form = QFormLayout(d)
        fields = {}
        names = (("min_size","最小字节数"), ("max_size","最大字节数"),
                 ("modified_after","修改起始日期"), ("modified_before","修改截止日期（不含）"),
                 ("created_after","创建起始日期"), ("created_before","创建截止日期（不含）"))
        for key, name in names:
            w = QLineEdit(self.extra_filters.get(key + "_input", ""))
            w.setPlaceholderText("非负整数" if "size" in key else "YYYY-MM-DD")
            fields[key] = w
            form.addRow(name, w)
        ignore = QLineEdit(self.extra_filters.get("exclude_folders_input", ""))
        ignore.setAccessibleName("从搜索结果排除的文件夹名")
        ignore.setPlaceholderText("如 备份，node_modules；只隐藏搜索结果")
        ignore.setMaxLength(512)
        fields["exclude_folders"] = ignore
        form.addRow("排除文件夹名", ignore)
        cats = CATEGORIES
        category = QComboBox()
        category.addItems(["全部","文档","图片","视频","音频","压缩包","程序","代码","数据库","安装包","临时文件","未知"])
        category.setCurrentIndex(cats.index(self.extra_filters.get("kind","")))
        form.addRow("分类", category)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(d.accept); buttons.rejected.connect(d.reject); form.addRow(buttons)
        if d.exec() != QDialog.DialogCode.Accepted:
            return
        try:
            self.extra_filters = advanced_filters({k: w.text() for k,w in fields.items()}, cats[category.currentIndex()])
            self.start_search()
        except (ValueError, OverflowError, OSError) as exc:
            plain(self,"筛选条件无效",exc)

    def search_args(self):
        opts = {k:v for k,v in self.extra_filters.items() if not k.endswith("_input")}
        path = self.search_dir.text().strip()
        if path and not Path(path).is_absolute():
            raise ValueError("目录筛选需要绝对路径。")
        opts["ext"] = self.search_ext.text().strip() or None
        opts["directory"] = path or None
        opts["sort"] = ["name","size","mtime","ctime","path"][self.search_sort.currentIndex()]
        opts["descending"] = self.search_desc.isChecked()
        opts["_recency_days"] = self.search_recency.currentData()
        if self.search_kind.currentIndex() == 2:
            opts["kind"] = "folder"
        elif self.search_kind.currentIndex() == 1:
            opts.setdefault("kind","file")
        return self.search_text.text().strip(), opts

    def start_search(self):
        try:
            self.last_query = self.search_args()
        except ValueError as e:
            return plain(self, "无法搜索", e)
        self.offset = 0
        count = sum(not k.endswith("_input") for k in self.extra_filters)
        self.search_filter_note.setText(f"已启用 {count} 项高级筛选" if count else "")
        self.run_search()

    def page_by(self, delta):
        if not hasattr(self,"last_query") or not self.last_query:
            return
        control = self.search_next if delta > 0 else self.search_previous
        if not control.isEnabled():
            return
        self.offset = max(0, self.offset + delta)
        self.run_search()

    def run_search(self, *, quiet=False):
        query, saved = self.last_query
        opts = dict(saved)
        days = opts.pop("_recency_days", 0)
        if days:
            cutoff = (datetime.now() - timedelta(days=days)).timestamp()
            opts["modified_after"] = max(opts.get("modified_after", cutoff), cutoff)
        offset = self.offset
        self.search_generation += 1
        serial = self.search_generation
        self.search_previous.setEnabled(False)
        self.search_next.setEnabled(False)
        if not quiet:
            self.search_results.set_rows([], "正在查找…")
        def task(_):
            return self.index.search(query, **opts, limit=PAGE + 1, offset=offset)
        def show(rows):
            if serial != self.search_generation:
                return
            if not rows and offset:
                # Index changes may have removed the requested page.
                self.offset = 0
                self.run_search(quiet=quiet)
                return
            shown = rows[:PAGE]
            note = f"第 {offset//PAGE+1} 页 · {len(shown)} 项"
            if not rows:
                if not self.state.settings["roots"]:
                    note += "。先选择一个目录建立索引。"
                elif opts["directory"] and not self.directory_overlaps_index(opts["directory"]):
                    note += "。这个范围不在已添加的索引目录内。请添加索引目录，或清除目录筛选。"
                else:
                    note += "。没有匹配结果，可以减少关键词或清除筛选。"
            self.search_results.set_rows(self.display_rows(shown), note, preserve_selection=quiet)
            self.search_previous.setEnabled(offset > 0)
            self.search_next.setEnabled(len(rows) > PAGE)
        def failed(error):
            if serial == self.search_generation:
                self.search_results.note.setText(f"搜索未完成：{error}")
        self.run_job("搜索索引", task, success=show, failure=failed, quiet=True)

    def directory_overlaps_index(self, directory):
        key = path_key(directory)
        for root in self.state.settings["roots"]:
            if not isinstance(root, str):
                continue
            try:
                r = path_key(root)
                if os.path.commonpath((key, r)) in (key, r):
                    return True
            except ValueError:  # Different Windows drives.
                continue
        return False

    def display_rows(self, rows):
        out = []
        for row in rows:
            row = dict(row)
            row["category"] = "文件夹" if row.get("is_dir") else self.categorize(row["path"])
            out.append(row)
        return out

    def find_tag(self):
        tag, ok = QInputDialog.getText(self,"按标签查找","标签：")
        if not ok or not tag.strip():
            return
        self.search_generation += 1
        self.last_query = None
        self.offset = 0
        self.search_previous.setEnabled(False)
        self.search_next.setEnabled(False)
        rows = [{"path":p} for p in self.state.tagged(tag.strip())]
        self.search_results.set_rows(self.display_rows(rows), f"标签「{tag}」：{len(rows)} 项（上限 1000）")

    def pick_root(self):
        path = QFileDialog.getExistingDirectory(self, "选择要建立索引的目录", str(self.active.location()))
        if path:
            self.add_root(path)

    def add_root(self, path):
        p = Path(path)
        if not p.is_dir():
            return plain(self, "索引", "目录不可访问。")
        key = path_key(p)
        try:
            if os.path.commonpath([key, path_key(self.state.directory)]) == path_key(self.state.directory):
                return plain(self, "索引", "不能索引本应用的运行数据目录。")
        except ValueError:  # Different Windows drives.
            pass
        for existing in self.state.settings["roots"]:
            if not isinstance(existing, str):
                continue
            existing_key = path_key(existing)
            if existing_key == key:
                if key not in self.watchers:
                    self.watch(p)
                return
            try:
                common = os.path.commonpath([key, existing_key])
            except ValueError:  # Different Windows drives.
                continue
            if common in (key, existing_key):
                return plain(self, "索引", f"索引范围与已添加目录重叠：{existing}")
        if p.anchor == str(p) and not yes(self, "索引整个磁盘", f"索引 {p} 可能需要较长时间并占用磁盘。确定继续？"):
            return
        self.state.remember("roots", p, 200)
        self.watch(p)
        self.search_results.note.setText(f"正在后台索引 {p}。完成后会更新当前搜索。")
        if not getattr(self,"last_query",None):
            self.start_search()

    def watch(self, path, *, report=True):
        key = path_key(path)
        if key in self.watchers:
            return
        exclusions = tuple(self.state.settings["exclude"]) + (str(self.state.directory),)
        def listener(data):
            if not self.closing:
                self.index_event.emit(data)
        try:
            self.watchers[key] = self.index.watch(path, exclude=exclusions, on_update=listener)
        except (OSError, RuntimeError, ValueError) as exc:
            if report:
                plain(self,"索引监视无法启动",exc)

    def on_index_report(self, report):
        if self.closing:
            return
        if path_key(report.get("root",".")) not in self.watchers:
            return
        errors = report.get("error_count",0)
        self.statusBar().showMessage(f"索引：{report.get('count',0):,} 项更新，{errors} 项未读取。",5500)
        self.index_timer.start()

    def refresh_current_search(self):
        if self.pages.currentIndex() == 1 and getattr(self,"last_query",None):
            self.run_search(quiet=True)

    def index_settings(self):
        options = ["查看索引状态","设置排除目录","暂停／恢复索引","重新扫描全部索引目录","移除索引目录"]
        choice, ok = QInputDialog.getItem(self,"索引设置","选择操作：",options,0,False)
        if not ok:
            return
        if choice == options[0]:
            handle_info = [f"{k} · {handle.mode}" for k,handle in self.watchers.items()]
            self.run_job("读取索引状态",lambda _: self.index.stats(),
                success=lambda value: self.report("索引状态","\n".join(f"{k}：{v}" for k,v in value.items()) + "\n\n" + "\n".join(handle_info)))
        elif choice == options[1]:
            value, ok = QInputDialog.getMultiLineText(self,"排除目录","每行一个绝对路径。设置后自动重新扫描。",
                                                    "\n".join(self.state.settings["exclude"]))
            if not ok:
                return
            exclusions = [x.strip() for x in value.splitlines() if x.strip()]
            if not all(Path(x).is_absolute() for x in exclusions):
                return plain(self,"排除目录","请输入绝对路径。")
            self.state.settings["exclude"] = exclusions
            self.state.save()
            self.background.scope_changed()
            self.restart_watchers()
        elif choice == options[2]:
            self.index_paused = not self.index_paused
            (self.index.pause if self.index_paused else self.index.resume)()
            self.statusBar().showMessage("已暂停索引" if self.index_paused else "已恢复索引",5000)
        elif choice == options[3]:
            if self.index_paused:
                self.index.resume(); self.index_paused = False
            self.restart_watchers()
        else:
            roots = self.state.settings["roots"]
            if not roots:
                return
            root, ok = QInputDialog.getItem(self,"移除索引目录","只移除索引记录，不删除真实文件：",roots,0,False)
            if ok:
                roots.remove(root); self.state.save()
                handle = self.watchers.pop(path_key(root),None)
                def remove(_):
                    if handle:
                        handle.stop()
                    return self.index.remove_root(root)
                self.run_job("移除索引目录",remove,success=lambda _: self.refresh_current_search())

    def restart_watchers(self):
        watchers = list(self.watchers.values())
        self.watchers.clear()
        def stop(_):
            for watcher in watchers:
                watcher.stop()
        self.run_job("重启索引监视", stop, success=lambda _: [self.watch(x) for x in self.state.settings["roots"] if Path(x).is_dir()])

    def assistant(self):
        try:
            request = interpret(self.prompt.text(), current=self.active.location())
        except ValueError as exc:
            return plain(self,"需要更具体的请求",exc)
        scope = Path(request.filters.get("directory",self.active.location()))
        label = request.label + (" · " + request.notice if request.notice else "")
        self.ai_results.set_rows([],label)
        if request.action in {"disk","duplicates"}:
            if not self.disk.set_root(scope):
                self.ai_results.set_rows([], "已有空间任务在运行或暂停；结束后再切换目录。")
                return
            self.pages.setCurrentWidget(self.disk)
            if request.action == "duplicates":
                self.disk.start_duplicates() if hasattr(self.disk,"start_duplicates") else self.disk._duplicates("hash")
            else:
                self.disk.start_analysis() if hasattr(self.disk,"start_analysis") else self.disk._scan()
        elif request.action == "organize":
            self.organize(scope,read_only=True)
        elif request.action == "content":
            token = Event()
            self.run_job("按文本内容匹配", lambda _: search_content(self.index,request,cancelled=token.is_set),token=token,
                success=lambda x: self.ai_results.set_rows(self.display_rows(x[0]), f"{label} · 已读取 {x[1]} 个文本文件 · 命中 {len(x[0])} 项"))
        elif request.action in {"query","installers"}:
            opts = dict(request.filters)
            opts.setdefault("limit",250)
            if request.action == "installers":
                opts["ext"] = INSTALLERS
            def show(rows):
                text = f"{label} · {len(rows)} 项（已索引目录）"
                if not self.state.settings["roots"]:
                    text += "。请先到「索引搜索」选择目录。"
                self.ai_results.set_rows(self.display_rows(rows),text)
            self.run_job("查询文件索引",lambda _: self.index.search(request.query,**opts),success=show)

    def closeEvent(self, event):
        if not self.closing and self.jobs:
            if not yes(self,"仍有任务","取消可取消的任务，等待其他任务安全结束后退出？"):
                event.ignore()
                return
            self.closing = True
            for _, token in self.jobs.values():
                if token:
                    token.set()
        if self.jobs:
            event.ignore()
            QTimer.singleShot(100,self.close)
            return
        self.closing = True
        if not self.disk.shutdown():
            event.ignore()
            QTimer.singleShot(100, self.close)
            return
        people_ready = self.people.shutdown()
        if not self.background.shutdown() or not people_ready:
            event.ignore()
            QTimer.singleShot(100, self.close)
            return
        self.photo_idle.stop()
        self.photo_poll.stop()
        if self.photo_watcher is not None:
            self.photo_watcher.stop()
        for watcher in list(self.watchers.values()):
            watcher.stop(timeout=0.1)
        self.watchers.clear()
        self.disk.stop_volume_scans()
        self.photo_encoder.close()
        event.accept()


def main(argv=None):
    parser = argparse.ArgumentParser(prog=DISPLAY_NAME)
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--home",type=Path,default=data_directory(),help="Isolated application data directory")
    parser.add_argument("--directory",type=Path)
    parser.add_argument("--smoke-test",action="store_true",help="Show the main window briefly, then exit")
    args = parser.parse_args(argv)
    app = QApplication(sys.argv[:1])
    app.setApplicationName(APP_ID)
    app.setApplicationDisplayName(DISPLAY_NAME)
    app.setOrganizationName("WiseFiles")
    install_glass_font(app)
    try:
        window = Window(args.home)
    except Exception as exc:
        if args.smoke_test:
            raise
        plain(None, f"{DISPLAY_NAME} 无法启动", exc)
        return 1
    if args.directory:
        window.navigate(args.directory)
    window.show()
    if args.smoke_test:
        QTimer.singleShot(500,window.close)
    return app.exec()
