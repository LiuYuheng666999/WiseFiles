"""Local text-to-photo retrieval with a reusable image embedding cache."""
from __future__ import annotations

import base64
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
import io
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
import struct
import subprocess
from tempfile import TemporaryFile
from threading import Event, Thread
from time import monotonic
from uuid import uuid4

from PIL import Image, ImageOps

from .batch import _safe_chain
from .disk import ScanCancelled, _Issues, _walk
from .hash_cache import change_marker

MODEL = "google/embeddinggemma-2"
MODEL_REVISION = "f9972ac22e696a105c482202646979e33e4b5a1e"
VISION_TOKENS = 70
MAX_NEW = 300
_BATCH = 8
_CACHE_BATCH = 128
_FORMAT = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff", ".gif", ".avif"}
_MAX_FILE = 64 * 1024**2
_MAX_PIXELS = 80_000_000
_VECTOR = struct.Struct("<768f")
_CACHE_VERSION = f"{MODEL}@{MODEL_REVISION}/{VISION_TOKENS}/jpeg1024-v1"
_HAN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U000323af]")


def _local_runtime():
    root = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local/share") / "WiseFiles/EmbeddingGemma2"
    python = root / ("runtime/Scripts/python.exe" if os.name == "nt" else "runtime/bin/python")
    return root, python


def _ipc(process, exchange, cancel, timeout, label):
    finished = Event()
    result = []

    def run():
        try:
            result.append(exchange())
        except (OSError, ValueError) as exc:
            result.append(exc)
        finally:
            finished.set()

    channel = Thread(target=run, name="Photo model IPC", daemon=True)
    channel.start()
    deadline = monotonic() + timeout
    while not finished.wait(.05):
        stopped = cancel is not None and cancel.is_set()
        if stopped or monotonic() >= deadline:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            channel.join(1)
            if stopped:
                raise ScanCancelled
            raise RuntimeError(f"{label}超时，已结束工作进程。")
    if cancel is not None and cancel.is_set():
        raise ScanCancelled
    if isinstance(result[0], Exception):
        raise result[0]
    return result[0]


def _translate_query(query, cancel):
    root, python = _local_runtime()
    package = root / "translation/translate-zh_en-1_9"
    if not python.is_file() or not (package / "model/model.bin").is_file():
        raise RuntimeError("本地中英翻译组件尚未准备好。可关闭「中文转英文」使用原文检索。")
    try:
        worker = Path(__file__).with_name("translation_worker.py")
        with subprocess.Popen(
            [str(python), "-I", "-u", str(worker), str(package)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8",
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        ) as process:
            out, _ = _ipc(process, lambda: process.communicate(input=query), cancel, 30, "本地中英翻译")
        payload = json.loads(out.splitlines()[-1])
        english = payload.get("text", "")
        if process.returncode or not isinstance(english, str) or not english.strip():
            raise ValueError(payload.get("error") or "未返回译文")
        return english.strip()
    except (OSError, ValueError, IndexError, AttributeError, RuntimeError) as exc:
        raise RuntimeError(f"本地中英翻译未完成：{exc}。可关闭「中文转英文」使用原文检索。") from exc


@contextmanager
def encoder_session(encoder, cancel):
    if isinstance(encoder, GemmaEncoder):
        encoder.cancel = cancel
    try:
        with encoder:
            yield encoder
    finally:
        if isinstance(encoder, GemmaEncoder):
            encoder.cancel = None


class GemmaEncoder:
    """Load the optional ML runtime on demand and reuse it for nearby searches."""

    startup_timeout = 180
    request_timeout = 90

    def __init__(self, *, keep_alive=False):
        self.keep_alive = keep_alive
        self.process = None
        self.cancel = None

    def __enter__(self):
        if self.cancel is not None and self.cancel.is_set():
            raise ScanCancelled
        if self.process is not None:
            if self.process.poll() is None:
                return self
            self.close()
        root, python = _local_runtime()
        weights = root / "model"
        if not python.is_file() or not (weights / "model.safetensors").is_file():
            raise RuntimeError("EmbeddingGemma 2 本地权重或推理环境尚未准备好。")
        self.log = TemporaryFile()
        try:
            self.process = subprocess.Popen(
                [str(python), "-I", "-u", str(Path(__file__).with_name("gemma_worker.py")),
                 str(weights), str(VISION_TOKENS)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.log, encoding="utf-8",
                env={**os.environ, "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1",
                     "HF_HUB_DISABLE_TELEMETRY": "1", "PYTHONIOENCODING": "utf-8"},
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            if self._exchange(None, self.startup_timeout, "EmbeddingGemma 2 模型载入").get("ready") is not True:
                raise RuntimeError("本地照片模型未完成初始化。")
        except BaseException:
            if self.process is None:
                self.log.close()
            else:
                self.close()
            raise
        return self

    def __exit__(self, error, *_):
        if error or not self.keep_alive:
            self.close()

    def close(self):
        process, self.process = self.process, None
        if process is None:
            return
        try:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=1)
        finally:
            try:
                process.stdin.close()
            except OSError:
                pass
            process.stdout.close()
            self.log.close()

    def _exchange(self, payload, timeout, label):
        process = self.process

        def request():
            if payload is not None:
                process.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
                process.stdin.flush()
            line = process.stdout.readline(256 * 1024)
            if not line.endswith("\n"):
                raise ValueError("不完整的模型应答")
            response = json.loads(line)
            if not isinstance(response, dict):
                raise ValueError("无效的模型应答")
            return response

        try:
            response = _ipc(process, request, self.cancel, timeout, label)
        except (OSError, ValueError) as exc:
            end = self.log.seek(0, os.SEEK_END)
            self.log.seek(max(0, end - 1500))
            detail = self.log.read().decode("utf-8", "replace").strip()
            raise RuntimeError("EmbeddingGemma 2 工作进程未返回完整结果。 " + detail) from exc
        if "error" in response:
            raise RuntimeError(f"EmbeddingGemma 2：{response['error']}")
        return response

    def _encode(self, payload, expected):
        response = self._exchange(payload, self.request_timeout, "EmbeddingGemma 2 推理")
        vectors = response.get("vectors")
        if (not isinstance(vectors, list) or len(vectors) != expected
                or any(not isinstance(v, list) or len(v) != 768
                       or not all(isinstance(x, (int, float)) and math.isfinite(x) for x in v) for v in vectors)):
            raise RuntimeError("EmbeddingGemma 2 返回了无效向量。")
        return vectors

    def query(self, text):
        return self._encode({"query": text}, 1)[0]

    def images(self, images):
        return self._encode({"images": [base64.b64encode(image).decode("ascii") for image in images]}, len(images))


@dataclass
class PhotoReport:
    rows: list = field(default_factory=list)
    generated: int = 0
    evaluated: int = 0
    pending: int = 0
    skipped: int = 0
    discovered: int = 0
    indexed: int = 0
    offline: int = 0
    cancelled: bool = False
    translated_query: str = ""


def _signature(st):
    # On Windows lstat and fstat can report different values for st_ctime.
    return f"{st.st_dev}:{st.st_ino}:{st.st_size}:{st.st_mtime_ns}"


def _photo_fingerprint(stream):
    stream.seek(0)
    digest = hashlib.file_digest(stream, "sha256").hexdigest()
    stream.seek(0)
    return digest


@contextmanager
def _open_photo(path, info=None):
    path = Path(path)
    current = _safe_chain(path)
    if (not stat.S_ISREG(current.st_mode) or current.st_size > _MAX_FILE
            or info is not None and _signature(info) != _signature(current)):
        raise OSError("照片已变更或超过大小限制")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        opened = os.fstat(stream.fileno())
        if _signature(opened) != _signature(current) or not stat.S_ISREG(opened.st_mode):
            raise OSError("打开照片时文件已变更")
        marker = change_marker(stream.fileno(), opened)
        yield stream, opened, marker
        final = os.fstat(stream.fileno())
        if (_signature(final) != _signature(opened) or _signature(os.lstat(path)) != _signature(opened)
                or change_marker(stream.fileno(), final) != marker):
            raise OSError("读取照片时文件已变更")


def _versioned_stamp(opened, marker, digest):
    hint = repr(marker) if marker is not None else digest
    return f"v2:{_signature(opened)}:{hint}"


def photo_stamp(path, info=None, *, fingerprint=False):
    with _open_photo(path, info) as (stream, opened, marker):
        digest = _photo_fingerprint(stream) if fingerprint or marker is None else None
        if marker is None and _photo_fingerprint(stream) != digest:
            raise OSError("读取照片指纹期间内容发生变化")
        stamp = _versioned_stamp(opened, marker, digest)
    return (stamp, digest) if fingerprint else stamp


def photo_identity(st):
    return f"{st.st_dev}:{st.st_ino}" if st.st_ino else ""


def _photo_bytes(path, expected, *, with_digest=False):
    with _open_photo(path) as (stream, opened, marker):
        digest = _photo_fingerprint(stream) if marker is None or with_digest else None
        if _versioned_stamp(opened, marker, digest) != expected:
            raise OSError("打开照片时文件已变更")
        with Image.open(stream) as image:
            if image.width * image.height > _MAX_PIXELS:
                raise ValueError("照片像素数超过限制")
            image.thumbnail((1024, 1024))
            photo = ImageOps.exif_transpose(image).convert("RGB")
            encoded = io.BytesIO()
            photo.save(encoded, "JPEG", quality=90)
        if marker is None and _photo_fingerprint(stream) != digest:
            raise OSError("读取照片期间内容发生变化")
    return (encoded.getvalue(), digest) if with_digest else encoded.getvalue()


def _dot(left, right):
    # Python 3.12+ uses a native dot product; retain the 3.11 source runtime.
    return sum(q * v for q, v in zip(left, right))


_dot = getattr(math, "sumprod", _dot)


def connect_vectors(cache_path):
    db = sqlite3.connect(cache_path, timeout=3)
    try:
        db.executescript("""CREATE TABLE IF NOT EXISTS photo_vectors (
            model TEXT NOT NULL, path TEXT NOT NULL, signature TEXT NOT NULL, vector BLOB NOT NULL,
            PRIMARY KEY (model, path)
        );
        CREATE TABLE IF NOT EXISTS photo_roots (
            root TEXT PRIMARY KEY, identity TEXT NOT NULL, complete INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS photo_inventory (
            root TEXT NOT NULL, path TEXT NOT NULL, stamp TEXT NOT NULL,
            size INTEGER NOT NULL, mtime REAL NOT NULL, seen TEXT NOT NULL,
            failed TEXT, digest TEXT, PRIMARY KEY (root,path)
        );
        CREATE TABLE IF NOT EXISTS photo_content_vectors (
            model TEXT NOT NULL, digest TEXT NOT NULL, vector BLOB NOT NULL,
            PRIMARY KEY (model,digest)
        );""")
        return db
    except BaseException:
        db.close()
        raise


def _path_key(path):
    return os.path.normcase(os.path.abspath(path))


def _under(path, parent):
    try:
        return os.path.commonpath((path, parent)) == parent
    except ValueError:
        return False


def _scope(root, exclude):
    exclusions = tuple(map(_path_key, exclude))
    return lambda path: _under(_path_key(path), root) and not any(
        _under(_path_key(path), other) for other in exclusions)


def _inventory_row(root, path, info, seen):
    try:
        stamp = photo_stamp(path, info)
        failed = None
    except (OSError, ValueError):
        stamp = ""
        failed = "unreadable"
    return root, path, stamp, info.st_size, info.st_mtime, seen, failed


_INVENTORY_UPSERT = """INSERT INTO photo_inventory(root,path,stamp,size,mtime,seen,failed)
    VALUES (?,?,?,?,?,?,?) ON CONFLICT(root,path) DO UPDATE SET stamp=excluded.stamp,
    size=excluded.size,mtime=excluded.mtime,seen=excluded.seen,
    failed=CASE WHEN excluded.stamp=photo_inventory.stamp AND excluded.stamp!=''
                AND photo_inventory.failed LIKE ? THEN photo_inventory.failed ELSE excluded.failed END,
    digest=CASE WHEN excluded.stamp=photo_inventory.stamp THEN photo_inventory.digest END"""


def _discover(db, root, directory, info, allowed, cancel, progress, changes):
    state = db.execute("SELECT identity,complete FROM photo_roots WHERE root=?", (root,)).fetchone()
    identity = photo_identity(info)
    if not state or state[0] != identity:
        with db:
            db.execute("DELETE FROM photo_inventory WHERE root=?", (root,))
            db.execute("INSERT OR REPLACE INTO photo_roots VALUES (?,?,0)", (root, identity))
        changes = None
    elif not state[1]:
        changes = None
    pending = []
    failures = _Issues()

    def flush():
        with db:
            db.executemany(_INVENTORY_UPSERT, (row + (_CACHE_VERSION + "%",) for row in pending))
        pending.clear()

    if changes is None:
        with db:
            db.execute("UPDATE photo_roots SET complete=0 WHERE root=?", (root,))
        seen = uuid4().hex
        count = 0
        for event, path, entry, _ in _walk(directory, info, cancel=cancel, issues=failures,
                                          skip=lambda path: not allowed(path), device_only=info.st_dev):
            if event != "file" or Path(path).suffix.casefold() not in _FORMAT:
                continue
            try:
                path.encode("utf-8")
            except UnicodeError:
                failures.add(path, "路径包含无法保存的字符")
                continue
            count += 1
            pending.append(_inventory_row(root, path, entry, seen))
            if len(pending) >= _CACHE_BATCH:
                flush()
                progress(f"发现照片 {count:,} 张")
        flush()
        if photo_identity(_safe_chain(Path(directory))) != identity:
            raise OSError("照片目录在扫描过程中变更。")
        with db:
            db.execute("DELETE FROM photo_inventory WHERE root=? AND seen!=?", (root, seen))
            db.execute("UPDATE photo_roots SET complete=1 WHERE root=?", (root,))
        return failures.count

    with db:
        for path in changes:
            if cancel.is_set():
                raise ScanCancelled
            if not allowed(path) or Path(path).suffix.casefold() not in _FORMAT:
                continue
            if os.name == "nt":
                db.execute("DELETE FROM photo_inventory WHERE root=? AND path=? COLLATE NOCASE AND path!=?",
                           (root, path, path))
            try:
                info = _safe_chain(Path(path))
                if not stat.S_ISREG(info.st_mode):
                    raise ValueError("已不是普通文件")
            except (FileNotFoundError, NotADirectoryError, ValueError):
                db.execute("DELETE FROM photo_inventory WHERE root=? AND path=?", (root, path))
            except OSError:
                db.execute("UPDATE photo_inventory SET stamp='',failed='unreadable',digest=NULL WHERE root=? AND path=?",
                           (root, path))
            else:
                db.execute(_INVENTORY_UPSERT, _inventory_row(root, path, info, "") + (_CACHE_VERSION + "%",))
    return failures.count


_VECTOR_ROWS = """FROM photo_inventory i LEFT JOIN photo_vectors v
    ON v.model=? AND v.path=i.path AND v.signature=i.stamp WHERE i.root=? AND photo_allowed(i.path)"""
_PENDING = " AND i.stamp!='' AND (i.failed IS NULL OR i.failed!=?) AND (v.vector IS NULL OR length(v.vector)!=?)"


def _inventory_state(db, root, report, scan_skips=0):
    report.discovered, report.indexed, report.pending, failed = db.execute(
        """SELECT count(*),count(CASE WHEN length(v.vector)=? THEN 1 END),
           count(CASE WHEN i.stamp!='' AND (i.failed IS NULL OR i.failed!=?)
                      AND (v.vector IS NULL OR length(v.vector)!=?) THEN 1 END),
           count(CASE WHEN i.failed!='' AND v.vector IS NULL THEN 1 END) """ + _VECTOR_ROWS,
        (_VECTOR.size, _CACHE_VERSION, _VECTOR.size, _CACHE_VERSION, root),
    ).fetchone()
    report.skipped = scan_skips + failed


def _cache_vectors(db, root, encoder, cancel, progress, report):
    rows = db.execute("SELECT i.path,i.stamp " + _VECTOR_ROWS + _PENDING + " ORDER BY i.path LIMIT ?",
                      (_CACHE_VERSION, root, _CACHE_VERSION, _VECTOR.size, MAX_NEW)).fetchall()
    if not rows:
        return
    progress(f"发现 {report.discovered:,} 张 · 已建库 {report.indexed:,} 张 · 正在载入本地模型")
    with encoder_session(encoder, cancel):
        for offset in range(0, len(rows), _BATCH):
            if cancel.is_set():
                raise ScanCancelled
            wanted = {}
            reuse = []

            def store(path, stamp, digest, blob):
                db.execute("INSERT OR REPLACE INTO photo_vectors VALUES (?,?,?,?)",
                           (_CACHE_VERSION, path, stamp, blob))
                db.execute("UPDATE photo_inventory SET digest=?,failed=NULL WHERE root=? AND path=? AND stamp=?",
                           (digest, root, path, stamp))

            for path, stamp in rows[offset:offset + _BATCH]:
                if cancel.is_set():
                    raise ScanCancelled
                try:
                    photo, digest = _photo_bytes(path, stamp, with_digest=True)
                except (OSError, ValueError, Image.DecompressionBombError):
                    with db:
                        db.execute("UPDATE photo_inventory SET failed=? WHERE root=? AND path=? AND stamp=?",
                                   (_CACHE_VERSION, root, path, stamp))
                    continue
                saved = db.execute("SELECT vector FROM photo_content_vectors WHERE model=? AND digest=?",
                                   (_CACHE_VERSION, digest)).fetchone()
                if (saved and isinstance(saved[0], bytes) and len(saved[0]) == _VECTOR.size
                        and all(map(math.isfinite, _VECTOR.unpack(saved[0])))):
                    reuse.append((path, stamp, digest, saved[0]))
                else:
                    if digest not in wanted:
                        wanted[digest] = photo, []
                    wanted[digest][1].append((path, stamp))
            if cancel.is_set():
                raise ScanCancelled
            vectors = encoder.images([photo for photo, _ in wanted.values()]) if wanted else ()
            with db:
                for path, stamp, digest, blob in reuse:
                    store(path, stamp, digest, blob)
                for (digest, (_, sources)), vector in zip(wanted.items(), vectors, strict=True):
                    blob = _VECTOR.pack(*vector)
                    db.execute("INSERT OR REPLACE INTO photo_content_vectors VALUES (?,?,?)",
                               (_CACHE_VERSION, digest, blob))
                    for path, stamp in sources:
                        store(path, stamp, digest, blob)
            report.generated += len(reuse) + sum(len(sources) for _, sources in wanted.values())
            progress(f"发现 {report.discovered:,} 张 · 本轮建库 {report.generated:,} 张")


def _rank_photos(db, root, encoder, query, cancel, report, *, fold):
    with encoder_session(encoder, cancel):
        query_vec = encoder.query(query)
    ranked = []
    bad_paths = []
    rows = db.execute("SELECT i.path,i.size,i.mtime,i.stamp,i.digest,v.vector " + _VECTOR_ROWS,
                      (_CACHE_VERSION, root))
    for path, size, mtime, stamp, digest, blob in rows:
        if cancel.is_set():
            raise ScanCancelled
        if not isinstance(blob, bytes) or len(blob) != _VECTOR.size:
            continue
        score = _dot(query_vec, _VECTOR.unpack(blob))
        if math.isfinite(score):
            ranked.append((score, path, size, mtime, stamp, digest))
        else:
            bad_paths.append(path)
    if bad_paths:
        with db:
            db.executemany("DELETE FROM photo_vectors WHERE model=? AND path=?",
                           ((_CACHE_VERSION, path) for path in bad_paths))
    report.evaluated = len(ranked)
    ranked.sort(key=lambda row: (-row[0], row[1]))
    sources = {}
    for score, path, size, mtime, stamp, digest in ranked:
        if cancel.is_set():
            raise ScanCancelled
        previous = sources.get(digest) if fold and digest else None
        if len(report.rows) >= 100 and previous is None:
            if not fold:
                break
            continue
        try:
            if photo_stamp(path) != stamp:
                continue
        except (OSError, ValueError):
            continue
        if previous is not None:
            previous["locations"].append(path)
            previous["category"] = f"相似度 {score:.3f} · {len(previous['locations'])} 个位置"
        else:
            row = {"path": path, "size": size, "mtime": mtime, "category": f"相似度 {score:.3f}",
                   "locations": [path]}
            if fold and digest:
                sources[digest] = row
            report.rows.append(row)


def search_photos(directory, query, encoder, cache_path, *, cancel, progress, translate_to_english=False,
                  build=True, refresh=True, changes=(), exclude=(), fold=False):
    directory = os.path.abspath(directory)
    root = _path_key(directory)
    allowed = _scope(root, exclude)
    query = query.strip()
    if (not query and not build) or len(query) > 300:
        raise ValueError("请输入 1–300 个字符的照片描述。")
    if not allowed(directory):
        raise ValueError("照片目录已排除，请选择其他目录。")
    report = PhotoReport()
    scan_skips = 0
    with closing(connect_vectors(cache_path)) as db:
        db.create_function("photo_allowed", 1, allowed, deterministic=True)
        try:
            if cancel.is_set():
                raise ScanCancelled
            try:
                info = _safe_chain(Path(directory))
                if not stat.S_ISDIR(info.st_mode):
                    raise NotADirectoryError(directory)
            except OSError:
                report.offline = db.execute("SELECT count(*) FROM photo_inventory WHERE root=? AND photo_allowed(path)",
                                            (root,)).fetchone()[0]
                if not report.offline:
                    raise
                report.discovered = report.offline
                return report
            if build:
                scan_skips = _discover(db, root, directory, info, allowed, cancel, progress,
                                           None if refresh else changes)
                _inventory_state(db, root, report)
                _cache_vectors(db, root, encoder, cancel, progress, report)
            if query:
                state = db.execute("SELECT identity FROM photo_roots WHERE root=?", (root,)).fetchone()
                if state is not None and state[0] == photo_identity(info):
                    if translate_to_english and _HAN.search(query):
                        progress("正在本机将中文描述翻译为英文…")
                        query = report.translated_query = _translate_query(query, cancel)
                    if db.execute("SELECT 1 " + _VECTOR_ROWS + " AND length(v.vector)=? LIMIT 1",
                                  (_CACHE_VERSION, root, _VECTOR.size)).fetchone():
                        progress("正在检索已建库的照片…")
                        _rank_photos(db, root, encoder, query, cancel, report, fold=fold)
                elif state:
                    return report
        except ScanCancelled:
            report.cancelled = True
        # Keep committed batches visible after cancellation.
        _inventory_state(db, root, report, scan_skips)
    report.cancelled |= cancel.is_set()
    return report
