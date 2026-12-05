from datetime import datetime, timedelta
import os
from pathlib import Path
import subprocess
import sys
from threading import Event, Timer
from time import monotonic

import pytest

from wise import disk, ops, photos
from wise.assistant import interpret


@pytest.mark.parametrize(("phrase", "days"), [("十二天", 12), ("二十一天", 21), ("两周", 14)])
def test_compound_dates_and_result_limit(tmp_path, phrase, days):
    now = datetime(2026, 12, 5, 12)
    intent = interpret(f"找最近{phrase}的 PDF", current=tmp_path, now=now)
    assert intent.filters == {"ext": "pdf", "modified_after": (now - timedelta(days=days)).timestamp()}
    intent = interpret("找最近三个月最大的 10 个 PDF", current=tmp_path, now=now)
    assert intent.filters == {"ext": "pdf", "kind": "file", "sort": "size", "descending": True,
                              "limit": 10, "modified_after": now.replace(month=9).timestamp()}
    assert intent.label == "PDF · 最近 3 个月 · 按大小降序 · 前 10 个"
    intent = interpret("最近 30 天最大的 10 张照片", current=tmp_path, now=now)
    assert intent.filters == {"kind": "图片", "sort": "size", "descending": True, "limit": 10,
                              "modified_after": (now - timedelta(days=30)).timestamp()}


def _duplicate_fixture(tmp_path):
    keep_root, copies = tmp_path / "相册", tmp_path / "聊天照片"
    keep_root.mkdir()
    copies.mkdir()
    keeper = keep_root / "keeper.jpg"
    paths = [copies / f"copy-{index}.jpg" for index in range(2)]
    for path in [keeper, *paths]:
        path.write_bytes(b"duplicate photo")
    report = disk.find_duplicates(tmp_path, preferred=keep_root)
    return keeper, paths, report.groups


def test_joint_readonly_deduplicates_overlapping_roots_and_hard_links(tmp_path):
    keeper, paths, _ = _duplicate_fixture(tmp_path)
    paths[1].unlink()
    os.link(paths[0], paths[0].with_name("alias.jpg"))
    report = disk.find_duplicates(None, roots=(keeper.parent, paths[0].parent, tmp_path))
    group, = report.groups
    assert report.joint and group.duplicate_count == 2
    assert keeper.is_file() and paths[0].is_file()


@pytest.mark.parametrize("condition", ["edit", "keeper", "cancel"])
def test_recycle_checks_each_file_and_keeps_partial_counts(tmp_path, monkeypatch, condition):
    from wise.state import State

    keeper, paths, groups = _duplicate_fixture(tmp_path)
    plan = disk.plan_duplicate_recycle(groups, paths := list(map(str, paths)))
    cancel = Event()

    def trash(selected):
        Path(selected[0]).unlink()
        if condition == "edit":
            p = Path(paths[1])
            previous = p.stat()
            p.write_bytes(b"changed!! photo")
            os.utime(p, ns=(previous.st_atime_ns, previous.st_mtime_ns))
        elif condition == "keeper":
            keeper.unlink()
        else:
            cancel.set()

    monkeypatch.setattr(ops, "_native_trash", trash)
    operation = ops.Operations(State(tmp_path / "state").directory / "operations.jsonl")
    with pytest.raises(ops.OperationError) as failure:
        operation.trash(paths, confirmed=True, verify_entry=disk.duplicate_recycle_verifier(plan, cancel))
    assert list(map(str, failure.value.completed)) == paths[:1]
    assert Path(paths[1]).is_file()


@pytest.mark.skipif(os.name != "nt", reason="NTFS streams")
def test_ads_are_readonly_matches_and_never_recycled(tmp_path, monkeypatch):
    keeper, paths, groups = _duplicate_fixture(tmp_path)
    p = paths[0]
    try:
        Path(str(p) + ":note").write_bytes(b"copy-only information")
        Path(str(keeper) + ":note").write_bytes(b"a different note")
    except OSError:
        pytest.skip("Fixture volume does not support named streams")
    assert disk._extra_streams(p) == (":note:$DATA",)
    assert len(disk.find_duplicates(tmp_path).groups) == 1
    plan = disk.plan_duplicate_recycle(groups, [str(p)])
    verify = disk.duplicate_recycle_verifier(plan, Event())
    with pytest.raises(ValueError, match="备用数据流"):
        verify(p, p.stat())
    assert Path(str(p) + ":note").read_bytes() == b"copy-only information"


def _model_fixture(tmp_path, monkeypatch, script):
    weights = tmp_path / "model"
    weights.mkdir()
    (weights / "model.safetensors").touch()
    monkeypatch.setattr(photos, "_local_runtime", lambda: (tmp_path, Path(sys.executable)))
    launch = subprocess.Popen

    def worker(_, **options):
        return launch([sys.executable, "-u", "-c", script], **options)

    monkeypatch.setattr(photos.subprocess, "Popen", worker)


@pytest.mark.parametrize(("script", "large_write"), [
    ("import time; time.sleep(60)", False),
    ("""import sys, time
print('{"ready":true}', flush=True)
sys.stdin.readline()
print('{"vectors":', end='', flush=True)
time.sleep(60)
""", False),
    ("""import time
print('{"ready":true}', flush=True)
time.sleep(60)
""", True),
])
def test_cancel_model_ipc_releases_worker(tmp_path, monkeypatch, script, large_write):
    _model_fixture(tmp_path, monkeypatch, script)
    encoder = photos.GemmaEncoder(keep_alive=True)
    cancel = Event()
    timer = Timer(.4, cancel.set)
    start = monotonic()
    timer.start()
    try:
        with pytest.raises(disk.ScanCancelled):
            with photos.encoder_session(encoder, cancel):
                if large_write:
                    encoder.images([b"a" * 2_000_000])
                else:
                    encoder.query("fixture")
    finally:
        timer.cancel()
    assert monotonic() - start < 3 and encoder.process is None


def test_batch_timeout_can_restart_and_slow_valid_reply_succeeds(tmp_path, monkeypatch):
    _model_fixture(tmp_path, monkeypatch, """import sys, time, json
print('{"ready":true}', flush=True)
for line in sys.stdin:
    if 'hang' in line:
        time.sleep(60)
    time.sleep(.15)
    print(json.dumps({"vectors": [[0.0] * 768]}), flush=True)
""")
    encoder = photos.GemmaEncoder(keep_alive=True)
    monkeypatch.setattr(encoder, "request_timeout", .4)
    with pytest.raises(RuntimeError, match="超时"):
        with photos.encoder_session(encoder, Event()):
            encoder.query("hang")
    with photos.encoder_session(encoder, Event()):
        assert len(encoder.query("normal")) == 768
    encoder.close()
