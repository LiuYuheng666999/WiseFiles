from dataclasses import asdict, replace
import os
from pathlib import Path

import pytest

from wise import cold
from wise.cold_policy import DAY, Policies, register_policy, tick
from wise.cold_windows import AuditGap, _event, validate_coverage
from wise.state import path_key

from test_cold_auto import Disk


class Audit:
    def __init__(self):
        self.now = 100
        self.events = []
        self.gap = None
        self.error = None

    def probe(self):
        if self.error:
            raise self.error

    def checkpoint(self):
        return {"stamp": self.now, "count": len(self.events)}

    def changes(self, previous, current):
        if self.gap:
            raise AuditGap(self.gap)
        return self.events[previous["count"]:current["count"]]

    def process(self, root, event, stamp, pid=123):
        self.events.append(dict(path=path_key(root / "demo.exe"), number=event, time=stamp, pid=pid))


@pytest.fixture
def registered(tmp_path):
    root = tmp_path / "portable"
    root.mkdir()
    exe = root / "demo.exe"
    exe.write_bytes(b"MZ" * 50000)
    disk = Disk(root, True)
    disk.names = {"elsewhere.exe": {str(tmp_path / "elsewhere.exe")}}
    home = tmp_path / "settings"
    store = Policies(home)
    preview = cold.plan(root, disk)
    store.change(register_policy(preview, disk, 1, now=100))
    return store, disk, exe, Audit()


def run(store, disk, audit, now, idle=True):
    audit.now = now
    tick(Policies(store.home), api=disk, audit=audit,
         verify_idle=idle if callable(idle) else lambda: idle, clock=lambda: now)


def test_short_process_path_and_exit_survive_worker_restart(registered):
    store, disk, exe, audit = registered
    run(store, disk, audit, 100)
    audit.process(exe.parent.parent, 4688, 150)
    audit.process(exe.parent.parent, 4689, 151)
    run(store, disk, audit, 200)
    assert store.get(exe.parent).deadline == 100 + DAY
    audit.process(exe.parent, 4688, 500)
    audit.process(exe.parent, 4689, 501)
    run(store, disk, audit, 100 + DAY)
    assert not disk.calls
    assert store.get(exe.parent).deadline == 501 + DAY
    run(store, disk, audit, 501 + DAY, idle=False)
    assert not disk.calls and "等待接电" in store.get(exe.parent).status
    run(store, disk, audit, 501 + DAY + 60)
    assert disk.provider(exe) == 2
    assert store.get(exe.parent).result["saved"] == 90000
    assert cold.recovery_preview(exe.parent, disk, store.home / "cold-compression")[1]


def test_loss_of_coverage_and_original_disk_pause(registered):
    store, disk, exe, audit = registered
    run(store, disk, audit, 100)
    audit.error = PermissionError()
    run(store, disk, audit, 100 + DAY)
    assert "观察不足" in store.get(exe.parent).status
    audit.error = None
    run(store, disk, audit, 200 + DAY)
    assert store.get(exe.parent).deadline == 200 + 2 * DAY
    audit.gap = "系统时间发生变化"
    run(store, disk, audit, 300 + 2 * DAY)
    assert store.get(exe.parent).deadline == 300 + 3 * DAY
    audit.gap = None
    disk.disk_id = "replaced"
    run(store, disk, audit, 300 + 3 * DAY)
    assert not disk.calls and "原卷" in store.get(exe.parent).status


def test_long_running_and_pause_before_native_item(registered):
    store, disk, exe, audit = registered
    run(store, disk, audit, 100)
    audit.process(exe.parent, 4688, 120)
    disk.names["demo.exe"] = {str(exe)}
    run(store, disk, audit, 101 + DAY)
    assert store.get(exe.parent).deadline is None and not disk.calls
    disk.names.pop("demo.exe")
    audit.process(exe.parent, 4689, 102 + DAY)
    run(store, disk, audit, 103 + DAY)
    policy = store.get(exe.parent)
    checks = 0

    def pause_between_files():
        nonlocal checks
        checks += 1
        if checks == 7:
            current = store.get(exe.parent)
            store.change(replace(current, enabled=False, revision="paused"), expected=policy.revision)
        return True

    run(store, disk, audit, policy.deadline, idle=pause_between_files)
    assert checks >= 7 and not disk.calls
    assert not store.get(exe.parent).enabled and store.checkpoint() is None


def test_replan_can_retry_interrupted_native_intent(registered):
    store, disk, exe, audit = registered
    run(store, disk, audit, 100)
    preview = cold.plan(exe.parent, disk)
    j = cold.Journal(store.home / "cold-compression", preview.identity, preview.relative_root)
    entry = preview.entries[0]
    j.write({entry.relative: asdict(entry)})
    run(store, disk, audit, 100 + DAY)
    assert disk.provider(exe) == 2
    assert j.read()[entry.relative]["allocation"]["bytes_saved"] == 90000


def test_normal_reboots_and_clock_discontinuities():
    def system(number, stamp, source="Microsoft-Windows-Kernel-General", change=0):
        return dict(number=number, source=source, time=stamp, clock_change=change)

    previous = {"stamp": 1000, "uptime": 500}
    current = {"stamp": 10000, "uptime": 100}
    events = [system(13, 1010), system(12, 4000), system(13, 7000), system(12, 9900)]
    validate_coverage(previous, current, [dict(number=1100, time=1011)], events)
    with pytest.raises(AuditGap):
        validate_coverage(previous, current, [], events[1:])
    with pytest.raises(AuditGap):
        validate_coverage(previous, current, [], events + [system(41, 9910, "Microsoft-Windows-Kernel-Power")])
    with pytest.raises(AuditGap):
        validate_coverage(previous, current, [], events + [system(1, 9910, change=3600)])
    with pytest.raises(AuditGap):
        validate_coverage(previous, current, [dict(number=1101, time=7100)], events)


@pytest.mark.skipif(os.name != "nt", reason="Windows event paths")
@pytest.mark.parametrize("event,id_key,path_key_name", [
    (4688, "NewProcessId", "NewProcessName"), (4689, "ProcessId", "ProcessName")
])
def test_process_audit_full_path(event, id_key, path_key_name):
    record = _event(rf'''<Event xmlns="http://schemas.microsoft.com/win/2004/08/events/event">
        <System><Provider Name="Microsoft-Windows-Security-Auditing"/><EventID>{event}</EventID>
        <EventRecordID>123</EventRecordID><TimeCreated SystemTime="2026-12-05T01:15:10Z"/></System>
        <EventData><Data Name="{id_key}">0x42</Data><Data Name="{path_key_name}">C:\Tools\程序.exe</Data></EventData>
        </Event>''')
    assert record["pid"] == 66 and Path(record["path"]).name == "程序.exe"


def test_repeat_errors_back_off_and_retain_reason_across_ticks(registered, monkeypatch):
    from wise import cold_policy
    store,disk,exe,audit=registered
    run(store,disk,audit,100)
    original=cold_policy.plan
    tries=[]
    def bad_plan(*args,**kwargs):
        tries.append(1)
        raise OSError("模拟磁盘资源忙")
    monkeypatch.setattr(cold_policy,"plan",bad_plan)
    first=100+DAY
    run(store,disk,audit,first)
    saved=store.get(exe.parent)
    assert saved.next_scan==first+300 and saved.retry_failures==1
    run(store,disk,audit,first+60)
    assert len(tries)==1 and "模拟磁盘资源忙" in store.get(exe.parent).status
    run(store,disk,audit,first+300)
    assert len(tries)==2 and store.get(exe.parent).next_scan==first+900
    monkeypatch.setattr(cold_policy,"plan",original)
    run(store,disk,audit,first+900)
    saved=store.get(exe.parent)
    assert saved.retry_failures==0 and not saved.retry_reason
    assert disk.provider(exe)==2


def test_native_failure_backoff_is_capped(registered, monkeypatch):
    from wise import cold_policy
    store,disk,exe,audit=registered
    run(store,disk,audit,100)
    def failed(*_,**__):
        return 0,0,0,"模拟原生压缩失败"
    monkeypatch.setattr(cold_policy,"apply",failed)
    when=100+DAY
    for delay in (300,600,1200,2400,3600,3600):
        run(store,disk,audit,when)
        policy=store.get(exe.parent)
        assert policy.next_scan==when+delay and "模拟原生压缩失败" in policy.status
        when=policy.next_scan
    assert not disk.calls


def test_full_batch_without_changes_advances_and_allocation_unknown_is_success(registered, monkeypatch):
    store, disk, exe, audit = registered
    monkeypatch.setattr(cold, "MAX_FILES", 2)
    root = exe.parent
    for name in ("0.dll", "1.dll", "2.dll"):
        (root / name).write_bytes(b"compressible" * 6000)
    original_run = disk.run
    original_occupied = disk.occupied
    attempted = []

    def run_native(path, algorithm, identity):
        attempted.append(path.name)
        if path.name not in {"0.dll", "1.dll"}:
            original_run(path, algorithm, identity)

    def occupied(path):
        if path.name == "2.dll" and disk.provider(path):
            raise OSError("allocation unavailable")
        return original_occupied(path)

    monkeypatch.setattr(disk, "run", run_native)
    monkeypatch.setattr(disk, "occupied", occupied)
    run(store, disk, audit, 100)
    then = 100 + DAY
    run(store, disk, audit, then)
    assert attempted == ["0.dll", "1.dll"]
    assert store.get(root).scan_after == "1.dll"
    run(store, disk, audit, then + 60)
    saved = store.get(root)
    assert attempted == ["0.dll", "1.dll", "2.dll", "demo.exe"]
    assert saved.result["changed"] == 2 and saved.result["allocation_unknown"] == 1
    assert saved.retry_failures == 0
    run(store, disk, audit, then + 120)
    run(store, disk, audit, then + 120 + DAY)
    assert attempted == ["0.dll", "1.dll", "2.dll", "demo.exe"]
    (root / "0.dll").write_bytes(b"new image data" * 6000)
    run(store, disk, audit, then + 120 + 2 * DAY)
    assert attempted[-1] == "0.dll" and attempted.count("1.dll") == 1
