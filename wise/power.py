"""Optional Windows battery policy; never pause when power is unknown."""
import ctypes
import os


class _PowerStatus(ctypes.Structure):
    _fields_ = [
        ("ac_line", ctypes.c_ubyte), ("battery_flag", ctypes.c_ubyte),
        ("battery_percent", ctypes.c_ubyte), ("system_status", ctypes.c_ubyte),
        ("battery_life_seconds", ctypes.c_uint32), ("battery_full_life_seconds", ctypes.c_uint32),
    ]


def is_on_battery(read_status=None):
    if read_status is None:
        if os.name != "nt":
            return False
        try:
            read_status = ctypes.WinDLL("kernel32", use_last_error=True).GetSystemPowerStatus
            read_status.argtypes = [ctypes.POINTER(_PowerStatus)]
            read_status.restype = ctypes.c_int
        except (AttributeError, OSError):
            return False
    status = _PowerStatus(255, 255)
    try:
        if not read_status(ctypes.pointer(status)):
            return False
    except OSError:
        return False
    return status.ac_line == 0 and status.battery_flag != 128
