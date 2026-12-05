"""Opt-in virtual classification page, with one cooperative background job."""
import os
from pathlib import Path
import re
import sqlite3
import time
from threading import Event

from PySide6.QtCore import QItemSelection, QItemSelectionModel, Qt, QThreadPool, QTimer, Signal
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QFileDialog, QHBoxLayout, QInputDialog, QLabel, QListWidget,
    QMessageBox, QStackedWidget, QVBoxLayout, QWidget,
)

from .background import (
    SCENES, UNSURE, correct_photo_group, edit_photo_tags, overview, photo_tags,
    run_classification, tag_overview, validate_scope, scope_key, _under,
)
from .background_scope import (
    ALL_FIXED, CUSTOM, EXPANDED, local_fixed_roots, protected_windows_paths, volume_identity,
)
from .background_watch import NativeChanges
from .photo_gallery import PhotoGallery
from .power import is_on_battery
from .widgets import Job, Results, button

_PAGE = 300
_HEAL_NATIVE = 6 * 3600
_HEAL_FALLBACK = 900
_CHANGE_POLL_MS = 1000
_SCOPE_REFRESH_SECONDS = 30


class BackgroundPanel(QWidget):
    scopes_changed = Signal()
    recycle_requested = Signal(object)
    photo_duplicates_requested = Signal(str)

    def __init__(self, state, encoder, *, location, can_start, hold_model, release_model):
        super().__init__()
        self.state = state
        self.encoder = encoder
        self.location = location
        self.can_start = can_start
        self.hold_model = hold_model
        self.release_model = release_model
        self.database = state.directory / "background-categories.sqlite3"
        self.photo_cache = state.directory / "photo-vectors.sqlite3"
        self.job = self.token = self.after_pause = None
        self.after_recycle = None
        self.stopped = False
        self.pending_restart = False
        self.pending_photos = False
        self.waiting_for_power = False
        self.pause_on_battery = Event()
        if state.settings["background_battery_pause"]:
            self.pause_on_battery.set()
        self.retry_after = 0.0
        self.last_full = time.monotonic()
        self.last_scope_refresh = self.last_full
        self.watcher = None
        self.work = None
        self.dirty_view = False
        self.correction_job = None
        self.visible_rows = {}
        self.recycling = False
        self.offset = 0
        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(1)
        self.timer = QTimer(self, singleShot=True)
        self.timer.timeout.connect(self.kick)
        self.change_poll = QTimer(self, interval=_CHANGE_POLL_MS)
        self.change_poll.timeout.connect(self.poll_changes)

        layout = QVBoxLayout(self)
        self.enable = QCheckBox("开启后台分类")
        self.enable.setChecked(state.settings["background_enabled"])
        self.enable.toggled.connect(self.switch)
        layout.addWidget(self.enable)
        self.battery = QCheckBox("用电池时暂停照片分析")
        self.battery.setChecked(state.settings["background_battery_pause"])
        self.battery.toggled.connect(self.set_battery_pause)
        layout.addWidget(self.battery)
        self.fixed_roots = local_fixed_roots()
        self.active_manual_roots = []
        self.refresh_manual_roots()
        self.scope_mode = QComboBox()
        self.scope_mode.setAccessibleName("后台分类范围")
        self.scope_mode.addItem("整台电脑（本地固定磁盘）", ALL_FIXED)
        self.scope_mode.addItem("本地固定磁盘 + 自选磁盘或文件夹", EXPANDED)
        self.scope_mode.addItem("仅自选磁盘或文件夹", CUSTOM)
        self.scope_mode.setCurrentIndex(self.scope_mode.findData(state.settings["background_scope"]))
        self.scope_mode.currentIndexChanged.connect(self.change_scope_mode)
        layout.addWidget(self.scope_mode)
        instructions = QLabel("后台分类默认关闭。开启后按上方范围在本地分组，跳过受保护的系统目录，不移动原文件或上传内容。")
        instructions.setWordWrap(True)
        layout.addWidget(instructions)
        self.roots = QListWidget()
        self.roots.setMaximumHeight(95)
        self.roots.setAccessibleName("已选分类目录")
        layout.addWidget(self.roots)
        controls = QHBoxLayout()
        self.add_scope_button = button("添加分类范围…", self.add_scope, controls)
        self.remove_scope_button = button("移除所选目录", self.remove_scope, controls)
        button("添加排除文件夹…", self.add_exclusion, controls)
        button("管理排除…", self.manage_exclusions, controls)
        button("立即检查", self.request_scan, controls)
        controls.addStretch()
        layout.addLayout(controls)
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.status)
        filters = QHBoxLayout()
        self.mode = QComboBox()
        self.mode.addItem("文件类型", "files")
        self.mode.addItem("照片主题", "photos")
        self.mode.addItem("照片标签", "tags")
        self.group = QComboBox()
        self.group.setAccessibleName("选择分类分组")
        self.order = QComboBox()
        self.order.setAccessibleName("修改时间排序")
        self.order.addItems(("最近修改优先", "最早修改优先"))
        self.order.currentIndexChanged.connect(self.reset_view)
        self.mode.currentIndexChanged.connect(self.reset_view)
        self.group.currentIndexChanged.connect(self.reset_view)
        filters.addWidget(self.mode)
        filters.addWidget(self.group, 1)
        filters.addWidget(self.order)
        self.gallery_toggle = QCheckBox("缩略图")
        self.gallery_toggle.setChecked(True)
        self.gallery_toggle.toggled.connect(self.reset_view)
        filters.addWidget(self.gallery_toggle)
        button("刷新分组", self.refresh, filters)
        self.correct_button = button("纠正分组…", self.correct_selected, filters)
        self.tag_button = button("编辑照片标签…", self.edit_tags, filters)
        layout.addLayout(filters)
        self.results = Results()
        self.gallery = PhotoGallery()
        self.gallery_hint = QLabel()
        self.gallery_hint.setWordWrap(True)
        self.gallery_hint.setTextFormat(Qt.TextFormat.PlainText)
        self.gallery_page = QWidget()
        album = QVBoxLayout(self.gallery_page)
        album.setContentsMargins(0, 0, 0, 0)
        album.addWidget(self.gallery_hint)
        album.addWidget(self.gallery, 1)
        self.views = QStackedWidget()
        self.views.addWidget(self.results)
        self.views.addWidget(self.gallery_page)
        layout.addWidget(self.views, 1)
        page = QHBoxLayout()
        self.previous = button("上一页", lambda: self.turn_page(-1), page)
        self.next = button("下一页", lambda: self.turn_page(1), page)
        page.addStretch()
        self.selected_count = QLabel()
        page.addWidget(self.selected_count)
        self.select_all_button = button("全选本页", self.select_page, page)
        self.recycle_button = button("移入回收站…", self.request_recycle, page)
        button("查找重复照片…", self.request_photo_duplicates, page)
        layout.addLayout(page)

        self.results.selection.connect(self.update_selection)
        self.gallery.selection.connect(self.update_selection)
        for view in (self.results.table, self.gallery.view):
            shortcut = QShortcut(QKeySequence(Qt.Key.Key_Delete), view)
            shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            shortcut.setAutoRepeat(False)
            shortcut.activated.connect(self.request_recycle)

        self.update_roots()
        self.status.setText(self.scope_status())
        if self.enable.isChecked():
            self.reset_watch()

    @property
    def manual_roots(self):
        return [path for path in self.state.settings["background_roots"][:32]
                if isinstance(path, str) and path and Path(path).is_absolute()]

    @property
    def scopes(self):
        mode = self.state.settings["background_scope"]
        exclusions = tuple(map(scope_key, self.exclusions()))
        source = [] if mode == CUSTOM else list(self.fixed_roots)
        if mode != ALL_FIXED:
            source.extend(self.active_manual_roots)
        choices = {}
        for path in source:
            key = scope_key(path)
            if not any(_under(key, excluded) for excluded in exclusions):
                choices.setdefault(key, path)
        # Fixed disks are typically ancestors of the added folders; only
        # traverse each unique subtree once.
        return [path for key, path in choices.items()
                if not any(other != key and _under(key, other) for other in choices)]

    def refresh_manual_roots(self):
        identities = self.state.settings["background_volumes"]
        active = []
        for path in self.manual_roots:
            if os.name == "nt":
                expected = identities.get(scope_key(path))
                if expected:
                    if volume_identity(path) != expected:
                        continue
                elif not any(_under(scope_key(path), scope_key(root)) for root in self.fixed_roots):
                    # Legacy external volumes lack an identity; require re-selection.
                    continue
            active.append(path)
        changed = active != self.active_manual_roots
        self.active_manual_roots = active
        return changed

    def update_roots(self):
        self.roots.clear()
        mode = self.state.settings["background_scope"]
        custom = mode != ALL_FIXED
        if mode != CUSTOM:
            self.roots.addItems(self.fixed_roots)
            for i in range(self.roots.count()):
                row = self.roots.item(i)
                row.setFlags(row.flags() & ~Qt.ItemFlag.ItemIsSelectable)
        if custom:
            for path in self.manual_roots:
                status = "" if path in self.active_manual_roots else "（未连接或需要重新选择）"
                self.roots.addItem(path + status)
                self.roots.item(self.roots.count() - 1).setData(Qt.ItemDataRole.UserRole, path)
        self.roots.setAccessibleName("分类范围所含磁盘与目录")
        self.remove_scope_button.setEnabled(custom)
        self.reset_view()

    def refresh_fixed_roots(self):
        roots = local_fixed_roots()
        changed = roots != self.fixed_roots
        self.fixed_roots = roots
        return self.refresh_manual_roots() or changed

    def scope_status(self):
        if not self.enable.isChecked():
            return "后台分类尚未开启。"
        if self.scopes:
            return "正在等待后台扫描…"
        if self.state.settings["background_scope"] == CUSTOM:
            return "没有选目录，不扫描。"
        return "未检测到可分类的本地固定磁盘。"

    def change_scope_mode(self, _index):
        old = self.state.settings["background_scope"]
        mode = self.scope_mode.currentData()
        if mode == old or mode not in (ALL_FIXED, CUSTOM, EXPANDED):
            return
        self.state.settings["background_scope"] = mode
        try:
            self.state.save()
        except OSError as exc:
            self.state.settings["background_scope"] = old
            self.scope_mode.blockSignals(True)
            self.scope_mode.setCurrentIndex(self.scope_mode.findData(old))
            self.scope_mode.blockSignals(False)
            self.status.setText(f"未能保存分类范围：{exc}")
            return
        self.refresh_fixed_roots()
        self.scope_changed()

    def add_scope(self):
        path = QFileDialog.getExistingDirectory(self, "选择后台分类目录", str(self.location()))
        if not path:
            return
        try:
            retained = [existing for existing in self.manual_roots if scope_key(existing) != scope_key(path)]
            if len(retained) >= 32:
                raise ValueError("最多选择 32 个分类目录。")
            normalized = validate_scope(path, retained, self.state.directory)
            if any(_under(scope_key(normalized), scope_key(root)) for root in self.exclusions()):
                raise ValueError("该目录已被排除，排除优先于分类范围。")
            identity = volume_identity(normalized)
            if os.name == "nt" and identity is None:
                raise ValueError("无法确定该磁盘的卷标识。仅支持可识别的本地磁盘。")
            updated = [*retained, normalized]
            identities = {scope_key(p): self.state.settings["background_volumes"].get(scope_key(p))
                          for p in retained}
            if identity:
                identities[scope_key(normalized)] = identity
            mode = self.state.settings["background_scope"]
            self.save_scopes(updated, identities=identities, mode=EXPANDED if mode == ALL_FIXED else mode)
        except (ValueError, OSError) as exc:
            QMessageBox.warning(self, "无法添加目录", str(exc))
            return
        self.scope_changed()

    def remove_scope(self):
        item = self.roots.currentItem()
        path = item.data(Qt.ItemDataRole.UserRole) if item else None
        if not path:
            return
        try:
            updated = [other for other in self.manual_roots if other != path]
            self.save_scopes(updated, identities={
                key: value for key, value in self.state.settings["background_volumes"].items()
                if key != scope_key(path)
            })
        except OSError as exc:
            self.status.setText(f"未能保存目录：{exc}")
            return
        self.scope_changed()

    def save_scopes(self, paths, *, identities=None, mode=None):
        settings = self.state.settings
        old = {key: settings[key] for key in ("background_roots", "background_volumes", "background_scope")}
        settings["background_roots"] = paths
        if mode is not None:
            settings["background_scope"] = mode
        elif identities is None and settings["background_scope"] == ALL_FIXED:
            settings["background_scope"] = CUSTOM
        if identities is not None:
            settings["background_volumes"] = identities
        try:
            self.state.save()
        except OSError:
            settings.update(old)
            raise
        self.scope_mode.blockSignals(True)
        self.scope_mode.setCurrentIndex(self.scope_mode.findData(settings["background_scope"]))
        self.scope_mode.blockSignals(False)
        self.refresh_manual_roots()

    def save_exclusions(self, paths):
        old = self.state.settings["background_exclude"]
        self.state.settings["background_exclude"] = paths
        try:
            self.state.save()
        except OSError as exc:
            self.state.settings["background_exclude"] = old
            self.status.setText(f"未能保存排除范围：{exc}")
            return
        self.scope_changed()

    def add_exclusion(self):
        path = QFileDialog.getExistingDirectory(self, "选择要排除的文件夹", str(self.location()))
        if not path:
            return
        old = self.state.settings["background_exclude"]
        if len(old) >= 128:
            self.status.setText("最多添加 128 个排除文件夹。")
            return
        if not any(scope_key(path) == scope_key(other) for other in old):
            self.save_exclusions([*old, path])

    def manage_exclusions(self):
        paths = [p for p in self.state.settings["background_exclude"] if isinstance(p, str)]
        if not paths:
            self.status.setText("没有手动排除的文件夹。")
            return
        path, ok = QInputDialog.getItem(self, "取消排除", "选择要重新纳入范围的文件夹：", paths, 0, False)
        if ok:
            self.save_exclusions([p for p in paths if p != path])

    def scope_changed(self):
        if self.token:
            self.token.set()
        self.update_roots()
        self.scopes_changed.emit()
        self.reset_watch()
        self.pending_restart = self.enable.isChecked() and bool(self.scopes)
        self.status.setText(self.scope_status())

    def switch(self, enabled):
        old = self.state.settings["background_enabled"]
        self.state.settings["background_enabled"] = enabled
        try:
            self.state.save()
        except OSError as exc:
            self.state.settings["background_enabled"] = old
            self.enable.blockSignals(True)
            self.enable.setChecked(old)
            self.enable.blockSignals(False)
            self.status.setText(f"未能保存开关：{exc}")
            return
        if enabled and self.refresh_fixed_roots():
            self.update_roots()
            self.scopes_changed.emit()
        self.reset_watch()
        if enabled:
            self.pending_restart = bool(self.scopes)
            self.status.setText(self.scope_status())
        else:
            self.pending_restart = self.pending_photos = self.waiting_for_power = False
            self.timer.stop()
            if self.token:
                self.token.set()
            self.status.setText("已关闭，将在当前批次结束后停止。" if self.token else "已关闭，已分类记录保留。")

    def set_battery_pause(self, enabled):
        old = self.state.settings["background_battery_pause"]
        self.state.settings["background_battery_pause"] = enabled
        try:
            self.state.save()
        except OSError as exc:
            self.state.settings["background_battery_pause"] = old
            self.battery.blockSignals(True)
            self.battery.setChecked(old)
            self.battery.blockSignals(False)
            self.status.setText(f"未能保存省电设置：{exc}")
            return
        (self.pause_on_battery.set if enabled else self.pause_on_battery.clear)()
        self.poll_changes()

    def photo_power_ok(self):
        # Called from both Qt and the worker; avoid accessing Qt objects here.
        return not (self.pause_on_battery.is_set() and is_on_battery())

    def request_scan(self):
        if self.enable.isChecked() and self.refresh_fixed_roots():
            self.scope_changed()
        if not self.enable.isChecked() or not self.scopes:
            self.status.setText(self.scope_status())
            return
        self.pending_restart = True
        self.retry_after = 0
        if self.job is None:
            self.timer.start(0)

    def exclusions(self):
        settings = self.state.settings
        paths = (*settings["exclude"], *settings["background_exclude"])
        return tuple(path for path in paths if isinstance(path, str) and path) + (
            str(self.state.directory),
        ) + protected_windows_paths((*self.fixed_roots, *self.manual_roots))

    def reset_watch(self):
        if self.watcher is not None:
            self.watcher.stop()
            self.watcher = None
        self.change_poll.stop()
        if not self.stopped and self.enable.isChecked():
            self.last_full = time.monotonic()
            self.retry_after = 0.0
            scopes = self.scopes
            if scopes:
                self.watcher = NativeChanges(scopes, self.exclusions())
            self.change_poll.start()

    def poll_changes(self):
        if not self.stopped and self.enable.isChecked() and time.monotonic() - self.last_scope_refresh >= _SCOPE_REFRESH_SECONDS:
            self.last_scope_refresh = time.monotonic()
            if self.refresh_fixed_roots():
                self.scope_changed()
        if self.stopped or self.recycling or self.job is not None or self.timer.isActive() or self.watcher is None:
            return
        if time.monotonic() < self.retry_after:
            return
        if self.waiting_for_power and self.photo_power_ok():
            self.waiting_for_power = False
            self.pending_photos = True
        healthy = self.watcher.healthy
        if time.monotonic() - self.last_full >= (_HEAL_NATIVE if healthy else _HEAL_FALLBACK):
            if healthy:
                self.pending_restart = True
            else:
                self.reset_watch()
        if self.pending_restart or self.pending_photos or self.watcher.inbox.ready():
            self.timer.start(350)

    def kick(self):
        if self.stopped or self.recycling or self.job is not None or not self.enable.isChecked() or not self.scopes:
            return
        if not self.can_start():
            self.status.setText("照片检索完成后继续后台分类。")
            self.timer.start(2500)
            return
        if (self.state.settings["background_scope"] != ALL_FIXED and self.refresh_manual_roots()):
            self.scope_changed()
            return
        scopes = tuple(self.scopes)
        changes = None
        renewed_all = self.pending_restart
        inbox = self.watcher.inbox if self.watcher is not None else None
        if self.pending_restart:
            if inbox:
                inbox.discard_known()
        else:
            roots, paths = inbox.drain() if inbox else ((), ())
            if roots:
                renewed_all = set(roots) == set(scopes)
                scopes = roots
            elif paths or self.pending_photos:
                changes = paths
            else:
                return
        self.pending_restart = False
        self.pending_photos = self.pending_photos and not renewed_all and changes != ()
        self.work = scopes, changes, renewed_all, inbox
        self.hold_model()
        token = self.token = Event()
        excludes = self.exclusions()
        rules = dict(self.state.settings["rules"])
        volumes = None
        if os.name == "nt":
            pinned = self.state.settings["background_volumes"]
            volumes = {}
            for root in scopes:
                anchor = Path(root).anchor.casefold()
                expected = pinned.get(scope_key(root)) or volume_identity(root)
                if not anchor or not expected or (anchor in volumes and volumes[anchor] != expected):
                    self.hold_off_for_volume()
                    self.job = self.token = self.work = None
                    self.release_model()
                    return
                volumes[anchor] = expected
        if changes is None:
            self.status.setText("正在核对目录变化，已有分类继续保留…")
        job = self.job = Job(lambda progress: run_classification(
            self.database, self.photo_cache, scopes, excludes, rules, self.encoder,
            cancel=token, progress=progress, changes=changes, allow_photos=self.photo_power_ok,
            expected_volumes=volumes, identify_volume=volume_identity,
        ))
        self.update_selection()
        job.signals.progress.connect(self.progress, Qt.ConnectionType.QueuedConnection)
        job.signals.done.connect(self.done, Qt.ConnectionType.QueuedConnection)
        job.signals.failed.connect(self.failed, Qt.ConnectionType.QueuedConnection)
        job.signals.finished.connect(self.finished, Qt.ConnectionType.QueuedConnection)
        self.pool.start(job, -1)

    def progress(self, value):
        if not self.stopped and self.token is not None and not self.token.is_set():
            self.status.setText(value)

    def hold_off_for_volume(self):
        if self.enable.isChecked():
            if self.refresh_fixed_roots():
                self.scope_changed()
            self.pending_restart = bool(self.scopes)
            self.retry_after = time.monotonic() + _SCOPE_REFRESH_SECONDS
            self.status.setText("磁盘已离线、发生变化或无法确认身份。本轮已停止，已有分类记录保留。")

    def done(self, report):
        if self.stopped:
            return
        if report.volume_changed:
            self.hold_off_for_volume()
            return
        if self.work and self.enable.isChecked():
            scopes, changes, renewed_all, inbox = self.work
            current_inbox = self.watcher.inbox if self.watcher is not None else None
            if inbox is current_inbox:
                if renewed_all and (report.index_complete or not report.cancelled):
                    self.last_full = time.monotonic()
                if report.cancelled and report.index_complete:
                    self.pending_photos = True
                self.waiting_for_power = getattr(report, "photo_deferred", False) or self.waiting_for_power
                if getattr(report, "needs_full", False):
                    self.pending_restart = True
                if report.cancelled and not report.index_complete:
                    self.retry_work()
                retries = getattr(report, "retry_paths", ())
                if retries and inbox is not None:
                    for path in retries:
                        inbox.record("modified", False, path)
                    self.pending_photos = True
                    self.retry_after = time.monotonic() + 15
        if not self.enable.isChecked():
            self.status.setText("已关闭，已分类记录保留。")
        elif report.cancelled:
            self.status.setText("后台分类已暂停，已完成记录保留。")
        elif (self.work and not self.work[1]) or (
            report.updated or report.deleted or report.photos or report.skipped or report.photo_error
            or report.photo_deferred
        ):
            message = (f"已保留已有分类 · 本轮更新 {report.updated:,} 个文件"
                       f" · 分析 {report.photos:,} 张照片")
            if getattr(report, "deleted", 0):
                message += f" · 移除 {report.deleted:,} 条失效记录"
            if report.skipped:
                message += f" · 跳过 {report.skipped:,} 项"
            if getattr(report, "photo_deferred", False):
                message += " · 电池供电，照片分析已暂停"
            if report.photo_error:
                message += f"。文件分类正常；照片暂待分析：{report.photo_error}"
            self.status.setText(message)
        if report.updated or report.deleted or report.photos:
            if self.isVisible():
                self.refresh()
            else:
                self.dirty_view = True

    def retry_work(self):
        if self.work is None:
            return
        scopes, changes, renewed_all, inbox = self.work
        if inbox is not (self.watcher.inbox if self.watcher is not None else None):
            return
        if renewed_all or inbox is None:
            self.pending_restart = True
        elif changes is None:
            inbox.mark_full(scopes)
        else:
            if not changes:
                self.pending_photos = True
            for path in changes:
                inbox.record("modified", False, path)

    def failed(self, message):
        if not self.stopped:
            self.retry_work()
            self.retry_after = time.monotonic() + 30
            self.status.setText(f"本轮分类未完成：{message}。稍后重试。")

    def finished(self):
        self.job = self.token = self.work = None
        if self.stopped:
            return
        self.update_selection()
        self.release_model()
        recycle, self.after_recycle = self.after_recycle, None
        if recycle is not None:
            recycle()
            return
        self.resume_search()
        if self.enable.isChecked() and self.scopes:
            self.poll_changes()

    def resume_search(self):
        resume, self.after_pause = self.after_pause, None
        if resume is not None:
            QTimer.singleShot(0, resume)

    def pause_for_search(self, resume):
        if self.token is None and not self.recycling:
            return False
        self.after_pause = resume
        if self.token is not None:
            self.token.set()
        return True

    def shutdown(self):
        self.stopped = True
        self.after_pause = None
        self.timer.stop()
        self.reset_watch()
        self.gallery.stop()
        if self.token:
            self.token.set()
        return self.job is None and self.correction_job is None

    def correct_selected(self):
        if self.stopped or self.correction_job is not None or self.mode.currentData() != "photos":
            return
        selected = self.selected_rows()
        if not 1 <= len(selected) <= 50:
            self.status.setText("请先在当前照片分组选择 1–50 张照片。")
            return
        restore = "恢复自动分组"
        choices = [label for label, _ in SCENES] + [UNSURE, restore]
        label, ok = QInputDialog.getItem(self, "纠正照片分组",
            f"为 {len(selected)} 张照片选分组，只改本地记录，不移动文件。", choices, 0, False)
        if not ok:
            return
        scopes, exclusions = tuple(self.scopes), self.exclusions()
        self.correct_button.setEnabled(False)
        self.status.setText("正在保存手动分组…")
        job = self.correction_job = Job(lambda _: correct_photo_group(
            self.database, scopes, selected, None if label == restore else label, excludes=exclusions))
        job.signals.done.connect(self.correction_done, Qt.ConnectionType.QueuedConnection)
        job.signals.failed.connect(self.correction_failed, Qt.ConnectionType.QueuedConnection)
        job.signals.finished.connect(self.correction_finished, Qt.ConnectionType.QueuedConnection)
        QThreadPool.globalInstance().start(job)

    def edit_tags(self):
        if self.stopped or self.correction_job is not None or self.mode.currentData() not in {"photos", "tags"}:
            return
        rows = self.selected_rows()
        if not 1 <= len(rows) <= 50:
            self.status.setText("请先选择 1–50 张照片。")
            return
        prompt = "输入标签，用中文或英文逗号分隔。留空表示不贴标签；输入 /auto 恢复自动标签。"
        if len(rows) > 1:
            prompt = f"将为 {len(rows)} 张照片设置相同的一组标签。\n" + prompt
        scopes, excludes = tuple(self.scopes), self.exclusions()
        current = ""
        if len(rows) == 1:
            try:
                current = "，".join(photo_tags(self.database, scopes, rows[0]["path"], rows[0]["stamp"], excludes=excludes))
            except sqlite3.Error as exc:
                self.status.setText(f"暂时无法读取标签：{exc}")
                return
        text, ok = QInputDialog.getText(self, "编辑照片标签", prompt, text=current)
        if not ok:
            return
        labels = None if text.strip() == "/auto" else re.split("[，,]", text)
        self.correct_button.setEnabled(False)
        self.tag_button.setEnabled(False)
        self.status.setText("正在保存照片标签…")
        job = self.correction_job = Job(lambda _: edit_photo_tags(
            self.database, scopes, rows, labels, excludes=excludes))
        job.signals.done.connect(self.tag_done, Qt.ConnectionType.QueuedConnection)
        job.signals.failed.connect(self.correction_failed, Qt.ConnectionType.QueuedConnection)
        job.signals.finished.connect(self.correction_finished, Qt.ConnectionType.QueuedConnection)
        QThreadPool.globalInstance().start(job)

    def tag_done(self, outcome):
        if not self.stopped:
            changed, skipped = outcome
            self.refresh()
            self.status.setText(f"已更新 {changed:,} 张照片的标签；跳过 {skipped:,} 张。原照片未改动。")

    def correction_done(self, outcome):
        if self.stopped:
            return
        changed, skipped = outcome
        self.refresh()
        message = f"已更新 {changed:,} 张照片的分组"
        if skipped:
            message += f"；{skipped:,} 张文件已变更、移动或不可读，未修改"
        self.status.setText(message + "。原照片未移动。")

    def correction_failed(self, error):
        if not self.stopped:
            self.status.setText(f"未能保存分组：{error}")

    def correction_finished(self):
        self.correction_job = None
        self.correct_button.setEnabled(not self.stopped and self.mode.currentData() == "photos")
        self.tag_button.setEnabled(not self.stopped and self.mode.currentData() in {"photos", "tags"})

    def showEvent(self, event):
        super().showEvent(event)
        if self.dirty_view:
            QTimer.singleShot(0, self.refresh)

    def selected_rows(self):
        paths = self.gallery.paths_selected() if self.views.currentWidget() is self.gallery_page else self.results.paths()
        return [self.visible_rows[str(path)] for path in paths if str(path) in self.visible_rows]

    def update_selection(self, *_):
        count = len(self.selected_rows())
        self.selected_count.setText(f"已选 {count} 项")
        self.recycle_button.setEnabled(bool(count) and not self.recycling and not self.stopped)
        self.select_all_button.setEnabled(bool(self.visible_rows))

    def select_page(self):
        view = self.gallery.view if self.views.currentWidget() is self.gallery_page else self.results.table
        view.selectAll()

    def request_recycle(self):
        if not self.recycling and not self.stopped:
            rows = self.selected_rows()
            if rows:
                self.recycle_requested.emit(rows)

    def begin_recycle(self, start):
        self.recycling = True
        self.update_selection()
        if self.token is None:
            start()
        else:
            self.after_recycle = start
            self.token.set()
            self.status.setText("等待当前分类批次结束，随后移入回收站…")

    def finish_recycle(self):
        self.recycling = False
        self.update_selection()
        self.resume_search()
        self.poll_changes()

    def request_photo_duplicates(self):
        if self.state.settings["background_scope"] != CUSTOM or any(p == str(Path(p).anchor) for p in self.scopes):
            # A broad classification scope is not consent to hash a whole disk.
            root = QFileDialog.getExistingDirectory(self, "选择要查重的照片文件夹", str(self.location()))
            if root and Path(root) != Path(Path(root).anchor):
                self.photo_duplicates_requested.emit(root)
            elif root:
                self.status.setText("请选一个照片文件夹，不直接查重整块磁盘。")
            return
        scopes = self.scopes
        if not scopes:
            self.status.setText("请先添加要查重的目录。")
            return
        selected = self.roots.currentItem()
        selected_path = selected.data(Qt.ItemDataRole.UserRole) if selected else None
        if selected_path in scopes:
            root = selected_path
        elif len(scopes) == 1:
            root = scopes[0]
        else:
            root, ok = QInputDialog.getItem(self, "查找重复照片", "选择要检查的目录：", scopes, 0, False)
            if not ok:
                return
        self.photo_duplicates_requested.emit(root)

    def reset_view(self):
        self.results.table.clearSelection()
        self.gallery.view.clearSelection()
        self.offset = 0
        self.refresh()

    def turn_page(self, direction):
        self.results.table.clearSelection()
        self.gallery.view.clearSelection()
        self.offset = max(0, self.offset + direction * _PAGE)
        self.refresh()

    def refresh(self):
        self.dirty_view = False
        mode = self.mode.currentData()
        is_photo = mode in {"photos", "tags"}
        gallery = is_photo and self.gallery_toggle.isChecked()
        self.gallery_toggle.setEnabled(is_photo)
        self.correct_button.setEnabled(mode == "photos" and self.correction_job is None)
        self.tag_button.setEnabled(is_photo and self.correction_job is None)
        selected = {row["path"]: row["stamp"] for row in self.selected_rows()}
        self.views.setCurrentWidget(self.gallery_page if gallery else self.results)
        wanted = self.group.currentData()
        try:
            options = dict(limit=_PAGE, offset=self.offset, oldest_first=self.order.currentIndex() == 1)
            if mode == "tags":
                groups, rows = tag_overview(self.database, self.scopes, tag=wanted, excludes=self.exclusions(), **options)
            else:
                groups, rows = overview(self.database, self.scopes, mode=mode, group=wanted, excludes=self.exclusions(), **options)
        except sqlite3.Error as exc:
            message = f"暂时无法读取分类：{exc}"
            self.results.note.setText(message)
            self.gallery_hint.setText(message)
            self.visible_rows = {}
            self.update_selection()
            return
        groups_by_name = dict(groups)
        self.group.blockSignals(True)
        self.group.clear()
        self.group.addItem("请选择分组", None)
        for name, count in groups:
            self.group.addItem(f"{name}（{count:,}）", name)
        self.group.setCurrentIndex(max(0, self.group.findData(wanted)))
        self.group.blockSignals(False)
        count = groups_by_name.get(wanted, 0)
        if count and self.offset >= count:
            self.offset = 0
            return self.refresh()
        if not count:
            self.offset = 0
        self.previous.setEnabled(self.offset > 0)
        self.next.setEnabled(self.offset + len(rows) < count)
        hint = (f"{wanted} · 第 {self.offset + 1:,}–{self.offset+len(rows):,} 项，共 {count:,} 项" if rows
                else "请选择一个分类。" if groups else "当前目录还没有分类记录。")
        self.visible_rows = {str(Path(row["path"])): row for row in rows}
        if gallery:
            self.gallery_hint.setText(hint)
            self.results.set_rows([], hint)
            self.gallery.set_rows(rows)
        else:
            displayed = [dict(row, category=row["category"] + "（手动）") if row["manual"] else row for row in rows]
            self.results.set_rows(displayed, hint)
            self.gallery.set_rows([])
        view = self.gallery.view if gallery else self.results.table
        selection = QItemSelection()
        for i, row in enumerate(rows):
            if selected.get(row["path"]) == row["stamp"]:
                index = self.gallery.model.index_for(i) if gallery else self.results.model.index(i, 0)
                selection.select(index, index)
        flags = QItemSelectionModel.SelectionFlag
        view.selectionModel().select(selection, flags.ClearAndSelect if gallery else flags.ClearAndSelect | flags.Rows)
        self.update_selection()
