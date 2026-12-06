"""Handle-bound NTFS operations for managed smart-dedup transactions."""
from contextlib import contextmanager
import ctypes as c
from ctypes import wintypes as w
from dataclasses import dataclass
from functools import lru_cache
import hashlib
import os
from pathlib import PureWindowsPath
import struct

from .archive_journal import _relative
from .archive_win_content import _default_stream, _read_api, verify_held_file
from .archive_win_probe import (
    _identity, _locked_directory, _locked_leaf, _open, _permissions, NativeEvidence,
    extended, guid_path, information, require_single_link, security_descriptor,
)
from .archive_win_rename import _rename_api, rename_held
from .disk import _check

VAULT_NAME = ".wisefiles-dedup-vault"
PRIVATE_PREFIX = ".wisefiles-dedup-"
_READONLY = 1
_ARCHIVE = 32
_NORMAL = 128
_SUPPORTED_ATTRIBUTES = _READONLY | _ARCHIVE | _NORMAL


@lru_cache(maxsize=1)
def _windows():
    k = c.WinDLL("kernel32", use_last_error=True)
    n = c.WinDLL("ntdll")

    def bind(dll, name, args, result=w.BOOL):
        fn = getattr(dll, name)
        fn.argtypes, fn.restype = args, result
        return fn

    return (
        bind(k, "SetFilePointerEx", (w.HANDLE, c.c_longlong, c.POINTER(c.c_longlong), w.DWORD)),
        bind(k, "WriteFile", (w.HANDLE, w.LPCVOID, w.DWORD, c.POINTER(w.DWORD), w.LPVOID)),
        bind(k, "FlushFileBuffers", (w.HANDLE,)),
        bind(n, "NtQueryInformationFile", (w.HANDLE, w.LPVOID, w.LPVOID, w.ULONG, w.ULONG), c.c_long),
        bind(k, "GetVolumePathNamesForVolumeNameW", (w.LPCWSTR, w.LPWSTR, w.DWORD, c.POINTER(w.DWORD))),
    )


def physical_path(volume, relative):
    return PureWindowsPath(guid_path(volume, str(_relative(relative)) if relative else ""))


def display_path(volume, relative, fallback):
    mounts = c.create_unicode_buffer(32768)
    size = w.DWORD()
    if _windows()[4](guid_path(volume), mounts, len(mounts), c.byref(size)):
        for root in mounts[:size.value].split("\0"):
            if len(root) == 3 and root[1:] == ":\\":
                return str(PureWindowsPath(root) / relative)
    return fallback


@contextmanager
def directory(path, *, volume=None, folder_id=None):
    with _locked_directory(PureWindowsPath(path), guard_case=True) as (actual, fid, handle):
        if volume not in (None, actual) or folder_id not in (None, fid):
            raise ValueError("原卷或目录身份已变化。")
        yield actual, fid, handle


def _basic(handle):
    return struct.unpack("<qqqqI4x", information(handle, 0, 40))


def _acl_key(blob):
    import win32security as security

    sd = security.SECURITY_DESCRIPTOR(blob)
    dacl = sd.GetSecurityDescriptorDacl()
    if dacl is None:
        raise ValueError("文件权限没有明确的访问列表。")
    entries = []
    for index in range(dacl.GetAceCount()):
        ace = dacl.GetAce(index)
        kind, flags = ace[0]
        if kind not in (0, 1) or len(ace) != 3:
            raise ValueError("文件使用自定义访问规则。")
        entries.append((kind, flags & ~0x10, ace[1], str(ace[2])))
    return str(sd.GetSecurityDescriptorOwner()), str(sd.GetSecurityDescriptorGroup()), tuple(entries)


@lru_cache(maxsize=1)
def _user_sid():
    import win32api
    import win32security as security

    token = security.OpenProcessToken(win32api.GetCurrentProcess(), 8)
    try:
        return security.ConvertSidToStringSid(security.GetTokenInformation(token, security.TokenUser)[0])
    finally:
        token.Close()


def _vault_accounts():
    return {_user_sid(), "S-1-5-18", "S-1-5-32-544"}


def create_vault_directory(path):
    import pywintypes
    import win32file
    import win32security as security

    access = "".join(f"(A;OICI;FA;;;{sid})" for sid in sorted(_vault_accounts()))
    properties = pywintypes.SECURITY_ATTRIBUTES()
    properties.SECURITY_DESCRIPTOR = security.ConvertStringSecurityDescriptorToSecurityDescriptor("D:P" + access, 1)
    try:
        win32file.CreateDirectory(extended(path), properties)
    except pywintypes.error as exc:
        if exc.winerror != 183:
            raise OSError(f"无法创建专用归档目录：{exc}") from exc


def verify_vault_directory(path, folder_id):
    import win32security as security

    with _open(path, read_control=True) as handle:
        _, _, actual, _, _ = _identity(handle)
        if actual != folder_id:
            raise ValueError("归档目录在验证时发生变化。")
        descriptor = security.SECURITY_DESCRIPTOR(_permissions(handle))
        acl = descriptor.GetSecurityDescriptorDacl()
        owner = security.ConvertSidToStringSid(descriptor.GetSecurityDescriptorOwner())
        if (owner not in _vault_accounts() or acl is None
                or not descriptor.GetSecurityDescriptorControl()[0] & 0x1000):
            raise ValueError("归档目录的访问权限没有隔离。")
        accounts = set()
        for index in range(acl.GetAceCount()):
            (kind, flags), mask, sid = acl.GetAce(index)
            if kind != 0 or flags != 3 or mask != 0x1f01ff:
                raise ValueError("归档目录的访问权限发生变化。")
            accounts.add(security.ConvertSidToStringSid(sid))
        if accounts != _vault_accounts():
            raise ValueError("归档目录的访问权限发生变化。")


def _check_access_policy(handle):
    # Read access-affecting SACL entries through READ_CONTROL. Audit ACEs
    # require a separate privilege and are outside the managed-file format.
    descriptor = security_descriptor(handle, 0x70)
    (sacl,) = struct.unpack_from("<I", descriptor, 12)
    if sacl and struct.unpack_from("<H", descriptor, sacl + 4)[0]:
        raise ValueError("文件使用自定义完整性标签、资源属性或访问策略。")


def _check_extended_attributes(handle):
    query = _windows()[3]
    status_block = c.create_string_buffer(2 * c.sizeof(c.c_void_p))
    size = w.ULONG()
    if query(handle, status_block, c.byref(size), c.sizeof(size), 7) < 0 or size.value:
        raise ValueError("文件包含扩展属性或无法核实扩展属性。")


@dataclass(frozen=True)
class Metadata:
    security: str
    created: int
    accessed: int
    modified: int
    attributes: int

    @property
    def access(self):
        return _acl_key(bytes.fromhex(self.security))


def metadata(evidence, handle, *, source=True):
    require_single_link(handle)
    _check_access_policy(handle)
    _check_extended_attributes(handle)
    created, accessed, modified, _, attrs = _basic(handle)
    if attrs & ~_SUPPORTED_ATTRIBUTES:
        raise ValueError("文件具有当前归档无法保留的属性。")
    descriptor = evidence.read_access_descriptor
    if source:
        import win32security as security

        owner = security.SECURITY_DESCRIPTOR(descriptor).GetSecurityDescriptorOwner()
        if security.ConvertSidToStringSid(owner) != _user_sid():
            raise ValueError("文件不属于当前 Windows 用户。")
    return Metadata(descriptor.hex(), created, accessed, modified, attrs)


def _set_metadata(handle, original, *, readonly):
    import win32security as security

    before = bytes.fromhex(original.security)
    old = security.SECURITY_DESCRIPTOR(before)
    current = security.SECURITY_DESCRIPTOR(_permissions(handle))
    owner_changed = old.GetSecurityDescriptorOwner() != current.GetSecurityDescriptorOwner()
    group_changed = old.GetSecurityDescriptorGroup() != current.GetSecurityDescriptorGroup()
    try:
        if owner_changed or group_changed:
            flags = (1 if owner_changed else 0) | (2 if group_changed else 0)
            security.SetSecurityInfo(handle, 1, flags, old.GetSecurityDescriptorOwner(),
                                     old.GetSecurityDescriptorGroup(), None, None)
        protected_dacl = readonly or (old.GetSecurityDescriptorControl()[0] & 0x1000) != 0
        flags = c.c_int32(0x80000004).value if protected_dacl else 4
        if flags != 4 or _acl_key(_permissions(handle)) != original.access:
            security.SetSecurityInfo(handle, 1, flags, None, None, old.GetSecurityDescriptorDacl(), None)
    except security.error as exc:
        raise OSError(f"无法保留原文件的访问权限：{exc}") from exc
    if _acl_key(_permissions(handle)) != original.access:
        raise ValueError("新文件的访问权限与原件不兼容。")
    _check_access_policy(handle)
    attrs = original.attributes
    if readonly:
        attrs = (attrs & ~_NORMAL) | _READONLY
    basic = c.create_string_buffer(struct.pack("<qqqqI4x", original.created, original.accessed,
                                               original.modified, 0, attrs))
    if not _rename_api()(handle, 0, basic, len(basic)):
        raise c.WinError(c.get_last_error())


@dataclass(frozen=True)
class Held:
    path: PureWindowsPath
    evidence: NativeEvidence
    handle: int
    parent: int

    @property
    def file_id(self):
        return self.evidence.file_id

    @property
    def allocation(self):
        return struct.unpack_from("<q", information(self.handle, 1, 24))[0]

    def content(self, size, digest, cancel=None):
        if not _windows()[0](self.handle, 0, None, 0):
            raise c.WinError(c.get_last_error())
        verify_held_file(self.handle, size, digest, cancel=lambda: _check(cancel))

    def matches(self, saved, *, readonly=False):
        actual = metadata(self.evidence, self.handle, source=False)
        expected_attributes = ((saved.attributes & ~_NORMAL) | _READONLY) if readonly else saved.attributes
        if ((actual.created, actual.modified, actual.access, actual.attributes)
                != (saved.created, saved.modified, saved.access, expected_attributes)):
            raise ValueError("原文件或归档对象的时间、属性或访问权限已变化。")

    def link_to(self, volume, relative, *, opened=None):
        require_single_link(self.handle)
        expected = guid_path(volume, relative).casefold()
        if os.readlink(extended(self.path)).casefold() != expected:
            raise ValueError("符号链接的目标已变化。")
        if opened is not None:
            import msvcrt

            with open(extended(self.path), "rb") as stream:
                actual_volume, name, fid, _, _ = _identity(msvcrt.get_osfhandle(stream.fileno()))
                if (actual_volume, name, fid) != (volume, relative.casefold(), opened.file_id):
                    raise ValueError("通过原路径读取到的归档对象不匹配。")

    def rename(self, name):
        rename_held(self.handle, self.parent, name, self.evidence)

    def delete(self):
        require_single_link(self.handle)
        # FileDispositionInfoEx. Delete by identity on this open handle.
        flags = w.DWORD(0x01 | 0x02 | 0x10)
        if not _rename_api()(self.handle, 21, c.byref(flags), c.sizeof(flags)):
            raise c.WinError(c.get_last_error())


@contextmanager
def hold(path, *, volume=None, folder_id=None, file_id=None, link=False, change=False):
    path = PureWindowsPath(path)
    with _locked_leaf(path, managed_link=link, rename_access=change, guard_case=True) as (e, handle, parent):
        if ((volume not in (None, e.volume)) or (folder_id not in (None, e.parent_id))
                or (file_id not in (None, e.file_id))):
            raise ValueError("卷、父目录或文件身份已变化。")
        yield Held(path, e, handle, parent)


def _copy_data(source, output, size, digest, cancel):
    seek, write, flush, *_ = _windows()
    if not seek(source, 0, None, 0):
        raise c.WinError(c.get_last_error())
    _default_stream(information(source, 7, 16 * 1024), size)
    read = _read_api()
    block = c.create_string_buffer(1024 * 1024)
    count, put = w.DWORD(), w.DWORD()
    checksum = hashlib.sha256()
    left = size
    while left:
        _check(cancel)
        if not read(source, block, min(left, len(block)), c.byref(count), None):
            raise c.WinError(c.get_last_error())
        if not 0 < count.value <= left:
            raise ValueError("复制期间源文件大小已变化。")
        checksum.update(memoryview(block)[:count.value])
        if not write(output, block, count.value, c.byref(put), None) or put.value != count.value:
            raise OSError("归档对象写入失败。")
        left -= count.value
    end = read(source, block, 1, c.byref(count), None)
    if ((count.value if end else c.get_last_error() != 38) or checksum.hexdigest() != digest):
        raise ValueError("复制期间源文件内容已变化。")
    if not flush(output):
        raise c.WinError(c.get_last_error())


def copy_new(path, source, size, digest, saved, *, folder_id, remember, readonly, cancel):
    path = PureWindowsPath(path)
    with (directory(path.parent, folder_id=folder_id) as (volume, _, _),
          _open(path, leaf=True, create_new=True) as output):
        actual, name, fid, _, _ = _identity(output)
        if (actual, name) != (volume, "\\".join(path.parts[1:]).casefold()):
            raise ValueError("目标路径在创建时已变化。")
        remember(fid)
        _set_metadata(output, saved, readonly=readonly)
        _copy_data(source.handle, output, size, digest, cancel)
        # Writing updates last-write time and the archive bit.
        _set_metadata(output, saved, readonly=readonly)
        if not _windows()[2](output):
            raise c.WinError(c.get_last_error())
    with hold(path, volume=volume, folder_id=folder_id, file_id=fid) as product:
        product.matches(saved, readonly=readonly)
        product.content(size, digest, cancel)
    return fid


def create_link(path, *, source_folder, archive, archive_relative, remember):
    path = PureWindowsPath(path)
    volume = archive.evidence.volume
    with directory(path.parent, folder_id=source_folder) as (source_volume, _, _):
        os.symlink(guid_path(volume, archive_relative), extended(path), target_is_directory=False)
        with hold(path, volume=source_volume, folder_id=source_folder, link=True) as link:
            remember(link.file_id)
            link.link_to(volume, archive_relative, opened=archive)
