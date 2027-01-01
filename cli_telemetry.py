"""Live dashboard telemetry for the full-screen TUI header.

The TUI keeps the existing banner on the left and uses the free space beside it
for two compact framed panels: SESSION STATUS and GPU SPECS.  Everything here
is presentation-only and best-effort: unavailable metrics degrade to ``—``
without errors, and no required dependency is added.
"""

from __future__ import annotations

import os
import sys
import threading
import time

MIN_PANEL_WIDTH = 40
_GPU_INTERVAL = 2.5

Segments = list[tuple[str, str]]


def _clip(text, width: int) -> str:
    text = " ".join(str(text or "").split())
    if width <= 0:
        return ""
    if len(text) <= width:
        return text
    if width == 1:
        return "…"
    return text[:width - 1].rstrip() + "…"


def fmt_tokens(value) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "—"
    if number <= 0:
        return "—"
    if number >= 1_000_000:
        return f"{number / 1_000_000:.1f}M"
    if number >= 10_000:
        return f"{number / 1000:.1f}K"
    if number >= 1000:
        return f"{number / 1000:.2f}K"
    return f"{int(number):,}"


def fmt_uptime(seconds) -> str:
    try:
        total = max(0, int(seconds))
    except (TypeError, ValueError):
        return "—"
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def _default_gpu_sampler():
    try:
        from system_tools import get_gpu_info

        return get_gpu_info()
    except Exception:
        return None


def normalize_gpu(raw) -> dict:
    """Reduce ``system_tools.get_gpu_info()`` output to one useful adapter."""
    if not isinstance(raw, dict):
        return {}
    gpus = raw.get("gpus") or []
    if isinstance(gpus, dict):
        gpus = [gpus]
    if not gpus:
        return {}
    gpu = gpus[0] if isinstance(gpus[0], dict) else {}
    name = gpu.get("name") or gpu.get("Name") or ""
    used = gpu.get("used_vram_mib")
    total = gpu.get("total_vram_mib")
    try:
        used_f = float(used) if used is not None else None
        total_f = float(total) if total is not None else None
    except (TypeError, ValueError):
        used_f = total_f = None
    if used_f is None or total_f is None or total_f <= 0:
        used_f = total_f = None
    return {
        "source": raw.get("source") or "",
        "name": str(name),
        "used_mib": used_f,
        "total_mib": total_f,
        "util": gpu.get("gpu_usage_percent"),
        "temp": gpu.get("temperature_c"),
    }


class Telemetry:
    """Thread-safe snapshot of session, model-speed and GPU telemetry."""

    def __init__(self, ui, store=None, *, sampler=None, session_id: str = ""):
        self.ui = ui
        self.store = store
        self._sampler = sampler or _default_gpu_sampler
        self._lock = threading.RLock()
        self._started = time.monotonic()
        self._session_id = str(session_id or "")
        self._gpu = {}
        self._tps = 0.0
        self._cached_tokens = 0
        self._prompt_tokens = 0
        self._revision = 0
        self._thread = None
        self._stop = threading.Event()

    def set_session(self, session_id) -> None:
        with self._lock:
            self._session_id = str(session_id or "")
            self._revision += 1

    def note_model(self, data: dict) -> None:
        """Capture token speed and prompt-cache usage from an llm_response."""
        if not isinstance(data, dict):
            return
        try:
            tps = float(data.get("gen_tps") or 0.0)
        except (TypeError, ValueError):
            tps = 0.0
        if not tps:
            try:
                completion = float(data.get("completion_tokens") or 0.0)
                elapsed = float(data.get("elapsed_s") or 0.0)
            except (TypeError, ValueError):
                completion = elapsed = 0.0
            if completion > 0 and elapsed > 0:
                tps = completion / max(elapsed, 0.05)
        if tps > 0:
            with self._lock:
                self._tps = tps
        try:
            cached = int(data.get("cached_tokens") or 0)
            prompt = int(data.get("prompt_tokens") or 0)
        except (TypeError, ValueError):
            cached = prompt = 0
        if cached or prompt:
            with self._lock:
                self._cached_tokens = cached
                self._prompt_tokens = prompt
                self._revision += 1

    def sample_gpu(self) -> dict:
        try:
            gpu = normalize_gpu(self._sampler())
        except Exception:
            gpu = {}
        with self._lock:
            self._gpu = gpu
            self._revision += 1
        return gpu

    def start(self) -> None:
        """Begin periodic GPU sampling on a daemon thread."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()

        def loop():
            while not self._stop.is_set():
                gpu = self.sample_gpu()
                # Only nvidia-smi exposes live VRAM; don't re-run a slower
                # adapter fallback (e.g. PowerShell) every few seconds.
                wait = _GPU_INTERVAL if gpu.get("source") == "nvidia-smi" else 60.0
                self._stop.wait(wait)

        self._thread = threading.Thread(target=loop, name="l4g-telemetry", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=1.0)
        self._thread = None

    @property
    def revision(self) -> int:
        with self._lock:
            return self._revision

    def _model_info(self) -> dict:
        info = getattr(self.ui, "_model_info", None)
        return info if isinstance(info, dict) else {}

    def _browser_label(self) -> str:
        try:
            import config

            configured = getattr(config, "AUTOMATION_BROWSER", "brave") or "brave"
        except Exception:
            configured = "brave"
        backend = os.environ.get("LOCAL_4GENT_BROWSER_BACKEND", "patchright").strip() or "patchright"
        labels = {"brave": "Brave", "chrome": "Chrome", "edge": "Edge"}
        browser = labels.get(configured.lower(), configured.title())
        active = False
        try:
            tools_mod = sys.modules.get("tools")
            if tools_mod is not None:
                name = str(getattr(tools_mod, "_browser_name", "") or configured)
                browser = labels.get(name.lower(), name.title())
                active = getattr(tools_mod, "_context", None) is not None
        except Exception:
            pass
        return f"{backend} {browser}" + (" (active)" if active else "")

    def snapshot(self) -> dict:
        ui = self.ui
        info = self._model_info()
        with self._lock:
            session_id = self._session_id
            gpu = dict(self._gpu)
            tps = self._tps
            cached = self._cached_tokens
            prompt = self._prompt_tokens
        context_window = 0
        try:
            context_window = int(info.get("context") or 0)
        except (TypeError, ValueError):
            context_window = 0
        context_used = 0
        try:
            context_used = int(getattr(ui, "context_used", 0) or 0)
        except (TypeError, ValueError):
            context_used = 0
        status_state = ""
        try:
            status_state = str((getattr(ui, "_status", {}) or {}).get("state") or "")
        except Exception:
            status_state = ""
        status_word = {
            "working": "working",
            "attention": "attention",
        }.get(status_state, "idle")
        model = str(info.get("model") or "")
        provider = ""
        if self.store is not None and hasattr(self.store, "model_provider"):
            try:
                provider = str(self.store.model_provider() or "")
            except Exception:
                provider = ""
        engine = provider or ""
        if model:
            engine = f"{engine} · {model}" if engine else model
        return {
            "session_id": session_id,
            "host": str(info.get("host") or "—"),
            "engine": engine or "—",
            "browser": self._browser_label(),
            "uptime": time.monotonic() - self._started,
            "speed_tps": tps,
            "cached_tokens": cached,
            "prompt_tokens": prompt,
            "context_used": context_used,
            "context_window": context_window,
            "status": f"online · {status_word}",
            "gpu": gpu,
        }


# ---------------------------------------------------------------------------
# Panel rendering (semantic role segments; colours follow the active theme)
# ---------------------------------------------------------------------------

def _box(unicode: bool):
    if unicode:
        return "┌", "┐", "└", "┘", "─", "│"
    return "+", "+", "+", "+", "-", "|"


def _panel(title: str, rows: list[Segments], width: int, unicode: bool = True) -> list[Segments]:
    width = max(24, int(width))
    tl, tr, bl, br, hr, vr = _box(unicode)
    title = _clip(title.upper(), max(1, width - 8))
    fill = max(0, width - 5 - len(title))
    top: Segments = [(tl + hr + " ", "rule"), (title, "bold identity"),
                     (" ", "rule"), (hr * fill, "rule"), (tr, "rule")]
    bottom: Segments = [(bl + hr * max(0, width - 2) + br, "rule")]
    body: list[Segments] = []
    inner = max(1, width - 4)
    for row in rows:
        used = sum(len(text) for text, _ in row)
        pad = max(0, inner - used)
        body.append([(vr + " ", "rule"), *row, (" " * pad + " ", "default"), (vr, "rule")])
    return [top] + body + [bottom]


def _field(label: str, value, width: int, *, role: str = "default",
           label_width: int = 11) -> Segments:
    inner = max(1, width - 4)
    lw = max(1, min(label_width, inner - 4))
    shown_label = _clip(label, lw)
    head = f"{shown_label:<{lw}} "
    room = max(1, inner - len(head))
    return [(head, "meta"), (_clip(value, room), role)]


def _vram_row(gpu: dict, width: int) -> Segments:
    used, total = gpu.get("used_mib"), gpu.get("total_mib")
    if not used or not total:
        return _field("VRAM:", "—", width)
    used_gb, total_gb = used / 1024.0, total / 1024.0
    pct = max(0, min(100, round(100 * used / total)))
    prefix = f"{used_gb:.1f} / {total_gb:.1f} GB ["
    suffix = f"] {pct}%"
    inner = max(1, width - 4)
    label = "VRAM:      "
    # Leave a little breathing room; the bar shrinks on narrow panels.
    bar_room = max(3, inner - len(label) - len(prefix) - len(suffix))
    bar_width = max(3, min(18, bar_room))
    filled = max(0, min(bar_width, round(bar_width * pct / 100)))
    bar = "█" * filled + "░" * (bar_width - filled)
    return [(label, "meta"), (prefix, "default"), (bar, "good"),
            (suffix, "default")]


def render_telemetry(snap: dict, width: int, *, unicode: bool = True) -> list[Segments]:
    """Render the two stacked dashboard panels for the right header column."""
    width = max(24, int(width))
    session_rows: list[Segments] = [
        _field("Session ID:", snap.get("session_id") or "—", width),
        _field("Host:", snap.get("host") or "—", width),
        _field("Engine:", snap.get("engine") or "—", width),
        _field("Browser:", snap.get("browser") or "—", width),
        _field("Uptime:", fmt_uptime(snap.get("uptime")), width),
        _field("Commands:", "/tasks /sessions /c /theme", width),
    ]
    gpu = snap.get("gpu") or {}
    used = snap.get("context_used") or 0
    window = snap.get("context_window") or 0
    if window > 0:
        pct = max(0, min(100, round(100 * used / window)))
        context_text = f"{pct}% ({fmt_tokens(used)} / {fmt_tokens(window)})"
    else:
        context_text = "—"
    cached = snap.get("cached_tokens") or 0
    if cached:
        kv_text = f"cached prefix ({fmt_tokens(cached)} tokens)"
    else:
        kv_text = "—"
    speed = snap.get("speed_tps") or 0
    speed_text = f"{speed:.1f} tok/s" if speed > 0 else "—"
    gpu_rows: list[Segments] = [
        _vram_row(gpu, width),
        _field("GPU:", gpu.get("name") or "—", width),
        _field("Speed:", speed_text, width),
        _field("KV Cache:", kv_text, width),
        _field("Context:", context_text, width),
        _field("Status:", snap.get("status") or "—", width),
    ]
    session_panel = _panel("SESSION STATUS", session_rows, width, unicode)
    gpu_panel = _panel("GPU SPECS", gpu_rows, width, unicode)
    return session_panel + [[]] + gpu_panel
