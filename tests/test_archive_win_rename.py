import ctypes as c
from contextlib import contextmanager
import os
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch

from wise import archive_win_probe as probe, archive_win_rename as ren
from wise.archive_win_probe import NativeEvidence, inspect


class RenameUnitTests(unittest.TestCase):
    def test_unicode_request_with_no_replace(self):
        req = ren._rename_buffer(12, "备份🎞.mp4")
        fields = ren._RenameInfo.from_buffer(req)
        data = "备份🎞.mp4".encode("utf-16-le")
        self.assertEqual((fields.flags, fields.parent, fields.length), (0, 12, len(data)))
        start = ren._RenameInfo.name.offset
        self.assertEqual(req.raw[start:start+len(data)+2], data+b"\0\0")

    def test_rejects_path_stream_reserved_or_dangerous_names(self):
        for name in ("", "D:foo", "..", "../x", r"\x", "x:y", "NUL.mp4",
                     "clip. ", "clip.", "\0", "🎞"*128):
            with self.subTest(name=name), self.assertRaises(ValueError):
                ren._validate_basename(name)

    def test_native_call_happens_only_on_verified_open_handle(self):
        a = NativeEvidence("vol", "target", "parent", 32, 0, b"acl")
        other = NativeEvidence("vol", "imposter", "parent", 32, 0, b"acl")
        for evidence, links, allowed in ((a,1,True), (other,1,False), (a,2,False)):
            with self.subTest(evidence=evidence, links=links):
                active, calls = [], []
                @contextmanager
                def held(path, *, managed_link, rename_access):
                    self.assertTrue(rename_access)
                    active.append(1)
                    try:
                        yield evidence, 15, 32
                    finally:
                        active.clear()
                def info(h, kind, data, length):
                    struct.pack_into("<IBB", data, 16, links, 0, 0)
                    self.assertEqual((h,kind,length), (15,1,24))
                    return 1
                def invoke(h, kind, data, length):
                    self.assertEqual((active,h,kind), ([1],15,3))
                    fields = ren._RenameInfo.from_buffer(data)
                    calls.append((fields.flags, fields.parent, length))
                    return 1
                with patch.object(ren,"_locked_leaf",held), patch.object(
                    probe,"_api",return_value=(c,None,None,None,info,None,None,None)
                ), patch.object(ren,"_rename_api",return_value=invoke), patch.object(
                    ren,"_identity",return_value=("vol","clips","parent",16,0)
                ):
                    if allowed:
                        ren.rename_verified_sibling(r"C:\clips\old.mp4","new.mp4",a)
                        self.assertEqual(calls[0][:2], (0,None))
                    else:
                        with self.assertRaises(ValueError):
                            ren.rename_verified_sibling(r"C:\clips\old.mp4","new.mp4",a)
                        self.assertEqual(calls, [])
                self.assertEqual(active, [])


@unittest.skipUnless(os.name == "nt", "requires Windows NTFS")
class NativeRenameTests(unittest.TestCase):
    def test_destination_occupied_then_move_and_restore_by_identity(self):
        with tempfile.TemporaryDirectory(prefix="wise-rename-synthetic-") as tmp:
            old, dest = (Path(tmp)/name for name in ("原件🎞.mp4", "备份.mp4"))
            old.write_bytes(b"original")
            dest.write_bytes(b"unrelated")
            expected = inspect(old)
            with self.assertRaises(OSError):
                ren.rename_verified_sibling(old, dest.name, expected)
            self.assertEqual((old.read_bytes(),dest.read_bytes()),(b"original",b"unrelated"))
            dest.unlink()
            ren.rename_verified_sibling(old, dest.name, expected)
            self.assertFalse(old.exists())
            self.assertEqual(inspect(dest), expected)
            ren.rename_verified_sibling(dest, old.name, expected)
            self.assertEqual(old.read_bytes(), b"original")
            self.assertFalse(dest.exists())

    def test_same_name_replaced_with_identical_bytes_is_refused(self):
        with tempfile.TemporaryDirectory(prefix="wise-rename-synthetic-") as tmp:
            home = Path(tmp)
            old = home/"source.mp4"
            old.write_bytes(b"same")
            expected = inspect(old)
            old.rename(home/"moved.mp4")
            old.write_bytes(b"same")
            with self.assertRaises(ValueError):
                ren.rename_verified_sibling(old,"backup.mp4",expected)
            self.assertFalse((home/"backup.mp4").exists())
