"""澄蓝 presentation for the Qt Widgets interface."""

from functools import lru_cache
from pathlib import Path
from string import Template

from PySide6.QtCore import QByteArray, QSize, Qt
from PySide6.QtGui import QColor, QFontDatabase, QIcon, QPainter, QPalette, QPixmap
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (
    QApplication, QButtonGroup, QHBoxLayout, QLabel, QPushButton, QSizePolicy, QToolTip,
    QToolButton, QVBoxLayout, QWidget,
)


_SYMBOLS = {
    "layers": '<path d="m12 3 9 5-9 5-9-5 9-5ZM3 12l9 5 9-5M3 16l9 5 9-5"/>',
    "folder": '<path d="M3 7a2 2 0 0 1 2-2h5l2 2h7a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2Z"/>',
    "search": '<circle cx="10.5" cy="10.5" r="5.5"/><path d="m15 15 5 5"/>',
    "drive": '<rect x="3" y="5" width="18" height="14" rx="3"/><path d="M3 14h18m-13 2.5h.01m3 0h.01"/>',
    "photo": '<rect x="3" y="4" width="18" height="16" rx="3"/><circle cx="9" cy="9" r="1.5"/><path d="m4 17 5-4 3 2 4-5 4 4"/>',
    "people": '<circle cx="9" cy="8" r="3"/><path d="M3 20v-2a6 6 0 0 1 12 0v2m1-15a3 3 0 0 1 0 6m2 3a5 5 0 0 1 3 4v2"/>',
    "spark": '<path d="m10 3 1.8 5.2L17 10l-5.2 1.8L10 17l-1.8-5.2L3 10l5.2-1.8L10 3Zm8 11 1 3 3 1-3 1-1 3-1-3-3-1 3-1 1-3Z"/>',
    "tasks": '<path d="m3 7 2 2 4-4m-6 11 2 2 4-4m4-7h8m-8 9h8"/>',
    "dual": '<rect x="3" y="5" width="18" height="14" rx="3"/><path d="M12 5v14"/>',
    "preview": '<rect x="3" y="5" width="18" height="14" rx="3"/><path d="M15 5v14m3-10v2"/>',
    "list": '<path d="M8 6h12M8 12h12M8 18h12M4 6h.01M4 12h.01M4 18h.01"/>',
    "grid": '<rect x="4" y="4" width="6" height="6" rx="1.4"/><rect x="14" y="4" width="6" height="6" rx="1.4"/><rect x="4" y="14" width="6" height="6" rx="1.4"/><rect x="14" y="14" width="6" height="6" rx="1.4"/>',
    "back": '<path d="m14 5-7 7 7 7"/>',
    "forward": '<path d="m10 5 7 7-7 7"/>',
    "up": '<path d="M12 20V5m-6 6 6-6 6 6"/>',
    "download": '<path d="M12 4v11m-4-4 4 4 4-4M4 16v3a1 1 0 0 0 1 1h14a1 1 0 0 0 1-1v-3"/>',
}

_PAGE_SYMBOLS = {
    "文件": "folder", "索引搜索": "search", "空间与重复": "drive",
    "照片检索": "photo", "后台分类": "layers", "人物相册": "people",
    "离线助手": "spark", "任务与日志": "tasks",
}

_FILE_MARKS = {
    "文档": ("#497ac1", '<path d="M10 14h9m-9 4h11m-11 4h7"/>'),
    "pdf": ("#bb4c68", '<path d="M10 23c5-3 8-10 6-10-2 0 0 6 3 7 3 1 3-1 1-1-6 0-12 4-10 4Z"/>'),
    "sheet": ("#318264", '<rect x="10" y="13" width="12" height="10" rx="1.5"/><path d="M10 16.5h12m-12 3h12m-8-6.5v10"/>'),
    "图片": ("#7869be", '<rect x="9.5" y="13" width="13" height="10.5" rx="2"/><path d="m10 21 4-4 2.5 2.5 2-2 3.5 3.5m-3.5-5.5h.01"/>'),
    "视频": ("#7869be", '<rect x="9.5" y="13" width="13" height="10.5" rx="2"/><path d="M14.5 16v5l4-2.5Z" fill="currentColor" stroke="none"/>'),
    "音频": ("#be597d", '<path d="M13 21v-7l7-1.5V20"/><ellipse cx="11.5" cy="21.5" rx="1.6" ry="1.15"/><ellipse cx="18.5" cy="20.5" rx="1.6" ry="1.15"/>'),
    "压缩包": ("#a56a37", '<path d="M15 13h3m-3 2.5h3m-3 2.5h3m-1 0v3"/><rect x="14.5" y="21" width="3.5" height="3" rx="1"/>'),
    "代码": ("#417b8d", '<path d="m13 15-3 3 3 3m6-6 3 3-3 3m-2-7-2 8"/>'),
    "程序": ("#627aad", '<rect x="9.5" y="13" width="13" height="10.5" rx="2"/><path d="M10 16.5h12m-10-1.7h.01"/>'),
}


def install_glass_font(app):
    path = Path(__file__).with_name("assets") / "fonts" / "LXGWWenKaiGBScreen.ttf"
    font_id = QFontDatabase.addApplicationFont(str(path))
    families = QFontDatabase.applicationFontFamilies(font_id) if font_id >= 0 else []
    if families:
        font = app.font()
        font.setFamilies(list(dict.fromkeys([*families, *font.families()])))
        app.setFont(font)
        app.setProperty("glassFontFamily", families[0])
        QToolTip.setFont(font)


def glass_font_family():
    app = QApplication.instance()
    return app.property("glassFontFamily") if app else None


def _render_icon(svg, sizes):
    renderer = QSvgRenderer(QByteArray(svg.encode("ascii")))
    icon = QIcon()
    for size in sizes:
        for scale in (1, 2):
            pixmap = QPixmap(size * scale, size * scale)
            pixmap.fill(Qt.GlobalColor.transparent)
            painter = QPainter(pixmap)
            renderer.render(painter)
            painter.end()
            pixmap.setDevicePixelRatio(scale)
            icon.addPixmap(pixmap)
    return icon


@lru_cache(maxsize=32)
def glass_icon(name, size=16, color="#527fbc"):
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
        f'stroke="{color}" stroke-width="1.75" stroke-linecap="round" '
        f'stroke-linejoin="round">{_SYMBOLS[name]}</svg>'
    )
    return _render_icon(svg, (size,))


@lru_cache(maxsize=32)
def glass_file_icon(kind, linked=False):
    if kind == "folder":
        drawing = '''
            <defs><linearGradient id="face" x1="0%" y1="0%" x2="0%" y2="100%">
                <stop stop-color="#a4d7ff"/><stop offset="1" stop-color="#4296e4"/>
            </linearGradient></defs>
            <path d="M3 9a3 3 0 0 1 3-3h6l3 3h11a3 3 0 0 1 3 3v11H3Z" fill="#4b99df"/>
            <rect x="2.7" y="11" width="26.6" height="15.6" rx="3" fill="url(#face)" stroke="#559de0"/>
            <path d="M6 12h20" stroke="#dcf0ff" stroke-linecap="round" opacity=".8"/>
        '''
    else:
        color, mark = _FILE_MARKS.get(kind, _FILE_MARKS["文档"])
        drawing = f'''
            <path d="M10 3.2h9l6 6v16.5a2.9 2.9 0 0 1-2.9 2.9H9.9A2.9 2.9 0 0 1 7 25.7V6.1A2.9 2.9 0 0 1 10 3.2Z"
                fill="#f4f8ff" stroke="#9ab1ce" stroke-width="1.15"/>
            <path d="M19 3.5v4.2a1.6 1.6 0 0 0 1.6 1.6h4.2" fill="#d5e3f7" stroke="#9ab1ce"/>
            <g color="{color}" stroke="{color}" stroke-width="1.55" stroke-linecap="round"
                stroke-linejoin="round" fill="none">{mark}</g>
        '''
    badge = '''
        <circle cx="7" cy="24.5" r="4.8" fill="#f8fbff" stroke="#9ab1ce"/>
        <path d="m5 26.5 4-4m-3 0h3v3" fill="none" stroke="#376cac" stroke-width="1.25"/>
    ''' if linked else ""
    svg = f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">{drawing}{badge}</svg>'
    return _render_icon(svg, (16, 21, 38))


def module_navigation(pages, parent):
    rail = QWidget(parent)
    rail.setAccessibleName("功能导航")
    layout = QVBoxLayout(rail)
    layout.setContentsMargins(0, 0, 0, 3)
    layout.setSpacing(2)
    caption = QLabel("功能", rail)
    caption.setObjectName("glassSectionCaption")
    layout.addWidget(caption)
    group = QButtonGroup(rail)
    for index in range(pages.count()):
        title = pages.tabText(index)
        button = QPushButton(glass_icon(_PAGE_SYMBOLS.get(title, "layers")), title, rail)
        button.setObjectName("glassModule")
        button.setCheckable(True)
        button.setAutoDefault(False)
        button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        button.setIconSize(QSize(16, 16))
        group.addButton(button, index)
        layout.addWidget(button)

    def highlight(index):
        button = group.button(index)
        if button is not None:
            button.setChecked(True)

    group.idClicked.connect(pages.setCurrentIndex)
    pages.currentChanged.connect(highlight)
    highlight(pages.currentIndex())
    return rail


def install_menu_chrome(menu_bar, title, actions):
    brand = QWidget(menu_bar)
    brand_row = QHBoxLayout(brand)
    brand_row.setContentsMargins(9, 1, 14, 1)
    brand_row.setSpacing(7)
    mark = QLabel(brand)
    mark.setObjectName("glassBrandMark")
    mark.setAlignment(Qt.AlignmentFlag.AlignCenter)
    mark.setFixedSize(26, 26)
    mark.setPixmap(glass_icon("layers", 15, "#ffffff").pixmap(QSize(15, 15)))
    brand_row.addWidget(mark)
    label = QLabel(title, brand)
    label.setObjectName("glassBrandTitle")
    brand_row.addWidget(label)
    menu_bar.setCornerWidget(brand, Qt.Corner.TopLeftCorner)

    controls = QWidget(menu_bar)
    row = QHBoxLayout(controls)
    row.setContentsMargins(5, 1, 7, 1)
    row.setSpacing(4)
    for action, symbol, name in actions:
        action.setIcon(glass_icon(symbol))
        button = QToolButton(controls)
        button.setObjectName("glassIconButton")
        button.setDefaultAction(action)
        button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        button.setAccessibleName(name)
        button.setToolTip(name)
        row.addWidget(button)
    menu_bar.setCornerWidget(controls, Qt.Corner.TopRightCorner)


_LIGHT = dict(
    window="#e5effd", text="#1b2b45", muted="#4e6581", disabled="#65778e",
    paper="#fbfdff", alternate="#f2f7ff", border="#c8d8ee", edge="#ffffff",
    accent="#245caa", focus="#5790d8", selection="#dbeaff", primary="#306dbe",
    primary_hover="#275da4", white="#ffffff", hover="#e4efff", pressed="#cddffa",
    control="#fcfeff", control_end="#edf4ff", disabled_fill="#eaf0f8",
    sky="#b8d4fc", lilac="#c1c4fb", haze="#eaf4ff", far="#bed7f3",
    bar="rgba(244, 249, 255, 190)", panel="rgba(248, 251, 255, 232)",
    rail_top="rgba(255, 255, 255, 218)", rail_bottom="rgba(235, 235, 255, 183)",
    inset="#eaf2fe", track="#c6d6eb", scroll_trough="#f8faff", scroll_thumb="#bfc6cf", scroll_hover="#aab4bf",
)

_DARK = dict(
    window="#19263a", text="#e7eefb", muted="#aebed5", disabled="#8798af",
    paper="#202d42", alternate="#233248", border="#415670", edge="#536682",
    accent="#c4dcff", focus="#82b2f5", selection="#304f79", primary="#77abf4",
    primary_hover="#93bdf9", white="#14263f", hover="#30425f", pressed="#375579",
    control="#2b3a55", control_end="#233249", disabled_fill="#283448",
    sky="#263e64", lilac="#373259", haze="#1c2b43", far="#1c304a",
    bar="rgba(30, 43, 65, 227)", panel="rgba(30, 43, 63, 236)",
    rail_top="rgba(49, 66, 99, 232)", rail_bottom="rgba(46, 43, 80, 220)",
    inset="#233550", track="#4a5e7b", scroll_trough="#303b50", scroll_thumb="#607087", scroll_hover="#7788a0",
)

_GLASS_STYLE = Template("""
QMainWindow#glassWindow {
    background: qlineargradient(x1:0, y1:1, x2:1, y2:0,
        stop:0 $lilac, stop:0.25 $sky, stop:0.67 $haze, stop:1 $far);
}
QMainWindow#glassWindow::separator { background: transparent; width: 8px; height: 8px; }
QMainWindow#glassWindow::separator:hover { background: $track; border-radius: 4px; }
QMenuBar {
    background: $bar; border-bottom: 1px solid $edge; padding: 5px 3px;
    spacing: 2px; color: $text;
}
QMenuBar::item { background: transparent; border-radius: 8px; padding: 5px 7px; }
QMenuBar::item:selected, QMenuBar::item:pressed { background: $selection; color: $accent; }
QMenu { background: $paper; border: 1px solid $border; padding: 4px; color: $text; }
QMenu::item { padding: 5px 22px; border-radius: 6px; }
QMenu::item:selected { background: $selection; color: $accent; }
QMenu::item:disabled { color: $disabled; }
QMenu::separator { height: 1px; background: $border; margin: 3px 7px; }
QLabel#glassBrandMark {
    background: qlineargradient(x1:0, y1:0, x2:1, y2:1,
        stop:0 #8cc8fb, stop:0.69 #3978ca, stop:1 #3f5eb4);
    border: 1px solid rgba(255, 255, 255, 171); border-radius: 8px;
}
QLabel#glassBrandTitle { font-weight: 600; }
QDockWidget { color: $text; }
QDockWidget::title {
    background: $bar; border-top: 1px solid $edge; border-top-left-radius: 12px;
    border-top-right-radius: 12px; padding: 6px 9px; text-align: left; font-weight: 600;
}
QDockWidget::close-button, QDockWidget::float-button {
    background: transparent; border: 1px solid transparent; border-radius: 5px;
}
QDockWidget::close-button:hover, QDockWidget::float-button:hover {
    background: $hover; border-color: $border;
}
QFrame#glassWorkspace, QWidget#glassPreview, QWidget#glassSidebar {
    background: $panel; border: 1px solid $edge; border-radius: 16px;
}
QWidget#glassSidebar {
    background: qlineargradient(x1:0, y1:0, x2:1, y2:1,
        stop:0 $rail_top, stop:1 $rail_bottom);
}
QLabel#glassSectionCaption { color: $muted; font-weight: 600; padding: 1px 6px 4px; }
QLabel#glassFolderTitle { color: $text; font-size: 21px; font-weight: 600; padding: 1px 2px 3px; }
QLabel[glassSupporting="true"] { color: $muted; }
QLabel#glassPreviewMessage {
    color: $muted; background: $inset; border: 1px solid $border;
    border-radius: 13px; padding: 11px;
}
QTabWidget::pane { border: 0; }
QTabBar::tab {
    background: $control_end; color: $muted; border: 1px solid transparent;
    border-radius: 8px; min-height: 21px; padding: 3px 8px; margin: 0 2px 3px 0;
}
QTabBar::tab:hover { background: $hover; color: $text; }
QTabBar::tab:selected { background: $selection; color: $accent; border-color: $border; }
QTabBar::tab:disabled { color: $disabled; }
QTabBar::tab:focus { border-color: $focus; }
QPushButton, QToolButton {
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 $control, stop:1 $control_end);
    color: $text; border: 1px solid $border; border-radius: 9px;
    min-height: 20px; padding: 3px 8px;
}
QPushButton:hover, QToolButton:hover { background: $hover; border-color: $focus; }
QPushButton:checked, QToolButton:checked { background: $selection; color: $accent; }
QPushButton:pressed, QToolButton:pressed { background: $pressed; }
QPushButton:focus, QToolButton:focus { border-color: $focus; }
QPushButton:disabled, QToolButton:disabled { background: $disabled_fill; color: $disabled; }
QPushButton[glassPrimary="true"] { background: $primary; color: $white; border-color: $primary; font-weight: 600; }
QPushButton[glassPrimary="true"]:hover, QPushButton[glassPrimary="true"]:pressed { background: $primary_hover; }
QPushButton[glassPrimary="true"]:focus { border-color: $focus; }
QPushButton[glassPrimary="true"]:disabled { background: $disabled_fill; color: $disabled; border-color: $border; }
QPushButton#glassModule {
    background: transparent; color: $text; border-color: transparent;
    padding: 3px 7px; min-height: 21px; text-align: left;
}
QPushButton#glassModule:hover { background: $hover; }
QPushButton#glassModule:checked { background: $selection; color: $accent; border-color: $edge; font-weight: 600; }
QPushButton#glassModule:focus { border-color: $focus; }
QToolButton#glassIconButton { padding: 3px; min-width: 22px; border-radius: 12px; }
QToolButton#glassCrumb { background: transparent; color: $muted; border-color: transparent; padding: 2px 4px; }
QToolButton#glassCrumb:hover { background: $hover; color: $accent; }
QToolButton#glassCrumb:focus { border-color: $focus; }
QLineEdit, QComboBox, QAbstractSpinBox {
    background: $control; color: $text; border: 1px solid $border;
    border-radius: 8px; min-height: 20px; padding: 3px 6px;
}
QLineEdit#glassFilter, QLineEdit#glassAddress { padding-left: 8px; border-radius: 12px; }
QLineEdit:focus, QComboBox:focus, QAbstractSpinBox:focus { border-color: $focus; }
QLineEdit:disabled, QComboBox:disabled, QAbstractSpinBox:disabled {
    color: $disabled; background: $disabled_fill;
}
QComboBox { padding-right: 20px; }
QComboBox::drop-down { width: 17px; border: 0; }
QAbstractItemView { qproperty-verticalScrollMode: ScrollPerPixel; }
QTreeView, QTableView, QListView, QPlainTextEdit, QTextBrowser {
    background: $paper; alternate-background-color: $alternate;
    border: 1px solid $border; border-radius: 10px; color: $text;
    selection-background-color: $selection; selection-color: $text;
}
QTreeView, QListView { show-decoration-selected: 1; }
QTableView { gridline-color: $border; }
QTreeView:focus, QTableView:focus, QListView:focus, QPlainTextEdit:focus, QTextBrowser:focus { border-color: $focus; }
QAbstractItemView::item:hover { background: $hover; }
QAbstractItemView::item:selected { background: $selection; color: $text; }
QTreeView#glassFiles::item { min-height: 25px; padding: 3px; }
QListWidget#glassLocations { background: transparent; border-color: transparent; }
QListWidget#glassLocations:focus { border-color: $focus; }
QListWidget#glassLocations::item { padding: 4px 5px; border-radius: 6px; }
QListWidget#glassLocations::item:disabled { color: $muted; padding-top: 8px; }
QScrollBar:vertical {
    background: $scroll_trough; width: 10px; border: 0; border-radius: 5px; margin: 0;
}
QScrollBar::handle:vertical {
    background: $scroll_thumb; border: 1px solid $scroll_trough; border-radius: 5px; min-height: 27px;
}
QScrollBar::handle:vertical:hover,
QScrollBar::handle:vertical:pressed { background: $scroll_hover; }
QScrollBar::add-line:vertical,
QScrollBar::sub-line:vertical { height: 0; border: 0; background: transparent; }
QScrollBar::add-page:vertical,
QScrollBar::sub-page:vertical { background: transparent; }
QHeaderView { background: $alternate; }
QHeaderView::section {
    background: $alternate; color: $muted; border: 0;
    border-bottom: 1px solid $border; padding: 5px 7px; font-weight: 600;
}
QTableCornerButton::section { background: $alternate; border: 0; }
QScrollArea#glassBreadcrumbs { border: 0; background: transparent; }
QWidget#glassCrumbContent { background: transparent; }
QSplitter#glassFilePanes::handle { background: transparent; }
QSplitter#glassFilePanes::handle:hover { background: $track; border-radius: 3px; }
QFrame#glassInset {
    background: $inset; border: 1px solid $border; border-radius: 10px;
}
QProgressBar {
    background: $inset; color: $text; border: 1px solid $border;
    border-radius: 6px; min-height: 12px; text-align: center;
}
QProgressBar::chunk { background: $track; border-radius: 5px; }
QStatusBar { background: $bar; border-top: 1px solid $edge; color: $muted; padding: 0 6px; }
QStatusBar::item { border: 0; }
QToolTip { background: $paper; border: 1px solid $border; color: $text; padding: 3px; }
""")


def apply_glass_theme(dark):
    app = QApplication.instance()
    app.setStyle("Fusion")
    colors = _DARK if dark else _LIGHT
    palette = app.style().standardPalette()
    for role, key in {
        "Window": "window", "WindowText": "text", "Base": "paper", "AlternateBase": "alternate",
        "Text": "text", "Button": "control", "ButtonText": "text", "Mid": "border",
        "Highlight": "selection", "HighlightedText": "text", "PlaceholderText": "muted",
        "ToolTipBase": "paper", "ToolTipText": "text", "Link": "accent",
    }.items():
        palette.setColor(getattr(QPalette.ColorRole, role), QColor(colors[key]))
    for role in (QPalette.ColorRole.WindowText, QPalette.ColorRole.Text, QPalette.ColorRole.ButtonText):
        palette.setColor(QPalette.ColorGroup.Disabled, role, QColor(colors["disabled"]))
    app.setPalette(palette)
    family = glass_font_family()
    # An existing popup or a platform font assigned to a specific widget
    # class can otherwise keep the system family after changing the theme.
    family_style = f'QWidget {{ font-family: "{family}"; }}\n' if family else ""
    app.setStyleSheet(family_style + _GLASS_STYLE.substitute(colors))
    if family:
        QToolTip.setFont(app.font())
