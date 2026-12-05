"""File-level catalog changes are scoped and never trigger a directory walk."""
import errno
from pathlib import Path
import sqlite3
from threading import Event

from PIL import Image
import pytest

from test_background import Encoder, fixture
from wise import background


DEFAULT = object()


def run(root, catalog, cache, *, changes=DEFAULT, excludes=(), rules=None,
        encoder=None, cancel=None, progress=lambda _: None, allow_photos=lambda: True):
    kwargs = {} if changes is DEFAULT else {"changes": changes}
    return background.run_classification(catalog, cache, [root], excludes, rules or {},
                                         encoder, cancel=cancel or Event(), progress=progress,
                                         allow_photos=allow_photos, **kwargs)


def rows(catalog):
    with sqlite3.connect(catalog) as db:
        return {Path(path).name: (kind, size, label) for path, kind, size, label in
                db.execute("SELECT path,kind,size,visual FROM entries")}


def forbid_walk(*args, **kwargs):
    raise AssertionError("File delta must not call _walk")


def test_delta_rename_overwrite_delete_and_create(tmp_path, monkeypatch):
    root, catalog, cache = fixture(tmp_path)
    old = root / "已有.txt"
    target = root / "目的地.txt"
    old.write_bytes(b"origin")
    target.write_bytes(b"destination")
    keep = root / "未触碰.txt"
    keep.write_bytes(b"unchanged")
    remove = root / "删除.md"
    remove.write_bytes(b"delete")
    assert run(root, catalog, cache).files == 4
    old.replace(target)
    remove.unlink()
    new = root / "新.pdf"
    new.write_bytes(b"x")
    monkeypatch.setattr(background, "_walk", forbid_walk)
    inspect = background._regular_info
    calls = []

    def checked(path, root):
        calls.append(Path(path).name)
        return inspect(path, root)

    monkeypatch.setattr(background, "_regular_info", checked)
    report = run(root, catalog, cache, changes=(old, target, remove, new, new),
                 rules={"pdf": "课件"})
    assert (report.files, report.deleted, report.skipped) == (2, 2, 0)
    assert report.index_complete and not report.needs_full and not report.retry_paths
    assert calls == [old.name, target.name, remove.name, new.name]
    assert rows(catalog) == {target.name: ("文档", 6, None),
                             keep.name: ("文档", 9, None), new.name: ("课件", 1, None)}
    assert target.read_bytes() == b"origin"
    assert not cache.exists()


def test_delta_never_reads_outside_or_excluded_paths(tmp_path, monkeypatch):
    root, catalog, cache = fixture(tmp_path)
    outside = tmp_path / "外部"
    outside.mkdir()
    secret = outside / "秘密.png"
    Image.new("RGB", (12, 12), "blue").save(secret)
    internal = root / "排除" / "排除.png"
    internal.parent.mkdir()
    Image.new("RGB", (12, 12), "red").save(internal)
    assert run(root, catalog, cache).photo_error
    monkeypatch.setattr(background, "_walk", forbid_walk)

    def blocked(*args):
        raise AssertionError("Excluded/outside path must not be inspected")

    monkeypatch.setattr(background, "_safe_chain", blocked)
    model = Encoder()
    report = run(root, catalog, cache, changes=(internal, secret, "relative.png"),
                 encoder=model, excludes=[internal.parent])
    assert (report.files, report.deleted, report.skipped) == (0, 1, 2)
    assert rows(catalog) == {} and model.entered == 0


def test_delta_does_not_follow_symlink_replacement(tmp_path, monkeypatch):
    root, catalog, cache = fixture(tmp_path)
    outside = tmp_path / "personal.txt"
    outside.write_bytes(b"secret")
    original = root / "legit.txt"
    original.write_bytes(b"old")
    run(root, catalog, cache)
    original.unlink()
    try:
        original.symlink_to(outside)
    except OSError:
        pytest.skip("symlink creation is not permitted")
    monkeypatch.setattr(background, "_walk", forbid_walk)
    report = run(root, catalog, cache, changes=[original])
    assert report.deleted == 1 and report.skipped >= 1
    assert not rows(catalog) and outside.read_bytes() == b"secret"


def test_busy_file_and_unavailable_root_preserve_last_catalog_and_retry(tmp_path, monkeypatch):
    root, catalog, cache = fixture(tmp_path)
    photo = root / "a.txt"
    photo.write_bytes(b"index me")
    run(root, catalog, cache)
    monkeypatch.setattr(background, "_walk", forbid_walk)
    inspect = background._regular_info

    def busy(path, active_root):
        if Path(path) == photo:
            raise PermissionError(errno.EACCES, "file busy", path)
        return inspect(path, active_root)

    with monkeypatch.context() as patch:
        patch.setattr(background, "_regular_info", busy)
        report = run(root, catalog, cache, changes=[photo])
        assert report.retry_paths == (str(photo),) and report.skipped == 1 and report.deleted == 0
    root.rename(tmp_path / "lost")
    report = run(root, catalog, cache, changes=[photo])
    assert report.retry_paths == (str(photo),) and report.deleted == 0
    assert rows(catalog) == {"a.txt": ("文档", 8, None)}


def test_unlabelled_directory_notifications_request_full_reconciliation(tmp_path, monkeypatch):
    root, catalog, cache = fixture(tmp_path)
    folder = root / "旧目录"
    folder.mkdir()
    (folder / "内部.txt").touch()
    run(root, catalog, cache)
    target = root / "新目录"
    folder.rename(target)
    monkeypatch.setattr(background, "_walk", forbid_walk)
    assert run(root, catalog, cache, changes=[folder]).needs_full
    assert run(root, catalog, cache, changes=[target]).needs_full
    assert rows(catalog) == {"内部.txt": ("文档", 0, None)}


def test_pending_only_and_unchanged_photo_vectors_not_recomputed(tmp_path, monkeypatch):
    root, catalog, cache = fixture(tmp_path)
    a = root / "原有.png"
    Image.new("RGB", (20, 20), "red").save(a)
    model = Encoder()
    assert run(root, catalog, cache, encoder=model).photos == 1
    b = root / "新的.png"
    Image.new("RGB", (20, 20), "blue").save(b)
    monkeypatch.setattr(background, "_walk", forbid_walk)
    report = run(root, catalog, cache, changes=[a, b])
    assert report.index_complete and report.files == 2
    assert report.photo_error and report.photos == 0
    assert rows(catalog)[a.name][2] == "自然风景"
    # An empty delta should resume only the unresolved photo when model returns.
    report = run(root, catalog, cache, changes=(), encoder=model)
    assert (report.files, report.photos, model.encode_calls) == (0, 1, 2)
    assert rows(catalog)[b.name][2] == "动物宠物"
    with sqlite3.connect(cache) as db:
        assert db.execute("SELECT count(*) from photo_vectors").fetchone()[0] == 2


def test_cancelling_photo_phase_preserves_index_completion(tmp_path):
    root, catalog, cache = fixture(tmp_path)
    a = root / "一.png"
    Image.new("RGB", (20, 20), "red").save(a)
    stop = Event()
    model = Encoder()
    report = run(root, catalog, cache, encoder=model, cancel=stop,
                 progress=lambda message: stop.set() if "分析照片" in message else None)
    assert report.cancelled and report.index_complete
    assert not run(root, catalog, cache, cancel=stop, changes=[a]).index_complete
    assert rows(catalog)[a.name][2] == "自然风景"


def test_power_policy_defers_photo_batches_without_blocking_file_index(tmp_path, monkeypatch):
    root, catalog, cache = fixture(tmp_path)
    art = root / "待分类.png"
    Image.new("RGB", (20, 20), "red").save(art)
    (root / "正文.txt").write_text("text")
    model = Encoder()
    report = run(root, catalog, cache, encoder=model, allow_photos=lambda: False)
    assert (report.index_complete, report.files, report.photo_deferred, model.entered) == (True, 2, True, 0)
    assert art.name in rows(catalog) and not cache.exists()
    monkeypatch.setattr(background, "_walk", forbid_walk)
    report = run(root, catalog, cache, changes=(), encoder=model)
    assert report.photos == 1 and not report.photo_deferred
    assert model.entered == model.encode_calls == 1


def test_power_policy_transition_stops_before_next_model_call(tmp_path):
    root, catalog, cache = fixture(tmp_path)
    art = root / "待分类.png"
    Image.new("RGB", (20, 20), "red").save(art)
    model = Encoder()
    steps = iter([True, True, False])
    report = run(root, catalog, cache, encoder=model, allow_photos=lambda: next(steps))
    assert report.photo_deferred and not report.cancelled and report.index_complete
    assert (report.files, report.photos, model.entered, model.encode_calls) == (1, 0, 1, 0)
    assert rows(catalog)[art.name][2] is None
