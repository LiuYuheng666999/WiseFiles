from io import BytesIO
from pathlib import Path
from threading import Event

from PIL import Image

from wise import photos


class ColorEncoder:
    """Deterministic fixture encoder for testing the index and ranking."""

    def __init__(self):
        self.image_calls = 0

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def query(self, text):
        assert text == "暖色图案"
        return [1.0, 0.0] + [0.0] * 766

    def images(self, images):
        vectors = []
        for encoded in images:
            with Image.open(BytesIO(encoded)) as image:
                assert max(image.size) <= 1024
                assert not image.getexif()
                red, _, blue = image.getpixel((0, 0))
            vectors.append(([1.0, 0.0] if red > blue else [0.0, 1.0]) + [0.0] * 766)
            self.image_calls += 1
        return vectors


def test_photo_search_ranks_and_reuses_vectors(tmp_path):
    source = tmp_path / "照片"
    source.mkdir()
    red = source / "z.jpg"
    blue = source / "a.png"
    exif = Image.Exif()
    exif[270] = "private EXIF test text"
    Image.new("RGB", (1400, 800), "red").save(red, exif=exif)
    Image.new("RGB", (200, 200), "blue").save(blue)
    (source / "broken.jpg").write_bytes(b"not an image")
    cache = tmp_path / "cache.sqlite"
    encoder = ColorEncoder()

    def search():
        return photos.search_photos(source, "暖色图案", encoder, cache, cancel=Event(), progress=lambda _: None)

    initial = search()
    assert [Path(row["path"]) for row in initial.rows] == [red, blue]
    assert (initial.generated, initial.evaluated, initial.skipped) == (2, 2, 1)
    assert search().generated == 0
    assert encoder.image_calls == 2
    Image.new("RGB", (1500, 800), "blue").save(red)
    updated = search()
    assert updated.generated == 1
    assert [Path(row["path"]) for row in updated.rows] == [blue, red]


def test_photo_search_resumes_after_batch_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(photos, "MAX_NEW", 1)
    root = tmp_path / "photos"
    root.mkdir()
    for name in ("a.png", "b.png"):
        Image.new("RGB", (10, 10), "red").save(root / name)
    encoder = ColorEncoder()
    cache = tmp_path / "cache.sqlite"
    first = photos.search_photos(root, "暖色图案", encoder, cache, cancel=Event(), progress=lambda _: None)
    second = photos.search_photos(root, "暖色图案", encoder, cache, cancel=Event(), progress=lambda _: None)
    assert (first.generated, first.evaluated, first.pending) == (1, 1, 1)
    assert (second.generated, second.evaluated, second.pending) == (1, 2, 0)


def test_warm_search_skips_directory_walk_and_recovers_corrupt_vectors(tmp_path, monkeypatch):
    import sqlite3

    root = tmp_path / "photos"
    root.mkdir()
    files = [root / f"{i}.png" for i in range(5)]
    for path in files:
        Image.new("RGB", (10, 10), "red").save(path)
    cache = tmp_path / "cache.sqlite"
    encoder = ColorEncoder()
    monkeypatch.setattr(photos, "_CACHE_BATCH", 2)

    def search(**options):
        return photos.search_photos(root, "暖色图案", encoder, cache, cancel=Event(),
                                    progress=lambda _: None, **options)

    assert search().generated == 5

    def forbidden(*_, **__):
        raise AssertionError("热查询不应遍历目录")

    with monkeypatch.context() as patch:
        patch.setattr(photos, "_walk", forbidden)
        assert search(build=False).evaluated == 5
        with sqlite3.connect(cache) as db:
            db.execute("UPDATE photo_vectors SET vector=? WHERE path=?",
                       (photos._VECTOR.pack(float("nan"), *([0.0] * 767)), str(files[0])))
            db.execute("UPDATE photo_vectors SET signature='stale' WHERE path=?", (str(files[1]),))
        damaged = search(build=False)
        assert (damaged.evaluated, damaged.pending) == (3, 2)
        fixed = search(refresh=False)
        assert (fixed.generated, fixed.evaluated) == (2, 5)
        assert [Path(row["path"]) for row in fixed.rows] == files
        assert search(build=False).evaluated == 5


def test_photo_index_continues_through_final_inventory_block(tmp_path, monkeypatch):
    monkeypatch.setattr(photos, "_CACHE_BATCH", 2)
    monkeypatch.setattr(photos, "MAX_NEW", 3)
    root = tmp_path / "photos"
    root.mkdir()
    for i in range(5):
        Image.new("RGB", (12, 12), "red" if i == 4 else "blue").save(root / f"{i}.png")
    cache = tmp_path / "cache.sqlite"
    encoder = ColorEncoder()
    first = photos.search_photos(root, "暖色图案", encoder, cache, cancel=Event(), progress=lambda _: None)
    assert (first.discovered, first.generated, first.evaluated, first.pending) == (5, 3, 3, 2)
    resumed = photos.search_photos(root, "暖色图案", encoder, cache, cancel=Event(),
                                   progress=lambda _: None, refresh=False)
    assert (resumed.discovered, resumed.generated, resumed.evaluated, resumed.pending) == (5, 2, 5, 0)
    assert Path(resumed.rows[0]["path"]).name == "4.png"


def test_photo_cache_revalidates_same_size_photo_with_original_mtime(tmp_path):
    import os

    root = tmp_path / "photos"
    root.mkdir()
    target = root / "a.bmp"
    cache = tmp_path / "cache.sqlite"
    Image.new("RGB", (12, 12), "red").save(target)
    previous = target.stat()
    encoder = ColorEncoder()

    def search():
        return photos.search_photos(root, "暖色图案", encoder, cache, cancel=Event(), progress=lambda _: None)

    assert "1.000" in search().rows[0]["category"]
    Image.new("RGB", (12, 12), "blue").save(target)
    os.utime(target, ns=(previous.st_atime_ns, previous.st_mtime_ns))
    assert target.stat().st_size == previous.st_size
    assert target.stat().st_mtime_ns == previous.st_mtime_ns
    changed = search()
    assert changed.generated == 1 and "0.000" in changed.rows[0]["category"]


def test_partial_album_fold_rename_delete_and_exclusion(tmp_path):
    root = tmp_path / "photos"
    hidden = root / "hidden"
    hidden.mkdir(parents=True)
    original, duplicate = root / "a.png", hidden / "b.png"
    Image.new("RGB", (12, 12), "red").save(original)
    duplicate.write_bytes(original.read_bytes())
    cache = tmp_path / "cache.sqlite"
    encoder = ColorEncoder()

    def search(**options):
        return photos.search_photos(root, "暖色图案", encoder, cache, cancel=Event(),
                                    progress=lambda _: None, fold=True, **options)

    first = search()
    assert len(first.rows) == 1 and set(first.rows[0]["locations"]) == {str(original), str(duplicate)}
    assert encoder.image_calls == 1
    renamed = root / "renamed.png"
    original.rename(renamed)
    changed = search(refresh=False, changes=(str(original), str(renamed)), exclude=(hidden,))
    assert changed.rows[0]["locations"] == [str(renamed)] and encoder.image_calls == 1
    renamed.unlink()
    assert search(refresh=False, changes=(str(renamed),), exclude=(hidden,)).discovered == 0


def test_catalog_ranks_record_20001(tmp_path, monkeypatch):
    from contextlib import closing

    root = tmp_path / "photos"
    root.mkdir()
    key = photos._path_key(root)
    cache = tmp_path / "cache.sqlite"
    low = photos._VECTOR.pack(*([0.0] * 768))
    high = photos._VECTOR.pack(1.0, *([0.0] * 767))
    paths = [str(root / f"{n:05d}.png") for n in range(20001)]
    with closing(photos.connect_vectors(cache)) as db, db:
        db.execute("INSERT INTO photo_roots VALUES (?,?,1)", (key, photos.photo_identity(root.stat())))
        db.executemany("INSERT INTO photo_inventory(root,path,stamp,size,mtime,seen) VALUES (?,?,?,1,0,'')",
                       ((key, path, "verified") for path in paths))
        db.executemany("INSERT INTO photo_vectors VALUES (?,?,?,?)",
                       ((photos._CACHE_VERSION, path, "verified", high if path == paths[-1] else low)
                        for path in paths))
    monkeypatch.setattr(photos, "photo_stamp", lambda _: "verified")
    report = photos.search_photos(root, "暖色图案", ColorEncoder(), cache, build=False,
                                  cancel=Event(), progress=lambda _: None)
    assert report.discovered == report.indexed == 20001
    assert len(report.rows) == 100 and report.rows[0]["path"] == paths[-1]


def test_qt_photo_search_and_index_are_separate_actions(tmp_path, monkeypatch):
    from time import monotonic, sleep

    from PySide6.QtWidgets import QApplication
    from wise.app import Window

    class LocalEncoder(ColorEncoder):
        def close(self):
            pass

    qt = QApplication.instance() or QApplication([])
    window = Window(tmp_path / "state")
    album = tmp_path / "album"
    album.mkdir()
    photo = album / "photo.png"
    Image.new("RGB", (20, 20), "red").save(photo)
    window.photo_encoder = LocalEncoder()
    window.photo_poll.stop()
    monkeypatch.setattr(window.background, "pause_for_search", lambda _: False)

    def wait():
        deadline = monotonic() + 5
        while window.jobs and monotonic() < deadline:
            qt.processEvents()
            sleep(.005)
        assert not window.jobs

    try:
        window.photo_root.setText(str(album))
        window.photo_query.setText("暖色图案")
        window.photo_search_button.click()
        wait()
        assert not window.photo_results.model.rows
        window.photo_build_button.click()
        wait()
        qt.processEvents()
        wait()
        assert "已建库 1 张" in window.photo_coverage.text()
        assert window.photo_results.model.rows[0]["path"] == str(photo)
        window.photo_cancel_button.click()
        assert not window.photo_continue
    finally:
        window.close()
        qt.processEvents()
