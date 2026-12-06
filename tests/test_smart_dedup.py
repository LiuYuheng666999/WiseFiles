import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

import pytest

from wise import smart_dedup as dedup
from wise import smart_dedup_win as native
from wise.background_scope import scan_drive_snapshot, volume_identity

pytestmark = pytest.mark.skipif(os.name != "nt", reason="requires real Windows NTFS volumes")


@pytest.fixture
def pair(tmp_path, monkeypatch):
    import win32security as security

    available = [root for root, identity in scan_drive_snapshot().items()
                 if identity != volume_identity(tmp_path)]
    external = None
    for root in available:
        try:
            with native.directory(root):
                external = TemporaryDirectory(prefix="WiseFiles-QA-", dir=root)
        except (OSError, ValueError):
            continue
        break
    if external is None:
        pytest.skip("no second writable NTFS test volume")
    with external:
        paths = tmp_path / "原始素材.mp4", Path(external.name) / "另一份素材.mp4"
        payload = b"Disposable WiseFiles media sample\n" * 10000
        for path in paths:
            path.write_bytes(payload)
        # Two independently inherited volume ACLs can differ on the test PC.
        acl = security.GetNamedSecurityInfo(str(paths[0]), 1, 4).GetSecurityDescriptorDacl()
        security.SetNamedSecurityInfo(str(paths[1]), 1, -2147483644, None, None, acl, None)
        target = tmp_path / "归档"
        home = tmp_path / "settings"
        home.mkdir()
        target.mkdir()
        isolated = tmp_path / "appdata"
        isolated.mkdir()
        monkeypatch.setenv("LOCALAPPDATA", str(isolated))
        yield home, target, paths, payload


def test_default_scope_controls_and_real_cross_volume_archive_restore(pair, monkeypatch):
    from PySide6.QtWidgets import QApplication, QFileDialog
    from wise import smart_dedup_ui as ui
    from wise.disk_ui import DiskPanel

    home, target, (first, second), payload = pair
    app = QApplication.instance() or QApplication([])
    roots = {str(path.parent): volume_identity(path) for path in (first, second)}
    monkeypatch.setattr(ui, "scan_drive_snapshot", lambda: roots)
    jobs = []

    def execute(work, show, **_):
        result = work(None, lambda _: None)
        jobs.append(result)
        show(result)

    disk = DiskPanel(history_path=home / "disk-history.sqlite3")
    panel = disk.smart_dedup
    assert disk.tabs.tabText(disk.tabs.indexOf(panel)) == "智能去重"
    panel.start_job = execute
    panel.destination = str(target)
    monkeypatch.setattr(panel, "_confirm", lambda *_: True)
    assert panel.start.isEnabled() and len(panel._checked()) == 2
    panel.roots.setCurrentRow(1)
    panel.remove.click()
    assert len(panel._checked()) == 1
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *_: str(second.parent))
    panel.add.click()
    assert len(panel._checked()) == 2
    excluded = first.parent / "保留独立文件"
    excluded.mkdir()
    preserved = excluded / "不要合并.mp4"
    preserved.write_bytes(payload)
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *_: str(excluded))
    panel.exclude.click()
    panel.start.click()
    [archived] = jobs
    assert (archived.groups, archived.paths) == (1, 2), archived.issues
    assert archived.allocated_delta > 0
    [[group_id, phase, _, count, _]] = list(map(list, dedup.Journal(home).history()))
    assert (phase, count) == ("archived", 2)
    group = dedup.Journal(home).get(group_id)
    assert len({item.volume for item in group.items}) == 2
    assert all(item.state == "released" for item in group.items)
    assert {path.read_bytes() for path in (first, second)} == {payload}
    assert all(path.is_symlink() for path in (first, second))
    assert os.path.samefile(first, second)
    assert len(list((target / native.VAULT_NAME).iterdir())) == 1
    assert not any(os.path.lexists(str(item.private(group_id, "bak"))) for item in group.items)
    assert not preserved.is_symlink() and preserved.read_bytes() == payload
    panel.table.selectRow(0)
    panel.restore.click()
    assert jobs[-1].groups == 1, jobs[-1].issues
    assert all(not path.is_symlink() and path.read_bytes() == payload for path in (first, second))
    assert not os.path.samefile(first, second)
    assert not list((target / native.VAULT_NAME).iterdir())
    disk.close()
    assert app is not None


_CRASH = """
import os
import sys
from wise import smart_dedup as dedup
from wise import smart_dedup_win as native
point, home, vault, first, second = sys.argv[1:]
if point == 'rename':
    real = native.Held.rename
    seen = 0
    def rename(self, name):
        global seen
        real(self, name)
        if name.endswith('.bak'):
            seen += 1
            if seen == 2:
                os._exit(83)
    native.Held.rename = rename
else:
    real = native.Held.delete
    def delete(self):
        real(self)
        if self.path.name.endswith('.bak'):
            os._exit(83)
    native.Held.delete = delete
out = dedup.run(home, [first, second], vault)
sys.exit(str(out))
"""


@pytest.mark.parametrize("point", ["rename", "release"])
def test_cross_volume_restart_preserves_foreign_occupants_and_resumes_release(pair, point):
    home, target, paths, payload = pair
    working = Path(__file__).resolve().parents[1]
    child = subprocess.run([sys.executable, "-B", "-c", _CRASH, point, str(home), str(target),
                            *(str(path.parent) for path in paths)], cwd=working,
                           capture_output=True, encoding="utf-8", errors="replace", timeout=20)
    assert child.returncode == 83, child.stderr
    [(group_id, phase, *_)] = dedup.Journal(home).history()
    if point == "release":
        assert phase == "committing"
        assert any(item.state == "releasing" for item in dedup.Journal(home).get(group_id).items)
        assert dedup.resume_release(home, group_id).groups == 1
        assert all(path.is_symlink() and path.read_bytes() == payload for path in paths)
        assert dedup.restore(home, group_id).groups == 1
    else:
        assert phase == "staging"
        missing, = (path for path in paths if not os.path.lexists(path))
        linked, = (path for path in paths if path != missing)
        assert linked.is_symlink()
        missing.write_bytes(b"Third-party file created at the original position")
        offline = target.with_name("归档离线")
        target.rename(offline)
        blocked = dedup.restore(home, group_id)
        assert blocked.skipped == 1
        assert missing.read_bytes() == b"Third-party file created at the original position"
        assert not linked.is_symlink() and linked.read_bytes() == payload
        missing.rename(missing.with_name("外部文件保留.mp4"))
        offline.rename(target)
        assert dedup.restore(home, group_id).groups == 1
    assert all(path.read_bytes() == payload and not path.is_symlink() for path in paths)
