"""A committed write must not be presented as a failed backup."""
import sqlite3
import time

from PySide6.QtWidgets import QApplication, QFileDialog, QInputDialog, QMessageBox

from wise import block_archive as archive
from wise.disk_ui import DiskPanel


def _wait(app, panel):
    end = time.monotonic() + 6
    while panel.worker is not None and time.monotonic() < end:
        app.processEvents()
        time.sleep(.003)
    assert panel.worker is None


def test_backup_committed_when_usage_temporarily_unavailable(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    panel = DiskPanel(history_path=tmp_path / "state.db")
    vault = tmp_path / "backup.wisevault"
    source = tmp_path / "data.txt"
    source.write_bytes(b"backup contents")
    archive.create_library(vault)
    box = panel.block_archive
    try:
        box._load(vault)
        _wait(app, panel)
        original_usage = archive.usage

        def unavailable(_):
            raise OSError("drive momentarily unavailable")

        monkeypatch.setattr(archive, "usage", unavailable)
        monkeypatch.setattr(QFileDialog, "getOpenFileNames", lambda *a: ([str(source)], ""))
        monkeypatch.setattr(QInputDialog, "getText", lambda *a: ("new backup", True))
        box.add.click()
        _wait(app, panel)
        assert len(archive.versions(vault)) == 1
        assert "已备份 1 个文件" in panel.status.text()
        assert "空间统计暂未更新" in panel.status.text()
        assert box.versions.rowCount() == 1

        monkeypatch.setattr(archive, "usage", original_usage)
        box.refresh.click()
        _wait(app, panel)
        assert box.versions.rowCount() == 1
        assert "磁盘占用" in box.metrics.text()
        assert source.read_bytes() == b"backup contents"
    finally:
        panel.shutdown()
        _wait(app, panel)
        panel.close()


def test_deleted_version_is_not_left_in_stale_table(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    panel = DiskPanel(history_path=tmp_path / "state.db")
    vault = tmp_path / "backup.wisevault"
    source = tmp_path / "data.txt"
    source.write_bytes(b"backup contents")
    archive.create_library(vault)
    archive.import_version(vault, [source], "existing")
    box = panel.block_archive
    try:
        box._load(vault)
        _wait(app, panel)
        box.versions.selectRow(0)
        assert box.remove.isEnabled()
        original_versions = archive.versions

        def unavailable(_):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(archive, "versions", unavailable)
        monkeypatch.setattr(QMessageBox, "exec", lambda *a: QMessageBox.StandardButton.Yes)
        box.remove.click()
        _wait(app, panel)
        assert original_versions(vault) == ()
        assert "已删除所选版本" in panel.status.text()
        assert "版本列表暂未更新" in panel.status.text()
        assert box.versions.rowCount() == 0
        assert not box.remove.isEnabled() and not box.restore.isEnabled()
        assert not box.add.isEnabled() and box.refresh.isEnabled()

        monkeypatch.setattr(archive, "versions", original_versions)
        box.refresh.click()
        _wait(app, panel)
        assert "磁盘占用" in box.metrics.text()
        assert source.read_bytes() == b"backup contents"
    finally:
        panel.shutdown()
        _wait(app, panel)
        panel.close()


def test_failed_write_still_reports_failure(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    panel = DiskPanel(history_path=tmp_path / "state.db")
    vault = tmp_path / "backup.wisevault"
    source = tmp_path / "data.txt"
    source.write_bytes(b"backup contents")
    archive.create_library(vault)
    box = panel.block_archive
    try:
        box._load(vault)
        _wait(app, panel)

        def failed_import(*a, **kw):
            raise OSError("test write failed")

        monkeypatch.setattr(archive, "import_version", failed_import)
        monkeypatch.setattr(QFileDialog, "getOpenFileNames", lambda *a: ([str(source)], ""))
        monkeypatch.setattr(QInputDialog, "getText", lambda *a: ("new backup", True))
        box.add.click()
        _wait(app, panel)
        assert "操作失败" in panel.status.text()
        assert archive.versions(vault) == ()
        assert box.versions.rowCount() == 0
    finally:
        panel.shutdown()
        _wait(app, panel)
        panel.close()
