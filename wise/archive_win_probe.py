"""Windows identity checks, with guarded handle access for archive operations."""
from contextlib import contextmanager, ExitStack
from dataclasses import dataclass
from functools import lru_cache
import os
from pathlib import PureWindowsPath
import re
import struct

_GUID_PATH = re.compile(r"^\\\\\?\\volume\{([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})\}\\(.*)$")
_REPARSE, _DIRECTORY, _SYMLINK = 0x400, 0x10, 0xA000000C
_UNSUPPORTED = 0x1000 | 0x4000 | 0x200 | 0x40000 | 0x400000 | 0x4 | 0x800


def guid_path(volume, relative=""):
    return "\\\\?\\Volume{" + volume + "}\\" + relative


def extended(path):
    name = str(path)
    return name if name.startswith("\\\\?\\") else "\\\\?\\" + name


@dataclass(frozen=True)
class NativeEvidence:
    volume: str
    file_id: str
    parent_id: str
    attributes: int
    tag: int
    read_access_descriptor: bytes


def _split_guid_path(value):
    pieces = _GUID_PATH.fullmatch(value.casefold())
    if not pieces:
        raise ValueError("无法确认文件所在的本地卷。")
    return pieces.group(1), pieces.group(2)


@lru_cache(maxsize=1)
def _api():
    if os.name != "nt":
        raise OSError("只有 Windows 支持此检查。")
    import ctypes as c
    from ctypes import wintypes as w
    k = c.WinDLL("kernel32", use_last_error=True)
    a = c.WinDLL("advapi32", use_last_error=True)

    def bind(dll, name, args, result):
        fn = getattr(dll, name)
        fn.argtypes, fn.restype = args, result
        return fn

    return (
        c, w,
        bind(k,"CreateFileW",(w.LPCWSTR,w.DWORD,w.DWORD,w.LPVOID,w.DWORD,w.DWORD,w.HANDLE),w.HANDLE),
        bind(k,"CloseHandle",(w.HANDLE,),w.BOOL),
        bind(k,"GetFileInformationByHandleEx",(w.HANDLE,c.c_int,w.LPVOID,w.DWORD),w.BOOL),
        bind(k,"GetFinalPathNameByHandleW",(w.HANDLE,w.LPWSTR,w.DWORD,w.DWORD),w.DWORD),
        bind(k,"GetVolumeInformationByHandleW",(w.HANDLE,w.LPWSTR,w.DWORD,c.POINTER(w.DWORD),
             c.POINTER(w.DWORD),c.POINTER(w.DWORD),w.LPWSTR,w.DWORD),w.BOOL),
        bind(a,"GetKernelObjectSecurity",(w.HANDLE,w.DWORD,w.LPVOID,w.DWORD,c.POINTER(w.DWORD)),w.BOOL),
    )


@contextmanager
def _open(path, *, leaf=False, rename_access=False, create_new=False, read_control=False):
    c, _, create, close, _, _, _, _ = _api()
    # No sharing delete or write at the leaf. Open the reparse point itself.
    access = 0x80 | (0x20000 | 1 if leaf else 0)
    if read_control:
        access |= 0x20000
    if rename_access:
        if not leaf:
            raise ValueError("Only leaf files may be opened for rename.")
        access |= 0x10000  # DELETE access is required for rename, not used to delete.
    share = 1 if leaf else 3
    if create_new:
        if not leaf:
            raise ValueError("Only leaf files may be created.")
        access |= 0x40000000 | 0x40000 | 0x80000  # GENERIC_WRITE, WRITE_DAC, WRITE_OWNER
        share = 0
    h = create(extended(path), access, share, None, 1 if create_new else 3, 0x02200000, None)
    if h in (None, c.c_void_p(-1).value):
        raise c.WinError(c.get_last_error())
    try:
        yield h
    finally:
        close(h)


def _identity(h):
    c, _, _, _, info, final, _, _ = _api()
    identity, attrs = c.create_string_buffer(24), c.create_string_buffer(8)
    if not info(h, 18, identity, len(identity)) or not info(h, 9, attrs, len(attrs)):
        raise c.WinError(c.get_last_error())
    p = c.create_unicode_buffer(32768)
    n = final(h,p,len(p),9)
    if not 0 < n < len(p):
        raise OSError("无法读取打开文件的卷身份。")
    flags, tag = struct.unpack("<II",attrs.raw)
    fid = identity.raw[8:].hex()
    if not int(fid, 16):
        raise ValueError("不能确认文件身份。")
    return (*_split_guid_path(p.value), fid, flags, tag)


def security_descriptor(h, flags):
    c, w, _, _, _, _, _, get = _api()
    needed = w.DWORD()
    get(h, flags, None, 0, c.byref(needed))
    if c.get_last_error() != 122 or not 20 <= needed.value <= 128*1024:
        raise OSError("无法确认文件的访问权限。")
    size = needed.value
    b = c.create_string_buffer(size)
    if not get(h, flags, b, size, c.byref(needed)):
        raise c.WinError(c.get_last_error())
    return b.raw[:needed.value]


def _permissions(h):
    """Owner, group and DACL only. Not proof of SACL or metadata preservation."""
    descriptor = security_descriptor(h, 7)
    revision, _, control, owner, _, _, dacl = struct.unpack_from("<BBHIIII", descriptor)
    if revision != 1 or not (control & 0x8004) == 0x8004 or not owner or not dacl:
        raise ValueError("无法确认文件具有明确的访问权限。")
    return descriptor


def information(handle, kind, size):
    c, _, _, _, info, _, _, _ = _api()
    buffer = c.create_string_buffer(size)
    if not info(handle, kind, buffer, size):
        raise c.WinError(c.get_last_error())
    return buffer.raw


def require_single_link(handle):
    links, delete_pending, directory = struct.unpack_from("<IBB", information(handle, 1, 24), 16)
    if links != 1 or delete_pending or directory:
        raise ValueError("文件已有硬链接，或状态不允许归档。")


@contextmanager
def _locked_directory(p, *, guard_case=False):
    guid_anchor = _GUID_PATH.fullmatch(p.anchor.casefold())
    if not guid_anchor and not re.fullmatch(r"[a-zA-Z]:\\", p.anchor):
        raise ValueError("请选择本地磁盘上的目录。")
    if any(x == ".." or x.endswith((".", " ")) or ":" in x for x in p.parts[1:]):
        raise ValueError("目录路径不受支持。")
    with ExitStack() as held:
        prefix = PureWindowsPath(p.anchor)
        expected = guid_anchor.group(1) if guid_anchor else None
        for segment in (None, *p.parts[1:]):
            if segment is not None:
                prefix /= segment
            h = held.enter_context(_open(prefix))
            volume, name, parent_id, flags, _ = _identity(h)
            if flags & _REPARSE or not flags & _DIRECTORY:
                raise ValueError("目录经过链接或挂载点，不做智能去重。")
            if name != "\\".join(prefix.parts[1:]).casefold() or expected not in (None, volume):
                raise ValueError("文件夹或所在磁盘发生变化。")
            if guard_case:
                _require_ntfs(h)
                if struct.unpack("<I", information(h, 23, 4))[0] & 1:
                    raise ValueError("跳过启用了大小写敏感的目录。")
            expected, parent = volume, h
        yield expected, parent_id, parent


def _require_ntfs(handle):
    c, _, _, _, _, _, info_volume, _ = _api()
    fs = c.create_unicode_buffer(32)
    if not info_volume(handle, None, 0, None, None, None, fs, len(fs)) or fs.value.upper() != "NTFS":
        raise ValueError("智能去重仅验证本地 NTFS 文件。")


@contextmanager
def _locked_leaf(path, *, managed_link=False, rename_access=False, guard_case=False):
    """Hold the verified file and its non-junction parents until the caller finishes."""
    p = PureWindowsPath(path)
    if len(p.parts) < 2 or p.name == ".." or p.name.endswith((".", " ")) or ":" in p.name:
        raise ValueError("文件路径不受支持。")
    with (_locked_directory(p.parent, guard_case=guard_case) as (expected, parent_id, parent),
          _open(p, leaf=True, rename_access=rename_access) as h):
        volume, name, fid, flags, tag = _identity(h)
        if expected != volume or name != "\\".join(p.parts[1:]).casefold():
            raise ValueError("文件或所在磁盘发生变化。")
        _require_ntfs(h)
        if flags & (_DIRECTORY | _UNSUPPORTED):
            raise ValueError("不处理特殊存储文件或目录。")
        if managed_link:
            if not flags & _REPARSE or tag != _SYMLINK:
                raise ValueError("原位置不是文件符号链接。")
        elif flags & _REPARSE:
            raise ValueError("选定对象已是链接或重解析文件。")
        yield NativeEvidence(volume,fid,parent_id,flags,tag,_permissions(h)), h, parent


def inspect(path, *, managed_link=False):
    """Bind identification and permission reads to pinned, non-junction parents."""
    with _locked_leaf(path, managed_link=managed_link) as (evidence, _, _):
        return evidence


def inspect_directory(path):
    """Confirm that this directory and every ancestor are on the same NTFS volume."""
    import shutil

    with _locked_directory(PureWindowsPath(path)) as (volume, _, handle):
        _require_ntfs(handle)
        return volume, shutil.disk_usage(path).free

