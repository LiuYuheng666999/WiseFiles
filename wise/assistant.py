"""Offline natural-language intents and a restricted local model extension seam."""

from calendar import monthrange
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable
import os
import re
import stat


@dataclass(frozen=True)
class Intent:
    action: str
    label: str
    query: str = ""
    filters: dict = field(default_factory=dict)
    content: str = ""
    notice: str = ""


_TEXT = {".txt", ".md", ".csv", ".tsv", ".log", ".json", ".xml", ".yaml", ".yml",
         ".py", ".js", ".ts", ".cs", ".cpp", ".c", ".ini", ".toml", ".rst", ".html"}
_TEXT_EXTENSIONS = tuple(sorted(suffix[1:] for suffix in _TEXT))
_RESERVED = re.compile(r"删除|清空|擦除|覆盖|执行|运行|命令|批量移动|\b(delete|overwrite|execute|shell|remove|move)\b", re.I)
_EXTS = "pdf docx xlsx pptx doc xls txt md csv png jpg jpeg webp gif mp4 mkv mp3 wav zip rar 7z exe msi py js sqlite".split()


_NUM = r"(?:[0-9]{1,4}|[零〇一二两三四五六七八九十百千万]+)"
_DIGITS = dict(zip("零〇一二两三四五六七八九", (0, 0, 1, 2, 2, 3, 4, 5, 6, 7, 8, 9)))
_UNITS = {"十": 10, "百": 100, "千": 1000, "万": 10000}


def _number(value):
    if value.isdecimal():
        return int(value)
    total = section = digit = 0
    for character in value:
        if character in _DIGITS:
            digit = _DIGITS[character]
        elif character == "万":
            total += (section + digit or 1) * 10000
            section = digit = 0
        else:
            section += (digit or 1) * _UNITS[character]
            digit = 0
    return total + section + digit


def _cutoff(now, count, unit):
    if unit in {"月", "年"}:
        elapsed = count * (12 if unit == "年" else 1)
        year, month = divmod(max(12, now.year * 12 + now.month - 1 - elapsed), 12)
        return now.replace(year=year, month=month + 1, day=min(now.day, monthrange(year, month + 1)[1]))
    return now - timedelta(days=count * (7 if unit in {"周", "星期"} else 1))


def interpret(message: str, *, current: Path, home: Path | None = None,
              now: datetime | None = None, local_model: Callable[[str], object] | None = None) -> Intent:
    """The optional adapter sees only the typed command, never files or results."""
    message = message.strip()
    if not message or len(message) > 2000:
        raise ValueError("请输入 1–2000 个字符。")
    now = now or datetime.now()
    home = home or Path.home()
    lower = message.lower()
    directory = home / "Downloads" if "下载" in message or "downloads" in lower else (
        current if re.search(r"当前|此目录|这个文件夹|本文件夹|\bhere\b", message, re.I) else None)
    explicit = re.search(r'目录\s*[：:]\s*["“]([^"”]+)["”]', message)
    if explicit:
        candidate = Path(explicit[1])
        if not candidate.is_absolute():
            raise ValueError("目录限定必须使用绝对路径。")
        directory = candidate
    scope = {"directory": str(directory)} if directory is not None else {}
    if _RESERVED.search(message):
        return Intent("blocked", "助手不会删除、覆盖、移动或执行命令。请在文件列表审阅后手动操作。")
    if re.search(r"重复|相同文件|duplicate", message, re.I):
        note = "默认按完整 SHA-256 查找完全相同的文件，不做图片视觉相似度判断。"
        return Intent("duplicates", "打开重复文件扫描；不会删除文件", filters={"directory": str(directory or current)}, notice=note)
    if re.search(r"磁盘|空间不足|占用|disk usage", message, re.I) and not re.search(r"最大", message):
        return Intent("disk", "分析目录空间", filters={"directory": str(directory or current)})
    if re.search(r"整理|分类|organize|categorize", message, re.I):
        return Intent("organize", "预览分类方案；不会创建目录或移动文件",
                      filters={"directory": str(directory or current)})
    words = re.search(r'(?:包含|containing)\s*[“"「]([^”"」]+)[”"」]', message, re.I)
    if not words:
        words = re.search(r'(?:包含|containing)\s*([^\s的，。]+)(?:的文档|$)', message, re.I)
    if words:
        return Intent("content", "搜索已索引的纯文本文件内容", filters=scope, content=words[1],
                      notice="最多检查 3000 个已索引的纯文本文件，每个最多读取 256 KiB；不发送内容。")
    filters = {**scope}
    extension = next((ext for ext in _EXTS if re.search(r"(?<![a-z0-9])\.?" + re.escape(ext) + r"(?![a-z0-9])", lower)), None)
    if extension:
        filters["ext"] = extension
    if re.search(r"安装包|安装程序|installer", message, re.I) and not extension:
        return Intent("installers", "查找安装包（EXE、MSI、MSIX 等）", filters=scope)
    labels = [extension.upper()] if extension else []
    if not extension and re.search(r"照片|图片|图像|photos?|images?", message, re.I):
        filters["kind"] = "图片"
        labels.append("图片")
    period = re.search(rf"(?<![0-9])({_NUM})\s*个?\s*(月|天|周|星期|年)", message)
    note = ""
    if period:
        count = min(3650, max(1, _number(period[1])))
        cutoff = _cutoff(now, count, period[2]).timestamp()
        older = bool(re.search(r"没|未|之前|以上|older", message, re.I))
        filters["modified_before" if older else "modified_after"] = cutoff
        unit = " 个月" if period[2] == "月" else f" {period[2]}"
        labels.append(f"{count}{unit}以前" if older else f"最近 {count}{unit}")
        if re.search(r"使用|访问|打开", message):
            note = "日期按文件修改时间计算。访问历史未知。"
    largest = re.search(r"最大|largest", message, re.I)
    amount_source = message if period is None else message[:period.start()] + " " + message[period.end():]
    amount = re.search(rf"(?:前|top\s*)\s*({_NUM})|({_NUM})\s*(?:个|张|份|条|项)", amount_source, re.I)
    if not amount and largest and not re.search(r"[\"“「]", amount_source):
        amount = re.search(r"\b([0-9]{1,4})\b", amount_source)
    if largest:
        filters.setdefault("kind", "file")
        filters.update(sort="size", descending=True)
        labels.append("按大小降序")
    if amount or largest:
        count = _number(next(value for value in amount.groups() if value is not None)) if amount else 100
        filters["limit"] = min(500, max(1, count))
        labels.append(f"前 {filters['limit']} 个")
    keyword = re.search(r'[“"「]([^”"」]+)[”"」]', message)
    if keyword and explicit is None:
        labels.insert(0, "按名称匹配")
        return Intent("query", " · ".join(labels), query=keyword[1], filters=filters, notice=note)
    if filters:
        return Intent("query", " · ".join(labels) or "按路径和类型筛选索引", filters=filters, notice=note)
    if local_model is not None:
        value = local_model(message)
        # Only harmless literal filename search is accepted from a model.
        if isinstance(value, dict) and set(value) == {"name"} and isinstance(value["name"], str):
            name = value["name"].strip()
            if 0 < len(name) <= 300:
                return Intent("query", "本地模型建议的名称查询", query=name)
        raise ValueError("本地模型未返回允许的名称查询。")
    query = re.sub(r"^(?:帮我|请)?\s*(?:找出|找到|找一下|查找|搜索|find|search)\s*", "", message, flags=re.I)
    query = re.sub(r"^(?:电脑里|所有)", "", query).strip()
    return Intent("query", "按文件名搜索", query=query)


def search_content(index, intent, *, cancelled=lambda: False):
    needle = intent.content.casefold()
    matches = []
    inspected = 0
    max_candidates, page, cap = 3000, 250, 256 * 1024
    for offset in range(0, max_candidates, page):
        if cancelled():
            break
        rows = index.search(**intent.filters, kind="file", ext=_TEXT_EXTENSIONS, limit=page, offset=offset)
        if not rows:
            break
        for row in rows:
            if cancelled():
                return matches, inspected
            path = Path(row["path"])
            if path.suffix.casefold() not in _TEXT:
                continue
            try:
                # No links, junctions or special files (including changed index entries).
                chain = [path, *path.parents]
                stats = [p.lstat() for p in chain]
                if not stat.S_ISREG(stats[0].st_mode) or any(stat.S_ISLNK(s.st_mode) or getattr(s, "st_file_attributes", 0) & 0x400 for s in stats):
                    continue
                flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
                with os.fdopen(os.open(path, flags), "rb") as file:
                    live = os.fstat(file.fileno())
                    if not stat.S_ISREG(live.st_mode) or not os.path.samestat(live, stats[0]):
                        continue
                    raw = file.read(cap)
                inspected += 1
                enc = "utf-16" if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8-sig"
                decoded = raw.decode(enc, errors="replace")
                if needle in decoded.casefold():
                    matches.append(row)
                    if len(matches) >= 250:
                        return matches, inspected
            except OSError:
                continue
        if len(rows) < page:
            break
    return matches, inspected
