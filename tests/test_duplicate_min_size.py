from pathlib import Path
import time

import pytest

from wise import disk
from wise.duplicate_export import write_duplicate_report


def test_size_floor_is_inclusive_skips_small_hashes_and_keeps_default(tmp_path):
    for size in (64, 1024):
        for i in range(2):
            (tmp_path / f"{size}-{i}.txt").write_bytes(b"a" * size)
    baseline = disk.find_duplicates(tmp_path)
    result = disk.find_duplicates(tmp_path, min_size=1024)
    assert baseline.group_count == 2 and baseline.hash_read == 4
    assert result.group_count == 1 and result.hash_read == 2
    assert {entry.size for entry in result.groups[0].files} == {1024}
    out = write_duplicate_report(result, tmp_path / "result.txt")
    assert "文件至少 1,024 字节" in out.read_text(encoding="utf-8-sig")


@pytest.mark.parametrize("options", [
    {"mode": "name"}, {"volume_only": True}, {"photos_only": True},
    {"roots": (), "consume": lambda *_: None},
])
def test_floor_cannot_change_other_scan_paths(tmp_path, options):
    with pytest.raises(ValueError, match="手动完全查重"):
        disk.find_duplicates(tmp_path, min_size=1024, **options)


def test_size_filter_qt_default_result_and_scope_invalidation(tmp_path):
    from PySide6.QtWidgets import QApplication
    from wise.disk_ui import DiskPanel

    app = QApplication.instance() or QApplication([])
    folder = tmp_path / "scope"
    folder.mkdir()
    for i in range(2):
        (folder / f"{i}.png").write_bytes(b"tiny")
        (folder / f"{i}.mp4").write_bytes(b"L" * 1024**2)
    panel = DiskPanel(history_path=tmp_path / "state.db")

    def wait():
        until = time.monotonic() + 5
        while panel.worker is not None and time.monotonic() < until:
            app.processEvents()
            time.sleep(.003)
        assert panel.worker is None

    try:
        panel.set_root(folder)
        assert panel.min_duplicate_size.currentData() == 0
        panel.hash.click()
        wait()
        assert panel.duplicate_report.group_count == 2
        assert panel.export_duplicates.isEnabled()
        panel.min_duplicate_size.setCurrentIndex(1)
        assert panel.duplicate_report is None and not panel.export_duplicates.isEnabled()
        panel.hash.click()
        assert not panel.min_duplicate_size.isEnabled()
        wait()
        assert panel.duplicate_report.group_count == 1
        assert "至少为 1.00 MiB" in panel.dup_summary.text()
        panel.start_photo_duplicates(folder)
        wait()
        assert panel.duplicate_report.group_count == 1
        assert all(Path(f.path).suffix == ".png" for f in panel.duplicate_report.groups[0].files)
        assert panel.duplicate_report.min_size == 0
    finally:
        panel.shutdown()
        wait()
        panel.close()
