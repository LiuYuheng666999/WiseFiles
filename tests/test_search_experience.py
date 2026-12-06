import json
import os
import time
from pathlib import Path

import pytest

from wise.search_presets import advanced_filters
from wise.state import State


def test_invalid_presets_do_not_break_existing_configuration(tmp_path):
    good = {"name": "课程 PDF", "query": "复习", "ext": ".pdf", "recency": 7,
            "inputs": {"min_size": "42"}, "category": "document"}
    (tmp_path / "settings.json").write_text(json.dumps({
        "dark": False, "search_presets": [None, {"name": "坏配置", "directory": "../../"},
            {"name": "坏日期", "inputs": {"created_after": "not a date"}}, good, good]
    }))
    state = State(tmp_path)
    assert state.settings["dark"] is False
    [selected] = state.settings["search_presets"]
    assert selected["query"] == "复习" and selected["recency"] == 7
    assert advanced_filters(selected["inputs"], selected["category"])["min_size"] == 42


def test_real_desktop_scope_recency_presets_and_result_actions(tmp_path, monkeypatch):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication, QInputDialog, QPushButton
    from wise.app import Window

    app = QApplication.instance() or QApplication([])
    src = tmp_path / "测试索引"
    same, other = src / "课程", src / "课程备份"
    same.mkdir(parents=True)
    other.mkdir()
    expected, old, sibling = same/"复习 新.pdf", same/"复习 旧.pdf", other/"复习 同名目录.pdf"
    for p in (expected, old, sibling):
        p.write_bytes(b"synthetic")
    then = time.time() - 12 * 86400
    os.utime(old, (then, then))
    ui = Window(tmp_path / "app")
    ui.index.scan(src)
    ui.state.settings["roots"] = [str(src)]
    ui.navigate(same)
    ui.show()
    ui.focus_search()

    def wait(check):
        for _ in range(300):
            app.processEvents()
            if check():
                return
            QTest.qWait(15)
        pytest.fail("search GUI did not reach expected state")

    def listed():
        return {Path(x["path"]) for x in ui.search_results.model.rows}

    try:
        ui.search_text.setText("复习")
        ui.search_ext.setText("pdf")
        ui.search_recency.setCurrentIndex(ui.search_recency.findData(7))
        next(b for b in ui.findChildren(QPushButton) if b.text() == "仅当前目录").click()
        wait(lambda: listed() == {expected} and not ui.jobs)
        monkeypatch.setattr(QInputDialog, "getText", lambda *a, **k: ("课程 & 本周", True))
        ui.search_presets.menu().actions()[0].trigger()
        [saved] = State(ui.state.directory).settings["search_presets"]
        assert saved["directory"] == str(same) and saved["recency"] == 7 and saved["ext"] == "pdf"
        next(b for b in ui.findChildren(QPushButton) if b.text() == "清除筛选").click()
        wait(lambda: listed() == {expected, old, sibling} and not ui.jobs)
        ui.search_presets.menu().actions()[2].trigger()
        wait(lambda: listed() == {expected} and not ui.jobs)
        results = ui.search_results
        results.table.selectRow(0)
        results.table.setFocus()
        opened, revealed = [], []
        monkeypatch.setattr(ui, "open_file", lambda p: opened.append(p))
        monkeypatch.setattr(ui, "reveal_classified", lambda p: revealed.append(p))
        QTest.keyClick(results.table, Qt.Key.Key_Return)
        QTest.keyClick(results.table, Qt.Key.Key_Return, Qt.KeyboardModifier.ControlModifier)
        QTest.keyClick(results.table, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier)
        wait(lambda: opened == revealed == [expected])
        assert app.clipboard().text() == str(expected)
        next_row = dict(results.model.rows[0])
        next_row["size"] = 123
        results.set_rows([next_row], "后台刷新", preserve_selection=True)
        assert results.paths() == [expected]
        results.set_rows([], "不再匹配", preserve_selection=True)
        assert results.paths() == []

        monkeypatch.setattr(QInputDialog, "getItem", lambda *a, **k: (saved["name"], True))
        ui.search_presets.menu().actions()[-1].trigger()
        assert State(ui.state.directory).settings["search_presets"] == []
        assert all(p.read_bytes() == b"synthetic" for p in (expected, old, sibling))
    finally:
        wait(lambda: not ui.jobs)
        ui.close()


def test_exclude_folder_names_only_affects_results_and_before_paging(tmp_path):
    from wise.index import Index
    root = tmp_path / "source"
    contents = ["备份/report.txt","备份2/report.txt","嵌套/备份/report.txt","资料/备份"]
    for path in contents:
        p = root / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("synthetic",encoding="utf-8")
    index = Index(tmp_path / "index.db")
    index.scan(root)
    assert len(index.search("report")) == 3
    assert [Path(r["path"]).parent.name for r in index.search("report",exclude_folders="备份",limit=1)] == ["备份2"]
    assert {Path(r["path"]).relative_to(root).as_posix() for r in index.search("备份",exclude_folders="备份")} == {"备份2","资料/备份"}
    assert len(index.search("report")) == 3


def test_exclude_is_retained_in_presets_and_rejects_patterns(tmp_path):
    from wise.search_presets import preset
    saved = preset("少搜点", inputs={"exclude_folders":"备份，node_modules，备份"})
    assert saved["inputs"] == {"exclude_folders":"备份, node_modules"}
    for value in ("../备份", "D:\\备份", "备*", ".."):
        with pytest.raises(ValueError):
            preset("坏规则", inputs={"exclude_folders":value})
    state = State(tmp_path)
    state.settings["search_presets"] = [saved]
    state.save()
    assert State(tmp_path).settings["search_presets"] == [saved]
