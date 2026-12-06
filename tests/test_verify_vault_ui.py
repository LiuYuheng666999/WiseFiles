from hashlib import sha256
import sqlite3
import time

from PySide6.QtWidgets import QApplication

from wise.block_archive import import_version
from wise.disk_ui import DiskPanel


def test_check_backup_button_success_and_corruption_without_output(tmp_path):
    app = QApplication.instance() or QApplication([])
    source = tmp_path / "file.txt"
    source.write_bytes(b"same data")
    vault = tmp_path / "archive.wisevault"
    import_version(vault, [source], "期末备份")
    panel = DiskPanel(history_path=tmp_path / "disk-history.db")
    screen = panel.block_archive
    panel.tabs.setCurrentWidget(screen)

    def wait():
        deadline = time.monotonic() + 3
        while panel.worker is not None and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(.002)
        assert panel.worker is None, panel.status.text()

    try:
        assert not screen.verify.isEnabled()
        screen._load(vault)
        wait()
        screen.versions.selectRow(0)
        assert screen.verify.isEnabled()
        contents = sorted(path.name for path in tmp_path.iterdir())
        before = sha256(vault.read_bytes()).digest()
        screen.verify.click()
        assert not screen.verify.isEnabled()
        wait()
        assert "「期末备份」检查通过" in panel.status.text()
        assert sha256(vault.read_bytes()).digest() == before
        assert sorted(path.name for path in tmp_path.iterdir()) == contents

        with sqlite3.connect(vault) as db:
            db.execute("UPDATE blocks SET payload=zeroblob(1048577)")
        before = sha256(vault.read_bytes()).digest()
        screen.verify.click()
        wait()
        assert "备份块无法验证" in panel.status.text()
        assert sha256(vault.read_bytes()).digest() == before
        assert sorted(path.name for path in tmp_path.iterdir()) == contents

        # An invalidated version list must not leave the old selection actionable.
        screen.entries = None
        screen._buttons()
        assert not screen.verify.isEnabled()
        assert not screen.restore.isEnabled()
        assert not screen.remove.isEnabled()
    finally:
        panel.shutdown()
        wait()
        panel.close()
