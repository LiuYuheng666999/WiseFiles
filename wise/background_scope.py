"""Discovery and settings for Windows background-classification scope."""
import os
from pathlib import Path
from string import ascii_uppercase

ALL_FIXED = "all_fixed"
CUSTOM = "custom"
EXPANDED = "expanded"


def _fixed_drive_roots(mask, drive_type, external_bus=lambda _: False):
    """Keep assigned local fixed drives; never probe network or removable drives."""
    return [f"{letter}:\\" for i, letter in enumerate(ascii_uppercase)
            if mask & (1 << i) and drive_type(f"{letter}:\\") == 3
            and not external_bus(letter)]


def _internal_bus(bus_type, removable_or_hotplug):
    # Conservative automatic inclusion: known fixed-device transports only.
    # E.g. USB, SD, unknown, virtual and unidentifiable drives need manual opt-in.
    return bus_type in {1, 3, 8, 10, 11, 17} and removable_or_hotplug is False


def local_fixed_roots():
    if os.name != "nt":
        # The desktop target is Windows. Don't substitute / on other platforms.
        return []
    import ctypes as c
    from ctypes import wintypes as w

    try:
        k = c.WinDLL("kernel32", use_last_error=True)

        def bind(name, args, result):
            fn = getattr(k, name)
            fn.argtypes = args
            fn.restype = result
            return fn

        logical = bind("GetLogicalDrives", [], w.DWORD)
        drive_type = bind("GetDriveTypeW", [w.LPCWSTR], w.UINT)
        open_volume = bind("CreateFileW", [w.LPCWSTR, w.DWORD, w.DWORD, w.LPVOID,
                                           w.DWORD, w.DWORD, w.HANDLE], w.HANDLE)
        ioctl = bind("DeviceIoControl", [w.HANDLE, w.DWORD, w.LPVOID, w.DWORD,
                                       w.LPVOID, w.DWORD, c.POINTER(w.DWORD),
                                       w.LPVOID], w.BOOL)
        close = bind("CloseHandle", [w.HANDLE], w.BOOL)
    except (AttributeError, OSError):
        return []

    def external_bus(letter):
        handle = open_volume(fr"\\.\{letter}:", 0, 7, None, 3, 0, None)
        if handle in (None, c.c_void_p(-1).value):
            return True
        try:
            query = (w.DWORD * 3)()  # StorageDeviceProperty, PropertyStandardQuery
            descriptor = c.create_string_buffer(4096)
            written = w.DWORD()
            if not ioctl(handle, 0x2D1400, query, c.sizeof(query), descriptor,
                         c.sizeof(descriptor), c.byref(written), None) or written.value < 32:
                return True
            bus_type = w.DWORD.from_buffer(descriptor, 28).value
            hotplug = c.create_string_buffer(8)  # STORAGE_HOTPLUG_INFO
            if not ioctl(handle, 0x2D0C14, None, 0, hotplug, c.sizeof(hotplug),
                         c.byref(written), None) or written.value < 8:
                return True
            return not _internal_bus(bus_type, any(hotplug.raw[4:7]))
        finally:
            close(handle)

    return _fixed_drive_roots(logical(), drive_type, external_bus)


def protected_windows_paths(roots):
    if os.name != "nt":
        return ()
    # Skip volume-managed data and the actual Windows installation. Existing
    # walker also rejects SYSTEM-attributed entries and reparse points.
    managed = ("$Recycle.Bin", "System Volume Information", "Recovery", "WindowsApps", "WpSystem")
    paths = [str(Path(Path(root).anchor) / dirname) for root in roots if Path(root).anchor
             for dirname in managed]
    windows = os.environ.get("SystemRoot") or os.environ.get("WINDIR")
    if windows and Path(windows).is_absolute() and Path(windows).parent != Path(windows):
        paths.append(windows)
    return tuple(paths)


def volume_identity(path):
    """Return the current Windows volume GUID; drive letters alone aren't stable."""
    if os.name != "nt":
        return None
    import ctypes as c
    from ctypes import wintypes as w

    root = Path(path).anchor
    if len(root) != 3 or root[1:] != ":\\":
        return None
    try:
        get = c.WinDLL("kernel32", use_last_error=True).GetVolumeNameForVolumeMountPointW
        get.argtypes = [w.LPCWSTR, w.LPWSTR, w.DWORD]
        get.restype = w.BOOL
        guid = c.create_unicode_buffer(64)
        return guid.value.casefold() if get(root, guid, len(guid)) else None
    except (AttributeError, OSError):
        return None


def _scan_drive_snapshot(mask, drive_type, identify):
    """Explicit 'This PC' selection, independent of background-classification defaults."""
    found = {}
    seen = set()
    for i, letter in enumerate(ascii_uppercase):
        root = letter + ":\\"
        if not mask & (1 << i) or drive_type(root) not in (2, 3):
            continue
        guid = identify(root)
        if guid and guid not in seen:
            found[root] = guid
            seen.add(guid)
    return found


def scan_drive_snapshot():
    if os.name != "nt":
        return {}
    import ctypes as c
    from ctypes import wintypes as w

    try:
        kernel = c.WinDLL("kernel32", use_last_error=True)
        logical = kernel.GetLogicalDrives
        logical.argtypes = []
        logical.restype = w.DWORD
        drive_type = kernel.GetDriveTypeW
        drive_type.argtypes = [w.LPCWSTR]
        drive_type.restype = w.UINT
        return _scan_drive_snapshot(logical(), drive_type, volume_identity)
    except (AttributeError, OSError):
        return {}
