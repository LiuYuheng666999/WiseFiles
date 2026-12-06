"""Write a local snapshot of the bounded duplicate table, without reading originals."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unicodedata

from .batch import _publish_file, _safe_chain, _target
from .disk import ScanCancelled


def _literal(text):
    # A path must not introduce extra report lines or alter the text direction.
    return "".join(ascii(ch)[1:-1] if unicodedata.category(ch) in {"Cc", "Cf", "Cs", "Zl", "Zp"}
                   else ch for ch in text)


def write_duplicate_report(report, destination, *, cancel=None):
    def check():
        if cancel is not None and cancel.is_set():
            raise ScanCancelled("已取消导出")

    check()
    if not report.groups:
        raise ValueError("当前没有可导出的重复分组")
    destination = Path(destination)
    if not destination.suffix:
        destination = destination.with_suffix(".txt")
    if destination.suffix.casefold() != ".txt":
        raise ValueError("请选择 .txt 文件名")
    destination = _target(destination)
    match = ("按内容（SHA-256 和文件大小）" if report.mode == "hash"
             else "按名称（名称相同不代表内容相同）")
    notes = [match]
    if report.joint:
        notes.append("跨目录")
    if report.volume_only:
        notes.append("同盘只读预览")
    if report.photos_only:
        notes.append("仅图片")
    if report.min_size:
        notes.append(f"文件至少 {report.min_size:,} 字节")
    with TemporaryDirectory(prefix=".wisefiles-report-", dir=destination.parent) as stage:
        draft = Path(stage) / "report.txt"
        with draft.open("x", encoding="utf-8-sig", newline="\r\n") as stream:
            stream.write("文件快速检索工具 · 重复文件快照\n")
            stream.write(f"范围：{_literal(report.root)}\n")
            stream.write(f"类型：{'；'.join(notes)}\n")
            stream.write(f"列出 {len(report.groups):,}/{report.group_count:,} 组；原扫描跳过 {report.skipped_count:,} 项。\n")
            stream.write("只导出本页已列出的条目，路径为扫描时的完整路径。"
                         "文件可能已移动或更改；本报告不是清理指令。\n")
            for index, group in enumerate(report.groups, 1):
                check()
                stream.write(f"\n第 {index:,} 组 · 列出 {len(group.files):,}/{group.duplicate_count:,} 项\n")
                for entry in group.files:
                    keep = " · 建议保留" if report.mode == "hash" and entry.path == group.keep else ""
                    stream.write(f"  {_literal(entry.path)} · {entry.size:,} 字节{keep}\n")
        _safe_chain(destination.parent)
        check()
        _publish_file(draft, destination)
    return destination
