"""Code-enforced approval gate for destructive actions and payments.

A gated tool does not run when the model calls it. The call is parked here and the
model gets a PENDING_APPROVAL message; the user answers in the REPL and
approve_action() runs it. The gate lives outside tools.py on purpose — no tool
implementation can decide to skip it, including the shell tool.
"""

import contextlib
import json
import os
import re
import time
import threading

TTL_SECONDS = 600

DESTRUCTIVE_SHELL_RE = re.compile(
    r"(rm\s+-[a-z]*[rf]|rmdir\s+/s|del\s+/[a-z]*[fs]|rd\s+/s|\b(?:remove-item|ri|rm|del|erase|rmdir|rd)\b|"
    r"format\s|diskpart|cipher\s+/w|shred\s|mkfs|dd\s+if=|>\s*/dev/sd|"
    r"reg\s+delete|regedit|cipher\s+-w|wevtutil\s+cl|takeown\s+/f|icacls\s+[^\n]*/grant)",
    re.I,
)

PAYMENT_RE = re.compile(
    r"(buy now|add to cart|purchase|checkout|check out|place order|order now|"
    r"complete (order|purchase|payment)|confirm payment|pay now|payment|"
    r"subscribe|subscription|donate|upgrade to|start free trial)",
    re.I,
)

_queued = []
_payment_tokens = []
_denied = []
_counter = 0
_execution = threading.local()
_resolve_lock = threading.Lock()


@contextlib.contextmanager
def executing():
    """Marks the one call resolve() is running, so it passes the gate instead of re-parking."""
    depth = getattr(_execution, "depth", 0)
    _execution.depth = depth + 1
    try:
        yield
    finally:
        _execution.depth = depth


def in_flight():
    return getattr(_execution, "depth", 0) > 0


def _key(tool_name, args):
    return (tool_name, json.dumps(args, sort_keys=True, default=str))


def _path_of(args):
    raw = args.get("path")
    return os.path.normcase(os.path.normpath(raw.rstrip("\\/"))) if isinstance(raw, str) and raw else None


def _related(a, b):
    """True if one path contains the other — denying a folder also refuses deleting
    its parent, or one of its children, so the model can't route around a refusal
    by deleting a bigger or smaller piece."""
    if not a or not b:
        return False
    return a == b or a.startswith(b + os.sep) or b.startswith(a + os.sep)


def _denial(tool_name, args):
    k = _key(tool_name, args)
    path = _path_of(args)
    shell_tools = {"run_shell_command", "terminal_run", "terminal_send"}
    script_tools = {"python_run_script", "powershell_run_script"}
    for entry in _denied:
        if (tool_name in shell_tools and entry["tool"] in shell_tools
                and str(args.get("command", "")).strip() == str(entry["args"].get("command", "")).strip()):
            return entry["summary"]
        if tool_name in script_tools and entry["tool"] in script_tools:
            if (str(args.get("_approved_hash", "")) == str(entry["args"].get("_approved_hash", ""))
                    and bool(args.get("_approved_hash"))):
                return entry["summary"]
        if tool_name == "api_request" and entry["tool"] == "api_request":
            if (str(args.get("method") or "GET").strip().upper()
                    == str(entry["args"].get("method") or "GET").strip().upper()
                    and str(args.get("url", "")) == str(entry["args"].get("url", ""))):
                return entry["summary"]
        if entry["key"] == k:
            return entry["summary"]
        if path and tool_name in ("delete_file", "delete_folder") and _related(path, _path_of(entry["args"])):
            return entry["summary"]
    return None


def _denied_message(tool_name, args):
    summary = _denial(tool_name, args)
    if summary is None:
        return None
    return (
        f"DENIED: the user already refused this exact action ({summary}). "
        "It was not run and will not be offered again. Do not retry it, do not "
        "split it into smaller steps to get around the refusal, and do not pursue "
        "a different tool that does the same thing. Tell the user it was denied "
        "and ask what they would like instead."
    )


def _new_id(kind):
    global _counter
    _counter += 1
    return f"{kind}-{_counter}"


def _prune():
    now = time.time()
    for item in list(_queued):
        if item["status"] != "pending" or now - item["created"] > TTL_SECONDS:
            _queued.remove(item)


def describe(tool_name, args):
    if tool_name == "delete_file":
        return f"delete file: {args.get('path')}"
    if tool_name == "delete_folder":
        return f"delete folder and everything in it: {args.get('path')}"
    if tool_name == "run_shell_command":
        return f"run shell command: {args.get('command')}"
    if tool_name == "browser_click":
        return f"click: {args.get('selector_or_text')}"
    return f"{tool_name}({args})"


def _park(kind, tool_name, args, summary, extra=""):
    _prune()
    aid = _new_id(kind)
    _queued.append({
        "id": aid, "kind": kind, "tool": tool_name, "args": dict(args),
        "summary": summary, "created": time.time(), "status": "pending",
    })
    block = (
        f"PENDING_APPROVAL {aid} ({kind})\n"
        f"{summary}\n{extra}\n"
        "This did NOT run. Do not retry it, do not look for another tool or shell "
        "command that achieves the same thing, and do not continue the task. Stop and "
        "ask the user to approve it in the terminal (they can type 'approve "
        f"{aid}' or 'deny {aid}')."
    )
    return aid, block


def request_delete(tool_name, args):
    refusal = _denied_message(tool_name, args)
    if refusal: return None, refusal
    return _park("delete", tool_name, args, describe(tool_name, args))


def request_shell(command, tool_name="run_shell_command", args=None):
    args = {"command": command} if args is None else args
    refusal = _denied_message(tool_name, args)
    if refusal: return None, refusal
    return _park("shell", tool_name, args,
                 f"{tool_name}: {command}",
                 "This shell operation requires confirmation.")


def request_external(tool_name, args, summary):
    """Park an external send/upload/account change until the human confirms."""
    refusal = _denied_message(tool_name, args)
    if refusal:
        return None, refusal
    return _park("external", tool_name, dict(args), summary,
                 "This external action sends data or changes an account and requires confirmation.")


def request_payment_confirmation(item, amount="", url="", selector="", label=""):
    """Reserve approval for one exact control on the observed page."""
    if not all(str(v).strip() for v in (item, amount, url, selector, label)):
        return None, "ERROR: Payment needs an exact item, amount, current page URL, selector and button label."
    args = {"item": item, "amount": amount, "url": url, "selector": selector, "label": label}
    refusal = _denied_message("_payment_checkpoint", args)
    if refusal: return None, refusal
    summary = f"confirm a purchase: {item} for {amount}"
    return _park("payment", "_payment_checkpoint", args, summary,
                 f"Page: {url}\nButton: {label} ({selector})")


def check_shell(command, tool_name="run_shell_command", args=None, force=False):
    """Returns a block message if this shell command needs approval, else None."""
    if in_flight():  # re-entry from resolve()'s approved execution — let it through
        return None
    if not force and not DESTRUCTIVE_SHELL_RE.search(command or ""):
        return None
    return request_shell(command, tool_name, args)[1]


def check_click(target, url="", label=""):
    """Check payment-like controls using their observed label, not just CSS."""
    if consume_payment_token(target, url, label):
        return None
    if PAYMENT_RE.search(" ".join((target, label))):
        return ("ERROR: Payment-like control requires explicit confirmation. "
                "Inspect the item and amount and call request_payment_confirmation "
                "with its exact selector and current page URL.")
    return None


def consume_payment_token(target, url="", label=""):
    """Consume only an exact page, selector and label match once."""
    now = time.time()
    _payment_tokens[:] = [t for t in _payment_tokens if now - t["created"] < TTL_SECONDS]
    for token in _payment_tokens:
        if (token["target"], token["url"], token["label"]) == (target, url, label):
            _payment_tokens.remove(token)
            return True
    return False


def clear_denials():
    """Forget refusals. Called at the start of each user turn: a refusal blocks the
    model from retrying within the task, but the user can always change their mind
    and ask again in a new turn."""
    _denied.clear()


def reset():
    _queued.clear()
    _payment_tokens.clear()
    _denied.clear()


def pending():
    _prune()
    return [i for i in _queued if i["status"] == "pending"]


def oldest_pending():
    items = pending()
    return items[0] if items else None


def resolve(approval_id, approved):
    """Run or discard a parked call. Returns (ok, message)."""
    with _resolve_lock:
        _prune()
        item = next((i for i in _queued if i["id"] == approval_id), None)
        if item is None or item["status"] != "pending":
            return False, f"No pending or unexpired approval with id '{approval_id}'."
        item["status"] = "approved" if approved else "denied"
    if not approved:
        _denied.append({"key": _key(item["tool"], item["args"]),
                        "tool": item["tool"],
                        "args": dict(item["args"]),
                        "summary": item["summary"]})
        return True, f"Denied: {item['summary']}. Nothing was changed."

    if item["tool"] == "_payment_checkpoint":
        _payment_tokens.append({"target": item["args"]["selector"],
                                "url": item["args"]["url"],
                                "label": item["args"]["label"],
                                "created": time.time()})
        return True, (f"Payment confirmed: {item['summary']}. "
                      "You may now click that button once — do not click it again.")

    import tools
    with executing():
        result = tools.FUNCTIONS[item["tool"]](**item["args"])
    return True, f"Approved action result: {item['summary']}\n{result}"