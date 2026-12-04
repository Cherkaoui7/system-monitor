# System Monitor

A fast, lightweight real-time system telemetry monitor for Windows (and Python environments) with a native desktop application, Windows Setup installer, and self-contained web dashboard.

## Features

- **Real-Time Streaming Architecture**:
  - Server-Sent Events (`GET /api/stream`) push compact live telemetry deltas immediately on each sample tick, with automatic `gzip` compression for HTTP responses.
  - Decoupled asynchronous background collectors (`psutil`, network TCP latency probe, optional `nvidia-smi`, and slow swap/partition metrics) keep core sampling responsive down to `0.3s` intervals.
- **System Telemetry & Hardware**:
  - **CPU & Per-Core Heatmap**: Overall utilization, color-coded per-core load bars, and clock frequency (`MHz`).
  - **RAM & Swap**: Used/total memory, utilization %, and swap usage.
  - **Storage & Disk I/O**: Root and per-partition disk usage plus live read/write throughput.
  - **Network & Latency**: Download/upload rates, TCP probe latency, jitter, probe failure %, configurable target host/port, and built-in speed test (`speedtest-cli`).
  - **GPU & Battery**: Fast Windows display adapter detection (`winreg`), NVIDIA GPU stats and compute processes when `nvidia-smi` is present, battery percentage/status/remaining time, and thermal-throttling heuristics. *(Note: CPU temperature relies on `psutil.sensors_temperatures()`, which is not exposed on standard Windows hosts.)*
- **Interactive Charts & Analytics**:
  - High-DPI HTML5 Canvas area charts with `Avg / Peak` summaries and mouse-hover crosshair tooltips for CPU, RAM, Network Throughput, Disk I/O, and NVIDIA GPU (when available).
- **Process Explorer & Leak Watch**:
  - Top CPU/memory tables plus searchable, sortable Process Explorer (`GET /api/processes`) with safe process termination (`POST /api/process/kill`, protecting PID `<= 4` and the monitor process).
  - Automatic memory-growth watch flagging processes with `>= 80 MB` RSS growth over `>= 20s`.
- **Alerts, Events, Sessions & Exports**:
  - Configurable thresholds with hold time, cooldown, hysteresis, filterable spike/alert event timeline, and optional browser desktop notifications.
  - Record, compare (with `B vs A` deltas), and delete monitoring sessions (`monitor_sessions.json`).
  - Export daily CSV logs (`system_history.csv`, auto-rotated on date or schema changes) and self-contained HTML diagnostic reports (`/api/report`).
- **Desktop App & Windows Installer**:
  - Runs in a native Edge WebView2 window (`desktop_app.py`) with system tray controls (**Show**, **Hide**, **Open in Browser**, **Quit**).
  - Includes both a portable single-file executable (`dist/SystemMonitor.exe`) and a Windows Setup Wizard (`dist/SystemMonitorSetup.exe`) with Start Menu/Desktop shortcuts, optional Windows startup autostart, Windows **Installed apps** registration, and `Uninstall.exe`.

---

## Quick Start

### Option 1: Windows Setup Installer (Recommended)
Run `dist\SystemMonitorSetup.exe` to install for the current user (`%LOCALAPPDATA%\Programs\System Monitor` by default, no admin prompt required).

Silent CLI flags supported by `SystemMonitorSetup.exe`:
```powershell
.\dist\SystemMonitorSetup.exe /S [--dir="C:\Path\To\System Monitor"] [--no-desktop] [--no-startmenu] [--autostart] [--no-launch]
```

Silent CLI flags supported by the installed `Uninstall.exe`:
```powershell
Uninstall.exe /S [--purge-data]
```

### Option 2: Portable Desktop Executable
Run `dist\SystemMonitor.exe` directly without installing. Data files (`system_history.csv`, `monitor_sessions.json`, and `webview_cache`) are stored in `%LOCALAPPDATA%\SystemMonitor`.

### Option 3: Run from Source (Python 3.10+)
```powershell
pip install -r requirements.txt

# Launch native desktop window + tray icon
python desktop_app.py

# Or launch the web server only (http://127.0.0.1:8000)
python system_monitor.py
```

---

## Building Executables

To rebuild `dist\SystemMonitor.exe` and `dist\SystemMonitorSetup.exe` with PyInstaller:

```powershell
pip install -r requirements.txt
python build.py
```

`build.py` generates `app.ico` via `generate_icon.py` and packages `SystemMonitor.exe`, `Uninstall.exe`, and `SystemMonitorSetup.exe` into `dist\`.

---

## Project Structure

| File | Description |
| --- | --- |
| `system_monitor.py` | Telemetry collectors, CSV/session persistence, SSE/HTTP server, and diagnostic report generator |
| `dashboard.html` | Single-file dark dashboard UI (SSE client, Canvas charts, Process Explorer, Sessions, Alerts) |
| `desktop_app.py` | Native Edge WebView2 window (`pywebview`) and system tray (`pystray`) wrapper |
| `installer.py` | Windows Setup Wizard GUI and silent installer (`SystemMonitorSetup.exe`) |
| `uninstaller.py` | GUI and silent uninstaller (`Uninstall.exe`) |
| `generate_icon.py` | Multi-resolution icon generator (`app.ico`) |
| `build.py` | PyInstaller build orchestrator for `.exe` and setup installer |
| `requirements.txt` | Python dependencies (`psutil`, `speedtest-cli`, `pywebview`, `pillow`, `pystray`, `pyinstaller`) |
| `dist/` | Prebuilt `SystemMonitor.exe` and `SystemMonitorSetup.exe` |

---

## HTTP API Endpoints

| Method | Endpoint | Description |
| --- | --- | --- |
| `GET` | `/` | Serves `dashboard.html` |
| `GET` | `/api/stream` | Real-time Server-Sent Events stream (`init`, `tick`, `state`) |
| `GET` | `/api/data` | Full JSON telemetry and configuration snapshot |
| `GET` | `/api/processes` | Search (`?q=`) and sort (`?sort=cpu\|memory\|memory_mb\|name\|pid&limit=`) processes |
| `GET` | `/api/history.csv` | Download current day's CSV telemetry history |
| `GET` | `/api/report` | Download self-contained HTML diagnostic report |
| `POST` | `/api/settings` | Update sampling interval (`0.3`–`10`s) and probe host/port |
| `POST` | `/api/alerts` | Update alert thresholds, hold, cooldown, and hysteresis |
| `POST` | `/api/pause` | Pause or resume telemetry sampling |
| `POST` | `/api/speedtest` | Start an asynchronous internet speed test |
| `POST` | `/api/process/kill` | Terminate a user process by `pid` |
| `POST` | `/api/session/start` | Start recording a named comparison session |
| `POST` | `/api/session/stop` | Stop and save the active session |
| `POST` | `/api/session/compare` | Compare up to two saved sessions |
| `POST` | `/api/session/delete` | Delete a saved session |
| `POST` | `/api/history/reset` | Clear CSV history files and in-memory telemetry/events |
