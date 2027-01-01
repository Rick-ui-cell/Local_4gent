"""HTTP 429 handling: Retry-After parsing, jitter, cooldown and bounded retries."""
import email.message
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import threading
import time
import unittest
import urllib.error
from unittest.mock import patch

from harness import Cancellation, Cancelled, LLMResponse, Message, OpenAIClient
from harness.llm import (
    LLMError,
    LLMRateLimitError,
    _http_error,
    _parse_retry_after_value,
    _retry_after_from_headers,
    _retry_delay,
)
from harness.loop import _llm_error_text


class RetryHeaderParsingTests(unittest.TestCase):
    def test_parses_seconds_durations_and_http_dates(self):
        self.assertEqual(_parse_retry_after_value("3"), 3.0)
        self.assertEqual(_parse_retry_after_value("1m30s", now=0), 90.0)
        self.assertEqual(_parse_retry_after_value("500ms", now=0), 0.5)
        moment = formatdate(1_700_000_100, usegmt=True)
        self.assertAlmostEqual(_parse_retry_after_value(moment, now=1_700_000_000), 100.0)
        self.assertIsNone(_parse_retry_after_value("not-a-delay"))

    def test_prefers_retry_after_and_falls_back_to_reset_headers(self):
        headers = {"Retry-After": "7", "X-RateLimit-Reset-Requests": "1m0s"}
        self.assertEqual(_retry_after_from_headers(headers), 7.0)
        reset_only = {
            "X-RateLimit-Reset-Requests": "1m0s",
            "X-RateLimit-Reset-Tokens": "2s",
        }
        self.assertEqual(_retry_after_from_headers(reset_only), 60.0)
        epoch = {"X-RateLimit-Reset": "1000000045"}
        self.assertEqual(_retry_after_from_headers(epoch, now=1_000_000_000), 45.0)
        self.assertIsNone(_retry_after_from_headers({}))

    def test_http_429_error_carries_status_and_retry_after(self):
        headers = email.message.Message()
        headers["Retry-After"] = "4"
        error = _http_error("LLM server", 429, "rate limit exceeded", headers)
        self.assertIsInstance(error, LLMRateLimitError)
        self.assertEqual((error.status_code, error.retry_after), (429, 4.0))
        self.assertTrue(error.retryable)
        server = _http_error("LLM server", 503, "overloaded", {})
        self.assertNotIsInstance(server, LLMRateLimitError)
        self.assertTrue(server.retryable)
        self.assertEqual(server.status_code, 503)

    def test_retry_delay_uses_header_then_jittered_exponential_backoff(self):
        class Dummy:
            backoff = 2.0

        client = Dummy()
        self.assertEqual(_retry_delay(client, 0, LLMError("x"), rng=lambda: 0.0), 2.0)
        self.assertAlmostEqual(_retry_delay(client, 0, LLMError("x"), rng=lambda: 0.5), 2.2)
        self.assertAlmostEqual(_retry_delay(client, 2, LLMError("x"), rng=lambda: 0.5), 8.8)
        header = LLMRateLimitError("429", retryable=True, status_code=429, retry_after=5.0)
        self.assertAlmostEqual(_retry_delay(client, 0, header, rng=lambda: 0.5), 5.5)
        huge = LLMRateLimitError("429", retryable=True, status_code=429, retry_after=999.0)
        self.assertEqual(_retry_delay(client, 0, huge, rng=lambda: 0.0), 120.0)


class RateLimitRetryTests(unittest.TestCase):
    def test_http_429_response_exposes_retry_after(self):
        headers = email.message.Message()
        headers["Retry-After"] = "4"
        http_error = urllib.error.HTTPError(
            "https://example.test/v2/chat/completions", 429, "Too Many Requests",
            headers, io.BytesIO(b'{"error":{"message":"rate limit exceeded"}}'),
        )
        client = OpenAIClient(base_url="https://example.test/v2", model="m", max_retries=0)
        with patch("harness.llm._open_http", side_effect=http_error):
            with self.assertRaises(LLMRateLimitError) as caught:
                client.chat([Message.user("hi")], [])
        self.assertEqual(caught.exception.status_code, 429)
        self.assertEqual(caught.exception.retry_after, 4.0)
        self.assertIn("rate limit exceeded", str(caught.exception))

    def test_retry_honors_retry_after_and_paces_next_request(self):
        client = OpenAIClient(max_retries=2, backoff=2.0)
        outcomes = [
            LLMRateLimitError("LLM server HTTP 429: slow down", retryable=True,
                              status_code=429, retry_after=0.05),
            LLMResponse(content="ok"),
        ]
        events = []

        def fake_once(*args, **kwargs):
            item = outcomes.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        started = time.monotonic()
        with patch.object(client, "_chat_once", side_effect=fake_once), \
             patch("harness.llm.random.random", return_value=0.5):
            response = client.chat(
                [Message.user("hi")], [],
                on_event=lambda event, data: events.append((event, data)),
            )
        elapsed = time.monotonic() - started
        self.assertEqual(response.content, "ok")
        self.assertGreaterEqual(elapsed, 0.05)
        retry = next(data for event, data in events if event == "llm_retry")
        self.assertEqual((retry["attempt"], retry["max_retries"]), (1, 2))
        self.assertEqual((retry["status"], retry["retry_after"]), (429, 0.05))
        self.assertEqual(retry["delay"], 0.06)
        remaining = client._cooldown_until - time.monotonic()
        self.assertGreater(remaining, 0.0)
        self.assertLessEqual(remaining, 0.3)

    def test_existing_cooldown_waits_before_request(self):
        client = OpenAIClient(max_retries=0)
        client._cooldown_until = time.monotonic() + 0.08
        events = []
        started = time.monotonic()
        with patch.object(client, "_chat_once", return_value=LLMResponse(content="ok")):
            response = client.chat(
                [Message.user("hi")], [],
                on_event=lambda event, data: events.append((event, data)),
            )
        self.assertEqual(response.content, "ok")
        self.assertGreaterEqual(time.monotonic() - started, 0.07)
        cooldown = next(data for event, data in events if event == "llm_cooldown")
        self.assertEqual(cooldown["reason"], "rate_limit")
        self.assertGreater(cooldown["delay"], 0.0)

    def test_exhausted_rate_limit_retries_raise_clear_error(self):
        client = OpenAIClient(max_retries=2)
        calls = []
        events = []

        def always_limited(*args, **kwargs):
            calls.append(1)
            raise LLMRateLimitError(
                "LLM server HTTP 429: rate limit exceeded", retryable=True,
                status_code=429, retry_after=0.01,
            )

        with patch.object(client, "_chat_once", side_effect=always_limited):
            with self.assertRaises(LLMRateLimitError) as caught:
                client.chat(
                    [Message.user("hi")], [],
                    on_event=lambda event, data: events.append((event, data)),
                )
        self.assertEqual(len(calls), 3)
        self.assertIn("persisted after 3 attempts", str(caught.exception))
        self.assertEqual(caught.exception.status_code, 429)
        retries = [data for event, data in events if event == "llm_retry"]
        self.assertEqual([item["attempt"] for item in retries], [1, 2])
        text = _llm_error_text(caught.exception)
        self.assertIn("rate-limited", text)
        self.assertIn("continue", text)
        self.assertIn("/model", text)

    def test_local_http_429_retry_after_then_success_end_to_end(self):
        seen = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                self.rfile.read(length)
                seen.append(1)
                if len(seen) == 1:
                    body = b'{"error":{"message":"rate limit exceeded"}}'
                    self.send_response(429)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Retry-After", "0.05")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                body = b"".join([
                    b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n',
                    b'data: {"choices":[{"delta":{},"finish_reason":"stop"}],'
                    b'"usage":{"prompt_tokens":2,"completion_tokens":1}}\n\n',
                    b"data: [DONE]\n\n",
                ])
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        events = []
        try:
            client = OpenAIClient(
                base_url=f"http://127.0.0.1:{server.server_address[1]}/v1",
                max_retries=1,
            )
            with patch("harness.llm.random.random", return_value=0.0):
                response = client.chat(
                    [Message.user("hi")], [],
                    on_event=lambda event, data: events.append((event, data)),
                )
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(response.content, "ok")
        self.assertEqual(len(seen), 2)
        retry = next(data for event, data in events if event == "llm_retry")
        self.assertEqual(retry["status"], 429)
        self.assertEqual(retry["retry_after"], 0.05)

    def test_cancel_interrupts_rate_limit_wait(self):
        client = OpenAIClient(max_retries=2)
        stop = threading.Event()
        calls = []
        outcome = {}

        def always_limited(*args, **kwargs):
            calls.append(1)
            raise LLMRateLimitError(
                "LLM server HTTP 429: slow down", retryable=True,
                status_code=429, retry_after=5.0,
            )

        def run():
            try:
                client.chat([Message.user("hi")], [], cancel=Cancellation(stop))
                outcome["result"] = "returned"
            except Cancelled:
                outcome["result"] = "cancelled"
            except BaseException as exc:  # pragma: no cover - diagnostic
                outcome["result"] = type(exc).__name__
            outcome["at"] = time.monotonic()

        worker = threading.Thread(target=run, daemon=True)
        with patch.object(client, "_chat_once", side_effect=always_limited), \
             patch("harness.llm.random.random", return_value=0.0):
            worker.start()
            time.sleep(0.2)
            started = time.monotonic()
            stop.set()
            worker.join(2.0)
        self.assertFalse(worker.is_alive())
        self.assertEqual(outcome.get("result"), "cancelled")
        self.assertLess(outcome["at"] - started, 1.0)
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
