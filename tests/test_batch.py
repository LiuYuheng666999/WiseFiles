import csv
import hashlib
import importlib.util
import os
import stat
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from wise import batch


class BatchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def fixture(self, filename, payload=b"payload"):
        f = self.root / filename
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(payload)
        return f

    def test_zip_round_trip_unicode_and_empty_directory(self):
        source = self.fixture("照片/示例 #1.txt", bytes(range(256))*64).parent
        (source / "空目录").mkdir()
        archive = batch.create_zip([source], self.root / "备份.zip")
        self.assertEqual(
            {x.name for x in batch.plan_zip(archive)},
            {"照片/", "照片/空目录/", "照片/示例 #1.txt"},
        )
        dest = batch.extract_zip(archive, self.root / "恢复")
        self.assertTrue((dest / "照片/空目录").is_dir())
        self.assertEqual((dest / "照片/示例 #1.txt").read_bytes(),
                         (source / "示例 #1.txt").read_bytes())

    def test_zip_refuses_overwrite_and_nested_output(self):
        origin = self.fixture("tree/original.txt")
        existing = self.fixture("existing.zip", b"keep")
        with self.assertRaises(FileExistsError):
            batch.create_zip([origin], existing)
        with self.assertRaises(ValueError):
            batch.create_zip([origin.parent], origin.parent / "nested.zip")
        self.assertEqual(existing.read_bytes(), b"keep")

    def test_extraction_refuses_windows_unsafe_names(self):
        for name in ("../../outside", "/absolute", "C:/owner.txt", "Q:stream",
                     "a\\..\\cover", "good/CON.txt", "good/COM¹", "NUL .docx",
                     "good/bad. ", "good//empty", "good/../target"):
            with self.subTest(name=name):
                archive = self.root / "invalid.zip"
                with zipfile.ZipFile(archive, "w") as zf:
                    zf.writestr(name, "data")
                with self.assertRaises(ValueError):
                    batch.extract_zip(archive, self.root / "not-created")
                self.assertFalse((self.root / "not-created").exists())

    def test_extraction_refuses_casefold_conflicts_and_file_parents(self):
        for names in (("ABC/a", "abc/b"), ("file", "file/child"), ("K.txt", "K.txt")):
            with self.subTest(names=names):
                archive = self.root / "invalid.zip"
                with zipfile.ZipFile(archive, "w") as zf:
                    for name in names:
                        zf.writestr(name, "data")
                with self.assertRaises(ValueError):
                    batch.plan_zip(archive)

    def test_extraction_refuses_link_and_limits(self):
        archive = self.root / "invalid.zip"
        with zipfile.ZipFile(archive, "w") as zf:
            info = zipfile.ZipInfo("sym")
            info.create_system = 3
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            zf.writestr(info, "../outside")
        with self.assertRaises(ValueError):
            batch.plan_zip(archive)
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr("large", "x" * 500)
        with patch.object(batch, "MAX_EXPANDED", 499):
            with self.assertRaises(ValueError):
                batch.plan_zip(archive)

    def test_extraction_crc_failure_has_no_destination(self):
        archive = self.root / "invalid.zip"
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_STORED) as zf:
            zf.writestr("a.txt", "unique marker for a CRC failure")
        data = archive.read_bytes().replace(b"unique marker", b"unique mark3r")
        archive.write_bytes(data)
        dest = self.root / "not-created"
        with self.assertRaises(zipfile.BadZipFile):
            batch.extract_zip(archive, dest)
        self.assertFalse(dest.exists())

    def test_extraction_leaves_existing_folder_untouched(self):
        source = self.fixture("source.txt")
        archive = batch.create_zip([source], self.root / "valid.zip")
        existing = self.fixture("existing/note.txt", b"keep")
        with self.assertRaises(FileExistsError):
            batch.extract_zip(archive, existing.parent)
        self.assertEqual(existing.read_bytes(), b"keep")
        self.assertFalse((existing.parent / source.name).exists())

    def test_large_compressible_file_from_own_app_can_be_read(self):
        source = self.fixture("zeros.bin", bytes(2 * 1024 * 1024))
        archive = batch.create_zip([source], self.root / "valid.zip")
        with zipfile.ZipFile(archive) as zf:
            self.assertEqual(zf.getinfo(source.name).compress_type, zipfile.ZIP_STORED)
        result = batch.extract_zip(archive, self.root / "out")
        self.assertEqual(batch.sha256_file(result / source.name), batch.sha256_file(source))

    def test_manifest_hash_metadata_and_csv_formula_neutralization(self):
        source = self.fixture("=计算.txt", "内容".encode())
        output = batch.write_manifest([source, self.root], self.root / "manifest.csv")
        with output.open(encoding="utf-8-sig", newline="") as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual(rows[0]["name"], "'=计算.txt")
        self.assertEqual(rows[0]["sha256"], hashlib.sha256(source.read_bytes()).hexdigest())
        self.assertEqual(rows[1]["sha256"], "")
        self.assertEqual(batch.file_metadata(source)["extension"], ".txt")

    def test_symbolic_link_is_not_read_or_zipped(self):
        source = self.fixture("source.txt")
        link = self.root / "link.txt"
        try:
            link.symlink_to(source)
        except OSError as exc:
            self.skipTest(f"symlink permission not granted: {exc}")
        with self.assertRaises(ValueError):
            batch.sha256_file(link)
        with self.assertRaises(ValueError):
            batch.create_zip([link], self.root / "unsafe.zip")

    @unittest.skipUnless(importlib.util.find_spec("PIL"), "Pillow not installed")
    def test_images_convert_preserving_source_and_refusing_overwrite(self):
        from PIL import Image
        photo = self.root / "透明.png"
        with Image.new("RGBA", (10, 10), (255, 0, 0, 0)) as image:
            image.save(photo)
        old = photo.read_bytes()
        [output] = batch.convert_images([photo], self.root, "JPEG")
        with Image.open(output) as image:
            self.assertEqual(image.size, (10, 10))
            self.assertEqual(image.getpixel((2, 2)), (255, 255, 255))
        with self.assertRaises(FileExistsError):
            batch.convert_images([photo], self.root, "JPEG")
        self.assertEqual(photo.read_bytes(), old)


@unittest.skipUnless(importlib.util.find_spec("PySide6"), "PySide6 not installed")
class PreviewWidgetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication(["wise-preview-tests"])

    def wait_until(self, predicate):
        from PySide6.QtTest import QTest
        for _ in range(60):
            if predicate():
                return
            QTest.qWait(50)
        self.fail("Preview did not reach expected state")

    def test_real_preview_widget_loads_safe_text_and_rasterizes_pdf(self):
        from PySide6.QtGui import QPainter, QPdfWriter
        from wise.preview import Preview
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            widget = Preview()
            source = root / "你好.md"
            source.write_text("# 预览\n<script>文字</script>\n![x](https://example.com/image.png)",
                              encoding="utf-8")
            widget.show()
            widget.set_path(source)
            self.wait_until(lambda: widget.stack.currentWidget() is widget.rich)
            self.assertIn("<script>文字</script>", widget.rich.toPlainText())
            self.assertNotIn("<img", widget.rich.toHtml())
            source = root / "两页.pdf"
            pdf = QPdfWriter(str(source))
            painter = QPainter(pdf)
            painter.drawText(300, 300, "page one")
            pdf.newPage()
            painter.drawText(300, 300, "page two")
            painter.end()
            del painter, pdf
            widget.set_path(source)
            self.wait_until(lambda: widget.stack.currentWidget() is widget.pdf_page)
            self.assertEqual(widget.pdf_info.text(), "1 / 2")
            widget.pdf_next.click()
            self.assertEqual(widget.pdf_info.text(), "2 / 2")
            source.rename(root / "两页-已改名.pdf")
            widget.set_path(None)
            self.assertIs(widget.stack.currentWidget(), widget.message)
            widget.close()


if __name__ == "__main__":
    unittest.main()
