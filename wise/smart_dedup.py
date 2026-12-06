"""Transactional NTFS deduplication with permanent links and independent restore."""
from contextlib import closing, contextmanager, ExitStack
from dataclasses import asdict, dataclass, field
import json
import os
from pathlib import Path, PureWindowsPath
import shutil
import sqlite3
import time
from uuid import uuid4

from . import smart_dedup_win as native
from .archive_journal import _GUID, _hex, _relative
from .background_scope import protected_windows_paths, volume_identity
from .cold import _volume_lock
from .disk import ScanCancelled, _check, find_duplicates
from .work_pause import stop_only

DATABASE = "smart-dedup.sqlite3"
_FORMAT = 1
_PHASES = {"preparing", "staging", "staged", "committing", "archived", "restoring", "cleaning", "restored"}
_STATES = {"original", "linked", "releasing", "released", "restored"}


def _fid(value):
    return _hex(value, 32) and int(value, 16) != 0


def _location(volume, relative, parent_id):
    if not _GUID.fullmatch(volume) or not _fid(parent_id):
        raise ValueError("智能去重记录的卷或目录身份无效。")
    _relative(relative)


@dataclass(frozen=True)
class Copy:
    slot: int
    path: str
    volume: str
    relative: str
    parent_id: str
    file_id: str
    metadata: native.Metadata
    link_id: str | None = None
    restored_id: str | None = None
    state: str = "original"
    allocation: int = 0

    @property
    def original(self):
        return native.physical_path(self.volume, self.relative)

    def private(self, transaction, suffix):
        return self.original.with_name(f"{native.PRIVATE_PREFIX}{transaction}-{self.slot}.{suffix}")

    def validate(self):
        _location(self.volume, self.relative, self.parent_id)
        if (type(self.slot) is not int or self.slot < 0 or self.state not in _STATES or not _fid(self.file_id)
                or any(value is not None and not _fid(value) for value in (self.link_id, self.restored_id))
                or type(self.allocation) is not int or self.allocation < 0
                or not self.metadata.security or len(self.metadata.security) > 262144):
            raise ValueError("智能去重记录的原文件证据无效。")


@dataclass(frozen=True)
class Group:
    id: str
    created: int
    digest: str
    size: int
    vault_volume: str
    vault_relative: str
    vault_folder: str
    phase: str
    archive_id: str | None
    archive_allocation: int
    archive_ready: bool
    items: tuple[Copy, ...]

    @property
    def archive_relative(self):
        return str(PureWindowsPath(self.vault_relative) / (self.id + ".data"))

    @property
    def archive(self):
        return native.physical_path(self.vault_volume, self.archive_relative)

    def validate(self):
        _location(self.vault_volume, self.vault_relative, self.vault_folder)
        if (not _hex(self.id, 32) or not _hex(self.digest, 64) or self.phase not in _PHASES
                or type(self.size) is not int or not 0 < self.size < 2**63
                or len(self.items) < 2 or self.archive_id is not None and not _fid(self.archive_id)
                or PureWindowsPath(self.vault_relative).name.casefold() != native.VAULT_NAME):
            raise ValueError("智能去重记录的归档对象证据无效。")
        for item in self.items:
            item.validate()


class Journal:
    """One FULL-synchronous database, with a durable state for every source path."""
    def __init__(self, home):
        self.path = Path(home) / DATABASE

    @contextmanager
    def connect(self, *, create=False):
        if create:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        uri = self.path.absolute().as_uri() + ("?mode=rwc" if create else "?mode=rw")
        with closing(sqlite3.connect(uri, uri=True, timeout=3)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA synchronous=FULL")
            if create:
                self._initialize(db)
            with db:
                yield db

    def _initialize(self, db):
        version, = db.execute("PRAGMA user_version").fetchone()
        if version == _FORMAT:
            return
        if version or db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone():
            raise ValueError("智能去重记录使用未知格式。")
        db.executescript("""
            BEGIN IMMEDIATE;
            CREATE TABLE groups(
                id TEXT PRIMARY KEY, created INTEGER NOT NULL, digest TEXT NOT NULL, size INTEGER NOT NULL,
                vault_volume TEXT NOT NULL, vault_relative TEXT NOT NULL, vault_folder TEXT NOT NULL,
                phase TEXT NOT NULL, archive_id TEXT, archive_allocation INTEGER NOT NULL DEFAULT 0,
                archive_ready INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE copies(
                group_id TEXT NOT NULL REFERENCES groups(id), slot INTEGER NOT NULL,
                path TEXT NOT NULL, volume TEXT NOT NULL, relative TEXT NOT NULL, relkey TEXT NOT NULL,
                parent_id TEXT NOT NULL, file_id TEXT NOT NULL, metadata TEXT NOT NULL,
                link_id TEXT, restored_id TEXT, state TEXT NOT NULL, allocation INTEGER NOT NULL,
                PRIMARY KEY(group_id,slot)
            );
            CREATE UNIQUE INDEX live_path ON copies(volume,relkey) WHERE state!='restored';
            CREATE INDEX group_phase ON groups(phase,created);
            PRAGMA user_version=1;
            COMMIT;
        """)

    def begin(self, group):
        group.validate()
        with self.connect(create=True) as db:
            db.execute("INSERT INTO groups VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                       (group.id, group.created, group.digest, group.size, group.vault_volume,
                        group.vault_relative, group.vault_folder, group.phase, group.archive_id,
                        group.archive_allocation, group.archive_ready))
            db.executemany("INSERT INTO copies VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                           ((group.id, item.slot, item.path, item.volume, item.relative, item.relative.casefold(),
                             item.parent_id, item.file_id, json.dumps(asdict(item.metadata)), item.link_id,
                             item.restored_id, item.state, item.allocation) for item in group.items))

    def get(self, group_id):
        if not _hex(group_id, 32):
            raise ValueError("智能去重记录编号无效。")
        with self.connect() as db:
            group = db.execute("SELECT * FROM groups WHERE id=?", (group_id,)).fetchone()
            rows = db.execute("""SELECT slot,path,volume,relative,parent_id,file_id,metadata,
                                link_id,restored_id,state,allocation FROM copies
                                WHERE group_id=? ORDER BY slot""", (group_id,)).fetchall()
        if group is None:
            raise ValueError("找不到智能去重记录。")
        copies = []
        for row in rows:
            values = dict(row)
            values["metadata"] = native.Metadata(**json.loads(values["metadata"]))
            copies.append(Copy(**values))
        result = Group(**dict(group), items=tuple(copies))
        result.validate()
        return result

    def set_phase(self, group, phase):
        if phase not in _PHASES:
            raise ValueError("智能去重状态无效。")
        with self.connect() as db:
            db.execute("UPDATE groups SET phase=? WHERE id=?", (phase, group))

    def set_archive(self, group, file_id, allocation=0, *, ready=False):
        if not _fid(file_id):
            raise ValueError("无法记录归档对象身份。")
        with self.connect() as db:
            db.execute("UPDATE groups SET archive_id=?,archive_allocation=?,archive_ready=? WHERE id=?",
                       (file_id, allocation, ready, group))

    def set_link(self, group, slot, file_id):
        if not _fid(file_id):
            raise ValueError("无法记录暂存链接身份。")
        with self.connect() as db:
            db.execute("UPDATE copies SET link_id=? WHERE group_id=? AND slot=?", (file_id, group, slot))

    def set_restore(self, group, slot, file_id):
        if not _fid(file_id):
            raise ValueError("无法记录恢复对象身份。")
        with self.connect() as db:
            db.execute("UPDATE copies SET restored_id=? WHERE group_id=? AND slot=?", (file_id, group, slot))

    def set_state(self, group, slot, state, allocation=0):
        if state not in _STATES:
            raise ValueError("智能去重文件状态无效。")
        with self.connect() as db:
            db.execute("UPDATE copies SET state=?,allocation=? WHERE group_id=? AND slot=?",
                       (state, allocation, group, slot))

    def active_paths(self):
        if not self.path.exists():
            return set()
        with self.connect() as db:
            return {(row[0], row[1]) for row in db.execute(
                "SELECT volume,relkey FROM copies WHERE state!='restored'")}

    def history(self, *, unfinished=False, limit=None, offset=0):
        if not self.path.exists():
            return ()
        phases = ("'preparing','staging','staged','committing','restoring','cleaning'" if unfinished else
                  "'preparing','staging','staged','committing','archived','restoring','cleaning'")
        with self.connect() as db:
            return tuple(tuple(row) for row in db.execute(f"""
                SELECT g.id,g.phase,g.size,count(c.slot),min(c.path)
                FROM groups g JOIN copies c ON c.group_id=g.id
                WHERE g.phase IN ({phases}) GROUP BY g.id
                ORDER BY (g.phase='archived'),g.created DESC,g.id LIMIT ? OFFSET ?
            """, (-1 if limit is None else limit, offset)))


@dataclass
class Result:
    groups: int = 0
    paths: int = 0
    allocated_delta: int = 0
    scanned_groups: int = 0
    skipped: int = 0
    cancelled: bool = False
    issues: list[str] = field(default_factory=list)

    def issue(self, path, reason):
        self.skipped += 1
        if len(self.issues) < 80:
            self.issues.append(f"{path} · {reason}")


@contextmanager
def _operation_lock(journal):
    if os.name != "nt":
        raise OSError("智能去重需要 Windows NTFS。")
    # All data homes for this Windows user use one lock.
    root = Path(os.environ.get("LOCALAPPDATA", journal.path.parent)) / "WiseFiles"
    with _volume_lock(root / "smart-dedup", "smart-dedup files and vault"):
        yield


def _vault(destination):
    with native.directory(destination) as (volume, parent_id, handle):
        relative = native._identity(handle)[1]
        parent = native.physical_path(volume, relative)
        with native.directory(parent, volume=volume, folder_id=parent_id):
            target = parent / native.VAULT_NAME
            native.create_vault_directory(target)
            with native.directory(target, volume=volume) as (_, folder_id, _):
                native.verify_vault_directory(target, folder_id)
                return volume, str(PureWindowsPath(relative) / native.VAULT_NAME), folder_id


def _describe(path, slot):
    with native.hold(path, change=True) as opened:
        e = opened.evidence
        saved = native.metadata(e, opened.handle)
        relative = str(PureWindowsPath(*opened.path.parts[1:]))
        item = Copy(slot, str(path), e.volume, relative, e.parent_id, e.file_id, saved)
        item.validate()
        return item


def _exists(path):
    try:
        os.lstat(str(path))
    except FileNotFoundError:
        return False
    return True


def _has_space(directory, size):
    if shutil.disk_usage(str(directory)).free < size:
        raise OSError("磁盘可用空间不足，原文件或当前归档位置保留。")


@contextmanager
def _archive(group, cancel, *, change=False):
    if not group.archive_id:
        raise ValueError("归档对象尚未登记。")
    with (native.directory(group.archive.parent, volume=group.vault_volume, folder_id=group.vault_folder),
          native.hold(group.archive, volume=group.vault_volume, folder_id=group.vault_folder,
                      file_id=group.archive_id, change=change) as opened):
        native.verify_vault_directory(group.archive.parent, group.vault_folder)
        opened.matches(group.items[0].metadata, readonly=True)
        opened.content(group.size, group.digest, cancel)
        yield opened


def _original(item, path, file_id=None, *, link=False, change=False):
    return native.hold(path, volume=item.volume, folder_id=item.parent_id,
                       file_id=file_id or item.file_id, link=link, change=change)


def _managed(item, path, *, change=False):
    if item.link_id is None:
        raise ValueError("没有已登记的符号链接身份。")
    return _original(item, path, item.link_id, link=True, change=change)


def _stage(journal, group, cancel):
    first = group.items[0]
    _has_space(group.archive.parent, group.size)
    with _original(first, first.original) as source:
        source.matches(first.metadata)
        native.copy_new(group.archive, source, group.size, group.digest, first.metadata,
                        folder_id=group.vault_folder,
                        remember=lambda fid: journal.set_archive(group.id, fid), readonly=True, cancel=cancel)
    group = journal.get(group.id)
    with _archive(group, cancel) as archive:
        journal.set_archive(group.id, archive.file_id, archive.allocation, ready=True)
        for item in group.items:
            _check(cancel)
            native.create_link(item.private(group.id, "link"), source_folder=item.parent_id,
                               archive=archive, archive_relative=group.archive_relative,
                               remember=lambda fid: journal.set_link(group.id, item.slot, fid))
        journal.set_phase(group.id, "staging")
        for item in journal.get(group.id).items:
            _check(cancel)
            with (_original(item, item.original, change=True) as source,
                  _managed(item, item.private(group.id, "link"), change=True) as link):
                source.matches(item.metadata)
                source.content(group.size, group.digest, cancel)
                link.link_to(group.vault_volume, group.archive_relative, opened=archive)
                source.rename(item.private(group.id, "bak").name)
                link.rename(item.original.name)
            journal.set_state(group.id, item.slot, "linked")
        for item in journal.get(group.id).items:
            _check(cancel)
            with _managed(item, item.original) as link:
                link.link_to(group.vault_volume, group.archive_relative, opened=archive)
        journal.set_phase(group.id, "staged")


def _release(journal, group, cancel):
    if group.phase not in ("staged", "committing"):
        raise ValueError("这组文件没有完成暂存，请先恢复原文件。")
    _check(cancel)
    cancel = stop_only(cancel)
    with _archive(group, cancel) as archive:
        # Recheck every link, then persist the decision before the first unlink.
        for item in group.items:
            _check(cancel)
            with _managed(item, item.original) as link:
                link.link_to(group.vault_volume, group.archive_relative, opened=archive)
        journal.set_phase(group.id, "committing")
        released = 0
        for item in group.items:
            _check(cancel)
            backup = item.private(group.id, "bak")
            with _managed(item, item.original) as link:
                link.link_to(group.vault_volume, group.archive_relative, opened=archive)
                if not _exists(backup):
                    if item.state not in ("releasing", "released"):
                        raise ValueError(f"暂存备份意外缺失：{item.path}")
                    allocated = item.allocation
                else:
                    if item.state == "released":
                        raise ValueError(f"已释放的备份位置又出现文件：{item.path}")
                    with _original(item, backup, change=True) as local:
                        local.matches(item.metadata)
                        local.content(group.size, group.digest, cancel)
                        allocated = local.allocation
                        journal.set_state(group.id, item.slot, "releasing", allocated)
                        local.delete()
                journal.set_state(group.id, item.slot, "released", allocated)
                released += allocated
        journal.set_phase(group.id, "archived")
    return released - group.archive_allocation


def _clear_temp_link(item, group):
    staged = item.private(group.id, "link")
    if _exists(staged):
        with _managed(item, staged, change=True) as link:
            link.link_to(group.vault_volume, group.archive_relative)
            link.delete()


def _restore_item(journal, group, item, cancel):
    original = item.original
    backup = item.private(group.id, "bak")
    temp = item.private(group.id, "restore")
    with native.directory(original.parent, volume=item.volume, folder_id=item.parent_id):
        if _exists(original) and not os.path.islink(str(original)):
            with _original(item, original, item.restored_id or item.file_id) as independent:
                independent.matches(item.metadata)
                independent.content(group.size, group.digest, cancel)
            _clear_temp_link(item, group)
            journal.set_state(group.id, item.slot, "restored")
            return
        with ExitStack() as held:
            link = None
            if _exists(original):
                link = held.enter_context(_managed(item, original, change=True))
                link.link_to(group.vault_volume, group.archive_relative)
            staged_path, staged_id = backup, item.file_id
            if not _exists(backup):
                if _exists(temp):
                    if not item.restored_id:
                        raise ValueError("临时恢复位置有外部文件，已保留。")
                    with _original(item, temp, item.restored_id, change=True) as partial:
                        partial.delete()
                _has_space(original.parent, group.size)
                with _archive(group, cancel) as archive:
                    staged_id = native.copy_new(
                        temp, archive, group.size, group.digest, item.metadata, folder_id=item.parent_id,
                        remember=lambda fid: journal.set_restore(group.id, item.slot, fid),
                        readonly=False, cancel=cancel)
                staged_path = temp
            with _original(item, staged_path, staged_id, change=True) as independent:
                independent.matches(item.metadata)
                independent.content(group.size, group.digest, cancel)
                _check(cancel)
                if link is not None:
                    link.delete()
                    held.close()
                independent.rename(original.name)
        _clear_temp_link(item, group)
        journal.set_state(group.id, item.slot, "restored")


def _restore(journal, group, cancel):
    if group.phase == "restored":
        return ()
    journal.set_phase(group.id, "restoring")
    issues = []
    for item in group.items:
        if item.state == "restored":
            continue
        _check(cancel)
        try:
            _restore_item(journal, group, item, stop_only(cancel))
        except (OSError, ValueError) as exc:
            issues.append((item.path, str(exc)))
    if not issues:
        _check(cancel)
        journal.set_phase(group.id, "cleaning")
        try:
            with native.directory(group.archive.parent, volume=group.vault_volume, folder_id=group.vault_folder):
                if _exists(group.archive):
                    if not group.archive_id:
                        raise ValueError("归档位置有未登记的对象，已保留。")
                    if not group.archive_ready:
                        with native.hold(group.archive, volume=group.vault_volume, folder_id=group.vault_folder,
                                         file_id=group.archive_id, change=True) as partial:
                            partial.delete()
                    else:
                        with _archive(group, stop_only(cancel), change=True) as archive:
                            archive.delete()
            journal.set_phase(group.id, "restored")
        except (ValueError, OSError) as exc:
            issues.append((str(group.archive), str(exc)))
    return tuple(issues)


def restore(home, group_id=None, *, cancel=None, progress=None):
    journal = Journal(home)
    result = Result()
    with _operation_lock(journal):
        targets = (group_id,) if group_id else tuple(row[0] for row in journal.history())
        for group_id in targets:
            _check(cancel)
            group = journal.get(group_id)
            issues = _restore(journal, group, cancel)
            if issues:
                for path, reason in issues:
                    result.issue(path, reason)
            else:
                result.groups += 1
                result.paths += len(group.items)
            if progress:
                progress(result.groups + result.skipped)
    return result


def resume_release(home, group_id, *, cancel=None):
    journal = Journal(home)
    with _operation_lock(journal):
        group = journal.get(group_id)
        delta = _release(journal, group, cancel)
    return Result(groups=1, paths=len(group.items), allocated_delta=delta)


def run(home, roots, destination, *, exclude=(), expected_volumes=None, cancel=None, progress=None):
    """Scan every selected scope and archive all eligible full-hash matches."""
    journal = Journal(home)
    result = Result()
    with _operation_lock(journal):
        _check(cancel)
        vault_volume, vault_relative, vault_folder = _vault(destination)
        reserved = journal.active_paths()
        active = []
        volumes = {}
        for root in roots:
            try:
                drive = PureWindowsPath(root).anchor.casefold()
                with native.directory(root, volume=(expected_volumes or {}).get(os.fspath(root))) as (current, _, _):
                    if volumes.setdefault(drive, current) != current:
                        raise ValueError("选定路径所在的盘符已换盘。")
                    active.append(root)
            except (OSError, ValueError) as exc:
                result.issue(root, exc)
        if not active:
            return result
        app_folders = tuple(os.environ[name] for name in
                            ("ProgramFiles", "ProgramFiles(x86)", "ProgramData", "LOCALAPPDATA", "APPDATA")
                            if os.environ.get(name))
        excluded = (*protected_windows_paths(active), *app_folders, *exclude,
                    Path(home), Path(__file__).resolve().parents[1])
        hash_cache = Path(home) / "duplicate-hashes.sqlite3"

        def guard(path):
            drive = PureWindowsPath(path).anchor.casefold()
            actual = volume_identity(drive)
            if not actual or actual != native.guid_path(volumes[drive]).casefold():
                raise ValueError(f"扫描期间卷已离线或盘符换盘：{drive}")

        def consume(digest, size, paths):
            result.scanned_groups += 1
            compatible = {}
            for index, path in enumerate(paths):
                _check(cancel)
                try:
                    candidate = _describe(path, index)
                    if candidate.volume != volumes[PureWindowsPath(path).anchor.casefold()]:
                        raise ValueError("源文件所在卷已变化。")
                    if (candidate.volume, candidate.relative.casefold()) in reserved:
                        raise ValueError("原位置已有智能去重记录。")
                    compatible.setdefault(candidate.metadata.access, []).append(candidate)
                except (OSError, ValueError) as exc:
                    result.issue(path, exc)
            for items in compatible.values():
                _check(cancel)
                if len(items) < 2:
                    result.issue(items[0].path, "没有另一份访问权限兼容的独立副本。")
                    continue
                group = Group(uuid4().hex, time.time_ns(), digest, size, vault_volume,
                              vault_relative, vault_folder, "preparing", None, 0, False, tuple(items))
                journal.begin(group)
                try:
                    transaction_stop = stop_only(cancel)
                    _stage(journal, group, transaction_stop)
                    delta = _release(journal, journal.get(group.id), transaction_stop)
                except (OSError, ValueError, ScanCancelled) as exc:
                    current = journal.get(group.id)
                    if current.phase in ("preparing", "staging"):
                        for path, reason in _restore(journal, current, cancel=None):
                            result.issue(path, reason)
                    if isinstance(exc, ScanCancelled):
                        raise
                    result.issue(items[0].path, exc)
                else:
                    result.allocated_delta += delta
                    result.groups += 1
                    result.paths += len(items)
                reserved.update((item.volume, item.relative.casefold()) for item in items)
                if progress:
                    progress(f"已完成 {result.groups:,} 组，已链接 {result.paths:,} 个原路径")

        try:
            scan = find_duplicates(None, roots=active, exclude=excluded, hash_cache=hash_cache,
                                   cancel=cancel, progress=progress, before_directory=guard, consume=consume)
            result.skipped += scan.skipped_count
            result.issues.extend(scan.errors[:max(0, 80 - len(result.issues))])
        except ScanCancelled:
            result.cancelled = True
    return result
