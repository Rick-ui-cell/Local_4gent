"""Explicit, bounded unattended tool permissions. Not an OS sandbox."""
from dataclasses import replace
import os
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4
from .registry import ToolRegistry
from .policy import (
    ACTION_VERBS, DesktopPolicy, INPUT_TOOLS, READ_VERBS, RED, RunBudget, TOOL_VERB,
    classify_key, normalize_key, parse_title_patterns,
)

DIAGNOSTICS = {"get_memory_info", "get_system_info", "get_gpu_info", "get_disk_info",
               "get_network_info", "get_process_usage", "get_display_info"}
READ = {"read_file", "list_files", "get_file_info", "search_file_text"}
WRITE = {"write_file"}
BROWSER = {"browser_open", "get_page_text"}
DESKTOP = {"desktop_list_windows", "desktop_inspect", "desktop_focus_window",
           "desktop_click", "desktop_click_text", "desktop_type", "desktop_type_into",
           "desktop_press_key", "desktop_scroll",
           "desktop_drag", "desktop_look", "desktop_click_point", "desktop_verify",
           "desktop_wait", "desktop_clipboard", "desktop_move_resize"}
DESKTOP_HELPERS = {"open_application", "wait"}
PROFILES = {
    "read": "Diagnostics; file reads only under an explicitly granted root.",
    "workspace": "Read plus create new .txt/.md/.csv/.json files under a granted root; no overwrites.",
    "browser": "Diagnostics and browser navigation/read on explicitly granted HTTPS origins; no clicks or typing.",
    "desktop": "Guarded UI Automation mouse/keyboard/drag/clipboard on explicitly granted desktop apps (and optional title patterns); look/verify with annotated, grounded point clicks; red actions always blocked; per-job action/time budgets.",
}

def origin(url):
    p = urlsplit(url)
    if p.scheme != "https" or not p.hostname or p.username or p.password:
        raise ValueError("Only explicit HTTPS origins are permitted.")
    return f"https://{p.hostname.lower()}" + (f":{p.port}" if p.port and p.port != 443 else "")

def scope_for(profile, root=None, origins=(), apps=(), *, window_titles=(), allowed_verbs=(), allowed_keys=()):
    import desktop_tools
    if profile not in PROFILES:
        raise ValueError("Unknown permission profile.")
    apps = sorted({desktop_tools.normalize_app(a) for a in (apps or ()) if str(a).strip()})
    if profile == "workspace" and not root:
        raise ValueError("workspace requires --root.")
    if root and profile in ("browser", "desktop"):
        raise ValueError("Browser and desktop profiles cannot access files.")
    if origins and profile != "browser":
        raise ValueError("--origin requires browser profile.")
    if profile == "browser" and not origins:
        raise ValueError("browser requires --origin https://example.com.")
    if apps and profile != "desktop":
        raise ValueError("--app requires desktop profile.")
    if (window_titles or allowed_verbs or allowed_keys) and profile != "desktop":
        raise ValueError("--window-title, --allow-verb and --allow-key require desktop profile.")
    titles, verbs, keys = [], [], []
    if profile == "desktop":
        if not apps:
            raise ValueError("desktop requires --app APP.exe (at least one explicitly granted app).")
        blocked = sorted(set(apps) & desktop_tools.UNATTENDED_BLOCKED_APPS)
        if blocked:
            raise ValueError("Browsers, shells, Explorer and secure Windows apps cannot be granted to unattended desktop jobs: "
                             + ", ".join(blocked))
        titles = list(parse_title_patterns(window_titles))
        for raw in allowed_verbs or ():
            value = str(raw or "").strip().lower()
            if not value:
                continue
            verb = TOOL_VERB.get(value, value)
            if verb not in ACTION_VERBS:
                raise ValueError(
                    f"Unknown or non-input verb '{raw}' for --allow-verb; use desktop tool names such as "
                    "desktop_click, desktop_click_text, desktop_type, desktop_type_into, desktop_press_key, "
                    "desktop_scroll, desktop_drag, desktop_click_point, desktop_clipboard, "
                    "desktop_move_resize or desktop_focus_window."
                )
            verbs.append(verb)
        for raw in allowed_keys or ():
            normalized = normalize_key(raw)
            risk = classify_key(normalized)
            if risk.level == RED:
                raise ValueError(f"Key '{raw}' is not allowed in --allow-key: {risk.reason}.")
            keys.append(normalized)
    path = Path(root).expanduser().resolve(strict=True) if root else None
    if path and not path.is_dir():
        raise ValueError("Scope root must be an existing folder.")
    result = {"root": str(path) if path else None,
              "origins": sorted({origin(u) for u in origins}),
              "apps": apps}
    if titles:
        result["window_titles"] = titles
    if verbs:
        result["allowed_verbs"] = sorted(set(verbs))
    if keys:
        result["allowed_keys"] = sorted(set(keys))
    return result

def scoped_path(root, raw):
    if not root or not isinstance(raw, str) or not raw.strip():
        raise ValueError("No file access outside an explicit root.")
    p = Path(raw)
    if not p.is_absolute():
        p = Path(root) / p
    # Reject Windows ADS, device paths, traversal and reserved device names.
    if any(":" in part or part.rstrip(" .") != part or (os.path.isreserved(part) if hasattr(os.path, "isreserved") else Path(part).is_reserved())
           for part in p.parts[1:] ):
        raise ValueError("Special or ambiguous paths are not allowed.")
    if str(p).startswith(("\\\\", "//")):
        raise ValueError("Network/device paths are not allowed.")
    resolved = p.resolve()
    if not resolved.is_relative_to(Path(root).resolve()):
        raise ValueError("Path is outside the permitted root.")
    return str(resolved)

def restricted_registry(base, profile, scope):
    import tools
    import desktop_tools
    raw_scope = dict(scope or {})
    scope = scope_for(profile, raw_scope.get("root"), raw_scope.get("origins", []), raw_scope.get("apps", []),
                      window_titles=raw_scope.get("window_titles", []),
                      allowed_verbs=raw_scope.get("allowed_verbs", []),
                      allowed_keys=raw_scope.get("allowed_keys", []))
    allowed = set(DIAGNOSTICS)
    if scope["root"]:
        allowed |= READ
    if profile == "workspace":
        allowed |= WRITE
    if profile == "browser":
        allowed |= BROWSER | {"api_request"}
    apps = tuple(scope.get("apps", []))
    desktop_policy = None
    if profile == "desktop":
        desktop_policy = DesktopPolicy.from_scope({**scope, "limits": raw_scope.get("limits") or {}})
        desktop_allowed = {name for name in DESKTOP if desktop_policy.verb_allowed(TOOL_VERB[name])}
        allowed |= desktop_allowed | DESKTOP_HELPERS

    def policy(name, args):
        try:
            if name not in allowed:
                return "Tool not granted."
            if name == "open_application":
                # Launching is limited to the explicitly granted desktop apps.
                if desktop_tools.normalize_app(args.get("path_or_name")) not in apps:
                    return "App is outside the permitted desktop apps."
            if name in READ | WRITE:
                key = "directory" if name == "list_files" else "path"
                args[key] = scoped_path(scope["root"], args.get(key))
                if name in WRITE:
                    p = Path(args[key])
                    if p.suffix.lower() not in {".txt", ".md", ".csv", ".json"} or p.exists():
                        return "Only new plain-text report files are permitted."
            if name == "get_disk_info" and args.get("path"):
                path = Path(args["path"])
                if not path.is_absolute() or str(path).startswith(("\\", "//")):
                    return "Disk path must be a local absolute path."
            if name == "browser_open" and origin(args["url"]) not in scope["origins"]:
                return "Website is outside the permitted origins."
            if name == "api_request":
                method = str(args.get("method") or "GET").strip().upper()
                if method not in ("GET", "HEAD"):
                    return "Only GET/HEAD API requests are permitted in this unattended profile."
                if origin(args.get("url", "")) not in scope["origins"]:
                    return "API URL is outside the permitted origins."
                headers = args.get("headers")
                if isinstance(headers, dict) and any(
                        "${ENV:" in str(value) for value in headers.values()):
                    return ("Environment credential expansion is not permitted in this "
                            "unattended profile.")
        except (ValueError, OSError, KeyError) as exc:
            return str(exc)

    def new_file(path, content):
        p = Path(scoped_path(scope["root"], path))
        if len(content) > 250000:
            return "ERROR: report exceeds 250,000 characters."
        if not p.parent.is_dir():
            return "ERROR: parent folder must already exist."
        # Exclusive create prevents an overwrite even if file appears after validation.
        with p.open("x", encoding="utf-8") as f:
            f.write(content)
        return f"Created {p} ({len(content)} chars)."

    # A fresh tab for each job; never navigate the interactive agent's existing tab.
    owned = [None]
    def task_page(parent):
        if owned[0] is None or owned[0].is_closed():
            page = parent.context.new_page()
            def route_request(route):
                req = route.request
                try:
                    if req.method not in ("GET", "HEAD") or (req.is_navigation_request() and origin(req.url) not in scope["origins"]):
                        route.abort()
                        return
                except ValueError:
                    route.abort()
                    return
                route.continue_()
            page.route("**/*", route_request)
            owned[0] = page
        return owned[0]

    def close_owned():
        if owned[0] is not None:
            try:
                tools._run(lambda _: owned[0].close(), retry_closed=False)
            except Exception:
                pass

    def check_page(page):
        if origin(page.url) not in scope["origins"]:
            raise ValueError("Page redirected outside permitted origins; no page content read.")

    def open_page(url):
        def action(parent):
            page = task_page(parent)
            page.goto(url, wait_until="domcontentloaded", timeout=20000)
            check_page(page)
            return f"Current URL: {page.url}\nTitle: {page.title()}"
        return tools._run(action)

    def page_text(max_chars=3000):
        def action(parent):
            page = task_page(parent)
            check_page(page)
            text = page.inner_text("body")[:max(100, min(int(max_chars), 3200))]
            check_page(page)
            return f"Current URL: {page.url}\n{text}"
        return tools._run(action)

    overrides = {"write_file": new_file, "browser_open": open_page, "get_page_text": page_text}
    if profile == "desktop":
        # Bind the job's app/title/key allowlist and budget into every guarded desktop tool.
        extras = {}
        if scope.get("window_titles"):
            extras["window_titles"] = tuple(scope["window_titles"])
        if scope.get("allowed_keys"):
            extras["allowed_keys"] = tuple(scope["allowed_keys"])
        try:
            from .remote_approval import RemoteApprover
            approver = RemoteApprover.from_env()
        except Exception:
            approver = None
        if approver is not None:
            extras["remote_approver"] = approver
            extras["job_id"] = uuid4().hex[:12]
        budget = RunBudget(desktop_policy.max_actions, desktop_policy.max_seconds)

        def desktop_wrapper(tool_name, allowed_apps, extra):
            def wrapped(**kwargs):
                if tool_name in INPUT_TOOLS:
                    reason = budget.charge(TOOL_VERB.get(tool_name, tool_name))
                    if reason:
                        return reason
                return getattr(desktop_tools, tool_name)(allowed_apps=allowed_apps, **extra, **kwargs)
            return wrapped

        for name in DESKTOP:
            overrides[name] = desktop_wrapper(name, apps, extras)
    registry = ToolRegistry(base.max_result_chars, policy=policy)
    registry.add_many([replace(s, fn=overrides.get(s.name, s.fn)) for s in base.specs() if s.name in allowed])
    categories = {cat: [n for n in names if n in registry.names()] for cat, names in base.categories.items()}
    registry.set_categories({k:v for k,v in categories.items() if v}, base.category_descriptions)
    registry.dispose_task = close_owned
    return registry
