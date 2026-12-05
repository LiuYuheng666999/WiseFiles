"""Opt-in test solely against a new disposable temp directory and program copy."""
import os
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory
import subprocess
import pytest

from wise.cold import WindowsWof, apply, digest, plan, restore_scope

@pytest.mark.skipif(os.name != "nt" or not os.environ.get("WISE_NATIVE_NTFS_QA"),
                    reason="requires real NTFS and an explicit synthetic QA base directory")
def test_real_windows_ntfs_transparent_compression():
    with TemporaryDirectory(prefix="wise-ntfs-qa-",dir=os.environ["WISE_NATIVE_NTFS_QA"]) as temp:
        work=Path(temp)
        root=work/"portable"; root.mkdir()
        api=WindowsWof()
        candidate=root/"wise-qa-copy.exe"
        copyfile(api.sysdir/"robocopy.exe",candidate)
        hashes=digest(candidate)
        def help_code():
            return subprocess.run([str(candidate),"/?"],capture_output=True,
                                creationflags=subprocess.CREATE_NO_WINDOW,timeout=10).returncode
        baseline=help_code()
        q=plan(root,api)
        assert any(e.relative==candidate.name for e in q.entries)
        done,_,delta,failure=apply(q,api,work/"journal",algorithm="XPRESS8K")
        assert done==1 and delta>0 and not failure and api.provider(candidate)==2
        assert help_code()==baseline and digest(candidate)==hashes
        done,_,_,failure=apply(restore_scope(root,api),api,work/"journal")
        assert done==1 and not failure and api.provider(candidate)==0
        assert help_code()==baseline and digest(candidate)==hashes

@pytest.mark.skipif(os.name != "nt" or not os.environ.get("WISE_NATIVE_NTFS_QA"),
                    reason="requires real internal Windows NTFS and explicit synthetic QA directory")
def test_real_windows_auto_gate_with_isolated_copy():
    from threading import Event
    from wise.cold_auto import qualify_auto,run_auto
    with TemporaryDirectory(prefix="wise-auto-qa-",dir=os.environ["WISE_NATIVE_NTFS_QA"]) as tmp:
        work=Path(tmp)
        root=work/"portable"; root.mkdir()
        api=WindowsWof()
        p=root/"wise-qa-copy.exe"
        copyfile(api.sysdir/"robocopy.exe",p)
        expected=digest(p)
        preview=plan(root,api)
        if not api.auto_safe(root):
            pytest.skip("this device is not classifiable by the conservative auto policy")
        assert qualify_auto(preview,api,Event()) and api.provider(p)==0
        assert run_auto(preview,api,work/"journal",Event(),lambda:False)[0]==0
        assert api.provider(p)==0
        result=run_auto(preview,api,work/"journal",Event(),lambda:True)
        assert result[0]==1 and result[2]>0 and not result[3] and api.provider(p)==2
        assert digest(p)==expected
        assert apply(restore_scope(root,api),api,work/"journal")[0]==1
        assert api.provider(p)==0 and digest(p)==expected
