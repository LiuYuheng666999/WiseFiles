from io import BytesIO
from pathlib import Path
import os
from threading import Event
import time

from PIL import Image
import pytest

from wise import background, photos
from wise.state import State


def vector(index):
    v = [0.0] * 768
    v[index] = 1.0
    return v


class Encoder:
    def __init__(self, fail=False):
        self.fail, self.encode_calls, self.entered = fail, 0, 0

    def __enter__(self):
        self.entered += 1
        if self.fail:
            raise RuntimeError("模型尚未准备")
        return self

    def __exit__(self, *_):
        pass

    def query(self, prompt):
        return vector([value for _, value in background.SCENES + background.TAG_PROMPTS].index(prompt))

    def images(self, payloads):
        result = []
        for data in payloads:
            with Image.open(BytesIO(data)) as image:
                red, _, blue = image.getpixel((0, 0))
            result.append(vector(0 if red > blue else 2))
        self.encode_calls += len(payloads)
        return result


def fixture(tmp):
    root = tmp / "所选目录"
    root.mkdir()
    app = tmp / "app"
    app.mkdir()
    return root, app / "background.sqlite3", app / "photos.sqlite3"


def run(root, db, cache, model, *, excluded=(), rules=None, cancel=None, progress=lambda _: None):
    return background.run_classification(db, cache, [str(root)], excluded, rules or {}, model,
                                         cancel=cancel or Event(), progress=progress)


def counts(db, root, mode):
    return dict(background.overview(db, [root], mode=mode)[0])


def test_opt_in_stock_settings_and_cancel_prevents_creating_database(tmp_path):
    assert State(tmp_path / "home").settings["background_enabled"] is False
    root, db, cache = fixture(tmp_path)
    cancel = Event()
    cancel.set()
    assert run(root, db, cache, Encoder(), cancel=cancel).cancelled
    assert not db.exists() and not cache.exists()


def test_files_custom_rules_and_visual_groups_stay_virtual(tmp_path):
    root, db, cache = fixture(tmp_path)
    clip = root / "影片.mp4"
    clip.write_bytes(b"video")
    note = root / "讲义.txt"
    note.write_text("unchanged", encoding="utf-8")
    red = root / "IMG_6210.jpg"
    blue = root / "IMG_0912.png"
    Image.new("RGB", (40, 40), "red").save(red)
    Image.new("RGB", (40, 40), "blue").save(blue)
    (root / "手机照片.heic").write_bytes(b"not supported")
    original = {p.name: p.read_bytes() for p in root.iterdir()}
    model = Encoder()
    report = run(root, db, cache, model, rules={"txt": "课件"})
    assert (report.files, report.photos, model.encode_calls) == (5, 2, 2)
    assert counts(db, root, "files") == {"视频": 1, "课件": 1, "图片": 3}
    assert counts(db, root, "photos") == {"自然风景": 1, "动物宠物": 1, background.UNREADABLE: 1}
    assert {p.name: p.read_bytes() for p in root.iterdir()} == original

    # Reopen settings and scan again: nothing is encoded if files haven't changed.
    other_process_model = Encoder()
    assert run(root, db, cache, other_process_model).photos == 0
    assert other_process_model.entered == 0
    Image.new("RGB", (55, 40), "red").save(blue)
    clip.unlink()
    report = run(root, db, cache, model)
    assert (report.files, report.photos, model.encode_calls) == (4, 1, 3)
    assert counts(db, root, "photos") == {"自然风景": 2, background.UNREADABLE: 1}
    assert "视频" not in counts(db, root, "files")
    groups, rows = background.overview(db, [root], mode="photos", group="自然风景", limit=1, offset=1)
    assert len(rows) == 1 and len(groups) == 2


def test_model_missing_does_not_block_files_then_reuses_search_cache(tmp_path):
    root, db, cache = fixture(tmp_path)
    art = root / "cached.png"
    Image.new("RGB", (26, 26), "red").save(art)
    (root / "note.txt").write_text("note")
    report = run(root, db, cache, Encoder(fail=True))
    assert report.photo_error and report.files == 2
    assert counts(db, root, "photos") == {background.PENDING: 1}
    model = Encoder()
    photos.search_photos(root, background.SCENES[0][1], model, cache, cancel=Event(), progress=lambda _: None)
    assert model.encode_calls == 1
    assert run(root, db, cache, model).photos == 1
    assert model.encode_calls == 1
    assert counts(db, root, "photos") == {"自然风景": 1}


def test_exclusions_and_other_folders_remain_out_of_scope(tmp_path):
    root, db, cache = fixture(tmp_path)
    sub = root / "排除"
    other = tmp_path / "外部"
    sub.mkdir()
    other.mkdir()
    (root / "1.pdf").write_bytes(b"in")
    (sub / "2.pdf").write_bytes(b"excluded")
    (other / "3.pdf").write_bytes(b"outside")
    try:
        (root / "link").symlink_to(other, target_is_directory=True)
    except OSError:
        pass
    assert run(root, db, cache, Encoder(), excluded=[sub]).files == 1
    groups, rows = background.overview(db, [root], group="文档")
    assert groups == [("文档", 1)]
    assert Path(rows[0]["path"]).name == "1.pdf"
    assert background.overview(db, [other]) == ([], [])
    with pytest.raises(ValueError):
        background.validate_scope(str(sub), [str(root)], db.parent)


def test_stopping_mid_run_preserves_batch_and_resumes_without_reencoding(tmp_path):
    root, db, cache = fixture(tmp_path)
    for i in range(9):
        Image.new("RGB", (12, 12), "red").save(root / f"{i}.png")
    cancel = Event()
    model = Encoder()
    result = run(root, db, cache, model, cancel=cancel,
                 progress=lambda text: cancel.set() if "处理 8 张" in text else None)
    assert result.cancelled and result.photos == 8
    assert counts(db, root, "photos") == {"自然风景": 8, background.PENDING: 1}
    assert run(root, db, cache, model).photos == 1
    assert counts(db, root, "photos") == {"自然风景": 9}
    assert model.encode_calls == 9


def test_ambiguous_prototype_is_not_reported_as_a_known_category():
    assert background.best_scene(vector(0), [("A", vector(0)), ("B", vector(0))]) == background.UNSURE


def test_window_checkbox_runs_and_pauses_without_moving_files(tmp_path, monkeypatch):
    from PySide6.QtWidgets import QApplication, QFileDialog
    from wise.app import Window

    root, db, cache = fixture(tmp_path)
    (root / "a.txt").write_text("preserve")
    app = QApplication.instance() or QApplication([])
    window = Window(db.parent)
    try:
        window.show()
        panel = window.background
        window.pages.setCurrentWidget(panel)
        assert not panel.enable.isChecked() and not panel.database.exists()
        monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *_: str(root))
        panel.scope_mode.setCurrentIndex(panel.scope_mode.findData("custom"))
        panel.add_scope()
        assert not panel.database.exists()
        panel.enable.setChecked(True)
        end = time.monotonic() + 5
        while time.monotonic() < end:
            app.processEvents()
            if panel.database.exists() and panel.job is None:
                break
            time.sleep(.02)
        assert counts(panel.database, root, "files") == {"文档": 1}
        panel.group.setCurrentIndex(panel.group.findData("文档"))
        assert panel.results.model.rowCount() == 1
        panel.enable.setChecked(False)
        assert not panel.timer.isActive()
        assert not State(db.parent).settings["background_enabled"]
        assert (root / "a.txt").read_text() == "preserve"
    finally:
        window.close()
        app.processEvents()


@pytest.mark.parametrize("cutover", [1, len(background.SCENES) + 1])
def test_battery_transition_pauses_between_photo_model_prompts(tmp_path, cutover):
    root, db, cache = fixture(tmp_path)
    Image.new("RGB", (30, 30), "red").save(root / "photo.png")
    (root / "note.txt").write_text("still classified")
    prompts = []
    mains = True

    class UnpluggingEncoder(Encoder):
        def query(self, prompt):
            nonlocal mains
            assert mains, "started another model request while on battery"
            prompts.append(prompt)
            if len(prompts) == cutover:
                mains = False
            return super().query(prompt)

    model = UnpluggingEncoder()
    result = background.run_classification(db, cache, [root], (), {}, model,
                                           cancel=Event(), allow_photos=lambda: mains)
    assert result.index_complete and result.photo_deferred and result.photos == 0
    assert counts(db, root, "files") == {"文档": 1, "图片": 1}
    assert counts(db, root, "photos") == {background.PENDING: 1}
    assert len(prompts) == cutover and model.encode_calls == 0

    mains = True
    result = background.run_classification(db, cache, [root], (), {}, model,
                                           cancel=Event(), changes=(), allow_photos=lambda: mains)
    assert result.index_complete and not result.photo_deferred and result.photos == 1
    assert result.files == 0 and model.encode_calls == 1
    assert counts(db, root, "photos") == {"自然风景": 1}
