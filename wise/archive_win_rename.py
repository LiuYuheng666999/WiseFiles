"""Same-directory, handle-bound, no-overwrite NTFS rename."""
import ctypes as c
from ctypes import wintypes as w
from functools import lru_cache
from pathlib import PureWindowsPath
import re
from .archive_win_probe import NativeEvidence, _identity, _locked_leaf, guid_path, require_single_link


class _RenameInfo(c.Structure):
    _fields_ = [
        ("flags", c.c_uint32),
        ("parent", w.HANDLE),
        ("length", c.c_uint32),
        ("name", c.c_uint16 * 1),
    ]


def _validate_basename(name):
    # Strict basename (no streams, paths, device aliases, tail dots or spaces).
    if (not name or name in {".", ".."} or name[-1] in " ."
            or re.search(r'[<>:"/\\|?*\x00-\x1f]', name)
            or PureWindowsPath(name).is_reserved()
            or PureWindowsPath(name).name != name):
        raise ValueError("Unsafe sibling name.")
    if len(name.encode("utf-16-le")) > 510:
        raise ValueError("Sibling name is too long.")


def _rename_buffer(parent, name):
    data = name.encode("utf-16-le")
    result = c.create_string_buffer(max(c.sizeof(_RenameInfo),
                                        _RenameInfo.name.offset + len(data) + 2))
    fields = _RenameInfo.from_buffer(result)
    fields.flags, fields.parent, fields.length = 0, parent, len(data)
    c.memmove(c.addressof(result) + _RenameInfo.name.offset, data, len(data))
    return result


@lru_cache(maxsize=1)
def _rename_api():
    f = c.WinDLL("kernel32", use_last_error=True).SetFileInformationByHandle
    f.argtypes, f.restype = (w.HANDLE, c.c_int, w.LPVOID, w.DWORD), w.BOOL
    return f


def rename_held(handle, parent, name, actual):
    _validate_basename(name)
    require_single_link(handle)
    volume, relative, parent_id, _, _ = _identity(parent)
    if volume != actual.volume or parent_id != actual.parent_id:
        raise ValueError("原目录身份发生变化。")
    destination = guid_path(volume, (relative + "\\" if relative else "") + name)
    request = _rename_buffer(None, destination)
    if not _rename_api()(handle, 3, request, len(request)):
        raise c.WinError(c.get_last_error())


def rename_verified_sibling(source, name, expected: NativeEvidence, *, managed_link=False):
    """Move the same opened item, never replace an existing item; caller journals first."""
    path = PureWindowsPath(source)
    if path.name.casefold() == name.casefold():
        raise ValueError("Sibling must have a different name.")
    _validate_basename(name)
    with _locked_leaf(path, managed_link=managed_link, rename_access=True) as (actual, handle, parent):
        if actual != expected:
            raise ValueError("The source file or directory changed.")
        rename_held(handle, parent, name, actual)
