"""Persistent evidence and recovery decisions. Never mutates media or links."""
from contextlib import closing
from dataclasses import asdict, dataclass
from pathlib import PureWindowsPath
import json
import re
import sqlite3

_HEX = re.compile(r"[a-f0-9]+")
_GUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_EDGES = {"prepared": {"verified", "rolled_back"}, "verified": {"committed", "rolled_back"},
          "committed": set(), "rolled_back": set()}


def _hex(s, length):
    return isinstance(s, str) and len(s) == length and _HEX.fullmatch(s) is not None


def _relative(s):
    p = PureWindowsPath(s)
    if (p.anchor or not p.parts or str(p) != s or
        any(x in (".", "..") or x.endswith((" ", ".")) or ":" in x
            or PureWindowsPath(x).is_reserved() for x in p.parts) or
        any(ord(x) < 32 or x in '<>"?*|' for x in s)):
        raise ValueError("恢复记录中的相对路径无效")
    return p


@dataclass(frozen=True)
class Source:
    volume: str
    relative: str
    parent_id: str
    file_id: str
    link_id: str

    def validate(self):
        _relative(self.relative)
        if not _GUID.fullmatch(self.volume) or not all(
                _hex(s, 32) and int(s, 16) for s in (self.parent_id, self.file_id, self.link_id)):
            raise ValueError("恢复记录中的磁盘或文件身份无效")
        if self.file_id == self.link_id:
            raise ValueError("原文件与链接身份不能相同")

    def backup(self, transaction):
        if not _hex(transaction, 32):
            raise ValueError("恢复记录编号无效")
        return str(_relative(self.relative).with_name(f".wise-{transaction}-{self.link_id}.bak"))


@dataclass(frozen=True)
class Intent:
    transaction: str
    digest: str
    size: int
    archive_volume: str
    archive_relative: str
    archive_file_id: str
    sources: tuple[Source, ...]

    def validate(self):
        if not _hex(self.transaction, 32) or not _hex(self.digest, 64) or (
                type(self.size) is not int or not 0 < self.size < 2**63):
            raise ValueError("恢复记录编号、哈希或大小无效")
        if (not _GUID.fullmatch(self.archive_volume) or not _hex(self.archive_file_id, 32)
                or not int(self.archive_file_id, 16)):
            raise ValueError("存放原件的磁盘或文件身份无效")
        vault = str(_relative(self.archive_relative)).casefold()
        if not 2 <= len(self.sources) <= 30 or len({s.volume for s in self.sources}) < 2:
            raise ValueError("恢复记录必须对应多个原文件和磁盘")
        used = {(self.archive_volume, vault)}
        for source in self.sources:
            source.validate()
            for rel in (source.relative, source.backup(self.transaction)):
                key = source.volume, rel.casefold()
                if key in used:
                    raise ValueError("恢复记录有重复或冲突路径")
                used.add(key)


class Journal:
    """Single DB per trusted app-data directory, not on the archive volume."""
    def __init__(self, database):
        self.database = database

    def _open(self):
        conn = sqlite3.connect(self.database, timeout=3)
        try:
            conn.execute("PRAGMA synchronous=FULL")
            conn.execute("CREATE TABLE IF NOT EXISTS intent("
                         "id TEXT PRIMARY KEY, data TEXT NOT NULL, phase TEXT NOT NULL)")
            return conn
        except BaseException:
            conn.close()
            raise

    def begin(self, intent):
        intent.validate()
        data = json.dumps(asdict(intent), ensure_ascii=False, separators=(",", ":"))
        with closing(self._open()) as conn, conn:
            conn.execute("INSERT INTO intent VALUES (?,?,'prepared')", (intent.transaction, data))

    def get(self, transaction):
        if not _hex(transaction, 32):
            raise ValueError("恢复记录编号无效")
        with closing(self._open()) as conn:
            row = conn.execute("SELECT data,phase FROM intent WHERE id=?", (transaction,)).fetchone()
        if row is None:
            raise ValueError("找不到恢复记录")
        try:
            data = json.loads(row[0])
            data["sources"] = tuple(Source(**s) for s in data["sources"])
            plan = Intent(**data)
            plan.validate()
            if plan.transaction != transaction or row[1] not in _EDGES:
                raise ValueError("恢复记录编号或状态不符")
        except (TypeError, KeyError, AttributeError, RecursionError, ValueError) as exc:
            raise ValueError("恢复记录损坏，无法自动处理，原记录保留") from exc
        return plan, row[1]

    def mark(self, transaction, *, current, following):
        if following not in _EDGES.get(current, ()):
            raise ValueError("恢复记录状态不能跳步")
        self.get(transaction)
        with closing(self._open()) as conn, conn:
            if conn.execute("UPDATE intent SET phase=? WHERE id=? AND phase=?",
                            (following, transaction, current)).rowcount != 1:
                raise ValueError("恢复记录状态已变，请重新检查")

    def unfinished(self):
        with closing(self._open()) as conn:
            return tuple(k for (k,) in conn.execute(
                "SELECT id FROM intent WHERE phase NOT IN ('committed','rolled_back') ORDER BY rowid"))


def rollback_choice(phase, *, source_volume_matches, parent_matches, original, backup_verified):
    """Only describe an action. Caller re-verifies atomic guarded operations.

    original must be assessed by file identity, never path or bytes alone.
    backup_verified means the recorded original identity, size, hash and
    metadata were verified. Archive availability is deliberately not needed.
    """
    if phase not in ("prepared", "verified"):
        return "not_pending"
    if not source_volume_matches or not parent_matches:
        return "wait_for_original_disk_or_folder"
    if original == "intact":
        return "already_independent"
    if original not in ("missing", "managed_link"):
        return "keep_both_conflict"
    if not backup_verified:
        return "keep_records_no_verified_backup"
    return "restore_without_overwrite" if original == "missing" else "restore_over_managed_link"
