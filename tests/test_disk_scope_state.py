import time
from threading import Event

from PySide6.QtWidgets import QApplication

from wise import disk
from wise.disk_ui import DiskPanel


def test_switching_scope_invalidates_old_duplicate_results_and_consent(tmp_path):
    app = QApplication.instance() or QApplication([])
    old = tmp_path / "old"
    new = tmp_path / "new"
    old.mkdir()
    new.mkdir()
    for n in ("a.txt", "b.txt"):
        (old / n).write_bytes(b"test duplicate")
    panel = DiskPanel(history_path=tmp_path / "state.db")
    try:
        panel.set_root(old)
        report = disk.find_duplicates(old)
        panel._show_duplicates(report)
        chosen = next(iter(panel._eligible_duplicates()))
        row = next(i for i in range(panel.dup.rowCount()) if panel.dup.item(i, 0).text() == chosen)
        panel.dup.selectRow(row)
        panel.remove_consent.setChecked(True)
        assert panel.recycle.isEnabled()
        panel.path.setText(str(new))
        assert panel.duplicate_report is None and panel.dup.rowCount() == 0
        assert not panel.remove_consent.isChecked() and not panel.recycle.isEnabled()
    finally:
        panel.close()


def test_running_or_paused_job_rejects_scope_switch(tmp_path):
    app = QApplication.instance() or QApplication([])
    panel = DiskPanel(history_path=tmp_path / "state.db")
    gate = Event()

    def job(token, _):
        if not gate.wait(3):
            raise RuntimeError("test failed to release worker")
        disk._check(token)

    panel.set_root(tmp_path)
    panel._run(job, lambda _: None)
    try:
        assert not panel.path.isEnabled()
        panel.pause.click()
        assert panel.pause.text() == "继续"
        assert panel.set_root(tmp_path / "different") is False
        assert panel.path.text() == str(tmp_path)
        panel.pause.click()
        gate.set()
        until = time.monotonic() + 3
        while panel.worker is not None and time.monotonic() < until:
            app.processEvents()
            time.sleep(.002)
        assert panel.worker is None and panel.path.isEnabled()
        assert panel.set_root(tmp_path / "different") is True
    finally:
        gate.set()
        panel.shutdown()
        end = time.monotonic() + 3
        while panel.worker is not None and time.monotonic() < end:
            app.processEvents()
            time.sleep(.002)
        panel.close()


def _wait_for_scan(app, panel):
    until = time.monotonic() + 5
    while panel.worker is not None and time.monotonic() < until:
        app.processEvents()
        time.sleep(.003)
    assert panel.worker is None


def test_switching_manual_scope_clears_old_capacity_map_and_details(tmp_path):
    app = QApplication.instance() or QApplication([])
    old = tmp_path / "old"
    new = tmp_path / "new"
    old.mkdir()
    new.mkdir()
    (old / "old.txt").write_text("previous data")
    (new / "new.txt").write_text("new data")
    panel = DiskPanel(history_path=tmp_path / "state.db")
    try:
        panel.set_root(old)
        panel.start.click()
        _wait_for_scan(app, panel)
        assert panel.report.root == str(old) and panel.detail.rowCount() == 1
        assert not panel.trend.isHidden()

        panel.path.setText(str(new))
        assert panel.report is None and panel.detail.rowCount() == 0
        assert not panel.space_results and panel.space_pick.isHidden()
        assert panel.trend.isHidden() and str(old) not in panel.summary.text()

        panel.start.click()
        _wait_for_scan(app, panel)
        assert panel.report.root == str(new)
        assert panel.detail.item(0, 0).text() == str(new / "new.txt")
    finally:
        panel.shutdown()
        _wait_for_scan(app, panel)
        panel.close()


def test_failed_manual_rescan_does_not_leave_previous_capacity_result(tmp_path, monkeypatch):
    from wise import disk_ui

    app = QApplication.instance() or QApplication([])
    folder = tmp_path / "scan"
    folder.mkdir()
    (folder / "old.txt").write_text("previous data")
    panel = DiskPanel(history_path=tmp_path / "state.db")
    try:
        panel.set_root(folder)
        panel.start.click()
        _wait_for_scan(app, panel)
        assert panel.report is not None and panel.detail.rowCount() == 1

        def unavailable(*args, **kwargs):
            raise OSError("模拟目录已离线")

        monkeypatch.setattr(disk_ui, "analyze", unavailable)
        panel.start.click()
        _wait_for_scan(app, panel)
        assert "模拟目录已离线" in panel.status.text()
        assert panel.report is None and panel.detail.rowCount() == 0
        assert panel.trend.isHidden()
    finally:
        panel.shutdown()
        _wait_for_scan(app, panel)
        panel.close()


def _same_name_result(tmp_path, panel, app):
    for foldername in ("left", "right"):
        folder = tmp_path / foldername
        folder.mkdir()
        (folder / "same.txt").write_text(foldername)
    panel.set_root(tmp_path)
    panel.names.click()
    _wait_for_scan(app, panel)
    assert panel.duplicate_report.mode == "name"
    assert panel.dup.rowCount() == 2 and panel.export_duplicates.isEnabled()


def test_failed_same_name_rescan_clears_old_rows_and_export(tmp_path, monkeypatch):
    from wise import disk_ui

    app = QApplication.instance() or QApplication([])
    panel = DiskPanel(history_path=tmp_path / "state.db")
    try:
        _same_name_result(tmp_path, panel, app)

        def offline(*args, **kwargs):
            raise OSError("模拟查重目录离线")

        monkeypatch.setattr(disk_ui, "find_duplicates", offline)
        panel.names.click()
        assert panel.dup.rowCount() == 0 and not panel.export_duplicates.isEnabled()
        _wait_for_scan(app, panel)
        assert "模拟查重目录离线" in panel.status.text()
        assert panel.duplicate_report is None and panel.dup.rowCount() == 0
        assert not panel.export_duplicates.isEnabled()
        assert "暂无本次查重结果" in panel.dup_summary.text()
    finally:
        panel.shutdown()
        _wait_for_scan(app, panel)
        panel.close()


def test_cancelled_joint_dialog_keeps_result_but_started_joint_scan_clears_it(tmp_path, monkeypatch):
    from PySide6.QtWidgets import QInputDialog
    from wise import disk_ui

    app = QApplication.instance() or QApplication([])
    panel = DiskPanel(history_path=tmp_path / "state.db")
    try:
        _same_name_result(tmp_path, panel, app)
        old = panel.duplicate_report
        monkeypatch.setattr(QInputDialog, "getMultiLineText", lambda *a: ("", False))
        panel.joint.click()
        assert panel.duplicate_report is old and panel.export_duplicates.isEnabled()

        roots = "\n".join(str(tmp_path / name) for name in ("left", "right"))
        monkeypatch.setattr(QInputDialog, "getMultiLineText", lambda *a: (roots, True))

        def offline(*args, **kwargs):
            raise OSError("模拟联合查重目录离线")

        monkeypatch.setattr(disk_ui, "find_duplicates", offline)
        panel.joint.click()
        _wait_for_scan(app, panel)
        assert "模拟联合查重目录离线" in panel.status.text()
        assert panel.duplicate_report is None and panel.dup.rowCount() == 0
        assert not panel.export_duplicates.isEnabled()
    finally:
        panel.shutdown()
        _wait_for_scan(app, panel)
        panel.close()
