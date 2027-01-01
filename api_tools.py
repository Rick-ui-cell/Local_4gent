"""Bounded REST API connector with env-injected credentials and approval gates.

This is the programmable "API" surface for tasks that have an official HTTP API.
It deliberately stays small: stdlib only, explicit timeout/size limits, and no
secret values in arguments, traces, or returned text. Header values may contain
``${ENV:NAME}`` references; they are resolved only at request time and any
resolved values are redacted from the response. Non-GET/HEAD requests park for
the same user approval used by destructive shell actions.
"""
from __future__ import annotations

import json
import os
import re
import socket
import time
from urllib import error as urlerror
from urllib import parse as urlparse
from urllib import request as urlrequest

import approvals

ALLOWED_METHODS = ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE")
SAFE_METHODS = frozenset({"GET", "HEAD"})
MAX_RESPONSE_BYTES = 2_000_000
_ENV_REF = re.compile(r"\$\{ENV:([A-Za-z_][A-Za-z0-9_]*)\}")
_HEADER_NAME = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")


class ApiRequestError(ValueError):
    pass


def _as_mapping(value, name):
    if value is None or value == "":
        return {}
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError) as exc:
            raise ApiRequestError(f"{name} must be a JSON object.") from exc
        if isinstance(parsed, dict):
            return parsed
    raise ApiRequestError(f"{name} must be a JSON object.")


def _resolve_headers(headers):
    raw = _as_mapping(headers, "headers")
    resolved = {}
    secrets = []
    for key, value in raw.items():
        name = str(key).strip()
        if not name or not _HEADER_NAME.match(name):
            raise ApiRequestError(f"Invalid header name {name!r}.")
        text = "" if value is None else str(value)
        if "\r" in text or "\n" in text:
            raise ApiRequestError(f"Header {name!r} must be a single line.")

        def replace(match):
            env_name = match.group(1)
            if env_name not in os.environ:
                raise ApiRequestError(
                    f"Environment variable '{env_name}' referenced by header '{name}' is not set."
                )
            secret = os.environ[env_name]
            if secret:
                secrets.append(secret)
            return secret

        expanded = _ENV_REF.sub(replace, text)
        if "\r" in expanded or "\n" in expanded:
            raise ApiRequestError(f"Header {name!r} expanded to multiple lines; refusing to send it.")
        resolved[name] = expanded
    return resolved, secrets


def _build_url(raw_url, params):
    url = str(raw_url or "").strip()
    if not url:
        raise ApiRequestError("url is required.")
    if any(ch in url for ch in ("\r", "\n")):
        raise ApiRequestError("URL must be a single line.")
    parsed = urlparse.urlsplit(url)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https") or not parsed.hostname:
        raise ApiRequestError("Only http:// and https:// URLs with a hostname are supported.")
    if parsed.username or parsed.password:
        raise ApiRequestError("Do not embed credentials in the URL; pass them via ${ENV:NAME} headers.")
    query = urlparse.parse_qsl(parsed.query, keep_blank_values=True)
    for key, value in _as_mapping(params, "params").items():
        if value is None:
            continue
        values = value if isinstance(value, (list, tuple)) else [value]
        for item in values:
            if isinstance(item, bool):
                rendered = "true" if item else "false"
            elif isinstance(item, (dict, list)):
                rendered = json.dumps(item, ensure_ascii=False, separators=(",", ":"))
            else:
                rendered = str(item)
            query.append((str(key), rendered))
    return urlparse.urlunsplit(
        (scheme, parsed.netloc, parsed.path or "/", urlparse.urlencode(query, doseq=True), "")
    )


def _origin(url):
    parsed = urlparse.urlsplit(url)
    try:
        port = parsed.port
    except ValueError:
        port = None
    host = (parsed.hostname or "").lower()
    default_port = (parsed.scheme == "http" and port == 80) or (parsed.scheme == "https" and port == 443)
    if port and not default_port:
        return f"{parsed.scheme.lower()}://{host}:{port}"
    return f"{parsed.scheme.lower()}://{host}"


def _display_url(url):
    parsed = urlparse.urlsplit(url)
    suffix = "?..." if parsed.query else ""
    return f"{parsed.scheme}://{parsed.netloc}{parsed.path or '/'}{suffix}"


class _SameOriginRedirectHandler(urlrequest.HTTPRedirectHandler):
    """Follow redirects only while the origin stays the same.

    This prevents credentials supplied for one API host from being forwarded
    to a different host by a redirect.
    """

    def __init__(self, allowed_origin):
        super().__init__()
        self.allowed_origin = allowed_origin

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urlparse.urljoin(req.full_url, newurl)
        if _origin(target) != self.allowed_origin:
            raise urlerror.HTTPError(
                target, code, "redirect to a different origin was blocked", headers, fp
            )
        return super().redirect_request(req, fp, code, msg, headers, target)


def _header(response, name):
    headers = getattr(response, "headers", None)
    if headers is None:
        return ""
    try:
        return str(headers.get(name) or "")
    except Exception:
        return ""


def _redact(text, secrets):
    output = str(text)
    for secret in sorted({s for s in secrets if s}, key=len, reverse=True):
        output = output.replace(secret, "[redacted]")
    return output


def _decode_body(raw, charset):
    try:
        return raw.decode(charset or "utf-8", errors="replace")
    except LookupError:
        return raw.decode("utf-8", errors="replace")


def _format_body(raw, content_type, charset, secrets, max_chars):
    text = _decode_body(raw, charset)
    stripped = text.lstrip()
    if "json" in (content_type or "").lower() or stripped.startswith(("{", "[")):
        try:
            text = json.dumps(json.loads(text), indent=2, ensure_ascii=False)
        except (TypeError, ValueError):
            pass
    text = _redact(text, secrets)
    truncated = len(text) > max_chars
    if truncated:
        text = text[:max_chars] + f"\n[output truncated to {max_chars} chars]"
    return text, truncated


def _read_limited(response, limit=MAX_RESPONSE_BYTES):
    try:
        raw = response.read(limit + 1)
    except TypeError:  # fake/test response without size support
        raw = response.read()
    if raw is None:
        raw = b""
    if isinstance(raw, str):
        raw = raw.encode("utf-8")
    truncated = len(raw) > limit
    return raw[:limit], truncated


def api_request(url, method="GET", headers=None, params=None, json_body=None,
                body="", timeout=20, max_chars=4000):
    """Send one bounded HTTP request to an official API.

    Header values can reference environment variables as ``${ENV:NAME}`` so
    credentials never appear in tool arguments or logs. GET/HEAD run directly;
    POST/PUT/PATCH/DELETE require user approval.
    """
    try:
        verb = str(method or "GET").strip().upper()
        if verb not in ALLOWED_METHODS:
            return f"ERROR: unsupported HTTP method {verb!r}; use one of {', '.join(ALLOWED_METHODS)}."
        try:
            timeout = max(1, min(60, int(timeout)))
        except (TypeError, ValueError):
            return "ERROR: timeout must be an integer between 1 and 60 seconds."
        try:
            max_chars = max(200, min(20000, int(max_chars)))
        except (TypeError, ValueError):
            return "ERROR: max_chars must be an integer between 200 and 20,000."
        final_url = _build_url(url, params)
        resolved_headers, secrets = _resolve_headers(headers)

        raw_body = "" if body is None else str(body)
        payload = None
        request_headers = {"User-Agent": "Local_4gent/api_request", "Accept": "*/*"}
        request_headers.update(resolved_headers)

        def has_header(name):
            return any(key.lower() == name.lower() for key in request_headers)

        if json_body is not None:
            if isinstance(json_body, str):
                try:
                    json_body = json.loads(json_body)
                except (TypeError, ValueError) as exc:
                    raise ApiRequestError("json_body is a string but not valid JSON.") from exc
            payload = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
            if not has_header("Content-Type"):
                request_headers["Content-Type"] = "application/json; charset=utf-8"
        elif raw_body:
            payload = raw_body.encode("utf-8")
            if not has_header("Content-Type"):
                request_headers["Content-Type"] = "text/plain; charset=utf-8"

        if verb not in SAFE_METHODS and not approvals.in_flight():
            approval_args = {
                "url": str(url), "method": verb,
                "headers": _as_mapping(headers, "headers"),
                "params": _as_mapping(params, "params"),
                "json_body": json_body,
                "body": raw_body,
                "timeout": timeout, "max_chars": max_chars,
            }
            summary = f"{verb} API request to {_display_url(final_url)}"
            if json_body is not None:
                summary += " (JSON body)"
            elif raw_body:
                summary += f" ({len(raw_body)} char body)"
            _, blocked = approvals.request_external("api_request", approval_args, summary)
            if blocked:
                return blocked

        request = urlrequest.Request(
            final_url, data=payload, headers=request_headers, method=verb
        )
        opener = urlrequest.build_opener(_SameOriginRedirectHandler(_origin(final_url)))
        started = time.monotonic()
        try:
            response = opener.open(request, timeout=timeout)
        except urlerror.HTTPError as exc:
            raw, too_large = _read_limited(exc)
            content_type = _header(exc, "Content-Type")
            charset = getattr(exc.headers, "get_content_charset", lambda: None)() if exc.headers else None
            formatted, cut = _format_body(raw, content_type, charset, secrets, max_chars)
            note = " [response truncated]" if too_large or cut else ""
            return _redact(
                f"ERROR: HTTP {exc.code} {exc.reason or ''}".rstrip()
                + f"\nurl: {_display_url(final_url)}\n"
                + (f"content_type: {content_type}\n" if content_type else "")
                + f"body:\n{formatted}{note}",
                secrets,
            )
        except (socket.timeout, TimeoutError):
            return (f"ERROR: API request timed out after {timeout}s. The request may have reached "
                    "the server; verify remote state before retrying a write request.")
        except urlerror.URLError as exc:
            reason = exc.reason
            if isinstance(reason, (socket.timeout, TimeoutError)):
                return (f"ERROR: API request timed out after {timeout}s. The request may have reached "
                        "the server; verify remote state before retrying a write request.")
            return _redact(f"ERROR: API request failed: {reason}", secrets)
        except Exception as exc:
            return _redact(f"ERROR: API request failed: {type(exc).__name__}: {exc}", secrets)

        with response:
            raw, too_large = _read_limited(response)
            status = getattr(response, "status", None) or getattr(response, "code", None)
            if status is None:
                try:
                    status = response.getcode()
                except Exception:
                    status = 0
            reason = getattr(response, "reason", "") or ""
            content_type = _header(response, "Content-Type")
            charset = None
            headers_obj = getattr(response, "headers", None)
            if headers_obj is not None and hasattr(headers_obj, "get_content_charset"):
                charset = headers_obj.get_content_charset()
            formatted, cut = _format_body(raw, content_type, charset, secrets, max_chars)
            note = " [response truncated]" if too_large or cut else ""
            elapsed = time.monotonic() - started
            status_line = f"HTTP {int(status)} {reason}".strip()
            if not (200 <= int(status) < 300):
                status_line = "ERROR: " + status_line
            body_text = formatted if formatted.strip() else "(empty body)"
            result = (
                f"{status_line}\n"
                f"url: {_display_url(final_url)}\n"
                + (f"content_type: {content_type}\n" if content_type else "")
                + f"elapsed_s: {elapsed:.2f}\n"
                + f"body:\n{body_text}{note}"
            )
            return _redact(result, secrets)
    except ApiRequestError as exc:
        return f"ERROR: {exc}"
    except Exception as exc:
        return _redact(f"ERROR: API request failed: {type(exc).__name__}: {exc}", [])


def _schema():
    return {
        "type": "function",
        "function": {
            "name": "api_request",
            "description": (
                "Send one bounded HTTP request to an official API (REST/JSON). Prefer this over "
                "clicking through a GUI when the service has an API. Supports GET/HEAD directly; "
                "POST/PUT/PATCH/DELETE park for user approval before sending. Header values can "
                "reference secrets as ${ENV:NAME} (resolved only at request time and redacted from "
                "outputs); never paste literal API keys. Response output is bounded and JSON is "
                "pretty-printed when possible."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "http:// or https:// URL (no embedded credentials)."},
                    "method": {"type": "string", "enum": list(ALLOWED_METHODS),
                               "description": "HTTP method (default GET). Non-GET/HEAD needs approval."},
                    "headers": {"type": "object",
                                "description": "Optional headers. Use ${ENV:NAME} for credentials, e.g. {\"Authorization\": \"Bearer ${ENV:MY_API_KEY}\"}.",
                                "additionalProperties": {"type": "string"}},
                    "params": {"type": "object", "description": "Optional query parameters (object)."},
                    "json_body": {"description": "Optional JSON request body (object, array or JSON text); sent as application/json."},
                    "body": {"type": "string", "description": "Optional raw text request body."},
                    "timeout": {"type": "integer", "description": "Timeout in seconds (default 20, max 60)."},
                    "max_chars": {"type": "integer", "description": "Maximum response characters returned (default 4000, max 20000)."},
                },
                "required": ["url"],
            },
        },
    }


TOOL_SCHEMAS = [_schema()]
FUNCTIONS = {"api_request": api_request}
