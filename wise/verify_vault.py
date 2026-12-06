"""Verify one backup version without restoring or modifying it."""
import argparse
from contextlib import closing
from dataclasses import dataclass
import hashlib
from pathlib import Path
import re
import sqlite3

from . import block_archive as archive
from .disk import _check


@dataclass(frozen=True)
class VerifiedVersion:
    files: int
    blocks: int
    logical_bytes: int


def verify_version(library, version, *, cancel=None, progress=None):
    _check(cancel)
    if not isinstance(version, str) or not re.fullmatch(r"[a-f0-9]{32}", version):
        raise ValueError("备份版本编号无效。")
    path = Path(library).absolute()
    if path.suffix.casefold() != archive.EXTENSION:
        raise ValueError("请选择 .wisevault 分块备份库。")
    path = archive._plain_file(path)
    files = blocks = total = 0
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=3)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN")
        app_id, = db.execute("PRAGMA application_id").fetchone()
        format_ver, = db.execute("PRAGMA user_version").fetchone()
        if (app_id, format_ver) != (archive._APPLICATION_ID, archive._FORMAT):
            raise ValueError("备份库格式不匹配。")
        if not db.execute("SELECT 1 FROM versions WHERE id=?", (version,)).fetchone():
            raise ValueError("找不到这个备份版本。")
        for name, size, digest in db.execute("""
            SELECT CASE WHEN typeof(name)='text' AND length(CAST(name AS BLOB))<=1020
                        THEN name END,
                   CASE WHEN typeof(size)='integer' THEN size END,
                   CASE WHEN typeof(digest)='blob' AND length(digest)=32 THEN digest END
              FROM files WHERE version=? ORDER BY name""", (version,)):
            _check(cancel)
            archive._filename(name)
            if type(size) is not int or size < 0 or not isinstance(digest, bytes):
                raise ValueError(f"文件清单损坏：{name}")
            count = 0
            checksum = hashlib.sha256()
            for expected, (ordinal, key, length, codec, payload) in enumerate(db.execute("""
                SELECT CASE WHEN typeof(f.ordinal)='integer' THEN f.ordinal END,
                       CASE WHEN typeof(f.digest)='blob' AND length(f.digest)=32 THEN f.digest END,
                       CASE WHEN typeof(b.raw_size)='integer' THEN b.raw_size END,
                       CASE WHEN typeof(b.codec)='integer' THEN b.codec END,
                       CASE WHEN typeof(b.payload)='blob' THEN
                            CASE WHEN length(b.payload)<=? THEN b.payload END END
                FROM file_blocks f LEFT JOIN blocks b ON b.digest=f.digest
                WHERE f.version=? AND f.name=? ORDER BY f.ordinal""",
                (archive._MAX, version, name))):
                _check(cancel)
                if ordinal != expected:
                    raise ValueError(f"备份块顺序错误：{name}")
                try:
                    raw = archive._decode(key, length, codec, payload)
                except ValueError as exc:
                    raise ValueError(f"备份块无法验证：{name}（第 {expected + 1} 块）") from exc
                count += len(raw)
                if count > size:
                    raise ValueError(f"备份数据超出清单大小：{name}")
                checksum.update(raw)
                blocks += 1
                if progress:
                    progress(total + count)
            if count != size or checksum.digest() != digest:
                raise ValueError(f"整文件校验失败：{name}")
            total += count
            files += 1
        _check(cancel)
        if not files:
            raise ValueError("此版本没有文件记录。")
    return VerifiedVersion(files, blocks, total)


def main(argv=None):
    parser = argparse.ArgumentParser(description="验证一个备份版本，不还原文件、不修改备份库")
    parser.add_argument("library")
    parser.add_argument("version")
    args = parser.parse_args(argv)
    try:
        result = verify_version(args.library, args.version)
    except (OSError, sqlite3.Error, ValueError) as exc:
        parser.exit(1, f"验证未通过：{exc}\n")
    print(f"验证通过：{result.files:,} 个文件，共 {result.logical_bytes:,} 字节。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
