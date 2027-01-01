"""Read-only PC diagnostics, with explicit units and bounded output."""
from __future__ import annotations

import csv
import json
import os
import platform
import shutil
import socket
import subprocess
from datetime import datetime

import psutil

_GIB = 1024 ** 3
_MIB = 1024 ** 2


def _gib(value):
    return round(value / _GIB, 2)


def get_memory_info():
    """Physical RAM. 'Available' includes reclaimable memory; 'free' does not."""
    mem = psutil.virtual_memory()
    try:
        swap = psutil.swap_memory()
    except (RuntimeError, OSError):
        swap = None
    return {
        "total_gib": _gib(mem.total),
        "available_gib": _gib(mem.available),
        "used_gib": _gib(mem.total - mem.available),
        "used_percent": mem.percent,
        "swap_total_gib": _gib(swap.total) if swap else None,
        "swap_used_gib": _gib(swap.used) if swap else None,
    }


def _cpu_name():
    if os.name == "nt":
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                               r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as key:
                return winreg.QueryValueEx(key, "ProcessorNameString")[0].strip()
        except OSError:
            pass
    return os.environ.get("PROCESSOR_IDENTIFIER") or platform.processor() or "unknown"


def get_system_info():
    """Hardware and operating system overview, including current CPU load."""
    try:
        freq = psutil.cpu_freq()
    except (RuntimeError, OSError):
        freq = None
    try:
        cpu_usage = psutil.cpu_percent(interval=0.2)
    except (RuntimeError, OSError):
        cpu_usage = None
    return {
        "os": platform.platform(),
        "architecture": platform.machine(),
        "cpu": _cpu_name(),
        "physical_cores": psutil.cpu_count(logical=False),
        "logical_cores": psutil.cpu_count(logical=True),
        "cpu_usage_percent": cpu_usage,
        "current_cpu_mhz": round(freq.current) if freq else None,
        "boot_time_local": datetime.fromtimestamp(psutil.boot_time()).isoformat(timespec="seconds"),
        "memory": get_memory_info(),
    }


def _run_readonly(argv, timeout=8):
    return subprocess.run(argv, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def get_gpu_info():
    """Use NVIDIA telemetry when available; otherwise identify Windows adapters."""
    smi = shutil.which("nvidia-smi")
    if not smi and os.name == "nt":
        candidate = os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"),
                                 "NVIDIA Corporation", "NVSMI", "nvidia-smi.exe")
        if os.path.isfile(candidate):
            smi = candidate
    if smi:
        keys = ("index", "name", "memory.total", "memory.used", "memory.free",
                "utilization.gpu", "temperature.gpu")
        try:
            proc = _run_readonly([smi, "--query-gpu=" + ",".join(keys),
                                  "--format=csv,noheader,nounits"])
            if proc.returncode == 0 and proc.stdout.strip():
                def number(raw):
                    try:
                        return float(raw.strip())
                    except ValueError:
                        return None
                gpus = []
                for row in csv.reader(proc.stdout.splitlines(), skipinitialspace=True):
                    if len(row) != len(keys):
                        continue
                    gpus.append(dict(zip(
                        ("index", "name", "total_vram_mib", "used_vram_mib",
                         "free_vram_mib", "gpu_usage_percent", "temperature_c"),
                        [number(row[0]), row[1]] + [number(value) for value in row[2:]],
                    )))
                if gpus:
                    return {"source": "nvidia-smi", "gpus": gpus}
        except (OSError, subprocess.TimeoutExpired):
            pass
    if os.name == "nt":
        try:
            proc = _run_readonly(["powershell", "-NoLogo", "-NoProfile", "-NonInteractive",
                "-Command", "Get-CimInstance Win32_VideoController | Select-Object Name,DriverVersion | ConvertTo-Json -Compress"])
            if proc.returncode == 0 and proc.stdout.strip():
                data = json.loads(proc.stdout)
                return {"source": "Windows display adapters", "gpus": data if isinstance(data, list) else [data],
                        "note": "Live VRAM, utilization and temperature are unavailable from this source."}
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass
    return "ERROR: No supported GPU telemetry or adapter information is available."


def get_disk_info(path=""):
    """Storage capacity and free space for a path or all mounted local drives."""
    if path:
        path = os.path.expanduser(path)
        try:
            usage = psutil.disk_usage(path)
        except OSError as exc:
            return f"ERROR: cannot inspect {path}: {exc}"
        return {"path": os.path.abspath(path), "total_gib": _gib(usage.total),
                "free_gib": _gib(usage.free), "used_gib": _gib(usage.used), "used_percent": usage.percent}
    drives = []
    for partition in psutil.disk_partitions(all=False):
        try:
            usage = psutil.disk_usage(partition.mountpoint)
        except OSError:
            continue
        drives.append({"drive": partition.device, "mount": partition.mountpoint,
                       "filesystem": partition.fstype, "total_gib": _gib(usage.total),
                       "free_gib": _gib(usage.free), "used_gib": _gib(usage.used),
                       "used_percent": usage.percent})
    return {"drives": drives}


def get_network_info():
    """Local network adapters and addresses. Does not test internet connectivity."""
    stats = psutil.net_if_stats()
    interfaces = []
    for name, addresses in psutil.net_if_addrs().items():
        status = stats.get(name)
        interfaces.append({
            "name": name, "up": status.isup if status else None,
            "link_speed_mbps": status.speed if status and status.speed > 0 else None,
            "ip_addresses": [addr.address for addr in addresses
                             if addr.family in (socket.AF_INET, socket.AF_INET6)],
        })
    return {"interfaces": interfaces, "note": "Link state is local; internet reachability was not tested."}


def get_process_usage(limit=10, sort_by="memory", name=""):
    """Rank processes by resident RAM or sampled CPU, optionally filter by name."""
    limit = max(1, min(30, int(limit)))
    if sort_by not in ("memory", "cpu"):
        return "ERROR: sort_by must be memory or cpu."
    procs = []
    for process in psutil.process_iter(["pid", "name", "memory_info"]):
        try:
            info = process.info
            if name and name.casefold() not in (info["name"] or "").casefold():
                continue
            if sort_by == "cpu":
                process.cpu_percent(None)
            procs.append(process)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    if sort_by == "cpu":
        import time
        time.sleep(0.25)
    rows = []
    for process in procs:
        try:
            mem = process.info.get("memory_info")
            cpu = process.cpu_percent(None) if sort_by == "cpu" else None
            rows.append({"pid": process.pid, "name": process.info["name"],
                         "rss_mib": round(mem.rss / _MIB, 1) if mem else None,
                         "cpu_percent": cpu})
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    key = "cpu_percent" if sort_by == "cpu" else "rss_mib"
    rows.sort(key=lambda row: row[key] if row[key] is not None else -1, reverse=True)
    return {"sorted_by": sort_by, "processes": rows[:limit],
            "note": "Process CPU can exceed 100% across cores; RSS can include shared memory."}


FUNCTIONS = {fn.__name__: fn for fn in (
    get_memory_info, get_system_info, get_gpu_info, get_disk_info,
    get_network_info, get_process_usage,
)}


def _schema(name, description, properties=None):
    return {"type": "function", "function": {"name": name, "description": description,
            "parameters": {"type": "object", "properties": properties or {}}}}


TOOL_SCHEMAS = [
    _schema("get_memory_info", "Read live physical RAM available, total, used and swap in GiB. Use for free RAM/memory questions."),
    _schema("get_system_info", "Read OS, CPU model/cores/load/frequency, boot time and RAM. Use for PC specs or CPU usage."),
    _schema("get_gpu_info", "Read GPU name, VRAM total/used/free in MiB, GPU usage and temperature when supported."),
    _schema("get_disk_info", "Read disk total, free and used space in GiB for local drives or a path.",
            {"path": {"type": "string", "description": "Optional drive or path, e.g. C:/ or D:/"}}),
    _schema("get_network_info", "Read local network adapters, link state, speed and IP addresses."),
    _schema("get_process_usage", "List top processes by RAM or sampled CPU use. Can filter by process name.",
            {"limit": {"type": "integer", "description": "Default 10, max 30"},
             "sort_by": {"type": "string", "enum": ["memory", "cpu"]},
             "name": {"type": "string", "description": "Optional process name substring"}}),
]
