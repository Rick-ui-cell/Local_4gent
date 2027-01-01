"""Browser discovery/verification tests without navigating a live website."""
import unittest
from unittest.mock import Mock, patch

with patch("mcp_client.refresh", return_value={}):
    import tools


class BrowserNavigationTests(unittest.TestCase):
    def test_open_reports_actual_destination_and_title(self):
        page = Mock(url="https://example.com/other")
        page.title.return_value = "Different page"
        page.goto.return_value.status = 200
        with patch.object(tools, "_run", side_effect=lambda action, **_: action(page)):
            result = tools.browser_open("https://example.com/history")
        self.assertIn("Requested URL: https://example.com/history", result)
        self.assertIn("Current URL: https://example.com/other", result)
        self.assertIn("Page title: Different page", result)
        self.assertIn("verify the destination", result)

    def test_http_error_is_not_reported_as_success(self):
        page = Mock(url="https://example.com/404")
        page.title.return_value = "Not found"
        page.goto.return_value.status = 404
        with patch.object(tools, "_run", side_effect=lambda action, **_: action(page)):
            self.assertTrue(tools.browser_open(page.url).startswith("ERROR:"))

    def test_link_discovery_exposes_destination_and_pagination(self):
        page = Mock(url="https://example.com")
        page.title.return_value = "Home"
        page.evaluate.return_value = {"total": 3, "elements": [{"agent_id": "test", "tag": "a",
            "type": "", "placeholder": "", "aria_label": "History", "title": "", "text": "",
            "href": "https://example.com/feed/history"}]}
        with patch.object(tools, "_run", side_effect=lambda action, **_: action(page)):
            result = tools.find_inputs(query="History", offset=1, max_elements=1)
        self.assertIn("link: https://example.com/feed/history", result)
        self.assertIn('data-agent-id="test"', result)
        self.assertIn("Next offset: 2", result)
        js, params = page.evaluate.call_args.args
        self.assertEqual(params, {"maxEl": 1, "query": "History", "offset": 1})
        self.assertNotIn("el.value", js)  # do not leak entered credentials/input values

    def test_page_text_includes_url_and_title(self):
        page = Mock(url="https://example.com/feed/history")
        page.title.return_value = "History"
        page.inner_text.return_value = "Recent items"
        with patch.object(tools, "_run", side_effect=lambda action, **_: action(page)):
            result = tools.get_page_text()
        self.assertIn("Current URL: https://example.com/feed/history", result)
        self.assertIn("Recent items", result)
