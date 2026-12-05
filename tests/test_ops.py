import errno
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import wise.ops as module
from wise.ops import Cancelled, OperationError, Operations


class OperationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.src = self.root / "src"
        self.dest = self.root / "dest"
        self.src.mkdir()
        self.dest.mkdir()
        self.ops = Operations(self.root / "日志.jsonl")

    def file(self, name, b=b"hello", folder=None):
        file = (folder or self.src) / name
        file.write_bytes(b)
        return file

    def test_copy_chinese_verified(self):
        source = self.file("中文 [测试] ％.txt", "世界".encode())
        seen = []
        result = self.ops.copy([source], self.dest, verify=True, progress=seen.append)
        self.assertEqual(result, [self.dest / source.name])
        self.assertEqual(result[0].read_bytes(), source.read_bytes())
        self.assertEqual(seen[-1]["status"], "done")
        self.assertEqual(seen[-1]["completed"], 1)
        self.assertEqual(self.ops.recent()[0]["action"], "copy")
        self.assertEqual(Operations(self.root / "日志.jsonl").recent()[0]["source"], str(source))

    def test_no_overwrite_and_partial_batch(self):
        first = self.file("first.txt")
        second = self.file("second.txt")
        reserved = self.file("second.txt", b"existing", self.dest)
        with self.assertRaises(OperationError) as ctx:
            self.ops.copy([first, second], self.dest)
        self.assertEqual(ctx.exception.completed, [self.dest / first.name])
        self.assertEqual(reserved.read_bytes(), b"existing")
        self.assertTrue(first.exists() and second.exists())

    def test_race_never_overwrites(self):
        source = self.file("race.txt")
        target = self.dest / source.name
        exclusive_rename = module._atomic_rename

        def collision(src, dst):
            if dst == target:
                dst.write_bytes(b"competitor")
            return exclusive_rename(src, dst)

        with patch("wise.ops._atomic_rename", side_effect=collision):
            with self.assertRaises(OperationError):
                self.ops.copy([source], self.dest)
        self.assertEqual(target.read_bytes(), b"competitor")
        self.assertEqual(list(self.dest.iterdir()), [target])
        self.assertTrue(source.exists())

    def test_directory_copy_preserves_contents(self):
        empty = self.src / "empty"
        empty.mkdir()
        nested = self.src / "nested"
        nested.mkdir()
        self.file("汉字.bin", b"x" * (3 * 1024 * 1024), nested)
        result = self.ops.copy([self.src], self.dest, verify=True)
        self.assertEqual(result, [self.dest / "src"])
        self.assertTrue((result[0] / "empty").is_dir())
        self.assertEqual((result[0] / "nested" / "汉字.bin").read_bytes(), b"x" * (3 * 1024 * 1024))

    def test_no_recursive_copy(self):
        nested = self.src / "nested"
        nested.mkdir()
        with self.assertRaises(OperationError):
            self.ops.copy([self.src], nested)
        self.assertEqual(list(nested.iterdir()), [])

    def test_cancel_does_not_publish_staged_file(self):
        event = threading.Event()
        source = self.file("large", b"x" * (5 * 1024 * 1024))
        def abort_when_bytes_seen(data):
            if data.get("bytes_done", 0):
                event.set()
        with self.assertRaises(Cancelled):
            self.ops.copy([source], self.dest, cancel=event, progress=abort_when_bytes_seen)
        self.assertEqual(list(self.dest.iterdir()), [])
        self.assertTrue(source.exists())

    def test_move_and_undo(self):
        source = self.file("move.txt")
        [dest] = self.ops.move([source], self.dest)
        self.assertFalse(source.exists())
        self.assertEqual(dest.read_bytes(), b"hello")
        self.assertEqual(self.ops.undo(), [source])
        self.assertEqual(source.read_bytes(), b"hello")

    def test_move_undo_refuses_if_destination_changed(self):
        source = self.file("move.txt")
        [dest] = self.ops.move([source], self.dest)
        dest.write_bytes(b"new and longer")
        with self.assertRaises(OperationError):
            self.ops.undo()
        self.assertFalse(source.exists())
        self.assertEqual(dest.read_bytes(), b"new and longer")

    def test_cross_volume_failure_preserves_both(self):
        source = self.file("cross.txt")
        rename = module._atomic_rename
        def force_cross(src, dst):
            if src == source:
                raise OSError(errno.EXDEV, "other volume")
            return rename(src, dst)
        with patch("wise.ops._atomic_rename", side_effect=force_cross), patch(
            "wise.ops._native_trash", side_effect=OSError("missing bin")
        ):
            with self.assertRaises(OperationError) as ctx:
                self.ops.move(source, self.dest)
        copy = self.dest / source.name
        self.assertEqual(ctx.exception.partial, [copy])
        self.assertEqual(source.read_bytes(), copy.read_bytes())
        self.assertEqual(self.ops.recent()[0]["status"], "partial")

    def test_working_cross_volume_move_uses_recycle(self):
        source = self.file("cross.txt")
        rename = module._atomic_rename
        simulated_bin = self.root / "recovered"
        def force_cross(src, dst):
            if src == source:
                raise OSError(errno.EXDEV, "other volume")
            return rename(src, dst)
        with patch("wise.ops._atomic_rename", side_effect=force_cross), patch(
            "wise.ops._native_trash", side_effect=lambda paths: rename(paths[0], simulated_bin)
        ) as recycle:
            [dest] = self.ops.move(source, self.dest)
        recycle.assert_called_once_with([source])
        self.assertEqual(dest.read_bytes(), b"hello")
        self.assertEqual(simulated_bin.read_bytes(), b"hello")
        self.assertFalse(source.exists())

    def test_batch_cycle_and_undo(self):
        left = self.file("left.txt", b"left")
        right = self.file("right.txt", b"right")
        plan = [(left, right), (right, left)]
        with self.assertRaises(PermissionError):
            self.ops.batch_rename(plan)
        self.ops.batch_rename(plan, confirmed=True)
        self.assertEqual(left.read_bytes(), b"right")
        self.assertEqual(right.read_bytes(), b"left")
        self.ops.undo()
        self.assertEqual(left.read_bytes(), b"left")
        self.assertEqual(right.read_bytes(), b"right")

    def test_batch_failure_rolls_back(self):
        a = self.file("A.txt", b"first")
        b = self.file("B.txt", b"second")
        c = self.src / "C.txt"
        d = self.src / "D.txt"
        rename = module._atomic_rename
        def fail_last(src, dst):
            if dst == d:
                raise PermissionError("injected write failure")
            return rename(src, dst)
        with patch("wise.ops._atomic_rename", side_effect=fail_last):
            with self.assertRaises(OperationError):
                self.ops.batch_rename([(a, c), (b, d)], confirmed=True)
        self.assertEqual(a.read_bytes(), b"first")
        self.assertEqual(b.read_bytes(), b"second")
        self.assertEqual(set(self.src.iterdir()), {a, b})

    def test_preview_read_only(self):
        file = self.file("old 资料.txt")
        result = self.ops.preview_rename([file], prefix="前缀-", suffix="-后缀", number=True,
                                         find="old", replace="new", extension="md")
        self.assertEqual(result, [(file, self.src / "前缀-new 资料-后缀_001.md")])
        self.assertTrue(file.exists())
        self.assertFalse(result[0][1].exists())

    def test_stale_preview_must_be_regenerated(self):
        source = self.file("before.txt")
        plan = self.ops.preview_rename([source], prefix="after-")
        source.write_bytes(b"new contents")
        with self.assertRaises(OperationError):
            self.ops.batch_rename(plan, confirmed=True)
        self.assertEqual(source.read_bytes(), b"new contents")
        self.assertFalse(plan[0][1].exists())

    def test_create_rejects_device_and_existing_file(self):
        with self.assertRaises(ValueError):
            self.ops.create_file(self.src / "NUL.txt")
        file = self.file("existing")
        with self.assertRaises(FileExistsError):
            self.ops.create_file(file)
        self.assertEqual(file.read_bytes(), b"hello")

    def test_recycle_requires_explicit_permission_and_no_fallback(self):
        file = self.file("existing")
        with patch("wise.ops._native_trash", side_effect=OSError("bin unavailable")) as recycle:
            with self.assertRaises(PermissionError):
                self.ops.trash([file])
            recycle.assert_not_called()
            with self.assertRaises(OperationError):
                self.ops.trash([file], confirmed=True)
        self.assertEqual(file.read_bytes(), b"hello")

    def test_undo_recycle_requires_confirmation(self):
        created = self.ops.create_file(self.src / "new.txt")
        with patch("wise.ops._native_trash", side_effect=lambda paths: paths[0].unlink()) as recycle:
            with self.assertRaises(PermissionError):
                self.ops.undo()
            recycle.assert_not_called()
            self.ops.undo(confirmed=True)
            recycle.assert_called_once_with([created])
        self.assertFalse(created.exists())

    def test_link_targets_are_not_followed(self):
        source = self.file("source.txt")
        link = self.src / "link.txt"
        try:
            link.symlink_to(source)
        except OSError:
            self.skipTest("symlink privileges unavailable")
        with self.assertRaises(OperationError):
            self.ops.copy([link], self.dest)
        with self.assertRaises(OperationError):
            self.ops.copy([self.src], self.dest)
        self.assertEqual(list(self.dest.iterdir()), [])
        self.assertEqual(source.read_bytes(), b"hello")

    def test_change_during_transfer_does_not_publish(self):
        source = self.file("editable.txt")
        copy = module._copy_file
        def edited_during_copy(old, new, info, cancel, tick, verify):
            copy(old, new, info, cancel, tick, verify)
            old.write_bytes(b"new contents during copy")
        with patch("wise.ops._copy_file", side_effect=edited_during_copy):
            with self.assertRaises(OperationError):
                self.ops.copy([source], self.dest)
        self.assertFalse((self.dest / source.name).exists())
        self.assertEqual(source.read_bytes(), b"new contents during copy")


if __name__ == "__main__":
    unittest.main()
