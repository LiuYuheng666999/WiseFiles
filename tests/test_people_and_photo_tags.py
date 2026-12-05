from io import BytesIO
from pathlib import Path
from threading import Event

from PIL import Image

from wise import background, people, photos


def picture(path, color):
    Image.new("RGB", (96, 96), color).save(path)


def vector(i, n=128):
    return [1.0 if j == i else 0.0 for j in range(n)]


class TestFaces:
    __test__ = False

    def __init__(self):
        self.images = 0

    def detect(self, items, cancel):
        self.images += len(items)
        result = []
        for item in items:
            with Image.open(BytesIO(item)) as image:
                red, _, blue = image.getpixel((0, 0))
            result.append([{"box": [.1, .15, .6, .65],
                            "vector": vector(0 if red > blue else 1)}])
        return result


def test_people_incremental_edits_scope_and_purge(tmp_path):
    root = tmp_path / "album"
    root.mkdir()
    for name, color in (("a", "red"), ("b", "red"), ("c", "blue")):
        picture(root / (name + ".png"), color)
    cache, catalog, data = (tmp_path / x for x in ("cache.db", "catalog.db", "people.db"))
    event, model = Event(), TestFaces()

    background.run_classification(catalog, cache, [root], [], {}, None, cancel=event)
    assert people.overview(data, catalog, [root], [])[0] == []
    assert people.scan_batch(data, catalog, [root], [], model, event).done == 3
    groups, _, _ = people.overview(data, catalog, [root], [])
    assert sorted(count for _, _, count in groups) == [1, 2]

    double, one = groups[0][0], groups[1][0]
    people.rename(data, double, "小李")
    assert people.overview(data, catalog, [root], [])[0][0][:2] == (double, "小李")
    _, faces, _ = people.overview(data, catalog, [root], [], double)
    assert {Path(record[1]).name for record in faces} == {"a.png", "b.png"}
    moved = people.move_or_split(data, double, [faces[0][0]])
    assert moved not in (double, one)
    assert people.scan_batch(data, catalog, [root], [], model, event).done == 0
    assert model.images == 3

    picture(root / "d.png", "red")
    background.run_classification(catalog, cache, [root], [], {}, None, cancel=event)
    people.scan_batch(data, catalog, [root], [], model, event)
    names = dict((key, n) for key, _, n in people.overview(data, catalog, [root], [])[0])
    assert names[double] == names[moved] == 1
    people.merge(data, moved, double)
    assert dict((key, n) for key, _, n in people.overview(data, catalog, [root], [])[0])[double] == 2
    assert people.overview(data, catalog, [root], [root])[0] == []
    before = (root / "a.png").read_bytes()
    people.purge(data)
    assert not data.exists() and not data.with_name(data.name + "-journal").exists()
    assert (root / "a.png").read_bytes() == before


def test_people_cancel_preserves_preexisting_data_and_does_not_open_out_of_scope(tmp_path, monkeypatch):
    root = tmp_path / "album"
    excluded = root / "blocked"
    excluded.mkdir(parents=True)
    picture(root / "new.png", "blue")
    picture(excluded / "excluded.png", "red")
    cache, catalog, data = (tmp_path / x for x in ("cache.db", "catalog.db", "people.db"))
    event = Event()
    background.run_classification(catalog, cache, [root], [], {}, None, cancel=event)
    touched = []
    read = photos._photo_bytes

    def watched(path, stamp):
        touched.append(path)
        return read(path, stamp)

    monkeypatch.setattr(photos, "_photo_bytes", watched)

    class CancelDuringInference:
        def detect(self, items, cancel):
            cancel.set()
            return [[]] * len(items)

    assert people.scan_batch(data, catalog, [root], [excluded], CancelDuringInference(), event).done == 0
    assert touched == [root / "new.png"]
    event.clear()
    assert people.scan_batch(data, catalog, [root], [excluded], TestFaces(), event).done == 1
    assert people.scan_batch(data, catalog, [], [], TestFaces(), event).done == 0
    assert not people.overview(data, catalog, [root], [])[0]


def test_tags_backfill_reuses_embedding_and_overrides_follow_unchanged_file(tmp_path):
    from wise import photos as photo_module
    from contextlib import closing
    root = tmp_path / "album"
    root.mkdir()
    path = root / "trip.png"
    picture(path, "red")
    catalog, cache = (tmp_path / name for name in ("catalog.db", "cache.db"))

    class TagsModel:
        def __init__(self):
            self.images_count = 0

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def query(self, prompt):
            named = dict((p, idx) for idx, (_, p) in enumerate(background.SCENES))
            named.update({dict(background.TAG_PROMPTS)["户外"]: 0,
                          dict(background.TAG_PROMPTS)["雪山"]: 0})
            return vector(named.get(prompt, 7), 768)

        def images(self, images):
            self.images_count += len(images)
            return [vector(0, 768)] * len(images)

    model, cancel = TagsModel(), Event()
    bg = lambda: background.run_classification(catalog, cache, [root], [], {}, model, cancel=cancel)
    assert bg().photos == 1 and model.images_count == 1
    with closing(background._connect(catalog)) as db, db:
        db.execute("DELETE FROM photo_auto_tags")  # upgraded catalog without any new labels
    assert bg().photos == 1 and model.images_count == 1
    groups, rows = background.tag_overview(catalog, [root], tag="户外")
    assert {label for label, _ in groups} == {"自然风景", "户外", "雪山"}
    assert len(rows) == 1 and "雪山" in rows[0]["category"]
    assert background.edit_photo_tags(catalog, [root], rows, ["与同学", "冬日"]) == (1, 0)
    assert bg().photos == 0 and model.images_count == 1
    assert background.photo_tags(catalog, [root], str(path), rows[0]["stamp"]) == ["与同学", "冬日"]
    assert background.tag_overview(catalog, [root], tag="户外")[1] == []
    assert background.edit_photo_tags(catalog, [root], rows, None) == (1, 0)
    assert background.tag_overview(catalog, [root], tag="雪山")[1]
    assert background.edit_photo_tags(catalog, [root], rows, ["仅旧图"]) == (1, 0)
    Image.new("RGB", (100, 100), "blue").save(path)
    assert bg().photos == 1 and model.images_count == 2
    assert "仅旧图" not in background.photo_tags(catalog, [root], str(path),
                                             photo_module._signature(path.stat()))
