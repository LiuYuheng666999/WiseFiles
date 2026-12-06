import hashlib
from io import BytesIO
import struct
import unittest

from wise.archive_win_content import _default_stream, _matches_read


class ContentTests(unittest.TestCase):
    def test_requires_only_the_unnamed_stream_with_exact_size(self):
        name = "::$DATA".encode("utf-16-le")
        good = struct.pack("<IIqq",0,len(name),22,4096) + name
        _default_stream(good,22)
        for blob in (good[:4], good[:-1], b"\x28"+good[1:], good[:-2]+b"ZZ"):
            with self.subTest(blob=blob), self.assertRaises(ValueError):
                _default_stream(blob,22)
        with self.assertRaises(ValueError):
            _default_stream(good,19)

    def test_rejects_same_length_changed_content_short_and_extra(self):
        digest = hashlib.sha256(b"abc").hexdigest()
        _matches_read(BytesIO(b"abc").read,3,digest)
        for contents in (b"abd", b"ab", b"abcx"):
            with self.subTest(contents=contents), self.assertRaises(ValueError):
                _matches_read(BytesIO(contents).read,3,digest)

    def test_checks_cancellation_between_chunks(self):
        raw = b"a"*(1024*1024 + 1)
        called = []
        def cancel():
            called.append(True)
            if len(called) > 1:
                raise InterruptedError
        with self.assertRaises(InterruptedError):
            _matches_read(BytesIO(raw).read,len(raw),hashlib.sha256(raw).hexdigest(),cancel)
