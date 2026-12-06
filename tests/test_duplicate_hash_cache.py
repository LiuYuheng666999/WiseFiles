import os
from pathlib import Path
import time

import pytest

from wise import disk


def test_second_scan_reuses_samples_and_full_hash_without_content_reads(tmp_path, monkeypatch):
    root = tmp_path / "files"
    root.mkdir()
    data = b"x" * (disk._SAMPLE_MIN_SIZE + 512)
    for name in ("甲.jpg", "乙.jpg"):
        (root / name).write_bytes(data)
    database = tmp_path / "hashes.sqlite3"
    first = disk.find_duplicates(root, photos_only=True, hash_cache=database)
    assert first.group_count == 1 and first.hash_read == 4 and first.hash_reused == 0

    def no_read(*args):
        pytest.fail("unchanged candidates should not be read again")

    monkeypatch.setattr(disk, "_read_digest", no_read)
    again = disk.find_duplicates(root, volume_only=True, hash_cache=database)
    assert again.groups == first.groups and again.hash_reused == 4 and again.hash_read == 0


def test_same_size_preserved_mtime_native_change_marker_invalidates(tmp_path):
    root = tmp_path / "files"
    root.mkdir()
    one, two = root / "first", root / "second"
    for path in (one, two):
        path.write_bytes(b"same")
    cache = tmp_path / "hashes.sqlite3"
    initial = disk.find_duplicates(root, hash_cache=cache)
    assert initial.group_count == 1 and initial.hash_read == 2
    last = two.stat()
    # Let the filesystem clock advance before restoring the original mtime.
    time.sleep(.05)
    two.write_bytes(b"diff")
    os.utime(two, ns=(last.st_atime_ns, last.st_mtime_ns))
    again = disk.find_duplicates(root, hash_cache=cache)
    assert again.group_count == 0 and again.hash_read == 1 and again.hash_reused == 1


def test_identity_and_uncertain_marker_cannot_reuse_stale_entries(tmp_path, monkeypatch):
    root = tmp_path / "files"
    root.mkdir()
    one, two = root / "first", root / "second"
    for path in (one, two):
        path.write_bytes(b"same")
    cache = tmp_path / "hashes.sqlite3"
    real = disk.change_marker
    a = disk.find_duplicates(root, hash_cache=cache)
    assert a.group_count == 1
    monkeypatch.setattr(disk, "change_marker", lambda fd, st: ("another-volume", real(fd,st)[1]))
    again = disk.find_duplicates(root, hash_cache=cache)
    assert again.hash_read == 2 and again.hash_reused == 0
    monkeypatch.setattr(disk, "change_marker", lambda *args: None)
    again = disk.find_duplicates(root, hash_cache=cache)
    assert again.hash_read == 2 and again.hash_reused == 0


def test_corrupt_cache_falls_back_and_recycle_verifies_original_bytes(tmp_path, monkeypatch):
    root = tmp_path / "files"
    root.mkdir()
    for name in ("first", "second"):
        (root / name).write_bytes(b"same")
    cache = tmp_path / "unreadable.sqlite3"
    cache.write_bytes(b"not a database")
    report = disk.find_duplicates(root, hash_cache=cache)
    assert report.group_count == 1 and report.hash_reused == 0
    group = report.groups[0]
    candidate = next(f for f in group.files if f.path != group.keep)
    count = []
    real = disk._read_digest

    def read(*args, **kwargs):
        count.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(disk, "_read_digest", read)
    assert disk.verified_recycle_paths(report.groups, [candidate.path]) == [candidate.path]
    assert len(count) == 2
    Path(candidate.path).write_bytes(b"diff")
    with pytest.raises(ValueError, match="内容已变更"):
        disk.verified_recycle_paths(report.groups, [candidate.path])
    assert Path(candidate.path).exists()


def test_fresh_hash_rejects_same_size_edit_with_original_mtime(tmp_path, monkeypatch):
    path = tmp_path / "during-scan.bin"
    path.write_bytes(b"A" * 128)
    before = path.stat()
    expected = (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
    with path.open("rb") as handle:
        if disk.change_marker(handle.fileno(), before) is None:
            pytest.skip("filesystem does not provide a stable change marker")
    real = disk._read_digest

    def edited_while_hashing(stream, prefix, cancel, **kwargs):
        old_digest = real(stream, prefix, cancel, **kwargs)
        # Make the edit observable through the filesystem change timestamp.
        time.sleep(.05)
        path.write_bytes(b"B" * 128)
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        return old_digest

    monkeypatch.setattr(disk, "_read_digest", edited_while_hashing)
    with pytest.raises(OSError, match="文件已变更"):
        disk._sha256(path, expected, None)
    assert path.read_bytes() == b"B" * 128
