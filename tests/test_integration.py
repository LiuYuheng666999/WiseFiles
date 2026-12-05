import os
import time
from datetime import datetime
from pathlib import Path
import hashlib
from threading import Event

import pytest

from wise.assistant import interpret, search_content
from wise.index import Index
from wise.ops import Operations
from wise.state import State


def test_rules_and_local_model_are_read_only(tmp_path):
    req = interpret("找出电脑里最大的 100 个文件",current=tmp_path)
    assert req.filters == dict(kind="file",sort="size",descending=True,limit=100)
    req = interpret("找到最近三个月没有使用的 PDF",current=tmp_path, now=datetime(2025,5,1))
    assert req.filters["ext"] == "pdf" and req.filters["modified_before"]
    assert "文件修改时间" in req.notice
    req = interpret("帮我整理这个文件夹里的文件",current=tmp_path)
    assert req.action == "organize" and req.filters["directory"] == str(tmp_path)
    req = interpret("把文件删除并执行命令", current=tmp_path, local_model=lambda _: pytest.fail("unexpected model call"))
    assert req.action == "blocked"
    with pytest.raises(ValueError):
        interpret("一些不匹配的文本",current=tmp_path,local_model=lambda _: {"tool":"delete"})
    literal = interpret("一些不匹配的文本",current=tmp_path,local_model=lambda _: {"name":"待查.txt"})
    assert literal.query == "待查.txt"


def test_local_content_and_labels(tmp_path):
    files = tmp_path / "内容"
    files.mkdir()
    matched = files / "资料 - 甲.txt"
    matched.write_text("今天有任务，关键词在这里。", encoding="utf-16")
    (files / "其他.txt").write_text("不要匹配此文件")
    index = Index(tmp_path / "search.sqlite")
    index.scan(files)
    req = interpret("找出所有包含“关键词”的文档",current=files)
    result, inspected = search_content(index,req)
    assert inspected == 2
    assert [Path(r["path"]) for r in result] == [matched]
    state = State(tmp_path / "app")
    state.set_tags([matched],["复习","重要"])
    state.remember("favorites",files)
    opened = State(tmp_path / "app")
    assert set(opened.tags(matched)) == {"复习","重要"}
    assert opened.tagged("复习") == [os.path.normcase(str(matched))]
    assert opened.settings["favorites"] == [str(files)]


def test_large_verified_copy(tmp_path):
    source = tmp_path / "大文件[甲].bin"
    target = tmp_path / "另一目录"
    target.mkdir()
    block = bytes(range(256)) * 4096
    digest = hashlib.sha256()
    with source.open("wb") as f:
        for _ in range(128):
            f.write(block)
            digest.update(block)
    progress = []
    written = Operations(tmp_path / "ops.jsonl").copy([source],target,cancel=Event(),progress=progress.append,verify=True)
    with written[0].open("rb") as f:
        assert hashlib.file_digest(f,"sha256").hexdigest() == digest.hexdigest()
    assert progress and source.is_file()


def test_content_search_budget_only_counts_text_candidates(tmp_path):
    source = tmp_path / "资料"
    source.mkdir()
    for i in range(3000):
        (source / f"a{i:04d}.mp4").touch()
    match = source / "z报告.txt"
    match.write_text("目标词", encoding="utf-8")
    index = Index(tmp_path / "search.sqlite")
    index.scan(source)
    request = interpret("查找包含“目标词”的文档", current=source)
    rows, inspected = search_content(index, request)
    assert inspected == 1
    assert [Path(row["path"]) for row in rows] == [match]


def test_desktop_end_to_end(tmp_path, monkeypatch):
    os.environ.setdefault("QT_QPA_PLATFORM","offscreen")
    from PySide6.QtWidgets import QApplication
    from PySide6.QtTest import QTest
    from wise.app import Window
    import wise.app as gui
    app = QApplication.instance() or QApplication([])
    source = tmp_path / "源"; source.mkdir()
    destination = tmp_path / "目的地"; destination.mkdir()
    sample = source / "中文 [报告].txt"
    sample.write_text("关键词命中",encoding="utf-8")
    window = Window(tmp_path / "app")
    window.show()

    def until(check):
        limit = time.monotonic() + 12
        while time.monotonic() < limit:
            app.processEvents()
            if check():
                return
            QTest.qWait(15)
        pytest.fail("desktop did not reach expected state")

    try:
        window.navigate(source)
        assert window.active.location() == source
        window.focus_search()
        window.search_text.setText("中文")
        window.add_root(source)
        until(lambda: [x["name"] for x in window.search_results.model.rows] == [sample.name])
        overlapping = source / "子目录"
        overlapping.mkdir()
        notices = []
        monkeypatch.setattr(gui, "plain", lambda _parent, _title, message: notices.append(str(message)))
        window.add_root(overlapping)
        assert notices and "重叠" in notices[-1]
        assert window.state.settings["roots"] == [str(source)]
        next_file = source / "中文 新建.txt"
        next_file.write_text("增量",encoding="utf-8")
        until(lambda: len(window.search_results.model.rows) == 2)
        window.pages.setCurrentIndex(3)
        window.prompt.setText("找出所有包含“关键词”的文档")
        window.assistant()
        until(lambda: len(window.ai_results.model.rows) == 1)
        assert window.ai_results.model.rows[0]["path"] == str(sample)
        monkeypatch.setattr(gui,"yes",lambda *_:True)
        window.transfer([sample],destination)
        until(lambda: (destination / sample.name).exists() and not window.jobs)
        assert (destination / sample.name).read_text(encoding="utf-8") == sample.read_text(encoding="utf-8")
        assert window.ops.recent(1)[0]["status"] == "ok"
    finally:
        window.close()
        app.processEvents()


def test_desktop_preserves_damaged_database(tmp_path):
    os.environ.setdefault("QT_QPA_PLATFORM","offscreen")
    from PySide6.QtWidgets import QApplication
    from wise.app import Window
    app = QApplication.instance() or QApplication([])
    bad = tmp_path / "index.sqlite3"
    bad.write_bytes(b"not a sqlite database")
    w = Window(tmp_path)
    try:
        assert not w.index.search()
        backup = next(tmp_path.glob("damaged-index-*/index.sqlite3"))
        assert backup.read_bytes() == b"not a sqlite database"
    finally:
        w.close()
        app.processEvents()


def test_search_paging_and_removed_last_page(tmp_path, monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication
    from wise import app as gui

    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(gui, "PAGE", 2)
    source = tmp_path / "资料"
    source.mkdir()
    files = [source / f"{name}.txt" for name in "abc"]
    for path in files[:2]:
        path.touch()
    window = gui.Window(tmp_path / "data")

    def wait_for_search():
        deadline = time.monotonic() + 10
        while window.jobs and time.monotonic() < deadline:
            QTest.qWait(15)
        assert not window.jobs

    try:
        window.focus_search()
        window.index.scan(source)
        window.start_search()
        wait_for_search()
        assert not window.search_previous.isEnabled()
        assert not window.search_next.isEnabled()

        files[2].touch()
        window.index.apply_changes(source, files[2:])
        window.refresh_current_search()
        wait_for_search()
        assert window.search_next.isEnabled()
        window.search_next.click()
        wait_for_search()
        assert window.search_previous.isEnabled()
        assert [row["name"] for row in window.search_results.model.rows] == ["c.txt"]

        files[2].unlink()
        window.index.apply_changes(source, files[2:])
        window.refresh_current_search()
        wait_for_search()
        assert window.offset == 0
        assert [row["name"] for row in window.search_results.model.rows] == ["a.txt", "b.txt"]
        assert not window.search_next.isEnabled()
    finally:
        window.close()
        app.processEvents()
