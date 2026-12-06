from threading import Event, Thread

from wise.disk import _check, ScanCancelled
from wise.work_pause import WorkPause, stop_only


def test_pause_waits_then_resumes_same_worker():
    waiting, progressed = Event(), Event()
    token = WorkPause(waiting.set)
    token.set_paused(True)

    def run():
        _check(token)
        progressed.set()

    t = Thread(target=run, daemon=True)
    t.start()
    try:
        assert waiting.wait(2)
        assert not progressed.is_set()
        assert not stop_only(token)()  # Atomic groups don't block on pause.
        token.set_paused(False)
        assert progressed.wait(2)
    finally:
        token.set()
        t.join(2)


def test_stop_wakes_pause_and_cannot_be_resumed():
    waiting, cancelled = Event(), Event()
    token = WorkPause(waiting.set)
    token.set_paused(True)

    def run():
        try:
            _check(token)
        except ScanCancelled:
            cancelled.set()

    t = Thread(target=run, daemon=True)
    t.start()
    try:
        assert waiting.wait(2)
        token.set()
        assert not token.set_paused(False)
        assert cancelled.wait(2)
    finally:
        token.set()
        t.join(2)
    assert stop_only(token)()


def test_smart_dedup_waits_after_finishing_current_group(tmp_path, monkeypatch):
    from contextlib import nullcontext
    from pathlib import PureWindowsPath
    from types import SimpleNamespace
    from wise import smart_dedup as sd

    waiting = Event()
    token = WorkPause(waiting.set)
    calls = []
    groups = {}

    journal = SimpleNamespace(
        active_paths=set,
        begin=lambda group: groups.__setitem__(group.id, group),
        get=groups.__getitem__,
    )
    monkeypatch.setattr(sd, "Journal", lambda _: journal)
    monkeypatch.setattr(sd, "_operation_lock", lambda _: nullcontext())
    monkeypatch.setattr(sd, "_vault", lambda _: ("vault", "vault", "folder"))
    monkeypatch.setattr(sd.native, "directory", lambda path, **_: nullcontext(
        (PureWindowsPath(path).drive.casefold(), "folder", None)))
    monkeypatch.setattr(sd, "_describe", lambda path, _: SimpleNamespace(
        path=path, volume=PureWindowsPath(path).drive.casefold(), relative=path[3:],
        metadata=SimpleNamespace(access=b"same")))

    def scan(*_, consume, **opts):
        for title in ("first", "second"):
            consume(title, 10, [f"C:\\test\\{title}.mp4", f"D:\\test\\{title}.mp4"])
        return SimpleNamespace(skipped_count=0, errors=[])

    def stage(journal, group, stop):
        calls.append(("stage", group.digest))
        if group.digest == "first":
            token.set_paused(True)
        _check(stop)

    def release(journal, group, stop):
        _check(stop)
        calls.append(("release", group.digest))
        return 10

    monkeypatch.setattr(sd, "find_duplicates", scan)
    monkeypatch.setattr(sd, "_stage", stage)
    monkeypatch.setattr(sd, "_release", release)
    result = []
    t = Thread(target=lambda: result.append(sd.run(
        tmp_path,[r"C:\test",r"D:\test"], "vault", cancel=token)), daemon=True)
    t.start()
    try:
        assert waiting.wait(2)
        assert calls == [("stage", "first"), ("release", "first")]
        token.set_paused(False)
        t.join(2)
        assert len(result) == 1 and result[0].groups == 2
        assert calls[-2:] == [("stage", "second"), ("release", "second")]
    finally:
        token.set()
        t.join(2)


def test_panel_click_pause_continue_and_safe_close(tmp_path):
    import time
    from PySide6.QtWidgets import QApplication
    from wise.disk_ui import DiskPanel

    app = QApplication.instance() or QApplication([])
    panel = DiskPanel(history_path=tmp_path / "disk.sqlite")
    entered, first, resumed = Event(), Event(), Event()
    closing_gate, second = Event(), Event()
    def job(cancel, progress):
        entered.set()
        assert first.wait(2)
        _check(cancel)
        resumed.set()
        assert second.wait(2)
        try:
            _check(cancel)
        finally:
            closing_gate.set()

    def until(check):
        end = time.monotonic() + 2
        while time.monotonic() < end:
            app.processEvents()
            if check():
                return True
            time.sleep(.002)
        return False

    panel._run(job, lambda _: None)
    try:
        assert entered.wait(2)
        panel.pause.click()
        first.set()
        assert until(lambda: panel.status.text().startswith("已暂停"))
        assert panel.pause.text() == "继续" and not resumed.is_set()
        panel.pause.click()
        assert resumed.wait(2) and panel.pause.text() == "暂停"
        panel.pause.click()
        second.set()
        assert until(lambda: panel.status.text().startswith("已暂停"))
        assert panel.shutdown() is False
        assert closing_gate.wait(2)
        assert until(panel.shutdown)
        assert not panel.pause.isEnabled()
    finally:
        first.set()
        second.set()
        panel.shutdown()
        until(panel.shutdown)
        panel.close()
