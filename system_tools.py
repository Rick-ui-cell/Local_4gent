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


def _summarize_monitors(rows):
    """Shape monitor records into a stable public layout and union bounds."""
    if not rows:
        return {"monitor_count": 0, "virtual_desktop": None, "monitors": []}
    ordered = sorted(rows, key=lambda row: (not bool(row.get("primary")), str(row.get("device") or "")))
    monitors = []
    virtual_left = virtual_top = virtual_right = virtual_bottom = None
    for index, row in enumerate(ordered, start=1):
        left, top, right, bottom = (int(row[key]) for key in ("left", "top", "right", "bottom"))
        work_left, work_top, work_right, work_bottom = (
            int(row[key]) for key in ("work_left", "work_top", "work_right", "work_bottom")
        )
        width, height = max(0, right - left), max(0, bottom - top)
        rotation = int(row.get("rotation_degrees") or 0) % 360
        dpi = int(row.get("dpi") or 96)
        monitors.append({
            "index": index,
            "device": str(row.get("device") or f"DISPLAY{index}"),
            "primary": bool(row.get("primary")),
            "bounds": {"left": left, "top": top, "right": right, "bottom": bottom,
                       "width": width, "height": height},
            "work_area": {"left": work_left, "top": work_top, "right": work_right,
                          "bottom": work_bottom, "width": max(0, work_right - work_left),
                          "height": max(0, work_bottom - work_top)},
            "mode": {
                "width": int(row.get("mode_width") or width),
                "height": int(row.get("mode_height") or height),
                "orientation": "portrait" if width < height else "landscape",
                "rotation_degrees": rotation,
                "refresh_hz": row.get("refresh_hz"),
            },
            "dpi": dpi,
            "scale_percent": int(round(dpi * 100 / 96)),
        })
        virtual_left = left if virtual_left is None else min(virtual_left, left)
        virtual_top = top if virtual_top is None else min(virtual_top, top)
        virtual_right = right if virtual_right is None else max(virtual_right, right)
        virtual_bottom = bottom if virtual_bottom is None else max(virtual_bottom, bottom)
    virtual = {
        "left": virtual_left, "top": virtual_top, "right": virtual_right, "bottom": virtual_bottom,
        "width": max(0, virtual_right - virtual_left),
        "height": max(0, virtual_bottom - virtual_top),
    }
    return {
        "monitor_count": len(monitors),
        "virtual_desktop": virtual,
        "monitors": monitors,
        "note": ("Coordinates are physical pixels. Use bounds for screen coordinates and "
                 "work_area for non-maximized window placement."),
    }


def _windows_monitors():
    """Enumerate Windows monitors (temporary per-thread DPI awareness)."""
    import ctypes
    from ctypes import wintypes

    class RECT(ctypes.Structure):
        _fields_ = [("left", wintypes.LONG), ("top", wintypes.LONG),
                    ("right", wintypes.LONG), ("bottom", wintypes.LONG)]

    class MONITORINFOEXW(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", RECT), ("rcWork", RECT),
                    ("dwFlags", wintypes.DWORD), ("szDevice", wintypes.WCHAR * 32)]

    # Only the fields up to dmDisplayFrequency are needed, but the full layout
    # keeps ctypes.sizeof(DEVMODEW) correct for EnumDisplaySettingsW.
    class DEVMODEW(ctypes.Structure):
        _fields_ = [
            ("dmDeviceName", wintypes.WCHAR * 32), ("dmSpecVersion", wintypes.WORD),
            ("dmDriverVersion", wintypes.WORD), ("dmSize", wintypes.WORD),
            ("dmDriverExtra", wintypes.WORD), ("dmFields", wintypes.DWORD),
            ("dmPositionX", wintypes.LONG), ("dmPositionY", wintypes.LONG),
            ("dmDisplayOrientation", wintypes.DWORD), ("dmDisplayFixedOutput", wintypes.DWORD),
            ("dmColor", wintypes.SHORT), ("dmDuplex", wintypes.SHORT),
            ("dmYResolution", wintypes.SHORT), ("dmTTOption", wintypes.SHORT),
            ("dmCollate", wintypes.SHORT), ("dmFormName", wintypes.WCHAR * 32),
            ("dmLogPixels", wintypes.WORD), ("dmBitsPerPel", wintypes.DWORD),
            ("dmPelsWidth", wintypes.DWORD), ("dmPelsHeight", wintypes.DWORD),
            ("dmDisplayFlags", wintypes.DWORD), ("dmDisplayFrequency", wintypes.DWORD),
            ("dmICMMethod", wintypes.DWORD), ("dmICMIntent", wintypes.DWORD),
            ("dmMediaType", wintypes.DWORD), ("dmDitherType", wintypes.DWORD),
            ("dmReserved1", wintypes.DWORD), ("dmReserved2", wintypes.DWORD),
            ("dmPanningWidth", wintypes.DWORD), ("dmPanningHeight", wintypes.DWORD),
        ]

    user32 = ctypes.windll.user32
    previous_context = None
    try:
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4. Scoped to this
        # thread and restored so the rest of the process keeps its coordinates.
        set_context = user32.SetThreadDpiAwarenessContext
        set_context.restype = ctypes.c_void_p
        set_context.argtypes = [ctypes.c_void_p]
        previous_context = set_context(ctypes.c_void_p(-4))
    except Exception:
        previous_context = None

    rows = []
    try:
        try:
            shcore = ctypes.windll.shcore
            get_dpi = shcore.GetDpiForMonitor
            get_dpi.restype = ctypes.c_long
            get_dpi.argtypes = [wintypes.HMONITOR, ctypes.c_int,
                                ctypes.POINTER(wintypes.UINT), ctypes.POINTER(wintypes.UINT)]
        except Exception:
            get_dpi = None

        callback_type = ctypes.WINFUNCTYPE(
            ctypes.c_int, wintypes.HMONITOR, wintypes.HDC,
            ctypes.POINTER(RECT), wintypes.LPARAM,
        )

        def collect(hmonitor, _hdc, _rect, _lparam):
            info = MONITORINFOEXW()
            info.cbSize = ctypes.sizeof(MONITORINFOEXW)
            if not user32.GetMonitorInfoW(hmonitor, ctypes.byref(info)):
                return 1
            device = str(info.szDevice or "")
            mode_width = mode_height = refresh_hz = None
            rotation = 0
            mode = DEVMODEW()
            mode.dmSize = ctypes.sizeof(DEVMODEW)
            try:
                if user32.EnumDisplaySettingsW(device, -1, ctypes.byref(mode)):
                    mode_width = int(mode.dmPelsWidth)
                    mode_height = int(mode.dmPelsHeight)
                    refresh_hz = int(mode.dmDisplayFrequency) or None
                    rotation = int(mode.dmDisplayOrientation) * 90
            except Exception:
                pass
            dpi = 96
            if get_dpi is not None:
                try:
                    dpi_x, dpi_y = wintypes.UINT(), wintypes.UINT()
                    if get_dpi(hmonitor, 0, ctypes.byref(dpi_x), ctypes.byref(dpi_y)) == 0 and dpi_x.value:
                        dpi = int(dpi_x.value)
                except Exception:
                    pass
            if dpi == 96:
                try:
                    gdi32 = ctypes.windll.gdi32
                    screen_dc = user32.GetDC(0)
                    if screen_dc:
                        value = int(gdi32.GetDeviceCaps(screen_dc, 88))  # LOGPIXELSX
                        user32.ReleaseDC(0, screen_dc)
                        if value > 0:
                            dpi = value
                except Exception:
                    pass
            rows.append({
                "device": device,
                "primary": bool(int(info.dwFlags) & 1),
                "left": int(info.rcMonitor.left), "top": int(info.rcMonitor.top),
                "right": int(info.rcMonitor.right), "bottom": int(info.rcMonitor.bottom),
                "work_left": int(info.rcWork.left), "work_top": int(info.rcWork.top),
                "work_right": int(info.rcWork.right), "work_bottom": int(info.rcWork.bottom),
                "mode_width": mode_width, "mode_height": mode_height,
                "rotation_degrees": rotation, "refresh_hz": refresh_hz, "dpi": dpi,
            })
            return 1

        callback = callback_type(collect)
        if not user32.EnumDisplayMonitors(0, 0, callback, 0):
            raise OSError("EnumDisplayMonitors failed")
    finally:
        if previous_context:
            try:
                user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(previous_context))
            except Exception:
                pass
    if not rows:
        raise OSError("No display monitors were reported")
    return rows


def get_display_info():
    """Enumerate monitors with pixel bounds, work areas, DPI and orientation."""
    if os.name != "nt":
        return {"error": "Monitor enumeration is supported on Windows only.", "monitors": []}
    try:
        return _summarize_monitors(_windows_monitors())
    except Exception as exc:
        return {"error": f"Could not read display information: {exc}", "monitors": []}


FUNCTIONS = {fn.__name__: fn for fn in (
    get_memory_info, get_system_info, get_gpu_info, get_disk_info,
    get_network_info, get_process_usage, get_display_info,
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
    _schema("get_display_info", "Enumerate monitors in physical pixels: position/size bounds, work area, native mode, orientation, refresh rate and DPI/scale. Use for multi-monitor layout, capture/canvas sizes and window placement instead of guessing screen sizes."),
]
