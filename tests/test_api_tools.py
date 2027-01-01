"""Tests for the bounded REST API connector, approvals and permissions."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import threading
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import approvals
import api_tools
from harness.registry import ToolRegistry
from harness.types import ToolKind

with patch("mcp_client.refresh", return_value={}):
    import tools


@contextmanager
def local_api(handler_fn):
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def _handle(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
            calls.append({"method": self.command, "path": self.path,
                          "headers": dict(self.headers), "body": body})
            status, payload, headers = handler_fn(self.command, self.path, dict(self.headers), body)
            if isinstance(payload, bytes):
                data = payload
            elif isinstance(payload, str):
                data = payload.encode("utf-8")
            else:
                data = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            for key, value in headers.items():
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        do_GET = _handle
        do_POST = _handle
        do_HEAD = _handle
        do_PATCH = _handle
        do_DELETE = _handle

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", calls
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


class ApiToolTests(unittest.TestCase):
    def setUp(self):
        approvals.reset()
        self.addCleanup(approvals.reset)

    def test_get_resolves_env_header_and_redacts_echo(self):
        secret = "s3cr3t-token-123"

        def handler(method, path, headers, body):
            return 200, {"ok": True, "echo": headers.get("Authorization", ""),
                         "query": path}, {"Content-Type": "application/json; charset=utf-8"}

        with patch.dict(os.environ, {"L4G_TEST_TOKEN": secret}):
            with local_api(handler) as (base, calls):
                output = api_tools.api_request(
                    base + "/v1/items",
                    headers={"Authorization": "Bearer ${ENV:L4G_TEST_TOKEN}"},
                    params={"q": "a b", "tag": ["x", "y"]},
                )
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["headers"]["Authorization"], "Bearer " + secret)
        parsed = urlsplit(calls[0]["path"])
        query = parse_qs(parsed.query)
        self.assertEqual(query["q"], ["a b"])
        self.assertEqual(query["tag"], ["x", "y"])
        self.assertTrue(output.startswith("HTTP 200"))
        self.assertIn('"ok": true', output)
        self.assertIn("[redacted]", output)
        self.assertNotIn(secret, output)

    def test_missing_env_reference_fails_before_network(self):
        with patch.dict(os.environ):
            os.environ.pop("L4G_MISSING_TOKEN", None)
            output = api_tools.api_request(
                "https://example.invalid/items",
                headers={"Authorization": "Bearer ${ENV:L4G_MISSING_TOKEN}"},
            )
        self.assertTrue(output.startswith("ERROR"))
        self.assertIn("L4G_MISSING_TOKEN", output)
        self.assertIn("is not set", output)

    def test_post_requires_approval_and_runs_approved_request(self):
        secret = "post-secret-987"

        def handler(method, path, headers, body):
            if method == "POST":
                return 201, {"created": True, "got": json.loads(body.decode("utf-8")),
                             "echo": headers.get("Authorization", "")}, {"Content-Type": "application/json"}
            return 200, {"ok": True}, {"Content-Type": "application/json"}

        with patch.dict(os.environ, {"L4G_TEST_TOKEN": secret}):
            with local_api(handler) as (base, calls):
                blocked = api_tools.api_request(
                    base + "/items", method="POST",
                    headers={"Authorization": "Bearer ${ENV:L4G_TEST_TOKEN}"},
                    json_body={"name": "widget"},
                )
                self.assertTrue(blocked.startswith("PENDING_APPROVAL"))
                self.assertEqual(calls, [])
                entry = approvals.pending()[-1]
                self.assertEqual(entry["tool"], "api_request")
                self.assertEqual(entry["args"]["headers"]["Authorization"],
                                 "Bearer ${ENV:L4G_TEST_TOKEN}")
                self.assertNotIn(secret, json.dumps(entry["args"]))
                self.assertNotIn(secret, entry["summary"])
                ok, message = approvals.resolve(entry["id"], True)
        self.assertTrue(ok)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["method"], "POST")
        self.assertEqual(calls[0]["headers"]["Authorization"], "Bearer " + secret)
        self.assertEqual(json.loads(calls[0]["body"]), {"name": "widget"})
        self.assertIn("HTTP 201", message)
        self.assertIn('"created": true', message)
        self.assertNotIn(secret, message)

    def test_denied_api_write_stays_denied_with_different_timeout(self):
        def handler(method, path, headers, body):
            return 200, {"ok": True}, {"Content-Type": "application/json"}

        with local_api(handler) as (base, calls):
            blocked = api_tools.api_request(base + "/items", method="POST", json_body={"x": 1})
            self.assertTrue(blocked.startswith("PENDING_APPROVAL"))
            aid = approvals.pending()[-1]["id"]
            self.assertTrue(approvals.resolve(aid, False)[0])
            again = api_tools.api_request(base + "/items", method="POST",
                                          json_body={"x": 1}, timeout=30)
            self.assertTrue(again.startswith("DENIED"))
            self.assertEqual(calls, [])

    def test_http_error_body_is_redacted_and_classified(self):
        secret = "error-secret-555"

        def handler(method, path, headers, body):
            return 400, {"error": "bad request", "echo": headers.get("X-Token", "")}, {
                "Content-Type": "application/json",
            }

        with patch.dict(os.environ, {"L4G_ERROR_TOKEN": secret}):
            with local_api(handler) as (base, _calls):
                output = api_tools.api_request(
                    base + "/bad", headers={"X-Token": "${ENV:L4G_ERROR_TOKEN}"},
                )
        self.assertTrue(output.startswith("ERROR: HTTP 400"))
        self.assertIn("[redacted]", output)
        self.assertNotIn(secret, output)
        self.assertEqual(ToolRegistry._classify(output), ToolKind.ERROR)

    def test_validation_rejects_unsafe_inputs(self):
        self.assertIn("http:// and https://", api_tools.api_request("ftp://example.com/x"))
        self.assertIn("credentials", api_tools.api_request("https://user:pass@example.com/x"))
        self.assertIn("unsupported HTTP method", api_tools.api_request("https://example.com", method="TRACE"))
        self.assertIn("single line", api_tools.api_request(
            "https://example.com", headers={"X-Test": "one\ntwo"}))
        self.assertIn("not valid JSON", api_tools.api_request(
            "https://example.com", json_body="{broken"))

    def test_same_origin_redirect_follows_and_cross_origin_is_blocked(self):
        def first_handler(method, path, headers, body):
            if path == "/same":
                return 302, "", {"Location": "/target"}
            return 200, {"ok": True, "path": path}, {"Content-Type": "application/json"}

        def second_handler(method, path, headers, body):
            return 200, {"ok": True}, {"Content-Type": "application/json"}

        with local_api(first_handler) as (base1, _calls1), \
                local_api(second_handler) as (base2, calls2):
            good = api_tools.api_request(base1 + "/same")
            self.assertTrue(good.startswith("HTTP 200"))
            self.assertIn('"ok": true', good)

            def redirect_cross(method, path, headers, body):
                return 302, "", {"Location": base2 + "/secret"}

            with local_api(redirect_cross) as (base3, _calls3):
                blocked = api_tools.api_request(base3 + "/cross")
            self.assertTrue(blocked.startswith("ERROR: HTTP 302"))
            self.assertIn("different origin was blocked", blocked)
            self.assertEqual(calls2, [])

    def test_browser_profile_allows_only_same_origin_read_api_calls(self):
        from harness.adapters import build_registry
        from harness.permissions import restricted_registry, scope_for
        base = build_registry()
        restricted = restricted_registry(base, "browser",
                                         scope_for("browser", origins=["https://example.com"]))
        self.assertIn("api_request", restricted.names())
        self.assertIsNone(restricted.policy("api_request", {
            "url": "https://example.com/v1/items", "method": "GET"}))
        self.assertIn("Only GET/HEAD", restricted.policy("api_request", {
            "url": "https://example.com/v1/items", "method": "POST"}))
        self.assertIn("outside the permitted origins", restricted.policy("api_request", {
            "url": "https://other.test/v1/items", "method": "GET"}))
        self.assertIn("Environment credential expansion", restricted.policy("api_request", {
            "url": "https://example.com/v1/items",
            "headers": {"Authorization": "Bearer ${ENV:SECRET_TOKEN}"}}))
        self.assertIsNone(restricted.policy("api_request", {
            "url": "https://example.com/v1/items",
            "headers": {"Accept": "application/json"}}))
        read_only = restricted_registry(base, "read", scope_for("read"))
        self.assertNotIn("api_request", read_only.names())

    def test_prompt_documents_surface_selection_and_env_headers(self):
        import config
        prompt = config.SYSTEM_PROMPT
        self.assertIn("Surface selection", prompt)
        self.assertIn("${ENV:NAME}", prompt)
        self.assertIn("api_request", prompt)
        self.assertIn("powershell_run_script", prompt)
        self.assertIn("get_display_info", prompt)


if __name__ == "__main__":
    unittest.main()
