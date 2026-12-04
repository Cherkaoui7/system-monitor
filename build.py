import os
import shutil
import subprocess
import sys
from pathlib import Path

from generate_icon import create_icon

ROOT = Path(__file__).resolve().parent
DIST = ROOT / "dist"
BUILD = ROOT / "build"


def _write_pe_in_place(exe_path: str, data: bytearray | bytes):
    try:
        with open(exe_path, "wb") as fp:
            fp.write(data)
    except OSError:
        with open(exe_path, "r+b") as fp:
            fp.seek(0)
            fp.write(data)
            fp.truncate()


def _run_pyinstaller_worker(pyi_args: list[str]):
    import pefile
    import PyInstaller.__main__ as pyi_main
    from PyInstaller.utils.win32 import winutils

    def _safe_set_timestamp(exe_path, timestamp):
        with pefile.PE(exe_path, fast_load=True) as pe:
            pe.full_load()
            ts = int(timestamp)
            pe.FILE_HEADER.TimeDateStamp = ts
            for entry in getattr(pe, "DIRECTORY_ENTRY_DEBUG", []):
                if entry.struct.TimeDateStamp:
                    entry.struct.TimeDateStamp = ts
            data = pe.write()
        _write_pe_in_place(exe_path, data)

    def _safe_update_checksum(exe_path):
        checksum = winutils.compute_exe_pe_checksum(exe_path)
        with pefile.PE(exe_path, fast_load=True) as pe:
            pe.OPTIONAL_HEADER.CheckSum = checksum
            data = pe.write()
        _write_pe_in_place(exe_path, data)

    if os.name == "nt":
        winutils.set_exe_build_timestamp = _safe_set_timestamp
        winutils.update_exe_pe_checksum = _safe_update_checksum

    pyi_main.run(["--noconfirm", "--clean", *pyi_args])


def run_pyinstaller(args: list[str]):
    cmd = [sys.executable, str(Path(__file__).resolve()), "--pyi", *args]
    print("Running PyInstaller:", " ".join(args))
    subprocess.run(cmd, cwd=ROOT, check=True)


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "--pyi":
        _run_pyinstaller_worker(sys.argv[2:])
        return

    icon_path = ROOT / "app.ico"
    create_icon(icon_path)

    shutil.rmtree(BUILD, ignore_errors=True)
    shutil.rmtree(DIST, ignore_errors=True)

    # 1. Standalone desktop application (.exe)
    run_pyinstaller([
        "--onefile",
        "--windowed",
        "--name", "SystemMonitor",
        "--icon", str(icon_path),
        "--add-data", f"{ROOT / 'dashboard.html'};.",
        "--add-data", f"{icon_path};.",
        "--hidden-import", "webview",
        "--hidden-import", "clr",
        "--hidden-import", "clr_loader",
        "--hidden-import", "pythonnet",
        "--hidden-import", "pystray._win32",
        "--hidden-import", "speedtest",
        str(ROOT / "desktop_app.py"),
    ])

    # 2. Dedicated uninstaller (.exe)
    run_pyinstaller([
        "--onefile",
        "--windowed",
        "--name", "Uninstall",
        "--icon", str(icon_path),
        "--exclude-module", "psutil",
        "--exclude-module", "webview",
        "--exclude-module", "PIL",
        "--exclude-module", "speedtest",
        str(ROOT / "uninstaller.py"),
    ])

    # 3. Windows Setup Installer (.exe) bundling SystemMonitor.exe + Uninstall.exe
    run_pyinstaller([
        "--onefile",
        "--windowed",
        "--name", "SystemMonitorSetup",
        "--icon", str(icon_path),
        "--add-data", f"{DIST / 'SystemMonitor.exe'};.",
        "--add-data", f"{DIST / 'Uninstall.exe'};.",
        "--add-data", f"{icon_path};.",
        "--exclude-module", "psutil",
        "--exclude-module", "webview",
        "--exclude-module", "PIL",
        "--exclude-module", "speedtest",
        str(ROOT / "installer.py"),
    ])

    # Clean intermediate PyInstaller artifacts
    shutil.rmtree(BUILD, ignore_errors=True)
    for spec in ROOT.glob("*.spec"):
        spec.unlink(missing_ok=True)
    (DIST / "Uninstall.exe").unlink(missing_ok=True)

    print("\nBuild complete:")
    for exe in sorted(DIST.glob("*.exe")):
        mb = exe.stat().st_size / 1_048_576
        print(f" - {exe} ({mb:.1f} MB)")


if __name__ == "__main__":
    main()
