"""Conservative, serialized local file operations; never overwrite user data."""
from __future__ import annotations

import ctypes
import errno
import hashlib
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path


class OperationError(RuntimeError):
    def __init__(self, message, completed=(), *, partial=()):
        super().__init__(message)
        self.completed = list(completed)
        self.partial = list(partial)


class Cancelled(OperationError):
    pass


class RenamePlan(list):
    """A normal list of (source, target) pairs plus a preview identity snapshot."""

    def __init__(self, pairs=(), signatures=()):
        super().__init__(pairs)
        self._signatures = dict(signatures)


_BLOCKED_CHARS = set('<>:"/\\|?*')
_DEVICES = {"CON", "NUL", "PRN", "AUX", "CONIN$", "CONOUT$"}
_DEVICES |= {f"{family}{n}" for family in ("COM", "LPT") for n in "123456789¹²³"}
_CHUNK = 1024 * 1024


def _name(name):
    if (not isinstance(name, str) or not name or name in (".", "..")
            or name[-1] in (" ", ".") or any(c in _BLOCKED_CHARS or ord(c) < 32 for c in name)
            or name.split(".", 1)[0].rstrip(" ").upper() in _DEVICES):
        raise ValueError(f"不能使用此文件名：{name!r}")
    return name


def _key(path):
    return os.path.normcase(os.fspath(path))


def _within(path, parent):
    try:
        return os.path.commonpath((_key(path), _key(parent))) == _key(parent)
    except ValueError:
        return False


def _path(raw):
    text = os.fsdecode(raw)
    if not text or "\0" in text:
        raise ValueError("不支持此路径")
    if os.name == "nt":
        spelling = text.replace("/", "\\")
        if spelling.startswith(("\\\\?\\", "\\\\.\\")):
            raise ValueError("不支持设备路径")
        drive, tail = os.path.splitdrive(spelling)
        if drive and not tail.startswith("\\") and not drive.startswith("\\\\"):
            raise ValueError("请指定完整的卷路径")
        for segment in tail.split("\\"):
            if segment not in ("", ".", ".."):
                _name(segment)
    return Path(os.path.abspath(text))


def _is_link(info):
    return (stat.S_ISLNK(info.st_mode)
            or bool(getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)))


def _regular(path):
    info = path.lstat()
    if _is_link(info) or not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
        raise OperationError(f"不处理符号链接、重解析点或特殊文件：{path}")
    return info


def _ancestors(path):
    for parent in reversed(path.parents):
        if not stat.S_ISDIR(_regular(parent).st_mode):
            raise NotADirectoryError(str(parent))


def _protect(path):
    if path == Path(path.anchor):
        raise OperationError(f"不能修改卷或共享根目录：{path}")
    if os.name == "nt":
        denied = [os.environ.get(k) for k in ("SystemRoot", "ProgramFiles", "ProgramFiles(x86)", "ProgramW6432")]
        denied += [str(Path(path.anchor) / n) for n in (
            "$Recycle.Bin", "System Volume Information", "Recovery", "Boot",
            "pagefile.sys", "swapfile.sys", "hiberfil.sys", "bootmgr", "bootnxt")]
        canonical = Path(os.path.realpath(path))
        if canonical == Path(canonical.anchor) or any(
            target and (_within(canonical, canonical_target) or _within(canonical_target, canonical))
            for target in denied if target for canonical_target in (Path(os.path.realpath(_path(target))),)
        ):
            raise OperationError(f"拒绝修改受保护的系统路径：{path}")


def _source(raw, *, writing=False):
    path = _path(raw)
    if writing:
        _protect(path)
    _ancestors(path)
    info = _regular(path)
    if writing and getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_SYSTEM", 4):
        raise OperationError(f"拒绝修改系统文件：{path}")
    return path, info


def _dest(path):
    _protect(path)
    _ancestors(path)
    if os.path.lexists(path):
        raise FileExistsError(str(path))


def _unique(raw):
    if isinstance(raw, (str, bytes, os.PathLike)):
        raw = [raw]
    paths = [_path(item) for item in raw]
    keys = set(map(_key, paths))
    if len(keys) != len(paths):
        raise ValueError("不能重复选择同一路径")
    if any(any(_key(p) in keys for p in entry.parents) for entry in paths):
        raise ValueError("不能同时选择一个目录及其子项")
    return paths


def _atomic_rename(source, dest):
    """Publish without replacing, even if another process creates dest."""
    if os.name == "nt":
        os.rename(source, dest)  # CPython uses MoveFileExW without REPLACE_EXISTING.
        return
    c = ctypes.CDLL(None, use_errno=True)
    if sys.platform.startswith("linux") and hasattr(c, "renameat2"):
        call = c.renameat2
        call.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        args = (-100, os.fsencode(source), -100, os.fsencode(dest), 1)
    elif sys.platform == "darwin" and hasattr(c, "renamex_np"):
        call = c.renamex_np
        call.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
        args = (os.fsencode(source), os.fsencode(dest), 4)
    else:
        args = None
    if args is not None:
        if call(*args) == 0:
            return
        code = ctypes.get_errno()
        if code not in (errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP):
            raise OSError(code, os.strerror(code), str(source), None, str(dest))
    raise OperationError("此文件系统不支持安全的无覆盖重命名")

def _signature(info):
    return (info.st_dev, info.st_ino, stat.S_IFMT(info.st_mode), info.st_size, info.st_mtime_ns, info.st_ctime_ns,
            info.st_mode, getattr(info, "st_file_attributes", 0))


def _cancelled(cancel):
    return bool(cancel() if callable(cancel) else cancel and cancel.is_set())


def _check(cancel):
    if _cancelled(cancel):
        raise Cancelled("操作已取消；已完成项目会保留")


def _report(callback, **data):
    if callback:
        try:
            callback(data)
        except Exception:
            pass  # Observer failure cannot change a filesystem operation's result.


def _hash_file(path, cancel):
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            _check(cancel)
            data = handle.read(_CHUNK)
            if not data:
                break
            digest.update(data)
    return digest.digest()


def _copy_win(source, target, cancel, tick):
    from ctypes import wintypes as w
    prototype = ctypes.WINFUNCTYPE(w.DWORD, ctypes.c_longlong, ctypes.c_longlong, ctypes.c_longlong,
                                     ctypes.c_longlong, w.DWORD, w.DWORD, w.HANDLE, w.HANDLE, w.LPVOID)
    NativeCopy = ctypes.WinDLL("kernel32", use_last_error=True).CopyFileExW
    NativeCopy.argtypes = [w.LPCWSTR, w.LPCWSTR, prototype, w.LPVOID, ctypes.POINTER(w.BOOL), w.DWORD]
    NativeCopy.restype = w.BOOL
    last = 0
    abort = None

    @prototype
    def report(total, transferred, stream_size, stream_bytes, stream_number, reason, src, dst, unused):
        nonlocal last, abort
        try:
            _check(cancel)
            if stream_number == 1 and transferred > last:
                tick(transferred - last)
                last = transferred
            return 0  # PROGRESS_CONTINUE
        except Exception as error:
            abort = error
            return 1  # PROGRESS_CANCEL

    def native_path(path):
        s = str(path)
        return ("\\\\?\\UNC\\" + s[2:]) if s.startswith("\\\\") else ("\\\\?\\" + s)

    canceled = w.BOOL(False)
    if not NativeCopy(native_path(source), native_path(target), report, None, ctypes.byref(canceled), 0x801):
        if abort:
            raise abort
        raise ctypes.WinError(ctypes.get_last_error())


def _copy_file(source, target, info, cancel, tick, verify):
    _check(cancel)
    if os.name == "nt":
        _copy_win(source, target, cancel, tick)
    else:
        with source.open("rb") as old, target.open("xb") as new:
            if _signature(os.fstat(old.fileno())) != _signature(info):
                raise OperationError(f"复制前源文件已改变：{source}")
            while True:
                _check(cancel)
                data = old.read(_CHUNK)
                if not data:
                    break
                new.write(data)
                tick(len(data))
            new.flush()
            os.fsync(new.fileno())
        shutil.copystat(source, target, follow_symlinks=False)
    _regular(target)  # Never publish or read a raced reparse-point replacement.
    if verify and _hash_file(source, cancel) != _hash_file(target, cancel):
        raise OperationError(f"SHA-256 校验不一致：{source}")
    if _signature(_regular(source)) != _signature(info):
        raise OperationError(f"复制期间源文件已改变：{source}")


def _inventory(path, cancel):
    """Snapshot metadata before copy; detect subtree edits during staged transfer."""
    stack = [path]
    entries = {}
    total = 0
    while stack:
        _check(cancel)
        current = stack.pop()
        info = _regular(current)
        entries[current.relative_to(path)] = _signature(info)
        if stat.S_ISDIR(info.st_mode):
            with os.scandir(current) as children:
                for child in children:
                    if os.name == "nt":
                        _name(child.name)
                    stack.append(Path(child.path))
        else:
            total += info.st_size
    return entries, total


def _stage_copy(source, target, entries, cancel, tick, verify):
    for rel, original in entries.items():
        _check(cancel)
        old, new = source / rel, target / rel
        info = _regular(old)
        if _signature(info) != original:
            raise OperationError(f"源文件已改变：{old}")
        if stat.S_ISDIR(info.st_mode):
            new.mkdir()
        else:
            _copy_file(old, new, info, cancel, tick, verify)
    for rel, original in reversed(entries.items()):
        if stat.S_ISDIR(original[2]):
            shutil.copystat(source / rel, target / rel, follow_symlinks=False)


def _native_trash(paths):
    if not paths:
        return
    if os.name == "nt":
        if sys.getwindowsversion().major < 10:
            raise OperationError("此系统版本不支持应用的安全回收模式")
        from ctypes import wintypes as w
        drive_type = ctypes.WinDLL("kernel32").GetDriveTypeW
        drive_type.argtypes = [w.LPCWSTR]
        drive_type.restype = w.UINT
        if any(drive_type(path.anchor) != 3 for path in paths):  # DRIVE_FIXED
            raise OperationError("仅本地固定磁盘支持此应用的回收站操作")
    try:
        if os.name == "nt":
            from send2trash.win.modern import send2trash
        else:
            from send2trash import send2trash
    except ImportError as error:
        raise OperationError("缺少 Send2Trash；未删除任何文件") from error
    send2trash([os.fspath(p) for p in paths])


class Operations:
    def __init__(self, audit_path=None):
        self.audit_path = Path(audit_path) if audit_path is not None else None
        self._mutex = threading.RLock()
        self._history = []
        self._undo = []

    def _log(self, action, src=None, dst=None, *, status="ok", error=None):
        entry = dict(time=datetime.now().astimezone().isoformat(), action=action,
                     source=str(src) if src is not None else None,
                     destination=str(dst) if dst is not None else None, status=status, error=error)
        self._history.append(entry)
        if len(self._history) > 500:
            del self._history[:-500]
        if self.audit_path:
            try:
                self.audit_path.parent.mkdir(parents=True, exist_ok=True)
                with self.audit_path.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(entry, ensure_ascii=False) + "\n")
            except OSError as exc:
                entry["audit_error"] = str(exc)

    def recent(self, limit=100):
        """Newest first. In-memory log is used if the on-disk log is unavailable."""
        if not isinstance(limit, int) or limit <= 0:
            return []
        with self._mutex:
            if self.audit_path:
                from collections import deque
                try:
                    with self.audit_path.open(encoding="utf-8") as f:
                        newest = deque(f, maxlen=min(limit, 500))
                    entries = []
                    for line in reversed(newest):
                        try:
                            entries.append(json.loads(line))
                        except (ValueError, TypeError):
                            continue
                    if not self._history or not self._history[-1].get("audit_error"):
                        return entries
                except (OSError, UnicodeError):
                    pass
            return [dict(entry) for entry in reversed(self._history[-limit:])]

    def _remember(self, action, source, target):
        info = _regular(target)
        if action == "copy" and stat.S_ISDIR(info.st_mode):
            return  # Do not recycle a copied directory that may be populated or edited externally.
        stamp = _signature(info)
        self._undo.append((action, source, target, stamp))
        if len(self._undo) > 100:
            self._undo.pop(0)

    def create_file(self, path):
        return self._create(path, directory=False)

    def create_folder(self, path):
        return self._create(path, directory=True)

    def _create(self, path, *, directory):
        with self._mutex:
            p = _path(path)
            _name(p.name)
            try:
                _dest(p)
                if directory:
                    p.mkdir()
                else:
                    with p.open("xb"):
                        pass
                self._remember("create", None, p)
            except Exception as error:
                self._log("create", dst=p, status="failed", error=str(error))
                raise
            self._log("create", dst=p)
            return p

    def rename(self, source, new_name):
        source = _path(source)
        target = source.with_name(_name(new_name))
        if str(source) == str(target):
            _source(source, writing=True)
            return source
        return self.batch_rename([(source, target)], confirmed=True)[0]

    def copy(self, sources, dest, *, cancel=None, progress=None, verify=False):
        return self._transfer("copy", sources, dest, cancel, progress, verify)

    def move(self, sources, dest, *, cancel=None, progress=None, verify=False):
        return self._transfer("move", sources, dest, cancel, progress, verify)

    def _transfer(self, action, sources, dest, cancel, progress, verify):
        with self._mutex:
            folder, folder_info = _source(dest)
            if not stat.S_ISDIR(folder_info.st_mode):
                raise NotADirectoryError(str(folder))
            paths = _unique(sources)
            results = []
            for source in paths:
                target = folder / _name(source.name)
                try:
                    _check(cancel)
                    if _within(target, source):
                        raise OperationError("不能复制或移动到自身或其子目录")
                    _source(source, writing=action == "move")
                    _dest(target)
                    done, total, started, last = 0, 0, time.monotonic(), 0.0
                    def tick(count, force=False):
                        nonlocal done, last
                        first_bytes = done == 0 and count > 0
                        done += count
                        now = time.monotonic()
                        if not (force or first_bytes) and now - last < 0.10:
                            return
                        last = now
                        speed = done / max(now - started, 0.001)
                        remain = max(total - done, 0) / speed if speed > 0 else None
                        _report(progress, action=action, source=str(source), destination=str(target),
                                bytes_done=done, bytes_total=total, speed=speed, eta=remain,
                                completed=len(results), count=len(paths), status="running")
                    def update_total(size):
                        nonlocal total
                        total = size
                        tick(0, True)

                    tick(0, True)
                    cross_volume = False
                    if action == "move":
                        try:
                            _atomic_rename(source, target)
                        except OSError as error:
                            if error.errno != errno.EXDEV and getattr(error, "winerror", None) != 17:
                                raise
                            cross_volume = True
                            self._staged_transfer(source, target, True, cancel, tick, verify,
                                                  update_total)
                    else:
                        self._staged_transfer(source, target, False, cancel, tick, verify,
                                              update_total)
                    results.append(target)
                    self._log(action, source, target)
                    try:
                        if not cross_volume:
                            self._remember(action, source, target)
                    except (OSError, OperationError):
                        pass  # A concurrently changed destination is not eligible for undo.
                    tick(0, True)
                except Exception as error:
                    partial = getattr(error, "partial", [])
                    status = "cancelled" if isinstance(error, Cancelled) else "partial" if partial else "failed"
                    self._log(action, source, target, status=status,
                              error=str(error))
                    _report(progress, action=action, source=str(source), destination=str(target),
                            completed=len(results), count=len(paths), status="error", error=str(error))
                    if isinstance(error, Cancelled):
                        raise Cancelled(str(error), results) from error
                    raise OperationError(str(error), results, partial=partial) from error
            _report(progress, action=action, completed=len(results), count=len(paths), status="done")
            return results

    def _staged_transfer(self, source, target, remove, cancel, tick, verify, size_callback):
        entries, total = _inventory(source, cancel)
        size_callback(total)
        _ancestors(target)
        if remove and os.name == "nt" and str(source).startswith("\\\\"):
            raise OperationError("不能安全回收网络共享中的原件；请改用复制")
        with tempfile.TemporaryDirectory(prefix=".wisefiles-copy-", dir=target.parent, ignore_cleanup_errors=True) as tmp:
            staging = Path(tmp) / "payload"
            _stage_copy(source, staging, entries, cancel, tick, verify or remove)
            _check(cancel)
            current, _ = _inventory(source, cancel)
            if current != entries:
                raise OperationError(f"复制期间源目录或文件已改变：{source}")
            _ancestors(target)
            _atomic_rename(staging, target)
        if remove:
            # Do not delete partial originals. Source still exists if the handoff fails.
            try:
                current, _ = _inventory(source, None)
                if current != entries:
                    raise OperationError("源在目标提交后改变")
                _native_trash([source])
                if os.path.lexists(source):
                    raise OperationError("源仍存在，未确认回收")
            except Exception as error:
                raise OperationError(
                    f"跨卷复制完成，但未确认原件已移入回收站；请检查两处：{source} → {target} ({error})", partial=[target]
                ) from error

    def trash(self, sources, *, confirmed=False, verify_entry=None):
        if confirmed is not True:
            raise PermissionError("需要明确确认后才能移入回收站")
        with self._mutex:
            paths = _unique(sources)
            results = []
            for path in paths:
                try:
                    _, info = _source(path, writing=True)
                    if verify_entry:
                        verify_entry(path, info)
                    _inventory(path, None)
                    if verify_entry:
                        verify_entry(path, _regular(path))
                    _native_trash([path])
                    if os.path.lexists(path):
                        raise OperationError("仍存在，未确认回收")
                except Exception as error:
                    self._log("trash", path, status="failed", error=str(error))
                    raise OperationError(str(error), results) from error
                results.append(path)
                self._log("trash", path)
            return results

    def preview_rename(self, sources, *, prefix="", suffix="", number=False, start=1,
                       padding=3, date="", find="", replace="", regex=False, extension=None):
        """Generate a read-only rename plan. `date` is strftime format, or True for YYYY-MM-DD."""
        paths = _unique(sources)
        if not 0 <= padding <= 12 or not 0 <= start <= 10**10:
            raise ValueError("序号范围或补零位数不合法")
        if len(find) > 256 or len(replace) > 256:
            raise ValueError("查找和替换表达式不能超过 256 字符")
        compiled = None
        if regex and find:
            try:
                import regex as regex_lib
            except ImportError as error:
                raise OperationError("正则替换需要 regex 库；支持普通文本替换") from error
            compiled = regex_lib.compile(find)
        timestamp = datetime.now().strftime("%Y-%m-%d" if date is True else date) if date else ""
        plans = []
        signatures = {}
        for sequence, source in enumerate(paths, start=start):
            _, info = _source(source, writing=True)
            signatures[source] = _signature(info)
            is_dir = stat.S_ISDIR(info.st_mode)
            stem = source.name if is_dir else source.stem
            old_ext = "" if is_dir else source.suffix
            if find:
                stem = compiled.sub(replace, stem, timeout=0.10) if compiled else stem.replace(find, replace)
            new_ext = old_ext
            if extension is not None and not is_dir:
                new_ext = "." + extension.lstrip(".") if extension.lstrip(".") else ""
            tail = (f"_{timestamp}" if timestamp else "") + (f"_{sequence:0{padding}d}" if number else "")
            target = source.with_name(_name(prefix + stem + suffix + tail + new_ext))
            plans.append((source, target))
        self._validate_rename(plans)
        return RenamePlan(plans, signatures.items())

    @staticmethod
    def _validate_rename(plans):
        planned = [(_path(src), _path(dst)) for src, dst in plans]
        _unique(src for src, _ in planned)
        if len({_key(dst) for _, dst in planned}) != len(planned):
            raise FileExistsError("计划中出现重名目标")
        keys = {_key(src) for src, _ in planned}
        for src, dst in planned:
            _source(src, writing=True)
            _protect(dst)
            _name(dst.name)
            if str(src.parent) != str(dst.parent):
                raise OperationError("批量重命名不能跨目录")
            if _key(dst) not in keys and os.path.lexists(dst):
                raise FileExistsError(str(dst))
        return planned

    def batch_rename(self, plans, *, confirmed=False):
        if confirmed is not True:
            raise PermissionError("请预览并确认批量重命名")
        with self._mutex:
            return self._batch_rename(plans, record=True)

    def _batch_rename(self, plans, *, record):
        plan = self._validate_rename(plans)
        if isinstance(plans, RenamePlan):
            for src, _ in plan:
                if _signature(_regular(src)) != plans._signatures.get(src):
                    raise OperationError(f"文件在预览后发生变化，请重新预览：{src}")
        stages = {}
        completed = set()
        changed = [(src, dst) for src, dst in plan if str(src) != str(dst)]
        try:
            for src, dst in changed:
                folder = Path(tempfile.mkdtemp(prefix=".wisefiles-rename-", dir=src.parent))
                stage = folder / "original"
                try:
                    self._log("rename_stage", src, stage, status="pending")
                    _atomic_rename(src, stage)
                except Exception:
                    folder.rmdir()
                    raise
                stages[src] = stage
            for src, dst in changed:
                _atomic_rename(stages[src], dst)
                completed.add(src)
                self._log("rename_commit", stages[src], dst)
        except Exception as error:
            failed_restore = []
            for src, dst in reversed(changed):
                if src not in completed:
                    continue
                try:
                    _atomic_rename(dst, stages[src])
                    completed.remove(src)
                except Exception:
                    failed_restore.append(str(dst))
            for src, stage in stages.items():
                if src in completed:
                    continue
                try:
                    _atomic_rename(stage, src)
                    self._log("rename_rollback", stage, src)
                except Exception:
                    failed_restore.append(str(stage))
            msg = str(error)
            if failed_restore:
                msg += "；以下位置保留了尚未还原的文件：" + "，".join(failed_restore)
            self._log("batch_rename", status="failed", error=msg)
            raise OperationError(msg) from error
        finally:
            for stage in stages.values():
                try:
                    stage.parent.rmdir()   # Non-empty recovery folders must never be deleted.
                except OSError:
                    pass
        stamps = []
        for src, dst in changed:
            self._log("rename" if record else "undo_rename", src, dst)
            try:
                stamps.append((src, dst, _signature(_regular(dst))))
            except (OSError, OperationError):
                pass
        if record and stamps and len(changed) == len(stamps):
            self._undo.append(("rename", None, None, stamps))
            if len(self._undo) > 100:
                self._undo.pop(0)
        return [dst for _, dst in plan]

    def undo(self, *, confirmed=False):
        with self._mutex:
            if not self._undo:
                raise OperationError("没有可安全撤销的操作")
            action, source, target, stamp = self._undo[-1]
            if action == "rename":
                for src, dst, expected in stamp:
                    _, info = _source(dst, writing=True)
                    if _signature(info) != expected:
                        raise OperationError(f"文件在重命名后已改变，无法撤销：{dst}")
                result = self._batch_rename([(dst, src) for src, dst, _ in stamp], record=False)
                self._undo.pop()
                return result
            _, info = _source(target, writing=True)
            if _signature(info) != stamp:
                raise OperationError("文件在操作后已改变，无法撤销")
            if action == "move":
                _dest(source)
                try:
                    _atomic_rename(target, source)
                except OSError as error:
                    if error.errno == errno.EXDEV or getattr(error, "winerror", None) == 17:
                        raise OperationError("跨卷移动不能在应用内撤销；可检查源卷回收站") from error
                    raise
            else:
                if confirmed is not True:
                    raise PermissionError("撤销将把产生的文件移入回收站，需先确认")
                if stat.S_ISDIR(info.st_mode):
                    with os.scandir(target) as children:
                        if next(children, None) is not None:
                            raise OperationError("创建的目录不为空，无法撤销")
                _native_trash([target])
                if os.path.lexists(target):
                    raise OperationError("仍存在，未确认回收")
            self._undo.pop()
            self._log("undo_" + action, target, source)
            return [source or target]
