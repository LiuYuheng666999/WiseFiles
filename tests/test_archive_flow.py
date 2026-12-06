from contextlib import nullcontext
from dataclasses import replace
import hashlib
import os
from pathlib import Path

import pytest

from wise.archive_flow import Evidence, restore_originals, stage
from wise.archive_journal import Intent, Journal, Source

PAYLOAD = b"original"*100
DIGEST = hashlib.sha256(PAYLOAD).hexdigest()
VAULT = "00000000-0000-0000-0000-000000000000"
VOLUMES = ["00000000-0000-0000-0000-000000000001", "00000000-0000-0000-0000-000000000002"]


def _id(path):
    return f"{path.lstat().st_ino:032x}"


def _hash(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _fixture_target(path):
    # Windows returns an extended-length absolute target, including for broken links.
    target = os.readlink(path)
    if os.name == "nt":
        target = target.removeprefix(chr(92) * 2 + "?" + chr(92))
    return Path(target)


class FixtureBackend:
    """Single-user real files under tmp_path; not a safe production backend."""
    def __init__(self, mounts, stop_after_backup=None):
        self.mounts = mounts
        self.stop_after_backup = stop_after_backup

    def archive(self, intent):
        return self.mounts[intent.archive_volume] / intent.archive_relative

    def paths(self, intent, s):
        root = self.mounts[s.volume]
        original = root / s.relative
        return original, root / s.backup(intent.transaction), root / "staged"

    def lock(self, intent):
        return nullcontext()

    def verify_archive(self, i):
        a = self.archive(i)
        if a.is_symlink() or _id(a) != i.archive_file_id or _hash(a) != i.digest:
            raise ValueError("archive mismatch")

    def verify_prepared(self, i, s):
        p,b,l = self.paths(i,s)
        assert _id(p.parent) == s.parent_id and _id(p) == s.file_id and _hash(p) == i.digest
        assert not os.path.lexists(b)
        assert l.is_symlink() and _id(l) == s.link_id and _hash(l) == i.digest

    def publish_link(self, i, s):
        self.verify_prepared(i,s)
        p,b,l = self.paths(i,s)
        p.rename(b)
        if s.volume == self.stop_after_backup:
            raise InterruptedError("simulated stop before publishing link")
        l.rename(p)

    def verify_link(self, i, s):
        p,b,_ = self.paths(i,s)
        assert p.is_symlink() and _id(p) == s.link_id and _hash(p) == i.digest
        assert _id(b) == s.file_id and _hash(b) == i.digest

    def evidence(self, i, s):
        if s.volume not in self.mounts:
            return Evidence(False, False, "unavailable", False)
        p,b,_ = self.paths(i,s)
        if _id(p.parent) != s.parent_id:
            return Evidence(True, False, "unavailable", False)
        status = "foreign"
        if not os.path.lexists(p):
            status = "missing"
        elif _id(p) == s.link_id and p.is_symlink() and _fixture_target(p) == self.archive(i):
            status = "managed_link"
        elif _id(p) == s.file_id and not p.is_symlink() and _hash(p) == i.digest:
            status = "intact"
        verified = b.is_file() and not b.is_symlink() and _id(b) == s.file_id and _hash(b) == i.digest
        return Evidence(True, True, status, verified)

    def rollback(self, i, s, expected):
        assert self.evidence(i,s) == expected and expected.backup_verified
        p,b,_ = self.paths(i,s)
        if expected.original == "managed_link":
            b.replace(p)
        else:
            assert expected.original == "missing" and not os.path.lexists(p)
            b.rename(p)


@pytest.fixture
def case(tmp_path):
    mounts = {v: tmp_path / str(idx) for idx,v in enumerate([VAULT,*VOLUMES])}
    for folder in mounts.values():
        folder.mkdir()
    archive = mounts[VAULT] / "object"
    archive.write_bytes(PAYLOAD)
    sources = []
    for volume in VOLUMES:
        root = mounts[volume]
        original = root / "media.mp4"
        original.write_bytes(PAYLOAD)
        staged = root / "staged"
        try:
            staged.symlink_to(archive)
        except OSError as exc:
            pytest.skip(f"fixture cannot create a link: {exc}")
        sources.append(Source(volume,original.name,_id(root),_id(original),_id(staged)))
    i = Intent("a"*32,DIGEST,len(PAYLOAD),VAULT,archive.name,_id(archive),tuple(sources))
    return i, mounts, tmp_path / "journal.sqlite"


def test_interrupted_after_backup_then_restart_with_vault_offline(case):
    i,mounts,db = case
    backend = FixtureBackend(mounts,stop_after_backup=VOLUMES[1])
    with pytest.raises(InterruptedError):
        stage(i, Journal(db), backend, confirmed=True)
    assert Journal(db).get(i.transaction)[1] == "prepared"
    first, second = i.sources
    for s in (first,second):
        assert backend.paths(i,s)[1].read_bytes() == PAYLOAD
    assert backend.paths(i,first)[0].is_symlink()
    assert not os.path.lexists(backend.paths(i,second)[0])
    mounts[VAULT].rename(mounts[VAULT].with_name("unavailable"))
    restarted = FixtureBackend(mounts)
    status = restore_originals(i.transaction, Journal(db), restarted, confirmed=True)
    assert [action for _,action in status] == ["restored","restored"]
    for s in (first,second):
        p,_,_ = restarted.paths(i,s)
        assert not p.is_symlink() and p.read_bytes() == PAYLOAD and _id(p) == s.file_id
    assert Journal(db).get(i.transaction)[1] == "rolled_back"


def test_foreign_file_not_overwritten_and_independent_path_can_recover(case):
    i,mounts,db = case
    backend = FixtureBackend(mounts,stop_after_backup=VOLUMES[1])
    with pytest.raises(InterruptedError):
        stage(i, Journal(db), backend, confirmed=True)
    p,b,_ = backend.paths(i,i.sources[1])
    p.write_bytes(b"another app just saved here")
    results=restore_originals(i.transaction, Journal(db), backend, confirmed=True)
    assert [s for _,s in results]==["restored","keep_both_conflict"]
    assert p.read_bytes()==b"another app just saved here" and b.read_bytes()==PAYLOAD
    assert Journal(db).get(i.transaction)[1] == "prepared"
    results = restore_originals(i.transaction, Journal(db), backend, confirmed=True)
    assert [action for _, action in results] == ["already_independent", "keep_both_conflict"]
    assert p.read_bytes() == b"another app just saved here" and b.read_bytes() == PAYLOAD


def test_successful_staging_never_deletes_backups(case):
    i,mounts,db = case
    backend=FixtureBackend(mounts)
    with pytest.raises(ValueError,match="请先确认"):
        stage(i, Journal(db), backend)
    assert not db.exists()
    stage(i, Journal(db), backend, confirmed=True)
    assert Journal(db).get(i.transaction)[1] == "verified"
    for s in i.sources:
        p,b,_=backend.paths(i,s)
        assert p.is_symlink() and p.read_bytes()==b.read_bytes()==PAYLOAD
