"""Persistent, explicitly authorized cold-software policies and the headless runner."""

from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, field
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import time
from uuid import uuid4

from .cold import BatchDetails, WindowsWof, _guard_running, _ordinary_child, _volume_lock, apply, path_check, plan, scope
from .cold_auto import idle_and_power
from .cold_windows import AuditGap, WindowsAudit
from .state import path_key

DAY = 86400
DATABASE = "cold-policies.sqlite3"
NO_GAIN_COOLDOWN = 7 * DAY
RETRY_MIN_SECONDS = 300
RETRY_MAX_SECONDS = 3600
NEEDS_AUDIT = "观察不足：需允许读取 Windows 安全日志，并启用进程创建和终止成功审核。"


@dataclass
class Policy:
    root: str
    volume: str
    relative: str
    folder_id: int
    entries: list[str]
    days: int
    registered: float
    revision: str = field(default_factory=lambda: uuid4().hex)
    enabled: bool = True
    observed_since: float | None = None
    last_use: float | None = None
    active: dict[str, str] = field(default_factory=dict)
    unmatched_since: float | None = None
    snapshot_running: bool = False
    status: str = "等待后台开始观察"
    checked: float | None = None
    next_scan: float = 0
    result: dict = field(default_factory=dict)
    retry_failures: int = 0
    retry_reason: str = ""
    scan_after: str | None = None

    @property
    def deadline(self):
        if self.observed_since is None or self.active or self.snapshot_running:
            return None
        return max(self.registered, self.observed_since, self.last_use or 0) + self.days * DAY

    def matches(self, image):
        # Audit events carry the full image path. The registered root's volume
        # and directory identity are rechecked before using an event or a plan.
        return bool(image and image.casefold().endswith(".exe")
                    and image.startswith(path_key(self.root) + os.sep))

    def reset(self, status, *, observed_since=None):
        self.observed_since = observed_since
        self.active.clear()
        self.unmatched_since = None
        self.snapshot_running = False
        self.next_scan = 0
        self.retry_failures = 0
        self.retry_reason = ""
        self.status = status

    def failed_scan(self, reason, now):
        self.retry_failures = min(self.retry_failures + 1, 5)
        self.retry_reason = str(reason) or "未能压缩"
        self.next_scan = now + min(RETRY_MAX_SECONDS, RETRY_MIN_SECONDS * (2 ** (self.retry_failures - 1)))
        self.status = self.retry_status(now)

    def retry_status(self, now):
        minutes = max(1, int((self.next_scan - now + 59) // 60))
        return f"压缩未完成：{self.retry_reason}。约 {minutes} 分钟后重试。"


class Policies:
    def __init__(self, home):
        self.home = Path(home).absolute()
        self.path = self.home / DATABASE

    @contextmanager
    def connect(self, create=False):
        if create:
            self.home.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=2)) as db, db:
            if create:
                db.execute("CREATE TABLE IF NOT EXISTS policies(key TEXT PRIMARY KEY, data TEXT NOT NULL)")
                db.execute("CREATE TABLE IF NOT EXISTS observation(id INTEGER PRIMARY KEY, data TEXT NOT NULL)")
                db.execute("""CREATE TABLE IF NOT EXISTS no_gain(
                    key TEXT, path TEXT, signature TEXT, algorithm TEXT, retry_at REAL,
                    PRIMARY KEY(key,path))""")
            yield db

    def all(self):
        if not self.path.is_file():
            return []
        with self.connect() as db:
            return [Policy(**json.loads(row[0])) for row in db.execute("SELECT data FROM policies ORDER BY key")]

    def get(self, root):
        if not self.path.is_file():
            return None
        with self.connect() as db:
            row = db.execute("SELECT data FROM policies WHERE key=?", (path_key(root),)).fetchone()
        return Policy(**json.loads(row[0])) if row else None

    def change(self, policy=None, *, root=None, expected=None, schedule=None):
        """Serialize policy edits and the corresponding registration decision."""
        key = path_key(policy.root if policy else root)
        with self.connect(create=True) as db:
            db.execute("BEGIN IMMEDIATE")
            rows = {k: Policy(**json.loads(data)) for k, data in db.execute("SELECT key, data FROM policies")}
            old = rows.get(key)
            if expected is not None and (old is None or old.revision != expected):
                raise ValueError("策略已变化，请刷新后重试")
            if policy:
                for other_key in rows:
                    if other_key != key and (key.startswith(other_key + os.sep)
                                             or other_key.startswith(key + os.sep)):
                        raise ValueError("请选择与已有自动压缩策略互不重叠的目录")
                rows[key] = policy
                self._write(db, policy)
            else:
                rows.pop(key, None)
                db.execute("DELETE FROM policies WHERE key=?", (key,))
                db.execute("DELETE FROM no_gain WHERE key=?", (key,))
            enabled = any(row.enabled for row in rows.values())
            if not enabled:
                db.execute("DELETE FROM observation")
            if schedule:
                schedule(self.home, enabled)

    @staticmethod
    def _write(db, policy):
        db.execute("INSERT OR REPLACE INTO policies VALUES (?,?)",
                   (path_key(policy.root), json.dumps(asdict(policy), ensure_ascii=False)))

    def checkpoint(self):
        with self.connect() as db:
            row = db.execute("SELECT data FROM observation WHERE id=1").fetchone()
        return json.loads(row[0]) if row else None

    def cooldowns(self, policy, now):
        with self.connect(create=True) as db:
            return {path: (tuple(json.loads(signature)), algorithm) for path, signature, algorithm in db.execute(
                "SELECT path,signature,algorithm FROM no_gain WHERE key=? AND retry_at>?",
                (path_key(policy.root), now))}

    def record_cooldowns(self, policy, entries, now):
        key = path_key(policy.root)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT data FROM policies WHERE key=?", (key,)).fetchone()
            if row and json.loads(row[0])["revision"] == policy.revision:
                db.execute("DELETE FROM no_gain WHERE key=? AND retry_at<=?", (key, now))
                db.executemany("INSERT OR REPLACE INTO no_gain VALUES (?,?,?,?,?)",
                               ((key, path, json.dumps(signature), algorithm, now + NO_GAIN_COOLDOWN)
                                for path, (signature, algorithm) in entries.items()))

    def save_progress(self, policies, checkpoint=...):
        # A pause/remove/resume from any GUI takes precedence over in-flight work.
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            for policy in policies:
                key = path_key(policy.root)
                row = db.execute("SELECT data FROM policies WHERE key=?", (key,)).fetchone()
                if row and json.loads(row[0])["revision"] == policy.revision:
                    self._write(db, policy)
            if checkpoint is None:
                db.execute("DELETE FROM observation")
            elif checkpoint is not ... and any(json.loads(row[0])["enabled"]
                                               for row in db.execute("SELECT data FROM policies")):
                db.execute("INSERT OR REPLACE INTO observation VALUES (1,?)", (json.dumps(checkpoint),))


def register_policy(preview, api, days, now=None):
    root = path_check(preview.root)
    if not 1 <= days <= 365:
        raise ValueError("闲置期限必须为 1 到 365 天")
    if not api.auto_safe(root) or scope(root, api) != (preview.identity, preview.relative_root):
        raise ValueError("无法确认是同一内置系统盘及目录")
    inode = root.stat().st_ino
    if not inode:
        raise ValueError("无法核对登记目录的文件身份")
    entries = []

    def scan_error(error):
        raise error

    for directory, dirs, files in os.walk(root, onerror=scan_error, followlinks=False):
        dirs[:] = sorted(d for d in dirs if _ordinary_child(root, Path(directory) / d))
        for name in sorted(files):
            if name.lower().endswith(".exe"):
                rel = str((Path(directory) / name).relative_to(root))
                try:
                    path_check(root, rel, resource=True)
                except ValueError:
                    continue
                entries.append(rel)
    if not entries:
        raise ValueError("该目录需要至少一个可识别的便携软件 EXE 入口")
    return Policy(str(root), preview.identity, preview.relative_root, inode, entries, days,
                  time.time() if now is None else now)


def same_directory(policy, api):
    root = path_check(policy.root)
    return (root.stat().st_ino == policy.folder_id and api.auto_safe(root)
            and scope(root, api) == (policy.volume, policy.relative))


def consume_activity(policy, events, now, running):
    prior_running = bool(policy.active) or policy.snapshot_running
    for event in events:
        image = event["path"]
        if not policy.matches(image) or event["time"] < max(policy.registered, policy.observed_since or 0):
            continue
        pid = str(event["pid"])
        if event["number"] == 4688:
            policy.active[pid] = image
        elif policy.active.get(pid) == image:
            policy.active.pop(pid)
        policy.last_use = max(policy.last_use or 0, min(event["time"], now))
    if prior_running and not running and policy.snapshot_running:
        # The initial snapshot can include a process whose start predates the log cursor.
        policy.last_use = max(policy.last_use or 0, now)
    if running:
        policy.last_use = now
    policy.snapshot_running = running
    if running or not policy.active:
        policy.unmatched_since = None
    elif policy.unmatched_since is None:
        policy.unmatched_since = now
    elif now - policy.unmatched_since >= 60:
        policy.reset("运行记录与进程快照不一致，重新开始观察", observed_since=now)


def observe_policies(store, policies, api, audit, now):
    try:
        before = store.checkpoint()
        audit.probe()
        marker = audit.checkpoint()
    except Exception as error:
        detail = str(error) if isinstance(error, AuditGap) else ""
        for policy in policies:
            policy.reset(NEEDS_AUDIT + (f" {detail}" if detail else ""))
            policy.checked = now
        store.save_progress(policies, None)
        return None

    gap = None
    events = []
    if before is not None:
        try:
            events = audit.changes(before, marker)
        except (AuditGap, OSError, ValueError) as error:
            gap = str(error)
        except Exception:
            gap = "Windows 日志读取中断，重新开始观察"

    try:
        names = api.running_names()
        if not isinstance(names, dict) or not names:
            raise OSError("无法确认当前进程")
        running_paths = tuple(path_key(image) for paths in names.values() for image in paths if image)
    except (OSError, ValueError, subprocess.SubprocessError):
        for policy in policies:
            policy.reset("观察不足：无法核对当前进程")
            policy.checked = now
        store.save_progress(policies, None)
        return None

    for policy in policies:
        policy.checked = now
        try:
            if not same_directory(policy, api):
                raise ValueError("原卷或目录身份有变化")
        except (OSError, ValueError):
            policy.reset("原卷或目录无法核实，已暂停自动压缩")
            continue
        if gap or before is None or policy.observed_since is None:
            policy.reset(gap or "从今天开始观察", observed_since=now)
        else:
            policy.status = "观察中"
        consume_activity(policy, events, now, any(policy.matches(path) for path in running_paths))
        if policy.unmatched_since is not None:
            policy.status = "正在核对退出记录"
        elif policy.active or policy.snapshot_running:
            policy.status = "软件或目录中的更新器正在运行"
    store.save_progress(policies, marker)
    return marker


class Permission:
    def __init__(self, store, policy, api, audit, marker, verify_idle):
        self.store, self.policy, self.api = store, policy, api
        self.audit, self.marker, self.verify_idle = audit, marker, verify_idle
        self.reason = ""

    def __call__(self):
        try:
            current = self.store.get(self.policy.root)
            if not current or not current.enabled or current.revision != self.policy.revision:
                self.reason = "策略已暂停或移除"
            elif not same_directory(current, self.api):
                self.reason = "原卷或目录无法核实"
            elif not self.verify_idle():
                self.reason = "已到期，等待接电且空闲"
            else:
                _guard_running(Path(current.root), self.api.running_names())
                marker = self.audit.checkpoint()
                if any(current.matches(e["path"]) for e in self.audit.changes(self.marker, marker)):
                    self.reason = "发现软件或更新器启动，等待下轮核对"
                elif self.is_set():
                    self.reason = "策略已暂停或移除"
                elif not self.verify_idle():
                    self.reason = "已到期，等待接电且空闲"
                else:
                    self.marker = marker
                    self.reason = ""
                    return True
        except (ValueError, OSError, subprocess.SubprocessError) as error:
            self.reason = str(error)
        except Exception:
            self.reason = "观察不足：Windows 日志暂时无法核对"
        return False

    def is_set(self):
        # Cheap cancellation during planning and hashing. The full gate runs
        # immediately before native item writes.
        item = self.store.get(self.policy.root)
        return item is None or not item.enabled or item.revision != self.policy.revision


def execute_due(store, policy, api, audit, marker, verify_idle, now):
    gate = Permission(store, policy, api, audit, marker, verify_idle)
    if not gate():
        policy.status = gate.reason
        return
    journal_dir = store.home / "cold-compression"
    try:
        cooldowns = store.cooldowns(policy, now)

        def cooling(relative, signature, algorithm):
            return cooldowns.get(relative) == (signature, algorithm)

        preview = plan(Path(policy.root), api, cancel=gate, after=policy.scan_after, cooling=cooling)
        details = BatchDetails()
        if preview.entries:
            done, skipped, saved, reason = apply(
                preview, api, journal_dir, algorithm="AUTO", cancel=gate,
                verify_step=gate, retry_uncompressed=True, details=details)
        else:
            done, skipped, saved, reason = 0, 0, 0, ""
        store.record_cooldowns(policy, details.no_gain, now)
        policy.status = (gate.reason or reason or ("本轮压缩完成" if done else
                         "本批状态未改变，等待后续批次" if preview.next_cursor else "暂时没有可压缩项目"))
        if preview.entries or not policy.result:
            allocation = f"{details.unknown_allocation} 项占用读数未知" if details.unknown_allocation else ""
            policy.result = dict(time=now, changed=done, skipped=skipped + preview.skipped,
                                 saved=saved, allocation_unknown=details.unknown_allocation,
                                 message="；".join(filter(None, (reason, allocation))), reasons=preview.skip_reasons,
                                 no_gain=len(details.no_gain), pending=len(preview.entries) - done - skipped)
        if gate.reason:
            policy.next_scan = now + 60
        elif reason:
            policy.failed_scan(reason, now)
        else:
            # Full batches can continue promptly; successful/empty scans
            # end the failure streak. Ordinary daily maintenance is unchanged.
            policy.retry_failures = 0
            policy.retry_reason = ""
            policy.scan_after = preview.next_cursor
            policy.next_scan = now + (60 if policy.scan_after is not None else DAY)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        if gate.reason:
            policy.status = gate.reason
            policy.next_scan = now + 60
        else:
            policy.failed_scan(str(error), now)


def tick(store, *, api=None, audit=None, verify_idle=idle_and_power, clock=time.time):
    policies = [policy for policy in store.all() if policy.enabled]
    if not policies:
        return
    api = WindowsWof() if api is None else api
    audit = WindowsAudit() if audit is None else audit
    now = clock()
    marker = observe_policies(store, policies, api, audit, now)
    if marker is None:
        return
    for policy in policies:
        deadline = policy.deadline
        if deadline is not None and now >= deadline:
            if now >= policy.next_scan:
                execute_due(store, policy, api, audit, marker, verify_idle, now)
            elif policy.retry_reason:
                policy.status = policy.retry_status(now)
            else:
                policy.status = "已到期，等待下次检查"
    store.save_progress(policies)


def run_worker(home):
    store = Policies(home)
    if not store.path.is_file():
        return 0
    try:
        with _volume_lock(store.home / "cold-worker", "policy worker"):
            tick(store)
    except (ValueError, OSError, sqlite3.Error):
        return 1
    return 0
