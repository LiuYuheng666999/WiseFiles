"""Stage a Windows x64 runtime on Linux/Windows; no Wine or host install required."""
from __future__ import annotations

import argparse
import hashlib
from pathlib import Path, PurePosixPath
import re
from runpy import run_path
import shutil
import struct
import subprocess
import sys
from urllib.request import urlopen
from zipfile import ZipFile, ZIP_DEFLATED

ROOT = Path(__file__).resolve().parents[1]
PRODUCT = run_path(str(ROOT / "wise" / "__init__.py"))
VERSION = PRODUCT["__version__"]
DISPLAY_NAME = PRODUCT["DISPLAY_NAME"]
PYTHON_VERSION = "3.13.17"
PYTHON_DIGEST = "9e35319bffedab8b36ad44d8f377cb4f1733bcec257a0b6d04d94f01486ddb38"


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def checked_archive(path, expected):
    if digest(path) != expected:
        raise ValueError(f"SHA-256 mismatch: {path.name}")


def extract(source, destination):
    with ZipFile(source) as z:
        for entry in z.infolist():
            name = PurePosixPath(entry.filename)
            if name.is_absolute() or "\\" in entry.filename or ":" in entry.filename or ".." in name.parts:
                raise ValueError(f"Unsafe archive path: {entry.filename}")
            if name.parts[0].endswith(".data"):
                # Only pywin32's standalone administration scripts occur here.
                if name.parts[1:2] != ("scripts",):
                    raise ValueError(f"Unexpected wheel data path: {entry.filename}")
                continue
            z.extract(entry, destination)


def x64_pe(path):
    with path.open("rb") as f:
        if f.read(2) != b"MZ":
            return False
        f.seek(0x3c)
        f.seek(struct.unpack("<I", f.read(4))[0])
        return f.read(6) == b"PE\x00\x00\x64\x86"


def win_uninstall_manifest(stage, manifest):
    lines = ["; Generated from the exact staged runtime: never recursively delete user data."]
    for path in sorted(p for p in stage.rglob("*") if p.is_file()):
        rel = str(path.relative_to(stage)).replace("/", "\\")
        if any(c in rel for c in ('"', "\n", "\r", "$")):
            raise ValueError(f"Unsafe NSIS path {rel}")
        lines.append(f'Delete "$INSTDIR\\{rel}"')
    for path in sorted((p for p in stage.rglob("*") if p.is_dir()),
                       key=lambda p: (-len(p.parts), str(p))):
        rel = str(path.relative_to(stage)).replace("/", "\\")
        lines.append(f'RMDir "$INSTDIR\\{rel}"')
    manifest.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output-root", type=Path, default=ROOT,
                        help="Parent of the build/ and artifacts/ output directories")
    parser.add_argument("--no-download", action="store_true", help="Use archives already in build/")
    parser.add_argument("--makensis", help="Optional path to the NSIS compiler")
    args = parser.parse_args()
    output_root = args.output_root.resolve()
    build = output_root / "build"
    artifacts = output_root / "artifacts"
    wheel_dir = build / "wheels"
    stage = build / "win-stage"
    manifest = build / "windows-uninstall-files.nsh"
    if stage.exists():
        raise FileExistsError(f"Rename or remove the previous staging directory before rebuilding: {stage}")
    wheel_dir.mkdir(parents=True, exist_ok=True)
    artifacts.mkdir(parents=True, exist_ok=True)
    locked = dict()
    for line in (ROOT / "scripts/windows-wheels.txt").read_text().splitlines():
        m = re.fullmatch(r"([A-Za-z0-9_]+)==([\d.]+) --hash=sha256:([0-9a-f]{64})", line)
        if not m:
            raise ValueError(f"Invalid wheel lock: {line}")
        locked[(m[1].casefold(),m[2])] = m[3]
    if not args.no_download:
        subprocess.run([sys.executable,"-m","pip","download","--require-hashes","--only-binary=:all:",
            "--platform","win_amd64","--implementation","cp","--python-version","3.13","--abi","cp313",
            "-d",str(wheel_dir),"-r",str(ROOT/"scripts/windows-wheels.txt")],check=True)
    embed = build / "python-embed.zip"
    if not embed.exists() and not args.no_download:
        url = f"https://www.python.org/ftp/python/{PYTHON_VERSION}/python-{PYTHON_VERSION}-embed-amd64.zip"
        with urlopen(url,timeout=60) as source, embed.open("xb") as target:
            shutil.copyfileobj(source,target)
    checked_archive(embed,PYTHON_DIGEST)

    runtime = stage / "runtime"
    runtime.mkdir(parents=True)
    extract(embed,runtime)
    wheels = {}
    for wheel in wheel_dir.glob("*.whl"):
        pieces = wheel.stem.split("-")
        key = (pieces[0].lower(),pieces[1])
        if key in locked and digest(wheel) == locked[key]:
            wheels[key] = wheel
    if set(wheels) != set(locked):
        raise FileNotFoundError(f"Missing or invalid wheels: {sorted(set(locked)-set(wheels))}")
    site = runtime / "Lib/site-packages"
    site.mkdir(parents=True)
    for wheel in wheels.values():
        extract(wheel,site)
    pth = runtime / "python313._pth"
    pth.write_text("python313.zip\n.\n..\nimport site\n", encoding="ascii")
    for exe in (runtime / "python.exe",runtime / "pythonw.exe",
                site / "PySide6/plugins/platforms/qwindows.dll"):
        if not x64_pe(exe):
            raise ValueError(f"Not a Windows AMD64 PE: {exe.name}")
    for p in site.rglob("*.pyd"):
        if not x64_pe(p):
            raise ValueError(f"Not a Windows AMD64 extension: {p.name}")
    shutil.copytree(ROOT / "wise", stage / "wise", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    shutil.copytree(ROOT / "licenses", stage / "licenses")
    for filename in ("run.py", "README.md", "THIRD_PARTY.md", "LICENSE"):
        shutil.copy2(ROOT / filename, stage / filename)
    shutil.copytree(ROOT / "docs", stage / "docs")
    (stage / "Start-WiseFiles.cmd").write_bytes(
        b'@echo off\r\nstart "" "%~dp0runtime\\pythonw.exe" -B "%~dp0run.py" --home "%~dp0Data"\r\n')
    (stage / "Smoke-Test.cmd").write_bytes(
        b'@echo off\r\n"%~dp0runtime\\python.exe" -B "%~dp0run.py" --home "%TEMP%\\WiseFilesSmoke-%RANDOM%-%RANDOM%" --smoke-test\r\nexit /b %errorlevel%\r\n')
    win_uninstall_manifest(stage, manifest)

    portable = artifacts / f"{DISPLAY_NAME}-{VERSION}-Windows-x64-Portable.zip"
    with ZipFile(portable, "x", ZIP_DEFLATED, compresslevel=4) as z:
        for p in sorted(stage.rglob("*")):
            if p.is_file():
                z.write(p,(Path("WiseFiles")/p.relative_to(stage)).as_posix())
    with ZipFile(portable) as z:
        if bad := z.testzip():
            raise ValueError(f"Corrupt ZIP member: {bad}")
    print(f"{portable.name}: {portable.stat().st_size:,} bytes, SHA-256 {digest(portable)}", flush=True)

    if args.makensis:
        option = "/V2" if sys.platform == "win32" else "-V2"
        define = "/D" if sys.platform == "win32" else "-D"
        raw_setup = artifacts / f"WiseFiles-{VERSION}-Windows-x64-Setup.exe"
        setup = artifacts / f"{DISPLAY_NAME}-{VERSION}-Windows-x64-Setup.exe"
        if setup.exists() or raw_setup.exists():
            raise FileExistsError(f"Will not overwrite an existing installer in {artifacts}")
        subprocess.run([args.makensis, option, f"{define}WISEFILES_VERSION={VERSION}",
                        f"{define}WISEFILES_STAGE={stage}", f"{define}WISEFILES_MANIFEST={manifest}",
                        f"{define}WISEFILES_SETUP={raw_setup}",
                        str(ROOT / "scripts/windows-package.nsi")], cwd=ROOT / "scripts", check=True)
        with raw_setup.open("rb") as f:
            if f.read(2) != b"MZ":
                raise ValueError("NSIS did not create a Windows executable")
        raw_setup.rename(setup)
        print(f"{setup.name}: {setup.stat().st_size:,} bytes, SHA-256 {digest(setup)}", flush=True)


if __name__ == "__main__":
    main()
