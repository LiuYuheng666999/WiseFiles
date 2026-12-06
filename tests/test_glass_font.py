"""The installed GUI font should reach actual Qt widgets and rich-text runs."""
from PySide6.QtGui import QFontInfo, QRawFont
from PySide6.QtWidgets import QApplication, QLabel, QMenu, QToolTip

from wise.glass_ui import apply_glass_theme, install_glass_font
from wise.preview import Preview, _markdown


def test_wenkai_in_qt_chrome_for_both_themes():
    app = QApplication.instance() or QApplication([])
    original_font, original_tip, original_css = app.font(), QToolTip.font(), app.styleSheet()
    original_family, original_palette = app.property("glassFontFamily"), app.palette()
    menu = QMenu("菜单")
    menu.setFont(original_font)
    label = QLabel("文件快速检索")
    try:
        install_glass_font(app)
        for dark in (False, True):
            apply_glass_theme(dark)
            menu.ensurePolished()
            label.ensurePolished()
            for font in (app.font(), menu.font(), label.font(), QToolTip.font()):
                actual = QRawFont.fromFont(font)
                assert "WenKai" in QFontInfo(font).family()
                assert all(actual.glyphIndexesForString("文件快速检索"))
    finally:
        app.setProperty("glassFontFamily", original_family)
        app.setStyleSheet(original_css)
        app.setPalette(original_palette)
        app.setFont(original_font)
        QToolTip.setFont(original_tip)


def test_markdown_inline_code_inherits_wenkai(tmp_path):
    app = QApplication.instance() or QApplication([])
    original_font, original_tip, original_family = app.font(), QToolTip.font(), app.property("glassFontFamily")
    panel = None
    try:
        install_glass_font(app)
        panel = Preview()
        source = tmp_path / "preview.md"
        source.write_text("预览正文与`文件名`", encoding="utf-8")
        panel._ready(panel.sequence, ("html", _markdown(source.read_text(encoding="utf-8")), "Markdown"))
        document = panel.rich.document()
        it = document.begin().begin()
        fragments = []
        while not it.atEnd():
            fragments.append(it.fragment())
            it += 1
        snippet = next(part for part in fragments if part.text() == "文件名")
        assert "WenKai" in QFontInfo(snippet.charFormat().font()).family()
        assert "<code>" in _markdown(source.read_text(encoding="utf-8"))
    finally:
        if panel:
            panel.close()
        app.setFont(original_font)
        QToolTip.setFont(original_tip)
        app.setProperty("glassFontFamily", original_family)
