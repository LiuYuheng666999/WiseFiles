import os
from pathlib import Path
from threading import Event
import time
import unittest
from tempfile import TemporaryDirectory
from unittest.mock import patch

from wise import disk

from wise.disk import (
    ScanCancelled, analyze, category_for, find_duplicates, load_history, record_sample, tile_layout, verified_recycle_paths,
)


class DiskTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "扫描"
        self.root.mkdir()

    def new(self, path, data=b""):
        path = self.root / path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def test_sizes_classification_age_and_tiles(self):
        big = self.new("目录/长文件.txt", b"123456")
        old = self.new("直接.tmp", b"fed")
        (self.root / "empty").mkdir()
        (self.root / "empty2").mkdir()
        t = time.time() - 20 * 86400
        os.utime(old, (t, t))
        r = analyze(self.root, old_days=10, limit=1)
        self.assertEqual(r.file_count, 2)
        self.assertEqual(r.directory_count, 3)
        self.assertEqual((r.logical_bytes, r.unique_bytes), (9, 9))
        self.assertEqual(r.categories, {"文档": (1, 6), "临时文件": (1, 3)})
        self.assertEqual(r.largest[0].path, str(big))
        self.assertEqual(r.folders[0].path, str(big.parent))
        self.assertEqual((r.empty_count, len(r.empty)), (2, 1))
        self.assertEqual((r.old_count, r.temporary_count), (1, 1))
        self.assertEqual(category_for("~$office.docx"), "临时文件")
        self.assertEqual(sum(tile.size for tile in r.treemap), 9)
        self.assertEqual(len(r.treemap), 2)
        self.assertAlmostEqual(sum(w * h for _, _, _, w, h in tile_layout(r.treemap, 180, 50)), 9000)
        self.assertEqual(tile_layout(r.treemap, 0, 1), [])

    def test_duplicates_name_size_hash_and_preferred(self):
        preferred = self.new("优先/副本.txt", b"same")
        other = self.new("else/copy.md", b"same")
        a = self.new("a/report.txt", b"diff")
        b = self.new("b/REPORT.TXT", b"xxxx")
        self.new("uncandidate.txt", b"alone")
        hashes = find_duplicates(self.root, preferred=preferred.parent)
        self.assertEqual((hashes.group_count, hashes.candidates), (1, 4))
        g = hashes.groups[0]
        self.assertEqual(g.keep, str(preferred))
        self.assertEqual(set(f.path for f in g.files), {str(preferred), str(other)})
        self.assertEqual(g.apparent_extra_bytes, 4)
        names = find_duplicates(self.root, mode="name")
        self.assertEqual(names.group_count, 1)
        self.assertEqual(set(f.path for f in names.groups[0].files), {str(a), str(b)})
        self.assertEqual(names.groups[0].apparent_extra_bytes, 0)
        self.assertTrue(all(path.is_file() for path in (preferred, other, a, b)))

    def test_hardlink_alias_does_not_count_as_duplicate(self):
        src = self.new("file.txt", b"same")
        try:
            os.link(src, self.root / "linked.txt")
        except (OSError, NotImplementedError) as exc:
            self.skipTest(str(exc))
        self.assertEqual(find_duplicates(self.root).group_count, 0)
        r = analyze(self.root)
        self.assertEqual((r.logical_bytes, r.unique_bytes), (8, 4))
        real = self.new("different.txt", b"same")
        group, = find_duplicates(self.root).groups
        self.assertEqual(group.duplicate_count, 2)
        self.assertIn(str(real), {f.path for f in group.files})

    def test_large_candidates_use_samples_but_match_full_content(self):
        data = b"a" * disk._SAMPLE_MIN_SIZE
        first = self.new("原件.bin", data)
        second = self.new("副本.bin", data)
        same_prefix = self.new("仅前缀相同.bin", data[:-1] + b"b")
        different_prefix = self.new("前缀不同.bin", b"b" + data[1:])
        with patch.object(disk, "_sha256", wraps=disk._sha256) as hash_file:
            report = find_duplicates(self.root)
        self.assertEqual(report.candidates, 4)
        group, = report.groups
        self.assertEqual({file.path for file in group.files}, {str(first), str(second)})
        sampled = {args[0] for args, kwargs in hash_file.call_args_list if kwargs.get("prefix")}
        fully_hashed = {args[0] for args, kwargs in hash_file.call_args_list if not kwargs.get("prefix")}
        self.assertEqual(sampled, set(map(str, (first, second, same_prefix, different_prefix))))
        self.assertEqual(fully_hashed, set(map(str, (first, second, same_prefix))))

    def test_symbolic_link_is_not_followed_or_mistaken_for_empty(self):
        directory = self.root / "looks-empty"
        directory.mkdir()
        try:
            (directory / "loop").symlink_to(self.root, target_is_directory=True)
            alias = self.root / "root_alias"
            alias.symlink_to(directory, target_is_directory=True)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(str(exc))
        r = analyze(self.root)
        self.assertEqual((r.empty_count, r.file_count, r.skipped_count), (0, 0, 2))
        with self.assertRaises(ValueError):
            analyze(alias)

    def test_cancel_and_history_limit(self):
        self.new("file.txt", b"data")
        stop = Event()
        stop.set()
        with self.assertRaises(ScanCancelled):
            analyze(self.root, cancel=stop)
        with self.assertRaises(ScanCancelled):
            find_duplicates(self.root, cancel=stop)
        r = analyze(self.root)
        path = self.root.parent / "state" / "history.db"
        self.assertEqual(load_history(path, self.root), [])
        for timestamp in (3600, 3601, 7200, 10800):
            record_sample(path, r, timestamp=timestamp, limit=2)
        self.assertEqual([row[:2] for row in load_history(path, self.root)], [(7200, 4), (10800, 4)])

    def test_reverification_never_selects_keeper_and_rejects_modified_files(self):
        keep = self.new("保留/a.txt", b"same")
        candidate = self.new("副本.txt", b"same")
        groups = find_duplicates(self.root, preferred=keep.parent).groups
        self.assertEqual(verified_recycle_paths(groups, [str(candidate)]), [str(candidate)])
        with self.assertRaises(ValueError):
            verified_recycle_paths(groups, [str(candidate), str(keep)])
        keep.write_bytes(b"diff")
        with self.assertRaises(ValueError):
            verified_recycle_paths(groups, [str(candidate)])
        self.assertTrue(keep.exists() and candidate.exists())

    def test_display_limits_keep_total_group_counts(self):
        for index in range(3):
            for group in range(2):
                self.new(f"{index}/{group}.txt", bytes([group]) * 10)
        result = find_duplicates(self.root, max_group_files=2, limit=1)
        self.assertEqual(result.group_count, 2)
        self.assertEqual(len(result.groups), 1)
        self.assertEqual(result.groups[0].duplicate_count, 3)
        self.assertEqual(len(result.groups[0].files), 2)


class PanelSmokeTests(unittest.TestCase):
    def test_panel_scan_and_confirmable_request(self):
        try:
            from PySide6.QtCore import Qt
            from PySide6.QtTest import QTest
            from PySide6.QtWidgets import QApplication
        except ImportError as exc:
            self.skipTest(str(exc))
        from wise.disk_ui import DiskPanel
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        app = QApplication.instance() or QApplication([])

        def wait_for_result(panel):
            deadline = time.monotonic() + 10
            while panel.worker is not None and time.monotonic() < deadline:
                app.processEvents()
                time.sleep(.003)
            self.assertIsNone(panel.worker, panel.status.text())

        with TemporaryDirectory() as temp:
            root = Path(temp) / "数据"
            root.mkdir()
            for name in ("保留.txt", "可回收.txt"):
                (root / name).write_bytes(b"test")
            panel = DiskPanel(history_path=Path(temp) / "state.db")
            panel.set_root(root)
            panel.resize(1100, 720)
            panel.show()
            self.addCleanup(panel.close)
            QTest.mouseClick(panel.start, Qt.MouseButton.LeftButton)
            wait_for_result(panel)
            self.assertEqual(panel.report.file_count, 2)
            self.assertFalse(panel.grab().isNull())
            QTest.mouseClick(panel.hash, Qt.MouseButton.LeftButton)
            wait_for_result(panel)
            self.assertEqual(panel.duplicate_report.group_count, 1)
            requests = []
            panel.recycle_requested.connect(requests.append)
            keeper = panel.duplicate_report.groups[0].keep
            for row in range(panel.dup.rowCount()):
                if panel.dup.item(row, 0).text() != keeper:
                    panel.dup.selectRow(row)
                    break
            self.assertFalse(panel.recycle.isEnabled())
            self.assertIn("原路径会消失", panel.recycle.text())
            panel._request_recycle()
            self.assertFalse(requests)
            panel.remove_consent.setChecked(True)
            self.assertTrue(panel.recycle.isEnabled())
            QTest.mouseClick(panel.recycle, Qt.MouseButton.LeftButton)
            wait_for_result(panel)
            self.assertEqual(len(requests), 1)
            self.assertEqual(len(requests[0]), 1)
            self.assertNotIn(keeper, requests[0])
            self.assertFalse(panel.remove_consent.isChecked())
            self.assertEqual(len(list(root.iterdir())), 2)


if __name__ == "__main__":
    unittest.main()
def test_joint_scan_merges_alias_roots_and_parent_child_overlap(tmp_path):
    import os
    from wise.disk import find_duplicates

    child = tmp_path / "Subdirectory"
    child.mkdir()
    original = child / "a.bin"
    original.write_bytes(b"physical identity")
    roots = [child, tmp_path]
    if os.name == "nt" and child.with_name("subdirectory").exists():
        roots.insert(0, child.with_name("subdirectory"))
    assert find_duplicates(None, roots=roots).group_count == 0
    alias = tmp_path / "alias.bin"
    os.link(original, alias)
    copy = tmp_path / "independent.bin"
    copy.write_bytes(original.read_bytes())
    [group] = find_duplicates(None, roots=roots).groups
    assert group.duplicate_count == 2
    assert group.apparent_extra_bytes == len(original.read_bytes())
    assert copy.name in {os.path.basename(item.path) for item in group.files}

