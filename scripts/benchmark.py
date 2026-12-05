"""Create isolated real-file test fixtures and report measured elapsed times."""
from argparse import ArgumentParser
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
import json
import shutil
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from wise.disk import analyze, find_duplicates
from wise.index import Index


def main():
    args = ArgumentParser()
    args.add_argument("--files", type=int, default=10000, help="1..1,000,000 empty files")
    args.add_argument("--parent", type=Path, help="Existing output drive/folder (temporary child only)")
    args.add_argument("--disk", action="store_true", help="Also measure disk analysis and SHA-256 duplicates")
    opts = args.parse_args()
    if not 1 <= opts.files <= 1_000_000:
        args.error("files outside range")
    parent = opts.parent.resolve(strict=True) if opts.parent else None
    if parent and shutil.disk_usage(parent).free < 2 * 1024**3 and opts.files > 100000:
        args.error("need at least 2 GiB of free space for this fixture")
    with TemporaryDirectory(prefix="wise-benchmark-", dir=parent) as temp:
        base = Path(temp)
        fixture = base / "fixture"
        fixture.mkdir()
        start = perf_counter()
        for i in range(opts.files):
            if i % 1000 == 0:
                folder = fixture / f"资料-{i//1000:04d}"
                folder.mkdir()
            (folder / f"bench-report-{i:07d}.txt").touch()
        timing = dict(files=opts.files, fixture_seconds=perf_counter()-start)
        index = Index(base / "index.sqlite3")
        start = perf_counter()
        indexed = index.scan(fixture)
        timing["index_seconds"] = perf_counter()-start
        timing["entries"] = indexed["count"]
        start = perf_counter()
        found = index.search(f"bench-report-{opts.files-1:07d}.txt")
        timing["precise_search_ms"] = (perf_counter()-start)*1000
        if len(found) != 1:
            raise RuntimeError("The fixture's exact filename was not found")
        timing["database_bytes"] = sum(p.stat().st_size for p in base.glob("index.sqlite3*"))
        if opts.disk:
            start = perf_counter()
            analyze(fixture)
            timing["disk_analysis_seconds"] = perf_counter()-start
            start = perf_counter()
            find_duplicates(fixture)
            timing["duplication_seconds"] = perf_counter()-start
        print(json.dumps(timing, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
