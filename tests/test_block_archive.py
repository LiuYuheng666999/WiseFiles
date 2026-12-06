import hashlib
from pathlib import Path
import random
import sqlite3
from threading import Event

import pytest

from wise import block_archive as archive
from wise.disk import ScanCancelled


def test_versions_share_blocks_after_insertion_and_restore_independently(tmp_path):
    library = tmp_path / "备份.wisevault"
    source = tmp_path / "源文件.bin"
    empty = tmp_path / "空文件.txt"
    original = random.Random(25).randbytes(3 * 1024 * 1024)
    modified = original[:20000] + b"A" * 1024 + original[20000:]
    empty.touch()
    source.write_bytes(original)
    first = archive.import_version(library, [source, empty], "第一版")
    source.write_bytes(modified)
    stamp = source.stat().st_mtime_ns
    second = archive.import_version(library, [source, empty], "第二版")
    stats = archive.usage(library)
    assert stats.logical_bytes == len(original) + len(modified)
    assert stats.unique_bytes < len(original) * 1.65
    assert stats.payload_bytes <= stats.unique_bytes
    assert {version.id for version in archive.versions(library)} == {first.id, second.id}

    for version, expected in ((first, original), (second, modified)):
        folder = archive.restore_version(library, version.id, tmp_path)
        output = folder / source.name
        assert output.read_bytes() == expected
        assert hashlib.sha256(output.read_bytes()).digest() == hashlib.sha256(expected).digest()
        assert (folder / empty.name).read_bytes() == b""
        if version == second:
            assert output.stat().st_mtime_ns == stamp
    archive.remove_version(library, first.id)
    assert archive.versions(library) == (second,)
    assert archive.usage(library).unique_bytes <= len(modified)
    assert (archive.restore_version(library, second.id, tmp_path) / source.name).read_bytes() == modified
    assert source.read_bytes() == modified


def test_cancel_rolls_back_manifest_and_corrupt_block_cannot_publish_restore(tmp_path):
    source = tmp_path / "共享.bin"
    source.write_bytes(b"shared repeat " * 10000)
    library = tmp_path / "library.wisevault"
    first = archive.import_version(library, [source], "stable")
    assert archive.usage(library).payload_bytes < archive.usage(library).unique_bytes
    token = Event()
    with pytest.raises(ScanCancelled):
        archive.import_version(library, [source], "cancel", cancel=token, progress=lambda _: token.set())
    assert archive.versions(library) == (first,)
    with sqlite3.connect(library) as db:
        db.execute("UPDATE blocks SET payload=?", (b"damaged",))
    destination = Path(tmp_path) / "restore"
    destination.mkdir()
    with pytest.raises(ValueError, match="块"):
        archive.restore_version(library, first.id, destination)
    assert list(destination.iterdir()) == []
    with pytest.raises(ValueError, match="块"):
        archive.import_version(library, [source], "reuse corrupt")
    assert archive.versions(library) == (first,)


@pytest.mark.parametrize("stored_type", ["blob", "text"])
def test_import_rejects_oversized_existing_block_without_loading_it(tmp_path, monkeypatch, stored_type):
    source = tmp_path / "original.bin"
    source.write_bytes(b"original contents")
    earlier = tmp_path / "another.bin"
    earlier.write_bytes(b"new untouched sample")
    library = tmp_path / "library.wisevault"
    first = archive.import_version(library, [source], "first")
    damaged_size = archive._MAX * 8
    with sqlite3.connect(library) as db:
        sql = ("UPDATE blocks SET payload=zeroblob(?)" if stored_type == "blob"
               else "UPDATE blocks SET payload=CAST(zeroblob(?) AS TEXT)")
        db.execute(sql, (damaged_size,))
    actual_decode = archive._decode
    observed = []

    def check_decode(digest, raw_size, codec, payload):
        observed.append(len(payload) if payload is not None else None)
        return actual_decode(digest, raw_size, codec, payload)

    monkeypatch.setattr(archive, "_decode", check_decode)
    with pytest.raises(ValueError, match="块记录损坏"):
        archive.import_version(library, [earlier, source], "second")
    assert observed[-1] is None, "oversized payload must not be returned to Python by SQLite"
    assert archive.versions(library) == (first,)
    with sqlite3.connect(library) as db:
        assert db.execute("SELECT length(CAST(payload AS BLOB)) FROM blocks").fetchall() == [(damaged_size,)]
    assert earlier.read_bytes() == b"new untouched sample"
    assert source.read_bytes() == b"original contents"
