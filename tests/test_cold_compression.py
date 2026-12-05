from pathlib import Path
import os
import pytest
from wise import cold

class Stub:
    def __init__(self, root):
        self.root = root
        self.identity = "disk-one"
        self.modes = {}
        self.running = {'explorer.exe'}
        self.commands = []
        self.abort = False
    def volume(self,p):
        return self.identity, str(Path(p).relative_to(self.root.parent))
    def provider(self,p): return self.modes.get(p,0)
    def occupied(self,p): return p.stat().st_size // (2 if self.provider(p) else 1)
    def running_names(self): return self.running
    def run(self,p,algo,identity):
        assert identity == self.identity
        self.commands.append((p.name,algo))
        self.modes[p] = 2 if algo else 0
        if self.abort: raise OSError("simulated removal")

@pytest.fixture
def app(tmp_path):
    root=tmp_path/"外接盘-便携软件"; root.mkdir()
    target=root/"编辑器.exe"; target.write_bytes(b"MZ"+b"a"*100000)
    (root/"设置.db").write_bytes(b"x"*100000)
    return root,target,Stub(root),tmp_path/"journal"

def test_readonly_preview_compress_undo_and_abort(app):
    root,p,api,j=app
    original=p.read_bytes()
    q=cold.plan(root,api)
    assert [e.relative for e in q.entries]==["编辑器.exe"]
    assert not api.commands and not j.exists()
    api.abort=True  # Fake backend signals failure after changing actual compression state.
    assert cold.apply(q,api,j,algorithm="XPRESS8K")[3]
    assert p.read_bytes()==original and api.provider(p)==2
    api.abort=False
    latest=cold.plan(root,api)
    assert not latest.entries
    assert cold.apply(latest,api,j)==(1,0,-50001,"")
    assert api.provider(p)==0 and p.read_bytes()==original

def test_refuse_other_disk_changed_binaries_and_active_app(app):
    root,p,api,j=app
    q=cold.plan(root,api)
    api.identity="different plugged disk"
    with pytest.raises(ValueError,match="磁盘"):
        cold.apply(q,api,j,algorithm="XPRESS4K")
    api.identity=q.identity
    api.running.add(p.name.casefold())
    with pytest.raises(ValueError,match="正在运行"):
        cold.apply(q,api,j,algorithm="XPRESS4K")
    api.running.remove(p.name.casefold())
    p.write_bytes(b"MX"+b"a"*100000)
    assert "已变化" in cold.apply(q,api,j,algorithm="XPRESS4K")[3]
    assert not api.commands

def test_no_links_exceptions_or_undo_other_files(app):
    root,p,api,j=app
    os.link(p,root/"别名.exe")
    try:
        (root/"指向源.exe").symlink_to(p)
    except OSError:
        pass
    assert not cold.plan(root,api).entries
    second=root/"保留.dll";second.write_bytes(b"Z"*69000)
    api.modes[second]=2
    assert not cold.plan(root,api).entries
    assert cold.apply(cold.restore_scope(root,api),api,j)==(0,0,0,"")
    assert not api.commands and api.provider(second)==2

def test_qt_manual_selection_and_no_trigger_on_construction(app, monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM","offscreen")
    from PySide6.QtWidgets import QApplication, QMessageBox
    from wise.cold_ui import ColdPanel
    qt=QApplication.instance() or QApplication([])
    root,p,api,j=app
    def run_job(label,fn,**kw):
        kw["success"](fn(None))
    panel=ColdPanel(run_job,j,api_factory=lambda:api,enabled=True)
    assert not panel.compress.isEnabled() and not api.commands
    panel.inspect(root)
    assert panel.compress.isEnabled() and not api.commands
    monkeypatch.setattr(QMessageBox,"question",lambda *a: QMessageBox.StandardButton.No)
    panel.compress.click()
    assert not api.commands
    monkeypatch.setattr(QMessageBox,"question",lambda *a: QMessageBox.StandardButton.Yes)
    panel.compress.click()
    assert api.commands==[(p.name,"XPRESS4K")]
    panel.inspect(root)
    assert panel.restore.isEnabled() and not panel.compress.isEnabled()
    panel.restore.click()
    assert api.commands[-1]==(p.name,None)
    panel.close()


def test_restore_missing_record_does_not_block_other_files(app):
    root,p,api,j=app
    another=root/"辅助.dll"
    another.write_bytes(b"z"*80000)
    preview=cold.plan(root,api)
    assert cold.apply(preview,api,j,algorithm="AUTO")[0] == 2
    p.unlink()
    out=cold.apply(cold.restore_scope(root,api),api,j)
    assert out[:3] == (1,1,-40000) and p.name in out[3]
    assert api.provider(another) == 0 and another.read_bytes() == b"z"*80000
    assert not p.exists()
    assert list(cold.Journal(j,preview.identity,preview.relative_root).read()) == [p.name]


def test_stop_after_preflight_hash_before_native_change(app, monkeypatch):
    from threading import Event
    root,p,api,j=app
    preview=cold.plan(root,api)
    token=Event()
    original=cold.digest
    def stop_after_read(path, cancel=None):
        answer=original(path,cancel)
        token.set()
        return answer
    monkeypatch.setattr(cold,"digest",stop_after_read)
    assert "已取消" in cold.apply(preview,api,j,algorithm="AUTO",cancel=token)[3]
    assert not api.commands and not j.exists()


def test_recheck_idle_after_preflight_hash(app):
    root,p,api,j=app
    preview=cold.plan(root,api)
    signals=iter((True,False))
    assert "停止本轮" in cold.apply(preview,api,j,algorithm="AUTO",
                                      verify_step=lambda: next(signals))[3]
    assert not api.commands and not j.exists()


def test_recovery_view_never_scans_tree_or_reads_content(app, monkeypatch):
    root,p,api,j=app
    q=cold.plan(root,api)
    api.abort=True
    assert "simulated" in cold.apply(q,api,j,algorithm="AUTO")[3]
    api.abort=False
    with monkeypatch.context() as m:
        m.setattr(cold,"digest",lambda *a: pytest.fail("preview read file content"))
        m.setattr(cold.os,"walk",lambda *a,**k: pytest.fail("preview scanned tree"))
        view, rows=cold.recovery_preview(root,api,j)
    assert view.entries==() and view.recovery_token
    assert len(rows)==1 and rows[0][0]==p.name and "已压缩" in rows[0][1]
    assert len(api.commands)==1
    assert cold.apply(view,api,j)[:2]==(1,0)


def test_restore_preview_is_bound_to_exact_records(app):
    root,p,api,j=app
    q=cold.plan(root,api)
    assert cold.apply(q,api,j,algorithm="AUTO")[0]==1
    view, rows=cold.recovery_preview(root,api,j)
    other=root/"added.dll"; other.write_bytes(b"z"*90000)
    assert cold.apply(cold.plan(root,api),api,j,algorithm="AUTO")[0]==1
    with pytest.raises(ValueError,match="还原记录已变化"):
        cold.apply(view,api,j)
    assert api.provider(p)==api.provider(other)==2 and len(api.commands)==2


def test_same_volume_lock_blocks_another_task_and_is_released(app):
    root,p,api,j=app
    q=cold.plan(root,api)
    with cold._volume_lock(j,q.identity):
        with pytest.raises(ValueError,match="同一磁盘"):
            cold.apply(q,api,j,algorithm="AUTO")
    assert not api.commands and not j.exists()
    assert cold.apply(q,api,j,algorithm="AUTO")[0]==1


def test_qt_recovery_only_entrance_does_not_enable_compression(app, monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM","offscreen")
    from PySide6.QtWidgets import QApplication,QFileDialog,QMessageBox
    from wise.cold_ui import ColdPanel
    qt=QApplication.instance() or QApplication([])
    root,p,api,j=app
    assert cold.apply(cold.plan(root,api),api,j,algorithm="AUTO")[0]==1
    def run_job(label,fn,**kw):
        kw["success"](fn(None))
    panel=ColdPanel(run_job,j,api_factory=lambda:api,enabled=True)
    monkeypatch.setattr(QFileDialog,"getExistingDirectory",lambda *args:str(root))
    with monkeypatch.context() as m:
        m.setattr(cold.os,"walk",lambda *args,**kwargs:pytest.fail("recovery scanned unrelated files"))
        panel.choose_recovery.click()
    assert panel.restore.isEnabled() and not panel.compress.isEnabled() and not panel.auto_enable.isEnabled()
    assert "已压缩" in panel.result.toPlainText() and len(api.commands)==1
    monkeypatch.setattr(QMessageBox,"question",lambda *a:QMessageBox.StandardButton.Yes)
    panel.restore.click()
    assert api.provider(p)==0
    panel.check_again.click()
    assert not panel.restore.isEnabled() and "没有同一磁盘" in panel.result.toPlainText()
    panel.close()


def test_net_allocation_includes_growth_and_unchanged_provider(app, monkeypatch):
    import json

    root, saved, api, journal = app
    grown, unchanged = root / "扩张.dll", root / "不变.dll"
    for item in (grown, unchanged):
        item.write_bytes(b"MZ" * 65000)
    preview = cold.plan(root, api)
    initial = {item: item.stat().st_size for item in (saved, grown, unchanged)}
    after = {saved: -8192, grown: 4096, unchanged: 0}

    def apply_change(path, algorithm, identity):
        api.commands.append((path, algorithm))
        api.modes[path] = 0 if path == unchanged else 2

    def occupied(path):
        return initial[path] + (after[path] if api.commands and any(
            current == path for current, _ in api.commands) else 0)

    monkeypatch.setattr(api, "run", apply_change)
    monkeypatch.setattr(api, "occupied", occupied)
    assert cold.apply(preview, api, journal, algorithm="AUTO") == (2, 1, 4096, "")
    recovery = cold.Journal(journal, preview.identity, preview.relative_root)
    assert set(recovery.read()) == {saved.name, grown.name}
    records = [json.loads(line) for line in recovery.path.with_suffix(".allocation.jsonl").read_text(
        encoding="utf8").splitlines()]
    assert sorted(row["bytes_saved"] for row in records) == [-4096, 0, 8192]


def test_capacity_exact_and_low_space_during_restore(app, monkeypatch):
    root, first, api, journal = app
    second = root / "辅助.dll"
    second.write_bytes(b"Z" * 84000)
    assert cold.apply(cold.plan(root, api), api, journal, algorithm="AUTO")[0] == 2
    view, _ = cold.recovery_preview(root, api, journal)
    capacity = cold.restore_capacity(view, api, journal)
    monkeypatch.setattr(api, "free_space", lambda _: capacity.required - 1, raising=False)
    assert "空间不足" in cold.apply(view, api, journal)[3]
    assert api.provider(first) == api.provider(second) == 2
    free = iter((capacity.required, capacity.required, 0))
    monkeypatch.setattr(api, "free_space", lambda _: next(free))
    restored, _, _, reason = cold.apply(view, api, journal)
    assert restored == 1 and "剩余空间不足" in reason
    remaining, = cold.Journal(journal, view.identity, view.relative_root).read()
    view, _ = cold.recovery_preview(root, api, journal)
    selected = (remaining,)
    monkeypatch.setattr(api, "free_space", lambda _: capacity.required)
    selected_capacity = cold.restore_capacity(view, api, journal, selection=selected)
    monkeypatch.setattr(api, "free_space", lambda _: selected_capacity.required)
    assert cold.apply(view, api, journal, selection=selected)[0] == 1
