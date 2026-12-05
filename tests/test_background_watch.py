from pathlib import Path
import time

import pytest

from wise.background_watch import ChangeInbox
from wise.background import overview


def test_inbox_coalesces_paths_filters_scope_and_handles_cross_root_moves(tmp_path):
    roots = [tmp_path / "left", tmp_path / "right"]
    excluded = roots[0] / "skip"
    inbox = ChangeInbox(roots, [excluded])
    a, b = [path / "item.txt" for path in roots]
    inbox.record("modified", False, a)
    inbox.record("closed", False, a)
    inbox.record("created", False, excluded / "ignored.txt")
    inbox.record("created", False, tmp_path / "unknown.txt")
    inbox.record("modified", True, roots[0])
    inbox.record("moved", False, a, b)
    assert inbox.ready()
    assert inbox.drain() == ((), tuple(map(str, (a, b))))
    assert not inbox.ready()


def test_inbox_repairs_only_dirty_roots_after_overflow_or_directory_move(tmp_path, monkeypatch):
    from wise import background_watch

    monkeypatch.setattr(background_watch, "_LIMIT", 2)
    a, b, c = (tmp_path / name for name in "abc")
    inbox = ChangeInbox([a, b, c])
    inbox.record("modified", False, c / "untouched-root.txt")
    for i in range(3):
        inbox.record("created", False, a / f"file{i}")
    inbox.record("moved", True, b / "old", b / "new")
    assert inbox.drain() == ((str(a), str(b)), ())
    assert inbox.drain() == ((), (str(c / "untouched-root.txt"),))


def test_qt_live_watch_processes_file_changes_without_a_full_sweep(tmp_path, monkeypatch):
    from PySide6.QtWidgets import QApplication
    from wise.app import Window
    from wise import background_ui

    folder = tmp_path / "selected"
    folder.mkdir()
    for i in range(30):
        (folder / f"baseline{i}.txt").write_text("base", encoding="utf-8")
    original = background_ui.run_classification
    calls = []

    def measured(*args, **kwargs):
        calls.append(kwargs["changes"])
        return original(*args, **kwargs)

    monkeypatch.setattr(background_ui, "_CHANGE_POLL_MS", 50)
    monkeypatch.setattr(background_ui, "run_classification", measured)
    app = QApplication.instance() or QApplication([])
    window = Window(tmp_path / "app")
    panel = window.background

    def wait(predicate, seconds=8):
        t = time.monotonic() + seconds
        while time.monotonic() < t:
            app.processEvents()
            if predicate():
                return True
            time.sleep(.02)
        return False

    def idle():
        return (panel.job is None and not panel.timer.isActive()
                and not panel.watcher.inbox.ready() and not panel.pending_restart)

    def scope_counts():
        return dict(overview(panel.database, [folder])[0])

    try:
        window.show()
        window.pages.setCurrentWidget(panel)
        panel.save_scopes([str(folder)])
        panel.scope_changed()
        panel.enable.setChecked(True)
        if not wait(lambda: panel.watcher.healthy, seconds=4):
            pytest.skip("native filesystem notifications not available in this test host")
        assert wait(lambda: idle() and scope_counts().get("文档") == 30)
        calls.clear()
        added = folder / "new.mp4"
        later = folder / "renamed.wav"
        added.write_bytes(b"fixture")
        assert wait(lambda: idle() and scope_counts().get("视频") == 1)
        added.rename(later)
        assert wait(lambda: idle() and scope_counts().get("音频") == 1 and "视频" not in scope_counts())
        later.unlink()
        assert wait(lambda: idle() and "音频" not in scope_counts())
        assert calls and all(change and set(change) <= {str(added), str(later)} for change in calls)
        panel.enable.setChecked(False)
        assert panel.watcher is None and not panel.change_poll.isActive()
    finally:
        window.close()
        app.processEvents()


def test_photo_page_gallery_and_charge_resume(tmp_path, monkeypatch):
    from PIL import Image
    from PySide6.QtWidgets import QApplication
    from wise.app import Window
    from wise import background, background_ui

    class Fake:
        image_count = 0

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def query(self, prompt):
            vector = [0.] * 768
            vector[[x[1] for x in background.SCENES + background.TAG_PROMPTS].index(prompt)] = 1.
            return vector

        def images(self, entries):
            self.image_count += len(entries)
            return [[1.] + [0.] * 767 for _ in entries]

    on_battery = [True]
    monkeypatch.setattr(background_ui, "is_on_battery", lambda: on_battery[0])
    monkeypatch.setattr(background_ui, "_CHANGE_POLL_MS", 50)
    folder = tmp_path / "selected"
    folder.mkdir()
    picture = folder / "camera.jpg"
    Image.new("RGB", (120, 80), "green").save(picture)
    app = QApplication.instance() or QApplication([])
    window = Window(tmp_path / "app")
    panel = window.background
    model = panel.encoder = Fake()

    def wait(pred):
        t = time.monotonic() + 8
        while time.monotonic() < t:
            app.processEvents()
            if pred():
                return True
            time.sleep(.02)
        return False

    try:
        window.show()
        window.pages.setCurrentWidget(panel)
        panel.save_scopes([str(folder)])
        panel.scope_changed()
        panel.battery.setChecked(True)
        panel.enable.setChecked(True)
        assert wait(lambda: panel.waiting_for_power and panel.job is None)
        assert dict(overview(panel.database, [folder], mode="photos")[0]) == {background.PENDING: 1}
        assert model.image_count == 0
        on_battery[0] = False
        assert wait(lambda: model.image_count == 1 and panel.job is None)
        panel.mode.setCurrentIndex(1)
        panel.group.setCurrentIndex(panel.group.findData("自然风景"))
        assert panel.views.currentWidget() is panel.gallery_page
        assert len(panel.gallery.model.rows) == 1
        panel.gallery_toggle.setChecked(False)
        assert panel.views.currentWidget() is panel.results
        assert panel.results.model.rowCount() == 1
    finally:
        window.close()
        app.processEvents()
