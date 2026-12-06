"""Local, bounded, read-only preview dock. Nothing is executed to generate previews."""
from __future__ import annotations

import csv
import html
import io
import json
import os
import re
import stat
import xml.etree.ElementTree as ET
from pathlib import Path

from PySide6.QtCore import QBuffer, QFile, QIODevice, QObject, QRunnable, QSize, Qt, QThreadPool, QTimer, QUrl, Signal
from PySide6.QtGui import (
    QColor, QImageReader, QPixmap, QShortcut, QSyntaxHighlighter,
    QTextCharFormat, QTransform, QKeySequence,
)
from PySide6.QtWidgets import (
    QDialog, QHBoxLayout, QLabel, QPlainTextEdit, QPushButton, QScrollArea,
    QSlider, QStackedWidget, QTextBrowser, QVBoxLayout, QWidget,
)

from .glass_ui import glass_font_family
from .batch import _bounded_zip, file_metadata

MAX_TEXT = 256 * 1024
MAX_XML = 1024 * 1024
MAX_PDF = 64 * 1024 * 1024
MAX_IMAGE = 32 * 1024 * 1024
MAX_PIXELS = 30_000_000
IMAGE = {
    ".jpg": b"jpeg", ".jpeg": b"jpeg", ".png": b"png", ".bmp": b"bmp",
    ".tif": b"tiff", ".tiff": b"tiff", ".webp": b"webp", ".gif": b"gif", ".ico": b"ico",
}
TEXT = set("""
.txt .log .ini .cfg .conf .md .markdown .json .jsonl .xml .csv .tsv .yaml .yml
.toml .py .pyw .js .ts .jsx .tsx .html .htm .css .scss .c .cpp .h .hpp .cs
.java .kt .rs .go .rb .php .sql .sh .ps1 .bat .cmd .lua .r .less .svg .srt
.sub .vtt .tex .gitignore .editorconfig .cmake .properties .vue .rst
""".split())
MEDIA = {".mp4", ".m4v", ".mov", ".mkv", ".avi", ".webm", ".wmv",
         ".mp3", ".wav", ".flac", ".m4a", ".aac", ".ogg", ".opus", ".wma"}


def _decode(raw):
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="replace")
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("gb18030", errors="replace")


def _member(zf, name, maximum=MAX_XML):
    info = zf.getinfo(name)
    if info.file_size > maximum or info.flag_bits & 1:
        raise ValueError("Office 文档条目过大或加密")
    with zf.open(info) as fp:
        data = fp.read(maximum + 1)
    if len(data) > maximum:
        raise ValueError("Office 文档条目过大")
    # No relationship traversal, file URLs, DTDs or general entities.
    text = data.decode("utf-8-sig")
    if "\x00" in text or re.search(r"<!\s*(?:DOCTYPE|ENTITY)", text, re.I):
        raise ValueError("不读取包含 DTD、实体或非 UTF-8 XML 的 Office 文件")
    return ET.fromstring(text)


def _office(path):
    if path.stat().st_size > MAX_PDF:
        raise ValueError("Office 文档超过预览上限")
    with _bounded_zip(path) as zf:
        if path.suffix.lower() == ".docx":
            doc = _member(zf, "word/document.xml")
            ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
            lines = ["".join(t.text or "" for t in p.iter(f"{{{ns}}}t"))
                     for p in doc.iter(f"{{{ns}}}p")]
            return "Word｜正文文字（不显示版式或嵌入对象）\n\n" + "\n".join(lines[:300])
        ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
        book = _member(zf, "xl/workbook.xml")
        names = [s.attrib.get("name", "")[:200] for s in book.iter(f"{{{ns}}}sheet")]
        heading = "Excel｜工作表：" + "、".join(names[:50]) + "\n\n"
        if "xl/worksheets/sheet1.xml" not in zf.namelist():
            return heading + "此工作簿没有可读取的 sheet1.xml。"
        sheet = _member(zf, "xl/worksheets/sheet1.xml")
        shared = []
        if "xl/sharedStrings.xml" in zf.namelist():
            doc = _member(zf, "xl/sharedStrings.xml")
            shared = ["".join(t.text or "" for t in x.iter(f"{{{ns}}}t"))
                      for x in doc.iter(f"{{{ns}}}si")]
        lines = []
        for row in sheet.iter(f"{{{ns}}}row"):
            items = []
            for cell in list(row.iter(f"{{{ns}}}c"))[:24]:
                val = cell.findtext(f"{{{ns}}}v", default="")
                kind = cell.attrib.get("t")
                if kind == "s" and val.isdecimal() and len(val) < 8:
                    k = int(val)
                    val = shared[k] if k < len(shared) else ""
                elif kind == "inlineStr":
                    val = "".join(t.text or "" for t in cell.iter(f"{{{ns}}}t"))
                items.append(f"{cell.attrib.get('r', '')[:32]}: {val[:240]}")
            lines.append("   |   ".join(items))
            if len(lines) >= 60:
                break
        return heading + "数据部件 sheet1.xml（最多 60 行，公式仅显示缓存值）\n" + "\n".join(lines)


def _markdown(text):
    # Small explicitly rendered subset. No network/resources/links/raw HTML.
    lines = []
    for line in text.splitlines()[:2000]:
        line = html.escape(line[:2048])
        if re.match(r"^#{1,6} ", line):
            marks, title = line.split(" ", 1)
            n = len(marks)
            lines.append(f"<h{n}>{title}</h{n}>")
        elif line.startswith(("- ", "* ")):
            lines.append("<p>• " + line[2:] + "</p>")
        elif line:
            line = re.sub(r"\*\*([^*]+)\*\*", r"<b>\1</b>", line)
            line = re.sub(r"`([^`]+)`", r"<code>\1</code>", line)
            lines.append("<div>" + line + "</div>")
        else:
            lines.append("<br>")
    return "".join(lines)


def _text_content(path, ext):
    with path.open("rb") as fp:
        data = fp.read(MAX_TEXT + 1)
    clipped = len(data) > MAX_TEXT
    text = _decode(data[:MAX_TEXT])
    if "\x00" in text:
        raise ValueError("检测到二进制内容，不显示为文本")
    # Bound highlighter/rendering work for minified and very wide lines.
    text = "\n".join(line[:8192] for line in text.splitlines()[:4000])
    if ext == ".json" and not clipped:
        try:
            pretty = json.dumps(json.loads(text), ensure_ascii=False, indent=2)
            text = pretty if len(pretty) < MAX_TEXT * 2 else text
        except (ValueError, RecursionError):
            pass
    if ext in {".csv", ".tsv"}:
        rows = []
        try:
            for row in csv.reader(io.StringIO(text), delimiter="\t" if ext == ".tsv" else ","):
                rows.append("<tr>" + "".join(
                    "<td>" + html.escape(cell[:200]) + "</td>" for cell in row[:24]
                ) + "</tr>")
                if len(rows) >= 60:
                    break
        except csv.Error:
            return "text", text
        return "html", "<p>表格预览｜最多 60 行、24 列</p><table border='1' cellpadding='5'>" + "".join(rows) + "</table>"
    if ext in {".md", ".markdown"}:
        return "html", _markdown(text) + ("<p>已截断</p>" if clipped else "")
    return "text", text + ("\n\n…仅显示文件开头" if clipped else "")


def _image_content(path, ext, size):
    if size > MAX_IMAGE:
        raise ValueError("图片文件超过 32 MiB 预览上限")
    reader = QImageReader(str(path), IMAGE[ext])
    reader.setAutoDetectImageFormat(False)
    reader.setAutoTransform(True)
    dimensions = reader.size()
    w, h = dimensions.width(), dimensions.height()
    if w <= 0 or h <= 0 or w * h > MAX_PIXELS:
        raise ValueError("无法读取图片尺寸，或像素数超过安全上限")
    ratio = min(1.0, 3072 / max(w, h))
    if ratio < 1:
        reader.setScaledSize(QSize(max(1, int(w * ratio)), max(1, int(h * ratio))))
    image = reader.read()
    if image.isNull():
        raise ValueError(reader.errorString())
    note = [f"{w} × {h} 像素"]
    try:
        from PIL import Image
        with Image.open(path) as source:
            # Only non-GPS metadata; bounding printable text.
            tags = source.getexif()
            for key, title in [(271, "相机品牌"), (272, "型号"), (274, "方向"), (306, "日期")]:
                value = tags.get(key)
                if isinstance(value, (str, int)):
                    note.append(f"{title}：{str(value)[:120]}")
    except Exception:
        pass
    return image, "  ·  ".join(note)


def _inspect(path):
    # lstat failures and unsupported types are nonfatal preview messages.
    meta = file_metadata(path)
    st = path.lstat()
    ext = path.suffix.lower()
    detail = f"{meta['modified_utc'][:19].replace('T', ' ')} UTC"
    if stat.S_ISDIR(st.st_mode):
        return "message", "文件夹", detail
    if not stat.S_ISREG(st.st_mode):
        return "message", "不预览链接、设备或特殊文件。", detail
    detail = f"{st.st_size:,} 字节  ·  {detail}"
    if ext in IMAGE:
        image, more = _image_content(path, ext, st.st_size)
        return "image", image, detail + "\n" + more
    if ext in TEXT or path.name.lower() in {"readme", "license", "makefile", "dockerfile"}:
        kind, content = _text_content(path, ext)
        return kind, content, detail
    if ext == ".pdf":
        if st.st_size > MAX_PDF:
            raise ValueError("PDF 超过 64 MiB 预览上限")
        with path.open("rb") as stream:
            content = stream.read(MAX_PDF + 1)
        if len(content) > MAX_PDF:
            raise ValueError("PDF 超过 64 MiB 预览上限")
        return "pdf", content, detail
    if ext in MEDIA:
        return "media", str(path), detail
    if ext in {".docx", ".xlsx"}:
        return "text", _office(path), detail
    return "message", "这种格式不支持内嵌预览，可从文件列表手动打开受信任文件。", detail


class _Signals(QObject):
    ready = Signal(int, object)


class _Load(QRunnable):
    def __init__(self, sequence, path):
        super().__init__()
        self.sequence, self.path = sequence, path
        self.signals = _Signals()

    def run(self):
        try:
            data = _inspect(self.path)
        except Exception as exc:
            data = "message", f"无法预览：{exc}", ""
        self.signals.ready.emit(self.sequence, data)


class _Highlighter(QSyntaxHighlighter):
    def __init__(self, document):
        super().__init__(document)
        self.active = False
        self.rules = []
        for expression, color in [
            (r"\b(?:class|def|return|if|else|for|while|from|import|const|let|function|public|private|true|false|null|None|True|False|SELECT|FROM|WHERE)\b", "#a678ef"),
            (r"\b[0-9]+(?:\.[0-9]+)?\b", "#2f92bb"),
            (r'\"[^\"]{0,1024}\"|\'[^\']{0,1024}\'', "#39a777"),
            (r"(?:^\s*#|^\s*//).*", "#7a8b99"),
        ]:
            style = QTextCharFormat()
            style.setForeground(QColor(color))
            self.rules.append((re.compile(expression), style))

    def highlightBlock(self, text):
        if not self.active:
            return
        text = text[:4096]
        # Qt selects UTF-16 ranges. Compute offsets only on lines with a
        # supplementary character, instead of encoding every matched prefix.
        offsets = None
        if any(ord(char) > 0xffff for char in text):
            offsets = [0]
            for char in text:
                offsets.append(offsets[-1] + (2 if ord(char) > 0xffff else 1))
        for regexp, style in self.rules:
            for match in regexp.finditer(text):
                start, end = match.span()
                if offsets is not None:
                    start, end = offsets[start], offsets[end]
                self.setFormat(start, end - start, style)


def _label(value=""):
    label = QLabel(value)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    return label


def _button(text, callback):
    button = QPushButton(text)
    button.clicked.connect(callback)
    return button


class Preview(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.path = None
        self.sequence = 0
        # Keeping two slots prevents rapid selection from saturating the global pool.
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(2)
        self._delay = QTimer(self, singleShot=True, interval=135)
        self._delay.timeout.connect(self._load)
        self._original = QPixmap()
        self._angle, self._zoom = 0, 1.0
        self._pdf, self._player = None, None
        self._page_number = 0

        layout = QVBoxLayout(self)
        self.header = _label("文件预览")
        self.header.setStyleSheet("font-weight: 600; font-size: 15px;")
        self.detail = _label()
        layout.addWidget(self.header)
        layout.addWidget(self.detail)
        self.stack = QStackedWidget()
        layout.addWidget(self.stack, 1)
        self.message = _label("选择一个文件")
        self.stack.addWidget(self.message)
        self.text = QPlainTextEdit()
        self.text.setReadOnly(True)
        self.highlighter = _Highlighter(self.text.document())
        self.stack.addWidget(self.text)
        self.rich = QTextBrowser()
        self.rich.setOpenLinks(False)
        self.rich.setOpenExternalLinks(False)
        self.stack.addWidget(self.rich)

        self.image_page, self.image_layout = QWidget(), None
        self.image_layout = QVBoxLayout(self.image_page)
        commands = QHBoxLayout()
        for label, func in [
            ("缩小", lambda: self._scale(1/1.25)), ("放大", lambda: self._scale(1.25)),
            ("旋转", self._rotate), ("全屏", self._fullscreen),
        ]:
            commands.addWidget(_button(label, func))
        self.image_layout.addLayout(commands)
        image_scroll = QScrollArea()
        image_scroll.setWidgetResizable(True)
        self.image_display = QLabel(alignment=Qt.AlignmentFlag.AlignCenter)
        image_scroll.setWidget(self.image_display)
        self.image_layout.addWidget(image_scroll, 1)
        self.stack.addWidget(self.image_page)

        self.pdf_page = QWidget()
        pdf_layout = QVBoxLayout(self.pdf_page)
        nav = QHBoxLayout()
        self.pdf_info = _label()
        self.pdf_prev = _button("上一页", lambda: self._render_pdf(-1))
        self.pdf_next = _button("下一页", lambda: self._render_pdf(1))
        nav.addWidget(self.pdf_prev)
        nav.addWidget(self.pdf_info, 1)
        nav.addWidget(self.pdf_next)
        pdf_layout.addLayout(nav)
        self.pdf_picture = QLabel(alignment=Qt.AlignmentFlag.AlignCenter)
        scroll = QScrollArea(widgetResizable=True)
        scroll.setWidget(self.pdf_picture)
        pdf_layout.addWidget(scroll, 1)
        self.stack.addWidget(self.pdf_page)

        self.media_page = QWidget()
        self.media_layout = QVBoxLayout(self.media_page)
        self.media_info = _label()
        self.media_layout.addWidget(self.media_info)
        self.play = _button("加载本地媒体", self._play_media)
        self.media_layout.addWidget(self.play)
        self.stack.addWidget(self.media_page)

    def set_path(self, path):
        self.sequence += 1
        self._stop_previous()
        self.path = Path(path).absolute() if path is not None else None
        self.header.setText(self.path.name or str(self.path) if self.path else "文件预览")
        self.detail.clear()
        self._message("读取预览…" if self.path else "选择一个文件")
        self._delay.stop()
        if self.path:
            self._delay.start()

    def _stop_previous(self):
        self._pool.clear()
        if self._pdf is not None:
            self._pdf.close()
            self._pdf.deleteLater()
            self._pdf = None
        if self._player is not None:
            self._player.stop()
            self._player.setSource(QUrl())
            self._media_file.close()
            self._media_file.deleteLater()
            self._player.setVideoOutput(None)
            self._player.deleteLater()
            self._player = None
            for widget in (self._video, self._position):
                self.media_layout.removeWidget(widget)
                widget.deleteLater()
            self._audio.deleteLater()
        self._original = QPixmap()
        self.image_display.clear()
        self.pdf_picture.clear()

    def _load(self):
        if not self.path:
            return
        work = _Load(self.sequence, self.path)
        work.signals.ready.connect(self._ready)
        self._pool.start(work)

    def _message(self, message):
        self.message.setText(message)
        self.stack.setCurrentWidget(self.message)

    def _ready(self, sequence, payload):
        if sequence != self.sequence:
            return
        kind, value, detail = payload
        self.detail.setText(detail)
        if kind == "text":
            self.highlighter.active = self.path.suffix.lower() not in {".txt", ".log", ".docx", ".xlsx"}
            self.text.setPlainText(value)
            self.stack.setCurrentWidget(self.text)
        elif kind == "html":
            # Qt's HTML renderer defaults code spans to the system monospace font.
            family = glass_font_family()
            self.rich.document().setDefaultStyleSheet(
                f'code, pre {{ font-family: "{family}"; }}' if family else "")
            self.rich.setHtml(value)
            self.stack.setCurrentWidget(self.rich)
        elif kind == "image":
            self._original = QPixmap.fromImage(value)
            self._angle, self._zoom = 0, min(1.0, 440 / max(1, self._original.width()))
            self._update_image()
            self.stack.setCurrentWidget(self.image_page)
        elif kind == "pdf":
            self._load_pdf(value)
        elif kind == "media":
            self.media_info.setText("仅在你点击后加载。是否可播放取决于系统编解码器。")
            self.play.setText("加载本地媒体")
            self.stack.setCurrentWidget(self.media_page)
        else:
            self._message(value)

    def _picture(self):
        return self._original.transformed(QTransform().rotate(self._angle))

    def _update_image(self):
        if self._original.isNull():
            return
        image = self._picture()
        width = min(5000, max(1, int(image.width() * self._zoom)))
        height = min(5000, max(1, int(image.height() * self._zoom)))
        image = image.scaled(width, height, Qt.AspectRatioMode.KeepAspectRatio,
                             Qt.TransformationMode.SmoothTransformation)
        self.image_display.setPixmap(image)

    def _scale(self, ratio):
        self._zoom = max(0.03, min(12, self._zoom * ratio))
        self._update_image()

    def _rotate(self):
        self._angle = (self._angle + 90) % 360
        self._update_image()

    def _fullscreen(self):
        if self._original.isNull():
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("全屏预览｜Esc 返回")
        layout = QVBoxLayout(dialog)
        image = QLabel(alignment=Qt.AlignmentFlag.AlignCenter)
        screen = self.screen().geometry().size()
        image.setPixmap(self._picture().scaled(screen.width()-28, screen.height()-65,
                        Qt.AspectRatioMode.KeepAspectRatio,
                        Qt.TransformationMode.SmoothTransformation))
        layout.addWidget(image, 1)
        layout.addWidget(_button("退出全屏", dialog.accept))
        QShortcut(QKeySequence("Esc"), dialog, activated=dialog.reject)
        dialog.showFullScreen()
        dialog.exec()

    def _load_pdf(self, content):
        try:
            from PySide6.QtPdf import QPdfDocument
            self._pdf = QPdfDocument(self)
            # Keep the snapshot alive for page rendering while releasing the real file.
            snapshot = QBuffer(self._pdf)
            snapshot.setData(content)
            snapshot.open(QIODevice.OpenModeFlag.ReadOnly)
            self._pdf.load(snapshot)
            if self._pdf.status() != QPdfDocument.Status.Ready or not self._pdf.pageCount():
                self._message("PDF 无法读取，可能有密码或已损坏。")
                return
            self._page_number = 0
            self.stack.setCurrentWidget(self.pdf_page)
            self._render_pdf()
        except (ImportError, RuntimeError, OSError, AttributeError) as exc:
            self._message(f"没有可用的 PDF 预览：{exc}")

    def _render_pdf(self, increment=0):
        if self._pdf is None or not self._pdf.pageCount():
            return
        total = self._pdf.pageCount()
        self._page_number = n = min(total - 1, max(0, self._page_number + increment))
        size = self._pdf.pagePointSize(n)
        if size.width() <= 0 or size.height() <= 0:
            self._message("PDF 页面尺寸无效")
            return
        ratio = min(940 / size.width(), 1350 / size.height())
        raster = self._pdf.render(n, QSize(max(1, int(size.width()*ratio)), max(1, int(size.height()*ratio))))
        self.pdf_picture.setPixmap(QPixmap.fromImage(raster))
        self.pdf_info.setText(f"{n + 1} / {total}")
        self.pdf_prev.setEnabled(n > 0)
        self.pdf_next.setEnabled(n < total - 1)

    def _play_media(self):
        if self._player is not None:
            if self._player.isPlaying():
                self._player.pause()
            else:
                self._player.play()
            return
        try:
            # FFmpeg is Qt's default backend; constrain nested protocols.
            os.environ["QT_MEDIA_BACKEND"] = "ffmpeg"
            os.environ["QT_FFMPEG_PROTOCOL_WHITELIST"] = "crypto,data"
            from PySide6.QtMultimedia import QAudioOutput, QMediaMetaData, QMediaPlayer
            from PySide6.QtMultimediaWidgets import QVideoWidget
            _inspect(self.path)  # recheck file shape/reparse points at playback start
            self._media_file = QFile(str(self.path), self)
            if not self._media_file.open(QIODevice.OpenModeFlag.ReadOnly):
                self._media_file.deleteLater()
                raise OSError("无法打开本地媒体文件")
            self._player = player = QMediaPlayer(self)
            self._audio = QAudioOutput(self)
            self._audio.setVolume(0.45)
            self._video = QVideoWidget()
            self._video.setMinimumHeight(150)
            self._position = QSlider(Qt.Orientation.Horizontal)
            self.media_layout.insertWidget(0, self._video, 1)
            self.media_layout.addWidget(self._position)
            player.setAudioOutput(self._audio)
            player.setVideoOutput(self._video)
            player.durationChanged.connect(lambda value: self._position.setRange(0, min(value, 2**31-1)))
            player.positionChanged.connect(lambda value: self._position.setValue(min(value, 2**31-1)))
            self._position.sliderMoved.connect(player.setPosition)
            player.playingChanged.connect(lambda playing: self.play.setText("暂停" if playing else "播放"))
            player.errorOccurred.connect(lambda error, info: self.media_info.setText(f"无法播放：{info}"))
            def metadata():
                details = []
                for key, name in [
                    (QMediaMetaData.Key.Resolution, "分辨率"),
                    (QMediaMetaData.Key.VideoCodec, "视频编码"),
                    (QMediaMetaData.Key.AudioCodec, "音频编码"),
                ]:
                    result = player.metaData().stringValue(key)
                    if result:
                        details.append(f"{name}：{result}")
                if player.duration():
                    details.append(f"时长：{player.duration()/1000:.1f} 秒")
                if details:
                    self.media_info.setText(" · ".join(details))
            player.metaDataChanged.connect(metadata)
            player.durationChanged.connect(metadata)
            player.setSourceDevice(self._media_file)
            player.play()
        except Exception as exc:
            self.media_info.setText(f"没有可用的媒体预览：{exc}")
