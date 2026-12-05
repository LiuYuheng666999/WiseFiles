"""Filesystem integration tests: writes are restricted to disposable trees."""
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from wise.index import Index


class IndexTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.root = self.base / "文件"
        self.root.mkdir()
        self.index = Index(self.base / "index.sqlite3")

    def file(self, rel, data=b"x"):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def paths(self, query="", **kw):
        return [x["path"] for x in self.index.search(query, **kw)]

    def test_filters_chinese_literal_sort_and_paging(self):
        a = self.file("一组/开题报告 甲[1]% 完稿.PDF", b"xxx")
        b = self.file("二组/开题报告 甲[1]%.txt", b"xxxxx")
        c = self.file("二组/开题报告 未完成.pdf")
        os.utime(a, (1300000000, 1300000000))
        self.index.scan(self.root)
        self.assertEqual(self.paths("开题报告 完稿", ext=".PDF"), [str(a)])
        self.assertEqual(self.paths('"甲[1]%"', sort="size", descending=True, limit=1), [str(b)])
        self.assertEqual(self.paths('甲[1]%', sort="size", descending=True, limit=1, offset=1), [str(a)])
        self.assertEqual(self.paths("开题", kind="文档", min_size=3, modified_before=1400000000), [str(a)])
        self.assertEqual(self.paths("开题", ext=["pdf","txt"], max_size=2), [str(c)])
        self.assertEqual(self.paths("开题", directory=b.parent, min_size=5), [str(b)])
        self.assertEqual(self.index.search("一组", kind="folder")[0]["category"], "folder")
        self.assertEqual(self.paths("开题", created_before=0), [])

    def test_incremental_rename_delete_subtree_create(self):
        a = self.file("旧名字/旧文件名.txt")
        self.index.scan(self.root)
        new_dir = self.root / "新名字"
        a.parent.rename(new_dir)
        self.file("新名字/另一文件.md")
        result = self.index.apply_changes(self.root, [a.parent, new_dir, new_dir / a.name])
        self.assertEqual(result["deleted"], 2)
        self.assertEqual(self.paths("旧文件名"), [str(new_dir / a.name)])
        self.assertEqual(self.paths("旧名字"), [])
        (new_dir / a.name).unlink()
        self.index.apply_changes(self.root, [new_dir / a.name])
        self.assertEqual(self.paths("旧文件名"), [])

    def test_snapshot_cancel_and_unavailable_root_keep_rows(self):
        a = self.file("留存文档.txt")
        self.index.scan(self.root)
        a.unlink()
        self.file("新文档.txt")
        cancel = threading.Event()
        cancel.set()
        self.assertTrue(self.index.scan(self.root, cancel=cancel)["cancelled"])
        self.assertTrue(self.index.apply_changes(self.root, [a], cancel=cancel)["cancelled"])
        self.assertEqual(self.paths(), [str(a)])
        self.root.rename(self.base / "不可访问")
        with self.assertRaises(FileNotFoundError):
            self.index.scan(self.root)
        self.assertEqual(self.paths(), [str(a)])

    def test_missing_metadata_keeps_stale_only_for_failed_subtree(self):
        known = self.file("受保护/留存.txt")
        missing = self.file("应移除.txt")
        self.index.scan(self.root)
        missing.unlink()
        real_scandir = os.scandir

        def scandir(path):
            if os.fspath(path) == str(known.parent):
                raise PermissionError("mock inaccessible")
            return real_scandir(path)

        with patch("wise.index.os.scandir", scandir):
            result = self.index.scan(self.root)
        self.assertEqual(result["error_count"], 1)
        self.assertEqual(self.paths(ext="txt"), [str(known)])

    def test_exclusions_scope_watch_policy_and_remove(self):
        self.file("ignore/out.txt")
        inside = self.file("ignore-other/ok.txt")
        self.file("$RECYCLE.BIN/not-indexed.txt")
        self.index.scan(self.root, exclude=["ignore"])
        self.index.apply_changes(self.root, [self.file("ignore/later.txt")])
        self.assertEqual(self.paths(ext="txt"), [str(inside)])
        self.assertEqual(self.index.rebuild()[0]["error_count"], 0)
        self.assertEqual(self.paths(ext="txt"), [str(inside)])
        self.assertTrue(self.index.remove_root(self.root))
        self.assertEqual(self.index.stats()["entries"], 0)
        self.assertEqual(self.paths("ignore"), [])

    def test_reparse_points_or_symlinks_not_followed(self):
        external = self.base / "outside"
        external.mkdir()
        (external / "secret.txt").touch()
        try:
            (self.root / "junction").symlink_to(external, target_is_directory=True)
        except OSError:
            self.skipTest("symlink creation is not permitted")
        self.index.scan(self.root)
        self.index.apply_changes(self.root, [self.root / "junction" / "secret.txt"])
        self.assertEqual(self.paths(), [])

    def test_no_fts_literal_fallback(self):
        a = self.file("英文ABCDE 中文.txt")
        self.index.scan(self.root)
        self.index.fts_available = False
        self.assertEqual(self.paths("aBcDe 中文"), [str(a)])

    def test_overlapping_roots_fail_without_replacing_prior_index(self):
        a = self.file("sub/a.txt")
        self.index.scan(self.root)
        with self.assertRaises(ValueError):
            self.index.scan(a.parent)
        self.assertEqual(self.paths(ext="txt"), [str(a)])

    def test_pause_resume_and_search_during_scan(self):
        original = self.file("上个版本.txt")
        self.index.scan(self.root)
        original.unlink()
        new = self.file("新的文件.txt")
        results = []
        self.index.pause()
        worker = threading.Thread(target=lambda: results.append(self.index.scan(self.root)), daemon=True)
        worker.start()
        try:
            self.assertEqual(self.paths(), [str(original)])
            self.assertTrue(worker.is_alive())
        finally:
            self.index.resume()
            worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(len(results), 1)
        self.assertEqual(self.paths(), [str(new)])

    def test_watcher_initial_and_subsequent_changes(self):
        first = self.file("初始文件.txt")
        callback = threading.Event()
        watcher = self.index.watch(self.root, on_update=lambda _: callback.set(),
                                   poll_interval=1, debounce=0.05)
        try:
            self.assertTrue(callback.wait(6), watcher.mode)
            self.assertEqual(self.paths(), [str(first)])
            callback.clear()
            next_path = self.file("变化文件.txt")
            deadline = time.monotonic() + 6
            while time.monotonic() < deadline and not self.paths("变化文件"):
                callback.wait(0.3)
                callback.clear()
            self.assertEqual(self.paths("变化文件"), [str(next_path)], watcher.mode)
        finally:
            watcher.stop(timeout=5)
        self.assertFalse(watcher.thread.is_alive())

    def test_unicode_and_quote_queries_do_not_expand_wildcards(self):
        a = self.file('手册100%_done.txt')
        self.file('手册1000Adone.txt')
        self.index.scan(self.root)
        self.assertEqual(self.paths("100%_"), [str(a)])
        self.assertEqual(self.paths("' OR 1=1 --"), [])

    def test_database_reopen_and_rebuild_fts(self):
        a = self.file("重建中文词条.txt")
        self.index.scan(self.root)
        db = sqlite3.connect(self.index.db_path)
        try:
            with db:
                db.execute("DROP TRIGGER IF EXISTS names_i")
        finally:
            db.close()
        self.index = Index(self.index.db_path)
        self.assertEqual(self.paths("中文词条"), [str(a)])


if __name__ == "__main__":
    unittest.main()
