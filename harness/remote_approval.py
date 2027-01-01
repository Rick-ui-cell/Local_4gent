"""Opt-in remote approval hook for red desktop actions in unattended jobs.

Red actions stay blocked by default. If LOCAL_4GENT_REMOTE_APPROVAL_URL is set,
the worker asks that endpoint to approve one exact control/action before the
input is sent. Protocol:
  POST endpoint  {"id","job_id","tool","summary","risk","detail","created","expires"}
                 -> {"decision":"approve"|"deny"} or anything else for "pending"
  GET  endpoint/{id} -> {"decision":"approve"|"deny"} until expires
Optional bearer token: LOCAL_4GENT_REMOTE_APPROVAL_TOKEN.
"""
from __future__ import annotations

import json
import os
import time
import urllib.request
from uuid import uuid4

DEFAULT_TIMEOUT = 12.0  # keep below the 25s desktop tool timeout


class RemoteApprover:
    def __init__(self, endpoint: str, token: str = "", timeout: float = DEFAULT_TIMEOUT,
                 poll: float = 2.0, opener=None):
        self.endpoint = str(endpoint).rstrip("/")
        self.token = str(token or "")
        self.timeout = max(1.0, min(float(timeout), 20.0))
        self.poll = max(0.2, min(float(poll), self.timeout))
        self._open = opener or urllib.request.urlopen

    @classmethod
    def from_env(cls):
        url = os.environ.get("LOCAL_4GENT_REMOTE_APPROVAL_URL", "").strip()
        if not url:
            return None
        try:
            timeout = float(os.environ.get("LOCAL_4GENT_REMOTE_APPROVAL_TIMEOUT", str(DEFAULT_TIMEOUT)))
        except ValueError:
            timeout = DEFAULT_TIMEOUT
        return cls(url, os.environ.get("LOCAL_4GENT_REMOTE_APPROVAL_TOKEN", ""), timeout=timeout)

    def _request(self, method: str, url: str, payload=None):
        headers = {"User-Agent": "Local_4gent/1.0", "Accept": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        data = None
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        with self._open(request, timeout=3.0) as response:
            raw = response.read(16384).decode("utf-8", "replace")
        try:
            parsed = json.loads(raw or "{}")
        except ValueError:
            return {}
        return parsed if isinstance(parsed, dict) else {}

    @staticmethod
    def _decision(payload):
        value = str(payload.get("decision", "") or "").strip().lower()
        if value in ("approve", "approved", "allow", "yes", "true"):
            return True
        if value in ("deny", "denied", "reject", "no", "false"):
            return False
        return None

    def request(self, *, job_id: str, tool: str, summary: str, detail: dict | None = None) -> bool:
        approval_id = uuid4().hex[:12]
        now = time.time()
        expires = now + self.timeout
        payload = {
            "id": approval_id, "job_id": job_id, "tool": tool, "summary": str(summary)[:400],
            "risk": "red", "detail": detail or {}, "created": now, "expires": expires,
            "poll_url": f"{self.endpoint}/{approval_id}",
        }
        try:
            first = self._request("POST", self.endpoint, payload)
            decision = self._decision(first)
            if decision is not None:
                return decision
            while time.time() < expires:
                time.sleep(min(self.poll, max(0.0, expires - time.time())))
                if time.time() >= expires:
                    break
                polled = self._request("GET", f"{self.endpoint}/{approval_id}")
                decision = self._decision(polled)
                if decision is not None:
                    return decision
        except Exception:
            return False
        return False
