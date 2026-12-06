"""Versioned file backups with shared, verified, content-defined blocks."""
from contextlib import closing, contextmanager
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import shutil
import sqlite3
import stat
from tempfile import TemporaryDirectory
import time
from uuid import uuid4
import zlib

from .batch import _component, _plain_file, _safe_chain
from .disk import _check, _extra_streams, _link
from .hash_cache import change_marker

EXTENSION = ".wisevault"
_APPLICATION_ID = 0x57425631
_FORMAT = 1
_MIN = 64 * 1024
_MAX = 1024 * 1024
_MASK = (1 << 18) - 1
_GEAR = tuple(int.from_bytes(hashlib.sha256(bytes((i,))).digest()[:4], "little")
              for i in range(256))
_SCHEMA = (
    "CREATE TABLE versions(id TEXT PRIMARY KEY, label TEXT NOT NULL, created_ns INTEGER NOT NULL)",
    """CREATE TABLE files(version TEXT NOT NULL REFERENCES versions ON DELETE CASCADE,
                         name TEXT NOT NULL, size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL,
                         digest BLOB NOT NULL, PRIMARY KEY(version,name))""",
    """CREATE TABLE blocks(digest BLOB PRIMARY KEY, raw_size INTEGER NOT NULL,
                          codec INTEGER NOT NULL, payload BLOB NOT NULL)""",
    """CREATE TABLE file_blocks(version TEXT NOT NULL, name TEXT NOT NULL, ordinal INTEGER NOT NULL,
                               digest BLOB NOT NULL REFERENCES blocks,
                               FOREIGN KEY(version,name) REFERENCES files ON DELETE CASCADE,
                               PRIMARY KEY(version,name,ordinal))""",
    "CREATE INDEX block_references ON file_blocks(digest)",
)


@dataclass(frozen=True)
class Version:
    id: str
    label: str
    created_ns: int
    files: int
    logical_bytes: int


@dataclass(frozen=True)
class Usage:
    logical_bytes: int
    unique_bytes: int
    payload_bytes: int
    database_bytes: int
    reusable_bytes: int
    allocated_bytes: int | None


def _directory(path):
    for part in (*reversed(path.parents), path):
        info = part.lstat()
        if _link(info) or not stat.S_ISDIR(info.st_mode):
            raise ValueError(f"请选择不经过链接的普通目录：{part}")


@contextmanager
def _database(path, *, write=False, create=False):
    path = Path(os.path.abspath(path))
    if path.suffix.casefold() != EXTENSION:
        raise ValueError(f"请选择 {EXTENSION} 分块备份库。")
    _directory(path.parent)
    try:
        _plain_file(path)
    except FileNotFoundError:
        if not create:
            raise
        # Reserve the name without replacing an existing file. If interrupted
        # before schema initialization, an empty reserved file can be retried.
        try:
            with path.open("xb"):
                pass
        except FileExistsError:
            _plain_file(path)
    # A hot rollback journal may require a write even when opening to list versions.
    try:
        connection = sqlite3.connect(f"{path.as_uri()}?mode=rw", uri=True, timeout=3)
    except sqlite3.OperationalError:
        if write:
            raise
        connection = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=3)
    with closing(connection) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA foreign_keys=ON")
        if write:
            db.execute("PRAGMA synchronous=FULL")
        db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        with db:
            app_id = db.execute("PRAGMA application_id").fetchone()[0]
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if app_id == 0 and version == 0 and create and not db.execute(
                    "SELECT 1 FROM sqlite_master LIMIT 1").fetchone():
                for statement in _SCHEMA:
                    db.execute(statement)
                db.execute(f"PRAGMA application_id={_APPLICATION_ID}")
                db.execute(f"PRAGMA user_version={_FORMAT}")
            elif (app_id, version) != (_APPLICATION_ID, _FORMAT):
                raise ValueError("备份库格式无效或由更新版本创建。")
            yield db


def _blocks(stream, cancel):
    block = bytearray()
    fingerprint = 0
    while True:
        _check(cancel)
        data = stream.read(_MAX)
        if not data:
            break
        start = 0
        carried = len(block)
        for end, byte in enumerate(data, 1):
            fingerprint = ((fingerprint << 1) + _GEAR[byte]) & 0xffffffff
            length = carried + end - start
            if length >= _MIN and (length >= _MAX or fingerprint & _MASK == 0):
                block.extend(data[start:end])
                yield bytes(block)
                block.clear()
                fingerprint = 0
                carried = 0
                start = end
        block.extend(data[start:])
    if block:
        yield bytes(block)


def _decode(digest, raw_size, codec, payload):
    if (not isinstance(digest, bytes) or len(digest) != 32 or type(raw_size) is not int
            or not 0 < raw_size <= _MAX or not isinstance(payload, bytes) or len(payload) > _MAX):
        raise ValueError("块记录损坏。")
    if codec == 0:
        raw = payload
    elif codec == 1:
        decoder = zlib.decompressobj()
        try:
            raw = decoder.decompress(payload, raw_size + 1)
        except zlib.error as exc:
            raise ValueError("压缩块损坏。") from exc
        if not decoder.eof or decoder.unused_data or decoder.unconsumed_tail:
            raise ValueError("压缩块长度异常。")
    else:
        raise ValueError("备份库使用了未知的块编码。")
    if len(raw) != raw_size or hashlib.sha256(raw).digest() != digest:
        raise ValueError("块的 SHA-256 校验失败。")
    return raw


def _store_block(db, raw):
    digest = hashlib.sha256(raw).digest()
    # An invalid row must not copy an arbitrarily large blob into Python.
    # The row still exists, so a rejected payload must fail verification rather
    # than being treated as a cache miss and overwritten.
    current = db.execute("""
        SELECT raw_size,codec,CASE WHEN typeof(payload)='blob' THEN
            CASE WHEN length(payload)<=? THEN payload END END
        FROM blocks WHERE digest=?""", (_MAX, digest)).fetchone()
    if current is None:
        compressed = zlib.compress(raw, 3)
        codec, payload = (1, compressed) if len(compressed) < len(raw) else (0, raw)
        _decode(digest, len(raw), codec, payload)
        db.execute("INSERT INTO blocks VALUES (?,?,?,?)", (digest, len(raw), codec, payload))
    elif _decode(digest, *current) != raw:
        raise ValueError("备份库中的块与源数据不一致。")
    return digest


def _signature(info):
    # Windows stat and fstat can expose different creation/change times.
    # The separately read handle marker compares the actual NTFS change time.
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _filename(name):
    if not isinstance(name, str):
        raise ValueError("备份文件名无效。")
    _component(name)
    return name


def import_version(library, paths, label, *, cancel=None, progress=None):
    """Publish the version and all its blocks in one durable transaction."""
    files = tuple(Path(os.path.abspath(p)) for p in paths)
    label = label.strip()
    if not files or not label or len(label) > 120:
        raise ValueError("请选择文件并填写 1–120 个字符的版本名称。")
    names = tuple(_filename(path.name) for path in files)
    if len({name.casefold() for name in names}) != len(names):
        raise ValueError("同一版本中不能有同名文件。")
    if any(name.casefold().endswith((EXTENSION, EXTENSION + "-journal",
                                     EXTENSION + "-wal", EXTENSION + "-shm")) for name in names):
        raise ValueError("不能将备份库文件导入版本。")
    version = uuid4().hex
    created = time.time_ns()
    logical = 0
    _check(cancel)
    with _database(library, write=True, create=True) as db:
        db.execute("INSERT INTO versions VALUES (?,?,?)", (version, label, created))
        for path, name in zip(files, names, strict=True):
            _check(cancel)
            before = _safe_chain(path)
            if not stat.S_ISREG(before.st_mode) or getattr(before, "st_file_attributes", 0) & (0x4000 | 0x1000):
                raise ValueError(f"请选择普通、未加密且在线的文件：{path}")
            if _extra_streams(str(path)):
                raise ValueError(f"文件带备用数据流：{path}")
            whole = hashlib.sha256()
            seen = 0
            db.execute("INSERT INTO files VALUES (?,?,?,?,?)",
                       (version, name, before.st_size, before.st_mtime_ns, b""))
            flags = (os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
                     | getattr(os, "O_NONBLOCK", 0))
            with os.fdopen(os.open(path, flags), "rb") as stream:
                opened = os.fstat(stream.fileno())
                marker = change_marker(stream.fileno(), opened)
                if _signature(before) != _signature(opened):
                    raise ValueError(f"文件打开时已变化：{path}")
                for ordinal, raw in enumerate(_blocks(stream, cancel)):
                    _check(cancel)
                    seen += len(raw)
                    if seen > before.st_size:
                        raise ValueError(f"文件大小已变化：{path}")
                    whole.update(raw)
                    key = _store_block(db, raw)
                    db.execute("INSERT INTO file_blocks VALUES (?,?,?,?)", (version, name, ordinal, key))
                    if progress:
                        progress(logical + seen)
                after = os.fstat(stream.fileno())
                if (seen != before.st_size or _signature(after) != _signature(before)
                        or after.st_ctime_ns != opened.st_ctime_ns
                        or marker != change_marker(stream.fileno(), after)
                        or _signature(_safe_chain(path)) != _signature(before) or _extra_streams(str(path))):
                    raise ValueError(f"文件在备份过程中变化：{path}")
            db.execute("UPDATE files SET digest=? WHERE version=? AND name=?", (whole.digest(), version, name))
            logical += seen
        _check(cancel)
    return Version(version, label, created, len(files), logical)


def versions(library):
    with _database(library) as db:
        return tuple(Version(*row) for row in db.execute("""
            SELECT v.id,label,created_ns,count(f.name),coalesce(sum(f.size),0)
            FROM versions v LEFT JOIN files f ON f.version=v.id
            GROUP BY v.id ORDER BY created_ns DESC, v.id"""))


def create_library(library):
    with _database(library, write=True, create=True):
        pass


def usage(library):
    with _database(library) as db:
        logical, = db.execute("SELECT coalesce(sum(size),0) FROM files").fetchone()
        unique, stored = db.execute(
            "SELECT coalesce(sum(raw_size),0),coalesce(sum(length(payload)),0) FROM blocks").fetchone()
        pages, = db.execute("PRAGMA page_count").fetchone()
        page_bytes, = db.execute("PRAGMA page_size").fetchone()
        reusable, = db.execute("PRAGMA freelist_count").fetchone()
        if os.name == "nt":
            try:
                from .cold import WindowsWof
                allocated = WindowsWof().occupied(Path(library))
            except (OSError, ValueError):
                allocated = None
        else:
            blocks = getattr(Path(library).stat(), "st_blocks", None)
            allocated = blocks * 512 if blocks is not None else None
        return Usage(logical, unique, stored, pages * page_bytes, reusable * page_bytes, allocated)


def restore_version(library, version, directory, *, cancel=None, progress=None):
    """Verify a complete version in staging before publishing any restored path."""
    parent = Path(os.path.abspath(directory))
    _directory(parent)
    restored = 0
    with _database(library) as db:
        files = tuple(db.execute("SELECT name,size,mtime_ns,digest FROM files WHERE version=? ORDER BY name",
                                 (version,)))
        if not files:
            raise ValueError("找不到此版本的文件。")
        names = {_filename(name).casefold() for name, *_ in files}
        if len(names) != len(files) or any(type(size) is not int or size < 0 for _, size, _, _ in files):
            raise ValueError("版本清单损坏。")
        if shutil.disk_usage(parent).free < sum(size for _, size, _, _ in files):
            raise OSError("恢复目录所在卷的可用空间不足。")
        with TemporaryDirectory(prefix=".wisefiles-restore-", dir=parent) as temporary:
            stage = Path(temporary) / "files"
            stage.mkdir()
            for name, size, modified, digest in files:
                _check(cancel)
                path = stage / name
                whole = hashlib.sha256()
                count = 0
                rows = db.execute("""
                    SELECT f.ordinal,f.digest,b.raw_size,b.codec,
                           CASE WHEN typeof(b.payload)='blob' THEN
                               CASE WHEN length(b.payload)<=? THEN b.payload END END
                    FROM file_blocks f LEFT JOIN blocks b ON b.digest=f.digest
                    WHERE f.version=? AND f.name=? ORDER BY f.ordinal""", (_MAX, version, name))
                with path.open("xb") as stream:
                    for expected, (ordinal, key, raw_size, codec, payload) in enumerate(rows):
                        _check(cancel)
                        if ordinal != expected:
                            raise ValueError(f"块清单不连续：{name}")
                        raw = _decode(key, raw_size, codec, payload)
                        count += len(raw)
                        if count > size:
                            raise ValueError(f"恢复数据超出文件大小：{name}")
                        whole.update(raw)
                        stream.write(raw)
                        if progress:
                            progress(restored + count)
                    if count != size or whole.digest() != digest:
                        raise ValueError(f"恢复时整文件校验失败：{name}")
                    stream.flush()
                    os.fsync(stream.fileno())
                os.utime(path, ns=(modified, modified))
                restored += count
            _check(cancel)
            _directory(parent)
            destination = parent / f"WiseFiles-恢复-{uuid4().hex}"
            if os.name == "nt":
                stage.rename(destination)  # Windows refuses to replace an existing name.
            else:
                destination.mkdir()
                try:
                    stage.rename(destination / "文件")
                    destination /= "文件"
                except OSError:
                    destination.rmdir()
                    raise
            return destination


def remove_version(library, version, *, cancel=None):
    """Atomically reclaim only blocks no longer referenced by any version."""
    with _database(library, write=True) as db:
        _check(cancel)
        if db.execute("DELETE FROM versions WHERE id=?", (version,)).rowcount != 1:
            raise ValueError("找不到此版本，请刷新备份库。")
        db.execute("DELETE FROM blocks WHERE NOT EXISTS "
                   "(SELECT 1 FROM file_blocks WHERE file_blocks.digest=blocks.digest)")
        _check(cancel)
