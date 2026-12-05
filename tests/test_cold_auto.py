from pathlib import Path
from threading import Event
from wise import cold
from wise.cold_auto import QuietClock, observe, run_auto

class Disk:
    def __init__(self,root,internal):
        self.root, self.internal = root,internal
        self.disk_id="disk-a"
        self.states={}
        self.calls=[]
        self.names={"a-different-app.exe"}
    def volume(self,p): return self.disk_id,str(p.relative_to(self.root.parent))
    def auto_safe(self,p): return self.internal
    def occupied(self,p): return p.stat().st_size if not self.states.get(p) else 10000
    def running_names(self):return self.names
    def provider(self,p):return self.states.get(p,0)
    def run(self,p,algorithm,identity):self.states[p]=2 if algorithm else 0;self.calls.append((p.name,algorithm,identity))

def test_clock_resets_on_gap_or_launch():
    c=QuietClock(120)
    assert not c.tick(10,True)
    assert not c.tick(70,True)
    assert not c.tick(250,True)
    assert not c.tick(310,False)
    assert not c.tick(370,False)
    assert not c.tick(430,True)
    assert c.tick(490,True)
    assert not c.tick(550,False) and c.duration==0

def test_external_user_permission_only_and_file_guessing(tmp_path):
    import random
    root=tmp_path/"portable";root.mkdir()
    p=root/"match.exe";p.write_bytes(b"MZ"*60000)
    (root/"noise.dll").write_bytes(random.Random(17).randbytes(200000))
    (root/"huge.dll").write_bytes(b"a"*9000000)
    a=Disk(root,False)
    q=cold.plan(root,a)
    assert {e.relative:e.hint for e in q.entries}=={"huge.dll":"LZX","match.exe":"XPRESS4K"}
    assert not a.calls
    out=run_auto(q,a,tmp_path/"logs",Event(),lambda:True)
    assert out[0]==0 and not a.calls
    # Manual consent path only: intelligent dispatcher picks files and methods.
    assert cold.apply(q,a,tmp_path/"logs",algorithm="AUTO")[0]==2
    assert set(a.calls)=={("huge.dll","LZX","disk-a"),("match.exe","XPRESS4K","disk-a")}
    assert p.read_bytes()==b"MZ"*60000

def test_internal_needs_idle_and_exact_original_scope(tmp_path):
    root=tmp_path/"portable";root.mkdir()
    leaf=root/"demo.exe";leaf.write_bytes(b"abc"*30000)
    a=Disk(root,True); p=cold.plan(root,a)
    a.names.add("demo.exe")
    assert observe(p,a,lambda:True)==("running",False)
    assert run_auto(p,a,tmp_path/"log",Event(),lambda:True)[0]==0 and not a.calls
    a.names.remove("demo.exe")
    assert run_auto(p,a,tmp_path/"log",Event(),lambda:False)[0]==0 and not a.calls
    a.disk_id="disk-b"
    assert run_auto(p,a,tmp_path/"log",Event(),lambda:True)[0]==0 and not a.calls
    a.disk_id=p.identity
    cancel=Event();cancel.set()
    assert run_auto(p,a,tmp_path/"log",cancel,lambda:True)[0]==0 and not a.calls
    assert run_auto(p,a,tmp_path/"log",Event(),lambda:True)[0]==1 and a.calls==[("demo.exe","XPRESS4K","disk-a")]

def test_qt_registers_only_after_consent_and_survives_closing(tmp_path, monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication, QMessageBox
    from wise import cold_ui
    from wise.cold_policy import Policies

    qt = QApplication.instance() or QApplication([])
    root = tmp_path / "选定目录"
    root.mkdir()
    (root / "demo.exe").write_bytes(b"a" * 97000)
    api = Disk(root, True)
    monkeypatch.setattr(cold_ui, "qualify_auto", lambda *args: True)
    calls = []

    def consent(*unused):
        calls.append("consent")
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(QMessageBox, "question", consent)

    def run_job(name, work, **opts):
        opts["success"](work(None))

    panel = cold_ui.ColdPanel(run_job, tmp_path / "log", api_factory=lambda: api, enabled=True)
    panel.schedule = lambda home, enabled: calls.append((home, enabled))
    panel.inspect(root)
    assert not panel.policies.all()
    panel.auto_enable.click()
    panel.close()
    policy = Policies(tmp_path).get(root)
    assert policy.enabled and policy.days == 30 and policy.entries == ["demo.exe"]
    assert calls == ["consent", (tmp_path, True)] and not api.calls


def test_self_check_never_rewrites_real_selection(tmp_path):
    from wise.cold_auto import qualify_auto
    root=tmp_path/"app";root.mkdir()
    exe=root/"picked.exe";exe.write_bytes(b"MZ"*40000)
    a=Disk(root,True)
    assert qualify_auto(cold.plan(root,a),a,Event())
    assert [name for name,_,_ in a.calls]==["wise-cold-check.dll","wise-cold-check.dll"]
    assert list(root.iterdir())==[exe] and exe.read_bytes()==b"MZ"*40000

def test_unreadable_child_cannot_count_as_quiet_or_enter_compression(tmp_path,monkeypatch):
    import os
    import pytest
    root=tmp_path/"archive"; root.mkdir()
    candidate=root/"demo.exe"; candidate.write_bytes(b"abc"*30000)
    hidden=root/"child"; hidden.mkdir()
    (hidden/"might-be-running.exe").write_bytes(b"MZ"*52000)
    service=Disk(root,True)
    preview=cold.plan(root,service)
    original=os.scandir
    def restricted(p=None):
        if str(p)==str(hidden):
            raise PermissionError("synthetic ACL denies directory listing")
        return original(p)
    monkeypatch.setattr(cold.os,"scandir",restricted)
    with pytest.raises(OSError):
        observe(preview,service,lambda:True)
    with pytest.raises(OSError):
        run_auto(preview,service,tmp_path/"logs",Event(),lambda:True)
    with pytest.raises(OSError):
        cold.apply(preview,service,tmp_path/"logs",algorithm="AUTO")
    assert not service.calls and not (tmp_path/"logs").exists()


def test_same_process_name_on_another_path_does_not_reset_observation(tmp_path):
    import pytest

    selected, elsewhere = tmp_path / "selected", tmp_path / "elsewhere"
    selected.mkdir()
    elsewhere.mkdir()
    expected = selected / "demo.exe"
    other = elsewhere / "demo.exe"
    expected.touch()
    other.touch()
    cold._guard_running(selected, {"demo.exe": {str(other)}})
    with pytest.raises(ValueError, match="正在运行"):
        cold._guard_running(selected, {"demo.exe": {str(expected)}})
    with pytest.raises(ValueError, match="正在运行"):
        cold._guard_running(selected, {"demo.exe": {None}})
