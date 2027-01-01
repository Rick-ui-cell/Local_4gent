import os, sys, subprocess, time, random, psutil, pyautogui, shutil, sqlite3, ctypes, uuid, json
import re, threading, queue, shlex, weakref
import urllib.request
import urllib.parse
import approvals
import config
from config import SCREENSHOT_DIR, BROWSER_PROFILE_DIR
CHROME_PROFILE = getattr(config, "CHROME_PROFILE", "Default")  # tolerate config.py being regenerated without it
import office_tools
import system_tools
import file_tools
import desktop_tools
import alarm_tools
import api_tools
from harness.terminal import TerminalSession
from harness.vision import screenshot_result
from harness.memory_tools import memory as memory_tool, session_search, MEMORY_TOOL_SCHEMAS

WALLPAPER_DIR = os.path.join(os.path.expanduser("~"), "Pictures", "Wallpapers")
os.makedirs(WALLPAPER_DIR, exist_ok=True)

_BROWSER_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"

pyautogui.FAILSAFE = True
_SPECIAL = {"desktop","documents","downloads","pictures","music","videos"}

def _resolve(path: str) -> str:
    path = os.path.expanduser(path)
    if os.path.isabs(path): return path
    norm = path.replace("\\", "/")
    if norm.split("/", 1)[0].lower() in _SPECIAL:
        return os.path.join(os.path.expanduser("~"), norm)
    return path

# ── PC Tools ──────────────────────────────────────────────────────────────────

def get_browser_history(limit=10):
    """Safely retrieves recent Chrome browsing history without file locks."""
    try:
        local_appdata = os.environ.get("LOCALAPPDATA", "")
        history_path = os.path.join(local_appdata, "Google", "Chrome", "User Data", "Default", "History")
        
        if not os.path.exists(history_path):
            return "ERROR: Chrome history file not found."
            
        temp_path = os.path.join(os.environ.get("TEMP", "/tmp"), f"temp_hist_{int(time.time())}.db")
        shutil.copy2(history_path, temp_path)
        
        conn = sqlite3.connect(temp_path)
        cursor = conn.cursor()
        query = """
            SELECT datetime(last_visit_time/1000000 - 11644473600, 'unixepoch', 'localtime') AS visit_time,
                   title, 
                   url 
            FROM urls 
            WHERE last_visit_time > 0
            ORDER BY last_visit_time DESC 
            LIMIT ?
        """
        cursor.execute(query, (limit,))
        rows = cursor.fetchall()
        conn.close()
        
        try:
            os.remove(temp_path)
        except Exception:
            pass
            
        if not rows:
            return "No history records found."
            
        return "\n".join(f"[{row[0]}] {row[1]} — {row[2]}" for row in rows)
        
    except Exception as e:
        return f"ERROR fetching browser history: {e}"

_APP_ALIASES = {"edge": "msedge.exe", "microsoft edge": "msedge.exe"}

# Packaged Windows apps have no .exe on PATH; these protocol/alias URIs work
# with ShellExecute (os.startfile) when a plain name cannot be launched.
_UWP_ALIASES = {
    "clock": "clock:", "clock app": "clock:", "alarms": "clock:", "alarm": "clock:",
    "calculator": "calculator:", "calc": "calculator:",
    "calendar": "outlookcal:", "mail": "outlookmail:",
    "settings": "ms-settings:", "camera": "microsoft.windows.camera:",
    "photos": "ms-photos:", "store": "ms-windows-store:",
    "microsoft store": "ms-windows-store:", "voice recorder": "ms-screcord:",
}


def _launch_uwp_alias(name):
    """Launch a packaged Windows app by alias; returns output text or None."""
    if os.name != "nt":
        return None
    key = str(name or "").strip().strip('"').lower()
    if key.endswith(".exe"):
        key = key[:-4]
    target = _UWP_ALIASES.get(key)
    if not target:
        return None
    os.startfile(target)
    return f"Launched: {name} (Windows app '{target}')"

def _resolve_app_executable(name):
    """Best-effort absolute executable path for launching an app with arguments."""
    raw = str(name or "").strip().strip('"')
    if not raw:
        return None
    if os.path.isfile(raw):
        return raw
    candidates = [raw] if raw.lower().endswith(".exe") else [raw + ".exe", raw]
    alias = _APP_ALIASES.get(raw.casefold())
    if alias and alias not in candidates:
        candidates.append(alias)
    for candidate in candidates:
        found = shutil.which(candidate)
        if found:
            return found
    if os.name == "nt":
        try:
            import winreg
        except ImportError:
            winreg = None
        if winreg is not None:
            for candidate in candidates:
                for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
                    for sub in (rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{candidate}",
                                rf"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\App Paths\{candidate}"):
                        try:
                            with winreg.OpenKey(root, sub) as key:
                                value, _ = winreg.QueryValueEx(key, "")
                        except OSError:
                            continue
                        path = os.path.expandvars(str(value or "").strip().strip('"'))
                        if path and os.path.isfile(path):
                            return path
    return None

def _split_arguments(arguments):
    if isinstance(arguments, (list, tuple)):
        return [str(a) for a in arguments if str(a)]
    text = str(arguments or "").strip()
    if not text:
        return []
    try:
        parts = shlex.split(text, posix=False)
    except ValueError:
        parts = [text]
    return [p[1:-1] if len(p) >= 2 and p[0] == p[-1] and p[0] in "\"'" else p for p in parts]

def _visible_windows():
    """Return [(hwnd, title, pid)] for visible titled top-level windows (Windows)."""
    if os.name != "nt":
        return []
    try:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        found = []
        callback_type = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

        def collect(hwnd, _lparam):
            try:
                if not user32.IsWindowVisible(hwnd):
                    return True
                length = int(user32.GetWindowTextLengthW(hwnd))
                if length <= 0:
                    return True
                buffer = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buffer, length + 1)
                title = buffer.value.strip()
                if not title:
                    return True
                pid = wintypes.DWORD()
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                found.append((int(hwnd), title, int(pid.value)))
            except Exception:
                pass
            return True

        callback = callback_type(collect)
        user32.EnumWindows(callback, 0)
        return found
    except Exception:
        return []


def _wait_for_new_window(before_handles, pid, wait_seconds):
    """Wait for a new visible window, preferring the launched process id."""
    deadline = time.monotonic() + max(0.2, min(float(wait_seconds), 30.0))
    before = set(before_handles or ())
    while True:
        current = [row for row in _visible_windows() if row[0] not in before]
        if pid is not None:
            owned = [row for row in current if row[2] == int(pid)]
            if owned:
                return owned[0]
        elif current:
            return current[0]
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.15)


def open_application(path_or_name, arguments="", working_directory="", wait_seconds=0):
    try:
        args = _split_arguments(arguments)
        try:
            wait = max(0, min(30, int(wait_seconds or 0)))
        except (TypeError, ValueError):
            return "ERROR: wait_seconds must be an integer between 0 and 30."
        cwd = ""
        if str(working_directory or "").strip():
            cwd = os.path.abspath(_resolve(str(working_directory).strip()))
            if not os.path.isdir(cwd):
                return f"ERROR launching '{path_or_name}': working directory does not exist: {cwd}"
        before = {row[0] for row in _visible_windows()} if wait > 0 else set()
        pid = None
        if args or cwd:
            exe = _resolve_app_executable(path_or_name)
            if not exe:
                return (f"ERROR launching '{path_or_name}' with arguments: executable not found. "
                        "Use the full path to the .exe.")
            launch_options = {"cwd": cwd} if cwd else {}
            proc = subprocess.Popen([exe, *args], **launch_options)
            pid = proc.pid
            launched_text = f"Launched: {path_or_name} {' '.join(args)}".rstrip()
        elif os.name == "nt":
            try:
                os.startfile(path_or_name)
            except OSError:
                launched = _launch_uwp_alias(path_or_name)
                if launched is None:
                    raise
                launched_text = launched
            else:
                launched_text = f"Launched: {path_or_name}"
        elif os.uname().sysname == "Darwin":
            subprocess.Popen(["open", "-a", path_or_name])
            launched_text = f"Launched: {path_or_name}"
        else:
            subprocess.Popen([path_or_name])
            launched_text = f"Launched: {path_or_name}"
        if wait > 0:
            window = _wait_for_new_window(before, pid, wait)
            if window:
                hwnd, title, window_pid = window
                launched_text += f"\nWindow ready: hwnd={hwnd} title={title!r} pid={window_pid}"
            else:
                launched_text += f"\nNo new visible window appeared within {wait}s."
        return launched_text
    except Exception as e: return f"ERROR launching '{path_or_name}': {e}"

def run_shell_command(command):
    blocked = approvals.check_shell(command)
    if blocked: return blocked
    try:
        r = subprocess.run(command, shell=True, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
        return f"exit_code={r.returncode}\nstdout:\n{r.stdout.strip()}\nstderr:\n{r.stderr.strip()}"
    except Exception as e: return f"ERROR running command: {e}"

def list_files(directory):
    try:
        entries = os.listdir(_resolve(directory))
        return "\n".join(entries) if entries else "(empty directory)"
    except Exception as e: return f"ERROR listing '{directory}': {e}"

def find_item(name, location=""):
    base = _resolve(location) if location else os.path.expanduser("~")
    if not os.path.isdir(base): return f"ERROR: '{base}' is not a valid directory."
    matches = []
    for root, dirs, files in os.walk(base):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for entry in list(dirs) + files:
            if name.lower() in entry.lower():
                matches.append(os.path.join(root, entry))
                if len(matches) >= 25: return "\n".join(matches)
    return "\n".join(matches) if matches else f"No matches for '{name}' in {base}"

def read_file(path, max_chars=5000):
    try:
        with open(_resolve(path), "r", encoding="utf-8", errors="replace") as f:
            return f.read(max_chars)
    except Exception as e: return f"ERROR reading '{path}': {e}"

_OFFICE_EXT_TOOLS = {
    ".docx": "word_write_document", ".xlsx": "excel_write_sheet", ".pptx": "powerpoint_create",
}

def write_file(path, content):
    ext = os.path.splitext(path)[1].lower()
    if ext in _OFFICE_EXT_TOOLS:
        return (f"ERROR: '{ext}' is a real Office binary format, not plain text — write_file "
                f"would produce a corrupt file. Use {_OFFICE_EXT_TOOLS[ext]} instead.")
    try:
        p = _resolve(path)
        os.makedirs(os.path.dirname(p), exist_ok=True) if os.path.dirname(p) else None
        with open(p, "w", encoding="utf-8") as f: f.write(content)
        return f"Wrote {len(content)} characters to {p}"
    except Exception as e: return f"ERROR writing '{path}': {e}"

def delete_file(path):
    p = _resolve(path)
    if os.path.isdir(p):
        try:
            n = len(os.listdir(p))
        except Exception:
            n = "?"
        return (f"ERROR: '{p}' is a FOLDER, not a file — delete_file only removes files "
                f"and will never work on a directory (it contains {n} items). "
                f"Use delete_folder(path=\"{p}\") to remove it and everything inside it.")
    if not os.path.exists(p):
        return f"ERROR: '{p}' does not exist. Use list_files on its parent to see what is there."
    if not approvals.in_flight():
        return approvals.request_delete("delete_file", {"path": p})[1]
    try:
        os.remove(p); return f"Deleted file: {p}"
    except PermissionError:
        return (f"ERROR: permission denied deleting '{p}'. Something has it open — "
                f"close that app and call delete_file again.")
    except Exception as e: return f"ERROR deleting '{p}': {e}"

def _folder_stats(p):
    files = dirs = 0; size = 0
    for root, dnames, fnames in os.walk(p):
        dirs += len(dnames); files += len(fnames)
        for f in fnames:
            try: size += os.path.getsize(os.path.join(root, f))
            except OSError: pass
    return files, dirs, size

def delete_folder(path, dry_run=False):
    if isinstance(dry_run, str):
        dry_run = dry_run.strip().lower() in ("true", "1", "yes")
    p = _resolve(path)
    if os.path.isfile(p):
        return (f"ERROR: '{p}' is a FILE, not a folder — use delete_file(path=\"{p}\") "
                f"instead.")
    if not os.path.isdir(p):
        return f"ERROR: folder '{p}' does not exist. Use list_files on its parent to see what is there."

    try:
        files, dirs, size = _folder_stats(p)
    except Exception as e:
        return f"ERROR inspecting '{p}': {e}"

    summary = (f"{files} files and {dirs} sub-folders, {size / 1048576:.1f} MB, at '{p}'")
    if dry_run:
        return f"WOULD DELETE: {summary}. Nothing was removed — call again with dry_run=false to confirm."

    if not approvals.in_flight():
        return approvals.request_delete("delete_folder", {"path": p})[1]

    try:
        shutil.rmtree(p)
        return f"SUCCESS: deleted folder '{p}' ({summary})."
    except PermissionError:
        return (f"ERROR: permission denied deleting '{p}'. A file inside is open or "
                f"read-only — close the app using it, then call delete_folder again.")
    except Exception as e: return f"ERROR deleting folder '{p}': {e}"

def list_pending_approvals():
    items = approvals.pending()
    if not items: return "No actions are waiting for approval."
    return "\n".join(f"[{i['id']}] ({i['kind']}) {i['summary']}" for i in items)

def request_payment_confirmation(item, amount="", url="", selector=""):
    if not all(str(v).strip() for v in (item, amount, url, selector)):
        return "ERROR: supply item, amount, current URL and exact selector."
    try:
        current_url, label = _run(lambda page: (page.url, _control_label(_browser_target(page, selector))))
    except Exception as exc:
        return f"ERROR: cannot verify payment control: {exc}"
    if url != current_url:
        return f"ERROR: payment page changed. Current URL: {current_url}"
    _, block = approvals.request_payment_confirmation(item, amount, url, selector, label)
    return block

def create_directory(path):
    try:
        p = _resolve(path); os.makedirs(p, exist_ok=True); return f"Created directory: {p}"
    except Exception as e: return f"ERROR creating directory '{path}': {e}"

def get_running_processes(limit=30):
    procs = []
    for p in psutil.process_iter(["pid", "name"]):
        procs.append(f"{p.info['pid']}\t{p.info['name']}")
        if len(procs) >= limit: break
    return "\n".join(procs)

def kill_process(pid):
    try:
        proc = psutil.Process(pid); name = proc.name(); proc.terminate()
        gone, alive = psutil.wait_procs([proc], timeout=3)
        if gone: return f"SUCCESS: process {pid} ({name}) closed."
        alive[0].kill(); psutil.wait_procs(alive, timeout=2)
        return f"SUCCESS: process {pid} ({name}) force-killed."
    except psutil.NoSuchProcess: return f"SUCCESS: process {pid} already gone."
    except Exception as e: return f"ERROR terminating pid {pid}: {e}"

def close_application(name):
    nl = name.lower()
    matched = [p for p in psutil.process_iter(["pid","name"]) if nl in (p.info.get("name") or "").lower()]
    if not matched: return f"NOT FOUND: no running process matches '{name}'."
    for p in matched:
        try: p.terminate()
        except Exception: pass
    gone, alive = psutil.wait_procs(matched, timeout=3)
    for p in alive:
        try: p.kill()
        except Exception: pass
    if alive: psutil.wait_procs(alive, timeout=2)
    desc = ", ".join(f"{p.info.get('name','?')} (PID {p.pid})" for p in matched)
    return f"SUCCESS: closed and confirmed gone — {desc}"

def take_screenshot():
    path = os.path.join(SCREENSHOT_DIR, f"screen_{uuid.uuid4().hex}.png")
    pyautogui.screenshot().save(path)
    return screenshot_result(path, "Desktop screenshot", getattr(config, "LLM_VISION_MAX_EDGE", 1280))

def move_mouse(x, y):
    pyautogui.moveTo(x, y, duration=0.3); return f"Moved mouse to ({x}, {y})"

def click(x, y, button="left"):
    pyautogui.click(x=x, y=y, button=button); return f"Clicked ({button}) at ({x}, {y})"

def type_text(text):
    pyautogui.typewrite(text, interval=0.02); return "Typed text into focused control."

def press_key(key):
    keys = key.split("+")
    pyautogui.hotkey(*keys) if len(keys) > 1 else pyautogui.press(key)
    return f"Pressed: {key}"

# ── Download + Wallpaper + Volume ─────────────────────────────────────────────

_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".bmp", ".webp"}

def download_file(url, dest_name=""):
    """Download a URL to disk with browser headers (handles CDN hotlink blocks).
    Never invent a path — returns the real saved path or ERROR."""
    try:
        if not url.lower().startswith(("http://", "https://")):
            return f"ERROR: not a URL: '{url}'"
        parsed = urllib.parse.urlparse(url)
        base = os.path.basename(parsed.path) or ""
        name = dest_name.strip() or base
        if not name or "." not in name:
            # Guess extension from URL, default jpg
            ext = os.path.splitext(base)[1].lower() or ".jpg"
            if ext not in _IMAGE_EXTS:
                ext = ".jpg"
            name = f"dl_{uuid.uuid4().hex[:8]}{ext}"
        # Sanitize filename (Windows-safe)
        name = "".join(c for c in name if c not in '<>:"/\\|?*').strip() or f"dl_{uuid.uuid4().hex[:8]}.jpg"
        dest = os.path.join(WALLPAPER_DIR, name)
        req = urllib.request.Request(url, headers={
            "User-Agent": _BROWSER_UA,
            "Referer": f"{parsed.scheme}://{parsed.netloc}/",
            "Accept": "image/*,*/*",
        })
        with urllib.request.urlopen(req, timeout=30) as resp, open(dest, "wb") as f:
            shutil.copyfileobj(resp, f)
        if os.path.getsize(dest) < 1024:
            os.remove(dest)
            return f"ERROR downloading '{url}': file too small (likely blocked/HTML page)."
        return dest
    except Exception as e:
        return f"ERROR downloading '{url}': {e}"

def get_wallpaper():
    """Return the current Windows wallpaper path (for verification)."""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Control Panel\Desktop") as k:
            val, _ = winreg.QueryValueEx(k, "WallPaper")
            return val or "(none set)"
    except Exception as e:
        return f"ERROR reading wallpaper: {e}"

def set_wallpaper(path_or_url):
    """Set the Windows desktop wallpaper from a local path or http(s) URL.
    Downloads URLs via download_file, converts webp→jpg if PIL is available,
    applies via SystemParametersInfoW, then verifies. Returns SUCCESS or ERROR —
    never claim success without verification."""
    try:
        src = (path_or_url or "").strip().strip('"').strip("'")
        if not src:
            return "ERROR: empty path_or_url."
        local = src
        if src.lower().startswith(("http://", "https://")):
            local = download_file(src)
            if local.startswith("ERROR"):
                return local  # propagate — do NOT fall back to a random image
        else:
            local = _resolve(src)
            if not os.path.isfile(local):
                return f"ERROR: file not found: '{local}'"
        # Convert webp → jpg when possible (Windows wallpaper rejects webp)
        ext = os.path.splitext(local)[1].lower()
        if ext == ".webp":
            try:
                from PIL import Image
                jpg = os.path.splitext(local)[0] + ".jpg"
                Image.open(local).convert("RGB").save(jpg, "JPEG", quality=92)
                local = jpg
            except ImportError:
                return f"ERROR: '{local}' is webp and PIL is not installed (pip install pillow)."
            except Exception as e:
                return f"ERROR converting webp: {e}"
        local = os.path.abspath(local)
        if os.name != "nt":
            return "ERROR: set_wallpaper only supports Windows."
        SPI_SETDESKWALLPAPER = 20
        res = ctypes.windll.user32.SystemParametersInfoW(SPI_SETDESKWALLPAPER, 0, local, 3)
        if not res:
            return f"ERROR: SystemParametersInfoW failed for '{local}'"
        time.sleep(0.5)
        current = get_wallpaper()
        if os.path.normcase(os.path.abspath(current)) == os.path.normcase(local):
            return f"SUCCESS: wallpaper set to {local}"
        # Registry may normalize/transcode the path — accept if apply call succeeded
        return f"SUCCESS: wallpaper set to {local} (SystemParametersInfoW ok, registry reports: {current})"
    except Exception as e:
        return f"ERROR setting wallpaper: {e}"

def set_volume(level):
    """Set system volume 0-100 (approximate, via media keys). Mute at 0."""
    try:
        level = max(0, min(100, int(level)))
    except Exception:
        return f"ERROR: level must be 0-100, got '{level}'"
    try:
        if level == 0:
            pyautogui.press("volumemute")
            return "SUCCESS: volume muted (0)"
        # Unmute first (toggle may mute — press twice pattern is unreliable,
        # so tap volumeup to guarantee unmuted state), then normalize:
        # 50 ups ≈ max, then downs to target. Each key ≈ 2%.
        for _ in range(50):
            pyautogui.press("volumeup")
        for _ in range((100 - level) // 2):
            pyautogui.press("volumedown")
        return f"SUCCESS: volume set to ~{level}"
    except Exception as e:
        return f"ERROR setting volume: {e}"

# ── Browser Tools ─────────────────────────────────────────────────────────────
# One browser-engine controller on one dedicated worker thread (sync engines are
# thread-bound). Patchright is the default because its patched Chromium driver
# avoids common CDP/automation fingerprint leaks that make sites render or behave
# differently; standard Playwright remains available with
# LOCAL_4GENT_BROWSER_BACKEND=playwright. The agent owns a separate persistent
# automation profile for each browser. The user logs in once inside the agent's
# browser window; that browser keeps its own session across restarts. Personal
# browser profiles are never copied or attached.

AUTOMATION_BROWSERS = ("brave", "chrome", "edge")
_BROWSER_LABELS = {"brave": "Brave", "chrome": "Chrome", "edge": "Microsoft Edge"}


def _configured_browser_backend():
    """Return the selected browser engine: patchright (default) or playwright."""
    raw = str(os.environ.get("LOCAL_4GENT_BROWSER_BACKEND", "patchright") or "")
    name = raw.strip().lower().replace("_", "").replace("-", "")
    if not name or name in ("patchright", "patch", "auto"):
        return "patchright"
    if name in ("playwright", "pw"):
        return "playwright"
    raise ValueError(
        "LOCAL_4GENT_BROWSER_BACKEND must be 'patchright' or 'playwright'."
    )


def _resolve_sync_playwright():
    backend = _configured_browser_backend()
    if backend == "patchright":
        try:
            from patchright.sync_api import sync_playwright as launch_sync
        except ImportError as exc:
            raise RuntimeError(
                "Patchright is not installed. Run 'python -m pip install patchright' "
                "or set LOCAL_4GENT_BROWSER_BACKEND=playwright."
            ) from exc
        return launch_sync, backend
    from playwright.sync_api import sync_playwright as launch_sync
    return launch_sync, backend


def sync_playwright():
    """Return the configured engine's sync_playwright factory (lazy import)."""
    return _resolve_sync_playwright()[0]()


_playwright = _context = _page = None
_browser_name = ""
_CLOSED = ("has been closed", "Target closed", "Target page", "Browser closed")
AGENT_DOWNLOAD_DIR = getattr(
    config, "AGENT_DOWNLOAD_DIR", os.path.join(os.path.expanduser("~"), "Downloads", "Local_4gent")
)


def _normalize_browser(browser):
    """Return a canonical browser key ('' means 'use the default')."""
    raw = str(browser or "").strip().lower()
    if not raw:
        return ""
    aliases = {
        "brave": "brave", "brave browser": "brave",
        "chrome": "chrome", "google chrome": "chrome", "chromium": "chrome",
        "edge": "edge", "msedge": "edge", "ms edge": "edge", "microsoft edge": "edge",
    }
    name = aliases.get(raw)
    if name is None:
        raise ValueError(f"Unsupported browser '{browser}'. Choose one of: brave, chrome, edge.")
    return name


def _browser_exe(name):
    name = _normalize_browser(name)
    if name not in AUTOMATION_BROWSERS:
        return None
    override = os.environ.get(f"LOCAL_4GENT_BROWSER_EXE_{name.upper()}", "").strip()
    if override and os.path.isfile(override):
        return override
    pf = os.environ.get("PROGRAMFILES", r"C:\Program Files")
    pf86 = os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")
    local = os.environ.get("LOCALAPPDATA", os.path.expandvars(r"%LOCALAPPDATA%"))
    candidates = {
        "brave": [
            os.path.join(pf, "BraveSoftware", "Brave-Browser", "Application", "brave.exe"),
            os.path.join(pf86, "BraveSoftware", "Brave-Browser", "Application", "brave.exe"),
            os.path.join(local, "BraveSoftware", "Brave-Browser", "Application", "brave.exe"),
        ],
        "chrome": [
            os.path.join(pf, "Google", "Chrome", "Application", "chrome.exe"),
            os.path.join(pf86, "Google", "Chrome", "Application", "chrome.exe"),
            os.path.join(local, "Google", "Chrome", "Application", "chrome.exe"),
        ],
        "edge": [
            os.path.join(pf86, "Microsoft", "Edge", "Application", "msedge.exe"),
            os.path.join(pf, "Microsoft", "Edge", "Application", "msedge.exe"),
            os.path.join(local, "Microsoft", "Edge", "Application", "msedge.exe"),
        ],
    }.get(name, [])
    seen = set()
    for candidate in candidates:
        key = os.path.normcase(os.path.normpath(candidate))
        if key in seen:
            continue
        seen.add(key)
        if os.path.isfile(candidate):
            return candidate
    return None


def _profile_dir(name):
    folder = os.path.join(BROWSER_PROFILE_DIR, _normalize_browser(name))
    os.makedirs(folder, exist_ok=True)
    return folder


def _default_browser():
    preferred = (
        getattr(config, "AUTOMATION_BROWSER", "")
        or os.environ.get("LOCAL_4GENT_BROWSER", "")
        or "brave"
    )
    try:
        preferred = _normalize_browser(preferred)
    except ValueError:
        preferred = "brave"
    order = [preferred] + [name for name in AUTOMATION_BROWSERS if name != preferred]
    for name in order:
        if _browser_exe(name):
            return name
    raise RuntimeError(
        "No supported automation browser was found. Install Brave, Chrome or Edge, "
        "or set LOCAL_4GENT_BROWSER_EXE_BRAVE / _CHROME / _EDGE to the executable path."
    )


def _installed_browsers():
    found = []
    for name in AUTOMATION_BROWSERS:
        exe = _browser_exe(name)
        if exe:
            found.append((name, exe))
    return found


def _browser_args(backend=None):
    # --start-maximized only works with an unconstrained viewport (no_viewport=True
    # in _launch) and no --window-position override. --test-type is always set
    # because Patchright itself adds --disable-blink-features=AutomationControlled
    # and Chromium shows an unsupported-command-line-flag infobar for it unless
    # test-type is present. Patchright already patches Chromium's default
    # automation args, so the extra AutomationControlled flag is only needed by
    # the standard Playwright fallback.
    backend = backend or _configured_browser_backend()
    args = [
        "--test-type",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-session-crashed-bubble",
        "--hide-crash-restore-bubble",
        "--disable-background-timer-throttling",
        "--disable-backgrounding-occluded-windows",
        "--disable-renderer-backgrounding",
        "--disable-features=CalculateNativeWinOcclusion",
        "--start-maximized",
    ]
    if backend == "playwright":
        args = ["--disable-blink-features=AutomationControlled", *args]
    return args


def _maximize_profile_window(profile):
    """Best-effort: maximize and foreground this automation profile's browser window.

    --start-maximized normally does this, but window managers / Chromium session
    restore can still open the window at a default size. Only top-level windows
    owned by browser processes using *this* automation profile are touched.
    """
    if os.name != "nt":
        return
    pids = set(_profile_browser_pids(profile))
    if not pids:
        return
    try:
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        callback_type = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

        def each(hwnd, _lparam):
            try:
                owner = wintypes.DWORD()
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
                if owner.value not in pids or not user32.IsWindowVisible(hwnd):
                    return True
                length = user32.GetWindowTextLengthW(hwnd)
                if length <= 0:
                    return True
                rect = wintypes.RECT()
                user32.GetWindowRect(hwnd, ctypes.byref(rect))
                # Skip popups/bubbles (translate prompts, permission chips, etc.).
                if (rect.right - rect.left) < 400 or (rect.bottom - rect.top) < 300:
                    return True
                if not user32.IsZoomed(hwnd):
                    user32.ShowWindow(hwnd, 3)  # SW_MAXIMIZE
                user32.SetForegroundWindow(hwnd)
            except Exception:
                pass
            return True

        user32.EnumWindows(callback_type(each), 0)
    except Exception:
        # Window placement is cosmetic; never block opening a page on it.
        pass


_BROWSER_PROCESS_NAMES = ("brave.exe", "chrome.exe", "msedge.exe")


def _profile_browser_pids(profile):
    """PIDs of browser processes currently using this automation profile dir."""
    target = os.path.normcase(os.path.abspath(profile))
    pids = []
    for proc in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            name = (proc.info["name"] or "").lower()
            if name not in _BROWSER_PROCESS_NAMES:
                continue
            cmd = os.path.normcase(" ".join(proc.info["cmdline"] or []))
            if target in cmd:
                pids.append(proc.info["pid"])
        except Exception:
            continue
    return pids


def _prepare_profile(name):
    """Give a persistent automation profile a clean start without losing logins.

    Chromium restores the previous window's tabs when a profile was not shut
    down cleanly. Repeated automated launches then accumulate dozens of
    restored tabs (one renderer each), which makes Playwright's startup
    handshake slow or hang. Clear only saved tab sessions and crash markers;
    cookies, logins, extensions and site storage are untouched.
    """
    folder = _profile_dir(name)
    default_dir = os.path.join(folder, "Default")
    sessions_dir = os.path.join(default_dir, "Sessions")
    for legacy in ("Current Session", "Current Tabs", "Last Session", "Last Tabs"):
        path = os.path.join(default_dir, legacy)
        if os.path.isfile(path):
            try:
                os.remove(path)
            except Exception:
                pass
    if os.path.isdir(sessions_dir):
        for fn in os.listdir(sessions_dir):
            try:
                os.remove(os.path.join(sessions_dir, fn))
            except Exception:
                pass
    prefs_path = os.path.join(default_dir, "Preferences")
    if not os.path.isfile(prefs_path):
        return
    try:
        with open(prefs_path, encoding="utf-8") as fh:
            prefs = json.load(fh)
        if not isinstance(prefs, dict):
            return
        changed = False
        session = prefs.setdefault("session", {})
        if session.get("restore_on_startup") != 5:
            session["restore_on_startup"] = 5  # open the New Tab page
            changed = True
        if session.get("startup_urls"):
            session["startup_urls"] = []
            changed = True
        profile = prefs.setdefault("profile", {})
        if profile.get("exit_type") != "Normal":
            profile["exit_type"] = "Normal"
            changed = True
        if profile.get("exited_cleanly") is not True:
            profile["exited_cleanly"] = True
            changed = True
        if changed:
            tmp = prefs_path + ".agent-tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(prefs, fh)
            os.replace(tmp, prefs_path)
    except Exception:
        # Startup cleanup is best-effort; never block opening a page.
        pass


def _automation_child_processes():
    """Browser/Playwright driver processes owned by this Python process."""
    try:
        children = psutil.Process(os.getpid()).children(recursive=True)
    except Exception:
        return []
    found = []
    for proc in children:
        try:
            name = (proc.name() or "").lower()
            cmd = " ".join(proc.cmdline() or []).lower()
        except Exception:
            continue
        if name in _BROWSER_PROCESS_NAMES:
            found.append(proc)
        elif name == "node.exe" and "driver" in cmd and (
                "playwright" in cmd or "patchright" in cmd):
            found.append(proc)
    return found


def _abort_automation_browser_processes():
    """Kill only this process's automation browser + driver to unstick a hang."""
    procs = _automation_child_processes()
    for proc in procs:
        try:
            proc.kill()
        except Exception:
            pass
    if procs:
        try:
            psutil.wait_procs(procs, timeout=3)
        except Exception:
            pass


_BROWSER_INIT_SCRIPT = """
    Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
"""


def list_chrome_profiles():
    """List automation browsers and their dedicated, persistent profile folders."""
    try:
        lines = ["Automation browsers (log in once inside the agent's browser window; "
                 "each browser keeps its own persistent profile):"]
        default_name = ""
        try:
            default_name = _default_browser()
        except Exception:
            pass
        for name in AUTOMATION_BROWSERS:
            exe = _browser_exe(name)
            folder = os.path.join(BROWSER_PROFILE_DIR, name)
            status = f"installed: {exe}" if exe else "not installed"
            profile_state = "profile exists" if os.path.isdir(folder) else "new profile"
            marker = " [default]" if name == default_name else ""
            lines.append(f"- {name}{marker}: {status}; {folder} ({profile_state})")
        return "\n".join(lines)
    except Exception as e:
        return f"ERROR listing automation browsers: {e}"


def _reset():
    """Close the controller's browser (if any) and stop the browser engine."""
    global _playwright, _context, _page, _browser_name
    context, playwright = _context, _playwright
    _playwright = _context = _page = None
    _browser_name = ""
    if context is not None:
        try:
            context.close()
        except Exception:
            pass
    if playwright is not None:
        try:
            playwright.stop()
        except Exception:
            pass


def _launch(browser=None):
    global _playwright, _context, _page, _browser_name
    name = _normalize_browser(browser) or _default_browser()
    if (_context is not None and _page is not None and _browser_name == name
            and not _page.is_closed()):
        return
    _reset()
    exe = _browser_exe(name)
    if not exe:
        raise RuntimeError(
            f"{_BROWSER_LABELS.get(name, name)} was not found on this PC. "
            f"Installed automation browsers: {', '.join(n for n, _ in _installed_browsers()) or 'none'}."
        )
    profile = _profile_dir(name)
    label = _BROWSER_LABELS.get(name, name)
    # A second Chromium launch against an in-use profile directory can hang
    # indefinitely waiting for a DevTools endpoint. Wait briefly for our own
    # previous window to exit, then fail clearly instead of wedging the worker.
    busy = []
    for _ in range(15):
        busy = _profile_browser_pids(profile)
        if not busy:
            break
        time.sleep(0.2)
    if busy:
        raise RuntimeError(
            f"the {label} automation profile is already open in another window "
            f"(PID {', '.join(str(p) for p in busy[:5])}). Close that automation "
            "window with browser_close, or use another browser, then retry."
        )
    backend = _configured_browser_backend()
    _prepare_profile(name)
    _playwright = sync_playwright().start()
    launch_kwargs = dict(
        user_data_dir=profile,
        executable_path=exe,
        headless=False,
        # Use the real maximized window as the viewport: pairing a fixed
        # viewport with --start-maximized pins Chromium to a small 1366x900
        # box in the corner of larger displays and breaks page grounding.
        no_viewport=True,
        accept_downloads=True,
        args=_browser_args(backend),
        timeout=30000,
    )
    if backend == "playwright":
        # Patchright patches the default automation args itself; only the
        # standard Playwright fallback needs this explicit default-arg removal.
        launch_kwargs["ignore_default_args"] = ["--enable-automation"]
    try:
        # Keep Chromium's sandbox on: the drivers otherwise inject --no-sandbox,
        # which weakens security and triggers the browser's flag warning bar.
        try:
            _context = _playwright.chromium.launch_persistent_context(
                chromium_sandbox=True, **launch_kwargs)
        except Exception:
            # Some locked-down machines cannot start with the sandbox; retry
            # once with the driver's default sandbox behavior.
            _context = _playwright.chromium.launch_persistent_context(**launch_kwargs)
    except Exception:
        try:
            _playwright.stop()
        except Exception:
            pass
        _playwright = _context = _page = None
        raise
    _browser_name = name
    try:
        _context.grant_permissions(["clipboard-read", "clipboard-write"])
    except Exception:
        pass
    if backend == "playwright":
        try:
            _context.add_init_script(_BROWSER_INIT_SCRIPT)
        except Exception:
            pass
    pages = [p for p in _context.pages if not p.is_closed()]
    _page = pages[0] if pages else _context.new_page()
    try:
        _page.bring_to_front()
    except Exception:
        pass
    _maximize_profile_window(profile)


def _get_page(browser=None):
    global _page
    name = _normalize_browser(browser) if browser else ""
    if _context is not None and _page is not None and _page.is_closed():
        pages = [p for p in _context.pages if not p.is_closed()]
        _page = pages[-1] if pages else None
    if _context is None or _page is None:
        _launch(name or None)
    elif name and name != _browser_name:
        _launch(name)
    return _page


# The browser engine's sync API is thread-bound: once _context/_page are created
# on one OS thread, calling them from a different thread raises "cannot switch
# to a different thread". agent.py spawns a new worker thread per user turn, so
# every browser_* call — no matter which thread it's invoked from — is dispatched
# here onto ONE permanent dedicated thread that owns the engine for the process.
_browser_thread = None
_browser_inbox = queue.Queue()
_browser_abort = threading.Event()


def _browser_worker():
    global _page
    while True:
        action, out_q, retry_closed, ensure, browser = _browser_inbox.get()
        if _browser_abort.is_set():
            try:
                _reset()
            finally:
                _browser_abort.clear()
        retry_browser = browser or _browser_name or None
        try:
            page = _get_page(browser) if ensure else _page
            try:
                if ensure:
                    result = action(page)
                else:
                    result = action(page) if page is not None else action(None)
            except Exception as e:
                if retry_closed and any(h in str(e) for h in _CLOSED):
                    _reset()
                    page = _get_page(retry_browser)
                    result = action(page)
                else:
                    raise
            out_q.put(("ok", result))
        except Exception as e:
            out_q.put(("err", e))


def _ensure_browser_thread():
    global _browser_thread
    if _browser_thread is None or not _browser_thread.is_alive():
        _browser_thread = threading.Thread(target=_browser_worker, daemon=True)
        _browser_thread.start()


def _run(action, timeout=60, retry_closed=True, browser=None, ensure=True):
    requested = _normalize_browser(browser) if browser else None
    _ensure_browser_thread()
    out_q = queue.Queue()
    _browser_inbox.put((action, out_q, retry_closed, ensure, requested))
    try:
        status, payload = out_q.get(timeout=timeout)
    except queue.Empty:
        # The worker is still blocked in a Playwright call. Kill only the
        # browser + driver processes spawned by this process so the worker
        # unwinds; the next browser call resets and launches a fresh window.
        _browser_abort.set()
        _abort_automation_browser_processes()
        raise RuntimeError(
            f"browser action timed out after {timeout}s. The automation browser was "
            "reset; the action may or may not have completed. Inspect the page "
            "(browser_open or get_page_text) before retrying."
        )
    if status == "err":
        raise payload
    return payload


def _normalize_url(url):
    value = str(url or "").strip()
    if value and not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", value):
        value = "https://" + value
    return value


def browser_open(url, browser=""):
    """Open a URL in the automation browser (brave/chrome/edge by default)."""
    try:
        target = _normalize_url(url)
        if not target:
            return "ERROR: opening a page needs a URL."

        def a(page):
            response = page.goto(target, wait_until="domcontentloaded", timeout=30000)
            actual = page.url
            status = response.status if response is not None else None
            result = (f"Requested URL: {target}\nCurrent URL: {actual}\n"
                      f"Page title: {page.title()}\nHTTP status: {status if status is not None else 'unavailable'}")
            if status is not None and status >= 400:
                return "ERROR: Website returned an HTTP error.\n" + result
            if actual.rstrip("/") != target.rstrip("/"):
                result += "\nNavigation changed the URL; verify the destination before proceeding."
            result += "\nVerify the page matches the requested task (HTTP success alone is not proof)."
            return _append_controls_summary(result, page, settle_ms=350, poll_ms=300, max_polls=4)

        result = _run(a, timeout=120, browser=browser or None)
        if _browser_name:
            result += f"\nAutomation browser: {_browser_name}"
        return result
    except Exception as e:
        return f"ERROR opening '{url}': {e}"


_PAGE_TEXT_JS = r"""() => {
    const SKIP = new Set(['SCRIPT','STYLE','NOSCRIPT','TEMPLATE','HEAD','META','LINK','TITLE']);
    const BLOCK = new Set(['ADDRESS','ARTICLE','ASIDE','BLOCKQUOTE','BUTTON','DD','DIV','DL','DT',
        'FIELDSET','FIGCAPTION','FIGURE','FOOTER','FORM','H1','H2','H3','H4','H5','H6','HEADER','HR',
        'LI','MAIN','NAV','OL','P','PRE','SECTION','TABLE','TR','UL',
        'MD-FILLED-BUTTON','MD-OUTLINED-BUTTON','MD-ICON-BUTTON','MD-TEXT-BUTTON']);
    const out = [];
    const emit = (t) => { if (t) out.push(t); };
    const walk = (node) => {
        if (!node) return;
        if (node.nodeType === 3) { emit(node.nodeValue.replace(/\s+/g, ' ')); return; }
        if (node.nodeType !== 1) return;
        const el = node, tag = el.tagName;
        if (SKIP.has(tag)) return;
        if (el.getAttribute && el.getAttribute('aria-hidden') === 'true') return;
        const s = window.getComputedStyle(el);
        if (s.display === 'none' || s.visibility === 'hidden' || s.opacity === '0') return;
        if (tag === 'BR') { emit('\n'); return; }
        if (tag === 'SLOT') {
            // Slotted light-DOM nodes are rendered here; do not walk both the
            // host's light children and their slot, or text appears twice.
            for (const n of el.assignedNodes({flatten: true})) walk(n);
            return;
        }
        const block = BLOCK.has(tag);
        if (block) emit('\n');
        const kids = el.shadowRoot ? el.shadowRoot.childNodes : el.childNodes;
        for (const kid of Array.from(kids || [])) walk(kid);
        if (block) emit('\n');
    };
    walk(document.body);
    return out.join('').replace(/[ \t]+\n/g, '\n').replace(/\n{3,}/g, '\n\n').trim();
}"""


def get_page_text(max_chars=4000):
    def a(page):
        limit = max(100, min(int(max_chars), 8000))
        # Colab and other Lit/web-component apps render their visible text in
        # open shadow roots; body.innerText only returns light-DOM text.
        text = page.evaluate(_PAGE_TEXT_JS)
        if not isinstance(text, str) or not text.strip():
            text = page.inner_text("body") or ""
        text = re.sub(r"[ \t]+\n", "\n", text)
        text = re.sub(r"\n{3,}", "\n\n", text).strip()
        return f"Current URL: {page.url}\nPage title: {page.title()}\nPage text:\n" + text[:limit]
    try:
        return _run(a)
    except Exception as e:
        return f"ERROR getting page text: {e}"


def _excerpt_from_text(raw, needle="", max_chars=800):
    """Bounded, whitespace-collapsed page text (centred on needle when found)."""
    text = " ".join(str(raw or "").split())
    if not text:
        return ""
    if needle:
        low = " ".join(str(needle).split()).lower()
        pos = text.lower().find(low) if low else -1
        if pos >= 0:
            start = max(0, pos - 180)
            end = min(len(text), start + max_chars)
            snippet = text[start:end]
            return ("..." if start > 0 else "") + snippet + ("..." if end < len(text) else "")
    return text[:max_chars] + ("..." if len(text) > max_chars else "")


def _page_text_excerpt(page, max_chars=800, needle=""):
    try:
        raw = page.evaluate(_PAGE_TEXT_JS)
    except Exception:
        return ""
    return _excerpt_from_text(raw if isinstance(raw, str) else "", needle, max_chars)


_CONTROLS_SUMMARY_JS = r"""({limit}) => {
    const norm = s => String(s || '').replace(/\s+/g, ' ').trim();
    const SELECTOR = 'input,textarea,select,button,a[href],[contenteditable="true"],[role="textbox"],[role="button"],[role="searchbox"],[role="link"],[role="menuitem"],[role="tab"],[role="option"],[role="checkbox"],[role="radio"],[role="switch"],[role="combobox"]';
    const ROLES = new Set(['textbox','button','searchbox','link','menuitem','tab','option','checkbox','radio','switch','combobox']);
    const isVisible = el => {
        if (!el || !el.getBoundingClientRect) return false;
        const r = el.getBoundingClientRect(), s = window.getComputedStyle(el);
        return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'
            && s.opacity !== '0' && !el.disabled && el.getAttribute('aria-hidden') !== 'true';
    };
    const innerLabel = el => {
        if (!el.shadowRoot) return '';
        const node = el.shadowRoot.querySelector('[aria-label],[title],img[alt]');
        if (!node) return '';
        return node.getAttribute('aria-label') || node.getAttribute('title') || node.getAttribute('alt') || '';
    };
    const visibleText = el => {
        const parts = [];
        const visit = (node) => {
            if (!node) return;
            if (node.nodeType === 3) {
                const text = node.nodeValue.replace(/\s+/g, ' ').trim();
                if (text) parts.push(text);
                return;
            }
            if (node.nodeType !== 1) return;
            const tag = node.tagName;
            if (tag === 'SCRIPT' || tag === 'STYLE' || tag === 'NOSCRIPT' || tag === 'TEMPLATE') return;
            if (node.getAttribute('aria-hidden') === 'true') return;
            const style = window.getComputedStyle(node);
            if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') return;
            if (tag === 'SLOT') {
                for (const n of node.assignedNodes({flatten: true})) visit(n);
                return;
            }
            const kids = node.shadowRoot ? node.shadowRoot.childNodes : node.childNodes;
            for (const kid of Array.from(kids || [])) visit(kid);
        };
        visit(el);
        return parts.join(' ').replace(/\s+/g, ' ').trim();
    };
    const isControl = el => {
        if (el.matches && el.matches(SELECTOR)) return true;
        const tag = el.tagName ? el.tagName.toLowerCase() : '';
        if (!tag.includes('-')) return false;
        if (/(button|btn|link|input|select|checkbox|radio|switch|slider|toggle|menu-item|option|field|search)$/.test(tag)) return true;
        return ROLES.has((el.getAttribute('role') || '').toLowerCase());
    };
    const isModal = el => {
        const role = (el.getAttribute('role') || '').toLowerCase();
        if (role === 'dialog' || role === 'alertdialog') return true;
        if (el.getAttribute('aria-modal') === 'true') return true;
        return el.tagName === 'DIALOG' && !!el.open;
    };
    const controls = [];
    const modals = [];
    const walk = (el, insideModal) => {
        if (!el || el.nodeType !== 1) return;
        const tag = el.tagName;
        if (tag === 'SCRIPT' || tag === 'STYLE' || tag === 'NOSCRIPT' || tag === 'TEMPLATE') return;
        if (el.getAttribute('aria-hidden') === 'true') return;
        if (isModal(el) && isVisible(el)) {
            modals.push(el);
            insideModal = el;
        }
        if (isControl(el)) {
            if (isVisible(el)) controls.push({el, modal: insideModal});
            return;
        }
        if (tag === 'SLOT') {
            for (const n of el.assignedElements({flatten: true})) walk(n, insideModal);
            return;
        }
        const kids = el.shadowRoot ? el.shadowRoot.children : el.children;
        for (const kid of Array.from(kids || [])) walk(kid, insideModal);
    };
    if (document.body) for (const kid of Array.from(document.body.children)) walk(kid, null);
    let activeModal = null;
    let pool = controls;
    for (let i = modals.length - 1; i >= 0; i--) {
        const inside = controls.filter(c => c.modal === modals[i]);
        if (inside.length) {
            activeModal = modals[i];
            pool = inside;
            break;
        }
    }
    const filtered = pool.filter(c => {
        const tag = c.el.tagName.toLowerCase();
        if (tag === 'input' && (c.el.getAttribute('type') || 'text').toLowerCase() === 'password') return false;
        return true;
    });
    const cap = Math.max(1, Math.min(50, Number(limit) || 25));
    const shown = filtered.slice(0, cap);
    const out = shown.map((c, i) => {
        const el = c.el;
        let id = el.getAttribute('data-agent-id');
        if (!id) {
            id = 'cs-' + Date.now().toString(36) + '-' + Math.random().toString(36).slice(2) + '-' + i;
            el.setAttribute('data-agent-id', id);
        }
        const tag = el.tagName.toLowerCase();
        const type = tag === 'input' ? (el.getAttribute('type') || 'text').toLowerCase() : '';
        const role = (el.getAttribute('role') || '').toLowerCase();
        let label = '';
        if (tag === 'input' || tag === 'textarea' || tag === 'select') {
            label = norm(el.getAttribute('aria-label') || innerLabel(el) || el.getAttribute('placeholder') || el.getAttribute('title') || el.getAttribute('name') || '');
            try {
                if (!label && el.labels && el.labels.length) label = norm(el.labels[0].innerText || el.labels[0].textContent || '');
            } catch (e) {}
        }
        if (!label) label = norm(visibleText(el) || el.getAttribute('aria-label') || innerLabel(el) || el.getAttribute('title') || el.getAttribute('placeholder') || '');
        if (!label && tag === 'a') label = norm(el.getAttribute('href') || '');
        let kind = tag;
        if (type) kind += ' type=' + type;
        if (role && role !== tag) kind += ' role=' + role;
        const item = {id, kind, label: (label || '(no label)').slice(0, 80)};
        if (tag === 'a' && el.href) item.href = String(el.href).slice(0, 160);
        return item;
    });
    return {modal: !!activeModal, total: filtered.length, visible: controls.length, controls: out};
}"""


_browser_control_snapshots = {}


def _load_control_snapshot(page):
    key = id(page)
    entry = _browser_control_snapshots.get(key)
    if not entry:
        return None
    ref, data = entry
    alive = ref() if ref is not None else data.get("_page")
    if alive is not page:
        _browser_control_snapshots.pop(key, None)
        return None
    return data


def _forget_control_snapshot(page):
    entry = _browser_control_snapshots.get(id(page))
    if not entry:
        return
    ref, data = entry
    alive = ref() if ref is not None else data.get("_page")
    if alive is page:
        _browser_control_snapshots.pop(id(page), None)


def _store_control_snapshot(page, state):
    key = id(page)
    try:
        ref = weakref.ref(page)
        data = state
    except TypeError:
        ref = None
        data = {**state, "_page": page}
    _browser_control_snapshots[key] = (ref, data)
    if len(_browser_control_snapshots) > 64:
        for stale in list(_browser_control_snapshots):
            entry = _browser_control_snapshots.get(stale)
            if not entry:
                continue
            stale_ref, stale_data = entry
            alive = stale_ref() if stale_ref is not None else stale_data.get("_page")
            if alive is None:
                _browser_control_snapshots.pop(stale, None)


def _control_signature(item):
    return (str(item.get("kind") or ""), str(item.get("label") or ""),
            str(item.get("href") or ""))


def _control_summary_line(item):
    cid = str(item.get("id") or "").replace('"', "")
    if not cid:
        return ""
    kind = " ".join(str(item.get("kind") or "control").split())[:40]
    label = " ".join(str(item.get("label") or "(no label)").split())[:80]
    line = f'- [data-agent-id="{cid}"] {kind} "{label}"'
    href = str(item.get("href") or "").strip()
    if href:
        line += f" | link: {href[:160]}"
    return line


def _controls_summary(page, limit=25, *, settle_ms=300, poll_ms=250, max_polls=1):
    """Compact post-action control list with a per-page change delta."""
    cap = max(1, min(50, int(limit or 25)))
    if settle_ms > 0:
        try:
            page.wait_for_timeout(int(settle_ms))
        except Exception:
            pass
    data = None
    for attempt in range(max(1, int(max_polls))):
        try:
            data = page.evaluate(_CONTROLS_SUMMARY_JS, {"limit": cap})
        except Exception:
            return ""
        if not isinstance(data, dict):
            return ""
        if data.get("controls") or int(data.get("visible") or 0) > 0 or attempt + 1 >= max_polls:
            break
        try:
            page.wait_for_timeout(int(poll_ms))
        except Exception:
            return ""
    if not isinstance(data, dict):
        return ""
    controls = data.get("controls") or []
    if not controls:
        _forget_control_snapshot(page)
        return ""
    modal = bool(data.get("modal"))
    total = int(data.get("total") or len(controls))
    url = str(getattr(page, "url", "") or "")
    current, order = {}, []
    for item in controls:
        if not isinstance(item, dict):
            continue
        cid = str(item.get("id") or "").replace('"', "")
        if not cid or cid in current:
            continue
        current[cid] = item
        order.append(cid)
    if not order:
        return ""
    previous = _load_control_snapshot(page)
    full_view = (previous is None or previous.get("url") != url
                 or bool(previous.get("modal")) != modal)
    result = ""
    if full_view:
        header = "Open dialog controls:" if modal else "Visible interactive elements:"
        lines = [header]
        shown = 0
        for cid in order:
            line = _control_summary_line(current[cid])
            if not line:
                continue
            if len("\n".join(lines)) + len(line) + 1 > 2400:
                break
            lines.append(line)
            shown += 1
        if total > shown:
            lines.append(f"  ... and {total - shown} more (use find_inputs(query=...)).")
        result = "\n".join(lines)
    else:
        old = previous.get("controls") or {}
        new_ids = [cid for cid in order if cid not in old]
        changed_ids = [cid for cid in order if cid in old
                       and old[cid] != _control_signature(current[cid])]
        unchanged = len(order) - len(new_ids) - len(changed_ids)
        removed = [info for cid, info in old.items() if cid not in current]
        total_changed = previous.get("total") != total
        if not new_ids and not changed_ids and not removed and not total_changed:
            result = (f"{'Open dialog controls' if modal else 'Visible interactive elements'} unchanged "
                      f"({total} visible; reuse earlier [data-agent-id] selectors; no new/changed controls).")
        else:
            header = ("New/changed dialog controls:" if modal
                      else "New/changed controls since last action:")
            lines = [header]
            entries = [cid for cid in order if cid in new_ids or cid in changed_ids]
            shown = 0
            for cid in entries:
                line = _control_summary_line(current[cid])
                if not line:
                    continue
                line += "  [new]" if cid in new_ids else "  [changed]"
                if len("\n".join(lines)) + len(line) + 1 > 2400:
                    break
                lines.append(line)
                shown += 1
            if shown < len(entries):
                lines.append(f"  ... and {len(entries) - shown} more changed controls (use find_inputs(query=...)).")
            if unchanged:
                lines.append(f"  Unchanged: {unchanged} controls (reuse earlier [data-agent-id] selectors).")
            if removed:
                labels = []
                for info in removed[:6]:
                    if len(info) > 1 and info[1]:
                        labels.append(f'"{str(info[1])[:40]}"')
                tail = f"  Gone: {len(removed)} control(s)"
                if labels:
                    tail += " — " + ", ".join(labels)
                lines.append(tail)
            if total > len(order):
                lines.append(f"  ... and {total - len(order)} more visible (use find_inputs(query=...)).")
            result = "\n".join(lines)
    _store_control_snapshot(page, {
        "url": url, "modal": modal, "total": total,
        "controls": {cid: _control_signature(current[cid]) for cid in order},
    })
    return result


def _append_controls_summary(text, page, **kwargs):
    summary = _controls_summary(page, **kwargs)
    if not summary:
        return text
    text = str(text or "").rstrip()
    return (text + "\n" + summary) if text else summary


def find_inputs(max_elements=30, query="", offset=0):
    max_elements = max(1, min(30, int(max_elements)))
    offset = max(0, int(offset))

    # Walk the composed tree, including open shadow roots (Lit/Material web
    # components such as Colab's md-filled-button). querySelectorAll only sees
    # the light DOM and misses those controls entirely. Nested controls inside
    # an already-matched custom control are skipped so each action appears once.
    script = r"""({maxEl, query, offset}) => {
        const SELECTOR = 'input,textarea,select,button,a[href],[contenteditable="true"],[role="textbox"],[role="button"],[role="searchbox"],[role="link"],[role="menuitem"],[role="tab"],[role="option"],[role="checkbox"],[role="radio"],[role="switch"],[role="combobox"]';
        const ROLES = new Set(['textbox','button','searchbox','link','menuitem','tab','option','checkbox','radio','switch','combobox']);
        const isControl = el => {
            if (el.matches && el.matches(SELECTOR)) return true;
            const tag = el.tagName ? el.tagName.toLowerCase() : '';
            if (!tag.includes('-')) return false;
            // Deliberately no '-tab': Colab wraps whole notebook/cell panels in
            // <colab-tab> containers; real tabs expose role="tab" instead, and
            // treating the container as a control would hide the editor and
            // cell buttons inside it.
            if (/(button|btn|link|input|select|checkbox|radio|switch|slider|toggle|menu-item|option|field|search)$/.test(tag)) return true;
            return ROLES.has((el.getAttribute('role') || '').toLowerCase());
        };
        const visible = el => {
            const r = el.getBoundingClientRect(), s = window.getComputedStyle(el);
            return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'
                && s.opacity !== '0' && !el.disabled && el.getAttribute('aria-hidden') !== 'true';
        };
        const innerLabel = el => {
            if (!el.shadowRoot) return '';
            const node = el.shadowRoot.querySelector('[aria-label],[title],img[alt]');
            if (!node) return '';
            return node.getAttribute('aria-label') || node.getAttribute('title') || node.getAttribute('alt') || '';
        };
        const visibleText = el => {
            const parts = [];
            const visit = (node) => {
                if (!node) return;
                if (node.nodeType === 3) {
                    const text = node.nodeValue.replace(/\s+/g, ' ').trim();
                    if (text) parts.push(text);
                    return;
                }
                if (node.nodeType !== 1) return;
                const tag = node.tagName;
                if (tag === 'SCRIPT' || tag === 'STYLE' || tag === 'NOSCRIPT' || tag === 'TEMPLATE') return;
                if (node.getAttribute('aria-hidden') === 'true') return;
                const style = window.getComputedStyle(node);
                if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') return;
                if (tag === 'SLOT') {
                    for (const n of node.assignedNodes({flatten: true})) visit(n);
                    return;
                }
                const kids = node.shadowRoot ? node.shadowRoot.childNodes : node.childNodes;
                for (const kid of Array.from(kids || [])) visit(kid);
            };
            visit(el);
            return parts.join(' ').replace(/\s+/g, ' ').trim();
        };
        const describe = el => ({
            tag: el.tagName.toLowerCase(), type: el.getAttribute('type') || '',
            role: el.getAttribute('role') || '', placeholder: el.getAttribute('placeholder') || '',
            aria_label: el.getAttribute('aria-label') || innerLabel(el), title: el.getAttribute('title') || '',
            text: visibleText(el).slice(0, 80),
            href: el.tagName === 'A' ? (el.href || '') : ''
        });
        const candidates = [];
        const walk = (el) => {
            if (!el || el.nodeType !== 1) return;
            const tag = el.tagName;
            if (tag === 'SCRIPT' || tag === 'STYLE' || tag === 'NOSCRIPT' || tag === 'TEMPLATE') return;
            if (el.getAttribute('aria-hidden') === 'true') return;
            if (isControl(el)) {
                if (visible(el)) candidates.push(el);
                return;
            }
            if (tag === 'SLOT') {
                for (const n of el.assignedElements({flatten: true})) walk(n);
                return;
            }
            const kids = el.shadowRoot ? el.shadowRoot.children : el.children;
            for (const kid of Array.from(kids || [])) walk(kid);
        };
        if (document.body) for (const kid of Array.from(document.body.children)) walk(kid);
        const rows = candidates.map(el => ({el, data: describe(el)})).filter(({data}) => !query ||
            [data.placeholder,data.aria_label,data.title,data.text,data.href,data.tag,data.type,data.role]
                .join(' ').toLowerCase().includes(query.toLowerCase()));
        const elements = rows.slice(offset,offset+maxEl).map(({el,data},i) => {
            el.setAttribute('data-agent-id', Date.now().toString(36) + '-' + Math.random().toString(36).slice(2) + '-' + i);
            return {...data, agent_id: el.getAttribute('data-agent-id')};
        });
        return {elements, total: rows.length, visible: candidates.length};
    }"""

    def a(page):
        params = {"maxEl": max_elements, "query": query, "offset": offset}
        # Single-page apps often hydrate after domcontentloaded; poll briefly
        # for the first visible controls instead of reporting an empty page.
        for attempt in range(10):
            result = page.evaluate(script, params)
            if result.get("visible", 1) != 0 or attempt == 9:
                break
            page.wait_for_timeout(350)
        elements = result["elements"]
        lines = [f"Current URL: {page.url}", f"Page title: {page.title()}", f"Matching controls: {result['total']}"]
        returned = 0
        for el in elements:
            sel = f'[data-agent-id="{el["agent_id"]}"]'
            kind = el["tag"] + (f" type={el['type']}" if el["type"] else "")
            label = " ".join((el["placeholder"] or el["aria_label"] or el["title"] or el["text"] or "(no label)").split())[:100]
            href = el.get("href", "")
            line = f'{kind}, "{label}"  ->  USE THIS EXACT SELECTOR: {sel}'
            if href:
                line += f" | link: {href[:240]}"
            if len("\n".join(lines)) + len(line) > 4000:
                break
            lines.append(line)
            returned += 1
        if not elements:
            if result.get("visible", 1) == 0:
                lines.append("No visible controls found yet. The page may still be loading: "
                             "call browser_wait(seconds=2-3), then find_inputs again.")
            else:
                lines.append("No matching visible interactive elements found. Try another search, "
                             "scroll, wait for the page to load, or expand navigation menus.")
        if offset + returned < result["total"]:
            lines.append(f"Next offset: {offset + returned}")
        return "\n".join(lines)
    try:
        return _run(a)
    except Exception as e:
        return f"ERROR inspecting page: {e}"


def _browser_target(page, selector_or_text):
    # The inspected agent selectors are unique CSS. Exact text remains a fallback
    # for older callers, but ambiguous controls must never be clicked.
    loc = page.locator(selector_or_text)
    try:
        count = loc.count()
    except Exception:
        count = 0
    if count == 0:
        loc = page.get_by_text(selector_or_text, exact=True)
    if loc.count() != 1:
        raise ValueError("Expected exactly one matching control. Call find_inputs again.")
    return loc


def _control_label(locator):
    return locator.evaluate("""el => {
        const parts = [];
        const visit = (node) => {
            if (!node) return;
            if (node.nodeType === 3) {
                const text = node.nodeValue.replace(/\\s+/g, ' ').trim();
                if (text) parts.push(text);
                return;
            }
            if (node.nodeType !== 1) return;
            const tag = node.tagName;
            if (tag === 'SCRIPT' || tag === 'STYLE' || tag === 'NOSCRIPT' || tag === 'TEMPLATE') return;
            if (node.getAttribute('aria-hidden') === 'true') return;
            const style = window.getComputedStyle(node);
            if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') return;
            if (tag === 'SLOT') {
                for (const n of node.assignedNodes({flatten: true})) visit(n);
                return;
            }
            const kids = node.shadowRoot ? node.shadowRoot.childNodes : node.childNodes;
            for (const kid of Array.from(kids || [])) visit(kid);
        };
        visit(el);
        return [parts.join(' ').replace(/\\s+/g, ' ').trim(), el.getAttribute('aria-label'),
            el.getAttribute('title'), el.getAttribute('value'), el.getAttribute('href')]
            .filter(Boolean).join(' ').trim();
    }""")


# Monaco-based editors (Google Colab code cells, VS Code web, etc.) keep a
# deceptive 1px-high textarea that spans tens of thousands of pixels: a normal
# pointer click or locator.fill() cannot drive it. Focus it through JS and use
# real keyboard input instead.
_MONACO_FIND_JS = r"""el => {
    if (!el || !el.classList && !el.closest) return false;
    let ed = null;
    if (el.closest) ed = el.closest('.monaco-editor');
    if (!ed && el.classList && el.classList.contains('monaco-editor')) ed = el;
    if (!ed && el.querySelector) ed = el.querySelector('.monaco-editor');
    if (!ed) return false;
    return !!(ed.matches('textarea') ? ed : (ed.querySelector('textarea.inputarea') || ed.querySelector('textarea')));
}"""

_MONACO_FOCUS_JS = r"""el => {
    if (!el || !el.closest) return false;
    let ed = el.closest('.monaco-editor');
    if (!ed && el.classList && el.classList.contains('monaco-editor')) ed = el;
    if (!ed) return false;
    const ta = ed.matches('textarea') ? ed : (ed.querySelector('textarea.inputarea') || ed.querySelector('textarea'));
    if (!ta) return false;
    ed.scrollIntoView({block: 'center', inline: 'nearest'});
    ta.focus();
    return document.activeElement === ta;
}"""

_MONACO_STATE_JS = r"""el => {
    if (!el || !el.closest) return null;
    let ed = el.closest('.monaco-editor');
    if (!ed && el.classList && el.classList.contains('monaco-editor')) ed = el;
    if (!ed) return null;
    const ta = ed.matches('textarea') ? ed : (ed.querySelector('textarea.inputarea') || ed.querySelector('textarea'));
    const view = Array.from(ed.querySelectorAll('.view-lines')).map(n => n.innerText || '').join('\n');
    return {focused: !!ta && document.activeElement === ta, text: view.replace(/\u00a0/g, ' ')};
}"""


def _is_monaco_editor(locator):
    try:
        # The JS probe returns a strict boolean; never treat truthy mocks or
        # unexpected serialized objects as a Monaco editor.
        return locator.evaluate(_MONACO_FIND_JS) is True
    except Exception:
        return False


def _click_control(page, loc, target, label=None):
    """Shared click path: payment gate, Monaco focus, click with DOM fallback.

    Returns ``(replaced, value)``: when replaced is True, value is the complete
    result text (blocked approval or code-editor focus); otherwise value is the
    click method ("click" or "DOM click").
    """
    label = _control_label(loc) if label is None else label
    blocked = approvals.check_click(target, page.url, label)
    if blocked:
        return True, blocked
    if _is_monaco_editor(loc):
        if loc.evaluate(_MONACO_FOCUS_JS) is not True:
            raise RuntimeError("could not focus the code editor")
        return True, (f"Focused (code editor): {target}\nCurrent URL: {page.url}\n"
                      f"Page title: {page.title()}\nUse browser_type to enter code, then click the cell's "
                      "Run control (or browser_press_enter with key='Control+Enter').")
    how = "click"
    try:
        loc.click(timeout=4000)
    except Exception as first_error:
        # Hover-revealed controls (e.g. Spotify's play button) are often
        # covered by an image/overlay, so Playwright's pointer click keeps
        # retrying. The target was uniquely resolved and risk-checked, so
        # invoke that element's own click handler directly as a fallback.
        try:
            loc.evaluate("el => el.click()")
            how = "DOM click"
        except Exception:
            raise first_error
    return False, how


def browser_click(selector_or_text):
    def a(page):
        loc = _browser_target(page, selector_or_text)
        replaced, value = _click_control(page, loc, selector_or_text)
        if replaced:
            if str(value).startswith("PENDING_APPROVAL"):
                return value
            return _append_controls_summary(value, page, settle_ms=250)
        lines = [f"Clicked ({value}): {selector_or_text}",
                 f"Current URL: {page.url}", f"Page title: {page.title()}"]
        return _append_controls_summary("\n".join(lines), page, settle_ms=300)
    try:
        return _run(a, retry_closed=False)
    except Exception as e:
        return f"ERROR clicking '{selector_or_text}': {e}\nTip: call find_inputs first."


_CLICK_TEXT_SCAN_JS = r"""({query, index}) => {
    const SELECTOR = 'input,textarea,select,button,a[href],[contenteditable="true"],[role="textbox"],[role="button"],[role="searchbox"],[role="link"],[role="menuitem"],[role="tab"],[role="option"],[role="checkbox"],[role="radio"],[role="switch"],[role="combobox"]';
    const ROLES = new Set(['textbox','button','searchbox','link','menuitem','tab','option','checkbox','radio','switch','combobox']);
    const norm = s => String(s || '').replace(/\s+/g, ' ').trim();
    const isControl = el => {
        if (el.matches && el.matches(SELECTOR)) return true;
        const tag = el.tagName ? el.tagName.toLowerCase() : '';
        if (!tag.includes('-')) return false;
        if (/(button|btn|link|input|select|checkbox|radio|switch|slider|toggle|menu-item|option|field|search)$/.test(tag)) return true;
        return ROLES.has((el.getAttribute('role') || '').toLowerCase());
    };
    const visible = el => {
        const r = el.getBoundingClientRect(), s = window.getComputedStyle(el);
        return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'
            && s.opacity !== '0' && !el.disabled && el.getAttribute('aria-hidden') !== 'true';
    };
    const innerLabel = el => {
        if (!el.shadowRoot) return '';
        const node = el.shadowRoot.querySelector('[aria-label],[title],img[alt]');
        if (!node) return '';
        return node.getAttribute('aria-label') || node.getAttribute('title') || node.getAttribute('alt') || '';
    };
    const visibleText = el => {
        const parts = [];
        const visit = (node) => {
            if (!node) return;
            if (node.nodeType === 3) {
                const text = node.nodeValue.replace(/\s+/g, ' ').trim();
                if (text) parts.push(text);
                return;
            }
            if (node.nodeType !== 1) return;
            const tag = node.tagName;
            if (tag === 'SCRIPT' || tag === 'STYLE' || tag === 'NOSCRIPT' || tag === 'TEMPLATE') return;
            if (node.getAttribute('aria-hidden') === 'true') return;
            const style = window.getComputedStyle(node);
            if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') return;
            if (tag === 'SLOT') {
                for (const n of node.assignedNodes({flatten: true})) visit(n);
                return;
            }
            const kids = node.shadowRoot ? node.shadowRoot.childNodes : node.childNodes;
            for (const kid of Array.from(kids || [])) visit(kid);
        };
        visit(el);
        return parts.join(' ').replace(/\s+/g, ' ').trim();
    };
    const candidates = [];
    const walk = (el) => {
        if (!el || el.nodeType !== 1) return;
        const tag = el.tagName;
        if (tag === 'SCRIPT' || tag === 'STYLE' || tag === 'NOSCRIPT' || tag === 'TEMPLATE') return;
        if (el.getAttribute('aria-hidden') === 'true') return;
        if (isControl(el)) {
            if (visible(el)) candidates.push(el);
            return;
        }
        if (tag === 'SLOT') {
            for (const n of el.assignedElements({flatten: true})) walk(n);
            return;
        }
        const kids = el.shadowRoot ? el.shadowRoot.children : el.children;
        for (const kid of Array.from(kids || [])) walk(kid);
    };
    if (document.body) for (const kid of Array.from(document.body.children)) walk(kid);
    const q = norm(query).toLowerCase();
    const rows = [];
    candidates.forEach((el, order) => {
        const text = norm(visibleText(el));
        const aria = norm(el.getAttribute('aria-label') || innerLabel(el));
        const title = norm(el.getAttribute('title') || '');
        const placeholder = norm(el.getAttribute('placeholder') || '');
        const fields = [text, aria, title, placeholder].filter(Boolean);
        if (!fields.length) return;
        if (!fields.join(' ').toLowerCase().includes(q)) return;
        let score = 2;
        if (fields.some(f => f.toLowerCase() === q)) score = 0;
        else if (fields.some(f => f.toLowerCase().startsWith(q))) score = 1;
        const label = text || aria || title || placeholder || '(no label)';
        rows.push({el, order, score, label: label.slice(0, 100), tag: el.tagName.toLowerCase(),
            type: el.getAttribute('type') || '', role: el.getAttribute('role') || '',
            href: el.tagName === 'A' ? (el.href || '') : ''});
    });
    rows.sort((a, b) => (a.score - b.score) || (a.order - b.order));
    const summarize = r => ({tag: r.tag, type: r.type, role: r.role, label: r.label, href: (r.href || '').slice(0, 240)});
    const base = {total: rows.length, visible: candidates.length, matches: rows.slice(0, 10).map(summarize)};
    const exact = rows.filter(r => r.score === 0);
    let chosen = null;
    if (index !== null && index !== undefined) {
        if (typeof index !== 'number' || !Number.isInteger(index) || index < 0 || index >= rows.length) {
            return {...base, error: 'index out of range'};
        }
        chosen = rows[index];
    } else if (rows.length === 1) {
        chosen = rows[0];
    } else if (exact.length === 1) {
        chosen = exact[0];
    }
    if (!chosen) return base;
    chosen.el.setAttribute('data-agent-id', 'ct-' + Date.now().toString(36) + '-' + Math.random().toString(36).slice(2));
    return {...base, chosen: {...summarize(chosen), agent_id: chosen.el.getAttribute('data-agent-id'),
        exact: chosen.score === 0, index: rows.indexOf(chosen)}};
}"""


def _candidate_lines(matches):
    lines = []
    for i, match in enumerate(matches or []):
        kind = str(match.get("tag") or "control")
        if match.get("type"):
            kind += f" type={match['type']}"
        if match.get("role"):
            kind += f" role={match['role']}"
        label = " ".join(str(match.get("label") or "(no label)").split())[:100]
        line = f'  [{i}] {kind} "{label}"'
        if match.get("href"):
            line += f" -> {str(match['href'])[:200]}"
        lines.append(line)
    return lines



def browser_click_text(text, index=None):
    """Find a visible control by label and click it in one call."""
    query = " ".join(str(text or "").split())
    if not query:
        return "ERROR: browser_click_text needs non-empty text."
    idx = None
    if index is not None and str(index).strip() != "":
        try:
            idx = int(index)
        except (TypeError, ValueError):
            return "ERROR: index must be a non-negative integer."
        if idx < 0 or isinstance(index, float) and not float(index).is_integer():
            return "ERROR: index must be a non-negative integer."

    def a(page):
        # Hydrating pages may have no visible controls on the first scan; poll
        # briefly (about 2s) before reporting that nothing matched.
        for attempt in range(7):
            result = page.evaluate(_CLICK_TEXT_SCAN_JS, {"query": query, "index": idx})
            if not isinstance(result, dict):
                raise RuntimeError("control scan returned no result")
            if result.get("chosen") or int(result.get("total") or 0) > 0 or attempt == 6:
                break
            page.wait_for_timeout(350)
        total = int(result.get("total") or 0)
        if not result.get("chosen"):
            matches = result.get("matches") or []
            if result.get("error"):
                lines = [f'ERROR: index {idx} is out of range for "{query}" ({total} matching controls). '
                         f"Nothing was clicked. Choose an index from 0 to {max(0, total - 1)}."]
                if matches:
                    lines.append("Candidates:")
                    lines.extend(_candidate_lines(matches))
            elif total > 1:
                lines = [f'ERROR: multiple controls match "{query}" ({total}); nothing was clicked. '
                         "Call browser_click_text again with index=N to click one of these candidates, "
                         "or use find_inputs + browser_click with an exact selector:"]
                lines.extend(_candidate_lines(matches))
                if len(matches) < total:
                    lines.append(f"  ... and {total - len(matches)} more; use find_inputs to list them.")
            else:
                lines = [f'ERROR: no visible control matched "{query}"; nothing was clicked.']
                if result.get("visible", 1) == 0:
                    lines.append("No visible controls found yet. The page may still be loading: use "
                                 "browser_wait_for(text=...) or find_inputs again.")
                else:
                    lines.append("Try find_inputs(query=...) to see available controls, or "
                                 "browser_wait_for(text=...) if the page is still loading.")
            lines.append(f"Current URL: {page.url}")
            lines.append(f"Page title: {page.title()}")
            return "\n".join(lines)
        chosen = result["chosen"]
        loc = page.locator(f'[data-agent-id="{chosen["agent_id"]}"]')
        replaced, value = _click_control(page, loc, query)
        if replaced:
            if str(value).startswith("PENDING_APPROVAL"):
                return value
            return _append_controls_summary(value, page, settle_ms=250)
        label = " ".join(str(chosen.get("label") or query).split())
        note = ""
        if total > 1:
            note = f" (match {chosen.get('index', 0) + 1} of {total})"
        lines = [f'Clicked ({value}): "{label}"{note}',
                 f"Current URL: {page.url}", f"Page title: {page.title()}"]
        excerpt = _page_text_excerpt(page, 700)
        if excerpt:
            lines.append("Page text (excerpt): " + excerpt)
        return _append_controls_summary("\n".join(lines), page, settle_ms=300)

    try:
        return _run(a, retry_closed=False)
    except Exception as e:
        return (f"ERROR clicking text '{query}': {e}\n"
                "Tip: call find_inputs(query=...) to inspect visible controls.")


def _type_monaco(page, target, name, value):
    """Focus a Monaco editor through JS and replace its text via real keys."""
    if target.evaluate(_MONACO_FOCUS_JS) is not True:
        raise RuntimeError("could not focus the code editor")
    page.wait_for_timeout(150)
    mod = "Meta" if sys.platform == "darwin" else "Control"
    page.keyboard.press(f"{mod}+A")
    page.wait_for_timeout(80)
    if value:
        page.keyboard.insert_text(value)
    else:
        page.keyboard.press("Delete")
    page.wait_for_timeout(250)
    state = target.evaluate(_MONACO_STATE_JS)
    if not isinstance(state, dict):
        state = {}
    shown = " ".join(str(state.get("text") or "").split())
    probe = " ".join(value.strip().split())[:40]
    if not probe or probe in shown:
        return f"Typed into {name} (code editor)."
    return (f"Typed into {name} (code editor), but the editor text could not be "
            "verified. Inspect the page before running it.")


_CM_FIND_JS = r"""el => {
    if (!el || !el.classList && !el.closest) return false;
    let ed = null;
    if (el.closest) ed = el.closest('.cm-editor');
    if (!ed && el.classList && el.classList.contains('cm-editor')) ed = el;
    if (!ed && el.querySelector) ed = el.querySelector('.cm-editor');
    if (!ed) return false;
    return !!ed.querySelector('.cm-content');
}"""

_CM_FOCUS_JS = r"""el => {
    if (!el || !el.closest) return false;
    let ed = el.closest('.cm-editor');
    if (!ed && el.classList && el.classList.contains('cm-editor')) ed = el;
    if (!ed) return false;
    const content = ed.querySelector('.cm-content');
    if (!content) return false;
    ed.scrollIntoView({block: 'center', inline: 'nearest'});
    content.focus();
    return document.activeElement === content;
}"""

_CM_STATE_JS = r"""el => {
    if (!el || !el.closest) return null;
    let ed = el.closest('.cm-editor');
    if (!ed && el.classList && el.classList.contains('cm-editor')) ed = el;
    if (!ed) return null;
    const content = ed.querySelector('.cm-content');
    return {focused: !!content && document.activeElement === content,
            text: content ? (content.innerText || '') : ''};
}"""


def _is_codemirror_editor(locator):
    try:
        return locator.evaluate(_CM_FIND_JS) is True
    except Exception:
        return False


def _type_code_editor(page, target, name, value):
    """Type into a Monaco or CodeMirror editor through real keyboard input."""
    if _is_monaco_editor(target):
        return _type_monaco(page, target, name, value)
    if target.evaluate(_CM_FOCUS_JS) is not True:
        raise RuntimeError("could not focus the code editor")
    page.wait_for_timeout(150)
    mod = "Meta" if sys.platform == "darwin" else "Control"
    page.keyboard.press(f"{mod}+A")
    page.wait_for_timeout(80)
    if value:
        page.keyboard.insert_text(value)
    else:
        page.keyboard.press("Delete")
    page.wait_for_timeout(250)
    state = target.evaluate(_CM_STATE_JS)
    if not isinstance(state, dict):
        state = {}
    shown = " ".join(str(state.get("text") or "").split())
    probe = " ".join(value.strip().split())[:40]
    if not probe or probe in shown:
        return f"Typed into {name} (code editor)."
    return (f"Typed into {name} (code editor), but the editor text could not be "
            "verified. Inspect the page before running it.")


def browser_type(selector, text):
    value = "" if text is None else str(text)

    def a(page):
        last_err = None
        for attempt in range(2):  # one retry — pages like Google's login animate the next step in
            try:
                vis = page.locator(f"{selector}:visible")
                target = vis.first if vis.count() > 0 else page.locator(selector).first
                target.wait_for(state="visible", timeout=5000)
                if _is_monaco_editor(target) or _is_codemirror_editor(target):
                    result = _type_code_editor(page, target, selector, value)
                    return _append_controls_summary(result, page, settle_ms=300)
                target.fill(value, timeout=5000)
                lines = [f"Typed into {selector}.", f"Current URL: {page.url}",
                         f"Page title: {page.title()}"]
                return _append_controls_summary("\n".join(lines), page, settle_ms=300)
            except Exception as e:
                last_err = e
                if attempt == 0:
                    page.wait_for_timeout(600)
        raise last_err
    try:
        return _run(a)
    except Exception as e:
        return f"ERROR typing into '{selector}': {e}\nTip: call browser_type_into(label, text) or find_inputs first."


_CODE_EDITOR_SCAN_JS = r"""({query, index}) => {
    const norm = s => String(s || '').replace(/\s+/g, ' ').trim();
    const visible = el => {
        const r = el.getBoundingClientRect(), s = window.getComputedStyle(el);
        return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'
            && s.opacity !== '0' && el.getAttribute('aria-hidden') !== 'true';
    };
    const isEditor = el => el.matches && el.matches('.monaco-editor, .cm-editor');
    const candidates = [];
    const walk = (el) => {
        if (!el || el.nodeType !== 1) return;
        const tag = el.tagName;
        if (tag === 'SCRIPT' || tag === 'STYLE' || tag === 'NOSCRIPT' || tag === 'TEMPLATE') return;
        if (el.getAttribute('aria-hidden') === 'true') return;
        if (isEditor(el)) {
            if (visible(el)) candidates.push(el);
            return;
        }
        if (tag === 'SLOT') {
            for (const n of el.assignedElements({flatten: true})) walk(n);
            return;
        }
        const kids = el.shadowRoot ? el.shadowRoot.children : el.children;
        for (const kid of Array.from(kids || [])) walk(kid);
    };
    if (document.body) for (const kid of Array.from(document.body.children)) walk(kid);
    const q = norm(query).toLowerCase();
    const rows = [];
    candidates.forEach((el, order) => {
        const fields = [];
        const push = (v) => { const t = norm(v); if (t && !fields.includes(t)) fields.push(t); };
        push(el.getAttribute('aria-label'));
        push(el.getAttribute('title'));
        push(el.getAttribute('data-placeholder'));
        try {
            const near = el.closest('[aria-label]');
            if (near) push(near.getAttribute('aria-label'));
        } catch (e) {}
        const kind = el.classList.contains('monaco-editor') ? 'code editor (Monaco)' : 'code editor (CodeMirror)';
        push('code editor');
        if (!fields.join(' ').toLowerCase().includes(q)) return;
        let score = 2;
        if (fields.some(f => f.toLowerCase() === q)) score = 0;
        else if (fields.some(f => f.toLowerCase().startsWith(q))) score = 1;
        const shown = fields.find(f => f.toLowerCase().includes(q)) || fields[0];
        rows.push({el, order, score, label: shown.slice(0, 80), kind});
    });
    rows.sort((a, b) => (a.score - b.score) || (a.order - b.order));
    const summarize = r => ({tag: 'code editor', type: '', role: '', label: r.label, href: ''});
    const base = {total: rows.length, visible: candidates.length, matches: rows.slice(0, 10).map(summarize)};
    let chosen = null;
    if (index !== null && index !== undefined) {
        if (!Number.isInteger(index) || index < 0 || index >= rows.length) {
            return {...base, error: 'index out of range'};
        }
        chosen = rows[index];
    } else if (rows.length === 1) {
        chosen = rows[0];
    } else {
        const exact = rows.filter(r => r.score === 0);
        if (exact.length === 1) chosen = exact[0];
    }
    if (!chosen) return base;
    chosen.el.setAttribute('data-agent-id', 'ce-' + Date.now().toString(36) + '-' + Math.random().toString(36).slice(2));
    return {...base, chosen: {...summarize(chosen), agent_id: chosen.el.getAttribute('data-agent-id'),
        index: rows.indexOf(chosen)}};
}"""


def browser_type_into(target, text, index=None):
    """Type into a field or code editor found by visible label or selector."""
    query = " ".join(str(target or "").split())
    if not query:
        return "ERROR: browser_type_into needs a non-empty target label or selector."
    value = "" if text is None else str(text)
    idx = None
    if index is not None and str(index).strip() != "":
        try:
            idx = int(index)
        except (TypeError, ValueError):
            return "ERROR: index must be a non-negative integer."
        if idx < 0 or (isinstance(index, float) and not float(index).is_integer()):
            return "ERROR: index must be a non-negative integer."
    selector_like = bool(re.match(r"^(?:\[|#|\.|(?:css|text|xpath)=|input\b|textarea\b|select\b|button\b)",
                                  query.lower())) or query.startswith(("#", "[", "."))

    def finish(page, loc, name):
        if _is_monaco_editor(loc) or _is_codemirror_editor(loc):
            # Editors can expose a 1px/hidden textarea; focus goes through JS.
            result = _type_code_editor(page, loc, name, value)
        else:
            loc.wait_for(state="visible", timeout=5000)
            loc.fill(value, timeout=5000)
            result = f"Typed into {name}."
        lines = [result, f"Current URL: {page.url}", f"Page title: {page.title()}"]
        return _append_controls_summary("\n".join(lines), page, settle_ms=300)

    def a(page):
        if selector_like and idx is None:
            try:
                probe = page.locator(query)
                count = probe.count()
            except Exception:
                count = 0
            if count == 1:
                return finish(page, probe.first, query)
            if count > 1:
                return (f'ERROR: selector "{query}" matches {count} elements; use a unique selector '
                        "or pass the visible label instead.")
        for attempt in range(7):
            result = page.evaluate(_FILL_SCAN_JS, {"query": query})
            if not isinstance(result, dict):
                raise RuntimeError("field scan returned no result")
            if result.get("chosen") or int(result.get("total") or 0) > 0 or attempt == 6:
                break
            page.wait_for_timeout(350)
        chosen = result.get("chosen")
        if chosen:
            loc = page.locator(f'[data-agent-id="{chosen["agent_id"]}"]')
            return finish(page, loc, f'"{chosen.get("label") or query}"')
        total = int(result.get("total") or 0)
        if total > 1:
            lines = [f'ERROR: multiple fields match "{query}" ({total}); nothing was typed. '
                     "Pass a more specific label, index=N, or an exact selector from find_inputs:"]
            lines.extend(_candidate_lines(result.get("matches") or []))
            lines.append(f"Current URL: {page.url}")
            return "\n".join(lines)
        editor = page.evaluate(_CODE_EDITOR_SCAN_JS, {"query": query, "index": idx})
        if isinstance(editor, dict):
            if editor.get("error"):
                lines = [f'ERROR: index {idx} is out of range for "{query}" '
                         f'({int(editor.get("total") or 0)} matching code editors). Nothing was typed.']
                lines.extend(_candidate_lines(editor.get("matches") or []))
                lines.append(f"Current URL: {page.url}")
                return "\n".join(lines)
            ed_chosen = editor.get("chosen")
            if ed_chosen:
                loc = page.locator(f'[data-agent-id="{ed_chosen["agent_id"]}"]')
                return finish(page, loc, f'"{ed_chosen.get("label") or query}"')
            ed_total = int(editor.get("total") or 0)
            if ed_total > 1:
                lines = [f'ERROR: multiple code editors match "{query}" ({ed_total}); nothing was typed. '
                         "Call browser_type_into again with index=N or pass an exact selector:"]
                lines.extend(_candidate_lines(editor.get("matches") or []))
                lines.append(f"Current URL: {page.url}")
                return "\n".join(lines)
        lines = [f'ERROR: no visible input or code editor matched "{query}"; nothing was typed.',
                 "Pass a label from find_inputs or browser_type_into(target, text, index=N).",
                 f"Current URL: {page.url}"]
        return "\n".join(lines)

    try:
        return _run(a)
    except Exception as e:
        return (f"ERROR typing into '{query}': {e}\n"
                "Tip: call find_inputs to see fields and code editors, or pass an exact selector.")


_FILL_SCAN_JS = r"""({query}) => {
    const norm = s => String(s || '').replace(/\s+/g, ' ').trim();
    const BAD_INPUT = new Set(['hidden','checkbox','radio','submit','button','reset','file','image','range','color']);
    const STOP = new Set(['BUTTON','A','SELECT','OPTION','SCRIPT','STYLE','NOSCRIPT','TEMPLATE']);
    const visible = el => {
        const r = el.getBoundingClientRect(), s = window.getComputedStyle(el);
        return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'
            && s.opacity !== '0' && !el.disabled && el.getAttribute('aria-hidden') !== 'true';
    };
    const isFillable = el => {
        const tag = el.tagName;
        if (tag === 'TEXTAREA') return !el.readOnly;
        if (tag === 'INPUT') return !BAD_INPUT.has((el.getAttribute('type') || 'text').toLowerCase()) && !el.readOnly;
        if (el.isContentEditable) return true;
        const role = (el.getAttribute('role') || '').toLowerCase();
        return role === 'textbox' || role === 'searchbox' || role === 'combobox';
    };
    const textOf = (node) => {
        if (!node) return '';
        const parts = [];
        const visit = (n) => {
            if (!n) return;
            if (n.nodeType === 3) {
                const t = norm(n.nodeValue);
                if (t) parts.push(t);
                return;
            }
            if (n.nodeType !== 1) return;
            const tag = n.tagName;
            if (tag === 'SCRIPT' || tag === 'STYLE' || tag === 'NOSCRIPT' || tag === 'TEMPLATE') return;
            if (n.getAttribute && n.getAttribute('aria-hidden') === 'true') return;
            const st = window.getComputedStyle(n);
            if (st.display === 'none' || st.visibility === 'hidden' || st.opacity === '0') return;
            if (tag === 'SLOT') {
                for (const k of n.assignedNodes({flatten: true})) visit(k);
                return;
            }
            const kids = n.shadowRoot ? n.shadowRoot.childNodes : n.childNodes;
            for (const k of Array.from(kids || [])) visit(k);
        };
        visit(node);
        return norm(parts.join(' '));
    };
    const labelFields = (el) => {
        const out = [];
        const push = (v) => { const t = norm(v); if (t && !out.includes(t)) out.push(t); };
        try {
            if (el.labels) for (const l of Array.from(el.labels)) push(textOf(l));
        } catch (e) {}
        push(el.getAttribute('aria-label'));
        const ids = el.getAttribute('aria-labelledby');
        if (ids) {
            for (const id of ids.split(/\s+/)) {
                const n = document.getElementById(id);
                if (n) push(textOf(n));
            }
        }
        for (const a of ['placeholder','aria-placeholder','data-placeholder','title','name','id']) push(el.getAttribute(a));
        if (el.isContentEditable) push(textOf(el).slice(0, 80));
        return out;
    };
    const candidates = [];
    const walk = (el) => {
        if (!el || el.nodeType !== 1) return;
        const tag = el.tagName;
        if (STOP.has(tag)) return;
        if (el.getAttribute('aria-hidden') === 'true') return;
        if (isFillable(el)) {
            if (visible(el)) candidates.push(el);
            return;
        }
        if (tag === 'SLOT') {
            for (const n of el.assignedElements({flatten: true})) walk(n);
            return;
        }
        const kids = el.shadowRoot ? el.shadowRoot.children : el.children;
        for (const kid of Array.from(kids || [])) walk(kid);
    };
    if (document.body) for (const kid of Array.from(document.body.children)) walk(kid);
    const q = norm(query).toLowerCase();
    const rows = [];
    candidates.forEach((el, order) => {
        const fields = labelFields(el);
        if (!fields.length) return;
        if (!fields.join(' ').toLowerCase().includes(q)) return;
        let score = 2;
        if (fields.some(f => f.toLowerCase() === q)) score = 0;
        else if (fields.some(f => f.toLowerCase().startsWith(q))) score = 1;
        const tag = el.tagName.toLowerCase();
        const type = tag === 'input' ? (el.getAttribute('type') || 'text') : '';
        const role = el.getAttribute('role') || '';
        const shown = fields.find(f => f.toLowerCase().includes(q)) || fields[0];
        const kind = tag + (type ? ' type=' + type : '') + (role ? ' role=' + role : '');
        rows.push({el, order, score, label: (shown || '(no label)').slice(0, 100), tag, type, role,
            multiline: tag === 'textarea' || !!el.isContentEditable, kind});
    });
    rows.sort((a, b) => (a.score - b.score) || (a.order - b.order));
    const summarize = r => ({tag: r.tag, type: r.type, role: r.role, label: r.label, kind: r.kind});
    const exact = rows.filter(r => r.score === 0);
    const base = {total: rows.length, visible: candidates.length, matches: rows.slice(0, 10).map(summarize)};
    let chosen = null;
    if (rows.length === 1) chosen = rows[0];
    else if (exact.length === 1) chosen = exact[0];
    if (!chosen) return base;
    chosen.el.setAttribute('data-agent-id', 'bf-' + Date.now().toString(36) + '-' + Math.random().toString(36).slice(2));
    return {...base, chosen: {...summarize(chosen), agent_id: chosen.el.getAttribute('data-agent-id'),
        multiline: chosen.multiline, index: rows.indexOf(chosen)}};
}"""


def _submit_flag(value):
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip().lower() not in ("false", "0", "no", "off", "")
    return bool(value)


def browser_fill(label, text, submit=True):
    """Find a visible input by label and fill it; press Enter for single-line inputs."""
    query = " ".join(str(label or "").split())
    if not query:
        return "ERROR: browser_fill needs a non-empty label."
    value = "" if text is None else str(text)
    submit_flag = _submit_flag(submit)

    def a(page):
        for attempt in range(7):
            result = page.evaluate(_FILL_SCAN_JS, {"query": query})
            if not isinstance(result, dict):
                raise RuntimeError("field scan returned no result")
            if result.get("chosen") or int(result.get("total") or 0) > 0 or attempt == 6:
                break
            page.wait_for_timeout(350)
        chosen = result.get("chosen")
        if not chosen:
            total = int(result.get("total") or 0)
            if total > 1:
                lines = [f'ERROR: multiple inputs match "{query}" ({total}); nothing was filled. '
                         "Call find_inputs, then browser_type(selector, text) with the exact selector:"]
                lines.extend(_candidate_lines(result.get("matches") or []))
                if len(result.get("matches") or []) < total:
                    lines.append(f"  ... and {total - len(result.get('matches') or [])} more.")
            else:
                lines = [f'ERROR: no visible input matched "{query}"; nothing was filled.']
                if result.get("visible", 1) == 0:
                    lines.append("No visible inputs found yet; the page may still be loading.")
                lines.append("Tip: call find_inputs to see inputs, then browser_type(selector, text).")
            lines.append(f"Current URL: {page.url}")
            lines.append(f"Page title: {page.title()}")
            return "\n".join(lines)
        loc = page.locator(f'[data-agent-id="{chosen["agent_id"]}"]')
        loc.wait_for(state="visible", timeout=5000)
        shown = chosen.get("label") or query
        if _is_monaco_editor(loc) or _is_codemirror_editor(loc):
            result = _type_code_editor(page, loc, f'"{query}"', value)
            return _append_controls_summary(result, page, settle_ms=300)
        loc.fill(value, timeout=5000)
        lines = []
        if submit_flag and str(chosen.get("tag") or "").lower() == "input":
            page.keyboard.press("Enter")
            page.wait_for_timeout(350)
            lines.append(f'Filled "{shown}" and pressed Enter.')
        elif submit_flag and chosen.get("multiline"):
            lines.append(f'Filled "{shown}" (Enter not pressed for a multi-line field).')
        else:
            lines.append(f'Filled "{shown}".')
        lines.append(f"Current URL: {page.url}")
        lines.append(f"Page title: {page.title()}")
        excerpt = _page_text_excerpt(page, 600)
        if excerpt:
            lines.append("Page text (excerpt): " + excerpt)
        return _append_controls_summary("\n".join(lines), page, settle_ms=300)

    try:
        return _run(a)
    except Exception as e:
        return f"ERROR filling '{query}': {e}\nTip: call find_inputs first."


def browser_press_enter(selector="", key="Enter"):
    def a(page):
        key_name = str(key or "Enter").strip() or "Enter"
        if selector:
            page.locator(selector).press(key_name)
        else:
            page.keyboard.press(key_name)
        lines = [f"Pressed {key_name}.", f"Current URL: {page.url}",
                 f"Page title: {page.title()}"]
        return _append_controls_summary("\n".join(lines), page, settle_ms=250)
    try:
        return _run(a)
    except Exception as e:
        return f"ERROR pressing {key or 'Enter'}: {e}"


def browser_scroll(direction="down", amount=800):
    def a(page):
        page.mouse.wheel(0, amount if direction == "down" else -amount)
        lines = [f"Scrolled {direction} by {amount}px", f"Current URL: {page.url}",
                 f"Page title: {page.title()}"]
        return _append_controls_summary("\n".join(lines), page, settle_ms=250)
    try:
        return _run(a)
    except Exception as e:
        return f"ERROR scrolling: {e}"


def browser_wait(seconds=2, selector="", text="", state="visible", timeout=15):
    """Wait for a delay, a selector/text to appear, or a selector to change state."""
    try:
        delay = max(0.0, min(20.0, float(seconds or 0)))
        timeout_s = max(0.5, min(30.0, float(timeout or 15)))
        wait_state = str(state or "visible").strip().lower()
        if wait_state not in ("visible", "attached", "hidden", "detached"):
            return "ERROR: state must be one of visible, attached, hidden, detached."
        timeout_ms = int(timeout_s * 1000)

        def a(page):
            if selector:
                page.locator(selector).first.wait_for(state=wait_state, timeout=timeout_ms)
                status = f"Wait met: selector is {wait_state}: {selector}"
            elif text:
                page.get_by_text(text, exact=False).first.wait_for(state="visible", timeout=timeout_ms)
                status = f"Wait met: text appeared: {text}"
            else:
                page.wait_for_timeout(max(1, int(delay * 1000)))
                status = f"Waited {delay:g}s."
            return f"{status}\nCurrent URL: {page.url}\nPage title: {page.title()}"

        return _run(a, timeout=timeout_s + 15)
    except Exception as e:
        return f"ERROR waiting: {e}"


def browser_wait_for(text="", selector="", url="", timeout=60):
    """Wait in one call until the given text, selector and/or URL substring appear; returns evidence."""
    want_text = " ".join(str(text or "").split())
    want_selector = str(selector or "").strip()
    want_url = str(url or "").strip()
    if not (want_text or want_selector or want_url):
        return "ERROR: browser_wait_for needs text, selector, or url."
    try:
        timeout_s = max(1.0, min(120.0, float(timeout if timeout is not None else 60)))
    except (TypeError, ValueError):
        return "ERROR: timeout must be a number of seconds (max 120)."
    needle = want_text.lower()

    def a(page):
        start = time.monotonic()
        deadline = start + timeout_s
        met = False
        parts = []
        page_text = ""
        while True:
            parts = []
            ok = True
            if want_url:
                if want_url.lower() in str(page.url or "").lower():
                    parts.append(f"url contains {want_url}")
                else:
                    ok = False
            if want_selector:
                try:
                    if page.locator(want_selector).first.is_visible():
                        parts.append(f"selector visible: {want_selector}")
                    else:
                        ok = False
                except Exception:
                    ok = False
            if want_text:
                try:
                    raw = page.evaluate(_PAGE_TEXT_JS)
                except Exception:
                    raw = ""
                page_text = raw if isinstance(raw, str) else ""
                if needle in " ".join(page_text.split()).lower():
                    parts.append(f'text "{want_text}" appeared')
                else:
                    ok = False
            if ok:
                met = True
                break
            if time.monotonic() >= deadline:
                break
            page.wait_for_timeout(400)
        elapsed = max(0.0, time.monotonic() - start)
        if met:
            lines = [f"Wait met after {elapsed:.1f}s: " + ", ".join(parts)]
            if not page_text:
                page_text = _page_text_excerpt(page, 4000)
            excerpt = _excerpt_from_text(page_text, want_text, 800)
        else:
            missing = []
            if want_text:
                missing.append(f'text "{want_text}"')
            if want_selector:
                missing.append(f"selector {want_selector}")
            if want_url:
                missing.append(f"url containing {want_url}")
            lines = [f"Wait NOT met after {elapsed:.1f}s: still missing " + ", ".join(missing)]
            if not page_text:
                page_text = _page_text_excerpt(page, 4000)
            excerpt = _excerpt_from_text(page_text, "", 800)
        lines.append(f"Current URL: {page.url}")
        lines.append(f"Page title: {page.title()}")
        if excerpt:
            lines.append(("Page text (match context): " if met and want_text else "Page text (excerpt): ") + excerpt)
        return "\n".join(lines)

    try:
        return _run(a, timeout=timeout_s + 15)
    except Exception as e:
        return f"ERROR waiting for condition: {e}"


def browser_tabs(action="list", index=-1, url=""):
    """List, open, switch or close tabs in the automation browser."""
    action = str(action or "list").strip().lower()
    if action not in ("list", "new", "switch", "close"):
        return "ERROR: action must be one of list, new, switch, close."

    def a(page):
        global _page
        if page is None:
            return "ERROR: no browser page is open."
        context = page.context
        pages = [p for p in context.pages if not p.is_closed()]
        if action == "list":
            lines = [f"Open tabs ({len(pages)}):"]
            for i, tab in enumerate(pages):
                try:
                    title = (tab.title() or "")[:80]
                except Exception:
                    title = ""
                marker = "*" if tab is page else " "
                lines.append(f"{marker} [{i}] {title} | {tab.url[:220]}")
            lines.append("* = active tab. Use browser_tabs(action='switch', index=N).")
            return "\n".join(lines)
        if action == "new":
            tab = context.new_page()
            _page = tab
            if str(url or "").strip():
                tab.goto(_normalize_url(url), wait_until="domcontentloaded", timeout=30000)
            return (f"Opened new tab [{len(pages)}].\nCurrent URL: {tab.url}\n"
                    f"Page title: {tab.title()}")
        try:
            idx = int(index)
        except (TypeError, ValueError):
            return "ERROR: index must be an integer."
        if idx < 0:
            idx = len(pages) + idx
        if idx < 0 or idx >= len(pages):
            return f"ERROR: tab index out of range; there are {len(pages)} open tab(s)."
        target = pages[idx]
        if action == "switch":
            _page = target
            try:
                target.bring_to_front()
            except Exception:
                pass
            return (f"Switched to tab [{idx}].\nCurrent URL: {target.url}\n"
                    f"Page title: {target.title()}")
        target.close()
        remaining = [p for p in context.pages if not p.is_closed()]
        if not remaining:
            _page = context.new_page()
        elif target is page:
            _page = remaining[-1]
            try:
                _page.bring_to_front()
            except Exception:
                pass
        else:
            _page = page
        return (f"Closed tab [{idx}].\nCurrent URL: {_page.url}\n"
                f"Page title: {_page.title()}")

    try:
        return _run(a)
    except Exception as e:
        return f"ERROR managing tabs: {e}"


def browser_upload(selector, path):
    """Select a local file on a file input. Requires approval before it runs."""
    abs_path = os.path.abspath(os.path.expanduser(str(path or "")))
    if not str(path or "").strip() or not os.path.isfile(abs_path):
        return f"ERROR: upload file not found: {path}"
    args = {"selector": selector, "path": abs_path}
    if not approvals.in_flight():
        _, blocked = approvals.request_external(
            "browser_upload", args,
            f"upload file '{os.path.basename(abs_path)}' to website control {selector}",
        )
        if blocked:
            return blocked

    def a(page):
        file_input = page.locator(selector).first
        file_input.set_input_files(abs_path, timeout=8000)
        return (f"Selected file for upload: {abs_path}\nControl: {selector}\n"
                f"Current URL: {page.url}\nPage title: {page.title()}\n"
                "The file is attached to that input; submit/send is a separate step. "
                "Inspect the page before claiming the upload finished.")

    try:
        return _run(a)
    except Exception as e:
        return f"ERROR uploading '{abs_path}': {e}\nTip: call find_inputs first; the selector must match an <input type=file>."


def _safe_download_path(suggested_name):
    name = os.path.basename(str(suggested_name or "").strip()) or "download.bin"
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(". ") or "download.bin"
    os.makedirs(AGENT_DOWNLOAD_DIR, exist_ok=True)
    stem, ext = os.path.splitext(name)
    candidate = os.path.join(AGENT_DOWNLOAD_DIR, name)
    counter = 1
    while os.path.exists(candidate):
        candidate = os.path.join(AGENT_DOWNLOAD_DIR, f"{stem}-{counter}{ext}")
        counter += 1
    return candidate


def browser_download(selector_or_text, timeout_seconds=25):
    """Click a download control and save the file to Downloads/Local_4gent."""
    try:
        timeout_ms = int(max(5.0, min(60.0, float(timeout_seconds or 25))) * 1000)

        def a(page):
            loc = _browser_target(page, selector_or_text)
            blocked = approvals.check_click(selector_or_text, page.url, _control_label(loc))
            if blocked:
                return blocked
            with page.expect_download(timeout=timeout_ms) as download_info:
                loc.click(timeout=8000)
            download = download_info.value
            suggested = download.suggested_filename or "download.bin"
            dest = _safe_download_path(suggested)
            download.save_as(dest)
            return (f"Downloaded: {os.path.basename(dest)}\nSaved to: {dest}\n"
                    f"Suggested name: {suggested}\nSource page: {page.url}\n"
                    "Verify the saved file before relying on its contents.")

        return _run(a, timeout=timeout_ms / 1000 + 20, retry_closed=False)
    except Exception as e:
        return f"ERROR downloading '{selector_or_text}': {e}\nTip: use browser_download on a button/link that triggers the download."


def browser_clipboard(action="read", text="", max_chars=6000):
    """Read the browser clipboard or write text to it (e.g. after clicking Copy)."""
    action = str(action or "read").strip().lower()
    if action not in ("read", "write"):
        return "ERROR: action must be read or write."
    limit = max(100, min(int(max_chars or 6000), 10000))

    def a(page):
        if action == "write":
            payload = str(text or "")
            page.evaluate("async (t) => { await navigator.clipboard.writeText(t); return true; }", payload)
            return f"Copied {len(payload)} characters to the clipboard."
        value = page.evaluate("async () => await navigator.clipboard.readText()")
        value = "" if value is None else str(value)
        if not value:
            return "Clipboard is empty."
        clipped = value[:limit]
        suffix = "" if len(value) <= limit else f"\n[clipboard truncated at {limit} chars]"
        return f"Clipboard ({len(value)} chars):\n{clipped}{suffix}"

    try:
        return _run(a)
    except Exception as e:
        return f"ERROR accessing clipboard: {e}\nTip: click the page's Copy button first, then retry."


def watch_reels(count=5):
    count = max(1, min(count, 15))

    def a(page):
        page.goto("https://www.instagram.com/reels/", wait_until="domcontentloaded", timeout=20000)
        page.wait_for_timeout(1800)
        summaries, last = [], None
        for i in range(count):
            text = page.inner_text("body")[:220].replace("\n", " ").strip()
            summaries.append(f"{i + 1}. {'(feed stuck)' if text == last else text}")
            last = text
            page.keyboard.press("ArrowDown")
            page.wait_for_timeout(random.randint(3000, 6000))
        return "\n".join(summaries)
    try:
        return _run(a, timeout=90)
    except Exception as e:
        return f"ERROR watching reels: {e}"


def browser_screenshot():
    def a(page):
        path = os.path.join(SCREENSHOT_DIR, f"browser_{uuid.uuid4().hex}.png")
        page.screenshot(path=path)
        return screenshot_result(path, "Browser viewport screenshot", getattr(config, "LLM_VISION_MAX_EDGE", 1280))
    try:
        return _run(a)
    except Exception as e:
        return f"ERROR taking screenshot: {e}"


def browser_close():
    if _context is None and _page is None:
        return "Browser already closed"

    def a(page):
        _reset()
        return "Browser closed"

    try:
        return _run(a, ensure=False)
    except Exception as e:
        return f"ERROR closing browser: {e}"


# ── Web Search ────────────────────────────────────────────────────────────────

def web_search(query, max_results=5):
    """Search the web via DuckDuckGo's HTML endpoint — no API key required.
    Returns title/url/snippet per result. For anything time-sensitive or
    requiring interaction, prefer browser_open + get_page_text instead."""
    try:
        url = "https://html.duckduckgo.com/html/?" + urllib.parse.urlencode({"q": query})
        req = urllib.request.Request(url, headers={"User-Agent": _BROWSER_UA})
        with urllib.request.urlopen(req, timeout=15) as resp:
            html = resp.read().decode("utf-8", errors="replace")
        pattern = re.compile(
            r'class="result__a"[^>]*href="([^"]+)"[^>]*>(.*?)</a>.*?class="result__snippet"[^>]*>(.*?)</a>',
            re.S,
        )
        clean = lambda s: re.sub(r"<[^>]+>", "", s).strip()
        results = []
        for m in pattern.finditer(html):
            raw_url, title, snippet = m.groups()
            results.append(f"{clean(title)}\n{raw_url}\n{clean(snippet)}")
            if len(results) >= max_results:
                break
        return "\n\n".join(results) if results else "No results found."
    except Exception as e:
        return f"ERROR searching '{query}': {e}"

# ── Waiting ───────────────────────────────────────────────────────────────────

def wait(seconds):
    """Pause for N seconds (capped at 120) — use for page loads, downloads, animations."""
    try:
        seconds = max(0.0, min(float(seconds), 120.0))
    except Exception:
        return f"ERROR: seconds must be a number, got '{seconds}'"
    time.sleep(seconds)
    return f"Waited {seconds}s"

# ── Persistent Terminal ("terminal chatting") ─────────────────────────────────
# Unlike run_shell_command (one-shot, blocks until exit), these keep a shell
# process alive so the agent can send several commands and read output between
# them — useful for REPLs, servers, watch commands, multi-step CLI workflows.

_term = TerminalSession()

def terminal_start(shell=""):
    """Start a persistent interactive shell session (default: PowerShell on
    Windows, bash elsewhere). Only one session is active at a time."""
    if shell.strip():
        blocked = approvals.check_shell(shell, "terminal_start", {"shell": shell}, force=True)
        if blocked: return blocked
    return _term.start(shell)

def terminal_run(command, timeout=30):
    """Run ONE command in the persistent shell and return its output when it
    finishes. Use this instead of terminal_send + terminal_read for normal
    commands: it waits for the command's end marker, so no guessing/sleeping."""
    try:
        timeout = float(timeout)
    except Exception:
        timeout = 30.0
    blocked = approvals.check_shell(command, "terminal_run", {"command": command, "timeout": timeout})
    if blocked: return blocked
    return _term.run(command, timeout=timeout).as_text()

def terminal_send(command):
    """Send one command line WITHOUT waiting — only for interactive programs
    (REPLs, prompts, servers). For normal commands use terminal_run."""
    blocked = approvals.check_shell(command, "terminal_send", {"command": command})
    if blocked: return blocked
    return _term.send(command)

def terminal_read(wait_seconds=2.0):
    """Collect output from a session started with terminal_send. Stops after the
    stream has been quiet for a moment (default/max bounds: 0.2s–30s)."""
    try:
        wait_seconds = float(wait_seconds)
    except Exception:
        wait_seconds = 2.0
    return _term.read(wait_seconds)

def terminal_close():
    """Terminate the persistent terminal session and its child processes."""
    return _term.close()

def python_run_script(path, stdin="", timeout=15, mode="run", _approved_hash=None):
    """Compile or execute a Python file with explicit, finite stdin (no shell)."""
    try:
        if mode not in ("run", "syntax"):
            return "ERROR: mode must be run or syntax."
        script = os.path.abspath(_resolve(path))
        if not os.path.isfile(script) or not script.lower().endswith(".py"):
            return "ERROR: Provide the exact existing .py file path."
        if os.path.getsize(script) > 2 * 1024 * 1024 or len(stdin) > 32768:
            return "ERROR: Python test exceeds the file (2 MiB) or stdin (32,768 characters) limit."
        timeout = max(1, min(60, int(timeout)))
        with open(script, "rb") as f:
            source = f.read()
        import hashlib
        source_hash = hashlib.sha256(source).hexdigest()
        if _approved_hash is not None and source_hash != _approved_hash:
            return "ERROR: Python file changed since the approval request; inspect it and request fresh approval."
        compile(source, script, "exec", dont_inherit=True)
        if mode == "syntax":
            return f"Syntax check passed: {script}. No code was executed."
        # Preserve the approval gate for obvious destructive operations. This
        # tool runs ordinary local Python and is not an isolation sandbox.
        source_text = source.decode("utf-8", errors="replace")
        risky = re.search(r"(?:\bshutil\s*\.\s*rmtree|\bos\s*\.\s*(?:remove|unlink|rmdir|removedirs)|\.\s*(?:unlink|rmdir))\s*\(", source_text, re.I)
        blocked = approvals.check_shell(f"python {script}", "python_run_script",
            {"path": path, "stdin": stdin, "timeout": timeout, "mode": mode, "_approved_hash": source_hash},
            force=bool(risky or approvals.DESTRUCTIVE_SHELL_RE.search(source_text)))
        if blocked: return blocked
        result = subprocess.run([sys.executable, "-u", script], input=stdin,
            cwd=os.path.dirname(script), encoding="utf-8", errors="replace",
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        stdout, stderr = result.stdout or "", result.stderr or ""
        message = f"exit_code={result.returncode} ok={result.returncode == 0}\nstdout:\n{stdout[:2200]}\nstderr:\n{stderr[:900]}"
        if len(stdout) > 2200 or len(stderr) > 900: message += "\n[output truncated]"
        if "EOFError" in stderr:
            message += "\nTest input was exhausted. Supply enough newline-separated stdin values or test a deterministic branch; this does not by itself prove the program is broken."
        return message
    except subprocess.TimeoutExpired:
        return "ERROR: Python test timed out; the direct child was stopped. Check for an input loop or use a smaller deterministic test."
    except SyntaxError as e:
        return f"ERROR: Python syntax error at line {e.lineno}: {e.msg}"
    except Exception as e:
        return f"ERROR testing Python script: {e}"

def powershell_run_script(path, timeout=30, mode="run", _approved_hash=None):
    """Parse or execute an existing .ps1 file directly (no shell quoting)."""
    try:
        if mode not in ("run", "syntax"):
            return "ERROR: mode must be run or syntax."
        script = os.path.abspath(_resolve(path))
        if not os.path.isfile(script) or not script.lower().endswith(".ps1"):
            return "ERROR: Provide the exact existing .ps1 file path."
        if os.path.getsize(script) > 2 * 1024 * 1024:
            return "ERROR: PowerShell script exceeds the 2 MiB file limit."
        try:
            timeout = max(1, min(120, int(timeout)))
        except (TypeError, ValueError):
            return "ERROR: timeout must be an integer between 1 and 120 seconds."
        with open(script, "rb") as handle:
            source = handle.read()
        import hashlib
        source_hash = hashlib.sha256(source).hexdigest()
        if _approved_hash is not None and source_hash != _approved_hash:
            return "ERROR: PowerShell file changed since the approval request; inspect it and request fresh approval."
        shell = shutil.which("powershell") if os.name == "nt" else None
        shell = shell or shutil.which("pwsh")
        if not shell:
            return "ERROR: PowerShell is not installed (looked for powershell and pwsh)."
        prefix = ("[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "
                  "$OutputEncoding=[System.Text.Encoding]::UTF8; "
                  "$ProgressPreference='SilentlyContinue'; ")
        if mode == "syntax":
            command = prefix + (
                "$p=$env:L4G_PS_SCRIPT; $t=$null; $e=$null; "
                "[System.Management.Automation.Language.Parser]::ParseFile($p,[ref]$t,[ref]$e) | Out-Null; "
                "if ($e -and $e.Count -gt 0) { $e | ForEach-Object { Write-Output "
                "(\"line {0}: {1}\" -f $_.Extent.StartLineNumber, $_.Message) }; exit 1 }; "
                "Write-Output 'Syntax check passed. No code was executed.'"
            )
        else:
            source_text = source.decode("utf-8", errors="replace")
            risky = re.search(
                r"\b(remove-item|clear-content|clear-item|stop-process|stop-service|taskkill|"
                r"shutdown|restart-computer|stop-computer|set-executionpolicy|disable-[a-z]+|"
                r"remove-[a-z]+|format-volume|clear-disk|initialize-disk|reg\s+delete)\b",
                source_text, re.I,
            )
            blocked = approvals.check_shell(
                f"powershell script {script}", "powershell_run_script",
                {"path": path, "timeout": timeout, "mode": mode, "_approved_hash": source_hash},
                force=bool(risky or approvals.DESTRUCTIVE_SHELL_RE.search(source_text)),
            )
            if blocked:
                return blocked
            command = prefix + (
                "try { & $env:L4G_PS_SCRIPT; $__l4g_ok=$?; $__l4g_code=$LASTEXITCODE; "
                "if (-not $__l4g_ok) { if ($null -ne $__l4g_code -and $__l4g_code -ne 0) "
                "{ exit [int]$__l4g_code }; exit 1 }; exit 0 } "
                "catch { [Console]::Error.WriteLine($_.ToString()); exit 1 }"
            )
        result = subprocess.run(
            [shell, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", command],
            cwd=os.path.dirname(script), stdin=subprocess.DEVNULL,
            encoding="utf-8", errors="replace",
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout,
            env={**os.environ, "L4G_PS_SCRIPT": script},
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        stdout, stderr = result.stdout or "", result.stderr or ""
        if mode == "syntax":
            if result.returncode != 0:
                detail = (stdout.strip() or stderr.strip() or "unknown parser error")[:900]
                return f"ERROR: PowerShell syntax error:\n{detail}"
            return f"Syntax check passed: {script}. No code was executed."
        message = (f"exit_code={result.returncode} ok={result.returncode == 0}\n"
                   f"stdout:\n{stdout[:2200]}\nstderr:\n{stderr[:900]}")
        if len(stdout) > 2200 or len(stderr) > 900:
            message += "\n[output truncated]"
        return message
    except subprocess.TimeoutExpired:
        return "ERROR: PowerShell script timed out; the direct child was stopped."
    except Exception as e:
        return f"ERROR running PowerShell script: {e}"

# ── Schemas + Registry ────────────────────────────────────────────────────────

TOOL_SCHEMAS = [
    {"type":"function","function":{"name":"get_browser_history","description":"Fetch recent URLs and page titles from Google Chrome history.","parameters":{"type":"object","properties":{"limit":{"type":"integer","description":"Number of items to retrieve (default: 10)"}}}}},
    {"type":"function","function":{"name":"open_application","description":"Launch an app by name or path. Optional arguments are passed to the executable: to open a page or search in a specific browser (e.g. Brave, Edge), pass the URL as arguments, e.g. arguments='https://search.brave.com/search?q=spotify'. Use working_directory when an app needs its own folder as the current directory (for example OBS). Optionally pass wait_seconds (1-30) to wait for a new visible window and return its hwnd/title instead of guessing whether it loaded. For the automation browser use browser_open instead.","parameters":{"type":"object","properties":{"path_or_name":{"type":"string"},"arguments":{"type":"string","description":"Optional command-line arguments (for example a URL to open)"},"working_directory":{"type":"string","description":"Optional working directory for the launched executable"},"wait_seconds":{"type":"integer","description":"Optional 0-30; wait for a new visible window and report hwnd/title. Default 0 (no wait)."}},"required":["path_or_name"]}}},
    {"type":"function","function":{"name":"run_shell_command","description":"Run a shell command. Risky.","parameters":{"type":"object","properties":{"command":{"type":"string"}},"required":["command"]}}},
    {"type":"function","function":{"name":"list_files","description":"List files/folders in a directory.","parameters":{"type":"object","properties":{"directory":{"type":"string"}},"required":["directory"]}}},
    {"type":"function","function":{"name":"find_item","description":"Search for file/folder by name inside a location (Desktop/Documents/Downloads/Pictures/Music/Videos or a path). Use instead of listing directories manually.","parameters":{"type":"object","properties":{"name":{"type":"string"},"location":{"type":"string"}},"required":["name"]}}},
    {"type":"function","function":{"name":"read_file","description":"Read a text file.","parameters":{"type":"object","properties":{"path":{"type":"string"},"max_chars":{"type":"integer"}},"required":["path"]}}},
    {"type":"function","function":{"name":"write_file","description":"Overwrite a text file. Risky.","parameters":{"type":"object","properties":{"path":{"type":"string"},"content":{"type":"string"}},"required":["path","content"]}}},
    {"type":"function","function":{"name":"delete_file","description":"Delete a single FILE. Fails with a clear ERROR if the path is a folder — use delete_folder for that. Needs user approval; the call parks until they type 'approve <id>' in the terminal.","parameters":{"type":"object","properties":{"path":{"type":"string"}},"required":["path"]}}},
    {"type":"function","function":{"name":"delete_folder","description":"Delete a FOLDER and everything inside it, recursively. Use for directories like 'Adobe After Effects Auto-Save'; delete_file can never delete a folder. Call with dry_run=true first to see the file count and size. Needs user approval.","parameters":{"type":"object","properties":{"path":{"type":"string"},"dry_run":{"type":"boolean","description":"true = only report what would be deleted, delete nothing"}},"required":["path"]}}},
    {"type":"function","function":{"name":"create_directory","description":"Create a folder. Use instead of shell mkdir.","parameters":{"type":"object","properties":{"path":{"type":"string"}},"required":["path"]}}},
    {"type":"function","function":{"name":"get_running_processes","description":"List running processes.","parameters":{"type":"object","properties":{"limit":{"type":"integer"}}}}},
    {"type":"function","function":{"name":"kill_process","description":"Kill process by PID and confirm exit. Risky.","parameters":{"type":"object","properties":{"pid":{"type":"integer"}},"required":["pid"]}}},
    {"type":"function","function":{"name":"close_application","description":"Close app by name and confirm exit. Use instead of taskkill/pkill. Risky.","parameters":{"type":"object","properties":{"name":{"type":"string"}},"required":["name"]}}},
    {"type":"function","function":{"name":"take_screenshot","description":"Capture the desktop: attaches an actual image to the next vision-enabled inference and reports original/model image dimensions. Prefer UI Automation controls for routine navigation; do not inspect image files with file tools.","parameters":{"type":"object","properties":{}}}},
    {"type":"function","function":{"name":"move_mouse","description":"Move mouse to screen coordinates.","parameters":{"type":"object","properties":{"x":{"type":"integer"},"y":{"type":"integer"}},"required":["x","y"]}}},
    {"type":"function","function":{"name":"click","description":"Click at physical screen coordinates (moves the user's real mouse). NEVER use this for anything inside the browser — use browser_click instead, even if it just failed. Only for desktop apps/windows.","parameters":{"type":"object","properties":{"x":{"type":"integer"},"y":{"type":"integer"},"button":{"type":"string","enum":["left","right","middle"]}},"required":["x","y"]}}},
    {"type":"function","function":{"name":"type_text","description":"Type text at the focused input via simulated keystrokes (takes over the user's real keyboard). NEVER use this for anything inside the browser — use browser_type instead, even if it just failed. Only for desktop apps/windows.","parameters":{"type":"object","properties":{"text":{"type":"string"}},"required":["text"]}}},
    {"type":"function","function":{"name":"press_key","description":"Press a key or combo e.g. 'enter' or 'ctrl+c', via simulated keystrokes. NEVER use this for anything inside the browser — use browser_press_enter or browser_type instead. Only for desktop apps/windows.","parameters":{"type":"object","properties":{"key":{"type":"string"}},"required":["key"]}}},
    {"type":"function","function":{"name":"download_file","description":"Download a URL to Pictures/Wallpapers with browser headers (handles CDN hotlink blocks). Returns the real saved path or ERROR — never invent paths.","parameters":{"type":"object","properties":{"url":{"type":"string"},"dest_name":{"type":"string","description":"Optional filename, e.g. 'miku.jpg'"}},"required":["url"]}}},
    {"type":"function","function":{"name":"get_wallpaper","description":"Return the current Windows wallpaper path (use to verify a wallpaper change).","parameters":{"type":"object","properties":{}}}},
    {"type":"function","function":{"name":"set_wallpaper","description":"Set the Windows desktop wallpaper from a local path or http(s) URL. Downloads + converts webp automatically. Returns SUCCESS (verified) or ERROR — never substitute a random image on failure.","parameters":{"type":"object","properties":{"path_or_url":{"type":"string"}},"required":["path_or_url"]}}},
    {"type":"function","function":{"name":"set_volume","description":"Set system volume 0-100 (0 = mute). Approximate via media keys.","parameters":{"type":"object","properties":{"level":{"type":"integer"}},"required":["level"]}}},
    {"type":"function","function":{"name":"list_chrome_profiles","description":"List installed automation browsers and their persistent profile folders.","parameters":{"type":"object","properties":{}}}},
    {"type":"function","function":{"name":"browser_open","description":"Open a URL in the agent's automation browser. browser='brave'|'chrome'|'edge' selects the browser (default Brave when installed); switching closes the previous automation window. Never invent site subpaths. Returns requested/actual URL, title, HTTP status and visible controls. Verify the destination before continuing.","parameters":{"type":"object","properties":{"url":{"type":"string"},"browser":{"type":"string","description":"Optional: brave, chrome or edge"}},"required":["url"]}}},
    {"type":"function","function":{"name":"get_page_text","description":"Get current URL, page title and bounded visible text to verify the destination and content.","parameters":{"type":"object","properties":{"max_chars":{"type":"integer"}}}}},
    {"type":"function","function":{"name":"find_inputs","description":"Discover visible links, buttons and inputs with exact selectors, destination URLs and labels. Search all matching visible controls by query (e.g. History) and use offset for more results. Inspect before clicking or typing.","parameters":{"type":"object","properties":{"max_elements":{"type":"integer"},"query":{"type":"string"},"offset":{"type":"integer"}}}}},
    {"type":"function","function":{"name":"browser_click","description":"Click element by CSS selector or visible text. Returns compact updated visible controls and page evidence. Clicking anything that looks like a payment (buy/checkout/subscribe/pay) is blocked until the user confirms the purchase.","parameters":{"type":"object","properties":{"selector_or_text":{"type":"string"}},"required":["selector_or_text"]}}},
    {"type":"function","function":{"name":"browser_click_text","description":"Find a visible control by label and click it in one call. A unique exact match wins; ambiguous matches click nothing and return candidates to retry with index.","parameters":{"type":"object","properties":{"text":{"type":"string"},"index":{"type":"integer","description":"0-based candidate index from an ambiguous result"}},"required":["text"]}}},
    {"type":"function","function":{"name":"request_payment_confirmation","description":"Ask the human to approve the exact purchase, amount, current URL and exact button selector from find_inputs. Approval permits one matching click.","parameters":{"type":"object","properties":{"item":{"type":"string"},"amount":{"type":"string"},"url":{"type":"string"},"selector":{"type":"string"}},"required":["item","amount","url","selector"]}}},
    {"type":"function","function":{"name":"list_pending_approvals","description":"List destructive actions waiting for the user's approval. Use if you lost track of a blocked call.","parameters":{"type":"object","properties":{}}}},
    {"type":"function","function":{"name":"browser_type","description":"Fill an input, textarea, contenteditable or code editor (Monaco, e.g. Colab cell) by its exact CSS selector from find_inputs. In a code editor this replaces the cell's current code.","parameters":{"type":"object","properties":{"selector":{"type":"string"},"text":{"type":"string"}},"required":["selector","text"]}}},
    {"type":"function","function":{"name":"browser_type_into","description":"Type into a visible input or code editor (Monaco/CodeMirror, e.g. Colab cell) by its visible label/placeholder or a returned data-agent-id selector. Replaces existing editor code.","parameters":{"type":"object","properties":{"target":{"type":"string","description":"Visible label/placeholder or exact selector such as [data-agent-id=\"...\"]"},"text":{"type":"string"},"index":{"type":"integer","description":"0-based candidate index when several fields match"}},"required":["target","text"]}}},
    {"type":"function","function":{"name":"browser_fill","description":"Find a visible input by label or placeholder, fill it, and press Enter for single-line inputs (submit=false skips Enter). Ambiguous labels return candidates without filling.","parameters":{"type":"object","properties":{"label":{"type":"string"},"text":{"type":"string"},"submit":{"type":"boolean"}},"required":["label","text"]}}},
    {"type":"function","function":{"name":"browser_press_enter","description":"Press a key (default Enter) in the page, optionally on a selector. Use for Escape, Tab or Enter after typing.","parameters":{"type":"object","properties":{"selector":{"type":"string"},"key":{"type":"string"}}}}},
    {"type":"function","function":{"name":"browser_scroll","description":"Scroll page up or down.","parameters":{"type":"object","properties":{"direction":{"type":"string","enum":["up","down"]},"amount":{"type":"integer"}}}}},
    {"type":"function","function":{"name":"browser_wait","description":"Wait for a selector or text to appear, a selector state, or a fixed delay (seconds up to 20). Prefer this over repeated polling while pages load.","parameters":{"type":"object","properties":{"seconds":{"type":"number"},"selector":{"type":"string"},"text":{"type":"string"},"state":{"type":"string","enum":["visible","attached","hidden","detached"]},"timeout":{"type":"number"}}}}},
    {"type":"function","function":{"name":"browser_wait_for","description":"Wait up to timeout seconds (default 60, max 120) for text, selector and/or URL substring to appear; returns met or not met plus page text evidence.","parameters":{"type":"object","properties":{"text":{"type":"string"},"selector":{"type":"string"},"url":{"type":"string"},"timeout":{"type":"number"}}}}},
    {"type":"function","function":{"name":"browser_tabs","description":"List, open, switch or close tabs in the automation browser. action=list|new|switch|close; index is zero-based for switch/close; url optional for new.","parameters":{"type":"object","properties":{"action":{"type":"string","enum":["list","new","switch","close"]},"index":{"type":"integer"},"url":{"type":"string"}}}}},
    {"type":"function","function":{"name":"browser_download","description":"Click a download control and save the resulting file to Downloads/Local_4gent. Returns the exact saved path; verify it before using its contents.","parameters":{"type":"object","properties":{"selector_or_text":{"type":"string"},"timeout_seconds":{"type":"number"}},"required":["selector_or_text"]}}},
    {"type":"function","function":{"name":"browser_upload","description":"Attach a local file to an <input type=file> (selector from find_inputs). Parks for user approval first because it uploads data externally.","parameters":{"type":"object","properties":{"selector":{"type":"string"},"path":{"type":"string"}},"required":["selector","path"]}}},
    {"type":"function","function":{"name":"browser_clipboard","description":"Read the browser clipboard (e.g. after clicking a site's Copy button) or write text to it. action=read|write.","parameters":{"type":"object","properties":{"action":{"type":"string","enum":["read","write"]},"text":{"type":"string"},"max_chars":{"type":"integer"}}}}},
    {"type":"function","function":{"name":"watch_reels","description":"Open Instagram Reels and step through N reels (max 15) with 3-6s random pause between each. Give ONE short overall reaction after, not per-reel comments.","parameters":{"type":"object","properties":{"count":{"type":"integer"}}}}},
    {"type":"function","function":{"name":"browser_screenshot","description":"Capture the browser viewport as an actual visual observation for a vision-enabled model. Prefer get_page_text/find_inputs when sufficient; do not inspect screenshot paths using file tools.","parameters":{"type":"object","properties":{}}}},
    {"type":"function","function":{"name":"browser_close","description":"Close the automation browser session.","parameters":{"type":"object","properties":{}}}},
    {"type":"function","function":{"name":"web_search","description":"Search the web (DuckDuckGo, no API key needed). Returns title/url/snippet per result. Use for facts, current events, research.","parameters":{"type":"object","properties":{"query":{"type":"string"},"max_results":{"type":"integer"}},"required":["query"]}}},
    {"type":"function","function":{"name":"wait","description":"Pause for N seconds (max 120). Use before checking something that needs time to load, render, or finish.","parameters":{"type":"object","properties":{"seconds":{"type":"integer"}},"required":["seconds"]}}},
    {"type":"function","function":{"name":"terminal_start","description":"Start a persistent shell session (PowerShell/bash) you can send multiple commands to over time, unlike run_shell_command's one-shot calls. Only needed once; terminal_run starts it automatically.","parameters":{"type":"object","properties":{"shell":{"type":"string","description":"Optional shell command override."}}}}},
    {"type":"function","function":{"name":"terminal_run","description":"Run ONE PowerShell command directly on Windows (bash on Linux). Do not nest PowerShell or use Linux syntax on Windows. Return output as soon as it finishes (preferred over terminal_send + terminal_read). Set timeout for slow commands (default 30s, max 600s). Output is capped and ANSI-stripped.","parameters":{"type":"object","properties":{"command":{"type":"string"},"timeout":{"type":"integer","description":"Seconds to wait before reporting a timeout (default 30)."}},"required":["command"]}}},
    {"type":"function","function":{"name":"terminal_send","description":"Send one command line WITHOUT waiting — only for interactive programs (REPLs, prompts, servers). For normal commands use terminal_run.","parameters":{"type":"object","properties":{"command":{"type":"string"}},"required":["command"]}}},
    {"type":"function","function":{"name":"terminal_read","description":"Collect output after terminal_send. Returns when the stream is quiet, or says no output. Use terminal_run for ordinary commands.","parameters":{"type":"object","properties":{"wait_seconds":{"type":"integer"}}}}},
    {"type":"function","function":{"name":"terminal_close","description":"Terminate the persistent terminal session and its child processes.","parameters":{"type":"object","properties":{}}}},
    {"type":"function","function":{"name":"python_run_script","description":"Compile or run an existing .py file directly without PowerShell/Bash. Supply stdin as newline-separated answers for interactive programs, e.g. '42\\n50\\n75\\n'. mode=syntax checks compilation without execution; mode=run executes with finite stdin and timeout. Prefer for Python tests.","parameters":{"type":"object","properties":{"path":{"type":"string"},"stdin":{"type":"string"},"timeout":{"type":"integer"},"mode":{"type":"string","enum":["run","syntax"]}},"required":["path"]}}},
    {"type":"function","function":{"name":"powershell_run_script","description":"Parse or run an existing .ps1 file directly on Windows PowerShell without shell quoting. Prefer this for multi-line Windows automation scripts (e.g. Win32/UI work) over quoting a long one-liner. mode=syntax validates the parser without executing; mode=run executes with cwd set to the script folder and a bounded timeout. Destructive scripts require user approval.","parameters":{"type":"object","properties":{"path":{"type":"string"},"timeout":{"type":"integer","description":"Seconds before stopping the child (default 30, max 120)."},"mode":{"type":"string","enum":["run","syntax"]}},"required":["path"]}}},
]
TOOL_SCHEMAS += (office_tools.TOOL_SCHEMAS + system_tools.TOOL_SCHEMAS + file_tools.TOOL_SCHEMAS
                 + desktop_tools.TOOL_SCHEMAS + alarm_tools.TOOL_SCHEMAS + MEMORY_TOOL_SCHEMAS
                 + api_tools.TOOL_SCHEMAS)

FUNCTIONS = {
    "get_browser_history": get_browser_history,
    "open_application": open_application, "run_shell_command": run_shell_command,
    "list_files": list_files, "find_item": find_item, "read_file": read_file,
    "write_file": write_file, "delete_file": delete_file, "delete_folder": delete_folder,
    "create_directory": create_directory,
    "list_pending_approvals": list_pending_approvals,
    "request_payment_confirmation": request_payment_confirmation,
    "get_running_processes": get_running_processes, "kill_process": kill_process,
    "close_application": close_application, "take_screenshot": take_screenshot,
    "move_mouse": move_mouse, "click": click, "type_text": type_text, "press_key": press_key,
    "download_file": download_file, "get_wallpaper": get_wallpaper,
    "set_wallpaper": set_wallpaper, "set_volume": set_volume,
    "list_chrome_profiles": list_chrome_profiles,
    "browser_open": browser_open, "get_page_text": get_page_text, "find_inputs": find_inputs,
    "browser_click": browser_click, "browser_click_text": browser_click_text,
    "browser_type": browser_type, "browser_type_into": browser_type_into,
    "browser_fill": browser_fill,
    "browser_press_enter": browser_press_enter, "browser_scroll": browser_scroll,
    "browser_wait": browser_wait, "browser_wait_for": browser_wait_for, "browser_tabs": browser_tabs,
    "browser_upload": browser_upload, "browser_download": browser_download,
    "browser_clipboard": browser_clipboard,
    "watch_reels": watch_reels, "browser_screenshot": browser_screenshot, "browser_close": browser_close,
    "web_search": web_search, "wait": wait,
    "terminal_start": terminal_start, "terminal_run": terminal_run,
    "terminal_send": terminal_send, "terminal_read": terminal_read,
    "terminal_close": terminal_close,
    "python_run_script": python_run_script,
    "powershell_run_script": powershell_run_script,
    "api_request": api_tools.api_request,
    "memory": memory_tool,
    "session_search": session_search,
}
FUNCTIONS.update(office_tools.FUNCTIONS)
FUNCTIONS.update(system_tools.FUNCTIONS)
FUNCTIONS.update(file_tools.FUNCTIONS)
FUNCTIONS.update(desktop_tools.FUNCTIONS)
FUNCTIONS.update(alarm_tools.FUNCTIONS)

# ── Tool categories (hybrid toolset) ───────────────────────────────────────────
# Each tool belongs to exactly ONE category (duplicates used to inflate the
# always-exposed surface). The first five categories are the lean core and are
# exposed from the first request. The remaining categories are optional and are
# appended with select_toolset(category) only when a task needs them; once
# loaded they stay available for the session so the prompt prefix is not churned.

TOOL_CATEGORIES = {
    # Core (always available immediately)
    "browser": [
        "browser_open", "get_page_text", "find_inputs", "browser_click", "browser_click_text",
        "browser_type", "browser_type_into", "browser_fill", "browser_press_enter", "browser_scroll",
        "browser_wait", "browser_wait_for", "browser_tabs",
        "browser_upload", "browser_download", "browser_clipboard", "watch_reels",
        "browser_screenshot", "browser_close", "web_search", "get_browser_history",
        "list_chrome_profiles", "request_payment_confirmation",
    ],
    "diagnostics": list(system_tools.FUNCTIONS),
    "files": ["read_file", "write_file"],
    "system": [
        "open_application", "take_screenshot", "wait", "set_alarm",
        "terminal_start", "terminal_run", "terminal_send", "terminal_read", "terminal_close",
        "api_request",
    ],
    "desktop": [
        "desktop_list_windows", "desktop_inspect", "desktop_focus_window", "desktop_click",
        "desktop_click_text", "desktop_type", "desktop_type_into", "desktop_press_key",
        "desktop_scroll", "desktop_look", "desktop_wait", "desktop_verify",
    ],
    "memory": ["memory", "session_search"],
    # Optional specialists (loaded on demand)
    "files_extra": [
        *file_tools.FUNCTIONS, "list_files", "find_item", "delete_file", "delete_folder",
        "create_directory", "download_file", "python_run_script", "powershell_run_script",
        "list_pending_approvals",
    ],
    "desktop_extra": [
        "desktop_drag", "desktop_click_point", "desktop_clipboard", "desktop_move_resize",
    ],
    "system_extra": [
        "run_shell_command", "get_running_processes", "kill_process", "close_application",
        "move_mouse", "click", "type_text", "press_key", "get_wallpaper",
        "set_wallpaper", "set_volume",
    ],
    "office": [
        "word_write_document", "excel_write_sheet", "excel_read_range",
        "powerpoint_create", "outlook_send_email",
    ],
}

CORE_CATEGORIES = ("browser", "diagnostics", "files", "system", "desktop", "memory")
OPTIONAL_CATEGORIES = ("files_extra", "desktop_extra", "system_extra", "office", "mcp")

CATEGORY_DESCRIPTIONS = {
    "browser": "automation browser tabs/navigation, page inspection, clicking/typing, downloads, clipboard, uploads, search/history",
    "diagnostics": "PC specs, CPU, physical RAM, GPU VRAM and temperature, monitor layout/DPI, disk free space, network info and process resource usage",
    "files": "read or overwrite a text file",
    "system": "launch an app (optional working directory/window wait), native Windows alarms, screenshots, waiting, persistent terminal sessions and approved REST API requests",
    "desktop": "Windows UI Automation core: inspect/focus windows, click/type by control or label composite, scroll, look and verify controls",
    "memory": "bounded long-term memory notes and user profile, plus keyword search of past saved conversations",
    "files_extra": "file metadata, directory listing, find/list/search, create/delete files and folders, download_file, run Python or PowerShell script files with bounded timeout, pending approvals",
    "desktop_extra": "drag, click an observed look point, clipboard and move/resize desktop windows",
    "system_extra": "one-shot shell commands, process list/kill, close apps, physical mouse/keyboard, wallpaper and volume",
    "office": "Word, Excel, PowerPoint, Outlook",
    "mcp": "tools from external MCP servers configured in mcp_config.json",
}

# ── MCP tools (Model Context Protocol — configured in mcp_config.json) ────────
# External servers connect in a background daemon thread so the prompt appears
# immediately. The built-in status tools exist from the start; server tools are
# merged into TOOL_SCHEMAS/FUNCTIONS as soon as they finish loading (_bake in
# mcp_client notifies _sync_mcp_tools, which also updates live registries).

import mcp_client

_BASE_TOOL_SCHEMAS = list(TOOL_SCHEMAS)
_BASE_FUNCTIONS = dict(FUNCTIONS)
_MCP_LOCK = threading.RLock()
_MCP_LISTENERS = []
_MCP_ANNOUNCED = set()
_MCP_NOTICES = []

# Built-in status tools are available synchronously (no servers contacted yet).
TOOL_SCHEMAS += mcp_client.builtin_schemas()
FUNCTIONS.update(mcp_client.builtin_functions())
TOOL_CATEGORIES["mcp"] = sorted(mcp_client.builtin_functions())
CATEGORY_DESCRIPTIONS["mcp"] = (
    "extra tools from external MCP servers set up in mcp_config.json, "
    "plus list_mcp_servers/reload_mcp_servers"
)
_SCHEMA_BY_NAME = {s["function"]["name"]: s for s in TOOL_SCHEMAS}

# Self-check: catches a tool that was forgotten or listed in two categories.
_categorized = {n for names in TOOL_CATEGORIES.values() for n in names}
_uncategorized = set(FUNCTIONS) - _categorized
if _uncategorized:
    raise RuntimeError(f"Tools missing from TOOL_CATEGORIES: {sorted(_uncategorized)}")
_seen_tools = set()
_duplicate_tools = []
for _names in TOOL_CATEGORIES.values():
    for _name in _names:
        if _name in _seen_tools:
            _duplicate_tools.append(_name)
        _seen_tools.add(_name)
if _duplicate_tools:
    raise RuntimeError(f"Tools listed in multiple categories: {sorted(set(_duplicate_tools))}")


def _sync_mcp_tools():
    """Merge the MCP client's current schemas/functions into the tool globals."""
    with _MCP_LOCK:
        mcp_schemas = [dict(s) for s in mcp_client.SCHEMAS]
        mcp_functions = dict(mcp_client.FUNCTIONS)
        TOOL_SCHEMAS[:] = _BASE_TOOL_SCHEMAS + mcp_schemas
        FUNCTIONS.clear()
        FUNCTIONS.update(_BASE_FUNCTIONS)
        FUNCTIONS.update(mcp_functions)
        # Stable alphabetical order: a server finishing later only appends to
        # the prefix when its name sorts after existing ones; names never churn.
        TOOL_CATEGORIES["mcp"] = sorted(mcp_functions)
        _SCHEMA_BY_NAME.clear()
        _SCHEMA_BY_NAME.update({s["function"]["name"]: s for s in TOOL_SCHEMAS})
        listeners = list(_MCP_LISTENERS)
    for listener in listeners:
        try:
            listener()
        except Exception:
            pass


def add_mcp_listener(callback):
    """Call callback() whenever MCP tools are (re)loaded in the background."""
    with _MCP_LOCK:
        _MCP_LISTENERS.append(callback)


def mcp_tool_names():
    with _MCP_LOCK:
        return list(TOOL_CATEGORIES.get("mcp", []))


def _announce_mcp_issues(issues):
    """Queue startup failures for the REPL instead of writing into a live prompt."""
    with _MCP_LOCK:
        for server, error in dict(issues or {}).items():
            signature = (server, str(error))
            if signature in _MCP_ANNOUNCED:
                continue
            _MCP_ANNOUNCED.add(signature)
            _MCP_NOTICES.append(f"server '{server}' failed to start: {error}")


def pop_mcp_notices():
    """Return and clear queued MCP startup notices (safe to call from the UI)."""
    with _MCP_LOCK:
        notices = list(_MCP_NOTICES)
        _MCP_NOTICES.clear()
    return notices


mcp_client.add_update_listener(_sync_mcp_tools)


def _load_mcp_background():
    """Start connecting MCP servers without blocking import/startup."""
    refresh_fn = mcp_client.refresh  # captured now so an import-time test patch applies

    def worker():
        try:
            issues = refresh_fn()
        except Exception as exc:
            issues = {"(mcp)": f"{type(exc).__name__}: {exc}"}
        _announce_mcp_issues(issues)
        _sync_mcp_tools()

    thread = threading.Thread(target=worker, daemon=True, name="mcp-startup")
    thread.start()
    return thread


_MCP_THREAD = _load_mcp_background()


def schemas_for(category):
    """Return the tool schemas for one category name (empty list if unknown)."""
    with _MCP_LOCK:
        names = list(TOOL_CATEGORIES.get(category, []))
        return [_SCHEMA_BY_NAME[n] for n in names if n in _SCHEMA_BY_NAME]
