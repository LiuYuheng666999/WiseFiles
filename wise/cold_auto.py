"""Explicit, in-app-only automation for a single manually registered portable application."""
from dataclasses import dataclass
import ctypes
import time
from pathlib import Path
from tempfile import TemporaryDirectory

from .cold import _guard_running, apply, scope, plan, restore_scope

POLL_MS=60000
MAX_GAP=150

@dataclass
class QuietClock:
    required: float
    previous: float | None=None
    duration: float=0
    gaps: int = 0
    last_running: float | None = None

    def tick(self, stamp, observed_quiet):
        delta=stamp-self.previous if self.previous is not None else 0
        self.previous=stamp
        if delta > MAX_GAP:
            self.gaps += 1
        if not observed_quiet or not 0 < delta <= MAX_GAP:
            self.duration=0
        else:
            self.duration+=delta
        return self.duration>=self.required

def idle_and_power():
    """Do not start automatic writes while the person is active or on battery."""
    from ctypes import wintypes as w
    class LastInput(ctypes.Structure):
        _fields_=[("cbSize",w.UINT),("dwTime",w.DWORD)]
    class Power(ctypes.Structure):
        _fields_=[("ACLineStatus",w.BYTE),("BatteryFlag",w.BYTE),("BatteryLifePercent",w.BYTE),
                  ("SystemStatusFlag",w.BYTE),("BatteryLifeTime",w.DWORD),("BatteryFullLifeTime",w.DWORD)]
    info=LastInput(ctypes.sizeof(LastInput),0)
    power=Power()
    k=ctypes.WinDLL("kernel32",use_last_error=True)
    ui=ctypes.WinDLL("user32",use_last_error=True)
    k.GetTickCount.restype=w.DWORD
    if not ui.GetLastInputInfo(ctypes.byref(info)) or not k.GetSystemPowerStatus(ctypes.byref(power)):
        return False
    return power.ACLineStatus==1 and ((k.GetTickCount()-info.dwTime)&0xffffffff)>=300000

def observe(preview, api, verify_idle=idle_and_power):
    if not api.auto_safe(preview.root) or scope(preview.root,api)!=(preview.identity,preview.relative_root):
        return "unsupported", False
    try:
        _guard_running(preview.root,api.running_names())
    except ValueError:
        return "running", False
    return "observed", bool(verify_idle())

def run_auto(preview,api,journal_dir,token,verify_idle=idle_and_power):
    if token.is_set():
        return 0,0,0,"已停用"
    state,allowed=observe(preview,api,verify_idle)
    if state!="observed" or not allowed:
        return 0,0,0,"环境已变化，本轮未压缩；重新预览后可再启用。"
    last_check=0
    def verify_step():
        nonlocal last_check
        if token.is_set() or not verify_idle():
            return False
        if time.monotonic()-last_check>=5:
            state,allowed=observe(preview,api,verify_idle)
            last_check=time.monotonic()
            return state=="observed" and allowed
        return True
    return apply(preview,api,journal_dir,algorithm="AUTO",cancel=token,verify_step=verify_step)


def qualify_auto(preview,api,token):
    """Before enabling background writes, test only a new disposable fixture on that volume."""
    if token.is_set() or not api.auto_safe(preview.root) or scope(preview.root,api)!=(preview.identity,preview.relative_root):
        raise ValueError("不能确认内置盘，未启用自动压缩")
    with TemporaryDirectory(prefix="wise-ntfs-check-",dir=preview.root) as tmp:
        work=Path(tmp)
        root=work/"fixture"; root.mkdir()
        item=root/"wise-cold-check.dll"
        source=b"WiseFiles-NTFS-check"*32000
        item.write_bytes(source)
        p=plan(root,api,cancel=token)
        if p.identity!=preview.identity or len(p.entries)!=1:
            raise ValueError("隔离测试不能确认写入的卷，未启用自动压缩")
        out=apply(p,api,work/"journal",algorithm="AUTO",cancel=token)
        if out[0]!=1 or out[2]<=0 or out[3] or item.read_bytes()!=source or api.provider(item)!=2:
            raise ValueError("本盘的隔离压缩测试未通过，未启用自动压缩")
        restored=apply(restore_scope(root,api),api,work/"journal")
        if restored[0]!=1 or restored[3] or item.read_bytes()!=source or api.provider(item)!=0:
            raise ValueError("本盘的隔离还原测试未通过，未启用自动压缩")
    return True
