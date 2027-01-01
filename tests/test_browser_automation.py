"""Multi-browser automation layer tests (no live website required)."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

import approvals

with patch("mcp_client.refresh", return_value={}):
    import tools


class _Context:
    def __init__(self, pages):
        self.pages = pages
        self.new_page = MagicMock(side_effect=self._new_page)

    def _new_page(self):
        page = FakePage(self, url="about:blank")
        self.pages.append(page)
        return page


class FakePage:
    def __init__(self, context, url="https://example.com", title="Example"):
        self.context = context
        self.url = url
        self._title = title
        self._closed = False
        self.brought = 0

    def is_closed(self):
        return self._closed

    def title(self):
        return self._title

    def bring_to_front(self):
        self.brought += 1

    def close(self):
        self._closed = True

    def goto(self, url, **kwargs):
        self.url = url
        self._title = "Loaded " + url
        response = Mock()
        response.status = 200
        return response


class BrowserSelectionTests(unittest.TestCase):
    def tearDown(self):
        tools._reset()

    def test_browser_aliases_and_invalid_name(self):
        self.assertEqual(tools._normalize_browser(""), "")
        self.assertEqual(tools._normalize_browser("Google Chrome"), "chrome")
        self.assertEqual(tools._normalize_browser("MS Edge"), "edge")
        self.assertEqual(tools._normalize_browser("brave browser"), "brave")
        with self.assertRaises(ValueError):
            tools._normalize_browser("opera")

    def test_open_normalizes_url_and_forwards_browser_choice(self):
        page = Mock(url="https://example.com/")
        page.title.return_value = "Example"
        response = Mock(status=200)
        page.goto.return_value = response
        captured = {}

        def run(action, **kwargs):
            captured.update(kwargs)
            return action(page)

        with patch.object(tools, "_run", side_effect=run), \
             patch.object(tools, "_browser_name", "edge"):
            result = tools.browser_open("example.com", browser="edge")
        self.assertEqual(captured["browser"], "edge")
        self.assertEqual(page.goto.call_args.args[0], "https://example.com")
        self.assertIn("Requested URL: https://example.com", result)
        self.assertIn("Automation browser: edge", result)

    def test_invalid_browser_is_reported_as_error(self):
        result = tools.browser_open("https://example.com", browser="opera")
        self.assertTrue(result.startswith("ERROR opening"))
        self.assertIn("Unsupported browser", result)

    def test_launch_uses_per_browser_profile_not_a_mirror(self):
        with tempfile.TemporaryDirectory() as folder:
            context = MagicMock()
            page = MagicMock()
            page.is_closed.return_value = False
            context.pages = [page]
            playwright = MagicMock()
            playwright.chromium.launch_persistent_context.return_value = context
            executables = {"brave": r"C:\Brave\brave.exe", "edge": r"C:\Edge\msedge.exe"}
            with patch.object(tools, "BROWSER_PROFILE_DIR", folder), \
                 patch.object(tools, "_browser_exe", side_effect=lambda n: executables[n]), \
                 patch.dict(os.environ, {"LOCAL_4GENT_BROWSER_BACKEND": "patchright"}), \
                 patch.object(tools, "sync_playwright") as sync:
                sync.return_value.start.return_value = playwright
                tools._launch("brave")
                args, kwargs = playwright.chromium.launch_persistent_context.call_args
                self.assertEqual(kwargs["user_data_dir"], os.path.join(folder, "brave"))
                self.assertEqual(kwargs["executable_path"], r"C:\Brave\brave.exe")
                self.assertTrue(kwargs["accept_downloads"])
                self.assertNotIn("channel", kwargs)
                self.assertNotIn("ignore_default_args", kwargs)
                self.assertNotIn("--remote-debugging-port", " ".join(kwargs["args"]))
                self.assertIn("--disable-backgrounding-occluded-windows", kwargs["args"])
                # The window must use the real maximized viewport, not a fixed
                # 1366x900 box, and keep Chromium's sandbox enabled.
                self.assertTrue(kwargs["no_viewport"])
                self.assertNotIn("viewport", kwargs)
                self.assertTrue(kwargs["chromium_sandbox"])
                self.assertIn("--start-maximized", kwargs["args"])
                # Patchright handles automation flags itself; don't inject the
                # legacy Playwright stealth flag/init script on top of it.
                # --test-type stays on both backends so Chromium hides the
                # unsupported-command-line-flag infobar.
                self.assertNotIn("--disable-blink-features=AutomationControlled",
                                 kwargs["args"])
                self.assertIn("--test-type", kwargs["args"])
                self.assertFalse(any("--window-position" in a for a in kwargs["args"]))
                page.bring_to_front.assert_called_once()
                self.assertEqual(tools._browser_name, "brave")
                self.assertIs(tools._page, page)
                context.add_init_script.assert_not_called()
                context.grant_permissions.assert_called_once_with(["clipboard-read", "clipboard-write"])
                # Switching browser resets the previous controller first and uses
                # a different persistent profile directory for the new browser.
                previous_context = context
                tools._launch("edge")
                previous_context.close.assert_called_once()
                self.assertEqual(tools._browser_name, "edge")
                self.assertEqual(tools._profile_dir("edge"), os.path.join(folder, "edge"))
                self.assertTrue(os.path.isdir(os.path.join(folder, "edge")))
                self.assertEqual(
                    playwright.chromium.launch_persistent_context.call_args.kwargs["user_data_dir"],
                    os.path.join(folder, "edge"),
                )

    def test_playwright_fallback_keeps_legacy_stealth_launch_args(self):
        with tempfile.TemporaryDirectory() as folder:
            context = MagicMock()
            page = MagicMock()
            page.is_closed.return_value = False
            context.pages = [page]
            playwright = MagicMock()
            playwright.chromium.launch_persistent_context.return_value = context
            with patch.object(tools, "BROWSER_PROFILE_DIR", folder), \
                 patch.object(tools, "_browser_exe", return_value=r"C:\Brave\brave.exe"), \
                 patch.dict(os.environ, {"LOCAL_4GENT_BROWSER_BACKEND": "playwright"}), \
                 patch.object(tools, "sync_playwright") as sync:
                sync.return_value.start.return_value = playwright
                tools._launch("brave")
                kwargs = playwright.chromium.launch_persistent_context.call_args.kwargs
            self.assertEqual(kwargs["ignore_default_args"], ["--enable-automation"])
            self.assertIn("--disable-blink-features=AutomationControlled", kwargs["args"])
            self.assertIn("--test-type", kwargs["args"])
            context.add_init_script.assert_called_once()

    def test_browser_backend_selection_and_validation(self):
        env_key = "LOCAL_4GENT_BROWSER_BACKEND"
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(env_key, None)
            self.assertEqual(tools._configured_browser_backend(), "patchright")
        for raw, expected in (("patchright", "patchright"), ("Patch", "patchright"),
                              ("playwright", "playwright"), ("PW", "playwright"),
                              ("", "patchright")):
            with patch.dict(os.environ, {env_key: raw}):
                self.assertEqual(tools._configured_browser_backend(), expected)
        with patch.dict(os.environ, {env_key: "selenium"}):
            with self.assertRaises(ValueError):
                tools._configured_browser_backend()
        with patch.dict(os.environ, {env_key: "playwright"}):
            fn, backend = tools._resolve_sync_playwright()
            self.assertEqual(backend, "playwright")
            self.assertTrue(callable(fn))
        with patch.dict(os.environ, {env_key: "patchright"}):
            fn, backend = tools._resolve_sync_playwright()
            self.assertEqual(backend, "patchright")
            self.assertTrue(callable(fn))

    def test_launch_falls_back_once_when_sandboxed_launch_fails(self):
        with tempfile.TemporaryDirectory() as folder:
            context = MagicMock()
            page = MagicMock()
            page.is_closed.return_value = False
            context.pages = [page]
            playwright = MagicMock()
            playwright.chromium.launch_persistent_context.side_effect = [
                RuntimeError("sandbox unavailable"), context,
            ]
            with patch.object(tools, "BROWSER_PROFILE_DIR", folder), \
                 patch.object(tools, "_browser_exe", return_value=r"C:\Brave\brave.exe"), \
                 patch.dict(os.environ, {"LOCAL_4GENT_BROWSER_BACKEND": "patchright"}), \
                 patch.object(tools, "sync_playwright") as sync:
                sync.return_value.start.return_value = playwright
                tools._launch("brave")
            calls = playwright.chromium.launch_persistent_context.call_args_list
            self.assertEqual(len(calls), 2)
            self.assertTrue(calls[0].kwargs["chromium_sandbox"])
            self.assertNotIn("chromium_sandbox", calls[1].kwargs)
            self.assertIs(tools._page, page)
            self.assertEqual(tools._browser_name, "brave")

    def test_list_chrome_profiles_describes_automation_profiles(self):
        with patch.object(tools, "_browser_exe", side_effect=lambda n: {
                "brave": r"C:\Brave\brave.exe", "chrome": None, "edge": r"C:\Edge\msedge.exe"}[n]):
            text = tools.list_chrome_profiles()
        self.assertIn("brave", text)
        self.assertIn("not installed", text)
        self.assertIn("profile", text)
        self.assertNotIn("mirrored", text.lower())

    def test_prepare_profile_clears_restored_tabs_but_keeps_logins(self):
        with tempfile.TemporaryDirectory() as folder:
            default = os.path.join(folder, "brave", "Default")
            sessions = os.path.join(default, "Sessions")
            os.makedirs(sessions)
            Path(sessions, "Session_1").write_text("tabs", encoding="utf-8")
            Path(sessions, "Tabs_1").write_text("tabs", encoding="utf-8")
            Path(default, "Last Tabs").write_text("tabs", encoding="utf-8")
            Path(default, "Cookies").write_text("login-cookie", encoding="utf-8")
            Path(default, "Preferences").write_text(json.dumps({
                "session": {"restore_on_startup": 1,
                            "startup_urls": ["https://open.spotify.com"]},
                "profile": {"exit_type": "Crashed", "exited_cleanly": False,
                            "name": "Agent"},
                "other": {"keep": True},
            }), encoding="utf-8")
            with patch.object(tools, "BROWSER_PROFILE_DIR", folder):
                tools._prepare_profile("brave")
            self.assertEqual(os.listdir(sessions), [])
            self.assertFalse(os.path.exists(os.path.join(default, "Last Tabs")))
            self.assertEqual(Path(default, "Cookies").read_text(encoding="utf-8"),
                             "login-cookie")
            prefs = json.loads(Path(default, "Preferences").read_text(encoding="utf-8"))
            self.assertEqual(prefs["session"]["restore_on_startup"], 5)
            self.assertEqual(prefs["session"]["startup_urls"], [])
            self.assertEqual(prefs["profile"]["exit_type"], "Normal")
            self.assertTrue(prefs["profile"]["exited_cleanly"])
            self.assertEqual(prefs["profile"]["name"], "Agent")
            self.assertEqual(prefs["other"], {"keep": True})

    def test_launch_refuses_profile_already_open_elsewhere(self):
        with tempfile.TemporaryDirectory() as folder:
            with patch.object(tools, "BROWSER_PROFILE_DIR", folder), \
                 patch.object(tools, "_browser_exe", return_value=r"C:\Brave\brave.exe"), \
                 patch.object(tools, "_profile_browser_pids", return_value=[4242]), \
                 patch.object(tools, "sync_playwright") as sync, \
                 patch.object(tools.time, "sleep"):
                with self.assertRaises(RuntimeError) as ctx:
                    tools._launch("brave")
            self.assertIn("already open in another window", str(ctx.exception))
            self.assertIn("4242", str(ctx.exception))
            sync.assert_not_called()

    def test_run_timeout_resets_worker_instead_of_hanging(self):
        tools._browser_abort.clear()
        try:
            with patch.object(tools, "_ensure_browser_thread"), \
                 patch.object(tools, "_abort_automation_browser_processes") as abort, \
                 patch.object(tools, "_browser_inbox", MagicMock()):
                with self.assertRaises(RuntimeError) as ctx:
                    tools._run(lambda page: "ok", timeout=0.01)
            self.assertIn("timed out after", str(ctx.exception))
            self.assertIn("reset", str(ctx.exception))
            abort.assert_called_once()
            self.assertTrue(tools._browser_abort.is_set())
        finally:
            tools._browser_abort.clear()


class BrowserPrimitiveTests(unittest.TestCase):
    def test_tabs_list_new_switch_close(self):
        page0 = FakePage(None, url="https://first.test", title="First")
        context = _Context([page0])
        page0.context = context
        with patch.object(tools, "_run", side_effect=lambda action, **_: action(page0)):
            listing = tools.browser_tabs("list")
            self.assertIn("* [0] First", listing)
            opened = tools.browser_tabs("new", url="https://second.test")
            self.assertIn("Opened new tab [1]", opened)
            page1 = context.pages[1]
            self.assertIs(tools._page, page1)
            self.assertEqual(page1.url, "https://second.test")
            switched = tools.browser_tabs("switch", index=0)
            self.assertIn("Switched to tab [0]", switched)
            self.assertIs(tools._page, page0)
            self.assertEqual(page0.brought, 1)
            self.assertIn("[1] Loaded https://second.test", tools.browser_tabs("list"))
            closed = tools.browser_tabs("close", index=1)
            self.assertIn("Closed tab [1]", closed)
            self.assertTrue(page1.is_closed())
            self.assertIs(tools._page, page0)
            bad = tools.browser_tabs("switch", index=9)
            self.assertTrue(bad.startswith("ERROR:"))

    def test_wait_supports_delay_selector_and_text(self):
        page = Mock(url="https://example.com")
        page.title.return_value = "Example"
        locator = MagicMock()
        page.locator.return_value.first = locator
        with patch.object(tools, "_run", side_effect=lambda action, **_: action(page)):
            result = tools.browser_wait(seconds=0.1)
            self.assertIn("Waited 0.1s", result)
            page.wait_for_timeout.assert_called_once_with(100)
            text = tools.browser_wait(selector="#go", state="visible", timeout=2)
            self.assertIn("Wait met", text)
            locator.wait_for.assert_called_once_with(state="visible", timeout=2000)
            invalid = tools.browser_wait(state="exploded")
            self.assertTrue(invalid.startswith("ERROR:"))
            page.get_by_text.return_value.first.wait_for.reset_mock()
            by_text = tools.browser_wait(text="Ready", timeout=1)
            self.assertIn("text appeared", by_text)
            page.get_by_text.return_value.first.wait_for.assert_called_once_with(
                state="visible", timeout=1000
            )

    def test_upload_parks_for_approval_then_sets_input_files(self):
        approvals.reset()
        self.addCleanup(approvals.reset)
        directory = tempfile.mkdtemp()
        path = Path(directory) / "report.txt"
        path.write_text("hello", encoding="utf-8")
        page = Mock(url="https://site.test/upload")
        page.title.return_value = "Upload"
        page.locator.return_value.first = MagicMock()
        calls = []

        def fake_run(action, **kwargs):
            calls.append(kwargs)
            return action(page)

        result = tools.browser_upload("#file", str(path))
        self.assertTrue(result.startswith("PENDING_APPROVAL"))
        self.assertEqual(calls, [])  # blocked before the browser is touched
        pending = approvals.pending()[-1]
        self.assertEqual(pending["tool"], "browser_upload")
        self.assertEqual(pending["kind"], "external")
        with patch.object(tools, "_run", side_effect=fake_run):
            ok, message = approvals.resolve(pending["id"], True)
        self.assertTrue(ok)
        self.assertIn("Selected file for upload", message)
        page.locator.assert_called_with("#file")
        page.locator.return_value.first.set_input_files.assert_called_once_with(
            os.path.abspath(str(path)), timeout=8000
        )
        self.assertEqual(len(calls), 1)

    def test_upload_missing_file_errors_before_approval(self):
        approvals.reset()
        self.addCleanup(approvals.reset)
        result = tools.browser_upload("#file", r"C:\definitely-missing\no-such-file.txt")
        self.assertTrue(result.startswith("ERROR: upload file not found"))
        self.assertEqual(approvals.pending(), [])

    def test_download_saves_to_real_path_and_handles_name_collision(self):
        with tempfile.TemporaryDirectory() as folder:
            download = MagicMock()
            download.suggested_filename = "result.txt"
            info = MagicMock()
            info.__enter__.return_value.value = download
            page = Mock(url="https://ai.test/chat")
            page.title.return_value = "AI"
            page.expect_download.return_value = info
            locator = MagicMock()
            with patch.object(tools, "_run", side_effect=lambda action, **_: action(page)), \
                 patch.object(tools, "_browser_target", return_value=locator), \
                 patch.object(tools, "_control_label", return_value="Download"), \
                 patch.object(tools, "AGENT_DOWNLOAD_DIR", folder), \
                 patch.object(approvals, "check_click", return_value=None):
                result = tools.browser_download("#dl", timeout_seconds=5)
                self.assertIn("Saved to:", result)
                download.save_as.assert_called_once()
                saved = download.save_as.call_args.args[0]
                self.assertEqual(os.path.dirname(saved), folder)
                self.assertEqual(os.path.basename(saved), "result.txt")
                Path(saved).write_text("one", encoding="utf-8")
                result2 = tools.browser_download("#dl", timeout_seconds=5)
                saved2 = download.save_as.call_args.args[0]
                self.assertEqual(os.path.basename(saved2), "result-1.txt")
                self.assertIn("result-1.txt", result2)

    def test_download_payment_like_control_is_blocked_before_click(self):
        page = Mock(url="https://shop.test")
        page.title.return_value = "Shop"
        locator = MagicMock()
        with patch.object(tools, "_run", side_effect=lambda action, **_: action(page)), \
             patch.object(tools, "_browser_target", return_value=locator), \
             patch.object(tools, "_control_label", return_value="Buy now"), \
             patch.object(approvals, "check_click", return_value="ERROR: Payment-like control requires explicit confirmation."):
            result = tools.browser_download("#buy")
        self.assertIn("Payment-like control", result)
        page.expect_download.assert_not_called()

    def test_clipboard_read_write_and_empty(self):
        page = Mock()
        page.evaluate.return_value = "AI answer text"
        with patch.object(tools, "_run", side_effect=lambda action, **_: action(page)):
            read = tools.browser_clipboard("read", max_chars=500)
            self.assertIn("Clipboard (14 chars):", read)
            self.assertIn("AI answer text", read)
            written = tools.browser_clipboard("write", text="hello")
            self.assertIn("Copied 5 characters", written)
            page.evaluate.return_value = ""
            self.assertEqual(tools.browser_clipboard("read"), "Clipboard is empty.")
            self.assertTrue(tools.browser_clipboard("bogus").startswith("ERROR:"))
            page.evaluate.return_value = "z" * 900
            clipped = tools.browser_clipboard("read", max_chars=300)
            self.assertIn("truncated at 300 chars", clipped)

    def test_click_falls_back_to_dom_click_when_pointer_is_intercepted(self):
        page = Mock(url="https://open.spotify.com/search/x")
        page.title.return_value = "Spotify"
        locator = MagicMock()
        locator.click.side_effect = TimeoutError("image intercepts pointer events")
        with patch.object(tools, "_run", side_effect=lambda action, **_: action(page)), \
             patch.object(tools, "_browser_target", return_value=locator), \
             patch.object(tools, "_control_label", return_value="Play Paparazzi (Dubstep) by Alximo"), \
             patch.object(approvals, "check_click", return_value=None):
            result = tools.browser_click("#play")
        self.assertIn("Clicked (DOM click): #play", result)
        locator.click.assert_called_once_with(timeout=4000)
        # The first evaluate call is the Monaco-editor probe; the fallback
        # itself must still invoke the element's own click handler.
        locator.evaluate.assert_any_call("el => el.click()")

    def test_click_reports_error_when_both_click_paths_fail(self):
        page = Mock(url="https://example.com")
        locator = MagicMock()
        locator.click.side_effect = TimeoutError("pointer intercepted")
        locator.evaluate.side_effect = RuntimeError("not attached")
        with patch.object(tools, "_run", side_effect=lambda action, **_: action(page)), \
             patch.object(tools, "_browser_target", return_value=locator), \
             patch.object(tools, "_control_label", return_value="Go"), \
             patch.object(approvals, "check_click", return_value=None):
            result = tools.browser_click("#go")
        self.assertTrue(result.startswith("ERROR clicking '#go'"))
        self.assertIn("pointer intercepted", result)

    def test_click_focuses_monaco_code_editor_instead_of_pointer_click(self):
        page = Mock(url="https://colab.research.google.com/drive/x")
        page.title.return_value = "Colab"
        locator = MagicMock()

        def evaluate(script, *args):
            if script == tools._MONACO_FIND_JS:
                return True
            if script == tools._MONACO_FOCUS_JS:
                return True
            return None

        locator.evaluate.side_effect = evaluate
        with patch.object(tools, "_run", side_effect=lambda action, **_: action(page)), \
             patch.object(tools, "_browser_target", return_value=locator), \
             patch.object(tools, "_control_label", return_value="Editor content"), \
             patch.object(approvals, "check_click", return_value=None):
            result = tools.browser_click("#editor")
        self.assertIn("Focused (code editor): #editor", result)
        locator.click.assert_not_called()
        locator.evaluate.assert_any_call(tools._MONACO_FOCUS_JS)

    def test_type_into_monaco_code_editor_uses_keyboard_and_verifies_text(self):
        page = Mock()
        target = MagicMock()
        vis = MagicMock()
        vis.count.return_value = 1
        vis.first = target
        page.locator.return_value = vis

        def evaluate(script, *args):
            if script == tools._MONACO_FIND_JS:
                return True
            if script == tools._MONACO_FOCUS_JS:
                return True
            if script == tools._MONACO_STATE_JS:
                return {"focused": True, "text": "print(1)"}
            return None

        target.evaluate.side_effect = evaluate
        with patch.object(tools, "_run", side_effect=lambda action, **_: action(page)):
            result = tools.browser_type("#editor", "print(1)")
        self.assertIn("Typed into #editor (code editor).", result)
        target.fill.assert_not_called()
        page.keyboard.press.assert_any_call("Control+A")
        page.keyboard.insert_text.assert_called_once_with("print(1)")

    def test_click_still_blocks_payment_like_controls(self):
        page = Mock(url="https://shop.test")
        locator = MagicMock()
        with patch.object(tools, "_run", side_effect=lambda action, **_: action(page)), \
             patch.object(tools, "_browser_target", return_value=locator), \
             patch.object(tools, "_control_label", return_value="Buy now"), \
             patch.object(approvals, "check_click", return_value="PENDING_APPROVAL: confirm?"):
            result = tools.browser_click("#buy")
        self.assertEqual(result, "PENDING_APPROVAL: confirm?")
        locator.click.assert_not_called()
        locator.evaluate.assert_not_called()

    def test_press_enter_supports_other_keys(self):
        page = Mock(url="https://example.com")
        page.title.return_value = "Example"
        with patch.object(tools, "_run", side_effect=lambda action, **_: action(page)):
            result = tools.browser_press_enter(key="Escape")
        self.assertIn("Pressed Escape", result)
        page.keyboard.press.assert_called_once_with("Escape")
        with patch.object(tools, "_run", side_effect=lambda action, **_: action(page)):
            tools.browser_press_enter("#box", key="Tab")
        page.locator.assert_called_with("#box")
        page.locator.return_value.press.assert_called_once_with("Tab")


class BrowserCompositeTests(unittest.TestCase):
    def test_click_text_single_match_clicks_and_returns_page_evidence(self):
        page = Mock(url="https://www.kaggle.com/code/x/edit")
        page.title.return_value = "Kaggle"
        locator = MagicMock()
        page.locator.return_value = locator

        def evaluate(script, *args):
            if script == tools._CLICK_TEXT_SCAN_JS:
                return {
                    "total": 1, "visible": 4,
                    "matches": [{"tag": "li", "type": "", "role": "option",
                                 "label": "GPU T4 x2", "href": ""}],
                    "chosen": {"tag": "li", "type": "", "role": "option",
                               "label": "GPU T4 x2", "href": "", "agent_id": "ct-1",
                               "exact": True, "index": 0},
                }
            if script == tools._PAGE_TEXT_JS:
                return "Session options\nGPU T4 x2\nSave"
            return None

        page.evaluate.side_effect = evaluate
        with patch.object(tools, "_run", side_effect=lambda action, **_: action(page)), \
             patch.object(tools, "_control_label", return_value="GPU T4 x2"), \
             patch.object(approvals, "check_click", return_value=None) as check:
            result = tools.browser_click_text("GPU T4 x2")
        self.assertIn('Clicked (click): "GPU T4 x2"', result)
        self.assertNotIn("match 1 of", result)
        self.assertIn("Page text (excerpt): Session options GPU T4 x2 Save", result)
        self.assertEqual(page.evaluate.call_args_list[0].args[1],
                         {"query": "GPU T4 x2", "index": None})
        page.locator.assert_called_once_with('[data-agent-id="ct-1"]')
        locator.click.assert_called_once_with(timeout=4000)
        check.assert_called_once()

    def test_click_text_ambiguous_lists_candidates_then_index_clicks(self):
        page = Mock(url="https://open.spotify.com/search")
        page.title.return_value = "Spotify"
        locator = MagicMock()
        page.locator.return_value = locator
        candidates = [
            {"tag": "button", "type": "", "role": "", "label": "Play", "href": ""},
            {"tag": "button", "type": "", "role": "", "label": "Play Paparazzi (Dubstep)", "href": ""},
        ]
        scans = [
            {"total": 2, "visible": 2, "matches": candidates},
            {"total": 2, "visible": 2, "matches": candidates,
             "chosen": {**candidates[1], "agent_id": "ct-2", "exact": False, "index": 1}},
        ]

        def evaluate(script, *args):
            if script == tools._CLICK_TEXT_SCAN_JS:
                return scans.pop(0)
            if script == tools._PAGE_TEXT_JS:
                return "Now playing"
            return None

        page.evaluate.side_effect = evaluate
        with patch.object(tools, "_run", side_effect=lambda action, **_: action(page)), \
             patch.object(tools, "_control_label", return_value="Play Paparazzi (Dubstep)"), \
             patch.object(approvals, "check_click", return_value=None):
            first = tools.browser_click_text("Play")
            self.assertTrue(first.startswith('ERROR: multiple controls match "Play" (2)'))
            self.assertIn("nothing was clicked", first)
            self.assertIn('[0] button "Play"', first)
            self.assertIn('[1] button "Play Paparazzi (Dubstep)"', first)
            self.assertIn("index=N", first)
            locator.click.assert_not_called()
            second = tools.browser_click_text("Play", index=1)
        self.assertIn('Clicked (click): "Play Paparazzi (Dubstep)" (match 2 of 2)', second)
        self.assertEqual(page.evaluate.call_args_list[1].args[1],
                         {"query": "Play", "index": 1})
        locator.click.assert_called_once_with(timeout=4000)

    def test_click_text_out_of_range_and_no_match_are_errors(self):
        page = Mock(url="https://example.com")
        page.title.return_value = "Example"
        locator = MagicMock()
        page.locator.return_value = locator

        def evaluate(script, *args):
            if script == tools._CLICK_TEXT_SCAN_JS:
                return {"total": 2, "visible": 2, "error": "index out of range",
                        "matches": [{"tag": "button", "type": "", "role": "", "label": "A", "href": ""},
                                    {"tag": "button", "type": "", "role": "", "label": "B", "href": ""}]}
            return ""

        page.evaluate.side_effect = evaluate
        with patch.object(tools, "_run", side_effect=lambda action, **_: action(page)):
            result = tools.browser_click_text("A", index=5)
        self.assertTrue(result.startswith("ERROR: index 5 is out of range"))
        self.assertIn("Choose an index from 0 to 1", result)
        self.assertIn('[1] button "B"', result)
        locator.click.assert_not_called()

        page.evaluate.side_effect = lambda script, *args: {
            "total": 0, "visible": 0, "matches": []}
        with patch.object(tools, "_run", side_effect=lambda action, **_: action(page)):
            empty = tools.browser_click_text("Nonexistent")
        self.assertTrue(empty.startswith('ERROR: no visible control matched "Nonexistent"'))
        self.assertIn("browser_wait_for", empty)
        self.assertEqual(page.evaluate.call_count, 8)  # 1 out-of-range scan + 7 bounded empty polls
        self.assertTrue(tools.browser_click_text("  ").startswith("ERROR:"))
        self.assertTrue(tools.browser_click_text("A", index=-1).startswith("ERROR:"))

    def test_click_text_blocks_payment_like_controls_before_click(self):
        page = Mock(url="https://shop.test")
        locator = MagicMock()
        page.locator.return_value = locator
        page.evaluate.return_value = {
            "total": 1, "visible": 1,
            "chosen": {"tag": "button", "type": "", "role": "", "label": "Buy now",
                       "href": "", "agent_id": "ct-buy", "exact": True, "index": 0},
        }
        with patch.object(tools, "_run", side_effect=lambda action, **_: action(page)), \
             patch.object(tools, "_control_label", return_value="Buy now"), \
             patch.object(approvals, "check_click",
                          return_value="PENDING_APPROVAL: confirm?"):
            result = tools.browser_click_text("Buy now")
        self.assertEqual(result, "PENDING_APPROVAL: confirm?")
        locator.click.assert_not_called()
        locator.evaluate.assert_not_called()

    def test_fill_single_line_submits_and_multiline_skips_enter(self):
        page = Mock(url="https://example.com/search")
        page.title.return_value = "Search"
        locator = MagicMock()
        page.locator.return_value = locator

        def scan(chosen):
            page.evaluate.side_effect = lambda script, *args: (
                chosen if script == tools._FILL_SCAN_JS else "Results page"
            )

        scan({"total": 1, "visible": 1,
              "chosen": {"tag": "input", "type": "search", "role": "", "label": "Search",
                         "kind": "input type=search", "agent_id": "bf-1",
                         "multiline": False, "index": 0}})
        with patch.object(tools, "_run", side_effect=lambda action, **_: action(page)):
            result = tools.browser_fill("Search", "lofi beats")
        self.assertIn('Filled "Search" and pressed Enter.', result)
        self.assertIn("Page text (excerpt): Results page", result)
        locator.wait_for.assert_called_once_with(state="visible", timeout=5000)
        locator.fill.assert_called_once_with("lofi beats", timeout=5000)
        page.keyboard.press.assert_called_once_with("Enter")

        page.keyboard.press.reset_mock()
        locator.reset_mock()
        page.evaluate.side_effect = lambda script, *args: (
            {"total": 1, "visible": 1,
             "chosen": {"tag": "textarea", "type": "", "role": "", "label": "Message",
                        "kind": "textarea", "agent_id": "bf-2",
                        "multiline": True, "index": 0}}
            if script == tools._FILL_SCAN_JS else "Draft saved"
        )
        with patch.object(tools, "_run", side_effect=lambda action, **_: action(page)):
            multi = tools.browser_fill("Message", "hello")
        self.assertIn("Enter not pressed for a multi-line field", multi)
        page.keyboard.press.assert_not_called()
        locator.fill.assert_called_once_with("hello", timeout=5000)

        page.keyboard.press.reset_mock()
        page.evaluate.side_effect = lambda script, *args: (
            {"total": 1, "visible": 1,
             "chosen": {"tag": "input", "type": "text", "role": "", "label": "Name",
                        "kind": "input type=text", "agent_id": "bf-3",
                        "multiline": False, "index": 0}}
            if script == tools._FILL_SCAN_JS else "Saved"
        )
        with patch.object(tools, "_run", side_effect=lambda action, **_: action(page)):
            no_submit = tools.browser_fill("Name", "Alex", submit=False)
        self.assertIn('Filled "Name".', no_submit)
        page.keyboard.press.assert_not_called()

    def test_fill_ambiguous_and_missing_return_error_without_filling(self):
        page = Mock(url="https://example.com")
        page.title.return_value = "Example"
        locator = MagicMock()
        page.locator.return_value = locator

        def evaluate(script, *args):
            if script == tools._FILL_SCAN_JS:
                return {"total": 2, "visible": 2,
                        "matches": [{"tag": "input", "type": "text", "role": "", "label": "Search",
                                     "kind": "input type=text"},
                                    {"tag": "input", "type": "search", "role": "", "label": "Search",
                                     "kind": "input type=search"}]}
            return ""

        page.evaluate.side_effect = evaluate
        with patch.object(tools, "_run", side_effect=lambda action, **_: action(page)):
            result = tools.browser_fill("Search", "x")
        self.assertTrue(result.startswith('ERROR: multiple inputs match "Search" (2)'))
        self.assertIn("[0] input type=text", result)
        self.assertIn("[1] input type=search", result)
        locator.fill.assert_not_called()
        page.keyboard.press.assert_not_called()

        page.evaluate.side_effect = lambda script, *args: {"total": 0, "visible": 0, "matches": []}
        with patch.object(tools, "_run", side_effect=lambda action, **_: action(page)):
            empty = tools.browser_fill("Search", "x")
        self.assertTrue(empty.startswith('ERROR: no visible input matched "Search"'))
        self.assertIn("browser_type", empty)
        self.assertTrue(tools.browser_fill("", "x").startswith("ERROR:"))

    def test_wait_for_text_returns_met_with_match_context(self):
        page = Mock(url="https://www.kaggle.com/code/x/edit")
        page.title.return_value = "Kaggle"
        page.evaluate.return_value = "Session options\nDraft Session (0m)\nGPU T4 x2"
        with patch.object(tools, "_run", side_effect=lambda action, **_: action(page)), \
             patch.object(tools.time, "monotonic", side_effect=[0.0, 1.5]):
            result = tools.browser_wait_for(text="Draft Session", timeout=5)
        self.assertIn('Wait met after 1.5s: text "Draft Session" appeared', result)
        self.assertIn("Page text (match context):", result)
        self.assertIn("Draft Session (0m)", result)
        self.assertEqual(page.evaluate.call_args.args[0], tools._PAGE_TEXT_JS)

    def test_wait_for_url_and_not_met(self):
        page = Mock(url="https://example.com/search?q=x")
        page.title.return_value = "Results"
        page.evaluate.return_value = "Search results"
        with patch.object(tools, "_run", side_effect=lambda action, **_: action(page)), \
             patch.object(tools.time, "monotonic", side_effect=[0.0, 0.5]):
            by_url = tools.browser_wait_for(url="/search", timeout=5)
        self.assertIn("Wait met after 0.5s: url contains /search", by_url)
        self.assertIn("Page text (excerpt): Search results", by_url)

        page.evaluate.return_value = "Still loading"
        with patch.object(tools, "_run", side_effect=lambda action, **_: action(page)), \
             patch.object(tools.time, "monotonic", side_effect=[0.0, 0.2, 1.2, 1.26]):
            missed = tools.browser_wait_for(text="Done", timeout=1)
        self.assertTrue(missed.startswith("Wait NOT met after 1.3s"))
        self.assertIn('text "Done"', missed)
        self.assertIn("Page text (excerpt): Still loading", missed)
        page.wait_for_timeout.assert_called_once_with(400)

    def test_wait_for_requires_condition_and_bounds_timeout(self):
        self.assertTrue(tools.browser_wait_for().startswith("ERROR:"))
        self.assertTrue(tools.browser_wait_for(text="x", timeout="soon").startswith("ERROR:"))
        page = Mock(url="https://example.com")
        page.title.return_value = "Example"
        locator = MagicMock()
        locator.first.is_visible.return_value = True
        page.locator.return_value = locator
        page.evaluate.return_value = ""
        with patch.object(tools, "_run", side_effect=lambda action, **_: action(page)), \
             patch.object(tools.time, "monotonic", side_effect=[0.0, 0.3]):
            result = tools.browser_wait_for(selector="#ready", timeout=999)
        self.assertIn("Wait met after 0.3s: selector visible: #ready", result)
        page.locator.assert_called_with("#ready")

    def test_composite_tool_schemas_are_concise_and_in_core_browser_category(self):
        names = ("browser_click_text", "browser_fill", "browser_wait_for")
        total = 0
        for name in names:
            self.assertIn(name, tools.TOOL_CATEGORIES["browser"])
            self.assertIn(name, tools.FUNCTIONS)
            schema = next(s for s in tools.TOOL_SCHEMAS if s["function"]["name"] == name)
            self.assertLessEqual(len(schema["function"]["description"]), 190)
            self.assertLessEqual(len(json.dumps(schema)), 560)
            total += len(json.dumps(schema))
        self.assertLess(total, 1400)
        # The registry must let browser_wait_for use its full 120s cap + polling overhead.
        from harness import adapters
        self.assertEqual(adapters.TIMEOUTS["browser_wait_for"], 140.0)


class BrowserActionEvidenceTests(unittest.TestCase):
    SUMMARY = {
        "modal": True, "total": 3, "visible": 5,
        "controls": [
            {"id": "cs-1", "kind": "button", "label": "Save"},
            {"id": "cs-2", "kind": "button", "label": "Cancel"},
        ],
    }

    def test_controls_summary_prioritizes_open_dialog_and_never_reads_values(self):
        page = Mock()
        page.evaluate.return_value = self.SUMMARY
        result = tools._controls_summary(page, limit=25)
        self.assertIn("Open dialog controls:", result)
        self.assertIn('[data-agent-id="cs-1"] button "Save"', result)
        self.assertIn("... and 1 more", result)
        page.wait_for_timeout.assert_called_once_with(300)
        self.assertEqual(page.evaluate.call_args.args[1], {"limit": 25})
        js = tools._CONTROLS_SUMMARY_JS
        self.assertIn("role === 'dialog'", js)
        self.assertIn("alertdialog", js)
        self.assertIn("aria-modal", js)
        self.assertIn("password", js)
        self.assertNotIn(".value", js)
        self.assertNotIn("value=", js)

    def test_controls_summary_respects_limit_and_handles_empty_pages(self):
        page = Mock()
        page.evaluate.return_value = {
            "modal": False, "total": 2, "visible": 2,
            "controls": [{"id": "cs-1", "kind": "button", "label": "Run all"}],
        }
        result = tools._controls_summary(page, limit=5)
        self.assertIn("Visible interactive elements:", result)
        self.assertIn('button "Run all"', result)
        page.wait_for_timeout.assert_called_once_with(300)
        self.assertEqual(page.evaluate.call_args.args[1], {"limit": 5})
        page.evaluate.return_value = {"modal": False, "total": 0, "visible": 0, "controls": []}
        self.assertEqual(tools._controls_summary(page, settle_ms=0, max_polls=1), "")
        page.evaluate.return_value = None
        self.assertEqual(tools._controls_summary(page, settle_ms=0), "")

    def test_existing_data_agent_id_is_reused_in_summary(self):
        page = Mock()
        page.evaluate.return_value = {
            "modal": False, "total": 1, "visible": 1,
            "controls": [{"id": "keep-me", "kind": "link", "label": "History",
                          "href": "https://example.com/history"}],
        }
        result = tools._controls_summary(page, settle_ms=0)
        self.assertIn('[data-agent-id="keep-me"] link "History"', result)
        self.assertIn("link: https://example.com/history", result)

    def test_browser_open_returns_compact_controls_with_hydration_polling(self):
        page = Mock(url="https://colab.research.google.com/drive/x")
        page.title.return_value = "Colab"
        page.goto.return_value.status = 200
        page.evaluate.return_value = {
            "modal": False, "total": 1, "visible": 1,
            "controls": [{"id": "cs-run", "kind": "button", "label": "Run all"}],
        }
        with patch.object(tools, "_run", side_effect=lambda action, **_: action(page)):
            result = tools.browser_open("https://colab.research.google.com/drive/x")
        self.assertIn("Page title: Colab", result)
        self.assertIn("Visible interactive elements:", result)
        self.assertIn('button "Run all"', result)
        page.wait_for_timeout.assert_called_once_with(350)

    def test_browser_click_returns_updated_controls_summary(self):
        page = Mock(url="https://colab.research.google.com/drive/x")
        page.title.return_value = "Colab"
        locator = MagicMock()
        page.evaluate.return_value = {
            "modal": False, "total": 1, "visible": 1,
            "controls": [{"id": "cs-run", "kind": "button", "label": "Run"}],
        }
        with patch.object(tools, "_run", side_effect=lambda action, **_: action(page)), \
             patch.object(tools, "_browser_target", return_value=locator), \
             patch.object(tools, "_control_label", return_value="Run all"), \
             patch.object(approvals, "check_click", return_value=None):
            result = tools.browser_click("#run")
        self.assertIn("Clicked (click): #run", result)
        self.assertIn("Visible interactive elements:", result)
        self.assertIn('button "Run"', result)
        page.wait_for_timeout.assert_called_once_with(300)

    def test_browser_click_text_keeps_evidence_and_appends_controls(self):
        page = Mock(url="https://colab.research.google.com/drive/x")
        page.title.return_value = "Colab"
        locator = MagicMock()
        page.locator.return_value = locator

        def evaluate(script, *args):
            if script == tools._CLICK_TEXT_SCAN_JS:
                return {
                    "total": 1, "visible": 4,
                    "chosen": {"tag": "button", "type": "", "role": "",
                               "label": "Run", "href": "", "agent_id": "ct-run",
                               "exact": True, "index": 0},
                }
            if script == tools._PAGE_TEXT_JS:
                return "Cell output:\n42"
            if script == tools._CONTROLS_SUMMARY_JS:
                return {"modal": False, "total": 1, "visible": 1,
                        "controls": [{"id": "cs-out", "kind": "button", "label": "Stop"}]}
            return None

        page.evaluate.side_effect = evaluate
        with patch.object(tools, "_run", side_effect=lambda action, **_: action(page)), \
             patch.object(tools, "_control_label", return_value="Run"), \
             patch.object(approvals, "check_click", return_value=None):
            result = tools.browser_click_text("Run")
        self.assertIn('Clicked (click): "Run"', result)
        self.assertIn("Page text (excerpt): Cell output: 42", result)
        self.assertIn("Visible interactive elements:", result)
        self.assertIn('button "Stop"', result)

    def test_browser_fill_includes_controls_after_submit(self):
        page = Mock(url="https://example.com/search")
        page.title.return_value = "Search"
        locator = MagicMock()
        page.locator.return_value = locator

        def evaluate(script, *args):
            if script == tools._FILL_SCAN_JS:
                return {"total": 1, "visible": 1,
                        "chosen": {"tag": "input", "type": "search", "role": "",
                                   "label": "Search", "kind": "input type=search",
                                   "agent_id": "bf-1", "multiline": False, "index": 0}}
            if script == tools._PAGE_TEXT_JS:
                return "Results"
            if script == tools._CONTROLS_SUMMARY_JS:
                return {"modal": False, "total": 1, "visible": 1,
                        "controls": [{"id": "cs-res", "kind": "link", "label": "First result"}]}
            return None

        page.evaluate.side_effect = evaluate
        with patch.object(tools, "_run", side_effect=lambda action, **_: action(page)):
            result = tools.browser_fill("Search", "query")
        self.assertIn('Filled "Search" and pressed Enter.', result)
        self.assertIn('link "First result"', result)
        page.keyboard.press.assert_called_once_with("Enter")

    def _type_into_page(self, field_scan, editor_scan=None, summary=None, editor_eval=None):
        page = Mock(url="https://colab.research.google.com/drive/x")
        page.title.return_value = "Colab"
        target = MagicMock()
        if editor_eval is not None:
            target.evaluate.side_effect = editor_eval
        page.locator.return_value = target

        def evaluate(script, *args):
            if script == tools._FILL_SCAN_JS:
                return field_scan
            if script == tools._CODE_EDITOR_SCAN_JS:
                return editor_scan
            if script == tools._CONTROLS_SUMMARY_JS:
                return summary or {"modal": False, "total": 1, "visible": 1,
                                   "controls": [{"id": "cs-next", "kind": "button",
                                                 "label": "Run"}]}
            return None

        page.evaluate.side_effect = evaluate
        return page, target

    def test_browser_type_into_types_by_visible_label_and_returns_controls(self):
        page, target = self._type_into_page({
            "total": 1, "visible": 1,
            "chosen": {"tag": "input", "type": "text", "role": "", "label": "Search",
                       "kind": "input type=text", "agent_id": "bf-1",
                       "multiline": False, "index": 0},
        })
        with patch.object(tools, "_run", side_effect=lambda action, **_: action(page)):
            result = tools.browser_type_into("Search", "hello")
        self.assertIn('Typed into "Search".', result)
        self.assertIn('button "Run"', result)
        page.locator.assert_called_once_with('[data-agent-id="bf-1"]')
        target.wait_for.assert_called_once_with(state="visible", timeout=5000)
        target.fill.assert_called_once_with("hello", timeout=5000)
        page.keyboard.insert_text.assert_not_called()

    def test_browser_type_into_finds_monaco_cell_by_code_label(self):
        def editor_eval(script, *args):
            if script == tools._MONACO_FIND_JS:
                return True
            if script == tools._MONACO_FOCUS_JS:
                return True
            if script == tools._MONACO_STATE_JS:
                return {"focused": True, "text": "print(42)"}
            return None

        page, target = self._type_into_page(
            {"total": 0, "visible": 3, "matches": []},
            editor_scan={"total": 1, "visible": 1,
                         "chosen": {"tag": "code editor", "type": "", "role": "",
                                    "label": "code editor", "href": "",
                                    "agent_id": "ce-1", "index": 0}},
            editor_eval=editor_eval,
        )
        with patch.object(tools, "_run", side_effect=lambda action, **_: action(page)):
            result = tools.browser_type_into("code", "print(42)")
        self.assertIn('Typed into "code editor" (code editor).', result)
        self.assertIn('button "Run"', result)
        target.fill.assert_not_called()
        page.keyboard.press.assert_any_call("Control+A")
        page.keyboard.insert_text.assert_called_once_with("print(42)")
        code_call = next(call for call in page.evaluate.call_args_list
                         if call.args[0] == tools._CODE_EDITOR_SCAN_JS)
        self.assertEqual(code_call.args[1], {"query": "code", "index": None})

    def test_browser_type_into_supports_codemirror_editor_container(self):
        def editor_eval(script, *args):
            if script == tools._MONACO_FIND_JS:
                return False
            if script == tools._CM_FIND_JS:
                return True
            if script == tools._CM_FOCUS_JS:
                return True
            if script == tools._CM_STATE_JS:
                return {"focused": True, "text": "x = 1"}
            return None

        page, target = self._type_into_page(
            {"total": 0, "visible": 2, "matches": []},
            editor_scan={"total": 1, "visible": 1,
                         "chosen": {"tag": "code editor", "type": "", "role": "",
                                    "label": "code editor", "href": "",
                                    "agent_id": "ce-2", "index": 0}},
            editor_eval=editor_eval,
        )
        with patch.object(tools, "_run", side_effect=lambda action, **_: action(page)):
            result = tools.browser_type_into("code", "x = 1")
        self.assertIn('(code editor).', result)
        target.fill.assert_not_called()
        page.keyboard.insert_text.assert_called_once_with("x = 1")

    def test_browser_type_into_ambiguous_fields_type_nothing(self):
        page, target = self._type_into_page({
            "total": 2, "visible": 2,
            "matches": [{"tag": "input", "type": "text", "role": "", "label": "Name",
                         "kind": "input type=text"},
                        {"tag": "input", "type": "email", "role": "", "label": "Name",
                         "kind": "input type=email"}],
        })
        with patch.object(tools, "_run", side_effect=lambda action, **_: action(page)):
            result = tools.browser_type_into("Name", "Alex")
        self.assertTrue(result.startswith('ERROR: multiple fields match "Name" (2)'))
        self.assertIn("[0] input type=text", result)
        self.assertIn("[1] input type=email", result)
        target.fill.assert_not_called()
        page.keyboard.insert_text.assert_not_called()

    def test_browser_type_into_requires_target_and_valid_index(self):
        self.assertTrue(tools.browser_type_into("", "x").startswith("ERROR:"))
        self.assertTrue(tools.browser_type_into("Search", "x", index=-1).startswith("ERROR:"))
        self.assertTrue(tools.browser_type_into("Search", "x", index="soon").startswith("ERROR:"))

    def test_type_into_schema_is_in_core_browser_category(self):
        self.assertIn("browser_type_into", tools.TOOL_CATEGORIES["browser"])
        self.assertIn("browser_type_into", tools.FUNCTIONS)
        schema = next(s for s in tools.TOOL_SCHEMAS
                      if s["function"]["name"] == "browser_type_into")
        self.assertIn("target", schema["function"]["parameters"]["properties"])
        self.assertIn("text", schema["function"]["parameters"]["required"])

    def test_controls_summary_delta_new_changed_removed_and_unchanged(self):
        page = Mock(url="https://example.com/app")
        first_data = {
            "modal": False, "total": 2, "visible": 2,
            "controls": [
                {"id": "cs-save", "kind": "button", "label": "Save"},
                {"id": "cs-cancel", "kind": "button", "label": "Cancel"},
            ],
        }
        page.evaluate.return_value = first_data
        first = tools._controls_summary(page, settle_ms=0, max_polls=1)
        self.assertIn("Visible interactive elements:", first)
        self.assertIn('button "Save"', first)
        unchanged = tools._controls_summary(page, settle_ms=0, max_polls=1)
        self.assertIn("Visible interactive elements unchanged", unchanged)
        self.assertIn("reuse earlier [data-agent-id] selectors", unchanged)
        self.assertNotIn("cs-save", unchanged)
        page.evaluate.return_value = {
            "modal": False, "total": 2, "visible": 2,
            "controls": [
                {"id": "cs-save", "kind": "button", "label": "Save now"},
                {"id": "cs-run", "kind": "button", "label": "Run"},
            ],
        }
        delta = tools._controls_summary(page, settle_ms=0, max_polls=1)
        self.assertIn("New/changed controls since last action:", delta)
        self.assertIn('button "Save now"  [changed]', delta)
        self.assertIn('button "Run"  [new]', delta)
        self.assertIn("Gone: 1 control(s)", delta)
        self.assertIn('"Cancel"', delta)
        self.assertNotIn('button "Cancel"', delta)
        self.assertNotIn("Unchanged:", delta)
        page.evaluate.return_value = {
            "modal": True, "total": 1, "visible": 1,
            "controls": [{"id": "cs-ok", "kind": "button", "label": "OK"}],
        }
        dialog = tools._controls_summary(page, settle_ms=0, max_polls=1)
        self.assertIn("Open dialog controls:", dialog)
        self.assertIn('button "OK"', dialog)

    def test_browser_click_second_action_returns_compact_delta(self):
        page = Mock(url="https://example.com/save")
        page.title.return_value = "Save"
        locator = MagicMock()
        page.locator.return_value = locator
        page.evaluate.return_value = {
            "modal": False, "total": 1, "visible": 1,
            "controls": [{"id": "cs-save", "kind": "button", "label": "Save"}],
        }
        with patch.object(tools, "_run", side_effect=lambda action, **_: action(page)), \
             patch.object(tools, "_browser_target", return_value=locator), \
             patch.object(tools, "_control_label", return_value="Save"), \
             patch.object(approvals, "check_click", return_value=None):
            first = tools.browser_click("#save")
            second = tools.browser_click("#save")
        self.assertIn("Visible interactive elements:", first)
        self.assertIn("Visible interactive elements unchanged", second)
        self.assertIn("reuse earlier [data-agent-id] selectors", second)
        self.assertNotIn("cs-save", second)

    def test_browser_prompt_teaches_action_evidence_and_visible_composites(self):
        import config
        prompt = config.SYSTEM_PROMPT
        self.assertIn("browser_type_into", prompt)
        self.assertIn("browser_click_text", prompt)
        self.assertIn("returned controls", prompt)
        self.assertIn("Do not call get_page_text or", prompt)
        self.assertIn("data-agent-id", prompt)


if __name__ == "__main__":
    unittest.main()
