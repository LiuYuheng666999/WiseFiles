from dataclasses import replace
from threading import Event
import time

import pytest

from wise import disk
from wise.duplicate_export import write_duplicate_report


def test_export_bounded_snapshot_not_original_files(tmp_path):
    roots = [tmp_path / label for label in ("第一个盘", "另一个盘")]
    for directory in roots:
        directory.mkdir()
        (directory / "a.txt").write_bytes(b"test group a")
        (directory / "b.txt").write_bytes(b"test group b")
        (directory / "c.txt").write_bytes(b"test group a")
    report = disk.find_duplicates(None, roots=roots, limit=1, max_group_files=2)
    assert report.group_count == 2 and len(report.groups[0].files) == 2
    files = list(roots[0].iterdir()) + list(roots[1].iterdir())
    for item in files:
        item.unlink()
    result = write_duplicate_report(report, tmp_path / "结果")
    assert result.name == "结果.txt"
    text = result.read_text(encoding="utf-8-sig")
    assert "列出 1/2 组" in text and "列出 2/4 项" in text
    assert "跨目录" in text and "SHA-256" in text
    assert all(f.path in text for f in report.groups[0].files)
    assert "建议保留" in text and "不是清理指令" in text
    assert not any(path.exists() for path in files)
    original = result.read_bytes()
    with pytest.raises(FileExistsError):
        write_duplicate_report(report, result)
    assert result.read_bytes() == original
    assert not list(tmp_path.glob(".wisefiles-report-*"))


def test_name_only_and_path_control_characters_cannot_add_report_lines(tmp_path):
    one, two = tmp_path / "first", tmp_path / "second"
    for root in (one, two):
        root.mkdir()
        (root / "only-name.txt").write_bytes(root.name.encode())
    report = disk.find_duplicates(None, roots=[one, two], mode="name")
    group = report.groups[0]
    file = replace(group.files[0], path="has\nnew row\u202e")
    out = write_duplicate_report(replace(report, groups=[replace(group, files=(file,))]), tmp_path / "a.txt")
    text = out.read_text(encoding="utf-8-sig")
    assert "名称相同不代表内容相同" in text and "建议保留" not in text
    assert r"has\nnew row\u202e" in text and "has\nnew row" not in text


def test_qt_export_cancel_save_and_scope_change(tmp_path, monkeypatch):
    from PySide6.QtWidgets import QApplication, QFileDialog
    from wise.disk_ui import DiskPanel

    qt = QApplication.instance() or QApplication([])
    scope = tmp_path / "所选目录"
    scope.mkdir()
    data = b"fixture bytes"
    for name in ("a.txt", "b.txt"):
        (scope / name).write_bytes(data)
    panel = DiskPanel(history_path=tmp_path / "state.db")
    dest = tmp_path / "selected.txt"
    choice = [""]
    asked = []

    def choose(_widget, title, *_args, **_kwargs):
        asked.append(title)
        return choice[0], "文本文件"

    def wait():
        until = time.monotonic() + 5
        while panel.worker is not None and time.monotonic() < until:
            qt.processEvents()
            time.sleep(.003)
        assert panel.worker is None

    monkeypatch.setattr(QFileDialog, "getSaveFileName", choose)
    try:
        assert not panel.export_duplicates.isEnabled()
        panel.set_root(scope)
        panel._show_duplicates(disk.find_duplicates(scope))
        assert panel.export_duplicates.isEnabled()
        panel.export_duplicates.click()
        assert not dest.exists() and asked == ["保存查重结果（含完整路径）"]
        choice[0] = str(dest)
        panel.export_duplicates.click()
        wait()
        assert dest.exists() and "已导出" in panel.status.text()
        panel.export_duplicates.click()
        wait()
        assert "同名文件已存在" in panel.status.text()
        assert all((scope / name).read_bytes() == data for name in ("a.txt", "b.txt"))
        panel.set_root(tmp_path)
        assert not panel.export_duplicates.isEnabled()
    finally:
        panel.shutdown()
        wait()
        panel.close()

def test_cancel_before_publication_leaves_no_report(tmp_path, monkeypatch):
    from wise import duplicate_export

    root = tmp_path / "scope"
    root.mkdir()
    for name in ("a.txt", "b.txt"):
        (root / name).write_bytes(b"same")
    report = disk.find_duplicates(root)
    cancel = Event()
    safe_chain = duplicate_export._safe_chain

    def stop_after_check(path):
        value = safe_chain(path)
        cancel.set()
        return value

    monkeypatch.setattr(duplicate_export, "_safe_chain", stop_after_check)
    dest = tmp_path / "未导出.txt"
    with pytest.raises(disk.ScanCancelled):
        write_duplicate_report(report, dest, cancel=cancel)
    assert not dest.exists() and not list(tmp_path.glob(".wisefiles-report-*"))
