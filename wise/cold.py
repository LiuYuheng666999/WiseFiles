"""Opt-in, single-folder NTFS WOF operations shared by manual and scheduled jobs."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
import csv
import ctypes
from ctypes import wintypes as w
import hashlib
import io
import json
import os
from pathlib import Path
import stat
import shutil
import subprocess
import tempfile
import zlib
import struct

ALGORITHMS = ("XPRESS4K", "XPRESS8K", "XPRESS16K", "LZX")
SUFFIXES = {".exe", ".dll", ".pyd", ".mui"}
BLOCKED = {"windows", "program files", "program files (x86)", "programdata", "windowsapps",
    "system volume information", "$recycle.bin", "appdata", "steamapps", "steam", "epic games",
    "wechat files", "tencent files", "xwechat_files", "qq", "dropbox", "icloud drive", ".git"}
ATTR_UNSAFE = 0x4 | 0x200 | 0x800 | 0x1000 | 0x4000 | 0x40000 | 0x400000
REPARSE, WOF_TAG = 0x400, 0x80000017
MAX_FILES = 240

def path_check(root, entry=None, *, resource=False):
    root = Path(os.path.abspath(root))
    if entry is not None and (Path(entry).anchor or ":" in str(entry)):
        raise ValueError("记录中的路径不是相对文件路径")
    target = root if entry is None else root / entry
    if root.parent == root or not target.is_relative_to(root) or ".." in target.parts:
        raise ValueError("请选择实际便携软件子目录，不能选整盘或越出目录")
    if root in (Path.home(), *Path.home().parents):
        raise ValueError("请选择便携软件目录，而非整个用户资料目录")
    if os.name == "nt" and (not root.drive or root.drive.startswith("\\\\")):
        raise ValueError("只支持本机连接的 NTFS 盘，不支持网络共享")
    for index, p in enumerate((target, *target.parents)):
        if p.name.casefold() in BLOCKED or p.name.casefold().startswith(("onedrive", "google drive")):
            raise ValueError("跳过系统、应用维护及常见同步目录")
        s = p.lstat()
        attrs = getattr(s, "st_file_attributes", 0)
        is_wof_leaf = resource and index == 0 and getattr(s, "st_reparse_tag", 0) == WOF_TAG
        if stat.S_ISLNK(s.st_mode) or ((attrs & REPARSE) and not is_wof_leaf):
            raise ValueError("路径含符号链接、联接或重解析点")
        if index == 0 and resource:
            if not stat.S_ISREG(s.st_mode) or not s.st_ino or s.st_nlink != 1 or attrs & ATTR_UNSAFE:
                raise ValueError("不是可安全处理的独立普通文件")
        elif not stat.S_ISDIR(s.st_mode):
            raise ValueError("路径不是普通目录")
    return target

def sig(p):
    s = p.stat()
    return s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns

class _Cancelled(Exception):
    pass

def _check_cancel(cancel):
    if cancel is not None and cancel.is_set():
        raise _Cancelled

def digest(p, cancel=None):
    if cancel is None:
        with p.open("rb") as f:
            return hashlib.file_digest(f, "sha256").hexdigest()
    _check_cancel(cancel)
    h = hashlib.sha256()
    with p.open("rb") as f:
        while True:
            _check_cancel(cancel)
            chunk = f.read(1024 * 1024)
            if not chunk:
                return h.hexdigest()
            h.update(chunk)

@dataclass(frozen=True)
class Entry:
    relative: str
    signature: tuple
    hash: str
    bytes_before: int
    hint: str = "XPRESS8K"

@dataclass(frozen=True)
class Plan:
    root: Path
    identity: str
    relative_root: str
    entries: tuple[Entry, ...]
    skipped: int
    recovery_token: str | None = None
    skip_reasons: tuple[tuple[str, int], ...] = ()
    next_cursor: str | None = None


@dataclass
class BatchDetails:
    unknown_allocation: int = 0
    no_gain: dict = field(default_factory=dict)

class WindowsWof:
    def __init__(self):
        if os.name != "nt":
            raise RuntimeError("实际压缩只支持 Windows NTFS")
        self.k = ctypes.WinDLL("kernel32", use_last_error=True)
        self.wof = ctypes.WinDLL("Wofutil", use_last_error=True)
        def bind(lib, name, args, result):
            func = getattr(lib, name)
            func.argtypes, func.restype = args, result
            return func
        self.volume_path = bind(self.k,"GetVolumePathNameW",[w.LPCWSTR,w.LPWSTR,w.DWORD],w.BOOL)
        self.volume_name = bind(self.k,"GetVolumeNameForVolumeMountPointW",[w.LPCWSTR,w.LPWSTR,w.DWORD],w.BOOL)
        self.volume_type = bind(self.k,"GetDriveTypeW",[w.LPCWSTR],w.UINT)
        self.volume_info = bind(self.k,"GetVolumeInformationW",[w.LPCWSTR,w.LPWSTR,w.DWORD,
            ctypes.POINTER(w.DWORD),ctypes.POINTER(w.DWORD),ctypes.POINTER(w.DWORD),w.LPWSTR,w.DWORD],w.BOOL)
        self.is_external = bind(self.wof,"WofIsExternalFile",[w.LPCWSTR,ctypes.POINTER(w.BOOL),
            ctypes.POINTER(w.ULONG),w.LPVOID,ctypes.POINTER(w.ULONG)],ctypes.c_long)
        self.get_bytes = bind(self.k,"GetCompressedFileSizeW",[w.LPCWSTR,ctypes.POINTER(w.DWORD)],w.DWORD)
        sysdir=ctypes.create_unicode_buffer(32768)
        if not self.k.GetSystemDirectoryW(sysdir,len(sysdir)):
            raise ctypes.WinError(ctypes.get_last_error())
        self.sysdir = Path(sysdir.value)

    def volume(self, path):
        base=ctypes.create_unicode_buffer(32768)
        guid=ctypes.create_unicode_buffer(128)
        name=ctypes.create_unicode_buffer(64)
        serial=w.DWORD()
        if not self.volume_path(str(path),base,len(base)) or self.volume_type(base.value) not in (2,3):
            raise ValueError("不是本机或外接本地盘")
        if not self.volume_info(base.value,None,0,ctypes.byref(serial),None,None,name,len(name)) or name.value != "NTFS":
            raise ValueError("只支持 NTFS；exFAT/FAT32 不可以透明压缩")
        if not self.volume_name(base.value,guid,len(guid)):
            raise ctypes.WinError(ctypes.get_last_error())
        return (guid.value.casefold()+str(serial.value), str(path.relative_to(Path(base.value))))

    def auto_safe(self,path):
        # Fail closed: only the fixed volume hosting this Windows installation;
        # a fixed drive letter by itself does not rule out a USB disk.
        base=ctypes.create_unicode_buffer(32768)
        sys_drive=self.sysdir.drive
        if not self.volume_path(str(path),base,len(base)):
            return False
        if base.value.casefold()!= (sys_drive+chr(92)).casefold() or self.volume_type(base.value)!=3:
            return False
        create=self.k.CreateFileW
        create.argtypes=[w.LPCWSTR,w.DWORD,w.DWORD,w.LPVOID,w.DWORD,w.DWORD,w.HANDLE]
        create.restype=w.HANDLE
        handle=create(chr(92)*2+"."+chr(92)+sys_drive,0,3,None,3,0,None)
        if handle is None or handle==ctypes.c_void_p(-1).value:
            return False
        close=self.k.CloseHandle
        close.argtypes=[w.HANDLE]; close.restype=w.BOOL
        control=self.k.DeviceIoControl
        control.argtypes=[w.HANDLE,w.DWORD,w.LPVOID,w.DWORD,w.LPVOID,w.DWORD,ctypes.POINTER(w.DWORD),w.LPVOID]
        control.restype=w.BOOL
        try:
            query=ctypes.create_string_buffer(12)
            out=ctypes.create_string_buffer(4096)
            got=w.DWORD()
            if not control(handle,0x2D1400,query,len(query),out,len(out),ctypes.byref(got),None) or got.value<36:
                return False
            bus=struct.unpack_from("<I",out.raw,28)[0]
            return out.raw[10]==0 and bus in (3,11,17) # ATA, SATA, NVMe; USB is rejected.
        finally:
            close(handle)

    def provider(self,p):
        flag, mode=w.BOOL(),w.ULONG()
        if self.is_external(str(p),ctypes.byref(flag),ctypes.byref(mode),None,None) != 0:
            raise OSError("无法确认文件的压缩状态")
        return mode.value if flag.value else 0

    def occupied(self,p):
        high=w.DWORD()
        ctypes.set_last_error(0)
        low=self.get_bytes(str(p),ctypes.byref(high))
        if low == 0xffffffff and ctypes.get_last_error():
            raise ctypes.WinError(ctypes.get_last_error())
        return (high.value << 32) | low

    def running_names(self):
        cmd = self.sysdir / "tasklist.exe"
        result = subprocess.run([str(cmd), "/FO", "CSV", "/NH"], capture_output=True,
                                creationflags=subprocess.CREATE_NO_WINDOW, timeout=15, check=True)
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        open_process = kernel.OpenProcess
        open_process.argtypes = (w.DWORD, w.BOOL, w.DWORD)
        open_process.restype = w.HANDLE
        image_path = kernel.QueryFullProcessImageNameW
        image_path.argtypes = (w.HANDLE, w.DWORD, w.LPWSTR, ctypes.POINTER(w.DWORD))
        image_path.restype = w.BOOL
        close = kernel.CloseHandle
        close.argtypes = (w.HANDLE,)
        close.restype = w.BOOL
        names, identities = {}, {}
        for encoding in ("oem", "mbcs", "utf-8"):
            for row in csv.reader(io.StringIO(result.stdout.decode(encoding, errors="replace"))):
                if len(row) < 5 or not row[1].isdigit():
                    continue
                pid = int(row[1])
                if pid not in identities:
                    path = None
                    handle = open_process(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
                    if handle:
                        try:
                            name = ctypes.create_unicode_buffer(32768)
                            length = w.DWORD(len(name))
                            if image_path(handle, 0, name, ctypes.byref(length)):
                                path = name.value
                        finally:
                            close(handle)
                    identities[pid] = path
                path = identities[pid]
                names.setdefault(row[0].casefold(), set()).add(path)
                if path:
                    names.setdefault(Path(path).name.casefold(), set()).add(path)
        return names

    def run(self,p,algorithm,identity):
        # No wildcard, recursion, shell, or arbitrary executable path.
        current, rel = self.volume(p)
        if current != identity:
            raise ValueError("目标卷已发生变化")
        # Anchor the command to the volume GUID, not to a reusable drive letter.
        prefix = identity.split("}"+chr(92),1)[0]
        if not prefix.casefold().startswith(chr(92)*2+"?"+chr(92)+"volume{"):
            raise ValueError("无法取得可绑定的卷路径")
        anchored = prefix+"}"+chr(92)+rel
        if sig(p) != sig(Path(anchored)):
            raise ValueError("盘符路径与卷路径不是同一份文件")
        cmd=[str(self.sysdir/"compact.exe"),"/C" if algorithm else "/U",
             "/EXE:"+algorithm if algorithm else "/EXE",anchored]
        result=subprocess.run(cmd,capture_output=True,creationflags=subprocess.CREATE_NO_WINDOW,
                              timeout=120,check=False)
        if result.returncode:
            raise OSError(f"Windows compact 返回 {result.returncode}")

def _guard_running(root,running):
    if not running:
        raise OSError("无法确认当前运行的程序，不进行压缩或还原")
    # An unreadable ordinary folder is not evidence that nothing is running.
    def scan_failed(error):
        raise OSError("无法核对目录中的运行状态；本轮不压缩或还原") from error

    for directory, dirs, files in os.walk(root,onerror=scan_failed,followlinks=False):
        accepted=[]
        for name in dirs:
            try:
                child=Path(directory)/name
                path_check(root,child.relative_to(root))
            except ValueError:
                continue  # Deliberately excluded directory or link, outside this operation.
            except OSError as exc:
                scan_failed(exc)
            accepted.append(name)
        dirs[:] = accepted
        for name in files:
            key = name.casefold()
            if not key.endswith(".exe") or key not in running:
                continue
            target = Path(directory) / name
            paths = running[key] if isinstance(running, dict) else (None,)
            for process in paths:
                try:
                    same = process is None or os.path.samefile(target, process)
                except OSError:
                    same = True
                if same:
                    raise ValueError("目录里有可能正在运行的程序；退出软件后再操作")


def _ordinary_child(root,p):
    try:
        path_check(root,p.relative_to(root))
        return True
    except (ValueError,OSError):
        return False

def suggested_algo(p, size):
    """Sample the start, middle and end; the final savings are measured by Windows."""
    block = min(max(1, size // 3), 65536)
    raw=encoded=0
    with p.open("rb") as f:
        for position in sorted({0,max(0,(size-block)//2),max(0,size-block)}):
            f.seek(position)
            sample=f.read(block)
            if len(sample)!=block: raise OSError("预览时文件大小变化")
            raw+=len(sample); encoded+=len(zlib.compress(sample,1))
    if not raw or encoded/raw>0.94:
        return ""
    if size>=8*1024*1024 and encoded/raw<=0.60:
        return "LZX"
    return "XPRESS4K" if size<1024*1024 else "XPRESS8K"

def _scan_order(relative):
    path = Path(relative)
    return path.parts[:-1], path.name


def plan(root, api, *, cancel=None, after=None, cooling=None):
    root=path_check(root)
    identity, relroot=api.volume(root)
    relroot=relroot.casefold()
    entries, skipped = [], {}
    def skip(reason):
        skipped[reason] = skipped.get(reason, 0) + 1

    def preview(next_cursor=None):
        return Plan(root, identity, relroot, tuple(entries), sum(skipped.values()),
                    skip_reasons=tuple(skipped.items()), next_cursor=next_cursor)

    def verify():
        if cancel and cancel.is_set():
            raise ValueError("预览已取消")
        if scope(root,api)!=(identity,relroot):
            raise OSError("磁盘或目录已变化，请重新选择和预览")
    def scan_error(_):
        skip("无法读取目录")

    cursor = _scan_order(after) if after else None
    for directory, dirs, files in os.walk(root, followlinks=False, onerror=scan_error):
        verify()
        dirs[:] = sorted(n for n in dirs if _ordinary_child(root,Path(directory)/n))
        for n in sorted(files):
            if cancel and cancel.is_set():
                raise ValueError("预览已取消")
            p=Path(directory)/n
            if p.suffix.casefold() not in SUFFIXES:
                continue
            try:
                rel = str(p.relative_to(root))
                if cursor is not None and _scan_order(rel) <= cursor:
                    continue
                path_check(root, rel, resource=True)
                prior=sig(p)
                if prior[2] < 65536:
                    skip("文件小于 64 KiB")
                    continue
                if getattr(p.lstat(),"st_file_attributes",0) & REPARSE or api.volume(p)[0] != identity:
                    skip("重解析点或卷不一致")
                    continue
                if api.provider(p) != 0:
                    skip("已有压缩或提供程序状态不适用")
                    continue
                hint=suggested_algo(p,prior[2])
                if not hint:
                    skip("抽样收益不足")
                    continue
                if cooling and cooling(rel, prior, hint):
                    skip("压缩状态此前未改变，等待再次尝试")
                    continue
                bits=digest(p,cancel)
                if sig(p) != prior:
                    raise OSError("生成预览时文件发生变化")
                entries.append(Entry(rel, prior, bits, _occupied(api, p), hint))
            except _Cancelled:
                raise ValueError("预览已取消") from None
            except (OSError,ValueError):
                skip("身份、属性或内容未能核实")
            if len(entries) == MAX_FILES:
                verify()
                return preview(entries[-1].relative)
    verify()
    return preview()

class Journal:
    def __init__(self,directory, identity, relative_root):
        self.directory=Path(directory)
        label=hashlib.sha256((identity+"\n"+relative_root).encode()).hexdigest()
        self.path=self.directory/(label+".json")
        self.identity,self.relative_root=identity,relative_root
    def read(self):
        if not self.path.exists(): return {}
        data=json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(data,dict) or data.get("identity")!=self.identity or data.get("root")!=self.relative_root:
            raise ValueError("恢复记录与当前磁盘和目录不一致")
        entries=data.get("entries")
        if not isinstance(entries,dict):
            raise ValueError("恢复记录格式无效；原记录已保留")
        for rel,item in entries.items():
            signature = item.get("signature") if isinstance(item,dict) else None
            checksum = item.get("hash") if isinstance(item,dict) else None
            if (not isinstance(rel,str) or not rel or not isinstance(signature,list) or len(signature)!=4
                    or any(type(n) is not int for n in signature)
                    or not isinstance(checksum,str) or len(checksum)!=64
                    or any(c not in "0123456789abcdef" for c in checksum)):
                raise ValueError("恢复记录格式无效；原记录已保留")
        return entries
    def record_allocation(self, relative, allocation):
        log = self.path.with_suffix(".allocation.jsonl")
        with log.open("a", encoding="utf-8") as stream:
            print(json.dumps({"path": relative, **allocation}, ensure_ascii=False), file=stream)

    @staticmethod
    def mark(entries):
        encoded=json.dumps(entries,ensure_ascii=False,sort_keys=True,separators=(",",":")).encode()
        return hashlib.sha256(encoded).hexdigest()

    def write(self,entries):
        self.directory.mkdir(parents=True,exist_ok=True)
        fd,tmp=tempfile.mkstemp(prefix=".cold-",dir=self.directory)
        try:
            with os.fdopen(fd,"w",encoding="utf-8") as f:
                json.dump(dict(identity=self.identity,root=self.relative_root,entries=entries),f,ensure_ascii=False)
                f.flush(); os.fsync(f.fileno())
            os.replace(tmp,self.path)
        finally:
            Path(tmp).unlink(missing_ok=True)

@contextmanager
def _volume_lock(directory, identity):
    # One mutating run per volume across copies of the app using these settings.
    # The OS releases the lock when the handle/process exits, even after a crash.
    directory = Path(directory)
    locks = directory.parent / (directory.name + "-locks")
    locks.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(identity.encode("utf-8")).hexdigest()
    with (locks / (key+".lock")).open("a+b") as stream:
        stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise ValueError("同一磁盘已有压缩或还原操作，或无法取得操作锁；请稍后重试。") from exc
        yield


def scope(path,api):
    identity, relroot=api.volume(path)
    return identity, relroot.casefold()


def recovery_preview(root, api, journal_dir, *, cancel=None):
    """Check only recorded paths and filesystem metadata, with no reads of file contents."""
    p = restore_scope(root, api)
    journal = Journal(journal_dir, p.identity, p.relative_root)
    rows = []
    records=journal.read()
    for rel, data in records.items():
        if cancel is not None and cancel.is_set():
            raise ValueError("已取消检查。")
        if scope(p.root, api) != (p.identity, p.relative_root):
            raise ValueError("磁盘已经断开或更换，恢复记录已保留。")
        try:
            target = path_check(p.root, rel, resource=True)
            if (target.suffix.casefold() not in SUFFIXES or api.volume(target)[0] != p.identity
                    or sig(target)[:3] != tuple(data["signature"][:3])):
                label = "文件已变，不可直接还原"
            else:
                provider = api.provider(target)
                label = {0: "当前未压缩（可能是上次中断）",
                         2: "已压缩，执行还原前再校验文件内容"}.get(provider, "压缩类型不匹配")
        except FileNotFoundError:
            label = "找不到原文件，记录保留"
        except (OSError, ValueError):
            label = "暂无法确认，记录保留"
        rows.append((rel, label))
    if cancel is not None and cancel.is_set():
        raise ValueError("已取消检查。")
    if scope(p.root, api) != (p.identity, p.relative_root):
        raise ValueError("磁盘已经断开或更换，恢复记录已保留。")
    return replace(p,recovery_token=Journal.mark(records)), tuple(rows)

@dataclass(frozen=True)
class RestoreCapacity:
    free: int
    growth: int
    scratch: int
    candidates: int

    @property
    def required(self):
        return self.growth + self.scratch


def _occupied(api, path):
    try:
        value = api.occupied(path)
    except OSError:
        return None
    return value if type(value) is int and value >= 0 else None


def _free_space(api, root):
    if hasattr(api, "free_space"):
        return api.free_space(root)
    return shutil.disk_usage(root).free


def _restore_tasks(records, selection):
    if selection is None:
        return list(records.items())
    chosen = set(selection)
    if not chosen or not chosen.issubset(records):
        raise ValueError("还原选择已经变化，请重新检查记录。")
    return [(rel, data) for rel, data in records.items() if rel in chosen]


def _capacity(root, identity, tasks, api, cancel=None):
    growth = scratch = candidates = 0
    for rel, data in tasks:
        _check_cancel(cancel)
        try:
            p = path_check(root, rel, resource=True)
            current = sig(p)
            if (api.volume(p)[0] != identity or current[:3] != tuple(data["signature"][:3])
                    or api.provider(p) != 2):
                continue
        except (OSError, ValueError):
            continue
        used = _occupied(api, p)
        candidates += 1
        growth += max(0, current[2] - (used or 0))
        scratch = max(scratch, current[2])
    return RestoreCapacity(_free_space(api, root), growth, scratch, candidates)


def restore_capacity(preview, api, journal_dir, *, selection=None, cancel=None):
    if scope(preview.root, api) != (preview.identity, preview.relative_root):
        raise ValueError("磁盘或目录已换，请重新预览。")
    records = Journal(journal_dir, preview.identity, preview.relative_root).read()
    if preview.recovery_token is not None and Journal.mark(records) != preview.recovery_token:
        raise ValueError("还原记录已变化，请重新检查。")
    capacity = _capacity(preview.root, preview.identity, _restore_tasks(records, selection), api, cancel)
    if scope(preview.root, api) != (preview.identity, preview.relative_root):
        raise ValueError("容量核对期间磁盘或目录已换。")
    return capacity


def apply(preview, api, journal_dir, *, algorithm=None, cancel=None, verify_step=None,
          selection=None, retry_uncompressed=False, details=None):
    if algorithm is not None and algorithm not in (*ALGORITHMS,"AUTO"):
        raise ValueError("不支持的压缩方案")
    root=path_check(preview.root)
    identity, relroot=scope(root,api)
    if (identity,relroot)!=(preview.identity,preview.relative_root):
        raise ValueError("磁盘或目录已换，请重新选择和预览")
    with _volume_lock(journal_dir,identity):
        if cancel is not None and cancel.is_set():
            return 0,0,0,"已取消"
        return _apply_locked(preview, api, journal_dir, root, identity, relroot,
                             algorithm, cancel, verify_step, selection, retry_uncompressed, details)


def _apply_locked(preview, api, journal_dir, root, identity, relroot, algorithm,
                  cancel, verify_step, selection, retry_uncompressed, details):
    _guard_running(root,api.running_names())
    journal=Journal(journal_dir,identity,relroot)
    records=journal.read()
    if not algorithm and preview.recovery_token is not None and Journal.mark(records)!=preview.recovery_token:
        raise ValueError("还原记录已变化，请重新检查后再确认。")
    tasks = [(e.relative, asdict(e)) for e in preview.entries] if algorithm else _restore_tasks(records, selection)
    done = unchanged = bytes_saved = unknown = 0
    missing = []

    def result(reason=""):
        if details is not None:
            details.unknown_allocation = unknown
        elif unknown:
            suffix = f"{unknown} 项占用读数未知，净差仅汇总有完整读数的项目"
            reason = "；".join(part for part in (reason, suffix) if part)
        return done, unchanged, bytes_saved, reason

    if not algorithm and tasks:
        try:
            capacity = _capacity(root, identity, tasks, api, cancel)
        except _Cancelled:
            return result("已取消，保留还原记录")
        if capacity.free < capacity.required:
            return result(f"卷可用空间不足（可用 {capacity.free:,} 字节，预计需要 {capacity.required:,} 字节），已保留还原记录")
    for rel,data in tasks:
        if cancel and cancel.is_set(): break
        try:
            if verify_step and not verify_step():
                return result("电脑有活动或软件已启动，停止本轮自动压缩")
            if scope(root,api)!=(identity,relroot):
                raise ValueError("文件或外接盘已发生变化")
            try:
                p=path_check(root,rel,resource=True)
            except FileNotFoundError:
                if algorithm or scope(root,api)!=(identity,relroot):
                    raise
                # Updates may remove one binary. Keep its journal record and
                # continue restoring verified siblings on the same volume.
                missing.append(rel)
                unchanged+=1
                continue
            prior=tuple(data["signature"])
            current=sig(p)
            if p.suffix.casefold() not in SUFFIXES or api.volume(p)[0]!=identity or current[:3]!=prior[:3]:
                raise ValueError("磁盘、文件身份或大小已变")
            # WOF operations may change timestamps; digest and NTFS file identity still must match.
            if (algorithm and current!=prior) or digest(p,cancel)!=data["hash"] or sig(p)!=current:
                raise ValueError("文件已变化，请先核对原文件")
            provider=api.provider(p)
            if algorithm and (provider or (rel in records and not retry_uncompressed)
                              or getattr(p.lstat(),"st_file_attributes",0)&REPARSE):
                unchanged+=1; continue
            if not algorithm and provider==0:
                records.pop(rel,None);journal.write(records)
                unchanged+=1; continue
            if not algorithm and provider!=2:
                raise ValueError("不是工具识别的 WOF 压缩文件")
            before = _occupied(api, p)
            if verify_step and not verify_step():
                return result("电脑有活动或软件已启动，停止本轮自动压缩")
            _check_cancel(cancel)
            choice=data.get("hint") if algorithm=="AUTO" else algorithm
            if algorithm and choice not in ALGORITHMS:
                raise ValueError("预览没有可用的压缩算法")
            if algorithm:
                original_record = records.get(rel)
                records[rel]=data
                journal.write(records) # Save recoverable intent before invoking native operation.
            if scope(root,api)!=(identity,relroot) or sig(p)!=current:
                raise ValueError("文件或外接盘已发生变化")
            _check_cancel(cancel)
            if not algorithm:
                needed = max(0, current[2] - (before or 0)) + current[2]
                if _free_space(api, root) < needed:
                    return result(f"{rel}：剩余空间不足，已保留未完成的还原记录")
            elif retry_uncompressed and verify_step and not verify_step():
                if original_record is None:
                    records.pop(rel)
                else:
                    records[rel] = original_record
                journal.write(records)
                return result("运行状态或策略已变化，停止本轮自动压缩")
            api.run(p,choice,identity)
            if scope(root,api)!=(identity,relroot) or sig(p)[:3]!=prior[:3] or digest(p)!=data["hash"]:
                raise ValueError("操作后无法核对原始数据；记录保留，停止")
            finished_signature = sig(p)
            if finished_signature[:3] != prior[:3]:
                raise ValueError("操作后文件身份已变化；记录保留，停止")
            after = _occupied(api, p)
            actual_provider = api.provider(p)
            if not algorithm and actual_provider != 0:
                raise ValueError("Windows 未确认已解除压缩")
            if algorithm and actual_provider not in (0, 2):
                raise ValueError("Windows 返回未知的压缩状态")
            if before is None or after is None:
                unknown += 1
                delta = None
            else:
                delta = before - after
                bytes_saved += delta
            allocation = {"provider_before": provider, "provider_after": actual_provider,
                          "before": before, "after": after, "bytes_saved": delta}
            if actual_provider != provider:
                done += 1
            else:
                unchanged += 1
                if details is not None and algorithm and actual_provider == 0:
                    details.no_gain[rel] = (finished_signature, choice)
            if actual_provider == 0:
                records.pop(rel, None)
            else:
                data["allocation"] = allocation
                records[rel] = data
            journal.write(records)
            journal.record_allocation(rel, allocation)
        except _Cancelled:
            break
        except (OSError,ValueError,subprocess.SubprocessError) as exc:
            return result(f"{rel}：{exc}")
    notes=[]
    if cancel and cancel.is_set():
        notes.append("已取消，保留已完成记录")
    if missing:
        names="、".join(missing[:3])
        notes.append(f"{len(missing)} 个原路径不存在，已保留恢复记录：{names}" +
                     ("等" if len(missing)>3 else ""))
    return result("；".join(notes))

def restore_scope(root,api):
    root=path_check(root)
    return Plan(root,*scope(root,api),(),0)
