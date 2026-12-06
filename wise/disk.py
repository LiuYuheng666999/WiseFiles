"""Read-only file statistics and duplicate discovery. Does not delete anything."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
import hashlib
import heapq
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import tempfile
import time

from .hash_cache import HashCache, change_marker, key_for
from .work_pause import WorkPause

_TYPES = {
    "文档": "pdf doc docx odt xls xlsx ods ppt pptx odp txt rtf md csv",
    "图片": "jpg jpeg jpe png gif bmp heic webp svg tif tiff ico avif raw cr2 dng",
    "视频": "mp4 mov avi wmv mkv m4v webm mpeg mpg ts",
    "音频": "wav mp3 flac ogg opus aac m4a aiff wma",
    "压缩包": "7z zip rar tar gz bz2 xz zst tgz",
    "程序": "exe com dll sys",
    "代码": "py js ts jsx tsx cs java cpp c h hpp rs go sh ps1 bat cmd html css json xml ini toml yaml yml sql",
    "数据库": "db sqlite sqlite3 mdb accdb parquet",
    "安装包": "msi msix msp appx appxbundle deb rpm pkg apk",
    "临时文件": "tmp temp part crdownload download bak cache",
}
_CATEGORY = {ext: label for label, values in _TYPES.items() for ext in values.split()}
FILE_CATEGORIES = (*_TYPES, "未知")
_SYSTEM_NAMES = {"$recycle.bin", "system volume information"}
_REPARSE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_SYSTEM = getattr(stat, "FILE_ATTRIBUTE_SYSTEM", 0x4)
_SAMPLE_MIN_SIZE = 2 * 1024 * 1024
_SAMPLE_BYTES = 64 * 1024


def category_for(path, rules=None) -> str:
    name = os.path.basename(path).casefold()
    extension = os.path.splitext(name)[1].lstrip(".")
    label = rules.get(extension) if rules else None
    if isinstance(label, str) and label:
        return label
    if name.startswith("~$") or name.endswith("~"):
        return "临时文件"
    return _CATEGORY.get(extension, "未知")


class ScanCancelled(Exception):
    pass


@dataclass(frozen=True, slots=True)
class File:
    path: str
    size: int
    modified: float
    identity_known: bool = True


@dataclass(frozen=True, slots=True)
class DuplicateGroup:
    mode: str
    key: str
    files: tuple[File, ...]
    keep: str
    duplicate_count: int
    apparent_extra_bytes: int


@dataclass(frozen=True, slots=True)
class DirectoryMap:
    path: str
    entries: tuple[File, ...]


@dataclass(frozen=True, slots=True)
class DiskReport:
    root: str
    capacity: int | None
    free: int | None
    file_count: int
    directory_count: int
    logical_bytes: int
    unique_bytes: int
    categories: dict[str, tuple[int, int]]
    largest: list[File]
    folders: list[File]
    empty_count: int
    empty: list[File]
    temporary_count: int
    temporary: list[File]
    old_count: int
    old: list[File]
    treemap: list[File]
    skipped_count: int
    errors: list[str]
    directory_maps: dict[str, tuple[File, ...]] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class DuplicateReport:
    root: str
    mode: str
    groups: list[DuplicateGroup]
    group_count: int
    candidates: int
    skipped_count: int
    errors: list[str]
    photos_only: bool = False
    volume_only: bool = False
    candidate_bytes: int = 0
    hash_reused: int = 0
    hash_read: int = 0
    joint: bool = False
    min_size: int = 0


class _Issues:
    def __init__(self):
        self.count = 0
        self.examples: list[str] = []

    def add(self, path, reason):
        self.count += 1
        if len(self.examples) < 80:
            self.examples.append(f"{path}: {reason}")


def _cancelled(cancel):
    if isinstance(cancel, WorkPause):
        return cancel.checkpoint()
    return cancel is not None and (cancel() if callable(cancel) else cancel.is_set())


def _check(cancel):
    if _cancelled(cancel):
        raise ScanCancelled("扫描已取消")


def _link(st):
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & _REPARSE)


def _root(path):
    path = os.path.abspath(os.fspath(path))
    st = os.lstat(path)
    if _link(st) or not stat.S_ISDIR(st.st_mode):
        raise ValueError("扫描根必须是真实目录，不能是符号链接或重解析点")
    return path, st


def _scan_scope_guard(root, opened):
    """Pin the starting directory identity and knowable local volume, not a drive letter."""
    from .background_scope import volume_identity

    guid = volume_identity(root)
    error = f"扫描位置已断开或更换：{root}。请重新选择并重新扫描。"

    def verify():
        try:
            _, current = _root(root)
        except (OSError, ValueError) as exc:
            raise ValueError(error) from exc
        if (opened.st_dev != current.st_dev
                or (opened.st_ino and opened.st_ino != current.st_ino)
                or (guid is not None and volume_identity(root) != guid)):
            raise ValueError(error)
    return verify


def _walk(root, root_st, *, cancel, issues, skip=None, device_only=None, before_directory=None,
          seen_directories=None, volume=None):
    """Yield enter/file/exit events; no recursion and no directory name list."""
    stack = []
    active: set[tuple[int, int]] = set()
    def opened(path, st):
        if before_directory is not None:
            before_directory(path)
        try:
            entries = os.scandir(path)
        except OSError as exc:
            issues.add(path, exc)
            return False
        identity = (st.st_dev, st.st_ino) if st.st_ino else None
        if identity is not None:
            active.add(identity)
        stack.append([path, st, entries, identity, True])
        return True

    if not opened(root, root_st):
        raise PermissionError(issues.examples[-1])
    try:
        yield "enter", root, root_st, True
        while stack:
            _check(cancel)
            frame = stack[-1]
            try:
                item = next(frame[2])
            except (StopIteration, OSError) as exc:
                if isinstance(exc, OSError):
                    issues.add(frame[0], exc)
                    frame[4] = False
                path, st, entries, identity, complete = stack.pop()
                entries.close()
                if identity is not None:
                    active.remove(identity)
                if complete and seen_directories is not None and identity is not None:
                    seen_directories.add((volume, *identity))
                elif not complete and stack:
                    stack[-1][4] = False
                yield "exit", path, st, complete
                continue
            if skip is not None and skip(item.path):
                continue
            try:
                # DirEntry.stat on Windows can omit inode/device/link-count metadata.
                st = os.stat(item.path, follow_symlinks=False) if os.name == "nt" else item.stat(follow_symlinks=False)
            except OSError as exc:
                issues.add(item.path, exc)
                frame[4] = False
                continue
            attrs = getattr(st, "st_file_attributes", 0)
            if _link(st) or attrs & _SYSTEM or item.name.casefold() in _SYSTEM_NAMES:
                issues.add(item.path, "跳过系统项目、符号链接或重解析点")
                frame[4] = False
            elif device_only is not None and st.st_dev != device_only:
                issues.add(item.path, "跳过不同卷")
                frame[4] = False
            elif stat.S_ISDIR(st.st_mode):
                if seen_directories is not None and (volume, st.st_dev, st.st_ino) in seen_directories:
                    continue
                if st.st_ino and (st.st_dev, st.st_ino) in active:
                    issues.add(item.path, "跳过循环目录")
                    frame[4] = False
                elif opened(item.path, st):
                    yield "enter", item.path, st, True
                else:
                    frame[4] = False
            elif stat.S_ISREG(st.st_mode):
                yield "file", item.path, st, True
            else:
                issues.add(item.path, "跳过非普通文件")
                frame[4] = False
    finally:
        for _, _, entries, _, _ in stack:
            entries.close()


class _Top:
    def __init__(self, limit):
        self.limit = limit
        self.items = []

    def push(self, item, score):
        key = (score, item.path, item)
        if len(self.items) < self.limit:
            heapq.heappush(self.items, key)
        elif key[:2] > self.items[0][:2]:
            heapq.heapreplace(self.items, key)

    def result(self):
        return [f[2] for f in sorted(self.items, key=lambda f: f[:2], reverse=True)]


def analyze(root, *, cancel=None, progress=None, limit=100, old_days=365, before_directory=None) -> DiskReport:
    if not 1 <= limit <= 10_000 or old_days < 0:
        raise ValueError("无效的分析限制或天数")
    _check(cancel)
    root, root_st = _root(root)
    verify_scope = _scan_scope_guard(root, root_st)
    issues = _Issues()
    counts = defaultdict(lambda: [0, 0])
    top, dirs, empties, temp, old, tiles = [_Top(limit) for _ in range(6)]
    directory_tiles = _Top(min(20, limit))
    active_tiles = None
    cutoff = time.time() - old_days * 86400
    seen_links = set()
    frames = []
    files_n = dirs_n = empty_n = temp_n = old_n = total = unique = 0
    for event, path, st, complete in _walk(root, root_st, cancel=cancel, issues=issues, before_directory=before_directory):
        if event == "enter":
            if len(frames) == 1:
                active_tiles = _Top(min(50, limit))
            if frames:
                frames[-1][1] += 1
                dirs_n += 1
            frames.append([0, 0])
        elif event == "exit":
            size, n_items = frames.pop()
            if frames:
                entry = File(path, size, st.st_mtime)
                frames[-1][0] += size
                dirs.push(entry, size)
                if len(frames) == 2 and size:
                    active_tiles.push(entry, size)
                if len(frames) == 1:
                    if size:
                        tiles.push(entry, size)
                        children = active_tiles.result()
                        omitted = size - sum(child.size for child in children)
                        if omitted:
                            children.append(File("", omitted, 0))
                        directory_tiles.push(DirectoryMap(path, tuple(children)), size)
                    active_tiles = None
                if complete and n_items == 0:
                    empty_n += 1
                    empties.push(entry, -st.st_mtime)
        else:
            entry = File(path, st.st_size, st.st_mtime)
            size = st.st_size
            files_n += 1
            total += size
            frames[-1][0] += size
            frames[-1][1] += 1
            if st.st_nlink > 1 and st.st_ino:
                identity = st.st_dev, st.st_ino
                if identity not in seen_links:
                    unique += size
                    seen_links.add(identity)
            else:
                unique += size
            label = category_for(path)
            counts[label][0] += 1
            counts[label][1] += size
            top.push(entry, size)
            if len(frames) == 1 and size:
                tiles.push(entry, size)
            elif len(frames) == 2 and size:
                active_tiles.push(entry, size)
            if label == "临时文件":
                temp_n += 1
                temp.push(entry, size)
            if st.st_mtime < cutoff:
                old_n += 1
                old.push(entry, -st.st_mtime)
            if progress is not None and files_n % 512 == 0:
                progress(files_n)
    if progress is not None:
        progress(files_n)
    try:
        disk = shutil.disk_usage(root)
        capacity, free = disk.total, disk.free
    except OSError as exc:
        issues.add(root, exc)
        capacity = free = None
    treemap = tiles.result()
    remaining = max(0, total - sum(f.size for f in treemap))
    if remaining:
        treemap.append(File("", remaining, 0))
    _check(cancel)
    verify_scope()
    return DiskReport(
        root, capacity, free, files_n, dirs_n, total, unique,
        {k: tuple(v) for k, v in counts.items()}, top.result(), dirs.result(), empty_n, empties.result(),
        temp_n, temp.result(), old_n, old.result(), treemap, issues.count, issues.examples,
        {tile.path: tile.entries for tile in directory_tiles.result()},
    )


def _read_digest(stream, prefix, cancel, *, expected_size):
    digest = hashlib.sha256()
    # A live log can keep growing faster than we reach EOF. Read only the
    # snapshot length; _sha256 rechecks metadata before accepting the digest.
    remaining = expected_size if prefix is None else min(prefix, expected_size)
    while remaining:
        _check(cancel)
        data = stream.read(min(remaining, 1024 * 1024))
        if not data:
            raise OSError("读取时文件长度已变更")
        digest.update(data)
        remaining -= len(data)
    return digest.hexdigest()


def _sha256(path, expected, cancel, *, prefix=None, cache=None):
    def valid(st):
        return (stat.S_ISREG(st.st_mode) and not _link(st)
                and (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns) == expected)
    if not valid(os.lstat(path)):
        raise OSError("扫描后文件已变更")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb", buffering=0) as stream:
        fd = stream.fileno()
        st = os.fstat(fd)
        if not valid(st):
            raise OSError("打开时文件已变更")
        # Detect writes during a fresh hash even when the cache is disabled.
        marker = change_marker(fd, st)
        key = (key_for(expected, marker, prefix)
               if marker is not None and cache is not None and cache.db is not None else None)
        digest = cache.get(key) if key is not None else None
        hit = digest is not None
        _check(cancel)
        if not hit:
            digest = _read_digest(stream, prefix, cancel, expected_size=st.st_size)
        current = os.fstat(fd)
        if (not valid(current) or not valid(os.lstat(path))
                or (marker is not None and change_marker(fd, current) != marker)):
            raise OSError("计算或复用哈希时文件已变更")
        if cache is not None:
            if hit:
                cache.hits += 1
            else:
                cache.reads += 1
                if key is not None:
                    cache.put(key, digest)
    return digest


def _scan_root_volume(path, info):
    if os.name != "nt":
        return str(info.st_dev)
    from .archive_win_probe import _identity, _open

    try:
        with _open(path) as handle:
            return _identity(handle)[0]
    except (OSError, ValueError):
        return None


def find_duplicates(root, *, mode="hash", preferred=None, keep="newest", cancel=None, progress=None,
                    limit=100, max_group_files=250, photos_only=False, volume_only=False, exclude=(),
                    hash_cache=None, roots=None, before_directory=None, consume=None, min_size=0) -> DuplicateReport:
    """Name groups are hints only; suspected duplicates are never acted on."""
    if (mode not in {"hash", "name"} or keep not in {"newest", "shortest"}
            or (volume_only and mode != "hash") or (consume is not None and (mode != "hash" or roots is None))):
        raise ValueError("不支持的重复检测或保留规则")
    if type(min_size) is not int or min_size < 0 or (min_size and (
            mode != "hash" or consume is not None or volume_only or photos_only)):
        raise ValueError("文件大小门槛只能用于手动完全查重")
    if not 1 <= limit <= 1000 or not 2 <= max_group_files <= 5000:
        raise ValueError("无效的报告限制")
    _check(cancel)
    joint = roots is not None
    sources = []
    root_ids = set()
    for selection in roots if joint else (root,):
        path, info = _root(selection)
        volume = _scan_root_volume(path, info) if joint else str(info.st_dev)
        key = (volume, info.st_ino) if volume is not None and info.st_ino else (None, path)
        if key not in root_ids:
            sources.append((path, info, volume))
            root_ids.add(key)
    if not sources:
        raise ValueError("请至少选择一个目录")
    root = "  |  ".join(path for path, _, _ in sources)
    preferred = os.path.normcase(os.path.abspath(os.fspath(preferred))) if preferred else None
    blocked = tuple(os.path.normcase(os.path.abspath(os.fspath(p))) for p in exclude)
    if hash_cache is not None and mode == "hash":
        name = os.path.normcase(os.path.abspath(hash_cache))
        blocked += tuple(name + suffix for suffix in ("", "-journal", "-wal", "-shm"))
    def skip(path):
        name = os.path.basename(path).casefold()
        if name.startswith((".wisefiles-restore-", ".wisefiles-dedup-")) or name.endswith((
                ".wisevault", ".wisevault-journal", ".wisevault-wal", ".wisevault-shm")):
            return True
        if not blocked:
            return False
        key = os.path.normcase(os.path.abspath(path))
        for folder in blocked:
            try:
                if os.path.commonpath((key,folder)) == folder:
                    return True
            except ValueError:  # different drive
                continue
        return False

    sources = [(path, info, volume) for path, info, volume in sources if not skip(path)]
    if not sources:
        return DuplicateReport(root, mode, [], 0, 0, 0, [], photos_only, volume_only, joint=joint, min_size=min_size)
    # Write-capable consumers already verify source and vault identities before mutation.
    scopes = tuple(_scan_scope_guard(path, info) for path, info, _ in sources) if consume is None else ()
    issues = _Issues()
    with tempfile.TemporaryDirectory(prefix="wisefiles-dup-") as temp:
        db = sqlite3.connect(Path(temp) / "duplicates.db")
        cache = HashCache(hash_cache if mode == "hash" else None)
        if cancel is not None:
            db.set_progress_handler(lambda: int(_cancelled(cancel)), 10_000)
        try:
            db.executescript("""
            PRAGMA journal_mode=OFF;
            PRAGMA synchronous=OFF;
            CREATE TABLE files(path TEXT PRIMARY KEY, name TEXT, size INTEGER, mtime REAL, mtime_ns TEXT,
                device TEXT, inode TEXT, links INTEGER, preferred INTEGER, volume TEXT);
            CREATE INDEX files_size ON files(size);
            CREATE INDEX files_name ON files(name);
            CREATE TABLE hashes(path TEXT PRIMARY KEY, size INTEGER, digest TEXT);
            CREATE INDEX hashes_key ON hashes(size,digest);
            """)
            pending = []
            files_n = 0
            seen_directories = set()

            def walk_sources():
                for path, info, volume in sorted(sources, key=lambda item: len(Path(item[0]).parts)):
                    seen = seen_directories if joint and volume is not None else None
                    if seen is not None and (volume, info.st_dev, info.st_ino) in seen:
                        continue
                    for event, item_path, st, complete in _walk(
                            path, info, cancel=cancel, issues=issues, skip=skip,
                            device_only=info.st_dev if volume_only else None,
                            before_directory=before_directory, seen_directories=seen, volume=volume):
                        actual_volume = volume if st.st_dev == info.st_dev else _scan_root_volume(item_path, st)
                        yield event, item_path, st, actual_volume

            for event, path, st, volume in walk_sources():
                if event != "file":
                    continue
                # Unknown identity or an already shared file is not provably reclaimable.
                if volume_only and (not st.st_ino or st.st_nlink != 1 or st.st_size <= 0):
                    continue
                if consume is not None and (volume is None or not st.st_ino or st.st_nlink != 1 or st.st_size <= 0):
                    continue
                if st.st_size < min_size:
                    continue
                if photos_only and category_for(path) != "图片":
                    continue
                files_n += 1
                try:
                    path.encode("utf-8")
                except UnicodeEncodeError:
                    issues.add(path, "路径包含无法保存至 SQLite 的字符")
                    continue
                p = os.path.normcase(path)
                try:
                    is_preferred = preferred is not None and os.path.commonpath([p, preferred]) == preferred
                except ValueError:
                    is_preferred = False
                pending.append((path, os.path.basename(path).casefold(), st.st_size, st.st_mtime, str(st.st_mtime_ns),
                                str(st.st_dev), str(st.st_ino), st.st_nlink, int(is_preferred), volume))
                if len(pending) >= 1024:
                    db.executemany("INSERT OR IGNORE INTO files VALUES (?,?,?,?,?,?,?,?,?,?)", pending)
                    pending.clear()
                    if progress:
                        progress(files_n)
            db.executemany("INSERT OR IGNORE INTO files VALUES (?,?,?,?,?,?,?,?,?,?)", pending)
            # Keep physically linked aliases together even when paths are in different folders.
            if mode == "hash":
                aliases = "1" if joint else "f.links>1"
                db.executescript(f"""
                CREATE INDEX file_identity ON files(volume,inode);
                DELETE FROM files AS f WHERE {aliases} AND inode!='0' AND EXISTS (
                    SELECT 1 FROM files AS g WHERE f.volume=g.volume AND f.inode=g.inode
                    AND (g.preferred>f.preferred OR (g.preferred=f.preferred
                    AND (length(g.path)<length(f.path) OR (length(g.path)=length(f.path) AND g.path<f.path))))
                );
                CREATE TABLE samples(path TEXT PRIMARY KEY, size INTEGER, digest TEXT);
                CREATE INDEX samples_key ON samples(size,digest);
                """)
                candidates, checked = 0, 0
                same_size = "size IN (SELECT size FROM files GROUP BY size HAVING count(*)>1)"
                for prefix, table, condition in (
                    (_SAMPLE_BYTES, "samples", f"size>=? AND {same_size}"),
                    (None, "hashes", f"(size<? AND {same_size}) OR path IN ("
                     "SELECT path FROM samples WHERE (size,digest) IN ("
                     "SELECT size,digest FROM samples GROUP BY size,digest HAVING count(*)>1))"),
                ):
                    rows = db.execute(
                        f"SELECT path,size,mtime_ns,device,inode FROM files WHERE {condition} ORDER BY size",
                        (_SAMPLE_MIN_SIZE,))
                    for path, size, mtime, device, inode in rows:
                        _check(cancel)
                        checked += 1
                        if prefix is not None or size < _SAMPLE_MIN_SIZE:
                            candidates += 1
                        try:
                            if before_directory is not None:
                                before_directory(path)
                            digest = _sha256(path, (int(device), int(inode), size, int(mtime)),
                                             cancel, prefix=prefix, cache=cache)
                        except OSError as exc:
                            issues.add(path, exc)
                        else:
                            db.execute(f"INSERT INTO {table} VALUES (?,?,?)", (path, size, digest))
                        if progress and checked % 32 == 0:
                            progress(files_n + checked)
                groups = db.execute("""SELECT hashes.size,digest,count(*) AS n,
                    count(CASE WHEN files.inode!='0' THEN files.volume END)
                    FROM hashes JOIN files USING(path) GROUP BY hashes.size,digest
                    HAVING n>1 ORDER BY hashes.size*(n-1) DESC,digest""")
            else:
                candidates = files_n
                groups = db.execute("""SELECT 0,name,count(*) AS n,0 FROM files GROUP BY name
                    HAVING n>1 ORDER BY n DESC,name""")
            # Do not allow user-controlled text to become SQL syntax.
            sort = "mtime DESC,length(path),path" if keep == "newest" else "length(path),mtime DESC,path"
            order = "preferred DESC," + sort
            out = []
            group_count = 0
            candidate_bytes = 0
            for size, key, count, known in groups:
                _check(cancel)
                group_count += 1
                if consume is not None:
                    paths = db.execute(f"""SELECT path FROM files WHERE path IN
                        (SELECT path FROM hashes WHERE size=? AND digest=?) ORDER BY {order}""",
                        (size, key))
                    consume(key, size, (row[0] for row in paths))
                    continue
                if volume_only:
                    candidate_bytes += size * (count - 1)
                if len(out) == limit:
                    continue
                if mode == "hash":
                    members = db.execute(f"""SELECT path,size,mtime,volume IS NOT NULL AND inode!='0' FROM files WHERE path IN
                        (SELECT path FROM hashes WHERE size=? AND digest=?) ORDER BY {order} LIMIT ?""",
                        (size, key, max_group_files))
                else:
                    members = db.execute(f"""SELECT path,size,mtime,0 FROM files WHERE name=?
                        ORDER BY {order} LIMIT ?""", (key, max_group_files))
                shown = tuple(File(path, n, mtime, bool(known_id)) for path, n, mtime, known_id in members)
                out.append(DuplicateGroup(
                    mode, key, shown, shown[0].path, count, size * max(0, (known if joint else count) - 1)
                    if mode == "hash" else 0
                ))
            if progress:
                progress(files_n + checked if mode == "hash" else files_n)
            _check(cancel)
            for verify_scope in scopes:
                verify_scope()
            return DuplicateReport(root, mode, out, group_count, candidates, issues.count, issues.examples,
                                   photos_only, volume_only, candidate_bytes, cache.hits, cache.reads, joint, min_size)
        except sqlite3.OperationalError:
            _check(cancel)
            raise
        finally:
            cache.close()
            db.close()


def _history_db(db_path):
    target = Path(db_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    return sqlite3.connect(target, timeout=3.0)


def record_sample(db_path, report: DiskReport, *, timestamp=None, limit=500):
    """Store completed observations only; at most one sample per hour per root."""
    if not 1 <= limit <= 10000:
        raise ValueError("无效的历史记录限制")
    stamp = float(time.time() if timestamp is None else timestamp)
    root = os.path.normcase(report.root)
    db = _history_db(db_path)
    try:
        with db:
            db.execute("""CREATE TABLE IF NOT EXISTS samples (
                root TEXT, bucket INTEGER, timestamp REAL, scope_bytes INTEGER, volume_used INTEGER,
                PRIMARY KEY(root,bucket))""")
            used = None if report.capacity is None or report.free is None else report.capacity - report.free
            db.execute("INSERT OR REPLACE INTO samples VALUES (?,?,?,?,?)",
                       (root, int(stamp // 3600), stamp, report.logical_bytes, used))
            db.execute("""DELETE FROM samples WHERE rowid IN (
                SELECT rowid FROM samples ORDER BY timestamp DESC,rowid DESC LIMIT -1 OFFSET ?)""", (limit,))
    finally:
        db.close()


def load_history(db_path, root) -> list[tuple[float, int, int | None]]:
    target = Path(db_path)
    if not target.is_file():
        return []
    db = _history_db(target)
    try:
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='samples'").fetchone() is None:
            return []
        return db.execute("""SELECT timestamp,scope_bytes,volume_used FROM samples
            WHERE root=? ORDER BY timestamp""", (os.path.normcase(os.path.abspath(os.fspath(root))),)).fetchall()
    finally:
        db.close()


def tile_layout(entries, width, height):
    """Return area-proportional rectangles, bisecting along the longest axis."""
    if width <= 0 or height <= 0:
        return []
    entries = [f for f in entries if f.size > 0]
    if not entries:
        return []
    result = []
    stack = [(entries, 0.0, 0.0, width, height)]
    while stack:
        group, x, y, w, h = stack.pop()
        if len(group) == 1:
            result.append((group[0], x, y, w, h))
            continue
        total = sum(f.size for f in group)
        n, first = 1, group[0].size
        while n < len(group) - 1 and abs(total - 2 * (first + group[n].size)) < abs(total - 2 * first):
            first += group[n].size
            n += 1
        ratio = first / total
        if w >= h:
            step = w * ratio
            stack.extend(((group[n:], x + step, y, w - step, h), (group[:n], x, y, step, h)))
        else:
            step = h * ratio
            stack.extend(((group[n:], x, y + step, w, h - step), (group[:n], x, y, w, step)))
    return result


def verified_recycle_paths(groups, chosen, *, cancel=None, progress=None) -> list[str]:
    """Validate a duplicate transfer request; never alter the filesystem.

    The proposed keeper is always excluded, and must still contain the same data.
    The receiver must independently ask for consent before sending any files to trash.
    """
    remaining = set(chosen)
    if not remaining:
        raise ValueError("请选择同内容组中的非保留项")
    result = []
    checked = 0

    def verify(entry, digest):
        nonlocal checked
        _check(cancel)
        st = os.lstat(entry.path)
        if not stat.S_ISREG(st.st_mode) or _link(st) or st.st_size != entry.size:
            raise OSError(f"文件已变更，请重新扫描：{entry.path}")
        identity = (st.st_dev, st.st_ino)
        expected = (*identity, st.st_size, st.st_mtime_ns)
        if _sha256(entry.path, expected, cancel) != digest:
            raise ValueError(f"文件内容已变更，请重新扫描：{entry.path}")
        checked += 1
        if progress:
            progress(checked)
        return identity

    for group in groups:
        selected = [file for file in group.files if file.path in remaining]
        if not selected:
            continue
        if group.mode != "hash" or any(f.path == group.keep for f in selected):
            raise ValueError("只能选择同内容组中不建议保留的项目")
        keeper = next((f for f in group.files if f.path == group.keep), None)
        if keeper is None:
            raise ValueError("找不到当前组的保留文件")
        survivor = verify(keeper, group.key)
        for file in selected:
            alias = verify(file, group.key)
            if survivor == alias and survivor[1]:
                raise ValueError(f"项目与保留文件现为同一个物理文件：{file.path}")
            result.append(file.path)
            remaining.remove(file.path)
    if remaining:
        raise ValueError("所选项目不属于当前结果，请重新扫描")
    return result


def _extra_streams(path):
    """Return named NTFS streams, or fail when enumeration is inconclusive."""
    if os.name != "nt":
        return ()
    import ctypes as c
    from ctypes import wintypes as w

    class StreamData(c.Structure):
        _fields_ = [("size", c.c_longlong), ("name", w.WCHAR * 296)]

    dll = c.WinDLL("kernel32", use_last_error=True)
    first = dll.FindFirstStreamW
    first.argtypes = (w.LPCWSTR, c.c_int, c.POINTER(StreamData), w.DWORD)
    first.restype = w.HANDLE
    following = dll.FindNextStreamW
    following.argtypes = (w.HANDLE, c.POINTER(StreamData))
    following.restype = w.BOOL
    close = dll.FindClose
    close.argtypes = (w.HANDLE,)
    close.restype = w.BOOL
    path = os.path.abspath(path)
    if not path.startswith("\\\\?\\"):
        path = "\\\\?\\UNC\\" + path[2:] if path.startswith("\\\\") else "\\\\?\\" + path
    data = StreamData()
    handle = first(path, 0, c.byref(data), 0)
    if handle == c.c_void_p(-1).value:
        error = c.get_last_error()
        if error == 38:  # ERROR_HANDLE_EOF
            return ()
        raise c.WinError(error)
    extra = []
    try:
        while True:
            if data.name != "::$DATA":
                extra.append(data.name)
            if not following(handle, c.byref(data)):
                error = c.get_last_error()
                if error != 38:
                    raise c.WinError(error)
                return tuple(extra)
    finally:
        close(handle)


def _duplicate_snapshot(path, size):
    from .batch import _safe_chain

    def identity(st):
        if not stat.S_ISREG(st.st_mode) or _link(st) or not st.st_ino or st.st_size != size:
            raise OSError(f"文件身份已变更：{path}")
        return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns

    expected = identity(_safe_chain(Path(path)))
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb", buffering=0) as stream:
        current = os.fstat(stream.fileno())
        if identity(current) != expected or identity(os.lstat(path)) != expected:
            raise OSError(f"打开时文件身份已变更：{path}")
        return expected, change_marker(stream.fileno(), current)


@dataclass(frozen=True)
class DuplicateRecycleEntry:
    keeper: File
    copy: File
    digest: str


def plan_duplicate_recycle(groups, chosen):
    remaining = set(chosen)
    plan = {}
    for group in groups:
        for entry in group.files:
            if entry.path not in remaining:
                continue
            keeper = next((file for file in group.files if file.path == group.keep), None)
            if group.mode != "hash" or keeper is None or entry.path == keeper.path:
                raise ValueError("请选择主内容相同组中的非保留项")
            plan[os.path.normcase(entry.path)] = DuplicateRecycleEntry(keeper, entry, group.key)
            remaining.remove(entry.path)
    if remaining or not plan:
        raise ValueError("请选择当前结果中的副本")
    return plan


def duplicate_recycle_verifier(plan, cancel):
    """Hash on first use, then check both identities just before Shell receives the path."""
    verified = {}
    keepers = {}

    def full(entry, digest, snapshot):
        if (_sha256(entry.path, snapshot[0], cancel) != digest
                or _duplicate_snapshot(entry.path, entry.size) != snapshot):
            raise ValueError(f"文件内容已变更，请重新扫描：{entry.path}")

    def verify(path, info):
        if _cancelled(cancel):
            raise ValueError("已取消，保留未处理的文件")
        key = os.path.normcase(os.fspath(path))
        entry = plan[key]
        keep = _duplicate_snapshot(entry.keeper.path, entry.keeper.size)
        copy = _duplicate_snapshot(entry.copy.path, entry.copy.size)
        if copy[0] != (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns):
            raise ValueError(f"副本身份已变更：{path}")
        if keep[0][:2] == copy[0][:2]:
            raise ValueError(f"副本与保留件现为同一个物理文件：{path}")
        if key not in verified:
            keeper_key = (entry.keeper.path, entry.digest)
            if keeper_key in keepers and keepers[keeper_key] != keep:
                raise ValueError(f"保留件已变更：{entry.keeper.path}")
            if keeper_key not in keepers or keep[1] is None:
                full(entry.keeper, entry.digest, keep)
                keepers[keeper_key] = keep
            full(entry.copy, entry.digest, copy)
            verified[key] = keep, copy
        else:
            if verified[key] != (keep, copy):
                raise ValueError(f"副本或保留件已变更：{path}")
            if keep[1] is None:
                full(entry.keeper, entry.digest, keep)
            if copy[1] is None:
                full(entry.copy, entry.digest, copy)
        if _extra_streams(entry.copy.path):
            raise ValueError(f"副本含 NTFS 备用数据流，已保留原文件：{path}")
        if (_duplicate_snapshot(entry.keeper.path, entry.keeper.size) != keep
                or _duplicate_snapshot(entry.copy.path, entry.copy.size) != copy):
            raise ValueError(f"核对附加数据时文件已变更：{path}")
        if _cancelled(cancel):
            raise ValueError("已取消，保留未处理的文件")

    return verify
