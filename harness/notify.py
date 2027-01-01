"""Best-effort notifications for unattended jobs.

Channels are local Windows toast (via a hidden PowerShell NotifyIcon), a generic
JSON webhook, Discord webhooks, or Telegram Bot API. Everything is opt-in except
the local toast, which can be disabled with LOCAL_4GENT_TOAST=0. Failures never
affect the job result.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.request

EVENT_PREFIX = {
    "succeeded": "Done",
    "failed": "Failed",
    "blocked": "Needs attention",
    "cancelled": "Stopped",
    "interrupted": "Interrupted",
    "watchdog": "Watchdog stop",
}


def _clean(text, limit=240):
    value = " ".join(str(text or "").split())
    return value[:limit] + ("…" if len(value) > limit else "")


def _toast_windows(title: str, message: str, level: str = "info") -> bool:
    if sys.platform != "win32":
        return False
    script = (
        "Add-Type -AssemblyName System.Windows.Forms;"
        "Add-Type -AssemblyName System.Drawing;"
        "$n = New-Object System.Windows.Forms.NotifyIcon;"
        "$n.Icon = [System.Drawing.SystemIcons]::Information;"
        "$n.BalloonTipTitle = $env:L4G_TITLE;"
        "$n.BalloonTipText = $env:L4G_TEXT;"
        "$n.Visible = $true;"
        "$n.ShowBalloonTip(6000);"
        "Start-Sleep -Seconds 6;"
        "$n.Dispose()"
    )
    env = dict(os.environ)
    env["L4G_TITLE"] = _clean(title, 63)
    env["L4G_TEXT"] = _clean(message, 240)
    try:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        subprocess.Popen(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", script],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env=env, creationflags=flags, close_fds=True,
        )
        return True
    except Exception:
        return False


def _post_json(url: str, payload: dict, headers: dict | None = None, timeout: float = 6.0):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url, data=body,
        headers={"Content-Type": "application/json", "User-Agent": "Local_4gent/1.0", **(headers or {})},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return int(getattr(response, "status", 200) or 200)


class Notifier:
    def __init__(self, *, toast: bool = False, webhook_url: str = "", telegram_token: str = "",
                 telegram_chat: str = "", timeout: float = 6.0, poster=None, toast_fn=None):
        self.toast = bool(toast)
        self.webhook_url = str(webhook_url or "").strip()
        self.telegram_token = str(telegram_token or "").strip()
        self.telegram_chat = str(telegram_chat or "").strip()
        self.timeout = float(timeout)
        self._poster = poster or _post_json
        self._toast_fn = toast_fn or _toast_windows

    @classmethod
    def from_env(cls) -> "Notifier":
        enabled = os.environ.get("LOCAL_4GENT_NOTIFY", "1") != "0"
        if not enabled:
            return cls()
        return cls(
            toast=os.environ.get("LOCAL_4GENT_TOAST", "1") != "0",
            webhook_url=os.environ.get("LOCAL_4GENT_NOTIFY_WEBHOOK", ""),
            telegram_token=os.environ.get("LOCAL_4GENT_TELEGRAM_BOT_TOKEN", ""),
            telegram_chat=os.environ.get("LOCAL_4GENT_TELEGRAM_CHAT_ID", ""),
        )

    @property
    def enabled(self) -> bool:
        return self.toast or bool(self.webhook_url) or bool(self.telegram_token and self.telegram_chat)

    def _webhook_targets(self):
        if self.telegram_token and self.telegram_chat:
            url = f"https://api.telegram.org/bot{self.telegram_token}/sendMessage"
            yield url, lambda title, message, level: {
                "chat_id": self.telegram_chat,
                "text": f"{title}\n{message}"[:4000],
                "disable_web_page_preview": True,
            }, {}
        if self.webhook_url:
            lowered = self.webhook_url.lower()
            if "discord.com/api/webhooks" in lowered or "discordapp.com/api/webhooks" in lowered:
                payload = lambda title, message, level: {
                    "content": f"**{title}**\n{message}"[:1900],
                    "allowed_mentions": {"parse": []},
                }
            else:
                payload = lambda title, message, level: {
                    "event": level, "title": title, "message": message,
                    "source": "Local_4gent", "created": time.time(),
                }
            yield self.webhook_url, payload, {}

    def send(self, event: str, title: str, message: str, job_id: str = "") -> dict:
        """Send to every configured channel; returns per-channel booleans."""
        title = _clean(title, 80)
        message = _clean(message, 500)
        results = {}
        if self.toast:
            try:
                results["toast"] = bool(self._toast_fn(title, message, event))
            except Exception:
                results["toast"] = False
        for index, (url, make_payload, headers) in enumerate(self._webhook_targets()):
            channel = "webhook" if len(results) == 0 or index else f"webhook{index}"
            if self.telegram_token and self.telegram_chat and "api.telegram.org" in url:
                channel = "telegram"
            extra = dict(headers)
            if job_id:
                extra["X-Local4gent-Job"] = str(job_id)[:64]
            try:
                status = self._poster(url, make_payload(title, message, event), extra, self.timeout)
                results[channel] = 200 <= int(status or 200) < 300
            except Exception:
                results[channel] = False
        return results


def job_notification(event: str, job_id: str, status: str, text: str) -> tuple[str, str]:
    label = EVENT_PREFIX.get(status, status.replace("_", " ").title())
    title = f"Local_4gent: {label}"
    body = text if text else f"Job {job_id} ended with status {status}."
    if job_id and not body.lstrip().startswith(job_id):
        body = f"[{job_id}] {body}"
    return title, _clean(body, 500)
