"""Phase 4 UI checks: approval cards and safe default-deny selection."""

import asyncio
import io
import re
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import approvals
import cli_approvals
import cli_composer
import cli_design
import cli_theme
from cli_approvals import (
    ACTION_CHOICES,
    ACTION_NAMES,
    DEFAULT_FOCUS,
    approval_base_lines,
    approval_card_lines,
    approval_command,
    approval_detail_lines,
    approval_hint,
    approval_items,
    approval_meta,
    expiry_text,
)
from cli_composer import HAS_PROMPT_TOOLKIT, Composer
from cli_theme import TerminalUI

_HAS_RICH = (
    cli_theme.Console is not None
    and cli_design.Panel is not None
    and cli_design.Text is not None
)
_HAS_PTK = _HAS_RICH and HAS_PROMPT_TOOLKIT

NOW = 1_800_000_000.0


def _console(width=80):
    return cli_theme.Console(
        file=io.StringIO(), width=width, height=40, force_terminal=True,
        legacy_windows=False, color_system="truecolor", record=True,
        _environ={"TERM": "xterm-256color"},
    )


def _make_ui(width=80, theme="aurora"):
    return TerminalUI(_console(width), theme)


def _item(**overrides):
    item = {
        "id": "shell-5",
        "kind": "shell",
        "tool": "terminal_run",
        "summary": r"terminal_run: Remove-Item -Recurse -Force C:\Reports\old",
        "args": {
            "command": r"Remove-Item -Recurse -Force C:\Reports\old",
            "timeout": 30,
        },
        "created": NOW,
    }
    item.update(overrides)
    return item


def _payment(**overrides):
    item = {
        "id": "pay-6",
        "kind": "payment",
        "tool": "_payment_checkpoint",
        "summary": "confirm a purchase: Widget for $10",
        "args": {
            "item": "Widget",
            "amount": "$10",
            "url": "https://example.test/checkout",
            "selector": "#pay",
            "label": "Pay now",
        },
        "created": NOW,
    }
    item.update(overrides)
    return item


def _card_text(lines):
    return "\n".join("".join(text for text, _role in line).rstrip() for line in lines)


class _FakeApp:
    def __init__(self):
        self.exited = False
        self.result = None
        self.exception = None
        self.invalidated = 0

    def exit(self, result=None, exception=None):
        self.exited = True
        self.result = result
        self.exception = exception

    def invalidate(self):
        self.invalidated += 1


class _FakeEvent:
    def __init__(self):
        self.app = _FakeApp()


class ApprovalModelTests(unittest.TestCase):
    def test_default_focus_is_deny_and_choices_match_the_preview(self):
        self.assertEqual(ACTION_NAMES, ("approve", "deny", "details"))
        self.assertEqual(ACTION_NAMES[DEFAULT_FOCUS], "deny")
        self.assertEqual(
            ACTION_CHOICES,
            (("A", "approve", "Approve once"), ("D", "deny", "Deny"),
             ("V", "details", "Details")),
        )

    def test_expiry_and_meta_are_factual_and_compact(self):
        item = _item()
        self.assertEqual(expiry_text(item, now=NOW + 18), "expires in 9:42")
        self.assertEqual(expiry_text(item, now=NOW + 600), "expired")
        self.assertEqual(expiry_text(item, now=NOW + 900), "expired")
        self.assertEqual(expiry_text({"created": "yesterday"}), "")
        single = approval_meta(item, now=NOW + 18)
        self.assertEqual(single, "shell-5 · expires in 9:42")
        self.assertNotIn("1 of 1", single)
        multiple = approval_meta(item, index=1, total=3, now=NOW + 18, sep=" | ")
        self.assertEqual(multiple, "shell-5 | expires in 9:42 | 2 of 3")
        self.assertEqual(approval_meta({}), "")

    def test_commands_are_explicit_and_details_never_resolves(self):
        item = _item()
        self.assertEqual(approval_command(item, "approve"), "approve shell-5")
        self.assertEqual(approval_command(item, "deny"), "deny shell-5")
        self.assertEqual(approval_command(item, "details"), "")
        self.assertEqual(approval_command(item, "yes"), "")
        self.assertEqual(approval_command({"id": ""}, "deny"), "")
        self.assertEqual(approval_command({"id": "  "}, "approve"), "")
        self.assertEqual(approval_command({}, "deny"), "")

    def test_only_dict_items_are_kept(self):
        item = _item()
        self.assertEqual(approval_items([None, "x", item, 3, {}]), [item, {}])
        self.assertEqual(approval_items(None), [])
        self.assertEqual(approval_items([]), [])

    def test_base_lines_keep_literal_markup_and_payment_facts(self):
        item = _item(summary="delete [blue]folder[/blue]\nsecond line")
        self.assertEqual(approval_base_lines(item),
                         ["delete [blue]folder[/blue]", "second line"])
        payment = _payment()
        self.assertEqual(
            approval_base_lines(payment),
            [
                "confirm a purchase: Widget for $10",
                "https://example.test/checkout",
                "Pay now  (#pay)",
            ],
        )
        self.assertEqual(approval_base_lines({}), ["Approval required"])
        self.assertEqual(approval_base_lines({"tool": "browser_click"}),
                         ["browser_click"])
        self.assertEqual(approval_base_lines({"summary": "   "}), ["Approval required"])

    def test_detail_lines_show_raw_arguments_without_interpreting_markup(self):
        item = _item(
            summary="unsafe \x1b[31msummary\x1b[0m",
            args={
                "command": "line one\nline [red]two[/red]",
                "label": "[blue]keep me[/blue]",
                "timeout": 30,
                "extra": {"b": 2, "a": [1, 2]},
                "flag": True,
                "nothing": None,
            },
        )
        lines = approval_detail_lines(item)
        self.assertEqual(lines[0],
                         "id: shell-5   tool: terminal_run   kind: shell")
        self.assertIn("args.command: line one", lines)
        self.assertIn("args.command+: line [red]two[/red]", lines)
        self.assertIn("args.label: [blue]keep me[/blue]", lines)
        self.assertIn("args.timeout: 30", lines)
        self.assertIn('args.extra: {"a": [1, 2], "b": 2}', lines)
        self.assertIn("args.flag: true", lines)
        self.assertIn("args.nothing: null", lines)
        joined = "\n".join(lines)
        self.assertNotIn("\x1b", joined)
        # (No ANSI stripping happens through Rich markup parsing either.)
        self.assertIn("[blue]keep me[/blue]", joined)

    def test_detail_lines_tolerate_partial_or_odd_items(self):
        self.assertEqual(approval_detail_lines({}), [])
        self.assertEqual(approval_detail_lines({"id": "x-1", "args": "bad"}),
                         ["id: x-1"])
        self.assertEqual(approval_detail_lines({"tool": "t", "kind": "k"}),
                         ["tool: t   kind: k"])
        self.assertEqual(approval_detail_lines({"args": {"n": 1}}), ["args.n: 1"])

    def test_hint_explains_navigation_and_typing_for_one_or_many(self):
        single = approval_hint(1)
        self.assertIn("Left/Right focus", single)
        self.assertIn("Enter select", single)
        self.assertIn("type approve/deny", single)
        self.assertNotIn("Up/Down", single)
        multiple = approval_hint(2)
        self.assertIn("Up/Down approval", multiple)
        self.assertIn("Left/Right focus", multiple)
        self.assertIn("Enter select", multiple)
        self.assertIn("approve <id>", multiple)
        self.assertIn("deny <id>", multiple)


@unittest.skipUnless(_HAS_RICH, "Rich is optional")
class ApprovalCardRenderTests(unittest.TestCase):
    def test_card_fits_every_theme_and_width(self):
        from rich.cells import cell_len

        item = _item(summary="delete folder and everything inside it: " + "x" * 120 + " END")
        for theme in cli_theme.PALETTES:
            for width in (32, 40, 48, 60, 80, 100):
                for details in (False, True):
                    with self.subTest(theme=theme, width=width, details=details):
                        ui = _make_ui(width, theme)
                        lines = approval_card_lines(
                            ui, item, index=0, total=2, focus=DEFAULT_FOCUS,
                            details=details, now=NOW + 18,
                        )
                        text = _card_text(lines)
                        self.assertLessEqual(max(cell_len(line) for line in text.splitlines()), width)
                        self.assertEqual(lines[0][1][0][0], "╭")
                        self.assertEqual(lines[-1][1][0][0], "╰")
                        self.assertIn("APPROVAL REQUIRED", text)
                        self.assertIn("shell-5", text)
                        if width >= 40:
                            self.assertIn("1 of 2", text)
                        self.assertIn("Approve once", text)
                        self.assertIn("Deny", text)
                        self.assertIn("Details", text)
                        self.assertIn("END", text.replace("\n", ""))
                        if details:
                            self.assertIn("DETAILS", text)
                            self.assertIn("args.command", text)
                        else:
                            self.assertNotIn("DETAILS", text)
                            self.assertNotIn("args.command", text)

    def test_default_focus_marks_deny_with_the_single_cyan_focus(self):
        ui = _make_ui(80)
        lines = approval_card_lines(ui, _item(), focus=DEFAULT_FOCUS, now=NOW + 18)
        text = _card_text(lines)
        self.assertIn("▌ [D] Deny", text)
        self.assertNotIn("▌ [A] Approve once", text)
        self.assertNotIn("▌ [V] Details", text)
        roles = {}
        for line in lines:
            for value, role in line:
                if value in ("Deny", "Approve once", "Details", "APPROVAL REQUIRED"):
                    roles[value] = role
        self.assertEqual(roles["Deny"], "bold focus")
        self.assertEqual(roles["Approve once"], "attention")
        self.assertEqual(roles["Details"], "attention")
        self.assertEqual(roles["APPROVAL REQUIRED"], "bold attention")

    def test_focus_can_be_moved_to_each_choice(self):
        ui = _make_ui(80)
        approve = _card_text(approval_card_lines(ui, _item(), focus=0, now=NOW + 18))
        self.assertIn("▌ [A] Approve once", approve)
        self.assertNotIn("▌ [D] Deny", approve)
        details = _card_text(approval_card_lines(ui, _item(), focus=2, now=NOW + 18))
        self.assertIn("▌ [V] Details", details)
        self.assertNotIn("▌ [D] Deny", details)
        # Invalid focus values fall back to the safe default.
        fallback = _card_text(approval_card_lines(ui, _item(), focus="bogus", now=NOW + 18))
        self.assertIn("▌ [D] Deny", fallback)

    def test_details_expand_to_exact_arguments_without_rich_markup(self):
        ui = _make_ui(80)
        item = _item(
            summary="terminal_run: Remove-Item [blue]old[/blue]",
            args={"command": "Remove-Item [blue]old[/blue]\n-Recurse", "timeout": 30},
        )
        collapsed = _card_text(approval_card_lines(ui, item, now=NOW + 18))
        self.assertIn("[blue]old[/blue]", collapsed)
        self.assertNotIn("args.command", collapsed)
        expanded = _card_text(approval_card_lines(
            ui, item, focus=2, details=True, now=NOW + 18))
        self.assertIn("DETAILS", expanded)
        self.assertIn("id: shell-5   tool: terminal_run   kind: shell", expanded)
        self.assertIn("args.command: Remove-Item [blue]old[/blue]", expanded)
        self.assertIn("args.command+: -Recurse", expanded)
        self.assertIn("args.timeout: 30", expanded)
        self.assertNotIn("\x1b", expanded)

    def test_details_preserve_internal_spacing_and_script_indentation(self):
        ui = _make_ui(80)
        script = "if ready:\n    total  =  one +  two\n\tprint(total)"
        item = _item(args={"script": script})
        text = _card_text(approval_card_lines(ui, item, details=True, now=NOW + 18))
        self.assertIn("args.script: if ready:", text)
        self.assertIn("args.script+:     total  =  one +  two", text)
        self.assertIn("args.script+:     print(total)", text)  # tab expanded to four spaces

    def test_empty_or_malformed_item_renders_a_safe_card(self):
        ui = _make_ui(40)
        for item in ({}, {"id": "x-1"}, {"summary": "  ", "args": {}}):
            with self.subTest(item=item):
                lines = approval_card_lines(ui, item, details=True, now=NOW + 18)
                text = _card_text(lines)
                self.assertIn("APPROVAL REQUIRED", text)
                self.assertIn("DETAILS", text)
                self.assertIn("no recorded arguments" if not item.get("id") else "id: x-1", text)
                self.assertIn("▌ [D] Deny", text)

    def test_payment_card_shows_url_and_control_before_details(self):
        ui = _make_ui(80)
        text = _card_text(approval_card_lines(ui, _payment(), now=NOW + 18))
        for expected in ("confirm a purchase: Widget for $10",
                         "https://example.test/checkout", "Pay now  (#pay)",
                         "pay-6", "expires in 9:42"):
            self.assertIn(expected, text)
        details = _card_text(approval_card_lines(
            ui, _payment(), details=True, now=NOW + 18))
        self.assertIn('args.selector: #pay', details)
        self.assertIn('args.amount: $10', details)

    def test_ascii_fallback_uses_no_box_drawing_or_focus_emoji(self):
        with patch.object(cli_theme, "Console", None):
            ui = TerminalUI()
        lines = approval_card_lines(ui, _item(), details=True)
        text = _card_text(lines)
        self.assertTrue(text.isascii(), msg=text)
        self.assertIn("+", text)
        self.assertIn("> [D] Deny", text)
        self.assertNotIn("╭", text)
        self.assertNotIn("▌", text)
        self.assertIn("args.command", text)

    def test_card_roles_map_to_existing_palette_colors_only(self):
        ui = _make_ui(80)
        lines = approval_card_lines(ui, _item(), details=True, now=NOW + 18)
        roles = {role for line in lines for _text, role in line if role}
        self.assertLessEqual(
            roles,
            {"default", "meta", "bold meta", "focus", "attention",
             "bold attention", "bold focus"},
        )
        styles = {cli_composer.prompt_style(role, ui.colors) for role in roles}
        self.assertIn("bold fg:" + ui.colors["warn"], styles)
        self.assertIn("fg:" + ui.colors["warn"], styles)
        self.assertIn("bold fg:" + ui.colors["accent"], styles)
        self.assertIn("fg:" + ui.colors["muted"], styles)
        self.assertFalse(any("bg:" in style or "background" in style for style in styles))


@unittest.skipUnless(_HAS_RICH, "Rich is optional")
class StaticPendingCardTests(unittest.TestCase):
    def test_rich_static_card_preserves_literals_and_typed_commands(self):
        from rich.cells import cell_len

        ui = _make_ui(48)
        item = _item(summary="Review [blue]folder[/blue] " + "a" * 110 + " END")
        ui.pending([item])
        output = ui.console.export_text()
        for value in ("APPROVAL REQUIRED", "shell-5", "Review [blue]folder[/blue]",
                      "END", "approve shell-5", "deny shell-5"):
            self.assertIn(value, output)
        self.assertNotIn("Review action", output)
        self.assertTrue(all(cell_len(line) <= 48 for line in output.splitlines()))

    def test_rich_static_cards_count_multiple_pending_requests(self):
        ui = _make_ui(80)
        ui.pending([_item(), _payment()])
        output = ui.console.export_text()
        self.assertEqual(output.count("APPROVAL REQUIRED"), 2)
        for value in ("shell-5", "pay-6", "1 of 2", "2 of 2",
                      "approve shell-5", "deny shell-5",
                      "approve pay-6", "deny pay-6"):
            self.assertIn(value, output)

    def test_plain_static_card_is_ascii_and_keeps_typed_commands(self):
        with patch.object(cli_theme, "Console", None):
            ui = TerminalUI()
        lines = approval_base_lines(_item())
        self.assertTrue(all(line.isascii() for line in lines))
        with redirect_stdout(io.StringIO()) as out:
            ui.pending([_item()])
        output = out.getvalue()
        self.assertTrue(output.isascii(), msg=output)
        self.assertNotIn("\x1b", output)
        self.assertIn("APPROVAL REQUIRED", output)
        self.assertIn("shell-5", output)
        self.assertIn("approve shell-5", output)
        self.assertIn("deny shell-5", output)
        self.assertNotIn("╭", output)


class PromptApprovalPlumbingTests(unittest.TestCase):
    def test_prompt_passes_pending_to_composer_without_preprinting_a_card(self):
        if not _HAS_RICH:
            self.skipTest("Rich is optional")
        ui = _make_ui(80)
        pending = [_item()]
        with patch.object(TerminalUI, "_use_prompt_toolkit", return_value=True), \
             patch.object(cli_composer, "run_composer", return_value=" deny shell-5 ") as composer:
            self.assertEqual(ui.prompt(pending=pending), "deny shell-5")
        self.assertEqual(composer.call_args.kwargs["pending"], pending)
        self.assertNotIn("APPROVAL REQUIRED", ui.console.export_text())

    def test_legacy_prompt_fallback_prints_the_card_once(self):
        if not _HAS_RICH:
            self.skipTest("Rich is optional")
        ui = _make_ui(80)
        legacy = type("Legacy", (), {"prompt": lambda self, *a, **k: " deny shell-5 "})()
        with patch.object(TerminalUI, "_use_prompt_toolkit", return_value=True), \
             patch.object(cli_composer, "run_composer", side_effect=RuntimeError("boom")), \
             patch.object(TerminalUI, "_pt_session", return_value=legacy):
            self.assertEqual(ui.prompt(pending=[_item()]), "deny shell-5")
        output = ui.console.export_text()
        self.assertEqual(output.count("APPROVAL REQUIRED"), 1)
        self.assertIn("approve shell-5", output)
        self.assertIn("deny shell-5", output)

    def test_plain_prompt_fallback_prints_rail_and_card_once(self):
        with patch.object(cli_theme, "Console", None):
            ui = TerminalUI()
        ui.set_status("attention", "1 approval")
        with redirect_stdout(io.StringIO()) as out, \
             patch.object(TerminalUI, "_use_prompt_toolkit", return_value=False), \
             patch("builtins.input", return_value="deny shell-5") as prompt:
            self.assertEqual(ui.prompt(pending=[_item()]), "deny shell-5")
        output = out.getvalue()
        self.assertEqual(prompt.call_args.args[0], "You > ")
        self.assertTrue(output.isascii(), msg=output)
        self.assertNotIn("\x1b", output)
        self.assertEqual(output.count("APPROVAL REQUIRED"), 1)
        self.assertIn("! ATTENTION", output)
        self.assertIn("approve shell-5", output)
        self.assertLess(output.index("ATTENTION"), output.index("APPROVAL REQUIRED"))


@unittest.skipUnless(_HAS_PTK, "prompt_toolkit and Rich are required")
class ComposerApprovalTests(unittest.TestCase):
    def _composer(self, pending, width=80, theme="aurora"):
        return Composer(_make_ui(width, theme), pending=pending)

    def test_composer_starts_with_safe_deny_focus_and_renders_the_card(self):
        item = _item()
        composer = self._composer([None, "junk", item, 7])
        self.assertEqual(len(composer.approval_items), 1)
        self.assertEqual(composer.approval_index, 0)
        self.assertEqual(composer.approval_focus, DEFAULT_FOCUS)
        self.assertIs(composer._approval_item(), item)
        self.assertTrue(composer._approval_selectable())
        self.assertFalse(composer._approval_details_open())
        with patch("cli_approvals.time.time", return_value=NOW + 18):
            self.assertEqual(
                composer._approval_lines(),
                approval_card_lines(_make_ui(80), item, index=0, total=1,
                                    focus=DEFAULT_FOCUS, details=False, now=NOW + 18),
            )
        self.assertEqual(composer._approval_height(), len(composer._approval_lines()))
        text = _card_text(composer._approval_lines())
        self.assertIn("APPROVAL REQUIRED", text)
        self.assertIn("▌ [D] Deny", text)
        self.assertIn("or type approve/deny", text)

    def test_composer_without_pending_has_no_card(self):
        composer = self._composer([])
        self.assertIsNone(composer._approval_item())
        self.assertFalse(composer._approval_selectable())
        self.assertFalse(composer._approval_details_open())
        self.assertEqual(composer._approval_lines(), [])
        self.assertEqual(composer._approval_height(), 0)
        self.assertEqual(composer._approval_formatted(), [])
        event = _FakeEvent()
        composer._handle_enter(event)
        self.assertTrue(event.app.exited)
        self.assertEqual(event.app.result, "")

    def test_focus_moves_with_clamping_and_never_wraps(self):
        composer = self._composer([_item()])
        event = _FakeEvent()
        self.assertEqual(composer.approval_focus, 1)
        composer._move_approval_focus(1, event)   # Deny -> Details
        self.assertEqual(composer.approval_focus, 2)
        composer._move_approval_focus(1, event)   # clamped, no wrap to Approve
        self.assertEqual(composer.approval_focus, 2)
        composer._move_approval_focus(-1, event)  # Details -> Deny
        composer._move_approval_focus(-1, event)  # Deny -> Approve
        self.assertEqual(composer.approval_focus, 0)
        composer._move_approval_focus(-1, event)  # clamped, no wrap to Details
        self.assertEqual(composer.approval_focus, 0)
        self.assertGreaterEqual(event.app.invalidated, 5)

    def test_typing_resets_focus_to_deny_and_disarms_card_selection(self):
        composer = self._composer([_item()])
        composer._move_approval_focus(-1)
        self.assertEqual(composer.approval_focus, 0)
        composer.buffer.insert_text("approve")
        self.assertEqual(composer.approval_focus, DEFAULT_FOCUS)
        self.assertFalse(composer._approval_selectable())
        event = _FakeEvent()
        composer._handle_enter(event)
        self.assertTrue(event.app.exited)
        self.assertEqual(event.app.result, "approve")
        # Deleting the text re-arms selection, still focused on Deny.
        composer = self._composer([_item()])
        composer._move_approval_focus(-1)
        composer.buffer.insert_text("x")
        composer.buffer.delete_before_cursor(count=1)
        self.assertEqual(composer.buffer.text, "")
        self.assertEqual(composer.approval_focus, DEFAULT_FOCUS)
        self.assertTrue(composer._approval_selectable())

    def test_default_enter_role_is_safe_and_enters_are_not_auto_approved(self):
        # First Enter on the untouched card must deny, never approve.
        composer = self._composer([_item()])
        event = _FakeEvent()
        composer._handle_enter(event)
        self.assertTrue(event.app.exited)
        self.assertEqual(event.app.result, "deny shell-5")
        self.assertEqual(composer.buffer.text, "deny shell-5")
        self.assertTrue(composer.finished)
        self.assertIsNone(composer._approval_item())
        self.assertEqual(composer._approval_lines(), [])

        # Reaching Approve takes a deliberate focus change first.
        composer = self._composer([_item()])
        composer._move_approval_focus(-1)
        event = _FakeEvent()
        composer._handle_enter(event)
        self.assertTrue(event.app.exited)
        self.assertEqual(event.app.result, "approve shell-5")

    def test_details_toggle_never_exits_and_reveals_exact_arguments(self):
        item = _item(args={"command": "Remove-Item [red]old[/red]\n-Recurse", "timeout": 30})
        composer = self._composer([item])
        composer._move_approval_focus(1)   # Deny -> Details
        composer._move_approval_focus(1)   # clamped on Details
        event = _FakeEvent()
        composer._handle_enter(event)
        self.assertFalse(event.app.exited)
        self.assertFalse(composer.finished)
        self.assertTrue(composer._approval_details_open())
        text = _card_text(composer._approval_lines())
        self.assertIn("DETAILS", text)
        self.assertIn("args.command: Remove-Item [red]old[/red]", text)
        self.assertIn("args.timeout: 30", text)
        self.assertIn("▌ [V] Details", text)
        self.assertEqual(composer.buffer.text, "")

        event = _FakeEvent()
        composer._handle_enter(event)
        self.assertFalse(event.app.exited)
        self.assertFalse(composer._approval_details_open())
        self.assertNotIn("args.command", _card_text(composer._approval_lines()))
        self.assertEqual(composer.approval_focus, 2)

        # From Details, two left moves are needed to reach Approve.
        composer._move_approval_focus(-1)
        composer._move_approval_focus(-1)
        self.assertEqual(composer.approval_focus, 0)
        event = _FakeEvent()
        composer._handle_enter(event)
        self.assertTrue(event.app.exited)
        self.assertEqual(event.app.result, "approve shell-5")

    def test_typed_commands_and_free_text_submit_verbatim(self):
        for typed in ("approve shell-5", "deny shell-5", "approve", "wait, what is this?"):
            with self.subTest(typed=typed):
                composer = self._composer([_item()])
                composer.buffer.insert_text(typed)
                event = _FakeEvent()
                composer._handle_enter(event)
                self.assertTrue(event.app.exited)
                self.assertEqual(event.app.result, typed)

    def test_card_without_an_id_cannot_resolve_but_typing_still_works(self):
        composer = self._composer([{"summary": "no id here", "args": {}}])
        event = _FakeEvent()
        composer._handle_enter(event)
        self.assertFalse(event.app.exited)
        self.assertFalse(composer.finished)
        self.assertEqual(composer.buffer.text, "")
        composer.buffer.insert_text("deny")
        event = _FakeEvent()
        composer._handle_enter(event)
        self.assertTrue(event.app.exited)
        self.assertEqual(event.app.result, "deny")

    def test_multiple_approvals_switch_with_up_down_and_reset_to_deny(self):
        first, second = _item(), _payment()
        composer = self._composer([first, second])
        self.assertIn("1 of 2", _card_text(composer._approval_lines()))
        self.assertIn("Up/Down approval", _card_text(composer._approval_lines()))
        self.assertIn("approve <id>", _card_text(composer._approval_lines()))

        composer._move_approval_focus(1)
        composer._move_approval_focus(1)
        self.assertEqual(composer.approval_focus, 2)
        self.assertTrue(composer._switch_approval(1))
        self.assertEqual(composer.approval_index, 1)
        self.assertEqual(composer.approval_focus, DEFAULT_FOCUS)
        text = _card_text(composer._approval_lines())
        self.assertIn("2 of 2", text)
        self.assertIn("confirm a purchase: Widget for $10", text)
        self.assertNotIn("Remove-Item", text)
        self.assertIn("▌ [D] Deny", text)

        self.assertFalse(composer._switch_approval(1))   # clamped at the end
        self.assertEqual(composer.approval_index, 1)
        self.assertTrue(composer._switch_approval(-1))
        self.assertEqual(composer.approval_index, 0)
        self.assertEqual(composer.approval_focus, DEFAULT_FOCUS)

        composer._switch_approval(1)
        event = _FakeEvent()
        composer._handle_enter(event)
        self.assertEqual(event.app.result, "deny pay-6")

    def test_details_state_is_remembered_per_request(self):
        first, second = _item(), _payment()
        composer = self._composer([first, second])
        composer._move_approval_focus(1)
        composer._move_approval_focus(1)
        composer._handle_enter(_FakeEvent())
        self.assertTrue(composer._approval_details_open())
        composer._switch_approval(1)
        self.assertFalse(composer._approval_details_open())
        composer._switch_approval(-1)
        self.assertTrue(composer._approval_details_open())

    def test_formatted_card_uses_theme_colors_without_background(self):
        composer = self._composer([_item()])
        ui = composer.ui
        formatted = composer._approval_formatted()
        texts = "".join(text for _style, text in formatted)
        self.assertIn("APPROVAL REQUIRED", texts)
        self.assertIn("▌ [D] Deny", texts)
        styles = [style for style, _text in formatted]
        for style in styles:
            self.assertNotIn("bg:", style)
            self.assertNotIn("background", style)
        self.assertIn("bold fg:" + ui.colors["accent"], styles)
        self.assertIn("bold fg:" + ui.colors["warn"], styles)
        self.assertIn("fg:" + ui.colors["warn"], styles)
        self.assertIn("fg:" + ui.colors["muted"], styles)
        self.assertEqual(texts.count("\n"), len(composer._approval_lines()) - 1)

    def test_typing_slash_opens_palette_but_keeps_the_card_until_resolved(self):
        composer = self._composer([_item()])
        composer.buffer.insert_text("/the")
        self.assertTrue(composer.visible())
        self.assertFalse(composer._approval_selectable())
        self.assertIn("APPROVAL REQUIRED", _card_text(composer._approval_lines()))
        composer._dismiss()
        self.assertFalse(composer.visible())
        self.assertIn("APPROVAL REQUIRED", _card_text(composer._approval_lines()))
        composer.buffer.document = cli_composer.Document("", 0)
        self.assertTrue(composer._approval_selectable())
        self.assertEqual(composer.approval_focus, DEFAULT_FOCUS)


_ANSI_ESCAPE = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\)|[()][A-Za-z0-9]|[@-_])"
)


def _visible(raw: str) -> str:
    """Terminal payload with ANSI control sequences removed for text checks."""
    return _ANSI_ESCAPE.sub("", raw)


async def _drive_virtual(pending, steps, *, width=80, rows=30):
    """Run Composer in a virtual terminal; ``steps`` are (keys, marker) pairs."""
    from prompt_toolkit.data_structures import Size
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import ColorDepth
    from prompt_toolkit.output.vt100 import Vt100_Output

    out = io.StringIO()
    terminal = Vt100_Output(
        out, lambda: Size(rows=rows, columns=width), term="xterm-256color",
        default_color_depth=ColorDepth.DEPTH_24_BIT, enable_cpr=False,
    )

    async def wait_for(predicate, task, message):
        for _ in range(200):
            if predicate():
                return
            if task.done():
                break
            await asyncio.sleep(0.02)
        raise AssertionError(message)

    with create_pipe_input() as pipe:
        composer = Composer(_make_ui(width), input=pipe, output=terminal, pending=pending)
        task = asyncio.ensure_future(composer.build_application().run_async())
        await wait_for(lambda: "APPROVAL REQUIRED" in _visible(out.getvalue()), task,
                       "the virtual terminal never painted the approval card")
        for keys, marker in steps:
            painted = len(out.getvalue())
            pipe.send_text(keys)
            if marker:
                await wait_for(
                    lambda: marker in _visible(out.getvalue()) and len(out.getvalue()) >= painted,
                    task, f"typing {keys!r} never painted {marker!r}",
                )
        result = await asyncio.wait_for(task, 3)
        return result, _visible(out.getvalue())


@unittest.skipUnless(_HAS_PTK, "prompt_toolkit and Rich are required")
class ComposerApprovalVirtualTerminalTests(unittest.TestCase):
    def test_untouched_card_enter_resolves_to_deny(self):
        result, raw = asyncio.run(_drive_virtual(
            [_item(created=time.time())], [("\r", None)]))
        self.assertEqual(result, "deny shell-5")
        self.assertIn("APPROVAL REQUIRED", raw)
        self.assertIn("Deny", raw)

    def test_right_enter_expands_details_and_two_lefts_then_enter_approves(self):
        result, raw = asyncio.run(_drive_virtual(
            [_item(created=time.time())],
            [("\x1b[C\r", "DETAILS"), ("\x1b[D\x1b[D\r", None)],
        ))
        self.assertEqual(result, "approve shell-5")
        self.assertIn("DETAILS", raw)
        self.assertIn("args.command", raw)
        self.assertIn("args.timeout", raw)

    def test_down_switches_between_pending_approvals_before_enter(self):
        result, raw = asyncio.run(_drive_virtual(
            [_item(created=time.time()), _payment(created=time.time())],
            [("\x1b[B", "Widget for $10"), ("\r", None)],
        ))
        self.assertEqual(result, "deny pay-6")
        self.assertIn("Widget for $10", raw)

    def test_typing_an_explicit_approval_command_still_resolves(self):
        result, raw = asyncio.run(_drive_virtual(
            [_item(created=time.time())],
            [("approve shell-5", "approve shell-5"), ("\r", None)],
        ))
        self.assertEqual(result, "approve shell-5")
        self.assertIn("APPROVAL REQUIRED", raw)


@unittest.skipUnless(_HAS_RICH, "Rich is optional")
class AgentApprovalFlowTests(unittest.TestCase):
    def setUp(self):
        approvals.reset()

    def tearDown(self):
        approvals.reset()

    def _agent(self):
        with patch("mcp_client.refresh", return_value={}):
            import agent
        return agent

    def test_invalid_id_does_not_reprint_the_card_and_typed_deny_resolves(self):
        agent = self._agent()
        ui = _make_ui(80)
        aid, _ = approvals.request_shell(r"Remove-Item example.txt")
        with patch.object(agent, "_ui", ui), patch.object(agent.tools, "browser_close"):
            self.assertIsNone(agent._handle_approval("deny wrong-1"))
            text = ui.console.export_text()
            self.assertIn("No pending approval 'wrong-1'.", text)
            self.assertNotIn("APPROVAL REQUIRED", text)
            self.assertEqual(len(approvals.pending()), 1)

            note = agent._handle_approval("deny " + aid)
            text = ui.console.export_text()
            self.assertIn("Denied: run_shell_command: Remove-Item example.txt", text)
            self.assertIn("Nothing was changed.", text)
            self.assertNotIn("APPROVAL REQUIRED", text)
            self.assertIn(f"deny {aid}", note)
            self.assertIn("result of", note)
            self.assertIn("Denied:", note)
            self.assertEqual(approvals.pending(), [])

    def test_approved_action_shows_progress_and_failures_stay_in_the_repl(self):
        agent = self._agent()
        ui = _make_ui(80)
        aid, _ = approvals.request_shell(r"Remove-Item example.txt")
        seen = {}

        def resolve(approval_id, approved):
            seen["state"] = ui._status["state"]
            seen["detail"] = ui._status["detail"]
            return True, f"Approved action result: removed {approval_id}"

        with patch.object(agent, "_ui", ui), \
             patch.object(agent.approvals, "resolve", side_effect=resolve):
            note = agent._handle_approval("approve " + aid)
        self.assertEqual(seen["state"], "working")
        self.assertIn(aid, seen["detail"])
        self.assertIn(f"approve {aid}", note)
        self.assertIn("removed " + aid, note)

        ui2 = _make_ui(80)
        with patch.object(agent, "_ui", ui2), \
             patch.object(agent.approvals, "resolve", side_effect=RuntimeError("boom")):
            self.assertIsNone(agent._handle_approval("approve " + aid))
        self.assertIn("Approval action failed: boom", ui2.console.export_text())

    def test_bare_or_missing_ids_wait_for_a_specific_choice(self):
        agent = self._agent()
        ui = _make_ui(80)
        with patch.object(agent, "_ui", ui):
            first, _ = approvals.request_shell(r"Remove-Item one.txt")
            second, _ = approvals.request_delete("delete_file", {"path": r"C:\tmp\x"})
            self.assertIsNone(agent._handle_approval("deny"))
            self.assertIn("Specify an action ID.", ui.console.export_text())
            self.assertEqual(len(approvals.pending()), 2)

            with patch.object(agent.approvals, "resolve", return_value=(True, "Approved action result: ok")) as resolve:
                note = agent._handle_approval("approve " + second)
                resolve.assert_called_once_with(second, True)
            self.assertIn(f"approve {second}", note)
            self.assertIn("Approved action result: ok", note)

    def test_main_shows_the_card_through_prompt_and_typed_deny_still_works(self):
        agent = self._agent()
        from harness.state import StateStore

        ui = _make_ui(80)
        aid, _ = approvals.request_shell(r"Remove-Item example.txt")
        turn = type("Turn", (), {
            "status": "ok", "text": "Understood, I did not delete it.", "messages": [],
            "active_category": None, "tool_calls": 1,
        })()
        with patch.object(agent, "_ui", ui), patch.object(agent, "_HAS_MSVCRT", False), \
             patch.object(agent, "_run_turn", return_value=turn) as run_turn, \
             patch.object(agent, "_context_window", return_value=10000), \
             patch.object(agent, "_active_model_endpoint", return_value=("bonsai", "http://localhost")), \
             patch.object(agent, "_trace") as trace, patch.object(agent.tools, "browser_close"), \
             patch("builtins.input", side_effect=["deny " + aid, "exit"]), \
             patch.object(ui, "prompt", wraps=ui.prompt) as prompt:
            trace.return_value.enabled = False
            with tempfile.TemporaryDirectory(dir=Path.cwd(), ignore_cleanup_errors=True) as folder:
                agent.main(StateStore(Path(folder) / "test.sqlite3"))

        self.assertEqual(len(prompt.call_args_list), 2)
        first_pending = prompt.call_args_list[0].kwargs["pending"]
        self.assertEqual([item["id"] for item in first_pending], [aid])
        self.assertEqual(prompt.call_args_list[1].kwargs["pending"], [])
        self.assertEqual(run_turn.call_args.args[0].count("result of"), 1)

        text = ui.console.export_text()
        self.assertEqual(text.count("APPROVAL REQUIRED"), 1)
        self.assertIn(aid, text)
        self.assertIn("approve " + aid, text)
        self.assertIn("deny " + aid, text)
        self.assertIn("ATTENTION", text)
        self.assertIn("Denied:", text)
        self.assertLess(text.index("ATTENTION"), text.index("APPROVAL REQUIRED"))
        self.assertLess(text.index("APPROVAL REQUIRED"), text.index("Denied:"))
        self.assertEqual(approvals.pending(), [])


if __name__ == "__main__":
    unittest.main()
