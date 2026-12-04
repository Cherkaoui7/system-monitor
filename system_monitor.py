import csv
import gzip
import heapq
import html
import json
import os
import platform
import queue
import shutil
import socket
import subprocess
import sys
import threading
import time
from collections import deque
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote_plus

import psutil

HOST, PORT = "127.0.0.1", 8000
ASSET_ROOT = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
if getattr(sys, "frozen", False):
    DATA_ROOT = (
        Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
        / "SystemMonitor"
    )
else:
    DATA_ROOT = Path(__file__).resolve().parent
DATA_ROOT.mkdir(parents=True, exist_ok=True)
ROOT = DATA_ROOT
CSV_PATH = DATA_ROOT / "system_history.csv"
SESSIONS_PATH = DATA_ROOT / "monitor_sessions.json"

CSV_FIELDS = [
    "timestamp",
    "cpu_percent",
    "ram_percent",
    "swap_percent",
    "disk_percent",
    "disk_read_bytes_sec",
    "disk_write_bytes_sec",
    "net_sent_bytes_sec",
    "net_recv_bytes_sec",
    "latency_ms",
    "probe_ok",
    "cpu_temperature_c",
    "cpu_frequency_mhz",
    "gpu_usage_percent",
    "gpu_memory_used_mb",
    "gpu_temperature_c",
    "battery_percent",
    "battery_plugged",
]

lock = threading.RLock()
csv_lock = threading.Lock()
speed_lock = threading.Lock()
sse_lock = threading.Lock()
collector_lock = threading.Lock()

paused = False
sample_interval = 1.0
probe_target = {"host": "1.1.1.1", "port": 443}
latest = None
history = deque(maxlen=600)
events = deque(maxlen=100)
leak_watch = []
active_alerts = []
alert_states = {}

alert_config = {
    "cpu_temp": 85,
    "gpu_temp": 85,
    "cpu": 95,
    "ram": 95,
    "latency": 250,
    "hold_seconds": 10,
    "cooldown_seconds": 300,
    "hysteresis": 2,
}

speed_state = {"running": False, "result": None, "error": None}
active_session = None
sessions = []
process_memory_history = {}
latency_history = deque(maxlen=60)
probe_history = deque(maxlen=20)
previous_sample = None
event_cooldowns = {}

net_previous = None
net_previous_time = None
disk_previous = None
disk_previous_time = None

sse_clients = set()
collectors_started = False
stop_event = threading.Event()

# Cached snapshots populated by asynchronous collectors so core sampling stays <5 ms.
cached_processes = {"top_cpu": [], "top_memory": [], "all": [], "updated": 0.0}
cached_network = {
    "latency_ms": None,
    "probe_ok": False,
    "jitter_ms": None,
    "probe_failure_percent": 0.0,
    "updated": 0.0,
}
cached_gpu = {"available": False, "processes": [], "updated": 0.0}
cached_slow = {
    "swap": {"percent": None, "used": None, "total": None},
    "partitions": [],
    "updated": 0.0,
}


def detect_gpu_adapters():
    """Return display adapter names using fast OS-native lookups without subprocess overhead."""
    if os.name != "nt":
        return []
    try:
        import winreg

        adapters = []
        key_path = (
            r"SYSTEM\CurrentControlSet\Control\Class"
            r"\{4d36e968-e325-11ce-bfc1-08002be10318}"
        )
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key_path) as key:
            for index in range(16):
                try:
                    sub = winreg.EnumKey(key, index)
                except OSError:
                    break
                if not sub.isdigit():
                    continue
                try:
                    with winreg.OpenKey(key, sub) as subkey:
                        desc, _ = winreg.QueryValueEx(subkey, "DriverDesc")
                        if desc and desc not in adapters:
                            adapters.append(desc)
                except OSError:
                    continue
        return adapters
    except OSError:
        return []


NVIDIA_SMI_PATH = shutil.which("nvidia-smi")
SYSTEM_INFO = {
    "hostname": platform.node() or "localhost",
    "os": f"{platform.system()} {platform.release()}".strip(),
    "cpu_cores_physical": psutil.cpu_count(logical=False) or 0,
    "cpu_cores_logical": psutil.cpu_count(logical=True) or 0,
    "boot_time": psutil.boot_time(),
    "gpu_adapters": detect_gpu_adapters(),
}


def load_sessions():
    """Load saved comparison sessions from disk."""
    global sessions
    try:
        loaded = json.loads(SESSIONS_PATH.read_text(encoding="utf-8"))
        sessions = loaded if isinstance(loaded, list) else []
    except (OSError, json.JSONDecodeError):
        sessions = []


def save_sessions():
    """Persist saved comparison sessions to disk."""
    try:
        SESSIONS_PATH.write_text(
            json.dumps(sessions, indent=2), encoding="utf-8"
        )
    except OSError as exc:
        print(f"Could not save sessions: {exc}")


def cpu_temperature():
    """Return peak CPU sensor temperature in Celsius when exposed by the OS."""
    try:
        readings = [
            sensor.current
            for group in psutil.sensors_temperatures().values()
            for sensor in group
            if sensor.current is not None
        ]
        return round(max(readings), 1) if readings else None
    except (AttributeError, OSError):
        return None


def _run_nvidia_query(fields):
    if not NVIDIA_SMI_PATH:
        return None
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    result = subprocess.run(
        [
            NVIDIA_SMI_PATH,
            f"--query-{fields}",
            "--format=csv,noheader,nounits",
        ],
        capture_output=True,
        text=True,
        timeout=2,
        check=True,
        creationflags=flags,
    )
    return list(csv.reader(result.stdout.splitlines()))


def gpu_data():
    """Query NVIDIA GPU utilization, memory, clocks, temperature, and processes."""
    if not NVIDIA_SMI_PATH:
        return {"available": False, "processes": []}

    try:
        rows = _run_nvidia_query(
            "gpu=utilization.gpu,memory.used,memory.total,temperature.gpu,"
            "clocks.current.graphics,clocks.max.graphics"
        )
        row = rows[0] if rows else []
        values = [float(value.strip()) for value in row]
        if len(values) < 6:
            raise ValueError("Incomplete nvidia-smi output")

        gpu = {
            "available": True,
            "usage": values[0],
            "memory_used": values[1],
            "memory_total": values[2],
            "temperature": values[3],
            "clock_mhz": values[4],
            "max_clock_mhz": values[5],
        }
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return {"available": False, "processes": []}

    try:
        proc_rows = _run_nvidia_query(
            "compute-apps=pid,process_name,used_memory"
        ) or []
        gpu["processes"] = [
            {
                "pid": item[0].strip(),
                "name": item[1].strip(),
                "memory": item[2].strip(),
            }
            for item in proc_rows
            if len(item) >= 3
        ]
    except (OSError, subprocess.SubprocessError):
        gpu["processes"] = []

    return gpu


def network_probe():
    """Measure TCP connection latency to the configured probe target."""
    with lock:
        host = probe_target["host"]
        port = probe_target["port"]
    started = time.perf_counter()
    try:
        with socket.create_connection((host, port), timeout=1.5):
            return round((time.perf_counter() - started) * 1000, 1), True
    except OSError:
        return None, False


def _calc_rate(current_val, previous_val, elapsed):
    if previous_val is None or current_val is None:
        return 0.0
    return max(0, current_val - previous_val) / max(elapsed, 0.001)


def refresh_processes():
    """Scan running processes, update top lists, search index, and leak watch."""
    total_mem = max(psutil.virtual_memory().total, 1)
    processes = []
    for proc in psutil.process_iter(["pid", "name", "cpu_percent", "memory_info"]):
        try:
            info = proc.info
            pid = info["pid"]
            if os.name == "nt" and pid == 0:
                continue
            mem_info = info.get("memory_info")
            rss = mem_info.rss if mem_info else 0
            processes.append({
                "pid": pid,
                "name": info["name"] or "Unknown",
                "cpu": info["cpu_percent"] or 0.0,
                "memory": round((rss / total_mem) * 100.0, 2),
                "memory_mb": round(rss / 1_048_576, 1),
            })
        except (
            psutil.NoSuchProcess,
            psutil.AccessDenied,
            psutil.ZombieProcess,
        ):
            continue

    top_cpu = heapq.nlargest(8, processes, key=lambda item: item["cpu"])
    top_memory = heapq.nlargest(8, processes, key=lambda item: item["memory"])
    now = time.time()

    with lock:
        update_leak_watch(processes, now)
        cached_processes["top_cpu"] = top_cpu
        cached_processes["top_memory"] = top_memory
        cached_processes["all"] = processes
        cached_processes["updated"] = now


def refresh_network():
    """Probe target latency and update rolling jitter and failure metrics."""
    latency, probe_ok = network_probe()
    with lock:
        latency_history.append(latency)
        probe_history.append(probe_ok)
        good = [value for value in latency_history if value is not None]
        jitter = (
            sum(abs(b - a) for a, b in zip(good, good[1:])) / (len(good) - 1)
            if len(good) >= 2
            else None
        )
        cached_network["latency_ms"] = latency
        cached_network["probe_ok"] = probe_ok
        cached_network["jitter_ms"] = (
            round(jitter, 1) if jitter is not None else None
        )
        cached_network["probe_failure_percent"] = (
            round(100 * (1 - sum(probe_history) / len(probe_history)), 1)
            if probe_history
            else 0.0
        )
        cached_network["updated"] = time.time()


def refresh_gpu():
    """Refresh NVIDIA GPU stats if nvidia-smi is available."""
    data = gpu_data()
    data["updated"] = time.time()
    with lock:
        cached_gpu.clear()
        cached_gpu.update(data)


def refresh_slow_metrics():
    """Refresh slow OS metrics (swap usage and mounted drive partitions)."""
    try:
        swap = psutil.swap_memory()
        swap_data = {
            "percent": swap.percent,
            "used": swap.used,
            "total": swap.total,
        }
    except OSError:
        swap_data = {"percent": None, "used": None, "total": None}

    partitions = []
    try:
        for part in psutil.disk_partitions(all=False):
            try:
                usage = psutil.disk_usage(part.mountpoint)
                partitions.append({
                    "mount": part.mountpoint,
                    "fstype": part.fstype,
                    "percent": usage.percent,
                    "used": usage.used,
                    "total": usage.total,
                })
            except OSError:
                continue
    except OSError:
        pass

    with lock:
        cached_slow["swap"] = swap_data
        cached_slow["partitions"] = partitions
        cached_slow["updated"] = time.time()


def _run_periodic(fn, interval_fn):
    while not stop_event.is_set():
        started = time.monotonic()
        try:
            fn()
        except Exception as exc:
            print(f"Collector error ({fn.__name__}): {exc}")
        wait = max(0.25, interval_fn() - (time.monotonic() - started))
        stop_event.wait(wait)


def ensure_collectors_started():
    """Launch background asynchronous sensor threads once."""
    global collectors_started
    with collector_lock:
        if collectors_started:
            return
        collectors_started = True
        threading.Thread(
            target=_run_periodic,
            args=(refresh_processes, lambda: max(1.2, sample_interval)),
            daemon=True,
        ).start()
        threading.Thread(
            target=_run_periodic,
            args=(refresh_network, lambda: max(2.0, sample_interval)),
            daemon=True,
        ).start()
        if NVIDIA_SMI_PATH:
            threading.Thread(
                target=_run_periodic,
                args=(refresh_gpu, lambda: max(1.0, sample_interval)),
                daemon=True,
            ).start()
        threading.Thread(
            target=_run_periodic,
            args=(refresh_slow_metrics, lambda: 10.0),
            daemon=True,
        ).start()


def collect_sample():
    """Collect a fast core telemetry sample merged with async cached collectors."""
    global net_previous, net_previous_time, disk_previous, disk_previous_time

    started_perf = time.perf_counter()
    now = time.time()

    # Populate once inline when collect_sample is called standalone without background threads.
    if cached_processes["updated"] == 0.0:
        refresh_processes()
    if cached_network["updated"] == 0.0:
        refresh_network()
    if NVIDIA_SMI_PATH and cached_gpu["updated"] == 0.0:
        refresh_gpu()
    if cached_slow["updated"] == 0.0:
        refresh_slow_metrics()

    net = psutil.net_io_counters()
    sent_rate = recv_rate = 0.0
    if net_previous is not None and net is not None:
        elapsed = now - net_previous_time
        sent_rate = _calc_rate(net.bytes_sent, net_previous.bytes_sent, elapsed)
        recv_rate = _calc_rate(net.bytes_recv, net_previous.bytes_recv, elapsed)
    net_previous, net_previous_time = net, now

    try:
        disk_io = psutil.disk_io_counters()
    except OSError:
        disk_io = None
    disk_read_rate = disk_write_rate = 0.0
    if disk_previous is not None and disk_io is not None:
        elapsed = now - disk_previous_time
        disk_read_rate = _calc_rate(
            disk_io.read_bytes, disk_previous.read_bytes, elapsed
        )
        disk_write_rate = _calc_rate(
            disk_io.write_bytes, disk_previous.write_bytes, elapsed
        )
    disk_previous, disk_previous_time = disk_io, now

    try:
        disk = psutil.disk_usage(os.path.abspath(os.sep))
        disk_data = {
            "percent": disk.percent,
            "used": disk.used,
            "total": disk.total,
        }
    except OSError:
        disk_data = {"percent": None, "used": None, "total": None}

    mem = psutil.virtual_memory()

    try:
        freq = psutil.cpu_freq()
        cpu_frequency = freq.current if freq else None
        cpu_max_frequency = freq.max if freq and freq.max else None
    except (AttributeError, OSError):
        cpu_frequency = cpu_max_frequency = None

    try:
        battery = psutil.sensors_battery()
        if battery:
            secs = battery.secsleft
            valid_secs = secs if isinstance(secs, (int, float)) and 0 < secs < 864000 else None
            battery_data = {
                "percent": battery.percent,
                "plugged": battery.power_plugged,
                "seconds_left": valid_secs,
            }
        else:
            battery_data = None
    except (AttributeError, OSError):
        battery_data = None

    with lock:
        top_cpu = list(cached_processes["top_cpu"])
        top_memory = list(cached_processes["top_memory"])
        net_qual = {
            "jitter_ms": cached_network["jitter_ms"],
            "probe_failure_percent": cached_network["probe_failure_percent"],
        }
        latency = cached_network["latency_ms"]
        probe_ok = cached_network["probe_ok"]
        gpu = {
            key: value
            for key, value in cached_gpu.items()
            if key != "updated"
        }
        swap_data = dict(cached_slow["swap"])
        partitions = list(cached_slow["partitions"])

    return {
        "timestamp": datetime.now().astimezone().isoformat(timespec="seconds"),
        "epoch": now,
        "collector_ms": round((time.perf_counter() - started_perf) * 1000, 1),
        "uptime_seconds": max(0, int(now - SYSTEM_INFO["boot_time"])),
        "cpu": psutil.cpu_percent(None),
        "per_core": psutil.cpu_percent(None, percpu=True),
        "ram": mem.percent,
        "ram_used": mem.used,
        "ram_total": mem.total,
        "swap": swap_data,
        "disk": disk_data,
        "partitions": partitions,
        "disk_read_rate": disk_read_rate,
        "disk_write_rate": disk_write_rate,
        "net_sent_rate": sent_rate,
        "net_recv_rate": recv_rate,
        "latency_ms": latency,
        "probe_ok": probe_ok,
        "network_quality": net_qual,
        "cpu_temperature": cpu_temperature(),
        "cpu_frequency_mhz": cpu_frequency,
        "cpu_max_frequency_mhz": cpu_max_frequency,
        "battery": battery_data,
        "gpu": gpu,
        "top_cpu": top_cpu,
        "top_memory": top_memory,
    }


def _csv_header_matches():
    try:
        with CSV_PATH.open("r", newline="", encoding="utf-8") as file:
            header = next(csv.reader(file), [])
        return header == CSV_FIELDS
    except OSError:
        return True


def archive_old_csv():
    """Rotate CSV history when the calendar day changes or schema expands."""
    if not CSV_PATH.exists():
        return

    old_day = datetime.fromtimestamp(CSV_PATH.stat().st_mtime).date()
    if old_day == datetime.now().date() and _csv_header_matches():
        return

    archive = ROOT / f"system_history_{old_day.isoformat()}.csv"
    suffix = 1
    while archive.exists():
        archive = ROOT / f"system_history_{old_day.isoformat()}_{suffix}.csv"
        suffix += 1

    shutil.move(str(CSV_PATH), str(archive))


def load_recent_history():
    """Hydrate recent chart history from today's CSV file on startup."""
    if not CSV_PATH.exists():
        return
    old_day = datetime.fromtimestamp(CSV_PATH.stat().st_mtime).date()
    if old_day != datetime.now().date():
        return
    try:
        with CSV_PATH.open("r", newline="", encoding="utf-8") as file:
            rows = deque(csv.DictReader(file), maxlen=600)
        for row in rows:
            try:
                gpu_val = row.get("gpu_usage_percent") or ""
                history.append({
                    "timestamp": row["timestamp"],
                    "cpu": float(row["cpu_percent"]),
                    "ram": float(row["ram_percent"]),
                    "net_recv_rate": float(row.get("net_recv_bytes_sec") or 0),
                    "net_sent_rate": float(row.get("net_sent_bytes_sec") or 0),
                    "disk_read_rate": float(row.get("disk_read_bytes_sec") or 0),
                    "disk_write_rate": float(row.get("disk_write_bytes_sec") or 0),
                    "gpu": {
                        "available": bool(gpu_val),
                        "usage": float(gpu_val) if gpu_val else None,
                    },
                })
            except (KeyError, TypeError, ValueError):
                continue
    except OSError:
        pass


def write_csv(sample):
    """Append a telemetry sample to the daily CSV history file."""
    gpu = sample["gpu"]
    battery = sample["battery"] or {}
    swap = sample.get("swap") or {}

    row = {
        "timestamp": sample["timestamp"],
        "cpu_percent": sample["cpu"],
        "ram_percent": sample["ram"],
        "swap_percent": swap.get("percent"),
        "disk_percent": sample["disk"]["percent"],
        "disk_read_bytes_sec": round(sample["disk_read_rate"], 1),
        "disk_write_bytes_sec": round(sample["disk_write_rate"], 1),
        "net_sent_bytes_sec": round(sample["net_sent_rate"], 1),
        "net_recv_bytes_sec": round(sample["net_recv_rate"], 1),
        "latency_ms": sample["latency_ms"],
        "probe_ok": sample["probe_ok"],
        "cpu_temperature_c": sample["cpu_temperature"],
        "cpu_frequency_mhz": sample["cpu_frequency_mhz"],
        "gpu_usage_percent": gpu.get("usage"),
        "gpu_memory_used_mb": gpu.get("memory_used"),
        "gpu_temperature_c": gpu.get("temperature"),
        "battery_percent": battery.get("percent"),
        "battery_plugged": battery.get("plugged"),
    }

    with csv_lock:
        archive_old_csv()
        new_file = not CSV_PATH.exists()
        with CSV_PATH.open("a", newline="", encoding="utf-8") as file:
            writer = csv.DictWriter(file, fieldnames=CSV_FIELDS)
            if new_file:
                writer.writeheader()
            writer.writerow(row)


def _compact_top(rows):
    return [
        {"pid": item["pid"], "name": item["name"], "cpu": item["cpu"], "memory": item["memory"]}
        for item in (rows or [])[:3]
    ]


def add_event(kind, message, sample, before=None, metric_key="top_cpu"):
    """Record a diagnostic spike or alert event with compact before/after snapshots."""
    events.appendleft({
        "time": sample["timestamp"],
        "type": kind,
        "message": message,
        "cpu": sample["cpu"],
        "ram": sample["ram"],
        "latency_ms": sample["latency_ms"],
        "top_before": _compact_top((before or {}).get(metric_key)),
        "top_after": _compact_top(sample.get(metric_key)),
    })


def update_leak_watch(processes, epoch):
    """Identify processes with >=80 MB RSS growth over at least 20 seconds."""
    global leak_watch

    current = {}
    for proc in processes:
        key = f'{proc["pid"]}:{proc["name"]}'
        current[key] = proc
        track = process_memory_history.setdefault(key, deque(maxlen=60))
        track.append((epoch, proc["memory_mb"]))

    for key in list(process_memory_history):
        if key not in current:
            del process_memory_history[key]

    suspects = []
    for key, values in process_memory_history.items():
        if len(values) < 10 or values[-1][0] - values[0][0] < 20:
            continue

        growth = values[-1][1] - values[0][1]
        if growth >= 80:
            name = current.get(key, {}).get("name", key)
            suspects.append({
                "name": name,
                "pid": key.split(":", 1)[0],
                "growth_mb": round(growth, 1),
                "window_seconds": round(values[-1][0] - values[0][0]),
            })

    leak_watch = sorted(
        suspects, key=lambda process: process["growth_mb"], reverse=True
    )[:8]


def update_alerts(sample):
    """Update live alerts and record alerts that pass their hold time."""
    global active_alerts

    gpu = sample["gpu"]
    values = {
        "cpu_temp": sample["cpu_temperature"],
        "gpu_temp": gpu.get("temperature") if gpu.get("available") else None,
        "cpu": sample["cpu"],
        "ram": sample["ram"],
        "latency": sample["latency_ms"],
    }

    now = sample["epoch"]
    active = []
    hold = float(alert_config["hold_seconds"])
    cooldown = float(alert_config["cooldown_seconds"])
    hysteresis = float(alert_config.get("hysteresis", 2))

    for key, value in values.items():
        threshold = float(alert_config[key])
        state = alert_states.setdefault(key, {"since": None, "last": 0})

        if value is None:
            state["since"] = None
            continue

        reset_point = threshold - hysteresis
        if value < reset_point:
            state["since"] = None
            continue

        if value >= threshold and state["since"] is None:
            state["since"] = now

        if state["since"] is not None:
            active.append({
                "metric": key,
                "value": value,
                "threshold": threshold,
                "pending": now - state["since"] < hold,
            })

            if (
                now - state["since"] >= hold
                and now - state["last"] >= cooldown
            ):
                state["last"] = now
                message = f"{key} stayed above {threshold:g} for {hold:g}s"
                metric_key = "top_memory" if key == "ram" else "top_cpu"
                add_event("alert", message, sample, metric_key=metric_key)

    active_alerts = active


def analyze_sample(sample):
    """Evaluate thermal heuristics, alerts, and sudden metric spikes."""
    global previous_sample

    gpu = sample["gpu"]
    thermal_reasons = []

    if (
        sample["cpu_temperature"] is not None
        and sample["cpu_temperature"] >= 80
        and sample["cpu"] >= 70
        and sample["cpu_frequency_mhz"] is not None
        and sample["cpu_max_frequency_mhz"]
        and sample["cpu_frequency_mhz"]
        < sample["cpu_max_frequency_mhz"] * 0.75
    ):
        thermal_reasons.append(
            "CPU is hot and clock is low relative to reported maximum"
        )

    if (
        gpu.get("available")
        and gpu["temperature"] >= 80
        and gpu["usage"] >= 70
        and gpu["max_clock_mhz"]
        and gpu["clock_mhz"] < gpu["max_clock_mhz"] * 0.70
    ):
        thermal_reasons.append(
            "GPU is hot and graphics clock is low relative to reported maximum"
        )

    sample["possible_thermal_throttling"] = thermal_reasons
    update_alerts(sample)

    if previous_sample:
        changes = [
            ("CPU spike", sample["cpu"] - previous_sample["cpu"], 20, "top_cpu"),
            ("RAM spike", sample["ram"] - previous_sample["ram"], 10, "top_memory"),
        ]

        old_latency = previous_sample["latency_ms"]
        new_latency = sample["latency_ms"]
        if old_latency is not None and new_latency is not None:
            changes.append(
                ("Latency spike", new_latency - old_latency, 100, "top_cpu")
            )

        for label, delta, threshold, metric_key in changes:
            if (
                delta >= threshold
                and sample["epoch"] - event_cooldowns.get(label, 0) >= 20
            ):
                event_cooldowns[label] = sample["epoch"]
                add_event(
                    label.lower(),
                    f"{label}: increased by {delta:.1f}",
                    sample,
                    previous_sample,
                    metric_key=metric_key,
                )

    previous_sample = sample


def trim_sample_for_history(sample):
    """Keep only lightweight chart time-series fields for in-memory history."""
    gpu = sample.get("gpu") or {}
    return {
        "timestamp": sample["timestamp"],
        "cpu": sample["cpu"],
        "ram": sample["ram"],
        "net_recv_rate": sample["net_recv_rate"],
        "net_sent_rate": sample["net_sent_rate"],
        "disk_read_rate": sample["disk_read_rate"],
        "disk_write_rate": sample["disk_write_rate"],
        "gpu": {
            "available": bool(gpu.get("available")),
            "usage": gpu.get("usage"),
        },
    }


def broadcast_sse(event_name, data):
    """Push an SSE frame to all connected clients without blocking on slow consumers."""
    with sse_lock:
        if not sse_clients:
            return
        clients = list(sse_clients)

    payload = f"event: {event_name}\ndata: {json.dumps(data)}\n\n".encode("utf-8")

    for client_queue in clients:
        if client_queue.full():
            try:
                client_queue.get_nowait()
            except queue.Empty:
                pass
        try:
            client_queue.put_nowait(payload)
        except queue.Full:
            pass


def build_api_data():
    """Build the full JSON state snapshot used by /api/data and SSE init."""
    with lock:
        data = {
            "system": SYSTEM_INFO,
            "sample": latest,
            "history": list(history),
            "events": list(events)[:30],
            "leak_watch": list(leak_watch),
            "alerts": list(active_alerts),
            "alert_config": dict(alert_config),
            "paused": paused,
            "interval": sample_interval,
            "probe_target": dict(probe_target),
            "sessions": [summarize_session(session) for session in sessions],
            "active_session": (
                {
                    "name": active_session["name"],
                    "count": len(active_session["samples"]),
                }
                if active_session
                else None
            ),
        }

    with speed_lock:
        data["speedtest"] = dict(speed_state)

    return data


def build_tick_payload(sample, hist_point):
    """Build a compact SSE delta payload for a single sampling tick."""
    with lock:
        payload = {
            "sample": sample,
            "history_point": hist_point,
            "events": list(events)[:30],
            "leak_watch": list(leak_watch),
            "alerts": list(active_alerts),
            "paused": paused,
            "active_session": (
                {
                    "name": active_session["name"],
                    "count": len(active_session["samples"]),
                }
                if active_session
                else None
            ),
        }

    with speed_lock:
        payload["speedtest"] = dict(speed_state)

    return payload


def monitor_loop():
    """Main sampling loop driving telemetry collection, CSV logging, and SSE push."""
    global latest

    while not stop_event.is_set():
        started = time.monotonic()
        with lock:
            is_paused = paused
            interval = sample_interval

        if not is_paused:
            try:
                sample = collect_sample()
                with lock:
                    analyze_sample(sample)
                    hist_point = trim_sample_for_history(sample)
                    history.append(hist_point)
                    latest = sample

                    if active_session is not None:
                        active_session["samples"].append({
                            key: sample.get(key)
                            for key in (
                                "cpu",
                                "ram",
                                "latency_ms",
                                "net_recv_rate",
                                "net_sent_rate",
                                "disk_read_rate",
                                "disk_write_rate",
                            )
                        })

                write_csv(sample)
                broadcast_sse("tick", build_tick_payload(sample, hist_point))
            except Exception as exc:
                print(f"Sampling error: {exc}")

        stop_event.wait(max(0.1, interval - (time.monotonic() - started)))


def summarize_session(session):
    """Compute averages, peaks, and metadata for a recorded session."""
    rows = session.get("samples", [])
    result = {
        "id": session["id"],
        "name": session["name"],
        "started": session.get("started"),
        "ended": session.get("ended"),
        "count": len(rows),
    }

    for key in (
        "cpu",
        "ram",
        "latency_ms",
        "net_recv_rate",
        "net_sent_rate",
        "disk_read_rate",
        "disk_write_rate",
    ):
        values = [row[key] for row in rows if row.get(key) is not None]
        result[key] = {
            "average": round(sum(values) / len(values), 2) if values else None,
            "peak": round(max(values), 2) if values else None,
        }

    return result


def run_speed_test():
    """Run an asynchronous speedtest-cli benchmark and push the update via SSE."""
    global speed_state

    try:
        import speedtest

        tester = speedtest.Speedtest(timeout=10)
        tester.get_best_server()
        result = {
            "download_mbps": round(tester.download() / 1_000_000, 2),
            "upload_mbps": round(tester.upload() / 1_000_000, 2),
            "ping_ms": round(tester.results.ping, 1),
        }
        with speed_lock:
            speed_state = {"running": False, "result": result, "error": None}
    except Exception as exc:
        with speed_lock:
            speed_state = {
                "running": False,
                "result": None,
                "error": str(exc),
            }
    broadcast_sse("state", build_api_data())


def report_html():
    """Generate a self-contained HTML diagnostic summary report."""
    with lock:
        sample = latest
        recent_events = list(events)[:20]
        suspects = list(leak_watch)
        rows = list(history)

    if not sample:
        body = "<p>No samples have been collected yet.</p>"
    else:
        peaks = {
            key: max(
                ((row.get(key, 0) or 0) for row in rows),
                default=sample.get(key, 0) or 0,
            )
            for key in ("cpu", "ram")
        }

        issues = []
        if peaks["cpu"] >= 90:
            issues.append("CPU usage reached 90% or more.")
        if peaks["ram"] >= 90:
            issues.append("RAM usage reached 90% or more.")
        if sample["latency_ms"] is None:
            issues.append(
                "The internet connectivity probe failed on the latest sample."
            )
        if sample["possible_thermal_throttling"]:
            issues.extend(sample["possible_thermal_throttling"])
        if not issues:
            issues.append(
                "No major bottleneck was detected by the built-in heuristics."
            )

        swap = sample.get("swap") or {}
        swap_text = (
            f"{swap['percent']:.1f}%"
            if swap.get("percent") is not None
            else "Unavailable"
        )
        body = f"""
        <p>Host: {html.escape(SYSTEM_INFO['hostname'])} ({html.escape(SYSTEM_INFO['os'])}) · Generated: {html.escape(sample['timestamp'])}</p>
        <h2>Current readings</h2>
        <ul>
          <li>CPU: {sample['cpu']:.1f}% (recent peak {peaks['cpu']:.1f}%)</li>
          <li>RAM: {sample['ram']:.1f}% (recent peak {peaks['ram']:.1f}%) · Swap: {swap_text}</li>
          <li>Disk I/O: read {sample['disk_read_rate'] / 1_048_576:.2f} MB/s · write {sample['disk_write_rate'] / 1_048_576:.2f} MB/s</li>
          <li>Latency: {
              sample['latency_ms']
              if sample['latency_ms'] is not None else 'Unavailable'
          } ms (jitter {sample['network_quality']['jitter_ms'] if sample['network_quality']['jitter_ms'] is not None else '—'} ms)</li>
          <li>Disk: {
              sample['disk']['percent']
              if sample['disk']['percent'] is not None else 'Unavailable'
          }%</li>
        </ul>
        <h2>Heuristic findings</h2>
        <ul>{''.join('<li>' + html.escape(issue) + '</li>' for issue in issues)}</ul>
        <h2>Possible memory-growth suspects</h2>
        <ul>{
            ''.join(
                '<li>' + html.escape(
                    f"{item['name']} (PID {item['pid']}): "
                    f"+{item['growth_mb']} MB over {item['window_seconds']}s"
                ) + '</li>'
                for item in suspects
            ) or '<li>None detected.</li>'
        }</ul>
        <h2>Recent events</h2>
        <ul>{
            ''.join(
                '<li>' + html.escape(event['time'] + ' — ' + event['message']) + '</li>'
                for event in recent_events
            ) or '<li>No events recorded.</li>'
        }</ul>
        <p>Thermal-throttling and bottleneck notes are heuristics, not definitive diagnoses.</p>
        """

    return (
        "<!doctype html><meta charset='utf-8'>"
        "<title>System diagnostic report</title>"
        "<style>body{font:16px system-ui;max-width:850px;margin:40px auto;"
        "padding:0 18px;background:#101827;color:#edf2ff}"
        "li{margin:8px 0}</style>"
        "<h1>System diagnostic report</h1>" + body
    )


class MonitorServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def handle_error(self, request, client_address):
        _, exc, _ = sys.exc_info()
        if isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)):
            return
        super().handle_error(request, client_address)


class Handler(BaseHTTPRequestHandler):
    def _send_bytes(self, payload, content_type, status=200, extra_headers=None):
        accept = self.headers.get("Accept-Encoding", "")
        compressed = False
        if "gzip" in accept and len(payload) >= 512:
            payload = gzip.compress(payload, compresslevel=5)
            compressed = True

        self.send_response(status)
        self.send_header("Content-Type", content_type)
        if compressed:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        if extra_headers:
            for key, value in extra_headers.items():
                self.send_header(key, value)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def send_json(self, data, status=200):
        payload = json.dumps(data).encode("utf-8")
        self._send_bytes(payload, "application/json; charset=utf-8", status=status)

    def read_json(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError as exc:
            raise ValueError("Invalid content length") from exc

        if length < 0 or length > 8192:
            raise ValueError("Request too large")

        value = json.loads(self.rfile.read(length) or b"{}")
        if not isinstance(value, dict):
            raise ValueError("JSON body must be an object")
        return value

    def _query_params(self):
        if "?" not in self.path:
            return {}
        params = {}
        for part in self.path.split("?", 1)[1].split("&"):
            if "=" in part:
                key, value = part.split("=", 1)
                params[key] = value
        return params

    def _serve_sse(self):
        self.close_connection = True
        client_queue = queue.Queue(maxsize=8)
        with sse_lock:
            sse_clients.add(client_queue)

        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()

            init_frame = (
                f"event: init\ndata: {json.dumps(build_api_data())}\n\n"
            ).encode("utf-8")
            self.wfile.write(init_frame)
            self.wfile.flush()

            while not stop_event.is_set():
                try:
                    frame = client_queue.get(timeout=5)
                except queue.Empty:
                    frame = b": ping\n\n"
                if frame is None:
                    break
                self.wfile.write(frame)
                self.wfile.flush()
        except (OSError, BrokenPipeError, ConnectionResetError):
            pass
        finally:
            with sse_lock:
                sse_clients.discard(client_queue)

    def do_GET(self):
        path = self.path.split("?", 1)[0]

        if path == "/":
            try:
                payload = (ASSET_ROOT / "dashboard.html").read_bytes()
            except OSError:
                self.send_error(404, "dashboard.html not found")
                return

            self._send_bytes(payload, "text/html; charset=utf-8")
            return

        if path == "/api/stream":
            self._serve_sse()
            return

        if path == "/api/data":
            self.send_json(build_api_data())
            return

        if path == "/api/processes":
            params = self._query_params()
            query = unquote_plus(params.get("q", "")).strip().lower()
            sort_key = params.get("sort", "cpu")
            if sort_key not in ("cpu", "memory", "memory_mb", "pid", "name"):
                sort_key = "cpu"
            try:
                limit = max(1, min(200, int(params.get("limit", "40"))))
            except ValueError:
                limit = 40

            with lock:
                procs = list(cached_processes["all"])

            if query:
                procs = [
                    item
                    for item in procs
                    if query in item["name"].lower() or query in str(item["pid"])
                ]

            reverse = sort_key not in ("pid", "name")
            procs.sort(
                key=lambda item: (
                    item[sort_key].lower()
                    if sort_key == "name"
                    else item[sort_key]
                ),
                reverse=reverse,
            )
            self.send_json({
                "total": len(procs),
                "processes": procs[:limit],
            })
            return

        if path == "/api/history.csv":
            with csv_lock:
                if not CSV_PATH.exists():
                    self.send_error(404, "No CSV history yet")
                    return
                payload = CSV_PATH.read_bytes()

            self._send_bytes(
                payload,
                "text/csv; charset=utf-8",
                extra_headers={
                    "Content-Disposition": 'attachment; filename="system_history.csv"'
                },
            )
            return

        if path == "/api/report":
            payload = report_html().encode("utf-8")
            self._send_bytes(
                payload,
                "text/html; charset=utf-8",
                extra_headers={
                    "Content-Disposition": 'attachment; filename="diagnostic_report.html"'
                },
            )
            return

        self.send_error(404)

    def do_POST(self):
        global paused, sample_interval, active_session, speed_state, latest, previous_sample

        path = self.path.split("?", 1)[0]

        try:
            data = self.read_json()
        except (ValueError, json.JSONDecodeError):
            self.send_json({"error": "Invalid JSON request"}, 400)
            return

        if path == "/api/settings":
            try:
                interval = float(data.get("interval", sample_interval))
                if not 0.3 <= interval <= 10:
                    raise ValueError
            except (TypeError, ValueError):
                self.send_json({
                    "error": "Interval must be between 0.3 and 10 seconds"
                }, 400)
                return

            new_host = str(data.get("probe_host", probe_target["host"])).strip()[:120]
            try:
                new_port = int(data.get("probe_port", probe_target["port"]))
                if not new_host or not 1 <= new_port <= 65535:
                    raise ValueError
            except (TypeError, ValueError):
                self.send_json({"error": "Invalid probe host or port"}, 400)
                return

            with lock:
                sample_interval = interval
                probe_target["host"] = new_host
                probe_target["port"] = new_port

            broadcast_sse("state", build_api_data())
            self.send_json({"ok": True})
            return

        if path == "/api/alerts":
            try:
                updated = dict(alert_config)

                for key in ("cpu_temp", "gpu_temp", "cpu", "ram", "latency"):
                    if key in data:
                        updated[key] = float(data[key])
                        if not 0 <= updated[key] <= 10000:
                            raise ValueError

                for key in (
                    "hold_seconds",
                    "cooldown_seconds",
                    "hysteresis",
                ):
                    if key in data:
                        updated[key] = float(data[key])
                        if not 0 <= updated[key] <= 86400:
                            raise ValueError

            except (TypeError, ValueError):
                self.send_json({"error": "Invalid alert threshold"}, 400)
                return

            with lock:
                alert_config.update(updated)

            broadcast_sse("state", build_api_data())
            self.send_json({"ok": True})
            return

        if path == "/api/pause":
            with lock:
                paused = bool(data.get("paused", False))

            broadcast_sse("state", build_api_data())
            self.send_json({"ok": True, "paused": paused})
            return

        if path == "/api/speedtest":
            with speed_lock:
                if not speed_state["running"]:
                    speed_state = {
                        "running": True,
                        "result": None,
                        "error": None,
                    }
                    threading.Thread(
                        target=run_speed_test, daemon=True
                    ).start()
                result = dict(speed_state)

            broadcast_sse("state", build_api_data())
            self.send_json(result)
            return

        if path == "/api/process/kill":
            try:
                pid = int(data.get("pid"))
            except (TypeError, ValueError):
                self.send_json({"error": "Valid PID is required"}, 400)
                return

            if pid <= 4 or pid == os.getpid():
                self.send_json(
                    {"error": "Refusing to terminate protected system/monitor PID"},
                    403,
                )
                return

            try:
                proc = psutil.Process(pid)
                name = proc.name()
                proc.terminate()
                self.send_json({"ok": True, "pid": pid, "name": name})
                return
            except psutil.NoSuchProcess:
                self.send_json({"error": f"Process {pid} no longer exists"}, 404)
                return
            except psutil.AccessDenied:
                self.send_json(
                    {"error": f"Access denied terminating PID {pid}"}, 403
                )
                return
            except psutil.Error as exc:
                self.send_json({"error": str(exc)}, 500)
                return

        if path == "/api/session/start":
            name = str(data.get("name", "Session")).strip()[:60] or "Session"

            with lock:
                if active_session is not None:
                    self.send_json(
                        {"error": "A session is already running"}, 409
                    )
                    return

                active_session = {
                    "id": str(int(time.time() * 1000)),
                    "name": name,
                    "started": datetime.now().astimezone().isoformat(
                        timespec="seconds"
                    ),
                    "samples": [],
                }

            broadcast_sse("state", build_api_data())
            self.send_json({"ok": True})
            return

        if path == "/api/session/stop":
            with lock:
                if active_session is None:
                    self.send_json({"error": "No session is running"}, 409)
                    return

                active_session["ended"] = datetime.now().astimezone().isoformat(
                    timespec="seconds"
                )
                sessions.append(active_session)
                sessions[:] = sessions[-30:]
                active_session = None
                save_sessions()

            broadcast_sse("state", build_api_data())
            self.send_json({"ok": True})
            return

        if path == "/api/session/delete":
            session_id = str(data.get("id", ""))
            with lock:
                before = len(sessions)
                sessions[:] = [s for s in sessions if s["id"] != session_id]
                if len(sessions) == before:
                    self.send_json({"error": "Session not found"}, 404)
                    return
                save_sessions()

            broadcast_sse("state", build_api_data())
            self.send_json({"ok": True})
            return

        if path == "/api/session/compare":
            ids = list(dict.fromkeys(str(item) for item in data.get("ids", [])))[:2]

            with lock:
                by_id = {session["id"]: session for session in sessions}
                results = [
                    summarize_session(by_id[session_id])
                    for session_id in ids
                    if session_id in by_id
                ]

            self.send_json({"sessions": results})
            return

        if path == "/api/history/reset":
            with csv_lock:
                for file_path in ROOT.glob("system_history*.csv"):
                    try:
                        file_path.unlink()
                    except OSError:
                        pass

            with lock:
                latest = None
                previous_sample = None
                history.clear()
                events.clear()
                leak_watch.clear()
                active_alerts.clear()
                alert_states.clear()
                process_memory_history.clear()
                latency_history.clear()
                probe_history.clear()
                event_cooldowns.clear()
                cached_network["jitter_ms"] = None
                cached_network["probe_failure_percent"] = 0.0

            broadcast_sse("state", build_api_data())
            self.send_json({"ok": True})
            return

        self.send_error(404)

    def log_message(self, fmt, *args):
        pass


def start_server(host=HOST, preferred_port=PORT, allow_port_fallback=True):
    """Initialize collectors, start monitoring loop, and serve HTTP/SSE in a thread."""
    DATA_ROOT.mkdir(parents=True, exist_ok=True)
    stop_event.clear()
    load_sessions()
    load_recent_history()
    psutil.cpu_percent(None)
    psutil.cpu_percent(None, percpu=True)
    ensure_collectors_started()

    threading.Thread(target=monitor_loop, daemon=True).start()

    try:
        server = MonitorServer((host, preferred_port), Handler)
    except OSError:
        if not allow_port_fallback:
            raise
        server = MonitorServer((host, 0), Handler)

    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, server.server_address[1]


def stop_server(server):
    """Gracefully stop background collectors and HTTP server."""
    stop_event.set()
    with sse_lock:
        clients = list(sse_clients)
    for client_queue in clients:
        try:
            client_queue.put_nowait(None)
        except queue.Full:
            pass
    if server is not None:
        try:
            server.shutdown()
            server.server_close()
        except OSError:
            pass


if __name__ == "__main__":
    srv, bound_port = start_server()
    print(f"Dashboard: http://{HOST}:{bound_port}")
    try:
        while not stop_event.is_set():
            stop_event.wait(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        stop_server(srv)
