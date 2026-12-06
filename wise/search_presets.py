"""Validate local, explicitly saved index-search filters."""
from datetime import datetime
from pathlib import Path
import re

MAX_PRESETS = 24
CATEGORIES = ("", "document", "image", "video", "audio", "archive", "program",
              "code", "database", "installer", "temporary", "unknown")
_FIELDS = ("min_size", "max_size", "modified_after", "modified_before",
           "created_after", "created_before")


def folder_names(value):
    if not isinstance(value, str) or len(value) > 512:
        raise ValueError("排除目录名总长不能超过 512 个字符。")
    names = tuple(dict.fromkeys(x.strip() for x in re.split(r"[,，]", value) if x.strip()))
    if len(names) > 16 or any(x in (".", "..") or len(x) > 100 or
            any(c in x for c in '/\\:*?"<>|') or any(ord(c) < 32 for c in x) for x in names):
        raise ValueError("请输入最多 16 个完整文件夹名，用逗号分隔；不要填路径或通配符。")
    return names


def advanced_filters(inputs, category=""):
    if category not in CATEGORIES:
        raise ValueError("分类无效。")
    out = {}
    for key in _FIELDS:
        value = inputs.get(key, "")
        if not isinstance(value, str) or len(value) > 32:
            raise ValueError("筛选值无效。")
        value = value.strip()
        if not value:
            continue
        result = int(value) if "size" in key else datetime.strptime(value, "%Y-%m-%d").timestamp()
        if "size" in key and not 0 <= result <= 2**63-1:
            raise ValueError("文件大小超出有效范围。")
        out[key] = result
        out[key+"_input"] = value
    if out.get("min_size", 0) > out.get("max_size", 2**63-1):
        raise ValueError("最小大小不能大于最大大小。")
    for kind in ("modified", "created"):
        lo, hi = out.get(kind+"_after"), out.get(kind+"_before")
        if lo is not None and hi is not None and lo >= hi:
            raise ValueError("截止日期必须晚于起始日期。")
    names = folder_names(inputs.get("exclude_folders", ""))
    if names:
        out["exclude_folders"] = ", ".join(names)
        out["exclude_folders_input"] = out["exclude_folders"]
    if category:
        out["kind"] = category
    return out


def preset(name, *, query="", ext="", directory="", kind=0, sort=0,
           descending=False, inputs=None, category="", recency=0):
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 40:
        raise ValueError("常用搜索名称须为 1 至 40 个字符。")
    if any(not isinstance(v, str) or len(v) > maximum or "\0" in v for v, maximum in
           ((query, 1024), (ext, 256), (directory, 32767))):
        raise ValueError("搜索条件过长或无效。")
    if directory and not Path(directory).is_absolute():
        raise ValueError("目录筛选需要绝对路径。")
    if (type(kind) is not int or not 0 <= kind < 3 or
            type(sort) is not int or not 0 <= sort < 5 or
            type(descending) is not bool or type(recency) is not int or recency not in (0,7,30)):
        raise ValueError("搜索选项无效。")
    if inputs is not None and not isinstance(inputs, dict):
        raise ValueError("高级筛选无效。")
    parsed = advanced_filters(inputs or {}, category)
    return dict(name=name.strip(), query=query, ext=ext, directory=directory, kind=kind,
                sort=sort, descending=descending, recency=recency, category=category,
                inputs={k: parsed[k+"_input"] for k in (*_FIELDS,"exclude_folders") if k+"_input" in parsed})


def presets(items):
    checked = {}
    for item in items[:MAX_PRESETS]:
        if not isinstance(item, dict):
            continue
        try:
            valid = preset(**item)
        except (TypeError, ValueError, OverflowError, OSError):
            continue
        checked.setdefault(valid["name"].casefold(), valid)
    return list(checked.values())
