import sqlite3
import time
from threading import Event

import pytest
from PIL import Image

from wise.background import (
    PENDING, correct_photo_group, overview, run_classification,
)


def _setup(tmp):
    album = tmp / "相册"
    album.mkdir()
    photos = album / "照片.png"
    Image.new("RGB", (24, 24), "red").save(photos)
    db, cache = tmp / "catalog.db", tmp / "photo-cache.db"
    run_classification(db, cache, [album], [], {}, None, cancel=Event())
    return album, photos, db, cache


def _rows(db, album, group=PENDING):
    return overview(db, [album], mode="photos", group=group)[1]


def test_manual_group_is_persistent_and_can_return_to_automatic(tmp_path):
    album, image, db, cache = _setup(tmp_path)
    change = _rows(db, album)
    before = image.read_bytes()
    assert correct_photo_group(db, [album], change, "美食饮品") == (1, 0)
    assert not _rows(db, album)
    assert _rows(db, album, "美食饮品")[0]["manual"]
    run_classification(db, cache, [album], [], {}, None, cancel=Event())
    fixed = _rows(db, album, "美食饮品")
    assert len(fixed) == 1 and image.read_bytes() == before
    assert correct_photo_group(db, [album], fixed, None) == (1, 0)
    assert len(_rows(db, album)) == 1
    assert not _rows(db, album)[0]["manual"]


def test_replaced_photo_rejects_stale_selection_and_old_correction(tmp_path):
    album, image, db, cache = _setup(tmp_path)
    selected = _rows(db, album)
    assert correct_photo_group(db, [album], selected, "活动运动") == (1, 0)
    Image.new("RGB", (43, 50), "blue").save(image)
    assert correct_photo_group(db, [album], selected, "自然风景") == (0, 1)
    run_classification(db, cache, [album], [], {}, None, cancel=Event(), changes=[image])
    assert not _rows(db, album, "活动运动") and len(_rows(db, album)) == 1


def test_old_catalog_still_browses_and_migrates_on_first_correction(tmp_path):
    album, image, db, _ = _setup(tmp_path)
    with sqlite3.connect(db) as conn:
        conn.execute("DROP TABLE photo_overrides")
    selected = _rows(db, album)
    assert len(selected) == 1 and not selected[0]["manual"]
    assert correct_photo_group(db, [album], selected, "截图文档") == (1, 0)
    assert len(_rows(db, album, "截图文档")) == 1
    with pytest.raises(ValueError):
        correct_photo_group(db, [album], selected, "任意文本")
    assert correct_photo_group(db, [album], selected, None, excludes=[album]) == (0, 1)


def test_correction_button_operates_through_photo_view(tmp_path, monkeypatch):
    from PySide6.QtWidgets import QApplication, QInputDialog
    from wise.app import Window

    app = QApplication.instance() or QApplication([])
    window = Window(tmp_path / "app")
    album = tmp_path / "album"
    album.mkdir()
    picture = album / "pic.png"
    Image.new("RGB", (44, 55), "red").save(picture)
    panel = window.background
    run_classification(panel.database, panel.photo_cache, [album], [], {}, None, cancel=Event())
    panel.save_scopes([str(album)])
    try:
        window.show()
        panel.scope_changed()
        window.pages.setCurrentWidget(panel)
        panel.mode.setCurrentIndex(1)
        panel.group.setCurrentIndex(panel.group.findData(PENDING))
        assert len(panel.gallery.model.rows) == 1
        panel.gallery.view.selectRow(0)
        monkeypatch.setattr(QInputDialog, "getItem", lambda *_: ("自然风景", True))
        panel.correct_button.click()
        t = time.monotonic() + 5
        while panel.correction_job is not None and time.monotonic() < t:
            app.processEvents()
            time.sleep(.02)
        assert len(_rows(panel.database, album, "自然风景")) == 1

        panel.gallery_toggle.setChecked(False)
        panel.group.setCurrentIndex(panel.group.findData("自然风景"))
        panel.results.table.selectRow(0)
        monkeypatch.setattr(QInputDialog, "getItem", lambda *_: ("恢复自动分组", True))
        panel.correct_button.click()
        t = time.monotonic() + 5
        while panel.correction_job is not None and time.monotonic() < t:
            app.processEvents()
            time.sleep(.02)
        assert not _rows(panel.database, album, "自然风景")
        assert len(_rows(panel.database, album)) == 1
        assert picture.is_file()
    finally:
        window.close()
        app.processEvents()


def test_manual_group_and_tags_follow_unchanged_photo_after_rename_and_attribute_change(tmp_path):
    import stat
    from wise.background import edit_photo_tags, photo_tags

    album, image, catalog, cache = _setup(tmp_path)
    initial = _rows(catalog, album)
    assert correct_photo_group(catalog, [album], initial, "美食饮品") == (1, 0)
    assert edit_photo_tags(catalog, [album], initial, ["家庭相册"]) == (1, 0)
    renamed = album / "新名字.png"
    image.rename(renamed)
    renamed.chmod(stat.S_IREAD)
    try:
        run_classification(catalog, cache, [album], [], {}, None, cancel=Event(), changes=[image, renamed])
        row, = _rows(catalog, album, "美食饮品")
        assert row["path"] == str(renamed)
        assert photo_tags(catalog, [album], row["path"], row["stamp"]) == ["家庭相册"]
    finally:
        renamed.chmod(stat.S_IREAD | stat.S_IWRITE)
