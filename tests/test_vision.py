"""Multimodal screenshot transport tests using synthetic, non-private images."""
import base64
from io import BytesIO
import json
from pathlib import Path
import unittest
from uuid import uuid4
from unittest.mock import Mock, patch

from PIL import Image

from harness import Agent, LLMResponse, Message, OpenAIClient, ToolCall, ToolRegistry, ToolSpec
from harness.types import ImageAttachment, ToolKind, ToolResult
from harness.context import estimate_message
from harness.vision import screenshot_result

with patch("mcp_client.refresh", return_value={}):
    import tools


def image_attachment():
    file = BytesIO()
    Image.new("RGB", (40, 20), "red").save(file, format="PNG")
    return ImageAttachment(file.getvalue(), "image/png", "Test screenshot", 40, 20, 80, 40)


class VisionPayloadTests(unittest.TestCase):
    def messages(self):
        call = ToolCall("shot1", "take_screenshot", {})
        return [Message.user("Inspect my screen"), Message.assistant(tool_calls=[call]),
                Message.tool(call.id, "Captured screenshot", call.name, image_attachment())]

    def test_local_payload_has_real_pixels_and_valid_tool_block(self):
        messages = self.messages()
        payload = json.loads(OpenAIClient()._payload(messages, None, True))
        wire = payload["messages"]
        self.assertEqual([m["role"] for m in wire], ["user", "assistant", "tool", "user"])
        self.assertEqual(wire[2]["tool_call_id"], "shot1")
        self.assertIsInstance(wire[2]["content"], str)
        uri = wire[-1]["content"][1]["image_url"]["url"]
        self.assertTrue(uri.startswith("data:image/png;base64,"))
        self.assertEqual(base64.b64decode(uri.split(",", 1)[1]), messages[-1].image.data)
        self.assertNotIn("image", messages[-1].to_dict())
        self.assertNotIn(base64.b64encode(messages[-1].image.data).decode(), json.dumps(messages[-1].to_dict()))

    def test_remote_and_disabled_models_never_receive_pixels(self):
        for client in (OpenAIClient(base_url="https://api.example.com/v1"),
                       OpenAIClient(vision_enabled=False)):
            with self.subTest(base_url=client.base_url):
                payload = json.loads(client._payload(self.messages(), None, False))
                self.assertEqual(len(payload["messages"]), 3)
                self.assertNotIn("data:image", json.dumps(payload))

    def test_only_latest_tool_block_image_is_encoded(self):
        messages = self.messages()
        messages.append(Message.assistant("Observed earlier"))
        payload = json.loads(OpenAIClient()._payload(messages, None, False))
        self.assertNotIn("data:image", json.dumps(payload))

    def test_context_estimate_includes_vision_cost(self):
        with_image = self.messages()[-1]
        plain = Message.tool("shot1", "Captured screenshot", "take_screenshot")
        self.assertGreater(estimate_message(with_image), estimate_message(plain))

    def test_saved_screenshot_is_resized_without_modifying_original(self):
        path = Path(__file__).resolve().parent / f"vision-test-{uuid4().hex}.png"
        self.addCleanup(path.unlink, missing_ok=True)
        Image.new("RGB", (2048, 1024), "cyan").save(path)
        original = path.read_bytes()
        result = screenshot_result(str(path), "Test screenshot", 1280)
        self.assertEqual(result.kind, ToolKind.OK)
        self.assertEqual((result.image.original_width, result.image.original_height), (2048, 1024))
        self.assertEqual((result.image.width, result.image.height), (1280, 640))
        with Image.open(BytesIO(result.image.data)) as decoded:
            self.assertEqual(decoded.size, (1280, 640))
        self.assertEqual(path.read_bytes(), original)


class VisionAgentTests(unittest.TestCase):
    def test_agent_forwards_once_then_drops_pixels(self):
        class RecordingClient(OpenAIClient):
            def __init__(self):
                super().__init__()
                self.payloads = []
            def chat(self, messages, tools=None, **kwargs):
                self.payloads.append(json.loads(self._payload(messages, tools, False)))
                if len(self.payloads) == 1:
                    return LLMResponse(tool_calls=[ToolCall("image1", "take_screenshot", {})])
                if len(self.payloads) == 2:
                    return LLMResponse(tool_calls=[ToolCall("text1", "check", {})])
                return LLMResponse(content="Done")

        registry = ToolRegistry()
        registry.add(ToolSpec("take_screenshot", "Capture", {},
                             lambda: ToolResult(ToolKind.OK, "Image", image=image_attachment())))
        registry.add(ToolSpec("check", "Check", {}, lambda: "checked"))
        client = RecordingClient()
        agent = Agent(client, registry)
        result = agent.run("Look and verify")
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.tool_calls, 2)
        self.assertNotIn("data:image", json.dumps(client.payloads[0]))
        self.assertIn("data:image", json.dumps(client.payloads[1]))
        self.assertNotIn("data:image", json.dumps(client.payloads[2]))
        self.assertNotIn("data:image", json.dumps(result.messages))
        self.assertTrue(all(m.image is None for m in agent.history.messages))

    def test_both_screenshot_tools_produce_image_attachments(self):
        directory = Path(__file__).resolve().parent
        for name, capture in (("take_screenshot", tools.take_screenshot),
                              ("browser_screenshot", tools.browser_screenshot)):
            with self.subTest(tool=name):
                page = Mock()
                page.screenshot.side_effect = lambda path: Image.new("RGB", (80, 40), "blue").save(path)
                token = uuid4()
                prefix = "screen_" if name == "take_screenshot" else "browser_"
                output = directory / f"{prefix}{token.hex}.png"
                self.addCleanup(output.unlink, missing_ok=True)
                with patch.object(tools, "SCREENSHOT_DIR", str(directory)), \
                     patch.object(tools.uuid, "uuid4", return_value=token), \
                     patch.object(tools.pyautogui, "screenshot", return_value=Image.new("RGB", (80, 40), "blue")), \
                     patch.object(tools, "_run", side_effect=lambda action: action(page)):
                    result = capture()
                self.assertEqual(result.kind, ToolKind.OK)
                self.assertEqual((result.image.width, result.image.height), (80, 40))
                self.assertTrue(output.is_file())


if __name__ == "__main__":
    unittest.main()
