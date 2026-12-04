import os
import shutil
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import filedialog, ttk
import winreg
from pathlib import Path

APP_NAME = "System Monitor"
APP_VERSION = "2.0.0"
PUBLISHER = "System Monitor"
EXE_NAME = "SystemMonitor.exe"
UNINSTALL_EXE_NAME = "Uninstall.exe"
UNINSTALL_REG_KEY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\SystemMonitor"
RUN_REG_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE_NAME = "SystemMonitor"

ASSET_ROOT = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))


def _default_install_dir() -> Path:
    local_app = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
    return local_app / "Programs" / APP_NAME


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


def _create_shortcut(lnk_path: Path, target_exe: Path, work_dir: Path, icon_path: Path):
    lnk_path.parent.mkdir(parents=True, exist_ok=True)
    ps_script = (
        "$ws = New-Object -ComObject WScript.Shell; "
        f"$sc = $ws.CreateShortcut('{str(lnk_path).replace(chr(39), chr(39)*2)}'); "
        f"$sc.TargetPath = '{str(target_exe).replace(chr(39), chr(39)*2)}'; "
        f"$sc.WorkingDirectory = '{str(work_dir).replace(chr(39), chr(39)*2)}'; "
        f"$sc.IconLocation = '{str(icon_path).replace(chr(39), chr(39)*2)},0'; "
        "$sc.Description = 'Real-time system & process telemetry monitor'; "
        "$sc.Save()"
    )
    subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-WindowStyle",
            "Hidden",
            "-Command",
            ps_script,
        ],
        check=True,
        capture_output=True,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )


def _stop_running_app():
    if os.name != "nt":
        return
    subprocess.run(
        ["taskkill", "/F", "/IM", EXE_NAME],
        capture_output=True,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )


def _source_file(filename: str) -> Path:
    direct = ASSET_ROOT / filename
    if direct.exists():
        return direct
    dist_fallback = Path(__file__).resolve().parent / "dist" / filename
    if dist_fallback.exists():
        return dist_fallback
    raise FileNotFoundError(f"Bundled setup asset missing: {filename}")


def install_app(
    target_dir: Path,
    create_start_menu: bool = True,
    create_desktop: bool = True,
    autostart: bool = False,
    progress_cb=None,
):
    """Install System Monitor binaries, shortcuts, and Windows Uninstall metadata."""
    if progress_cb:
        progress_cb(10, "Stopping any running instance...")
    _stop_running_app()

    target_dir.mkdir(parents=True, exist_ok=True)
    src_app = _source_file(EXE_NAME)
    src_uninst = _source_file(UNINSTALL_EXE_NAME)
    src_icon = _source_file("app.ico")

    if progress_cb:
        progress_cb(35, f"Copying {EXE_NAME}...")
    dst_app = target_dir / EXE_NAME
    shutil.copy2(src_app, dst_app)

    if progress_cb:
        progress_cb(60, f"Copying {UNINSTALL_EXE_NAME}...")
    dst_uninst = target_dir / UNINSTALL_EXE_NAME
    shutil.copy2(src_uninst, dst_uninst)

    if progress_cb:
        progress_cb(75, "Creating shortcuts...")
    if create_start_menu:
        _create_shortcut(_start_menu_dir() / f"{APP_NAME}.lnk", dst_app, target_dir, dst_app)
    if create_desktop:
        _create_shortcut(_desktop_dir() / f"{APP_NAME}.lnk", dst_app, target_dir, dst_app)

    if progress_cb:
        progress_cb(88, "Registering application...")
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_REG_KEY) as key:
        if autostart:
            winreg.SetValueEx(key, RUN_VALUE_NAME, 0, winreg.REG_SZ, f'"{dst_app}"')
        else:
            try:
                winreg.DeleteValue(key, RUN_VALUE_NAME)
            except OSError:
                pass

    total_kb = max(1, (dst_app.stat().st_size + dst_uninst.stat().st_size) // 1024)
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, UNINSTALL_REG_KEY) as key:
        winreg.SetValueEx(key, "DisplayName", 0, winreg.REG_SZ, APP_NAME)
        winreg.SetValueEx(key, "DisplayVersion", 0, winreg.REG_SZ, APP_VERSION)
        winreg.SetValueEx(key, "Publisher", 0, winreg.REG_SZ, PUBLISHER)
        winreg.SetValueEx(key, "DisplayIcon", 0, winreg.REG_SZ, f"{dst_app},0")
        winreg.SetValueEx(key, "InstallLocation", 0, winreg.REG_SZ, str(target_dir))
        winreg.SetValueEx(key, "UninstallString", 0, winreg.REG_SZ, f'"{dst_uninst}"')
        winreg.SetValueEx(key, "QuietUninstallString", 0, winreg.REG_SZ, f'"{dst_uninst}" /S')
        winreg.SetValueEx(key, "EstimatedSize", 0, winreg.REG_DWORD, total_kb)
        winreg.SetValueEx(key, "NoModify", 0, winreg.REG_DWORD, 1)
        winreg.SetValueEx(key, "NoRepair", 0, winreg.REG_DWORD, 1)

    # Suppress unused src_icon warning; icon is embedded in dst_app & optionally cached
    _ = src_icon

    if progress_cb:
        progress_cb(100, "Installation complete.")
    return dst_app


def run_wizard():
    root = tk.Tk()
    root.title(f"{APP_NAME} Setup")
    root.geometry("500x360")
    root.resizable(False, False)
    root.configure(bg="#0d1526")

    try:
        root.iconbitmap(str(_source_file("app.ico")))
    except Exception:
        pass

    style = ttk.Style()
    style.theme_use("clam")
    style.configure("TFrame", background="#0d1526")
    style.configure("TLabel", background="#0d1526", foreground="#eef3ff", font=("Segoe UI", 10))
    style.configure("Title.TLabel", font=("Segoe UI", 15, "bold"))
    style.configure("Muted.TLabel", foreground="#8fa0bd", font=("Segoe UI", 9))
    style.configure("TCheckbutton", background="#0d1526", foreground="#dce6f7", font=("Segoe UI", 9))
    style.configure("Horizontal.TProgressbar", troughcolor="#16233d", background="#6da8ff")

    frame = ttk.Frame(root, padding=22)
    frame.pack(fill="both", expand=True)

    ttk.Label(frame, text=f"{APP_NAME} {APP_VERSION} Setup", style="Title.TLabel").pack(anchor="w")
    ttk.Label(
        frame,
        text="Install the standalone System Monitor desktop application on your PC.",
        style="Muted.TLabel",
    ).pack(anchor="w", pady=(4, 14))

    ttk.Label(frame, text="Install location:").pack(anchor="w")
    dir_row = ttk.Frame(frame)
    dir_row.pack(fill="x", pady=(4, 12))

    dir_var = tk.StringVar(value=str(_default_install_dir()))
    dir_entry = tk.Entry(
        dir_row,
        textvariable=dir_var,
        bg="#16233d",
        fg="#eef3ff",
        insertbackground="#eef3ff",
        relief="flat",
        font=("Segoe UI", 9),
    )
    dir_entry.pack(side="left", fill="x", expand=True, ipady=6, padx=(0, 8))

    def browse():
        chosen = filedialog.askdirectory(initialdir=dir_var.get() or str(Path.home()))
        if chosen:
            p = Path(chosen)
            if p.name != APP_NAME:
                p = p / APP_NAME
            dir_var.set(str(p))

    browse_btn = tk.Button(
        dir_row,
        text="Browse...",
        command=browse,
        bg="#1b2740",
        fg="#eef3ff",
        relief="flat",
        padx=10,
        pady=5,
    )
    browse_btn.pack(side="right")

    start_menu_var = tk.BooleanVar(value=True)
    desktop_var = tk.BooleanVar(value=True)
    autostart_var = tk.BooleanVar(value=False)
    launch_var = tk.BooleanVar(value=True)

    ttk.Checkbutton(frame, text="Create Start Menu shortcut", variable=start_menu_var).pack(anchor="w", pady=2)
    ttk.Checkbutton(frame, text="Create Desktop shortcut", variable=desktop_var).pack(anchor="w", pady=2)
    ttk.Checkbutton(frame, text="Launch automatically when Windows starts", variable=autostart_var).pack(anchor="w", pady=2)
    ttk.Checkbutton(frame, text="Launch System Monitor after installation", variable=launch_var).pack(anchor="w", pady=2)

    progress = ttk.Progressbar(frame, mode="determinate", maximum=100)
    progress.pack(fill="x", pady=(14, 4))

    status_var = tk.StringVar(value="Ready to install.")
    ttk.Label(frame, textvariable=status_var, style="Muted.TLabel").pack(anchor="w")

    btns = ttk.Frame(frame)
    btns.pack(fill="x", side="bottom", pady=(10, 0))

    installed_exe = {"path": None, "done": False}

    def start_install():
        if installed_exe["done"]:
            if launch_var.get() and installed_exe["path"]:
                subprocess.Popen(
                    [str(installed_exe["path"])],
                    cwd=str(installed_exe["path"].parent),
                    close_fds=True,
                )
            root.destroy()
            return

        install_btn.configure(state="disabled")
        browse_btn.configure(state="disabled")
        target = Path(dir_var.get().strip() or str(_default_install_dir()))

        def worker():
            try:
                def update_ui(pct, text):
                    root.after(0, lambda: (progress.configure(value=pct), status_var.set(text)))

                exe_path = install_app(
                    target,
                    create_start_menu=start_menu_var.get(),
                    create_desktop=desktop_var.get(),
                    autostart=autostart_var.get(),
                    progress_cb=update_ui,
                )
                installed_exe["path"] = exe_path
                installed_exe["done"] = True
                root.after(0, lambda: (
                    install_btn.configure(text="Finish", state="normal"),
                    cancel_btn.configure(state="disabled"),
                ))
            except Exception as exc:
                root.after(0, lambda: (
                    status_var.set(f"Error: {exc}"),
                    install_btn.configure(state="normal"),
                    browse_btn.configure(state="normal"),
                ))

        threading.Thread(target=worker, daemon=True).start()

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

    install_btn = tk.Button(
        btns,
        text="Install",
        command=start_install,
        bg="#26549a",
        fg="#eef3ff",
        relief="flat",
        padx=18,
        pady=6,
    )
    install_btn.pack(side="right")

    root.mainloop()


def main():
    args = sys.argv[1:]
    silent = "/S" in args or "--silent" in args
    if not silent:
        run_wizard()
        return

    target_dir = _default_install_dir()
    for arg in args:
        if arg.startswith("--dir="):
            target_dir = Path(arg.split("=", 1)[1]).expanduser()

    exe_path = install_app(
        target_dir,
        create_start_menu="--no-startmenu" not in args,
        create_desktop="--no-desktop" not in args,
        autostart="--autostart" in args,
    )
    if "--no-launch" not in args:
        subprocess.Popen([str(exe_path)], cwd=str(exe_path.parent), close_fds=True)


if __name__ == "__main__":
    main()
