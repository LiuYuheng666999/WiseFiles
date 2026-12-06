"""Read-only planning for explicitly selected, static cross-volume media."""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
from typing import Callable

from .batch import _safe_chain
from .disk import _check, _duplicate_snapshot, _extra_streams, _sha256
from .archive_win_probe import _locked_leaf, inspect_directory, require_single_link
from .archive_win_content import verify_held_file

_MEDIA = frozenset(".mp4 .mkv .mov .m4v .avi .webm .mp3 .flac .wav .m4a".split())
# Offline, encrypted, sparse, WOF/reparse, recall-on-open/access, system, compressed.
_UNSUPPORTED = 0x1000 | 0x4000 | 0x200 | 0x400 | 0x40000 | 0x400000 | 0x4 | 0x800


@dataclass(frozen=True)
class SourceEvidence:
    path: Path
    stamp: tuple
    marker: tuple
    permission: bytes


@dataclass(frozen=True)
class ArchivePlan:
    digest: str
    size: int
    files: tuple[SourceEvidence, ...]

    @property
    def additional_archive_bytes(self):
        return self.size

    @property
    def estimated_logical_savings(self):
        return self.size * (len(self.files) - 1)


@dataclass(frozen=True)
class Candidate:
    path: str
    volume: str | None
    file_id: str | None
    permission: bytes | None
    reason: str


@dataclass(frozen=True)
class Preview:
    candidates: tuple[Candidate, ...]
    target: str
    target_volume: str | None
    free_bytes: int | None
    bytes_per_copy: int
    issues: tuple[str, ...]

    @property
    def logical_savings(self):
        return None if self.issues else self.bytes_per_copy * (len(self.candidates) - 1)


def preview(paths, target, *, digest, size, cancel=None, progress=None):
    """Describe the selected plan, retaining individual failure reasons."""
    if not 2 <= len(paths) <= 30 or size <= 0 or len(digest) != 64:
        raise ValueError("请选择同组 2–30 个非空的静态影音文件。")
    candidates = []
    issues = []
    seen = set()
    for path in paths:
        _check(cancel)
        evidence = None
        reason = ""
        try:
            if Path(path).suffix.casefold() not in _MEDIA:
                raise ValueError("首版计划仅支持静态影音文件。")
            with _locked_leaf(path) as (evidence, handle, _):
                require_single_link(handle)
                if (evidence.volume, evidence.file_id) in seen:
                    raise ValueError("该路径与已选文件指向同一对象。")
                verify_held_file(handle, size, digest, cancel=lambda: _check(cancel))
                seen.add((evidence.volume, evidence.file_id))
        except (OSError, ValueError) as exc:
            reason = str(exc)
        candidates.append(Candidate(str(path), evidence.volume if evidence else None,
                                    evidence.file_id if evidence else None,
                                    evidence.read_access_descriptor if evidence and not reason else None, reason))
        if progress:
            progress(len(candidates))
    if any(entry.reason for entry in candidates):
        issues.append("部分源文件无法通过复核，详见原路径列表。")
    if len({entry.volume for entry in candidates if entry.permission}) < 2:
        issues.append("需要至少两个已核实的源卷。")
    if len({entry.permission for entry in candidates if entry.permission}) > 1:
        issues.append("源文件的所有者、组或访问控制列表不同，保留独立文件。")
    _check(cancel)
    volume = free = None
    try:
        volume, free = inspect_directory(target)
        if free < size:
            issues.append("归档卷的可用空间小于归档对象的逻辑大小。")
    except (OSError, ValueError) as exc:
        issues.append(f"归档目录无法核实：{exc}")
    return Preview(tuple(candidates), str(target), volume, free, size, tuple(issues))


def prepare(paths, *, read_permissions: Callable[[Path], bytes], expected_digest=None, cancel=None):
    """Verify selected independent copies with fresh hashes, no cached content.

    Never infer that bytes alone authorize conversion. The metadata provider
    must attest to the complete supported permission state or refuse.
    """
    selected = tuple(Path(os.path.abspath(p)) for p in paths)
    if not 2 <= len(selected) <= 30 or len({os.path.normcase(str(p)) for p in selected}) != len(selected):
        raise ValueError("请选择同组 2–30 个不同文件。")
    sizes = set()
    for path in selected:
        _check(cancel)
        if path.suffix.casefold() not in _MEDIA:
            raise ValueError("第一版归档只支持明确选中的静态影音文件。")
        st = _safe_chain(path)
        if getattr(st, "st_file_attributes", 0) & _UNSUPPORTED or st.st_nlink != 1:
            raise ValueError("系统文件、现有链接和特殊存储文件不能归档。")
        sizes.add(st.st_size)
    if len(sizes) != 1 or min(sizes) <= 0:
        raise ValueError("文件大小不一致或为空。")
    size = sizes.pop()
    found = []
    digest = expected_digest
    for path in selected:
        _check(cancel)
        stamp, marker = _duplicate_snapshot(str(path), size)
        if not marker:
            raise ValueError("无法确认文件身份或所在卷。")
        if _extra_streams(str(path)):
            raise ValueError("文件带附加数据流，保留独立文件。")
        acl = read_permissions(path)
        if not isinstance(acl, bytes) or not acl:
            raise ValueError("无法完整验证文件权限。")
        actual = _sha256(str(path), stamp, cancel)  # No cache.
        if digest is None:
            digest = actual
        if actual != digest:
            raise ValueError("文件哈希不同或已变化。")
        if (_duplicate_snapshot(str(path), size) != (stamp, marker)
                or read_permissions(path) != acl or _extra_streams(str(path))):
            raise ValueError("文件、权限或附加数据在核对期间变化。")
        found.append(SourceEvidence(path, stamp, marker, acl))
    if len({x.marker[0] for x in found}) < 2:
        raise ValueError("需选择至少两个不同卷上的文件。")
    if len({x.permission for x in found}) != 1:
        raise ValueError("文件权限不同，保留独立文件。")
    for item in found:
        _check(cancel)
        if _duplicate_snapshot(str(item.path), size) != (item.stamp, item.marker):
            raise ValueError("核对期间文件已变化。")
    return ArchivePlan(digest, size, tuple(found))
