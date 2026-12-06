"""Local metadata index, with atomic scans and optional native change monitoring."""
from __future__ import annotations

from contextlib import contextmanager
import json
import logging
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import threading
import time
from typing import Callable, Iterable

from .search_presets import folder_names

_LOG = logging.getLogger(__name__)
_SYSTEM_NAMES = {"$recycle.bin", "system volume information"}
_SORT = {"name": "name_key", "size": "size", "mtime": "mtime", "ctime": "ctime",
         "path": "path_key", "ext": "ext", "modified": "mtime", "created": "ctime",
         "kind": "kind"}
_CATEGORIES = {
    "document": "txt md pdf doc docx odt rtf csv xls xlsx ppt pptx epub",
    "image": "jpg jpeg png gif webp bmp tif tiff svg heic ico avif",
    "video": "mp4 mov avi mkv webm m4v wmv mpg mpeg",
    "audio": "mp3 wav aac ogg flac m4a opus wma",
    "archive": "zip 7z rar tar gz xz bz2 cab",
    "installer": "msi msix msp apk deb rpm",
    "program": "exe com scr bat cmd appimage dll",
    "code": "py cs c cpp h hpp js jsx ts tsx rs go java ps1 sh json xml yaml yml html css sql",
    "database": "sqlite sqlite3 db db3 mdb accdb",
    "temporary": "tmp temp bak part crdownload",
}
_EXT_KIND = {ext: kind for kind, exts in _CATEGORIES.items() for ext in exts.split()}
_KIND_ALIASES = {
    "目录": "folder", "文件夹": "folder", "dir": "folder", "文档": "document",
    "图片": "image", "视频": "video", "音频": "audio", "压缩包": "archive",
    "安装包": "installer", "程序": "program", "代码": "code", "数据库": "database",
    "临时文件": "temporary", "未知": "unknown", "文件": "file",
}
_FIELDS = ("root_id,path_key,path,name,name_key,size,mtime,ctime,is_dir,ext,kind")
_CREATE_COLUMNS = """
root_id INTEGER NOT NULL, path_key TEXT NOT NULL, path TEXT NOT NULL, name TEXT NOT NULL,
name_key TEXT NOT NULL, size INTEGER NOT NULL, mtime REAL NOT NULL, ctime REAL NOT NULL,
is_dir INTEGER NOT NULL, ext TEXT NOT NULL, kind TEXT NOT NULL
"""
_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS roots (
    id INTEGER PRIMARY KEY, path TEXT NOT NULL, path_key TEXT UNIQUE NOT NULL,
    exclusions TEXT NOT NULL, ignored_system INTEGER NOT NULL, scanned REAL);
CREATE TABLE IF NOT EXISTS entries (
    id INTEGER PRIMARY KEY, {_CREATE_COLUMNS},
    UNIQUE(root_id,path_key), FOREIGN KEY(root_id) REFERENCES roots(id) ON DELETE CASCADE);
CREATE INDEX IF NOT EXISTS entries_global_path ON entries(path_key);
CREATE INDEX IF NOT EXISTS entries_name ON entries(name_key,path_key);
CREATE INDEX IF NOT EXISTS entries_size ON entries(size,path_key);
CREATE INDEX IF NOT EXISTS entries_ext ON entries(ext,name_key);
CREATE INDEX IF NOT EXISTS entries_kind ON entries(kind,name_key);
CREATE INDEX IF NOT EXISTS entries_modified ON entries(mtime,path_key);
CREATE INDEX IF NOT EXISTS entries_created ON entries(ctime,path_key);
PRAGMA user_version=1;
"""
_FTS = """
CREATE VIRTUAL TABLE IF NOT EXISTS names_fts USING fts5(
    name_key, content='entries', content_rowid='id', tokenize='trigram case_sensitive 1');
CREATE TRIGGER IF NOT EXISTS names_i AFTER INSERT ON entries BEGIN
    INSERT INTO names_fts(rowid,name_key) VALUES(new.id,new.name_key);
END;
CREATE TRIGGER IF NOT EXISTS names_d AFTER DELETE ON entries BEGIN
    INSERT INTO names_fts(names_fts,rowid,name_key) VALUES('delete',old.id,old.name_key);
END;
CREATE TRIGGER IF NOT EXISTS names_u AFTER UPDATE OF name_key ON entries
WHEN new.name_key != old.name_key BEGIN
    INSERT INTO names_fts(names_fts,rowid,name_key) VALUES('delete',old.id,old.name_key);
    INSERT INTO names_fts(rowid,name_key) VALUES(new.id,new.name_key);
END;
"""
_PROJECTION = "path,name,size,mtime,ctime,is_dir,ext,kind"


def _absolute(path) -> str:
    return os.path.normpath(os.path.abspath(os.fspath(path)))


def _key(path: str) -> str:
    return os.path.normcase(path)


def _bounds(path_key: str) -> tuple[str, str]:
    # A separator followed by any Unicode sequence is less than the next ASCII
    # character after that separator. Works for drive roots and POSIX/UNC roots.
    low = path_key.rstrip(os.sep) + os.sep
    return low, low[:-1] + chr(ord(os.sep) + 1)


def _inside(path_key: str, root_key: str) -> bool:
    return path_key == root_key or path_key.startswith(_bounds(root_key)[0])


def _excluded(path_key: str, exclusions: tuple[str, ...]) -> bool:
    return any(_inside(path_key, x) for x in exclusions)


def _normalize_exclusions(root: str, exclude: Iterable) -> tuple[str, ...]:
    if isinstance(exclude, (str, os.PathLike)):
        exclude = (exclude,)
    root_key = _key(root)
    result = set()
    for item in exclude:
        key = _key(_absolute(os.path.join(root, os.fspath(item))))
        if key != root_key and _inside(key, root_key):
            result.add(key)
    return tuple(sorted(result))


def _stat_kind(info) -> tuple[bool, bool]:
    attrs = getattr(info, "st_file_attributes", 0)
    linked = bool(attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))
    linked = linked or stat.S_ISLNK(info.st_mode)
    return stat.S_ISDIR(info.st_mode), linked


def _cancelled(cancel) -> bool:
    if cancel is None:
        return False
    return bool(cancel() if callable(cancel) else cancel.is_set())


class Index:
    """Thread-safe index facade. Each call uses its own SQLite connection."""

    def __init__(self, db_path):
        self.db_path = _absolute(db_path)
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._write = threading.RLock()
        self._paused = threading.Event()
        self._own_files = {_key(self.db_path + suffix) for suffix in ("", "-wal", "-shm", "-journal")}
        with self._connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            if (version := db.execute("PRAGMA user_version").fetchone()[0]) not in (0, 1):
                raise ValueError(f"不支持的索引数据库版本：{version}")
            db.executescript(_SCHEMA)
            existed = db.execute(
                "SELECT count(*) FROM sqlite_master WHERE type='trigger' "
                "AND name IN ('names_i','names_d','names_u')"
            ).fetchone()[0] == 3
            try:
                # Probe first because IF NOT EXISTS can succeed without loading
                # an already present virtual table on another SQLite build.
                db.execute("CREATE VIRTUAL TABLE temp.fts_probe USING fts5("
                           "name, tokenize='trigram case_sensitive 1')")
                db.execute("DROP TABLE temp.fts_probe")
                db.executescript(_FTS)
            except sqlite3.OperationalError as exc:
                if ("no such module" not in str(exc)) and ("no such tokenizer" not in str(exc)):
                    raise
                db.executescript("DROP TRIGGER IF EXISTS names_i; DROP TRIGGER IF EXISTS names_d; "
                                 "DROP TRIGGER IF EXISTS names_u;")
                self.fts_available = False
            else:
                self.fts_available = True
                if not existed:
                    db.execute("INSERT INTO names_fts(names_fts) VALUES('rebuild')")

    @contextmanager
    def _connect(self):
        db = sqlite3.connect(self.db_path, timeout=30)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA synchronous=NORMAL")
            db.execute("PRAGMA temp_store=FILE")
            with db:
                yield db
        finally:
            db.close()

    @property
    def paused(self):
        return self._paused.is_set()

    def pause(self):
        self._paused.set()

    def resume(self):
        self._paused.clear()

    def _checkpoint(self, cancel):
        while self._paused.wait(0):
            if _cancelled(cancel):
                return False
            time.sleep(0.08)
        return not _cancelled(cancel)

    def roots(self) -> list[dict]:
        with self._connect() as db:
            return [{
                "path": row["path"], "exclude": tuple(json.loads(row["exclusions"])),
                "ignored_system": bool(row["ignored_system"]), "scanned": row["scanned"],
            } for row in db.execute("SELECT * FROM roots ORDER BY path_key")]

    def stats(self) -> dict:
        with self._connect() as db:
            total, files = db.execute(
                "SELECT count(*),coalesce(sum(NOT is_dir),0) FROM entries"
            ).fetchone()
            nroots = db.execute("SELECT count(*) FROM roots").fetchone()[0]
        return {"entries": total, "files": files, "folders": total-files, "root_count": nroots,
                "fts": self.fts_available, "paused": self.paused}

    def remove_root(self, root) -> bool:
        with self._write, self._connect() as db:
            return bool(db.execute("DELETE FROM roots WHERE path_key=?", (_key(_absolute(root)),)).rowcount)

    def rebuild(self, root=None, *, cancel=None, progress=None) -> list[dict]:
        wanted = _key(_absolute(root)) if root is not None else None
        roots = [x for x in self.roots() if wanted is None or _key(x["path"]) == wanted]
        if not roots and root is not None:
            return [self.scan(root, cancel=cancel, progress=progress)]
        reports = []
        for config in roots:
            if _cancelled(cancel):
                break
            reports.append(self.scan(config["path"], exclude=config["exclude"],
                                     ignored_system=config["ignored_system"],
                                     cancel=cancel, progress=progress))
        return reports

    @staticmethod
    def preserve_damaged_database(db_path):
        """Explicitly move a damaged cache aside. Stop all readers/watchers first."""
        db_path = Path(_absolute(db_path))
        suffix = ".damaged-" + str(time.time_ns())
        backup = db_path.with_name(db_path.name + suffix)
        for extra in ("", "-wal", "-shm", "-journal"):
            source = Path(str(db_path) + extra)
            if source.exists():
                shutil.move(source, str(backup) + extra)
        return backup

    def _skip(self, path: str, info, exclusions, system) -> bool:
        if _key(path) in self._own_files or _excluded(_key(path), exclusions):
            return True
        if not system:
            return False
        attrs = getattr(info, "st_file_attributes", 0)
        return (os.path.basename(path).casefold() in _SYSTEM_NAMES
                or bool(attrs & getattr(stat, "FILE_ATTRIBUTE_SYSTEM", 4)))

    @staticmethod
    def _row(root_id: int, path: str, is_dir: bool, info):
        name = os.path.basename(path) or path
        ext = "" if is_dir else os.path.splitext(name)[1][1:].casefold()
        return (root_id, _key(path), path, name, name.casefold(), 0 if is_dir else info.st_size,
                info.st_mtime, getattr(info, "st_birthtime", info.st_ctime), int(is_dir), ext,
                "folder" if is_dir else _EXT_KIND.get(ext, "unknown"))

    @staticmethod
    def _prepare_staging(db):
        db.execute(f"CREATE TEMP TABLE pending ({_CREATE_COLUMNS}, PRIMARY KEY(path_key)) WITHOUT ROWID")
        db.execute("CREATE TEMP TABLE failed (path_key TEXT PRIMARY KEY) WITHOUT ROWID")

    def _stage(self, db, root_id, start, root, exclusions, system, cancel, progress):
        issues: list[tuple[str, str]] = []
        error_count = 0
        count = 0
        pending = []
        stopped = False
        failure_batch = []

        def issue(path, exc):
            nonlocal error_count
            error_count += 1
            key = _key(path)
            try:
                key.encode()
            except UnicodeEncodeError:
                key = _key(os.path.dirname(path))
            failure_batch.append((key,))
            if len(failure_batch) >= 512:
                flush_issues()
            if len(issues) < 50:
                issues.append((path, str(exc)))

        def flush_issues():
            if failure_batch:
                db.executemany("INSERT OR IGNORE INTO failed VALUES(?)", failure_batch)
                failure_batch.clear()

        def visit(path, info):
            nonlocal count
            directory, linked = _stat_kind(info)
            if linked or self._skip(path, info, exclusions, system):
                return False
            if not directory and not stat.S_ISREG(info.st_mode):
                return False
            if path != root:
                try:
                    path.encode()
                except UnicodeEncodeError as exc:
                    issue(path, exc)
                    return False
                pending.append(self._row(root_id, path, directory, info))
                count += 1
                if len(pending) >= 1024:
                    flush()
                    if progress:
                        progress(count)
            return directory

        def flush():
            if pending:
                db.executemany(f"INSERT INTO pending({_FIELDS}) VALUES({','.join('?' for _ in range(11))})", pending)
                pending.clear()

        def descendants(path):
            # Open only one directory iterator at a time; queue remaining
            # directories. Do not open any directories flagged as reparse points.
            try:
                info = os.stat(path, follow_symlinks=False)
            except FileNotFoundError:
                if path == root:
                    raise
                return
            except OSError as exc:
                if path == root:
                    raise
                issue(path, exc)
                return
            if path == root and _stat_kind(info) != (True, False):
                raise ValueError("索引根路径必须是实际目录，不能是链接或重解析点")
            if not visit(path, info):
                return
            work = [path]
            nonlocal stopped
            checkpoints = 0
            while work:
                if not self._checkpoint(cancel):
                    stopped = True
                    return
                folder = work.pop()
                try:
                    # A directory may have been replaced between queuing and reading.
                    if _stat_kind(os.stat(folder, follow_symlinks=False)) != (True, False):
                        continue
                    with os.scandir(folder) as listing:
                        for entry in listing:
                            checkpoints += 1
                            if checkpoints % 128 == 0 and not self._checkpoint(cancel):
                                stopped = True
                                return
                            try:
                                follow = visit(entry.path, entry.stat(follow_symlinks=False))
                            except FileNotFoundError:
                                continue
                            except OSError as exc:
                                issue(entry.path, exc)
                                continue
                            if follow:
                                work.append(entry.path)
                except OSError as exc:
                    if folder == root and folder == start:
                        raise
                    issue(folder, exc)

        if self._checkpoint(cancel):
            descendants(start)
        else:
            stopped = True
        flush()
        flush_issues()
        if progress:
            progress(count)
        return count, stopped or _cancelled(cancel), issues, error_count

    @staticmethod
    def _publish(db, root_id, start, path_root, failures):
        keys = ("path", "name", "name_key", "size", "mtime", "ctime", "is_dir", "ext", "kind")
        updates = ",".join(f"{key}=excluded.{key}" for key in keys)
        changed = " OR ".join(f"entries.{key}!=excluded.{key}" for key in keys)
        db.execute(f"""INSERT INTO entries({_FIELDS}) SELECT {_FIELDS} FROM temp.pending WHERE 1
                       ON CONFLICT(root_id,path_key) DO UPDATE SET {updates} WHERE {changed}""")
        protection = ""
        if failures:
            protection = """AND NOT EXISTS (
                SELECT 1 FROM temp.failed AS f
                WHERE entries.path_key=f.path_key
                   OR substr(entries.path_key,1,length(f.path_key)+1)=f.path_key||?
            )"""
        guards = ("AND NOT EXISTS (SELECT 1 FROM temp.pending p "
                  "WHERE p.path_key=entries.path_key) " + protection)
        return Index._delete_scope(
            db, root_id, start, path_root, guards, (os.sep,) if failures else ())

    @staticmethod
    def _delete_scope(db, root_id, start, path_root, guards="", guard_args=()):
        base = "DELETE FROM entries WHERE root_id=? AND"
        if start == path_root:
            return db.execute(f"{base} 1 {guards}", (root_id, *guard_args)).rowcount
        # Separate exact and range predicates so the composite B-tree is used for
        # both. OR here can turn a single change into a full-root SQLite scan.
        key = _key(start)
        low, high = _bounds(key)
        exact = db.execute(
            f"{base} path_key=? {guards}", (root_id, key, *guard_args)).rowcount
        return exact + db.execute(f"{base} path_key>=? AND path_key<? {guards}",
                                  (root_id, low, high, *guard_args)).rowcount

    def scan(self, root, *, exclude=(), ignored_system=True, cancel=None, progress=None) -> dict:
        """Snapshot an explicitly selected root. Existing data survives interruption."""
        root = _absolute(root)
        root_key = _key(root)
        exclusions = _normalize_exclusions(root, exclude)
        with self._write, self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            for registered in db.execute("SELECT path,path_key FROM roots"):
                other = registered["path_key"]
                if other != root_key and (_inside(root_key, other) or _inside(other, root_key)):
                    raise ValueError(f"索引范围与已添加目录重叠：{registered['path']}")
            db.execute("INSERT INTO roots(path,path_key,exclusions,ignored_system) VALUES(?,?,?,?) "
                       "ON CONFLICT(path_key) DO NOTHING",
                       (root, root_key, json.dumps(exclusions, ensure_ascii=False), int(ignored_system)))
            root_id = db.execute("SELECT id FROM roots WHERE path_key=?", (root_key,)).fetchone()[0]
            self._prepare_staging(db)
            count, stopped, issues, errors = self._stage(
                db, root_id, root, root, exclusions, ignored_system, cancel, progress)
            deleted = 0
            if stopped:
                db.rollback()
            else:
                deleted = self._publish(db, root_id, root, root, errors)
                db.execute("UPDATE roots SET path=?,exclusions=?,ignored_system=?,scanned=? WHERE id=?",
                           (root, json.dumps(exclusions, ensure_ascii=False), int(ignored_system),
                            time.time(), root_id))
                if _cancelled(cancel):
                    stopped, deleted = True, 0
                    db.rollback()
        return {"root": root, "count": count, "indexed": count, "deleted": deleted,
                "cancelled": stopped, "errors": issues, "error_count": errors, "incremental": False}

    @staticmethod
    def _safe_parents(root, path):
        """Reject subtrees whose ancestors have become symlinks or reparse points."""
        current = os.path.dirname(path)
        while _key(current) != _key(root):
            try:
                if _stat_kind(os.stat(current, follow_symlinks=False)) != (True, False):
                    return False
            except FileNotFoundError:
                return False
            parent = os.path.dirname(current)
            if parent == current:
                return False
            current = parent
        return True

    def apply_changes(self, root, paths, *, cancel=None) -> dict:
        """Reconcile only changed files/subtrees (both sides of a rename)."""
        root = _absolute(root)
        root_key = _key(root)
        normalized_paths = map(_absolute, paths)
        paths = {path for path in normalized_paths if _inside(_key(path), root_key)}
        deleted, count, errors, issues = 0, 0, 0, []
        with self._write, self._connect() as db:
            config = db.execute("SELECT * FROM roots WHERE path_key=?", (root_key,)).fetchone()
            if not config:
                raise ValueError("先为该目录完成初始扫描")
            exclusions = tuple(json.loads(config["exclusions"]))
            system = bool(config["ignored_system"])
            if root_key in {_key(p) for p in paths}:
                return self.scan(root, exclude=exclusions, ignored_system=system, cancel=cancel)
            if _stat_kind(os.stat(root, follow_symlinks=False)) != (True, False):
                raise ValueError("索引根不可访问；保留原索引")
            db.execute("BEGIN IMMEDIATE")
            self._prepare_staging(db)
            processed = set()
            stopped = False
            for path in sorted(paths, key=lambda p: (p.count(os.sep), _key(p))):
                path_key = _key(path)
                if any(parent in processed for parent in _ancestor_keys(path_key, root_key)):
                    continue
                if not self._checkpoint(cancel):
                    stopped = True
                    break
                processed.add(path_key)
                if not self._safe_parents(root, path):
                    deleted += self._delete_scope(db, config["id"], path, root)
                    continue
                n, stopped, path_issues, path_errors = self._stage(
                    db, config["id"], path, root, exclusions, system, cancel, None)
                if stopped:
                    break
                count += n
                errors += path_errors
                issues.extend(path_issues[:max(0, 50-len(issues))])
                deleted += self._publish(db, config["id"], path, root, path_errors)
                db.execute("DELETE FROM temp.pending")
                db.execute("DELETE FROM temp.failed")
            if stopped or _cancelled(cancel):
                stopped, deleted = True, 0
                db.rollback()
        return {"root": root, "count": count, "indexed": count, "deleted": deleted,
                "cancelled": stopped, "errors": issues, "error_count": errors, "incremental": True}

    def search(self, query="", *, ext=None, min_size=None, max_size=None,
               modified_before=None, modified_after=None, created_before=None,
               created_after=None, directory=None, kind=None, sort="name",
               descending=False, limit=250, offset=0, exclude_folders="") -> list[dict]:
        """Case-insensitive literal filename matching. Multiple terms use AND."""
        sort_col = _SORT.get(sort, "name_key")
        args, clauses = [], []
        for term in _terms(query):
            if self.fts_available and len(term) >= 3 and "\x00" not in term:
                clauses.append("id IN (SELECT rowid FROM names_fts WHERE names_fts MATCH ?)")
                args.append('"' + term.replace('"', '""') + '"')
            else:
                clauses.append("instr(name_key,?)>0")
                args.append(term)
        if ext:
            values = ext.replace(",", " ").split() if isinstance(ext, str) else list(ext)
            if values:
                clauses.append(f"ext IN ({','.join('?' for _ in values)}) AND is_dir=0")
                args.extend(str(value).casefold().removeprefix(".") for value in values)
        for key, op, value in (
            ("size", ">=", min_size), ("size", "<=", max_size),
            ("mtime", "<", modified_before), ("mtime", ">=", modified_after),
            ("ctime", "<", created_before), ("ctime", ">=", created_after),
        ):
            if value is not None:
                clauses.append(f"{key}{op}?")
                args.append(value.timestamp() if hasattr(value, "timestamp") else value)
        if directory:
            low, high = _bounds(_key(_absolute(directory)))
            clauses.append("path_key>=? AND path_key<?")
            args.extend((low, high))
        if kind:
            kind = str(kind).casefold()
            category = _KIND_ALIASES.get(kind, kind)
            if category == "file":
                clauses.append("is_dir=0")
            else:
                clauses.append("kind=?")
                args.append(category)
        for item in folder_names(exclude_folders):
            marker = os.sep + _key(item)
            # Exact whole component. Skip the folder row itself and its
            # descendants, not a regular file with that basename.
            clauses.append("instr(path_key,?)=0 AND (is_dir=0 OR substr(path_key,?)<>?)")
            args.extend((marker+os.sep, -len(marker), marker))
        where = " AND ".join(clauses) if clauses else "1"
        args.extend((min(10000, max(1, int(limit))), max(0, int(offset))))
        direction = "DESC" if descending else "ASC"
        with self._connect() as db:
            rows = [dict(row) for row in db.execute(
                f"SELECT {_PROJECTION} FROM entries WHERE {where} "
                f"ORDER BY {sort_col} {direction},path_key ASC LIMIT ? OFFSET ?", args)]
        for row in rows:
            row["is_dir"] = bool(row["is_dir"])
            row["category"] = row["kind"]
        return rows

    def watch(self, root, *, exclude=None, ignored_system=None, on_update=None,
              debounce=0.4, poll_interval=120.0) -> "IndexWatch":
        """Start background monitoring; use existing root configuration by default."""
        root = _absolute(root)
        config = next((c for c in self.roots() if _key(c["path"]) == _key(root)), None)
        watcher = IndexWatch(
            self, root, exclude=(config["exclude"] if exclude is None and config else exclude or ()),
            ignored_system=(config["ignored_system"] if ignored_system is None and config
                            else ignored_system is not False),
            on_update=on_update, debounce=debounce, poll_interval=poll_interval)
        watcher.start()
        return watcher


def _ancestor_keys(path, root):
    yield path
    while path != root:
        parent = os.path.dirname(path)
        if parent == path:
            return
        yield parent
        path = parent


def _terms(query):
    # Quote grouping without treating Windows backslashes as shell escapes.
    import re
    return [x.casefold() for a, b in re.findall(r'"([^"]+)"|([^\s]+)', str(query))
            if (x := a or b)]


class IndexWatch:
    """Native events when available; periodic reconciliation when unavailable."""

    def __init__(self, index, root, *, exclude, ignored_system, on_update, debounce, poll_interval):
        self.index, self.root = index, root
        self.exclude, self.ignored_system = exclude, ignored_system
        self.on_update = on_update
        self.debounce = max(0.05, float(debounce))
        self.poll_interval = max(1.0, float(poll_interval))
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._lock = threading.Lock()
        self._paths = set()
        self._observer = None
        self._normalized_exclude = _normalize_exclusions(root, exclude)
        self._full = False
        self.mode = "poll"
        self.thread = threading.Thread(target=self._run, daemon=True, name="WiseFiles-index")

    def start(self):
        try:
            from watchdog.events import FileSystemEventHandler
            from watchdog.observers import Observer
        except ImportError:
            pass
        else:
            handle = self

            class Handler(FileSystemEventHandler):
                def on_any_event(self, event):
                    # Directory "modified" notifications are often synthetic
                    # parent events for a single child write; ignore them.
                    if event.event_type not in {"created", "deleted", "modified", "moved"}:
                        return
                    if event.event_type == "modified" and event.is_directory:
                        return
                    handle._queue(getattr(event, "src_path", None), getattr(event, "dest_path", None))

            observer = Observer()
            try:
                observer.schedule(Handler(), self.root, recursive=True)
                observer.start()
            except (OSError, RuntimeError):
                observer.stop()
            else:
                self._observer = observer
                self.mode = "native"
        self.thread.start()

    def _queue(self, *paths):
        with self._lock:
            if self._full:
                return
            for path in paths:
                if path:
                    path = _absolute(os.fsdecode(path))
                    key = _key(path)
                    if (key not in self.index._own_files
                            and not _excluded(key, self._normalized_exclude)
                            and _inside(key, _key(self.root))):
                        self._paths.add(path)
            if len(self._paths) > 4096:
                self._paths.clear()
                self._full = True
            if self._paths or self._full:
                self._wake.set()

    def _run(self):
        # Subscribe first, then scan, then drain queued signals. A long interval
        # repairs losses across overflow, sleep and disk remounts on native FS.
        base_wait = self.poll_interval if self.mode == "poll" else max(1800, self.poll_interval)
        wait = base_wait
        full, last_scan = True, 0.0
        while not self._stop.is_set():
            observer = self._observer
            if self.mode == "native" and observer is not None and (not observer.is_alive()
                                         or not any(x.is_alive() for x in observer.emitters)):
                observer.stop()
                self.mode = "poll"
                base_wait = wait = self.poll_interval
                full = True
            if not full:
                self._wake.wait(max(0, last_scan + wait - time.monotonic()))
                if self._stop.wait(self.debounce):
                    return
            with self._lock:
                paths, self._paths = self._paths, set()
                full = full or self._full or time.monotonic() >= last_scan + wait
                self._full = False
                self._wake.clear()
            try:
                if full:
                    started = time.monotonic()
                    result = self.index.scan(self.root, exclude=self.exclude,
                                             ignored_system=self.ignored_system, cancel=self._stop)
                    last_scan = time.monotonic()
                    # Scale scan spacing by actual storage speed. This avoids
                    # walking very large roots repeatedly on slow HDD/SMB.
                    wait = max(base_wait, (last_scan-started) * 15,
                               600 if result["count"] >= 100000 else 0)
                elif paths:
                    result = self.index.apply_changes(self.root, paths, cancel=self._stop)
                else:
                    continue
            except (OSError, ValueError, sqlite3.Error) as exc:
                # Root/index outages are retried at the next periodic reconcile,
                # not in a busy loop. A successful prior snapshot remains intact.
                last_scan = time.monotonic() if full else last_scan
                result = {"root": self.root, "errors": [(self.root, str(exc))], "error_count": 1}
            finally:
                full = False
            if self.on_update and not self._stop.is_set():
                try:
                    self.on_update(result)
                except Exception:
                    _LOG.exception("Index update listener failed")

    def stop(self, timeout=None):
        self._stop.set()
        self._wake.set()
        if self._observer is not None:
            self._observer.stop()
            if self._observer.is_alive():
                self._observer.join(timeout)
        if threading.current_thread() is not self.thread and self.thread.is_alive():
            self.thread.join(timeout)

    close = stop
