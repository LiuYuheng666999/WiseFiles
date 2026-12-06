import hashlib
import os
from pathlib import Path
from threading import Event

import pytest

from wise import archive_plan as archive
from wise.disk import ScanCancelled


@pytest.fixture
def media(tmp_path, monkeypatch):
    paths = tuple(tmp_path / f"盘{x}" / "片.mp4" for x in "AB")
    for path in paths:
        path.parent.mkdir()
        path.write_bytes(b"test corpus")
    actual_snapshot = archive._duplicate_snapshot
    def snapshot(path, size):
        stamp, mark = actual_snapshot(path, size)
        return stamp, (Path(path).parent.name, mark[1])
    monkeypatch.setattr(archive, "_duplicate_snapshot", snapshot)
    return paths


def test_unchanged_and_actual_hash_not_just_name(media):
    plan = archive.prepare(media, read_permissions=lambda _: b"owner+dacl")
    assert plan.digest == hashlib.sha256(b"test corpus").hexdigest()
    assert plan.estimated_logical_savings == len(b"test corpus")
    media[1].write_bytes(b"test COUPUS")
    with pytest.raises(ValueError, match="哈希"):
        archive.prepare(media, read_permissions=lambda _: b"owner+dacl")
    assert media[0].read_bytes() == b"test corpus"
    assert media[1].read_bytes() == b"test COUPUS"


def test_refuses_permissions_and_named_streams(media, monkeypatch):
    with pytest.raises(ValueError, match="权限不同"):
        archive.prepare(media, read_permissions=lambda p: p.parent.name.encode())
    with pytest.raises(ValueError, match="无法完整验证"):
        archive.prepare(media, read_permissions=lambda _: b"")
    monkeypatch.setattr(archive, "_extra_streams", lambda p: () if p == str(media[0]) else (":x:$DATA",))
    with pytest.raises(ValueError, match="附加数据流"):
        archive.prepare(media, read_permissions=lambda _: b"same")


def test_refuses_nonmedia_hardlink_and_cancellation(media):
    token = Event()
    token.set()
    with pytest.raises(ScanCancelled):
        archive.prepare(media, read_permissions=lambda _: b"same", cancel=token)
    alias = media[0].parent / "alias.mp4"
    os.link(media[0], alias)
    with pytest.raises(ValueError, match="现有链接"):
        archive.prepare(media, read_permissions=lambda _: b"same")
    alias.unlink()
    script = media[0].with_suffix(".exe")
    media[0].rename(script)
    with pytest.raises(ValueError, match="静态影音"):
        archive.prepare((script, media[1]), read_permissions=lambda _: b"same")


def test_refuses_same_volume_and_repeated_path(media, monkeypatch):
    with pytest.raises(ValueError, match="不同文件"):
        archive.prepare((media[0],)*2, read_permissions=lambda _: b"same")
    snapshot = archive._duplicate_snapshot
    def same(path, size):
        stamp, mark = snapshot(path, size)
        return stamp, ("same", mark[1])
    monkeypatch.setattr(archive, "_duplicate_snapshot", same)
    with pytest.raises(ValueError, match="不同卷"):
        archive.prepare(media, read_permissions=lambda _: b"same")
