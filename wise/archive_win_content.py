"""Draft Win32 held-handle verifier for ordinary NTFS files."""
import ctypes as c
from ctypes import wintypes as w
from functools import lru_cache
import hashlib
import struct

from .archive_win_probe import _api


def _default_stream(blob, size):
    if len(blob) < 24:
        raise ValueError("不能确认普通文件内容。")
    next_entry, name_bytes, stream_size, _ = struct.unpack_from("<IIqq", blob)
    if (next_entry or name_bytes != 14 or len(blob) < 24 + name_bytes
            or stream_size != size or blob[24:24+name_bytes] != "::$DATA".encode("utf-16-le")):
        raise ValueError("有附加数据或无法确认普通文件内容，不做智能去重。")


@lru_cache(maxsize=1)
def _read_api():
    f = c.WinDLL("kernel32", use_last_error=True).ReadFile
    f.argtypes = (w.HANDLE, w.LPVOID, w.DWORD, c.POINTER(w.DWORD), w.LPVOID)
    f.restype = w.BOOL
    return f


def _matches_read(read, size, digest, cancel=None):
    remaining = size
    h = hashlib.sha256()
    while remaining:
        if cancel is not None:
            cancel()
        data = read(min(remaining, 1024 * 1024))
        if not data or len(data) > remaining:
            raise ValueError("文件大小已变，请重新检查。")
        remaining -= len(data)
        h.update(data)
    if read(1) or h.hexdigest() != digest:
        raise ValueError("文件内容已变，请重新检查。")


def verify_held_file(handle, size, digest, *, cancel=None):
    """Read the unnamed stream from offset zero on a freshly opened pinned handle."""
    if type(size) is not int or size <= 0 or len(digest) != 64:
        raise ValueError("缺少文件校验信息。")
    _, _, _, _, info, _, _, _ = _api()
    streams = c.create_string_buffer(16 * 1024)
    if not info(handle, 7, streams, len(streams)):
        raise c.WinError(c.get_last_error())
    _default_stream(streams.raw, size)
    f = _read_api()
    buffer = c.create_string_buffer(1024 * 1024)

    def read(count):
        actual = w.DWORD()
        if not f(handle, buffer, count, c.byref(actual), None):
            if c.get_last_error() == 38:
                return b""
            raise c.WinError(c.get_last_error())
        if actual.value > count:
            raise OSError("读取长度异常。")
        return buffer.raw[:actual.value]

    _matches_read(read, size, digest, cancel)
