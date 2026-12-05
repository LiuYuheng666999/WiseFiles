"""Qt page for a separately enabled, local-only people album."""
from pathlib import Path
import sqlite3
from threading import Event

from PySide6.QtCore import QRect, QSize, Qt, QThreadPool, QTimer
from PySide6.QtGui import QIcon, QImage, QPixmap
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox, QHBoxLayout, QInputDialog,
                               QLabel, QLineEdit, QListWidget, QListWidgetItem, QMessageBox, QVBoxLayout, QWidget)

from . import people, photos
from .widgets import Job, button

_PAGE = 24


class PeoplePanel(QWidget):
    def __init__(self, state, background, *, reveal):
        super().__init__()
        self.state, self.background, self.reveal = state, background, reveal
        self.database = state.directory / "people-albums.sqlite3"
        self.backend = people.FaceBackend(state.directory)
        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(1)
        self.timer = QTimer(self, singleShot=True)
        self.timer.timeout.connect(self.scan)
        self.job = self.token = None
        self.stopped, self.dirty, self.purge_pending = False, False, False
        self.offset = self.total = 0
        self.groups = []

        outer = QVBoxLayout(self)
        self.enabled = QCheckBox("开启本地人物识别（默认关闭）")
        self.enabled.setChecked(state.settings["people_enabled"])
        self.enabled.toggled.connect(self.switch)
        outer.addWidget(self.enabled)
        note = QLabel("只分析后台分类所选目录；人脸特征和名字只保存在本机。不识别姓名或性别，不上传照片。")
        note.setWordWrap(True)
        outer.addWidget(note)
        self.status = QLabel()
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        outer.addWidget(self.status)

        bar = QHBoxLayout()
        self.query = QLineEdit()
        self.query.setPlaceholderText("按你填写的名字搜索")
        self.query.textChanged.connect(self.refresh)
        bar.addWidget(self.query)
        self.group = QComboBox()
        self.group.setAccessibleName("人物相册")
        self.group.currentIndexChanged.connect(self.choose_album)
        bar.addWidget(self.group, 1)
        self.scan_button = button("立即检查", self.scan, bar)
        button("清除人物数据…", self.ask_purge, bar)
        outer.addLayout(bar)

        self.faces = QListWidget()
        self.faces.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.faces.setIconSize(QSize(50, 50))
        self.faces.itemDoubleClicked.connect(self.open_photo)
        outer.addWidget(self.faces, 1)
        actions = QHBoxLayout()
        self.previous = button("上一页", lambda: self.turn(-1), actions)
        self.next = button("下一页", lambda: self.turn(1), actions)
        self.rename_button = button("命名人物…", self.rename, actions)
        self.merge_button = button("合并整个相册…", self.merge, actions)
        self.move_button = button("移动所选人脸…", self.move, actions)
        outer.addLayout(actions)
        self.faces.itemSelectionChanged.connect(self.update_buttons)
        self.background.scopes_changed.connect(self.scope_changed)
        self.background.enable.toggled.connect(self.scope_changed)
        self.status.setText("尚未开启人物识别。")
        self.refresh()
        if self.enabled.isChecked():
            self.timer.start(1000)

    def switch(self, enabled):
        old = self.state.settings["people_enabled"]
        self.state.settings["people_enabled"] = enabled
        try:
            self.state.save()
        except OSError as exc:
            self.state.settings["people_enabled"] = old
            self.enabled.blockSignals(True)
            self.enabled.setChecked(old)
            self.enabled.blockSignals(False)
            self.status.setText(f"无法保存开关：{exc}")
            return
        self.scope_changed()
        if not enabled:
            self.status.setText("人物识别已关闭；也可清除已保存的人物数据。")

    def scope_changed(self, *_):
        self.timer.stop()
        if self.token:
            self.token.set()
        self.refresh()
        if self.enabled.isChecked() and not self.stopped and not self.purge_pending:
            self.timer.start(1000)

    def scan(self):
        if self.stopped or self.job or self.purge_pending or not self.enabled.isChecked():
            return
        scopes = tuple(self.background.scopes)
        if not scopes and not self.database.is_file():
            self.status.setText("请先在「后台分类」添加照片目录。")
            return
        if not self.background.enable.isChecked():
            self.status.setText("需要先开启后台分类，以便取得所选目录的照片索引。")
            return
        if not self.background.database.is_file():
            self.status.setText("等待后台分类建立照片索引。")
            self.timer.start(5000)
            return
        if not self.background.photo_power_ok():
            self.status.setText("电池供电，人物识别暂缓。")
            self.timer.start(30_000)
            return
        self.status.setText("正在核对本机人物照片…")
        cancel = self.token = Event()
        exclusions = tuple(self.background.exclusions())
        job = self.job = Job(lambda _: people.scan_batch(self.database, self.background.database,
                                                        scopes, exclusions, self.backend, cancel))
        job.signals.done.connect(self.scanned, Qt.ConnectionType.QueuedConnection)
        job.signals.failed.connect(self.scan_failed, Qt.ConnectionType.QueuedConnection)
        job.signals.finished.connect(self.finished, Qt.ConnectionType.QueuedConnection)
        self.pool.start(job)

    def scanned(self, report):
        if self.stopped or self.token.is_set() or not self.enabled.isChecked():
            return
        if report.done or report.retry:
            self.status.setText(f"本批分析 {report.done} 张，暂未能读取 {report.retry} 张。")
        else:
            self.status.setText("当前已看到的索引照片处理完毕，等待新增。")
        self.dirty = True
        if self.isVisible():
            self.refresh()
        self.timer.start(400 if report.pending else 30_000)

    def scan_failed(self, message):
        if self.stopped or self.token.is_set():
            return
        self.status.setText(message)
        self.timer.start(30_000)

    def finished(self):
        self.job = self.token = None
        if self.purge_pending:
            self.clear_data()
        elif not self.stopped and self.enabled.isChecked() and not self.timer.isActive():
            self.timer.start(1000)

    def shutdown(self):
        self.stopped = True
        self.timer.stop()
        if self.token:
            self.token.set()
        return self.job is None

    def ask_purge(self):
        if QMessageBox.question(self, "清除本地人物数据",
                                "删除人物相册、姓名和人脸特征并关闭识别？原照片、主题和其他标签不会被删除。"
                                ) != QMessageBox.StandardButton.Yes:
            return
        self.enabled.setChecked(False)
        if self.enabled.isChecked():
            return
        self.timer.stop()
        self.purge_pending = True
        if self.token:
            self.token.set()
        else:
            self.clear_data()

    def clear_data(self):
        self.purge_pending = False
        try:
            people.purge(self.database)
        except (OSError, sqlite3.Error) as exc:
            self.status.setText(f"未能清除人物数据：{exc}")
        else:
            self.status.setText("本地人物数据已清除，识别已关闭。")
        self.refresh()

    def choose_album(self, *_):
        self.offset = 0
        self.refresh()

    def showEvent(self, event):
        super().showEvent(event)
        if self.dirty:
            QTimer.singleShot(0, self.refresh)

    def turn(self, delta):
        self.offset = max(0, self.offset + delta * _PAGE)
        self.refresh()

    @staticmethod
    def title(album, name):
        return name or f"未命名人物 {album}"

    def refresh(self, *_):
        self.dirty = False
        selected_album = self.group.currentData()
        previous_selection = {i.data(Qt.ItemDataRole.UserRole)[0] for i in self.faces.selectedItems()}
        rows, all_groups, self.total = [], [], 0
        if self.enabled.isChecked():
            try:
                all_groups, rows, self.total = people.overview(
                    self.database, self.background.database, self.background.scopes, self.background.exclusions(),
                    selected_album, limit=_PAGE, offset=self.offset)
                if self.offset and not rows:
                    self.offset = 0
                    all_groups, rows, self.total = people.overview(
                        self.database, self.background.database, self.background.scopes, self.background.exclusions(),
                        selected_album, limit=_PAGE)
            except (OSError, sqlite3.Error) as exc:
                self.status.setText(f"暂时无法读取人物相册：{exc}")
        query = self.query.text().strip().casefold()
        self.groups = all_groups
        self.group.blockSignals(True)
        self.group.clear()
        self.group.addItem("请选择人物", None)
        active = set()
        for album, name, count in all_groups:
            label = self.title(album, name)
            if not query or query in label.casefold():
                active.add(album)
                self.group.addItem(f"{label}（{count} 张）", album)
        self.group.setCurrentIndex(max(0, self.group.findData(selected_album)))
        self.group.blockSignals(False)
        self.faces.clear()
        if selected_album in active:
            for face_id, path, rect, stamp in rows:
                item = QListWidgetItem(Path(path).name)
                item.setToolTip(path)
                item.setData(Qt.ItemDataRole.UserRole, (face_id, path, stamp))
                item.setIcon(self.thumbnail(path, stamp, rect))
                self.faces.addItem(item)
                if face_id in previous_selection:
                    item.setSelected(True)
        else:
            self.offset = self.total = 0
        self.update_buttons()

    @staticmethod
    def thumbnail(path, stamp, rect):
        try:
            blob = photos._photo_bytes(Path(path), stamp)
        except (OSError, ValueError):
            return QIcon()
        photo = QImage.fromData(blob)
        if photo.isNull():
            return QIcon()
        x, y, w, h = rect
        region = QRect(int(x * photo.width()), int(y * photo.height()),
                       max(1, int(w * photo.width())), max(1, int(h * photo.height())))
        return QIcon(QPixmap.fromImage(photo.copy(region).scaled(
            50, 50, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)))

    def open_photo(self, item):
        _, path, stamp = item.data(Qt.ItemDataRole.UserRole)
        from .background import verify_recycle_entry
        try:
            verify_recycle_entry(path, photos._safe_chain(Path(path)), stamp)
        except (OSError, ValueError) as exc:
            self.status.setText(f"照片已移动或变更：{exc}")
            return
        self.reveal(path)

    def update_buttons(self):
        selected = self.group.currentData()
        self.previous.setEnabled(self.offset > 0)
        self.next.setEnabled(self.offset + _PAGE < self.total)
        self.rename_button.setEnabled(selected is not None)
        self.merge_button.setEnabled(selected is not None and len(self.groups) > 1)
        self.move_button.setEnabled(selected is not None and bool(self.faces.selectedItems()))

    def apply(self, fn, *args):
        if self.purge_pending or not self.enabled.isChecked():
            return
        try:
            fn(self.database, *args)
        except (sqlite3.Error, OSError, ValueError) as exc:
            self.status.setText(f"未能更新人物相册：{exc}")
        else:
            self.refresh()

    def rename(self):
        album = self.group.currentData()
        if album is None:
            return
        name = next((name for key, name, _ in self.groups if key == album), "")
        value, ok = QInputDialog.getText(self, "命名人物", "输入昵称，留空恢复未命名：", text=name)
        if ok:
            self.apply(people.rename, album, value)

    def target(self, origin, *, split=False):
        options = [(key, self.title(key, name) + f" [#{key}]") for key, name, _ in self.groups if key != origin]
        if split:
            options.insert(0, (None, "拆到新的未命名相册"))
        if not options:
            return False, None
        value, ok = QInputDialog.getItem(self, "选择目标相册", "选择下列人物相册：",
                                         [label for _, label in options], 0, False)
        return ok, next((key for key, label in options if label == value), None)

    def merge(self):
        album = self.group.currentData()
        ok, destination = self.target(album)
        if ok:
            self.apply(people.merge, album, destination)

    def move(self):
        album = self.group.currentData()
        face_ids = [item.data(Qt.ItemDataRole.UserRole)[0] for item in self.faces.selectedItems()]
        ok, destination = self.target(album, split=True)
        if ok:
            self.apply(people.move_or_split, album, face_ids, destination)
