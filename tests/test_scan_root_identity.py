import pytest

from wise import disk


@pytest.mark.parametrize("operation", [disk.analyze, disk.find_duplicates])
def test_report_is_not_returned_after_replacing_selected_directory(tmp_path, operation):
    selected = tmp_path / "original"
    selected.mkdir()
    for name in ("one.txt", "two.txt"):
        (selected / name).write_bytes(b"same sample")
    moved = tmp_path / "moved originals"
    replacement = b"new directory"
    def replace_scope(_):
        if not moved.exists():
            selected.rename(moved)
            selected.mkdir()
            (selected / "one.txt").write_bytes(replacement)
    with pytest.raises(ValueError, match="扫描位置.*重新扫描"):
        operation(selected, progress=replace_scope)
    assert (selected / "one.txt").read_bytes() == replacement
    assert (moved / "one.txt").read_bytes() == b"same sample"


@pytest.mark.parametrize("new_guid", ["volume-b", None])
def test_scope_disconnection_or_drive_letter_reuse_invalidates_hash_report(tmp_path, monkeypatch, new_guid):
    from wise import background_scope
    for name in ("a.txt", "b.txt"):
        (tmp_path / name).write_bytes(b"same")
    current = ["volume-a"]
    monkeypatch.setattr(background_scope, "volume_identity", lambda _: current[0])
    with pytest.raises(ValueError, match="扫描位置.*重新扫描"):
        disk.find_duplicates(tmp_path, progress=lambda _: current.__setitem__(0, new_guid))


def test_unchanged_scope_with_no_volume_guid_still_works(tmp_path, monkeypatch):
    from wise import background_scope
    monkeypatch.setattr(background_scope, "volume_identity", lambda _: None)
    for name in ("a.txt", "b.txt"):
        (tmp_path / name).write_bytes(b"same")
    assert disk.analyze(tmp_path).file_count == 2
    assert disk.find_duplicates(tmp_path).group_count == 1


def test_resuming_before_publish_does_not_display_swapped_scope(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from wise import background_scope
    from wise.work_pause import WorkPause

    for name in ("a.txt", "b.txt"):
        (tmp_path / name).write_bytes(b"same sample")
    entered_pause = Event()
    token = WorkPause(entered_pause.set)
    current = ["original volume"]
    monkeypatch.setattr(background_scope, "volume_identity", lambda _: current[0])
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(disk.find_duplicates, tmp_path, cancel=token,
                             progress=lambda _: token.set_paused(True))
        try:
            assert entered_pause.wait(3)
            assert not future.done()
            current[0] = "replacement volume"
            token.set_paused(False)
            with pytest.raises(ValueError, match="扫描位置.*重新扫描"):
                future.result(3)
        finally:
            token.set()
