import time
from pathlib import Path
import pytest

from wise.background_scope import _scan_drive_snapshot


def test_all_assigned_local_and_removable_drives_with_volume_identity():
    roots = {
        "C:\\": (3, "internal"),
        "D:\\": (3, "usb-ssd"),
        "E:\\": (2, "usb-stick"),
        "F:\\": (4, "network"),
        "G:\\": (5, "optical"),
        "H:\\": (3, None),
        "I:\\": (3, "internal"),
        "Z:\\": (3, "late-letter"),
    }
    queried = []
    def identify(root):
        queried.append(root)
        return roots[root][1]
    mask = sum(1 << (ord(root[0]) - ord("A")) for root in roots)
    assert _scan_drive_snapshot(mask, lambda root: roots[root][0], identify) == {
        "C:\\": "internal", "D:\\": "usb-ssd", "E:\\": "usb-stick", "Z:\\": "late-letter"
    }
    assert "F:\\" not in queried and "G:\\" not in queried


def test_panel_select_all_space_and_read_only_joint_scan(tmp_path, monkeypatch):
    pytest.importorskip("PySide6")
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication, QFileDialog
    from wise import disk_ui

    app = QApplication.instance() or QApplication([])
    a, b, c = (tmp_path / name for name in ("盘甲", "盘乙", "后来接入"))
    for root in (a, b, c):
        root.mkdir()
        (root / "同一份.txt").write_bytes(b"cross-volume content")
    current = {str(a): "a", str(b): "b"}
    monkeypatch.setattr(disk_ui, "scan_drive_snapshot", lambda: dict(current))
    from pathlib import PurePath
    class FixturePath:
        home = staticmethod(Path.home)
        def __init__(self, path):
            self.anchor = next((str(p) for p in (a, b, c)
                                if PurePath(path).is_relative_to(p)), "")
    # Only replace Path in the guard after constructing the widget.
    panel = disk_ui.DiskPanel(history_path=tmp_path / "history.sqlite")
    monkeypatch.setattr(disk_ui, "Path", FixturePath)
    monkeypatch.setattr(disk_ui, "volume_identity", lambda root: current.get(root))

    def wait():
        deadline = time.monotonic() + 10
        while panel.worker is not None and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(.005)
        assert panel.worker is None, panel.status.text()

    try:
        panel.this_pc.click()
        assert panel.worker is None
        assert panel.path.isReadOnly()
        current[str(c)] = "c"
        panel.start.click()
        wait()
        assert panel.space_pick.count() == 2
        assert panel.report.root == str(a)
        panel.space_pick.setCurrentIndex(1)
        assert panel.report.root == str(b)
        panel.hash.click()
        wait()
        report = panel.duplicate_report
        assert report.joint and report.group_count == 1 and report.groups[0].duplicate_count == 2
        assert {Path(item.path).parent for item in report.groups[0].files} == {a, b}
        assert not panel.remove_consent.isEnabled() and not panel.recycle.isEnabled()
        assert panel._eligible_duplicates() == set()

        panel.names.click()
        wait()
        assert panel.duplicate_report.mode == "name"
        assert panel.duplicate_report.groups[0].duplicate_count == 2

        current[str(b)] = "unexpected replacement"
        panel.hash.click()
        wait()
        assert "已断开或换盘" in panel.status.text()
        assert panel.duplicate_report is None  # Neither partial results nor the previous scan.
        assert panel.dup.rowCount() == 0 and not panel.export_duplicates.isEnabled()

        monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *args: str(b))
        panel._choose()
        assert panel.path.text() == str(b)
        assert not panel.selected_drives and not panel.path.isReadOnly()
        assert panel.report is None and not panel.space_results
        assert panel.space_pick.isHidden() and panel.detail.rowCount() == 0
    finally:
        panel.close()


@pytest.mark.parametrize("replacement", [None, "new-drive-a"])
def test_space_batch_does_not_show_earlier_drive_replaced_while_scanning_later_one(
        tmp_path, monkeypatch, replacement):
    pytest.importorskip("PySide6")
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    from wise import disk_ui

    app = QApplication.instance() or QApplication([])
    a, b = (tmp_path / name for name in ("drive-a", "drive-b"))
    for root in (a, b):
        root.mkdir()
        (root / "data.txt").write_bytes(b"sample")
    identities = {str(a): "a", str(b): "b"}
    monkeypatch.setattr(disk_ui, "scan_drive_snapshot", lambda: dict(identities))
    panel = disk_ui.DiskPanel(history_path=tmp_path / "history.sqlite")

    class FixturePath:
        def __init__(self, path):
            self.anchor = next((str(p) for p in (a, b) if Path(path).is_relative_to(p)), "")

    monkeypatch.setattr(disk_ui, "Path", FixturePath)
    monkeypatch.setattr(disk_ui, "volume_identity", identities.get)

    def wait():
        deadline = time.monotonic() + 5
        while panel.worker is not None and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(.003)
        assert panel.worker is None

    try:
        panel.this_pc.click()
        panel.start.click()
        wait()
        assert panel.space_pick.count() == 2  # Show normal reports first.
        assert panel.report.root == str(a)

        analyze = disk_ui.analyze

        def exchange_earlier_drive(path, **kwargs):
            if path == str(b):
                identities[str(a)] = replacement
            return analyze(path, **kwargs)

        monkeypatch.setattr(disk_ui, "analyze", exchange_earlier_drive)
        panel.start.click()
        wait()

        assert "已断开或换盘" in panel.status.text()
        assert panel.report is None and panel.space_results == []
        assert panel.space_pick.count() == 0 and panel.detail.rowCount() == 0
        assert panel.space_pick.isHidden()
        assert (a / "data.txt").read_bytes() == (b / "data.txt").read_bytes() == b"sample"
    finally:
        panel.shutdown()
        wait()
        panel.close()
