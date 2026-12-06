"""No production disks or private directories are scanned by these tests."""
import json
from pathlib import Path
import sqlite3
from threading import Event
import time

from PIL import Image

from wise import background, background_scope
from wise.background_scope import ALL_FIXED, CUSTOM, EXPANDED
from wise.state import State


def test_windows_drive_candidates_filter_types_and_removable_buses():
    mask = sum(1 << (ord(letter) - ord("A")) for letter in "CDEFGH")
    types = dict(zip("CDEFGH", (3, 3, 4, 2, 5, 3)))
    called = []

    def external(letter):
        called.append(letter)
        return letter == "H"

    assert background_scope._fixed_drive_roots(mask, lambda p: types[p[0]], external) == ["C:\\", "D:\\"]
    assert called == ["C", "D", "H"]
    assert background_scope._internal_bus(17, False)  # Internal NVMe
    assert background_scope._internal_bus(11, False)  # Internal SATA
    assert not background_scope._internal_bus(17, True)
    assert not background_scope._internal_bus(7, False)  # USB even if reported as fixed
    assert not background_scope._internal_bus(0, False)  # Unknown
    assert not background_scope._internal_bus(17, None)  # Hotplug probe unavailable


def test_legacy_explicit_scope_migrates_and_inert_switch_stays_off(tmp_path):
    first = tmp_path / "first"
    first.mkdir()
    first_file = first / "settings.json"
    folder = tmp_path / "custom"
    first_file.write_text(json.dumps({"background_enabled": True, "background_roots": [str(folder)]}))
    s = State(first)
    assert s.settings["background_scope"] == CUSTOM
    assert s.settings["background_roots"] == [str(folder)]
    assert s.settings["background_enabled"] is True
    first_file.write_text(json.dumps({"background_enabled": True, "background_roots": []}))
    s = State(first)
    assert s.settings["background_scope"] == ALL_FIXED
    assert s.settings["background_enabled"] is False


def test_exclusion_is_prefix_boundary_and_hides_old_file_photo_and_tag_rows(tmp_path, monkeypatch):
    root = tmp_path / "drive"
    secret = root / "secret"
    visible = root / "secret-public"
    for directory in (secret, visible):
        directory.mkdir(parents=True)
        (directory / "file.txt").write_text("unchanged")
        Image.new("RGB", (16, 16)).save(directory / "photo.png")
    db = tmp_path / "catalog.sqlite3"
    cache = tmp_path / "cache.sqlite3"
    background.run_classification(db, cache, [root], (), {}, None, cancel=Event())
    _, rows = background.overview(db, [root], mode="photos", group="待分析")
    assert len(rows) == 2
    assert background.edit_photo_tags(db, [root], rows, ["标签"]) == (2, 0)
    locked = next(row for row in rows if Path(row["path"]).is_relative_to(secret))
    assert background.photo_tags(db, [root], locked["path"], locked["stamp"]) == ["标签"]

    assert background.overview(db, [root], excludes=[secret])[0] == [("图片", 1), ("文档", 1)]
    _, rows = background.tag_overview(db, [root], tag="标签", excludes=[secret])
    assert [Path(r["path"]).parent for r in rows] == [visible]
    assert not background.photo_tags(db, [root], locked["path"], locked["stamp"], excludes=[secret])

    original = background.os.scandir

    def checked(path):
        assert not Path(path).is_relative_to(secret)
        return original(path)

    monkeypatch.setattr(background.os, "scandir", checked)
    background.run_classification(db, cache, [root, secret], [secret], {}, None, cancel=Event())
    assert background.overview(db, [root], excludes=[secret])[0] == [("图片", 1), ("文档", 1)]


def test_panel_defaults_and_three_scope_modes(tmp_path, monkeypatch):
    from PySide6.QtWidgets import QApplication, QFileDialog
    from wise import background_ui as ui

    monkeypatch.setattr(ui, "_CHANGE_POLL_MS", 40)
    fixed = [tmp_path / drive for drive in ("C", "D")]
    external = tmp_path / "external"
    secret = fixed[0] / "secret"
    for root in (*fixed, external, secret):
        root.mkdir()
        (root / "file.txt").write_text("unchanged")
    monkeypatch.setattr(ui, "local_fixed_roots", lambda: list(map(str, fixed)))
    monkeypatch.setattr(ui, "volume_identity", lambda _: "test-guid")
    app = QApplication.instance() or QApplication([])
    s = State(tmp_path / "state")
    panel = ui.BackgroundPanel(s, None, location=lambda: tmp_path, can_start=lambda: True,
                               hold_model=lambda: None, release_model=lambda: None)

    def wait(predicate, seconds=6):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            app.processEvents()
            if predicate():
                return True
            time.sleep(.014)
        return False

    try:
        assert not panel.enable.isChecked()
        assert not panel.database.exists() and panel.watcher is None
        assert panel.scopes == list(map(str, fixed))
        assert panel.add_scope_button.isEnabled()

        monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *_: str(external))
        panel.add_scope_button.click()
        assert s.settings["background_scope"] == EXPANDED
        monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *_: str(secret))
        panel.add_exclusion()
        assert panel.scopes == list(map(str, (*fixed, external)))
        assert panel.watcher is None and not panel.database.exists()
        panel.enable.setChecked(True)

        def visible_files():
            try:
                _, rows = background.overview(panel.database, panel.scopes, group="文档",
                                               excludes=panel.exclusions())
            except sqlite3.OperationalError as exc:
                # The worker creates the database file before initializing its tables.
                if str(exc) != "no such table: entries":
                    raise
                return set()
            return {Path(row["path"]).parent for row in rows}

        assert wait(lambda: visible_files() == {*fixed, external})
        panel.scope_mode.setCurrentIndex(panel.scope_mode.findData(CUSTOM))
        assert panel.scopes == [str(external)] and visible_files() == {external}
        panel.scope_mode.setCurrentIndex(panel.scope_mode.findData(ALL_FIXED))
        assert panel.scopes == list(map(str, fixed)) and visible_files() == set(fixed)
        panel.enable.setChecked(False)
        new = State(s.directory)
        assert new.settings["background_roots"] == [str(external)]
        assert new.settings["background_scope"] == ALL_FIXED
        assert new.settings["background_exclude"] == [str(secret)]
        assert not new.settings["background_enabled"]
    finally:
        panel.shutdown()
        panel.close()


def test_manually_selected_volume_not_replaced_by_a_different_disk_at_same_path(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from PySide6.QtWidgets import QApplication
    from wise import background_ui as ui
    monkeypatch.setattr(ui, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(ui, "local_fixed_roots", lambda: [])
    external = str(tmp_path / "external")
    monkeypatch.setattr(ui, "volume_identity", lambda _: "different-volume-guid")
    app = QApplication.instance() or QApplication([])
    s = State(tmp_path / "state")
    s.settings.update(background_scope=CUSTOM, background_roots=[external],
                      background_volumes={background.scope_key(external): "expected-volume-guid"})
    panel = ui.BackgroundPanel(s, None, location=lambda: tmp_path, can_start=lambda: True,
                               hold_model=lambda: None, release_model=lambda: None)
    try:
        assert panel.scopes == []
        assert panel.watcher is None
        monkeypatch.setattr(ui, "volume_identity", lambda _: "expected-volume-guid")
        assert panel.refresh_manual_roots()
        assert panel.scopes == [external]
    finally:
        panel.shutdown()
        panel.close()


def test_active_volume_change_aborts_before_reconciliation_or_new_directory(tmp_path, monkeypatch):
    root = tmp_path / "external"
    root.mkdir()
    (root / "earlier.txt").write_text("earlier")
    (root / "new-subfolder").mkdir()
    catalog = tmp_path / "catalog.sqlite3"
    cache = tmp_path / "cache.sqlite3"
    background.run_classification(catalog, cache, [root], (), {}, None, cancel=Event())
    (root / "earlier.txt").unlink()
    (root / "new-subfolder" / "other.txt").write_text("other")
    observed = ["expected"]
    real_walk = background.os.scandir

    def disconnect_after_opening_root(path):
        assert Path(path) == root, "worker must not enter the new directory after volume changes"
        result = real_walk(path)
        observed[0] = "other-volume"
        return result

    monkeypatch.setattr(background.os, "scandir", disconnect_after_opening_root)
    report = background.run_classification(
        catalog, cache, [root], (), {}, None, cancel=Event(),
        expected_volumes={root.anchor.casefold(): "expected"},
        identify_volume=lambda _: observed[0])
    assert report.volume_changed and report.cancelled and not report.index_complete
    _, rows = background.overview(catalog, [root], group="文档")
    assert [Path(r["path"]).name for r in rows] == ["earlier.txt"]


def test_delta_from_reassigned_drive_cannot_update_catalog(tmp_path):
    root = tmp_path / "external"
    root.mkdir()
    changed = root / "other.txt"
    changed.write_text("new disk, not opted in")
    catalog = tmp_path / "catalog.sqlite3"
    report = background.run_classification(
        catalog, tmp_path / "cache.sqlite3", [root], (), {}, None, cancel=Event(),
        changes=[str(changed)], expected_volumes={root.anchor.casefold(): "original"},
        identify_volume=lambda _: None)
    assert report.volume_changed and report.updated == 0
    assert background.overview(catalog, [root]) == ([], [])
