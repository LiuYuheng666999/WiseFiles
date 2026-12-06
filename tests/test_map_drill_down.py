import time

from wise.disk import analyze


def test_cached_child_map_has_correct_capacity_and_is_bounded(tmp_path):
    large = tmp_path / "large"
    large.mkdir()
    sub = large / "nested"
    sub.mkdir()
    (sub / "bytes.bin").write_bytes(b"x" * 4096)
    for i in range(60):
        (large / f"tiny-{i}.txt").write_bytes(b"z" * (i + 1))
    for i in range(22):
        other = tmp_path / f"other-{i}"
        other.mkdir()
        (other / "entry").touch()
        (other / "entry").write_bytes(b"q")
    report = analyze(tmp_path)
    tiles = report.directory_maps[str(large)]
    assert len(report.directory_maps) == 20
    assert len(tiles) == 51 and not tiles[-1].path and tiles[-1].size > 0
    assert next(tile for tile in tiles if tile.path == str(sub)).size == 4096
    assert sum(t.size for t in tiles) == next(t.size for t in report.treemap if t.path == str(large))
    assert not any(t.path.endswith("bytes.bin") for t in tiles)


def test_open_large_folder_map_without_new_scan_and_return(tmp_path):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication
    from wise.disk_ui import DiskPanel

    qt = QApplication.instance() or QApplication([])
    root = tmp_path / "root"
    folder = root / "large"
    folder.mkdir(parents=True)
    item = folder / "a.bin"
    item.write_bytes(b"x" * 4096)
    panel = DiskPanel(history_path=tmp_path / "state.db")
    seen = []
    panel.reveal_requested.connect(seen.append)
    panel.set_root(root)
    panel.start.click()

    def wait():
        end = time.monotonic() + 5
        while panel.worker is not None and time.monotonic() < end:
            qt.processEvents()
            time.sleep(.003)
        assert panel.worker is None

    try:
        panel.resize(1000, 640)
        panel.show()
        wait()
        selected_report = panel.report
        qt.processEvents()
        tile = next(rect for entry, rect in panel.map.rectangles if entry.path == str(folder))
        QTest.mouseDClick(panel.map, Qt.MouseButton.LeftButton, pos=tile.center().toPoint())
        assert panel.map_focused and not panel.map_back.isHidden()
        assert panel.report is selected_report and panel.worker is None
        assert [entry.path for entry in panel.map.entries] == [str(item)]
        qt.processEvents()
        leaf = next(rect for entry, rect in panel.map.rectangles if entry.path == str(item))
        QTest.mouseDClick(panel.map, Qt.MouseButton.LeftButton, pos=leaf.center().toPoint())
        assert seen == [str(item)]
        panel.map_back.click()
        assert not panel.map_focused and panel.map_back.isHidden()
        assert panel.map.entries == selected_report.treemap
        panel.set_root(tmp_path)
        assert panel.report is None and not panel.map.entries
    finally:
        panel.shutdown()
        wait()
        panel.close()
