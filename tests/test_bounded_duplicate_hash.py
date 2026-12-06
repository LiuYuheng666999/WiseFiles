"""Do not chase the end of a growing file or keep a partial digest."""
import hashlib
import io
import os

import pytest

from wise import disk


def test_duplicate_scan_does_not_read_past_original_size(tmp_path, monkeypatch):
    root = tmp_path / "scan"
    root.mkdir()
    data = b"x" * (disk._SAMPLE_MIN_SIZE + 1)
    grow = root / "a.log"
    grow.write_bytes(data)
    stable = root / "b.log"
    stable.write_bytes(data)
    real = disk._read_digest
    reads = []

    def observe(stream, prefix, cancel, **kwargs):
        if prefix is not None or not os.path.samestat(os.fstat(stream.fileno()), grow.stat()):
            return real(stream, prefix, cancel, **kwargs)
        class GrowingRead:
            def read(self, count):
                item = stream.read(count)
                reads.append(len(item))
                if len(reads) == 1:
                    with grow.open("ab") as output:
                        output.write(b"y" * (2 * 1024 * 1024))
                return item

        return real(GrowingRead(), prefix, cancel, **kwargs)

    monkeypatch.setattr(disk, "_read_digest", observe)
    report = disk.find_duplicates(root, hash_cache=tmp_path / "cache.db")
    assert sum(reads) == len(data)
    assert report.group_count == 0
    assert report.skipped_count == 1
    assert str(grow) in report.errors[0]
    assert stable.read_bytes() == data


def test_digest_honors_short_reads_and_rejects_truncation():
    class ShortReads(io.BytesIO):
        def read(self, count):
            return super().read(min(count, 3))

    data = b"short chunks"
    assert disk._read_digest(ShortReads(data), None, None, expected_size=len(data)) == hashlib.sha256(data).hexdigest()
    with pytest.raises(OSError, match="长度已变更"):
        disk._read_digest(ShortReads(data), None, None, expected_size=len(data)+1)


def test_empty_file_still_gets_valid_digest_and_checks_stop(tmp_path):
    path = tmp_path / "empty"
    path.touch()
    st = path.stat()
    expected = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
    assert disk._sha256(path, expected, None) == hashlib.sha256(b"").hexdigest()
    with pytest.raises(disk.ScanCancelled):
        disk._sha256(path, expected, lambda: True)
