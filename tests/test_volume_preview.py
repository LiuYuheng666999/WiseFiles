import os
from pathlib import Path
from threading import Event
import pytest

from wise import disk

def test_separate_scopes_and_existing_aliases(tmp_path):
    a, b = tmp_path / '甲盘归档', tmp_path / '乙盘归档'
    a.mkdir(); b.mkdir()
    for name in ('源.jpg','副本.jpg'):
        (a/name).write_bytes(b'photo')
    (b/'跨范围.jpg').write_bytes(b'photo')
    for name in ('原归档.txt','单独副本.txt'):
        (a/name).write_bytes(b'long records')
    os.link(a/'原归档.txt', a/'已共享.txt')
    for name in ('空A','空B'):
        (a/name).write_bytes(b'')
    before = {p: (p.read_bytes(), p.stat().st_ino, p.stat().st_nlink, p.stat().st_mtime_ns)
              for p in tmp_path.rglob('*') if p.is_file()}
    q, r = [disk.find_duplicates(p, volume_only=True) for p in (a,b)]
    assert q.volume_only and q.group_count == 1 and q.candidate_bytes == 5
    assert r.group_count == 0 and r.candidate_bytes == 0
    assert {f.path for f in q.groups[0].files} == {str(a/'源.jpg'),str(a/'副本.jpg')}
    assert not disk.find_duplicates(a).volume_only
    assert all(p.exists() and (p.read_bytes(), p.stat().st_ino, p.stat().st_nlink, p.stat().st_mtime_ns) == state
               for p,state in before.items())

def test_device_boundary_cancel_and_total_not_truncated(tmp_path):
    (tmp_path/'fake-subvolume').mkdir()
    (tmp_path/'fake-subvolume'/'file').write_bytes(b'abc')
    for j in range(2):
        for i in range(2):
            (tmp_path/f'{j}-{i}').write_bytes(bytes([j]) * 6)
    orig = os.scandir
    class DifferentVolumeEntry:
        def __init__(self, obj):
            self.obj = obj
            self.name = obj.name
            self.path = obj.path
        def stat(self, **kwargs):
            st = self.obj.stat(**kwargs)
            return os.stat_result((st.st_mode, st.st_ino, st.st_dev+1, st.st_nlink, st.st_uid,
                st.st_gid, st.st_size, st.st_atime, st.st_mtime, st.st_ctime))
    from unittest.mock import patch
    class Scandir:
        def __init__(self, path): self.it = orig(path)
        def __next__(self):
            e = next(self.it)
            return DifferentVolumeEntry(e) if e.name == 'fake-subvolume' else e
        def close(self): self.it.close()
    if os.name != 'nt':
        with patch.object(disk.os, 'scandir', lambda path: Scandir(path) if path == str(tmp_path) else orig(path)):
            q = disk.find_duplicates(tmp_path, volume_only=True, limit=1)
        assert any('不同卷' in e for e in q.errors)
    else:
        q = disk.find_duplicates(tmp_path, volume_only=True, limit=1)
    assert len(q.groups)==1 and q.group_count==2 and q.candidate_bytes==12
    token=Event(); token.set()
    with pytest.raises(disk.ScanCancelled):
        disk.find_duplicates(tmp_path, volume_only=True, cancel=token)
    with pytest.raises(ValueError):
        disk.find_duplicates(tmp_path, volume_only=True, mode='name')

def test_real_qt_preview_entry_no_automatic_tab_switch(tmp_path, monkeypatch):
    monkeypatch.setenv('QT_QPA_PLATFORM','offscreen')
    from PySide6.QtWidgets import QApplication
    from PySide6.QtCore import QEventLoop, QTimer
    from wise.disk_ui import DiskPanel
    app = QApplication.instance() or QApplication([])
    for name in ('甲图.jpg','乙图.jpg'):
        (tmp_path/name).write_bytes(b'same')
    panel=DiskPanel(history_path=tmp_path/'unopened.db')
    assert not panel.volume_timer.isActive()
    panel.tabs.setCurrentIndex(0)
    panel.add_volume_root(str(tmp_path))
    loop=QEventLoop()
    def check():
        if panel.worker is None: loop.quit()
    timer=QTimer(); timer.timeout.connect(check); timer.start(20)
    QTimer.singleShot(4000,loop.quit)
    loop.exec(); timer.stop()
    assert panel.worker is None
    assert panel.tabs.currentIndex()==0
    assert panel.volume_timer.isActive()
    assert '4 B' in panel.volume_info.text()
    assert panel.volume_view.isEnabled()
    panel.volume_view.click()
    assert panel.tabs.currentWidget() is panel.duplicates_tab
    assert panel.dup.rowCount()==2 and not panel._eligible_duplicates()
    assert not panel.recycle.isEnabled()
    panel.stop_volume_scans()
    assert not panel.volume_reports and not panel.volume_timer.isActive()
    assert (tmp_path/'甲图.jpg').read_bytes()==(tmp_path/'乙图.jpg').read_bytes()==b'same'
    panel.close()
