from pathlib import Path
from types import SimpleNamespace

from wise import app
from wise.disk import find_duplicates

def test_recycle_requires_explicit_dialog_and_never_for_preview(tmp_path, monkeypatch):
    for name in ("原图.jpg","副本.jpg"):
        (tmp_path/name).write_bytes(b"photo")
    asked=[]
    def choose(parent,title,body):
        asked.append((title,body))
        return False
    monkeypatch.setattr(app,"yes",choose)
    window=SimpleNamespace(
        disk=SimpleNamespace(duplicate_report=find_duplicates(tmp_path,volume_only=True)))
    candidate=next(x.path for x in window.disk.duplicate_report.groups[0].files
                   if x.path!=window.disk.duplicate_report.groups[0].keep)
    app.Window.recycle_duplicates(window,[candidate])
    assert not asked
    window.disk.duplicate_report=find_duplicates(tmp_path)
    app.Window.recycle_duplicates(window,[candidate])
    assert len(asked)==1 and "原路径会消失" in asked[0][1] and "备用数据流" in asked[0][1]
    assert Path(candidate).read_bytes()==b"photo"

def test_classification_photo_duplicate_handoff_respects_exclusion(tmp_path,monkeypatch):
    from wise import disk
    inside=tmp_path/"私密"
    inside.mkdir()
    (inside/"不得读.jpg").write_bytes(b"same")
    (tmp_path/"可见.jpg").write_bytes(b"same")
    real=disk._sha256
    def guarded(path,*args,**kwargs):
        assert not Path(path).is_relative_to(inside)
        return real(path,*args,**kwargs)
    monkeypatch.setattr(disk,"_sha256",guarded)
    assert find_duplicates(tmp_path,photos_only=True,exclude=(inside,)).group_count==0
    assert find_duplicates(inside,photos_only=True,exclude=(inside,)).group_count==0

    calls=[]
    out=SimpleNamespace(background=SimpleNamespace(exclusions=lambda:(inside,)),
                        disk=SimpleNamespace(start_photo_duplicates=lambda p,**kw:(calls.append((p,kw)) or True)),
                        pages=SimpleNamespace(setCurrentWidget=lambda _:None))
    app.Window.find_classified_photo_duplicates(out,str(tmp_path))
    assert calls==[(str(tmp_path),{"exclude":(inside,)})]
