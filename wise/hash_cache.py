"""Bounded, optional local cache for read-only duplicate scans."""
from functools import lru_cache
import hashlib
import os
from pathlib import Path
import sqlite3

_MAX_ROWS = 200_000
_COMMIT_INTERVAL = 128


@lru_cache(maxsize=1)
def _windows_api():
    import ctypes as c
    from ctypes import wintypes as w

    class Basic(c.Structure):
        _fields_ = [(n, c.c_longlong) for n in
                    ("CreationTime", "LastAccessTime", "LastWriteTime", "ChangeTime")]
        _fields_ += [("FileAttributes", w.DWORD)]

    dll = c.WinDLL("kernel32", use_last_error=True)
    basic = dll.GetFileInformationByHandleEx
    basic.argtypes = [w.HANDLE, c.c_int, w.LPVOID, w.DWORD]
    basic.restype = w.BOOL
    final = dll.GetFinalPathNameByHandleW
    final.argtypes = [w.HANDLE, w.LPWSTR, w.DWORD, w.DWORD]
    final.restype = w.DWORD
    info = dll.GetVolumeInformationByHandleW
    info.argtypes = [w.HANDLE, w.LPWSTR, w.DWORD, c.POINTER(w.DWORD),
                     c.POINTER(w.DWORD), c.POINTER(w.DWORD), w.LPWSTR, w.DWORD]
    info.restype = w.BOOL
    return Basic, basic, final, info


def change_marker(fd, st):
    if not st.st_ino:
        return None
    if os.name != "nt":
        return ("posix", st.st_ctime_ns) if st.st_ctime_ns > 0 else None
    # Windows st_ctime historically means creation time, not change time.
    # Derive the actual volume and marker from the *open file*, not its drive letter.
    import ctypes as c
    import msvcrt
    try:
        Basic, basic, final, info = _windows_api()
        handle = msvcrt.get_osfhandle(fd)
        meta = Basic()
        if not basic(handle, 0, c.byref(meta), c.sizeof(meta)) or meta.ChangeTime <= 0:
            return None
        if meta.FileAttributes & 0x400:  # Never trust a reparse point.
            return None
        fs = c.create_unicode_buffer(32)
        if not info(handle, None, 0, None, None, None, fs, len(fs)) or fs.value.upper() != "NTFS":
            return None
        path = c.create_unicode_buffer(32768)
        used = final(handle, path, len(path), 0x9)  # VOLUME_NAME_GUID | FILE_NAME_OPENED
        if not 0 < used < len(path):
            return None
        volume, sep, _ = path.value.partition("}" + chr(92))
        if not sep or not volume.casefold().startswith(chr(92)*2 + "?" + chr(92) + "volume{"):
            return None
        return (volume.casefold(), meta.ChangeTime)
    except (AttributeError, OSError, ValueError):
        return None


def key_for(identity, marker, prefix):
    return hashlib.sha256(repr(("sha256-v1", identity, marker, prefix)).encode("utf-8")).digest()


class HashCache:
    def __init__(self, path):
        self.db = None
        self.hits = 0
        self.reads = 0
        self.writes = 0
        if path is None:
            return
        try:
            path = Path(path)
            path.parent.mkdir(parents=True, exist_ok=True)
            self.db = sqlite3.connect(path, timeout=.2)
            self.db.execute("""CREATE TABLE IF NOT EXISTS duplicate_hashes (
                id INTEGER PRIMARY KEY, k BLOB NOT NULL UNIQUE, digest TEXT NOT NULL
                )""")
        except (OSError, sqlite3.Error):
            self.disable()

    def disable(self):
        if self.db is not None:
            self.db.close()
            self.db = None

    def get(self, key):
        if self.db is not None:
            try:
                row = self.db.execute("SELECT digest FROM duplicate_hashes WHERE k=?", (key,)).fetchone()
                if row and isinstance(row[0], str) and len(row[0]) == 64 and all(
                    c in "0123456789abcdef" for c in row[0]
                ):
                    return row[0]
            except sqlite3.Error:
                self.disable()
        return None

    def put(self, key, digest):
        if self.db is not None:
            try:
                self.db.execute("INSERT OR REPLACE INTO duplicate_hashes(k,digest) VALUES (?,?)",
                                (key, digest))
                self.writes += 1
                if self.writes % _COMMIT_INTERVAL == 0:
                    self.flush()
            except sqlite3.Error:
                self.disable()

    def flush(self):
        if self.db is not None and self.writes:
            self.db.execute("""DELETE FROM duplicate_hashes WHERE id <= (
                SELECT id FROM duplicate_hashes ORDER BY id DESC LIMIT 1 OFFSET ?)""", (_MAX_ROWS,))
            self.db.commit()

    def close(self):
        try:
            self.flush()
        except sqlite3.Error:
            pass
        finally:
            self.disable()
