import hashlib
import sqlite3
from threading import Event

import pytest

from wise import block_archive as archive
from wise.disk import ScanCancelled
from wise.verify_vault import main, verify_version


@pytest.fixture
def backup(tmp_path):
    empty = tmp_path / "empty.txt"
    empty.touch()
    file = tmp_path / "sample.bin"
    file.write_bytes(b"a" * 1300000)
    vault = tmp_path / "backup.wisevault"
    version = archive.import_version(vault, [file, empty], "sample")
    return vault, version


def test_reports_clean_version_without_writing(backup, capsys):
    vault, version = backup
    before = hashlib.sha256(vault.read_bytes()).digest()
    siblings = sorted(p.name for p in vault.parent.iterdir())
    result = verify_version(vault, version.id)
    assert result.files == 2 and result.blocks >= 2 and result.logical_bytes == 1300000
    assert main([str(vault), version.id]) == 0
    assert "验证通过" in capsys.readouterr().out
    assert hashlib.sha256(vault.read_bytes()).digest() == before
    assert sorted(p.name for p in vault.parent.iterdir()) == siblings


@pytest.mark.parametrize("mutation,error", [
    ("UPDATE blocks SET payload=zeroblob(1048577)", "备份块无法验证"),
    ("DELETE FROM blocks", "备份块无法验证"),
    ("UPDATE blocks SET payload='not a blob'", "备份块无法验证"),
    ("DELETE FROM file_blocks WHERE ordinal=0", "备份块顺序错误"),
    ("UPDATE files SET digest=zeroblob(32)", "整文件校验失败"),
])
def test_reports_damage_without_repairing_or_restoring(backup, mutation, error):
    vault, version = backup
    with sqlite3.connect(vault) as db:
        db.execute(mutation)
    before = hashlib.sha256(vault.read_bytes()).digest()
    with pytest.raises(ValueError, match=error):
        verify_version(vault, version.id)
    assert hashlib.sha256(vault.read_bytes()).digest() == before


def test_cancel_and_no_such_version(backup):
    vault, version = backup
    stop = Event()
    with pytest.raises(ScanCancelled):
        verify_version(vault, version.id, cancel=stop, progress=lambda _: stop.set())
    with pytest.raises(ValueError, match="找不到"):
        verify_version(vault, "0"*32)
