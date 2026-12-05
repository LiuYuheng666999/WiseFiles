"""Windows' durable process audit and the current user's scheduled task."""

from datetime import datetime, timedelta
import ctypes
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import time
from xml.etree import ElementTree as ET

from .state import path_key

NS = {"e": "http://schemas.microsoft.com/win/2004/08/events/event"}
SECURITY = (1100, 1101, 1102, 1104, 1105, 1108, 4612, 4688, 4689, 4719, 4902, 4912)
SYSTEM = (1, 12, 13, 41, 42, 104, 107, 6008)
TASK_PREFIX = "WiseFiles-Cold-"


def _date(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def _event(xml):
    event = ET.fromstring(xml)
    text = lambda name: event.findtext("e:System/e:" + name, namespaces=NS)
    data = {n.attrib.get("Name"): n.text for n in event.findall("e:EventData/e:Data", NS)}
    source = event.find("e:System/e:Provider", NS).attrib["Name"]
    stamp = event.find("e:System/e:TimeCreated", NS).attrib["SystemTime"]
    number = int(text("EventID"))
    path = pid = None
    if source == "Microsoft-Windows-Security-Auditing" and number in (4688, 4689):
        path, pid = ((data["NewProcessName"], data["NewProcessId"]) if number == 4688
                     else (data["ProcessName"], data["ProcessId"]))
        if not path or not Path(path).is_absolute() or not pid:
            raise ValueError("进程审计缺少完整路径或进程编号")
        path, pid = path_key(path.removeprefix("\\\\?\\")), int(pid, 16)
    change = 0
    if source == "Microsoft-Windows-Kernel-General" and number == 1:
        change = _date(data["NewTime"]) - _date(data["OldTime"])
    return dict(id=int(text("EventRecordID")), source=source, number=number,
                stamp=stamp, time=_date(stamp), path=path, pid=pid, clock_change=change)


def _win_events(log, query, reverse=False, limit=30000):
    import win32evtlog as win

    possible = win.EvtQueryReverseDirection if reverse else win.EvtQueryForwardDirection
    records = win.EvtQuery(log, win.EvtQueryChannelPath | possible, query)
    try:
        remaining = limit
        while remaining:
            handles = win.EvtNext(records, min(remaining, 64))
            if not handles:
                break
            try:
                yield from (_event(win.EvtRender(handle, win.EvtRenderEventXml)) for handle in handles)
            finally:
                for handle in handles:
                    handle.Close()
            remaining -= len(handles)
    finally:
        records.Close()


def _anchor(event):
    return [event["id"], event["stamp"], event["source"], event["number"]]


class AuditGap(ValueError):
    """The previous observation cannot be carried forward."""


class WindowsAudit:
    def head(self, log):
        records = _win_events(log, "*", reverse=True, limit=1)
        try:
            return _anchor(next(records))
        except StopIteration:
            raise AuditGap(f"{log} 日志没有可用的记录") from None
        finally:
            records.close()

    def between(self, log, anchor, top, ids):
        first, last = anchor[0], top[0]
        guard = f"*[System[EventRecordID={first}]]"
        records = list(_win_events(log, guard, limit=1))
        if last < first or not records or _anchor(records[0]) != anchor:
            raise AuditGap(f"{log} 日志已清除或覆盖，重新开始观察")
        if first == last:
            return []
        types = " or ".join(f"EventID={i}" for i in ids)
        query = f"*[System[(EventRecordID>{first} and EventRecordID<={last}) and ({types})]]"
        events = list(_win_events(log, query))
        if len(events) >= 30000:
            raise AuditGap(f"{log} 日志超出单次核对范围，重新开始观察")
        return events

    def probe(self):
        """Require the recorded full path for both edges of a short-lived process."""
        start = self.head("Security")
        exe = str(Path(sys.executable).resolve())
        with subprocess.Popen([exe, "-B", "-c", "pass"], creationflags=subprocess.CREATE_NO_WINDOW,
                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL) as probe:
            try:
                if probe.wait(timeout=3):
                    raise AuditGap("进程观察自检未通过")
            except subprocess.TimeoutExpired:
                probe.kill()
                raise AuditGap("进程观察自检超时") from None
        deadline = time.monotonic() + 4
        while True:
            top = self.head("Security")
            events = self.between("Security", start, top, (4688, 4689))
            starts = [e["id"] for e in events if e["number"] == 4688 and e["pid"] == probe.pid
                      and e["path"] == path_key(exe)]
            if starts and any(e["number"] == 4689 and e["pid"] == probe.pid
                              and e["path"] == path_key(exe) and e["id"] > starts[0] for e in events):
                return
            if time.monotonic() >= deadline:
                raise AuditGap("Windows 未记录短进程的完整路径及启动、退出事件")
            time.sleep(0.25)

    def checkpoint(self):
        uptime = ctypes.WinDLL("kernel32").GetTickCount64
        uptime.restype = ctypes.c_uint64
        return {"security": self.head("Security"), "system": self.head("System"),
                "stamp": time.time(), "uptime": uptime() / 1000}

    def changes(self, previous, current):
        security = self.between("Security", previous["security"], current["security"], SECURITY)
        system = self.between("System", previous["system"], current["system"], SYSTEM)
        validate_coverage(previous, current, security, system)
        return [event for event in security if event["path"]]


def validate_coverage(previous, current, security, system):
    """Validate durable coverage before using elapsed wall time."""
    wall = current["stamp"] - previous["stamp"]
    uptime = current["uptime"] - previous["uptime"]
    if wall < 0 or any(abs(e["clock_change"]) > 30 for e in system):
        raise AuditGap("系统时间发生变化，重新开始观察")
    boundaries = [e for e in system if e["source"] == "Microsoft-Windows-Kernel-General"
                  and e["number"] in (12, 13)]
    if (any((e["source"], e["number"]) in (("Microsoft-Windows-Kernel-Power", 41),
                                          ("EventLog", 6008), ("Microsoft-Windows-Eventlog", 104))
            for e in system)
            or len(boundaries) % 2
            or any(e["number"] != expected for e, expected in zip(
                boundaries, [13, 12] * (len(boundaries) // 2)))):
        raise AuditGap("无法确认正常关机边界或系统日志连续性，重新开始观察")
    if not boundaries and (uptime < 0 or abs(wall - uptime) > 120):
        raise AuditGap("系统计时不连续，重新开始观察")
    if boundaries and (boundaries[0]["time"] < previous["stamp"] - 120
                       or abs(current["stamp"] - boundaries[-1]["time"] - current["uptime"]) > 300):
        raise AuditGap("开机关机时间无法核对，重新开始观察")
    for event in security:
        number = event["number"]
        if number == 1100 and any(abs(event["time"] - e["time"]) <= 120 for e in boundaries
                                  if e["number"] == 13):
            continue
        if number not in (4688, 4689):
            raise AuditGap("安全日志中断或审计配置发生变化，重新开始观察")


def _scheduler():
    import win32com.client

    service = win32com.client.Dispatch("Schedule.Service")
    service.Connect()
    return service, service.GetFolder("\\")


def _user_sid():
    import win32api
    import win32security

    token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), 8)
    try:
        sid = win32security.GetTokenInformation(token, win32security.TokenUser)[0]
    finally:
        token.Close()
    return win32security.ConvertSidToStringSid(sid)


def _task_name(home):
    return TASK_PREFIX + hashlib.sha256(path_key(home).encode("utf-8")).hexdigest()[:20]


def configure_task(home, enabled):
    service, folder = _scheduler()
    name = _task_name(home)
    if not enabled:
        if any(task.Name == name for task in folder.GetTasks(1)):
            folder.DeleteTask(name, 0)
        return
    task = service.NewTask(0)
    task.RegistrationInfo.Description = "WiseFiles 读取 Windows 进程事件并按已登记的目录策略检查透明压缩。"
    user = _user_sid()
    task.Principal.UserId = user
    task.Principal.LogonType = 3  # TASK_LOGON_INTERACTIVE_TOKEN
    task.Principal.RunLevel = 0
    settings = task.Settings
    settings.StartWhenAvailable = True
    settings.DisallowStartIfOnBatteries = False  # Keep observing while on battery.
    settings.StopIfGoingOnBatteries = False     # The executor checks before each item.
    settings.MultipleInstances = 2  # TASK_INSTANCES_IGNORE_NEW
    settings.ExecutionTimeLimit = "PT0S"
    settings.AllowHardTerminate = False
    settings.RestartCount = 0
    logon = task.Triggers.Create(9)
    logon.UserId = user
    timer = task.Triggers.Create(1)
    timer.StartBoundary = (datetime.now().astimezone() + timedelta(seconds=20)).isoformat(timespec="seconds")
    timer.Repetition.Interval = "PT1M"
    launcher = Path(__file__).resolve().parents[1] / "run.py"
    executable = Path(sys.executable)
    gui = executable.with_name("pythonw.exe")
    action = task.Actions.Create(0)
    action.Path = str(gui if gui.is_file() else executable)
    action.Arguments = subprocess.list2cmdline(["-B", str(launcher), "--cold-worker", "--home", str(home)])
    action.WorkingDirectory = str(launcher.parent)
    folder.RegisterTaskDefinition(name, task, 6, user, None, 3)


def unregister_installation():
    """Remove only tasks bound to this installation's launcher."""
    import win32api

    _, folder = _scheduler()
    launcher = path_key(Path(__file__).resolve().parents[1] / "run.py")
    for task in folder.GetTasks(1):
        if task.Name.startswith(TASK_PREFIX):
            for action in task.Definition.Actions:
                if action.Type != 0:
                    continue
                # Parse the same Windows quoting used by list2cmdline.
                args = win32api.CommandLineToArgv("pythonw.exe " + action.Arguments)
                if len(args) > 3 and "--cold-worker" in args and path_key(args[2]) == launcher:
                    folder.DeleteTask(task.Name, 0)
                    break
