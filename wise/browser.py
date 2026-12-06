"""Read-only Qt file browser. Mutation is always delegated to the main window."""
from __future__ import annotations

import fnmatch
import os
from pathlib import Path

from PySide6.QtCore import (
    QDir, QEvent, QItemSelectionModel, QMimeData, QModelIndex, QSize,
    QSortFilterProxyModel, Qt, QTimer, QUrl, Signal,
)
from PySide6.QtGui import QDrag, QKeySequence
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QFileSystemModel, QHBoxLayout, QLabel, QLineEdit,
    QListView, QMenu, QScrollArea, QSizePolicy, QStackedWidget, QStyledItemDelegate, QTabWidget, QToolButton,
    QStyleOptionViewItem, QTreeView, QVBoxLayout, QWidget,
)

from .disk import FILE_CATEGORIES, category_for
from .glass_ui import glass_file_icon, glass_icon


def _normalized(path: str | os.PathLike[str]) -> Path:
    # Never resolve here: retain user-written UNC names, and do not traverse links.
    return Path(os.path.abspath(os.path.expanduser(os.fspath(path))))


def _key(path: str) -> str:
    return os.path.normcase(os.path.normpath(path))


class _Filter(QSortFilterProxyModel):
    def __init__(self, parent):
        super().__init__(parent)
        self.location = ""
        self.pattern = ""
        self.kind = 0
        self.group = False
        self.rules = {}
        self.setDynamicSortFilter(True)

    def configure(self, location: str, pattern: str, kind: int | str, group: bool) -> None:
        if (self.location, self.pattern, self.kind, self.group) == (location, pattern, kind, group):
            return
        self.location, self.pattern, self.kind, self.group = location, pattern, kind, group
        self.invalidate()

    def filterAcceptsRow(self, row, parent):  # noqa: N802
        if not self.pattern and not self.kind:
            return True
        model = self.sourceModel()
        if model is None or not parent.isValid() or _key(model.filePath(parent)) != self.location:
            # Do not hide the view root or any ancestor.
            return True
        index = model.index(row, 0, parent)
        if not index.isValid():
            return False
        directory = model.isDir(index)
        if (self.kind == 1 and not directory) or (directory and self.kind not in (0, 1)):
            return False
        name = model.fileName(index)
        if isinstance(self.kind, str) and category_for(name, self.rules) != self.kind:
            return False
        if not self.pattern:
            return True
        name = name.casefold()
        return (fnmatch.fnmatchcase(name, self.pattern) if any(c in self.pattern for c in "*?[")
                else self.pattern in name)

    def lessThan(self, left, right):  # noqa: N802
        model = self.sourceModel()
        a, b = model.fileInfo(left), model.fileInfo(right)
        descending = self.sortOrder() == Qt.SortOrder.DescendingOrder
        if a.isDir() != b.isDir():
            return not a.isDir() if descending else a.isDir()
        a_name, b_name = a.fileName().casefold(), b.fileName().casefold()
        a_ext, b_ext = a.suffix().casefold(), b.suffix().casefold()
        if self.group and not a.isDir() and a_ext != b_ext:
            return a_ext > b_ext if descending else a_ext < b_ext
        if left.column() == 1:
            return (a.size(), a_name) < (b.size(), b_name)
        if left.column() == 2:
            return (a_ext, a_name) < (b_ext, b_name)
        if left.column() == 3:
            return (a.lastModified().toMSecsSinceEpoch(), a_name) < (b.lastModified().toMSecsSinceEpoch(), b_name)
        return a_name < b_name


class _FileIconDelegate(QStyledItemDelegate):
    def initStyleOption(self, option, index):  # noqa: N802
        super().initStyleOption(option, index)
        if index.column() != 0:
            return
        proxy = index.model()
        info = proxy.sourceModel().fileInfo(proxy.mapToSource(index))
        suffix = info.suffix().casefold()
        if info.isDir():
            kind = "folder"
        elif suffix == "pdf":
            kind = "pdf"
        elif suffix in {"xls", "xlsx", "ods", "csv"}:
            kind = "sheet"
        else:
            kind = category_for(info.fileName())
        option.icon = glass_file_icon(kind, info.isSymLink() or suffix == "lnk")
        option.decorationSize = self.parent().iconSize()
        option.features |= QStyleOptionViewItem.ViewItemFeature.HasDecoration


class _ViewInputs:
    """Shared keyboard and clipboard/drop routing for list and grid views."""
    def _setup(self, tab) -> None:
        self.tab = tab
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setDragDropMode(QAbstractItemView.DragDropMode.DragDrop)
        self.setAcceptDrops(True)
        self.viewport().setAcceptDrops(True)
        self.setDragEnabled(True)
        self.setDefaultDropAction(Qt.DropAction.CopyAction)
        self.setDropIndicatorShown(True)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._context)
        self.doubleClicked.connect(tab.activate_index)

    def _context(self, point):
        self.tab.pane.focused.emit(self.tab.pane)
        self.tab.context_menu(self, point)

    def focusInEvent(self, event):  # noqa: N802
        super().focusInEvent(event)
        self.tab.pane.focused.emit(self.tab.pane)

    def mousePressEvent(self, event):  # noqa: N802
        self.tab.pane.focused.emit(self.tab.pane)
        super().mousePressEvent(event)

    def keyPressEvent(self, event):  # noqa: N802
        standard = QKeySequence.StandardKey
        for key, action in ((standard.Copy, "copy"), (standard.Cut, "cut"), (standard.Paste, "paste")):
            if event.matches(key):
                self.tab.pane.actionRequested.emit(action)
                event.accept()
                return
        key, modifiers = event.key(), event.modifiers()
        actions = {Qt.Key.Key_F2: "rename", Qt.Key.Key_Delete: "trash"}
        if modifiers == Qt.KeyboardModifier.NoModifier and key in actions:
            self.tab.pane.actionRequested.emit(actions[key])
            event.accept()
            return
        if modifiers in (Qt.KeyboardModifier.NoModifier, Qt.KeyboardModifier.KeypadModifier) and key in (
                Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.tab.activate_index(self.currentIndex())
            event.accept()
            return
        super().keyPressEvent(event)

    def startDrag(self, supported_actions):  # noqa: N802
        paths = self.tab.pane.selected()
        if not paths:
            return
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(str(path)) for path in paths])
        drag = QDrag(self)
        drag.setMimeData(mime)
        # Only advertise COPY. A foreign window must never delete sources via a drag.
        drag.exec(Qt.DropAction.CopyAction, Qt.DropAction.CopyAction)

    @staticmethod
    def _accept_copy(event) -> bool:
        urls = event.mimeData().urls()
        if not urls or not all(url.isLocalFile() and url.toLocalFile() for url in urls):
            event.ignore()
            return False
        if not event.possibleActions() & Qt.DropAction.CopyAction:
            event.ignore()
            return False
        event.setDropAction(Qt.DropAction.CopyAction)
        event.accept()
        return True

    def dragEnterEvent(self, event):  # noqa: N802
        self._accept_copy(event)

    def dragMoveEvent(self, event):  # noqa: N802
        self._accept_copy(event)

    def dropEvent(self, event):  # noqa: N802
        if not self._accept_copy(event):
            return
        target = self.tab.current_path
        index = self.indexAt(event.position().toPoint())
        source = self.tab.proxy.mapToSource(index)
        model = self.tab.pane._model
        if source.isValid() and model.isDir(source):
            target = Path(model.filePath(source))
        paths = [Path(url.toLocalFile()) for url in event.mimeData().urls()]
        self.tab.pane.focused.emit(self.tab.pane)
        self.tab.pane.dropped.emit(paths, str(target))


class _Tree(_ViewInputs, QTreeView):
    pass


class _Grid(_ViewInputs, QListView):
    pass


def _tool(label: str, tip: str, callback, parent) -> QToolButton:
    button = QToolButton(parent)
    button.setText(label)
    button.setToolTip(tip)
    button.setAccessibleName(tip)
    button.clicked.connect(callback)
    return button


class _Tab(QWidget):
    def __init__(self, pane, path):
        super().__init__(pane)
        self.pane = pane
        self.current_path = path
        self.pending_reveal = None
        self.history = [path]
        self.position = 0
        self.proxy = _Filter(self)
        self.proxy.setSourceModel(pane._model)
        self.proxy.sort(0)
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 4, 0, 0)
        root.setSpacing(5)

        nav = QHBoxLayout()
        self.back_button = _tool("‹", "后退", lambda: self.history_step(-1), self)
        self.forward_button = _tool("›", "前进", lambda: self.history_step(1), self)
        self.up_button = _tool("↑", "上一级", self.up, self)
        for control, symbol in ((self.back_button, "back"), (self.forward_button, "forward"), (self.up_button, "up")):
            control.setIcon(glass_icon(symbol))
            control.setObjectName("glassIconButton")
            control.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        self.drives_button = _tool("磁盘 ▾", "本机磁盘", self.show_drives, self)
        for button in (self.back_button, self.forward_button, self.up_button, self.drives_button):
            nav.addWidget(button)
        self.address = QLineEdit(self)
        self.address.setObjectName("glassAddress")
        self.address.setAccessibleName("文件夹地址")
        self.address.setPlaceholderText(r"输入路径或网络地址，如 \\server\share")
        self.address.returnPressed.connect(self.from_address)
        self.address.installEventFilter(self)
        nav.addWidget(self.address, 1)
        root.addLayout(nav)

        self.crumb_scroll = QScrollArea(self)
        self.crumb_scroll.setObjectName("glassBreadcrumbs")
        self.crumb_scroll.setWidgetResizable(True)
        self.crumb_scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        self.crumb_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.crumb_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.crumb_scroll.setFixedHeight(self.address.sizeHint().height() + self.crumb_scroll.horizontalScrollBar().sizeHint().height() + 4)
        self.crumb_widget = QWidget(self.crumb_scroll)
        self.crumbs = QHBoxLayout(self.crumb_widget)
        self.crumb_widget.setObjectName("glassCrumbContent")
        self.crumbs.setContentsMargins(0, 0, 0, 0)
        self.crumbs.setSpacing(2)
        self.crumb_scroll.setWidget(self.crumb_widget)
        root.addWidget(self.crumb_scroll)

        self.folder_title = QLabel(path.name or str(path), self)
        self.folder_title.setObjectName("glassFolderTitle")
        self.folder_title.setTextFormat(Qt.TextFormat.PlainText)
        self.folder_title.setToolTip(str(path))
        self.folder_title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        root.addWidget(self.folder_title)

        filters = QHBoxLayout()
        self.pattern = QLineEdit(self)
        self.pattern.setObjectName("glassFilter")
        self.pattern.setAccessibleName("筛选当前文件夹")
        self.pattern.setPlaceholderText("筛选名称或 *.扩展名")
        self.pattern.addAction(glass_icon("search"), QLineEdit.ActionPosition.LeadingPosition)
        self.pattern.setClearButtonEnabled(True)
        self.pattern.textChanged.connect(self.update_filter)
        self.pattern.installEventFilter(self)
        self.kind = QComboBox(self)
        self.kind.setAccessibleName("文件分类")
        self.kind.setToolTip("按分类筛选当前文件夹")
        self.set_category_rules(pane.category_rules)
        self.kind.currentIndexChanged.connect(self.update_filter)
        self.group = _tool("按类型聚类", "将相同扩展名相邻显示", self.update_filter, self)
        self.group.setCheckable(True)
        sort = QToolButton(self)
        sort.setText("排序 ▾")
        sort.setAccessibleName("文件排序")
        sort.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        sorting = QMenu(sort)
        for column, label in enumerate(("名称", "大小", "类型", "修改时间")):
            order_menu = sorting.addMenu(label)
            for order, caption in ((Qt.SortOrder.AscendingOrder, "升序"), (Qt.SortOrder.DescendingOrder, "降序")):
                item = order_menu.addAction(caption)
                item.triggered.connect(lambda _checked=False, col=column, direction=order:
                                       self.tree.sortByColumn(col, direction))
        sort.setMenu(sorting)
        self.list_mode = _tool("", "列表视图", self.show_list, self)
        self.mode = _tool("", "网格视图", self.change_view, self)
        for control, symbol in ((self.list_mode, "list"), (self.mode, "grid")):
            control.setObjectName("glassIconButton")
            control.setIcon(glass_icon(symbol))
            control.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        self.list_mode.setCheckable(True)
        self.list_mode.setChecked(True)
        self.mode.setCheckable(True)
        filters.addWidget(self.pattern, 1)
        filters.addWidget(self.kind)
        filters.addWidget(self.group)
        filters.addWidget(sort)
        filters.addWidget(self.list_mode)
        filters.addWidget(self.mode)
        root.addLayout(filters)

        self.views = QStackedWidget(self)
        self.tree = _Tree(self)
        self.tree.setObjectName("glassFiles")
        self.tree.setItemDelegate(_FileIconDelegate(self.tree))
        self.tree.setIconSize(QSize(21, 21))
        self.tree._setup(self)
        self.tree.setRootIsDecorated(False)
        self.tree.setItemsExpandable(False)
        self.tree.setIndentation(0)
        self.tree.setUniformRowHeights(True)
        self.tree.setAlternatingRowColors(True)
        self.tree.setModel(self.proxy)
        self.tree.setSortingEnabled(True)
        self.tree.sortByColumn(0, Qt.SortOrder.AscendingOrder)
        self.tree.setColumnWidth(0, 208)
        self.tree.setColumnWidth(1, 75)
        self.tree.setColumnWidth(2, 90)
        self.grid = _Grid(self)
        self.grid.setItemDelegate(_FileIconDelegate(self.grid))
        self.grid._setup(self)
        self.grid.setModel(self.proxy)
        self.grid.setModelColumn(0)
        self.grid.setViewMode(QListView.ViewMode.IconMode)
        self.grid.setMovement(QListView.Movement.Static)
        self.grid.setWrapping(True)
        self.grid.setResizeMode(QListView.ResizeMode.Adjust)
        self.grid.setLayoutMode(QListView.LayoutMode.Batched)
        self.grid.setBatchSize(100)
        self.grid.setUniformItemSizes(True)
        self.grid.setIconSize(QSize(38, 38))
        self.grid.setGridSize(QSize(106, 78))
        self.grid.setWordWrap(True)
        self.views.addWidget(self.tree)
        self.views.addWidget(self.grid)
        root.addWidget(self.views, 1)
        self.selection = QItemSelectionModel(self.proxy, self)
        self.tree.setSelectionModel(self.selection)
        self.grid.setSelectionModel(self.selection)
        self.selection.selectionChanged.connect(self.selection_changed)

        self.note = QLabel(self)
        self.note.setTextFormat(Qt.TextFormat.PlainText)
        self.note.hide()
        root.addWidget(self.note)
        self._show_path(path, emit=False)

    def eventFilter(self, watched, event):  # noqa: N802
        if event.type() == QEvent.Type.FocusIn and watched in (self.address, self.pattern):
            self.pane.focused.emit(self.pane)
        return super().eventFilter(watched, event)

    def show_list(self):
        self.mode.setChecked(False)
        self.change_view()

    def change_view(self):
        grid = self.mode.isChecked()
        self.views.setCurrentIndex(int(grid))
        self.list_mode.setChecked(not grid)
        self.views.currentWidget().setFocus()
        self.selection_changed()

    def update_filter(self):
        self.proxy.configure(_key(str(self.current_path)), self.pattern.text().strip().casefold(),
                             self.kind.currentData(), self.group.isChecked())

    def set_category_rules(self, rules):
        self.proxy.rules = rules
        current = self.kind.currentData()
        labels = dict.fromkeys((*FILE_CATEGORIES, *(x for x in rules.values() if isinstance(x, str) and x)))
        self.kind.blockSignals(True)
        self.kind.clear()
        for label, value in (("全部分类", 0), ("文件夹", 1), ("文件", 2)):
            self.kind.addItem(label, value)
        for label in labels:
            self.kind.addItem(f"分类：{label}" if label in {"全部分类", "文件夹", "文件"} else label, label)
        self.kind.setCurrentIndex(max(0, self.kind.findData(current)))
        self.kind.blockSignals(False)
        self.proxy.invalidate()

    def selection_changed(self, *_args):
        if self.pane.current_tab() is self:
            self.pane.selectionChanged.emit(self.pane.selected())

    def _index_for(self, path):
        return self.pane._model.index(str(path))

    def _show_path(self, path: Path, *, emit=True):
        source = self._index_for(path)
        if not source.isValid() or not self.pane._model.isDir(source):
            self.note.setText(f"无法打开文件夹：{path}")
            self.note.show()
            return False
        self.current_path = path
        self.pending_reveal = None
        self.note.hide()
        self.views.setEnabled(True)
        self.address.setText(str(path))
        self.folder_title.setText(path.name or str(path))
        self.folder_title.setToolTip(str(path))
        self.selection.clear()
        self.update_filter()
        view_root = self.proxy.mapFromSource(source)
        self.tree.setRootIndex(view_root)
        self.grid.setRootIndex(view_root)
        self._breadcrumbs(path)
        if emit:
            self.pane._tab_changed()
        return True

    def show_revealed_file(self):
        path = self.pending_reveal
        if path is None:
            return
        view = self.views.currentWidget()
        index = self.proxy.mapFromSource(self._index_for(path))
        if not index.isValid() or index.parent() != view.rootIndex():
            return
        self.pending_reveal = None
        flags = QItemSelectionModel.SelectionFlag
        self.selection.setCurrentIndex(index, flags.ClearAndSelect | flags.Rows)
        view.scrollTo(index)

    def goto(self, path, *, record=True):
        if _key(str(path)) == _key(str(self.current_path)):
            return self._show_path(path)
        if not self._show_path(path, emit=False):
            return False
        if record:
            del self.history[self.position + 1:]
            self.history.append(path)
            if len(self.history) > 80:
                del self.history[0]
            self.position = len(self.history) - 1
        self.pane._tab_changed()
        return True

    def from_address(self):
        value = self.address.text()
        if value:
            self.goto(_normalized(value))

    def up(self):
        if self.current_path.parent != self.current_path:
            self.goto(self.current_path.parent)

    def history_step(self, direction: int):
        if direction not in (-1, 1):
            return
        pending = self.position + direction
        # An offline or renamed folder must not block the rest of the history.
        # Keep the entry so a reconnected volume can still be reached later.
        while 0 <= pending < len(self.history):
            if self._show_path(self.history[pending], emit=False):
                self.position = pending
                self.pane._tab_changed()
                return
            pending += direction

    def update_buttons(self):
        self.back_button.setEnabled(self.position > 0)
        self.forward_button.setEnabled(self.position < len(self.history) - 1)
        self.up_button.setEnabled(self.current_path.parent != self.current_path)

    def _breadcrumbs(self, path: Path):
        while self.crumbs.count():
            item = self.crumbs.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.hide()
                widget.deleteLater()
        pieces = [*reversed(path.parents), path]
        for ancestor in pieces:
            if self.crumbs.count():
                divider = QLabel("›", self.crumb_widget)
                divider.setProperty("glassSupporting", True)
                self.crumbs.addWidget(divider)
            button = _tool(ancestor.name or str(ancestor), str(ancestor),
                           lambda _checked=False, p=ancestor: self.goto(p), self.crumb_widget)
            button.setObjectName("glassCrumb")
            button.setAutoRaise(True)
            self.crumbs.addWidget(button)
        self.crumbs.addStretch(1)
        def scroll_right():
            bar = self.crumb_scroll.horizontalScrollBar()
            bar.setValue(bar.maximum())
        QTimer.singleShot(0, self, scroll_right)

    def show_drives(self):
        menu = QMenu(self)
        for entry in QDir.drives():
            path = _normalized(entry.absoluteFilePath())
            action = menu.addAction(str(path))
            action.triggered.connect(lambda _checked=False, p=path: self.goto(p))
        menu.exec(self.drives_button.mapToGlobal(self.drives_button.rect().bottomLeft()))

    def activate_index(self, index):
        if not index.isValid():
            return
        source = self.proxy.mapToSource(index)
        model = self.pane._model
        if not source.isValid():
            return
        path = model.filePath(source)
        self.pane.focused.emit(self.pane)
        if model.isDir(source):
            self.goto(_normalized(path))
        else:
            self.pane.activatedFile.emit(str(Path(path)))

    def context_menu(self, view, point):
        at = view.indexAt(point)
        if at.isValid() and not self.selection.isSelected(at):
            flags = QItemSelectionModel.SelectionFlag
            self.selection.setCurrentIndex(at, flags.ClearAndSelect | flags.Rows)
        elif not at.isValid():
            self.selection.clear()
        count = len(self.pane.selected())
        menu = QMenu(view)
        for label, action, enabled in [
            ("打开", "open", count == 1), ("复制", "copy", count > 0), ("剪切", "cut", count > 0),
            ("粘贴到当前文件夹", "paste", True), ("重命名…", "rename", count == 1),
            ("批量重命名…", "batch_rename", count > 0), ("移至回收站…", "trash", count > 0),
            ("复制路径", "copy_path", count > 0), ("在系统资源管理器中定位", "reveal", count == 1),
            ("属性", "properties", count == 1), ("新建文件…", "new_file", True),
            ("新建文件夹…", "new_folder", True), ("收藏当前文件夹", "favorite", True),
        ]:
            item = menu.addAction(label)
            item.setEnabled(enabled)
            item.triggered.connect(lambda _checked=False, key=action: self.pane.actionRequested.emit(key))
        menu.exec(view.viewport().mapToGlobal(point))


class BrowserPane(QWidget):
    """Reusable independent tab set for each of the two file manager columns."""

    locationChanged = Signal(str)
    selectionChanged = Signal(object)
    activatedFile = Signal(str)
    actionRequested = Signal(str)
    dropped = Signal(object, str)
    focused = Signal(object)

    def __init__(self, start=None, parent=None, *, category_rules=None):
        if isinstance(start, QWidget) and parent is None:
            parent, start = start, None
        super().__init__(parent)
        self.category_rules = dict(category_rules or {})
        self._model = self._new_model()
        self.tabs = QTabWidget(self)
        self.tabs.setDocumentMode(True)
        self.tabs.setMovable(True)
        self.tabs.setTabsClosable(True)
        self.tabs.tabBar().setExpanding(False)
        self.tabs.tabBar().setElideMode(Qt.TextElideMode.ElideMiddle)
        self.tabs.currentChanged.connect(self._tab_changed)
        self.tabs.tabCloseRequested.connect(self.close_tab)
        self.tabs.tabBar().installEventFilter(self)
        plus = _tool("+", "新标签页", lambda: self.new_tab(), self.tabs)
        self.tabs.setCornerWidget(plus, Qt.Corner.TopRightCorner)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.tabs)
        self.new_tab(start)

    def _new_model(self):
        model = QFileSystemModel(self)
        model.setReadOnly(True)
        model.setResolveSymlinks(False)
        model.setFilter(QDir.Filter.AllEntries | QDir.Filter.NoDotAndDotDot | QDir.Filter.AllDirs)
        model.setOption(QFileSystemModel.Option.DontUseCustomDirectoryIcons, True)
        model.setRootPath("")
        model.directoryLoaded.connect(self._directory_loaded)
        return model

    def _directory_loaded(self, path):
        for i in range(self.tabs.count()):
            tab = self.tabs.widget(i)
            if tab.pending_reveal is not None and _key(path) == _key(str(tab.current_path)):
                tab.show_revealed_file()

    def eventFilter(self, watched, event):  # noqa: N802
        if watched is self.tabs.tabBar() and event.type() in (QEvent.Type.FocusIn, QEvent.Type.MouseButtonPress):
            self.focused.emit(self)
        return super().eventFilter(watched, event)

    def current_tab(self):
        return self.tabs.currentWidget()

    def location(self) -> Path:
        tab = self.current_tab()
        return Path.home() if tab is None else tab.current_path

    def selected(self) -> list[Path]:
        tab = self.current_tab()
        if tab is None:
            return []
        selected = []
        root = tab.views.currentWidget().rootIndex()
        for proxy_index in tab.selection.selectedRows(0):
            if proxy_index.parent() != root:
                continue
            source = tab.proxy.mapToSource(proxy_index)
            if source.isValid():
                value = self._model.filePath(source)
                if value:
                    selected.append(Path(value))
        return selected

    def navigate(self, path) -> bool:
        tab = self.current_tab()
        if tab is None:
            return False
        return tab.goto(_normalized(path))

    def set_category_rules(self, rules):
        self.category_rules = dict(rules)
        for i in range(self.tabs.count()):
            tab = self.tabs.widget(i)
            tab.set_category_rules(self.category_rules)
            tab.update_filter()

    def reveal_file(self, path, category):
        path = _normalized(path)
        if not self.navigate(path.parent):
            return False
        tab = self.current_tab()
        tab.pattern.clear()
        tab.kind.setCurrentIndex(max(0, tab.kind.findData(category)))
        tab.pending_reveal = path
        tab.show_revealed_file()
        return True

    def new_tab(self, path=None):
        start = self.location() if path is None else _normalized(path)
        shown = start
        source = self._model.index(str(start))
        if not source.isValid() or not self._model.isDir(source):
            shown = Path.home()
        tab = _Tab(self, shown)
        index = self.tabs.addTab(tab, shown.name or str(shown))
        self.tabs.setCurrentIndex(index)
        if shown != start:
            tab.note.setText(f"无法打开文件夹：{start}")
            tab.note.show()
        self._tab_changed()
        return tab

    def close_tab(self, index: int | None = None):
        if index is None:
            index = self.tabs.currentIndex()
        if self.tabs.count() <= 1:
            return
        tab = self.tabs.widget(index)
        if tab is not None:
            self.tabs.removeTab(index)
            tab.deleteLater()

    def refresh(self):
        old = self._model
        self._model = self._new_model()
        for index in range(self.tabs.count()):
            tab = self.tabs.widget(index)
            tab.proxy.setSourceModel(self._model)
            if not tab._show_path(tab.current_path, emit=False):
                tab.tree.setRootIndex(QModelIndex())
                tab.grid.setRootIndex(QModelIndex())
                tab.views.setEnabled(False)
        old.deleteLater()
        self._tab_changed()

    def focus_address(self):
        tab = self.current_tab()
        if tab is not None:
            tab.address.setFocus()
            tab.address.selectAll()

    def go_back(self):
        self.current_tab().history_step(-1)

    def go_forward(self):
        self.current_tab().history_step(1)

    def go_up(self):
        self.current_tab().up()

    def _tab_changed(self, *_args):
        tab = self.current_tab()
        if tab is None:
            return
        path = tab.current_path
        index = self.tabs.currentIndex()
        self.tabs.setTabText(index, path.name or str(path))
        self.tabs.setTabToolTip(index, str(path))
        tab.update_buttons()
        self.locationChanged.emit(str(path))
        self.selectionChanged.emit(self.selected())
