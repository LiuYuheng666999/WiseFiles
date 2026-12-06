from dataclasses import replace
import json
import sqlite3
import subprocess
import sys

import pytest
from wise.archive_journal import Intent, Journal, Source, rollback_choice


@pytest.fixture
def sample():
    return Intent("a"*32, "b"*64, 88, "00000000-0000-0000-0000-000000000003", r"vault\sealed",
                  "c"*32, (
        Source("00000000-0000-0000-0000-000000000001", r"用户\视频.mp4", "1"*32, "2"*32, "3"*32),
        Source("00000000-0000-0000-0000-000000000002", r"文档\视频.mp4", "4"*32, "5"*32, "6"*32),
    ))


def test_intent_survives_reopening_and_no_phase_skipping(tmp_path, sample):
    p = tmp_path / "txn.sqlite"
    Journal(p).begin(sample)
    after = Journal(p)
    assert after.unfinished() == (sample.transaction,)
    assert after.get(sample.transaction) == (sample, "prepared")
    with pytest.raises(sqlite3.IntegrityError):
        after.begin(sample)
    with pytest.raises(ValueError, match="不能跳步"):
        after.mark(sample.transaction, current="prepared", following="committed")
    after.mark(sample.transaction, current="prepared", following="verified")
    with pytest.raises(ValueError, match="状态已变"):
        after.mark(sample.transaction, current="prepared", following="rolled_back")
    after.mark(sample.transaction, current="verified", following="rolled_back")
    assert after.unfinished() == ()
    assert after.get(sample.transaction)[1] == "rolled_back"


def test_child_exit_during_state_update_never_loses_intent(tmp_path, sample):
    p = tmp_path / "txn.sqlite"
    Journal(p).begin(sample)
    child = subprocess.run([sys.executable,"-c", """
import os, sqlite3, sys
c = sqlite3.connect(sys.argv[1])
c.execute("BEGIN IMMEDIATE")
c.execute("UPDATE intent SET phase='verified'")
os._exit(23)
""", str(p)], check=False)
    assert child.returncode == 23
    assert Journal(p).get(sample.transaction) == (sample, "prepared")


@pytest.mark.parametrize("relative", [r"..\file.mp4", r"D:\file.mp4", r"dir\file.mp4:x", r"dir\COM1.txt", "dir\\a.mp4."])
def test_invalid_paths_fail_closed(tmp_path, sample, relative):
    bad = replace(sample, sources=(replace(sample.sources[0], relative=relative), sample.sources[1]))
    with pytest.raises(ValueError, match="相对路径"):
        Journal(tmp_path / "txn.sqlite").begin(bad)


def test_corrupted_record_is_not_replaced_or_used(tmp_path, sample):
    p = tmp_path / "txn.sqlite"
    j = Journal(p)
    j.begin(sample)
    old = '{"sources":null}'
    with sqlite3.connect(p) as conn:
        conn.execute("UPDATE intent SET data=?", (old,))
    with pytest.raises(ValueError, match="记录损坏"):
        j.mark(sample.transaction, current="prepared", following="rolled_back")
    with sqlite3.connect(p) as conn:
        assert conn.execute("SELECT data FROM intent").fetchone() == (old,)


@pytest.mark.parametrize("volume,parent,original,backup,outcome", [
    (False,True,"managed_link",True,"wait_for_original_disk_or_folder"),
    (True,False,"missing",True,"wait_for_original_disk_or_folder"),
    (True,True,"foreign",True,"keep_both_conflict"),
    (True,True,"managed_link",False,"keep_records_no_verified_backup"),
    (True,True,"intact",False,"already_independent"),
    (True,True,"managed_link",True,"restore_over_managed_link"),
    (True,True,"missing",True,"restore_without_overwrite"),
])
def test_interrupted_restore_decision(volume,parent,original,backup,outcome):
    assert rollback_choice("prepared", source_volume_matches=volume, parent_matches=parent,
                           original=original, backup_verified=backup) == outcome
    assert rollback_choice("committed", source_volume_matches=volume, parent_matches=parent,
                           original=original, backup_verified=backup) == "not_pending"
