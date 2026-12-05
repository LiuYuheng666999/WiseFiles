import importlib.util
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch


@unittest.skipUnless(importlib.util.find_spec("PySide6") and importlib.util.find_spec("PIL"),
                     "PySide6 and Pillow are required")
class PhotoGalleryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication(["wise-photo-tests"])

    def setUp(self):
        from wise.photo_gallery import PhotoGallery
        self.workdir = tempfile.TemporaryDirectory()
        self.root = Path(self.workdir.name).resolve()
        self.gallery = PhotoGallery()
        self.gallery.resize(530, 350)
        self.gallery.show()

    def tearDown(self):
        self.gallery.stop()
        self.wait(lambda: not self.gallery._pending)
        self.gallery.close()
        self.workdir.cleanup()

    def wait(self, predicate):
        for _ in range(220):
            self.app.processEvents()
            if predicate():
                return
            # Release the GIL so simultaneous QRunnable callbacks can settle.
            time.sleep(0.015)
        self.fail("Timed out waiting for thumbnail or Qt event")

    def fixture(self, name, color=(252, 3, 7)):
        from PIL import Image
        path = self.root / name
        with Image.new("RGB", (900, 400), color) as image:
            image.save(path)
        return self.row(path)

    def row(self, path):
        st = path.stat()
        return {"path": str(path), "size": st.st_size, "mtime": st.st_mtime, "stamp": str(st.st_mtime_ns)}

    def shown(self, row):
        normalized = self.gallery._row(row)
        image, known = self.gallery._cached(normalized.key)
        return image, known

    def test_real_thumbnail_selection_and_unchanged_source(self):
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest
        fixture = self.fixture("红花.png")
        source = Path(fixture["path"])
        before = source.read_bytes()
        selected, opened = [], []
        self.gallery.selection.connect(selected.append)
        self.gallery.reveal.connect(opened.append)
        self.gallery.set_rows([fixture])
        self.wait(lambda: self.shown(fixture)[1])
        image, _ = self.shown(fixture)
        self.assertIsNotNone(image)
        self.assertEqual(image.width(), 224)
        self.assertLess(image.height(), 224)
        self.assertEqual(image.pixelColor(0, 0).red(), 252)
        point = self.gallery.view.visualRect(self.gallery.model.index_for(0)).center()
        QTest.mouseClick(self.gallery.view.viewport(), Qt.MouseButton.LeftButton, pos=point)
        self.assertEqual(self.gallery.paths_selected(), [fixture["path"]])
        self.assertEqual(selected[-1], [fixture["path"]])
        QTest.keyClick(self.gallery.view, Qt.Key.Key_Return)
        self.assertEqual(opened, [fixture["path"]])
        self.assertEqual(source.read_bytes(), before)

    def test_virtual_window_never_decodes_all_rows(self):
        from PySide6.QtGui import QImage
        from wise import photo_gallery
        calls = []
        lock = threading.Lock()

        def decode(row):
            with lock:
                calls.append(row.path)
            return QImage(14, 10, QImage.Format.Format_RGBA8888)
        rows = [
            {"path": str(self.root / f"image-{i:05}.png"), "size": 10, "mtime": 100_000_000}
            for i in range(20_000)
        ]
        with patch.object(photo_gallery, "_read_thumbnail", decode):
            self.gallery.set_rows(rows)
            self.wait(lambda: bool(calls) and all(
                self.shown(rows[i])[1] for i in self.gallery._visible_items()))
            initial = set(calls)
            self.assertTrue(initial)
            self.assertLessEqual(len(initial), photo_gallery._MAX_WINDOW)
            self.assertNotIn(rows[-1]["path"], initial)
            self.gallery.view.verticalScrollBar().setValue(
                self.gallery.view.verticalScrollBar().maximum())
            self.wait(lambda: rows[-1]["path"] in calls and self.shown(rows[-1])[1])
            self.assertLessEqual(len(calls), 2*photo_gallery._MAX_WINDOW)
            self.assertLessEqual(self.gallery._cache_bytes, photo_gallery._CACHE_BYTES)
            self.assertLessEqual(len(self.gallery._cache), photo_gallery._CACHE_ENTRIES)

    def test_reset_discards_stale_thumbnail_and_bad_input_gets_placeholder(self):
        from PySide6.QtGui import QImage
        from wise import photo_gallery
        from PySide6.QtTest import QTest
        first, release = threading.Event(), threading.Event()
        original = photo_gallery._read_thumbnail
        old = self.fixture("旧.jpg")
        damaged_path = self.root / "损坏.png"
        damaged_path.write_bytes(b"not an image")
        current = self.row(damaged_path)

        def decode(row):
            if row.path == old["path"]:
                first.set()
                release.wait(2)
                return QImage(10, 10, QImage.Format.Format_RGBA8888)
            return original(row)

        with patch.object(photo_gallery, "_read_thumbnail", decode):
            self.gallery.set_rows([old])
            self.wait(first.is_set)
            self.gallery.set_rows([current])
            self.wait(lambda: self.shown(current)[1])
            self.assertEqual(self.shown(current), (None, True))
            release.set()
            self.wait(lambda: not self.gallery._pending)
            QTest.qWait(40)
            self.assertEqual(self.shown(old), (None, False))
            self.assertEqual(self.gallery.model.rows[0].path, current["path"])

    def test_thumbnail_cache_keys_include_version(self):
        red = self.fixture("重复路径.png", (240, 0, 0))
        self.gallery.set_rows([red])
        self.wait(lambda: self.shown(red)[1])
        self.assertEqual(self.shown(red)[0].pixelColor(0, 0).red(), 240)
        green = self.fixture("重复路径.png", (0, 240, 0))
        self.assertNotEqual(self.gallery._row(red).key, self.gallery._row(green).key)
        self.gallery.set_rows([green])
        self.wait(lambda: self.shown(green)[1])
        self.assertEqual(self.shown(green)[0].pixelColor(0, 0).green(), 240)


if __name__ == "__main__":
    unittest.main()
