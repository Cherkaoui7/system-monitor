import os
import shutil
import subprocess
import sys
import tempfile
import tkinter as tk
from tkinter import ttk
import winreg
from pathlib import Path

APP_NAME = "System Monitor"
EXE_NAME = "SystemMonitor.exe"
UNINSTALL_REG_KEY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\SystemMonitor"
RUN_REG_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE_NAME = "SystemMonitor"


def _desktop_dir() -> Path:
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
        ) as key:
            raw, _ = winreg.QueryValueEx(key, "Desktop")
            return Path(os.path.expandvars(raw))
    except OSError:
        return Path.home() / "Desktop"


def _start_menu_dir() -> Path:
    return (
        Path(os.environ.get("APPDATA", str(Path.home() / "AppData" / "Roaming")))
        / "Microsoft"
        / "Windows"
        / "Start Menu"
        / "Programs"
    )


def _data_dir() -> Path:
    return (
        Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
        / "SystemMonitor"
    )


def _stop_running_app():
    if os.name != "nt":
        return
    subprocess.run(
        ["taskkill", "/F", "/IM", EXE_NAME],
        capture_output=True,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )


def _delete_reg_value(subkey: str, name: str):
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, name)
    except OSError:
        pass


def _delete_reg_key(subkey: str):
    try:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, subkey)
    except OSError:
        pass


def perform_uninstall(install_dir: Path, purge_data: bool = False):
    """Remove System Monitor binaries, shortcuts, registry entries, and optional user data."""
    _stop_running_app()

    for shortcut in (
        _desktop_dir() / f"{APP_NAME}.lnk",
        _start_menu_dir() / f"{APP_NAME}.lnk",
    ):
        try:
            shortcut.unlink(missing_ok=True)
        except OSError:
            pass

    _delete_reg_value(RUN_REG_KEY, RUN_VALUE_NAME)
    _delete_reg_key(UNINSTALL_REG_KEY)

    app_exe = install_dir / EXE_NAME
    try:
        app_exe.unlink(missing_ok=True)
    except OSError:
        pass

    if purge_data:
        shutil.rmtree(_data_dir(), ignore_errors=True)

    # Schedule self-removal when running as frozen Uninstall.exe
    if getattr(sys, "frozen", False):
        self_exe = Path(sys.executable)
        if self_exe.parent.resolve() == install_dir.resolve():
            rm_dir_line = (
                f'    rmdir /s /q "{install_dir}" >nul 2>&1\n'
                if install_dir.name == APP_NAME
                else ""
            )
            with tempfile.NamedTemporaryFile(
                "w", suffix=".bat", delete=False, encoding="utf-8"
            ) as bat:
                bat.write(
                    "@echo off\n"
                    "for /L %%i in (1,1,12) do (\n"
                    "  ping 127.0.0.1 -n 2 >nul\n"
                    f'  del /f /q "{self_exe}" >nul 2>&1\n'
                    f'  if not exist "{self_exe}" (\n'
                    f"{rm_dir_line}"
                    '    del /f /q "%~f0" >nul 2>&1\n'
                    "    exit /b 0\n"
                    "  )\n"
                    ")\n"
                )
                bat_path = bat.name
            subprocess.Popen(
                ["cmd.exe", "/c", bat_path],
                cwd=os.environ.get("TEMP", str(Path.home())),
                creationflags=subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS,
                close_fds=True,
            )


def run_gui(install_dir: Path):
    root = tk.Tk()
    root.title(f"Uninstall {APP_NAME}")
    root.geometry("430x230")
    root.resizable(False, False)
    root.configure(bg="#0d1526")

    style = ttk.Style()
    style.theme_use("clam")
    style.configure("TFrame", background="#0d1526")
    style.configure("TLabel", background="#0d1526", foreground="#eef3ff", font=("Segoe UI", 10))
    style.configure("Title.TLabel", font=("Segoe UI", 13, "bold"))
    style.configure("TCheckbutton", background="#0d1526", foreground="#c9d5ea", font=("Segoe UI", 9))

    frame = ttk.Frame(root, padding=20)
    frame.pack(fill="both", expand=True)

    ttk.Label(frame, text=f"Uninstall {APP_NAME}", style="Title.TLabel").pack(anchor="w")
    ttk.Label(
        frame,
        text=f"Install folder:\n{install_dir}",
        foreground="#8fa0bd",
    ).pack(anchor="w", pady=(8, 12))

    purge_var = tk.BooleanVar(value=False)
    ttk.Checkbutton(
        frame,
        text="Also delete saved history logs & sessions",
        variable=purge_var,
    ).pack(anchor="w", pady=(0, 18))

    status_var = tk.StringVar(value="")
    ttk.Label(frame, textvariable=status_var, foreground="#6da8ff").pack(anchor="w")

    btns = ttk.Frame(frame)
    btns.pack(fill="x", side="bottom")

    def on_uninstall():
        uninstall_btn.configure(state="disabled")
        status_var.set("Removing files and shortcuts...")
        root.update_idletasks()
        perform_uninstall(install_dir, purge_data=purge_var.get())
        status_var.set("Uninstall complete.")
        cancel_btn.configure(text="Close")

    cancel_btn = tk.Button(
        btns,
        text="Cancel",
        command=root.destroy,
        bg="#1b2740",
        fg="#eef3ff",
        relief="flat",
        padx=14,
        pady=6,
    )
    cancel_btn.pack(side="right", padx=(8, 0))

    uninstall_btn = tk.Button(
        btns,
        text="Uninstall",
        command=on_uninstall,
        bg="#6e2330",
        fg="#ffd9dd",
        relief="flat",
        padx=14,
        pady=6,
    )
    uninstall_btn.pack(side="right")

    root.mainloop()


def main():
    args = sys.argv[1:]
    install_dir = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
    for arg in args:
        if arg.startswith("--dir="):
            install_dir = Path(arg.split("=", 1)[1]).expanduser()

    silent = "/S" in args or "--silent" in args
    purge_data = "--purge-data" in args
    if silent:
        perform_uninstall(install_dir, purge_data=purge_data)
    else:
        run_gui(install_dir)


if __name__ == "__main__":
    main()
