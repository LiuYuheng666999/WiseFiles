"""Non-destructive batch tools. Long operations should run in a worker."""
from __future__ import annotations

import csv
import hashlib
import os
import re
import shutil
import stat
import tempfile
import unicodedata
import zipfile
import zlib
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

CHUNK = 1024 * 1024
MAX_ENTRIES = 20_000
MAX_CENTRAL_DIRECTORY = 32 * 1024**2
MAX_EXPANDED = 8 * 1024**3
MAX_MEMBER = 4 * 1024**3
MAX_RATIO = 300
MAX_IMAGE_PIXELS = 30_000_000
_RESERVED = re.compile(r"^(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[0-9¹²³])$", re.I)


@dataclass(frozen=True)
class ZipEntry:
    name: str
    size: int
    is_dir: bool


def _absolute(path):
    return Path(os.path.abspath(os.fspath(path)))


def _safe_stat(path: Path):
    st = path.lstat()
    if stat.S_ISLNK(st.st_mode) or getattr(st, "st_file_attributes", 0) & 0x400:
        raise ValueError(f"不处理符号链接或重解析点：{path}")
    return st


def _safe_chain(path: Path):
    for parent in reversed(path.parents):
        st = _safe_stat(parent)
        if not stat.S_ISDIR(st.st_mode):
            raise NotADirectoryError(parent)
    return _safe_stat(path)


def _plain_file(path):
    path = _absolute(path)
    if not stat.S_ISREG(_safe_chain(path).st_mode):
        raise ValueError(f"只支持普通文件：{path}")
    return path


def _target(path):
    path = _absolute(path)
    if not stat.S_ISDIR(_safe_chain(path.parent).st_mode):
        raise NotADirectoryError(path.parent)
    if os.path.lexists(path):
        raise FileExistsError(path)
    _component(path.name)
    return path


def _component(value):
    if (
        not value or value in {".", ".."} or value.endswith((" ", ".")) or
        any(c in '<>:"/\\|?*' or ord(c) < 32 for c in value) or
        _RESERVED.fullmatch(value.split(".", 1)[0].rstrip(" ")) or
        len(value.encode("utf-16-le")) > 510
    ):
        raise ValueError(f"不安全的 Windows 文件名：{value!r}")
    return value


def _parts(name):
    if not isinstance(name, str) or "\x00" in name or "\\" in name:
        raise ValueError(f"不安全的压缩条目：{name!r}")
    if name.endswith("/"):
        name = name[:-1]
    parts = tuple(_component(s) for s in name.split("/"))
    if len(parts) > 64:
        raise ValueError("压缩包目录层级超过安全上限")
    return parts


def _key(parts):
    return tuple(unicodedata.normalize("NFC", s).casefold() for s in parts)


@contextmanager
def _bounded_zip(path):
    # ZipFile reads the complete central directory during construction. CPython
    # 3.11+ exposes its stable-in-supported-versions EOCD/ZIP64 helper internally;
    # preflight limits before allocating based on untrusted header lengths.
    with Path(path).open("rb") as stream:
        end = zipfile._EndRecData(stream)
        if end is None:
            raise zipfile.BadZipFile("不是有效的 ZIP 文件")
        if (end[zipfile._ECD_SIZE] > MAX_CENTRAL_DIRECTORY or
                end[zipfile._ECD_ENTRIES_TOTAL] > MAX_ENTRIES):
            raise ValueError("压缩包中央目录超过安全限制")
        stream.seek(0)
        with zipfile.ZipFile(stream) as zf:
            if len(zf.infolist()) > MAX_ENTRIES:
                raise ValueError("压缩包条目数超过安全上限")
            yield zf


def _plan(zf):
    infos = zf.infolist()
    if len(infos) > MAX_ENTRIES:
        raise ValueError("压缩包条目数超过安全上限")
    explicit, shape = set(), {}
    total = 0
    for info in infos:
        if info.filename != info.orig_filename:
            raise ValueError("压缩条目含有嵌入的 NUL")
        parts = _parts(info.orig_filename)
        key = _key(parts)
        if key in explicit:
            raise ValueError(f"压缩包含重名条目：{info.filename}")
        explicit.add(key)
        is_dir = info.is_dir()
        mode = stat.S_IFMT(info.external_attr >> 16)
        if mode not in {0, stat.S_IFDIR if is_dir else stat.S_IFREG}:
            raise ValueError(f"压缩包含链接、特殊文件或矛盾类型：{info.filename}")
        if info.external_attr & 0x400 or info.flag_bits & 0x1:
            raise ValueError(f"不支持重解析点或加密条目：{info.filename}")
        if is_dir and info.file_size:
            raise ValueError("压缩包目录条目含数据")
        for i in range(1, len(parts) + 1):
            item, spec = key[:i], (parts[:i], is_dir or i < len(parts))
            if shape.setdefault(item, spec) != spec:
                raise ValueError(f"压缩包存在大小写别名或文件/目录冲突：{info.filename}")
        if (info.file_size > MAX_MEMBER or
                (info.file_size > CHUNK and info.file_size > MAX_RATIO * max(info.compress_size, 1))):
            raise ValueError(f"压缩包单文件超过安全限制：{info.filename}")
        total += info.file_size
        if total > MAX_EXPANDED:
            raise ValueError("压缩包解压总体积超过安全限制")
        yield info, parts


def plan_zip(archive) -> list[ZipEntry]:
    """Inspect the whole central directory before any filesystem modifications."""
    with _bounded_zip(_plain_file(archive)) as zf:
        return [ZipEntry(info.filename, info.file_size, info.is_dir())
                for info, _ in _plan(zf)]


def _publish_file(temp: Path, dest: Path):
    # Windows rename is non-replacing; hard-link publishes atomically on POSIX.
    # O_EXCL is the safe no-overwrite fallback for filesystems without hardlinks.
    if os.name == "nt":
        os.rename(temp, dest)
        return
    try:
        os.link(temp, dest)
        return
    except FileExistsError:
        raise
    except OSError:
        pass
    with temp.open("rb") as source, dest.open("xb") as out:
        shutil.copyfileobj(source, out, CHUNK)


def _publish_tree(stage: Path, dest: Path):
    if os.name == "nt":
        os.rename(stage, dest)
        return
    # Portable fallback: preserve the no-overwrite guarantee even when a target
    # appears after validation. A publication I/O error may leave a partial new folder.
    dest.mkdir()
    for root, directories, files in os.walk(stage):
        target = dest / Path(root).relative_to(stage)
        for dirname in directories:
            (target / dirname).mkdir()
        for filename in files:
            _publish_file(Path(root) / filename, target / filename)


def extract_zip(archive, destination) -> Path:
    """Extract to a new folder, publishing only after validation and CRC checks."""
    archive = _plain_file(archive)
    destination = _target(destination)
    with _bounded_zip(archive) as zf:
        plan = list(_plan(zf))
        total = sum(info.file_size for info, _ in plan)
        if total > shutil.disk_usage(destination.parent).free:
            raise OSError("磁盘剩余空间不足")
        with tempfile.TemporaryDirectory(prefix=".wisefiles-extract-", dir=destination.parent) as work:
            stage = Path(work) / "payload"
            stage.mkdir()
            for info, parts in plan:
                target = stage.joinpath(*parts)
                if info.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                size = 0
                with zf.open(info) as source, target.open("xb") as out:
                    while block := source.read(CHUNK):
                        size += len(block)
                        if size > info.file_size:
                            raise ValueError(f"压缩条目比声明值大：{info.filename}")
                        out.write(block)
                if size != info.file_size:
                    raise ValueError(f"压缩条目实际长度与声明值不符：{info.filename}")
            if os.name == "nt":
                _safe_chain(destination.parent)
            _publish_tree(stage, destination)
    return destination


def _source_entries(paths, destination):
    directories, files, used = [], [], set()
    total = 0
    for raw in paths:
        source = _absolute(raw)
        root_stat = _safe_chain(source)
        if not source.name:
            raise ValueError("不能直接压缩磁盘根目录")
        if source == destination or source in destination.parents:
            raise ValueError("输出不能位于所选文件或目录内部")
        pending = [(source, (_component(source.name),), root_stat)]
        while pending:
            path, parts, st = pending.pop()
            key = _key(parts)
            if key in used:
                raise ValueError(f"压缩后名称冲突：{'/'.join(parts)}")
            if len(parts) > 64 or len(used) >= MAX_ENTRIES:
                raise ValueError("选择的文件数或目录深度超过安全上限")
            used.add(key)
            name = "/".join(parts)
            if stat.S_ISDIR(st.st_mode):
                directories.append((path, name))
                with os.scandir(path) as children:
                    for child in children:
                        if len(pending) + len(used) >= MAX_ENTRIES:
                            raise ValueError("选择的文件数超过安全上限")
                        child_path = Path(child.path)
                        pending.append((child_path, (*parts, _component(child.name)), _safe_stat(child_path)))
            elif stat.S_ISREG(st.st_mode):
                total += st.st_size
                if st.st_size > MAX_MEMBER or total > MAX_EXPANDED:
                    raise ValueError("选择的文件总大小或单文件大小超过安全上限")
                files.append((path, name))
            else:
                raise ValueError(f"不处理特殊文件：{path}")
    if not used:
        raise ValueError("请选择要压缩的文件或文件夹")
    return directories, files


def create_zip(paths, destination) -> Path:
    """Create a ZIP without overwriting the destination; sources remain unchanged."""
    destination = _target(destination)
    directories, files = _source_entries(paths, destination)
    with tempfile.TemporaryDirectory(prefix=".wisefiles-zip-", dir=destination.parent) as work:
        temp = Path(work) / "payload.zip"
        with zipfile.ZipFile(temp, "x", compression=zipfile.ZIP_DEFLATED, compresslevel=3,
                             strict_timestamps=False) as zf:
            for source, name in directories:
                _safe_chain(source)
                zf.write(source, name + "/")
            written = 0
            for source, name in files:
                source = _plain_file(source)
                st = source.stat()
                info = zipfile.ZipInfo(name)
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = 0o100644 << 16
                # Use stored entries for highly compressible files to keep
                # archives created here compatible with our extraction policy.
                with source.open("rb") as stream:
                    sample = stream.read(CHUNK)
                    if sample and len(zlib.compress(sample, 3)) * (MAX_RATIO // 2) < len(sample):
                        info.compress_type = zipfile.ZIP_STORED
                    stream.seek(0)
                    size = 0
                    with zf.open(info, "w", force_zip64=True) as out:
                        while block := stream.read(CHUNK):
                            size += len(block)
                            written += len(block)
                            if size > st.st_size or written > MAX_EXPANDED:
                                raise ValueError(f"压缩期间文件大小变化：{source}")
                            out.write(block)
                after = source.stat()
                if size != st.st_size or after.st_mtime_ns != st.st_mtime_ns:
                    raise ValueError(f"压缩期间文件已经变化：{source}")
        with zipfile.ZipFile(temp) as zf:
            list(_plan(zf))
        _safe_chain(destination.parent)
        _publish_file(temp, destination)
    return destination


def sha256_file(path) -> str:
    path = _plain_file(path)
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        before = os.fstat(stream.fileno())
        while block := stream.read(CHUNK):
            digest.update(block)
        after = os.fstat(stream.fileno())
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise ValueError(f"计算哈希期间文件发生变化：{path}")
    return digest.hexdigest()


def file_metadata(path) -> dict:
    path = _absolute(path)
    info = _safe_chain(path)
    created = getattr(info, "st_birthtime", info.st_ctime if os.name == "nt" else None)
    def iso(value):
        return datetime.fromtimestamp(value, timezone.utc).isoformat() if value is not None else ""
    return {
        "path": str(path), "name": path.name, "size": info.st_size,
        "is_dir": stat.S_ISDIR(info.st_mode), "modified_utc": iso(info.st_mtime),
        "created_utc": iso(created), "extension": path.suffix.lower(),
    }


def _csv_cell(value):
    if isinstance(value, str) and (
        value.lstrip().startswith(("=", "+", "-", "@")) or value.startswith(("\t", "\r", "\n"))
    ):
        return "'" + value
    return value


def write_manifest(paths, destination) -> Path:
    """Write a UTF-8-BOM CSV with stable metadata and SHA-256 for each selected file."""
    destination = _target(destination)
    fields = ["path", "name", "size", "is_dir", "modified_utc", "created_utc", "extension", "sha256"]
    with tempfile.TemporaryDirectory(prefix=".wisefiles-manifest-", dir=destination.parent) as work:
        temp = Path(work) / "manifest.csv"
        with temp.open("x", encoding="utf-8-sig", newline="") as stream:
            writer = csv.DictWriter(stream, fields)
            writer.writeheader()
            for path in paths:
                row = file_metadata(path)
                row["sha256"] = "" if row["is_dir"] else sha256_file(path)
                writer.writerow({key: _csv_cell(value) for key, value in row.items()})
        _safe_chain(destination.parent)
        _publish_file(temp, destination)
    return destination


def convert_images(paths, destination_dir, fmt) -> list[Path]:
    """Convert still images without replacing anything or exporting EXIF metadata."""
    try:
        from PIL import Image, ImageOps
    except ImportError as exc:
        raise RuntimeError("转换图片需要安装 Pillow") from exc
    fmt = str(fmt).strip().upper().lstrip(".")
    fmt = "JPEG" if fmt == "JPG" else fmt
    ext = {"PNG": ".png", "JPEG": ".jpg", "WEBP": ".webp", "BMP": ".bmp", "TIFF": ".tiff"}.get(fmt)
    if not ext:
        raise ValueError("支持 PNG、JPEG、WEBP、BMP 和 TIFF")
    dest = _absolute(destination_dir)
    if not stat.S_ISDIR(_safe_chain(dest).st_mode):
        raise NotADirectoryError(dest)
    plan, names = [], set()
    for raw in paths:
        source = _plain_file(raw)
        target = _target(dest / (source.stem + ext))
        name = _key((target.name,))
        if name in names:
            raise ValueError(f"转换后文件名冲突：{target.name}")
        names.add(name)
        plan.append((source, target))
    if not plan:
        raise ValueError("请选择要转换的图片")
    written = []
    with tempfile.TemporaryDirectory(prefix=".wisefiles-image-", dir=dest) as work:
        payloads = []
        for i, (src, out) in enumerate(plan):
            temp = Path(work) / str(i)
            with Image.open(src) as image:
                if image.width * image.height > MAX_IMAGE_PIXELS:
                    raise ValueError(f"图片像素过多：{src.name}")
                if getattr(image, "is_animated", False):
                    raise ValueError(f"暂不转换动画图片：{src.name}")
                image = ImageOps.exif_transpose(image)
                if fmt in {"JPEG", "BMP"}:
                    foreground = image.convert("RGBA")
                    background = Image.new("RGBA", image.size, "white")
                    background.alpha_composite(foreground)
                    image = background.convert("RGB")
                else:
                    image = image.convert("RGBA")
                image.info.clear()
                image.save(temp, format=fmt)
            payloads.append((temp, out))
        _safe_chain(dest)
        for temp, out in payloads:
            _publish_file(temp, out)
            written.append(out)
    return written
