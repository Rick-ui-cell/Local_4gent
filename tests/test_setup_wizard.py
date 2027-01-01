"""Tests for the Windows one-click installer helpers (setup_wizard.py)."""
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch
import venv

import setup_wizard as sw

REPO_ROOT = Path(__file__).resolve().parent.parent


def provider_number(slug):
    wanted = None if slug == "skip" else slug
    return next(number for number, provider, _env, _label in sw.PROVIDERS if provider == wanted)


EXAMPLE_ENV = """# Local_4gent environment example
LOCAL_4GENT_PROVIDER=local
LLM_BASE_URL=http://127.0.0.1:8080/v1
# Cloud keys
GROQ_API_KEY=
DEEPSEEK_API_KEY=
SARVAM_API_KEY=
GEMINI_API_KEY=
OPENAI_API_KEY=
ANTHROPIC_API_KEY=
DASHSCOPE_API_KEY=
"""


class FakeRunner:
    def __init__(self, returncode=0):
        self.returncode = returncode
        self.calls = []

    def __call__(self, command, cwd=None):
        self.calls.append((list(command), cwd))
        return SimpleNamespace(returncode=self.returncode)


class EnvTextTests(unittest.TestCase):
    def test_update_replaces_active_keys_and_preserves_everything_else(self):
        text = (
            "# keep this comment\r\n"
            "LOCAL_4GENT_PROVIDER=local\r\n"
            "GROQ_API_KEY=\r\n"
            "OTHER_SETTING=keep-me\r\n"
            "GROQ_API_KEY=duplicate\r\n"
        )
        updated = sw.update_env_values(text, {
            "LOCAL_4GENT_PROVIDER": "groq",
            "GROQ_API_KEY": "secret-value",
        })
        lines = updated.splitlines()
        self.assertIn("# keep this comment", lines)
        self.assertIn("LOCAL_4GENT_PROVIDER=groq", lines)
        self.assertIn("GROQ_API_KEY=secret-value", lines)
        self.assertIn("OTHER_SETTING=keep-me", lines)
        self.assertEqual(sum(line.startswith("GROQ_API_KEY=") for line in lines), 1)
        self.assertNotIn("duplicate", updated)

    def test_update_appends_missing_keys(self):
        updated = sw.update_env_values("LOCAL_4GENT_PROVIDER=local\n", {"GEMINI_API_KEY": "abc"})
        self.assertEqual(updated, "LOCAL_4GENT_PROVIDER=local\nGEMINI_API_KEY=abc\n")

    def test_update_rejects_multiline_values_and_bad_keys(self):
        with self.assertRaises(ValueError):
            sw.update_env_values("A=1\n", {"GROQ_API_KEY": "line1\nline2"})
        with self.assertRaises(ValueError):
            sw.update_env_values("A=1\n", {"BAD KEY": "value"})

    def test_repository_example_has_active_lines_for_wizard_choices(self):
        text = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
        for key in ("LOCAL_4GENT_PROVIDER", "GROQ_API_KEY", "DEEPSEEK_API_KEY",
                    "SARVAM_API_KEY", "GEMINI_API_KEY", "OPENAI_API_KEY",
                    "ANTHROPIC_API_KEY", "DASHSCOPE_API_KEY"):
            self.assertRegex(text, rf"(?m)^{key}=")


class ConfigureProviderTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / ".env.example").write_text(EXAMPLE_ENV, encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def test_first_run_cloud_choice_saves_key_only_to_env(self):
        prompts, secrets, out = [], [], []
        status = sw.configure_provider(
            self.root,
            interactive=True,
            input_fn=lambda prompt: prompts.append(prompt) or provider_number("openai"),
            getpass_fn=lambda prompt: secrets.append(prompt) or "placeholder-openai-key",
            out=out.append,
        )
        self.assertEqual(status, "created")
        env_text = (self.root / ".env").read_text(encoding="utf-8")
        self.assertIn("LOCAL_4GENT_PROVIDER=openai", env_text)
        self.assertIn("OPENAI_API_KEY=placeholder-openai-key", env_text)
        self.assertTrue(prompts and "Choose 1-" in prompts[0])
        self.assertTrue(secrets and "hidden" in secrets[0])
        self.assertNotIn("placeholder-openai-key", "\n".join(out))

    def test_menu_omits_groq(self):
        self.assertNotIn("groq", [provider for _n, provider, _e, _l in sw.PROVIDERS])
        out = []
        sw._prompt_provider(lambda _p: "6", lambda _p: "placeholder-key", out.append)
        menu = "\n".join(
            line for line in out if line.strip().startswith(tuple(str(i) for i in range(10)))
            or line.strip().startswith("1")
        )
        self.assertNotIn("Groq", menu)

    def test_first_run_local_choice_needs_no_key(self):
        def unexpected_key(_prompt):
            raise AssertionError("local provider should not ask for an API key")

        out = []
        status = sw.configure_provider(
            self.root, interactive=True,
            input_fn=lambda _prompt: provider_number("local"),
            getpass_fn=unexpected_key, out=out.append,
        )
        self.assertEqual(status, "created")
        env_text = (self.root / ".env").read_text(encoding="utf-8")
        self.assertIn("LOCAL_4GENT_PROVIDER=local", env_text)
        self.assertTrue(any("local model server" in line for line in out))

    def test_invalid_menu_choice_reprompts_then_accepts(self):
        answers = iter(["99", provider_number("deepseek")])
        keys = []
        out = []
        status = sw.configure_provider(
            self.root, interactive=True,
            input_fn=lambda _prompt: next(answers),
            getpass_fn=lambda _prompt: keys.append("ds-key") or "ds-key",
            out=out.append,
        )
        self.assertEqual(status, "created")
        self.assertTrue(any(f"number from 1 to {len(sw.PROVIDERS)}" in line for line in out))
        env_text = (self.root / ".env").read_text(encoding="utf-8")
        self.assertIn("LOCAL_4GENT_PROVIDER=deepseek", env_text)
        self.assertIn("DEEPSEEK_API_KEY=ds-key", env_text)

    def test_skip_choice_creates_default_env(self):
        status = sw.configure_provider(
            self.root, interactive=True,
            input_fn=lambda _prompt: provider_number("skip"),
            getpass_fn=lambda _prompt: self.fail("skip should not ask for a key"),
            out=lambda _line: None,
        )
        self.assertEqual(status, "created-default")
        env_text = (self.root / ".env").read_text(encoding="utf-8")
        self.assertIn("LOCAL_4GENT_PROVIDER=local", env_text)

    def test_existing_env_is_never_modified_without_force(self):
        original = "LOCAL_4GENT_PROVIDER=groq\nGROQ_API_KEY=keep-my-key\n"
        (self.root / ".env").write_text(original, encoding="utf-8")
        out = []
        status = sw.configure_provider(
            self.root, interactive=True,
            input_fn=lambda _prompt: self.fail("existing .env must not prompt"),
            getpass_fn=lambda _prompt: self.fail("existing .env must not prompt"),
            out=out.append,
        )
        self.assertEqual(status, "existing")
        self.assertEqual((self.root / ".env").read_text(encoding="utf-8"), original)
        self.assertEqual(out, [])

    def test_force_updates_selected_provider_and_preserves_other_keys(self):
        original = (
            "# my settings\n"
            "LOCAL_4GENT_PROVIDER=groq\n"
            "GROQ_API_KEY=keep-groq\n"
            "OPENAI_API_KEY=keep-openai\n"
            "LOCAL_4GENT_THEME=ember\n"
        )
        (self.root / ".env").write_text(original, encoding="utf-8")
        out = []
        status = sw.configure_provider(
            self.root, force=True, interactive=True,
            input_fn=lambda _prompt: provider_number("sarvam"),
            getpass_fn=lambda _prompt: "sarvam-new-key",
            out=out.append,
        )
        self.assertEqual(status, "updated")
        updated = (self.root / ".env").read_text(encoding="utf-8")
        self.assertIn("LOCAL_4GENT_PROVIDER=sarvam", updated)
        self.assertIn("SARVAM_API_KEY=sarvam-new-key", updated)
        self.assertIn("GROQ_API_KEY=keep-groq", updated)
        self.assertIn("OPENAI_API_KEY=keep-openai", updated)
        self.assertIn("LOCAL_4GENT_THEME=ember", updated)
        self.assertIn("# my settings", updated)
        self.assertNotIn("sarvam-new-key", "\n".join(out))

    def test_blank_keys_leave_existing_env_unchanged(self):
        original = "LOCAL_4GENT_PROVIDER=groq\nGROQ_API_KEY=keep-groq\n"
        (self.root / ".env").write_text(original, encoding="utf-8")
        keys = iter(["", "", ""])
        out = []
        status = sw.configure_provider(
            self.root, force=True, interactive=True,
            input_fn=lambda _prompt: provider_number("openai"),
            getpass_fn=lambda _prompt: next(keys),
            out=out.append,
        )
        self.assertEqual(status, "skipped")
        self.assertEqual((self.root / ".env").read_text(encoding="utf-8"), original)
        self.assertTrue(any("No key entered" in line for line in out))

    def test_key_with_whitespace_is_rejected_and_reprompted(self):
        keys = iter(["bad key", "good-key"])
        out = []
        status = sw.configure_provider(
            self.root, interactive=True,
            input_fn=lambda _prompt: provider_number("openai"),
            getpass_fn=lambda _prompt: next(keys),
            out=out.append,
        )
        self.assertEqual(status, "created")
        env_text = (self.root / ".env").read_text(encoding="utf-8")
        self.assertIn("OPENAI_API_KEY=good-key", env_text)
        self.assertNotIn("bad key", env_text)
        self.assertTrue(any("whitespace" in line for line in out))

    def test_noninteractive_first_run_creates_default_env(self):
        out = []
        status = sw.configure_provider(self.root, interactive=False, out=out.append)
        self.assertEqual(status, "created-default")
        env_text = (self.root / ".env").read_text(encoding="utf-8")
        self.assertIn("LOCAL_4GENT_PROVIDER=local", env_text)
        self.assertTrue(any("default .env" in line for line in out))

    def test_force_noninteractive_leaves_existing_env_unchanged(self):
        original = "LOCAL_4GENT_PROVIDER=groq\n"
        (self.root / ".env").write_text(original, encoding="utf-8")
        out = []
        status = sw.configure_provider(self.root, force=True, interactive=False, out=out.append)
        self.assertEqual(status, "skipped")
        self.assertEqual((self.root / ".env").read_text(encoding="utf-8"), original)

    def test_missing_example_is_a_clear_setup_error(self):
        (self.root / ".env.example").unlink()
        with self.assertRaises(sw.SetupError) as caught:
            sw.configure_provider(self.root, interactive=False, out=lambda _line: None)
        self.assertIn(".env.example", str(caught.exception))


class HiddenInputTests(unittest.TestCase):
    def run_hidden(self, keys, clipboard=()):
        key_source = iter(keys)
        clipboard_source = iter(clipboard)
        out = []
        result = sw._read_hidden_line(
            "Key: ",
            read_key=lambda: next(key_source),
            clipboard_reader=lambda: next(clipboard_source),
            write=out.append,
        )
        return result, "".join(out)

    def test_typed_key_is_masked_and_backspace_edits(self):
        result, out = self.run_hidden(["s", "e", "c", "r", "e", "t", "\x08", "\x08", "x", "y", "\r"])
        self.assertEqual(result, "secrxy")
        self.assertTrue(out.startswith("Key: "))
        self.assertIn("******", out)
        self.assertIn("\b \b", out)
        self.assertNotIn("secret", out)
        self.assertNotIn("secrxy", out)
        self.assertTrue(out.endswith("\n"))

    def test_ctrl_v_pastes_trimmed_clipboard_masked(self):
        secret = "placeholder-key"
        result, out = self.run_hidden(["\x16", "\r"], clipboard=[f"  {secret}\r\n"])
        self.assertEqual(result, secret)
        self.assertIn("*" * len(secret), out)
        self.assertNotIn(secret, out)

    def test_multiline_clipboard_is_rejected_then_single_line_accepted(self):
        result, out = self.run_hidden(
            ["\x16", "\x16", "\r"],
            clipboard=["line1\nline2", "  good-key\n"],
        )
        self.assertEqual(result, "good-key")
        self.assertIn("multiple lines", out)
        self.assertNotIn("good-key", out)

    def test_empty_clipboard_hint_then_manual_typing(self):
        result, out = self.run_hidden(["\x16", "a", "b", "\r"], clipboard=["   "])
        self.assertEqual(result, "ab")
        self.assertIn("clipboard empty", out)

    def test_control_characters_in_pasted_text_are_dropped(self):
        result, out = self.run_hidden(["\x16", "\r"], clipboard=["ab\x07cd\t\n"])
        self.assertEqual(result, "abcd")
        self.assertIn("****", out)

    def test_ctrl_u_clears_hidden_buffer(self):
        result, out = self.run_hidden(["a", "b", "\x15", "c", "\r"])
        self.assertEqual(result, "c")
        self.assertIn("\b \b\b \b", out)

    def test_ctrl_c_cancels_setup(self):
        with self.assertRaises(KeyboardInterrupt):
            self.run_hidden(["a", "\x03"])

    def test_blank_enter_returns_empty_key(self):
        result, out = self.run_hidden(["\r"])
        self.assertEqual(result, "")
        self.assertTrue(out.endswith("\n"))

    def test_windows_read_key_discards_special_key_prefix(self):
        presses = iter(["\xe0", "H", "a"])
        fake_msvcrt = SimpleNamespace(getwch=lambda: next(presses))
        with patch.dict(sys.modules, {"msvcrt": fake_msvcrt}):
            self.assertEqual(sw._windows_read_key(), "")
            self.assertEqual(sw._windows_read_key(), "a")

    @unittest.skipUnless(os.name == "nt", "Windows console paste uses msvcrt")
    def test_interactive_windows_setup_accepts_pasted_key(self):
        secret = "pasted-placeholder-key"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".env.example").write_text(EXAMPLE_ENV, encoding="utf-8")
            presses = iter(["\x16", "\r"])
            captured = io.StringIO()
            out = []
            with patch.object(sw, "_windows_read_key", lambda: next(presses)), \
                    patch.object(sw, "_read_windows_clipboard_text", return_value=secret + "\r\n"), \
                    contextlib.redirect_stdout(captured):
                status = sw.configure_provider(
                    root, interactive=True,
                    input_fn=lambda _prompt: provider_number("openai"), out=out.append,
                )
            self.assertEqual(status, "created")
            env_text = (root / ".env").read_text(encoding="utf-8")
            self.assertIn(f"OPENAI_API_KEY={secret}", env_text)
            displayed = captured.getvalue() + "\n".join(out)
            self.assertNotIn(secret, displayed)
            self.assertIn("*" * len(secret), displayed)


class RequirementsTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "requirements.txt").write_text("rich\n", encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    @staticmethod
    def all_missing(names):
        return list(names)

    def test_installs_once_and_again_when_requirements_change(self):
        runner = FakeRunner()
        out = []
        self.assertEqual(
            sw.ensure_requirements(
                self.root, python_exe=sys.executable, runner=runner,
                missing_checker=self.all_missing, out=out.append,
            ),
            "installed",
        )
        self.assertEqual(len(runner.calls), 1)
        command, cwd = runner.calls[0]
        self.assertEqual(command[:5], [sys.executable, "-m", "pip", "install", "--disable-pip-version-check"])
        self.assertIn("-r", command)
        self.assertEqual(Path(cwd), self.root)
        marker = self.root / ".venv" / sw.MARKER_NAME
        saved = json.loads(marker.read_text(encoding="utf-8"))
        self.assertIn("requirements_sha256", saved)
        self.assertTrue(any("Installing Python dependencies" in line for line in out))
        self.assertTrue(any(str(self.root / ".venv") in line for line in out))

        out2 = []
        self.assertEqual(
            sw.ensure_requirements(
                self.root, python_exe=sys.executable, runner=runner,
                missing_checker=self.all_missing, out=out2.append,
            ),
            "up-to-date",
        )
        self.assertEqual(len(runner.calls), 1)
        self.assertEqual(out2, [])

        (self.root / "requirements.txt").write_text("rich\nplaywright\n", encoding="utf-8")
        self.assertEqual(
            sw.ensure_requirements(
                self.root, python_exe=sys.executable, runner=runner,
                missing_checker=self.all_missing, out=lambda _line: None,
            ),
            "installed",
        )
        self.assertEqual(len(runner.calls), 2)

    def test_existing_packages_without_marker_skip_pip_and_write_marker(self):
        runner = FakeRunner()
        out = []
        status = sw.ensure_requirements(
            self.root, python_exe=sys.executable, runner=runner,
            missing_checker=lambda names: [], out=out.append,
        )
        self.assertEqual(status, "already-installed")
        self.assertEqual(runner.calls, [])
        marker = self.root / ".venv" / sw.MARKER_NAME
        self.assertTrue(marker.is_file())
        self.assertIn("requirements_sha256", json.loads(marker.read_text(encoding="utf-8")))
        self.assertTrue(any("already installed" in line for line in out))
        self.assertTrue(any(str(self.root / ".venv") in line for line in out))

        out2 = []
        self.assertEqual(
            sw.ensure_requirements(
                self.root, python_exe=sys.executable, runner=runner,
                missing_checker=lambda names: self.fail("marker should be checked first"),
                out=out2.append,
            ),
            "up-to-date",
        )
        self.assertEqual(runner.calls, [])
        self.assertEqual(out2, [])

    def test_missing_package_triggers_pip_install(self):
        runner = FakeRunner()
        checked = []
        out = []
        status = sw.ensure_requirements(
            self.root, python_exe=sys.executable, runner=runner,
            missing_checker=lambda names: checked.append(list(names)) or ["rich"],
            out=out.append,
        )
        self.assertEqual(status, "installed")
        self.assertEqual(checked, [["rich"]])
        self.assertEqual(len(runner.calls), 1)

    def test_changed_requirements_force_pip_even_if_packages_present(self):
        marker = self.root / ".venv" / sw.MARKER_NAME
        marker.parent.mkdir(parents=True)
        marker.write_text(json.dumps({"requirements_sha256": "old-hash"}), encoding="utf-8")
        runner = FakeRunner()
        status = sw.ensure_requirements(
            self.root, python_exe=sys.executable, runner=runner,
            missing_checker=lambda names: [], out=lambda _line: None,
        )
        self.assertEqual(status, "installed")
        self.assertEqual(len(runner.calls), 1)
        self.assertNotEqual(json.loads(marker.read_text(encoding="utf-8"))["requirements_sha256"], "old-hash")

    def test_requirement_names_parser(self):
        requirements = self.root / "requirements.txt"
        requirements.write_text(
            "# comment\n"
            "rich\n"
            "prompt_toolkit>=3.0\n"
            "Pillow[extra]==10.0 ; python_version >= '3.11'\n"
            "-r other.txt\n"
            "package-name @ https://example.invalid/pkg.whl\n"
            "rich\n",
            encoding="utf-8",
        )
        self.assertEqual(
            sw._requirement_names(requirements),
            ["rich", "prompt_toolkit", "Pillow", "package-name"],
        )

    def test_failed_install_raises_and_does_not_write_marker(self):
        runner = FakeRunner(returncode=2)
        with self.assertRaises(sw.SetupError) as caught:
            sw.ensure_requirements(
                self.root, python_exe=sys.executable, runner=runner,
                missing_checker=self.all_missing, out=lambda _line: None,
            )
        self.assertIn("exit code 2", str(caught.exception))
        self.assertFalse((self.root / ".venv" / sw.MARKER_NAME).exists())

    def test_skip_does_not_run_pip(self):
        runner = FakeRunner()
        self.assertEqual(
            sw.ensure_requirements(self.root, python_exe=sys.executable, skip=True, runner=runner),
            "skipped",
        )
        self.assertEqual(runner.calls, [])

    def test_missing_requirements_file_is_a_clear_error(self):
        (self.root / "requirements.txt").unlink()
        with self.assertRaises(sw.SetupError) as caught:
            sw.ensure_requirements(self.root, runner=FakeRunner(), out=lambda _line: None)
        self.assertIn("requirements.txt", str(caught.exception))


class ShimBuildTests(unittest.TestCase):
    def test_ascii_shim_forwards_arguments_and_exit_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "Local_4gent"
            shim = sw.build_l4g_shim(root)
            self.assertTrue(shim.startswith("@echo off\r\n" + sw.SHIM_MARKER + "\r\n"))
            self.assertNotIn("chcp", shim)
            self.assertIn(f'set "L4G_HOME={root.resolve()}"', shim)
            self.assertIn('"%L4G_HOME%\\.venv\\Scripts\\python.exe" "%L4G_HOME%\\agent.py" %*', shim)
            self.assertIn('set "L4G_EXIT=%ERRORLEVEL%"', shim)
            self.assertTrue(shim.endswith("exit /b %L4G_EXIT%\r\n"))

    def test_shim_uses_utf8_console_for_non_ascii_project_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "Jos\u00e9"
            shim = sw.build_l4g_shim(root)
            lines = shim.splitlines()
            self.assertEqual(lines[0], "@echo off")
            self.assertEqual(lines[1], sw.SHIM_MARKER)
            self.assertEqual(lines[2], "chcp 65001 >nul")
            self.assertIn("Jos\u00e9", lines[4])
            self.assertTrue(lines[4].startswith('set "L4G_HOME='))

    def test_shim_escapes_percent_signs_in_project_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "A %TEMP% B & C"
            shim = sw.build_l4g_shim(root)
            self.assertIn("%%TEMP%%", shim)
            self.assertNotIn("A %TEMP% B", shim)


class PathTests(unittest.TestCase):
    def test_adds_to_empty_path(self):
        updated, changed = sw.add_path_entry("", r"C:\Tools\L4G")
        self.assertTrue(changed)
        self.assertEqual(updated, r"C:\Tools\L4G")

    def test_appends_missing_entry_and_preserves_existing(self):
        original = r"C:\Windows;C:\Program Files\Git\cmd"
        updated, changed = sw.add_path_entry(original, r"C:\Tools\L4G")
        self.assertTrue(changed)
        self.assertEqual(updated, original + r";C:\Tools\L4G")

    def test_duplicate_check_is_case_and_slash_insensitive(self):
        for original in (
            r"C:\Windows;C:\Tools\L4G",
            r"C:\Windows;c:\tools\l4g\\",
            r'C:\Windows;"C:\Tools\L4G"',
        ):
            with self.subTest(original=original):
                updated, changed = sw.add_path_entry(original, r"C:\Tools\L4G")
                self.assertFalse(changed)
                self.assertEqual(updated, original)

    def test_remove_path_entry_removes_matching_entries_and_preserves_others(self):
        for original in (
            r"C:\Tools\L4G;C:\Windows",
            r"C:\Windows;c:\tools\l4g\\",
            r'C:\Windows;"C:\Tools\L4G"',
            r"C:\Tools\L4G;C:\Windows;C:\Tools\L4G",
        ):
            with self.subTest(original=original):
                updated, changed = sw.remove_path_entry(original, r"C:\Tools\L4G")
                self.assertTrue(changed)
                self.assertEqual(updated, r"C:\Windows")

    def test_remove_path_entry_no_match_and_only_entry(self):
        original = r"C:\Windows;C:\Program Files\Git\cmd"
        updated, changed = sw.remove_path_entry(original, r"C:\Tools\L4G")
        self.assertFalse(changed)
        self.assertEqual(updated, original)

        updated, changed = sw.remove_path_entry(r"C:\Tools\L4G", r"C:\Tools\L4G")
        self.assertTrue(changed)
        self.assertEqual(updated, "")


class InstallShimTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.project = self.base / "Local_4gent"
        self.project.mkdir()
        (self.project / "agent.py").write_text("print('ok')\n", encoding="utf-8")
        self.bin_dir = self.base / "LocalAppData" / "Local_4gent" / "bin"

    def tearDown(self):
        self._tmp.cleanup()

    def make_path_io(self, initial=r"C:\Windows"):
        state = {"path": initial, "writes": []}

        def read_path():
            return state["path"]

        def write_path(value):
            state["path"] = value
            state["writes"].append(value)

        return state, read_path, write_path

    def test_creates_shim_adds_path_once_and_is_quiet_later(self):
        state, read_path, write_path = self.make_path_io()
        out = []
        first = sw.install_l4g_shim(
            self.project, bin_dir=self.bin_dir, read_path=read_path, write_path=write_path,
            detect_conflict=False, out=out.append,
        )
        self.assertTrue(first.installed)
        self.assertTrue(first.changed)
        self.assertTrue(first.path_added)
        self.assertFalse(first.path_already_present)
        shim_path = self.bin_dir / "l4g.cmd"
        self.assertEqual(first.shim_path, shim_path)
        content = shim_path.read_text(encoding="utf-8")
        self.assertIn(sw.SHIM_MARKER, content.splitlines()[1])
        self.assertIn(str(self.project.resolve()), content)
        self.assertEqual(len(state["writes"]), 1)
        self.assertEqual(state["path"], r"C:\Windows;" + str(self.bin_dir))
        self.assertTrue(any("Installed the l4g command" in line for line in out))
        self.assertTrue(any("Open a NEW terminal" in line for line in out))

        out2 = []
        second = sw.install_l4g_shim(
            self.project, bin_dir=self.bin_dir, read_path=read_path, write_path=write_path,
            detect_conflict=False, out=out2.append,
        )
        self.assertTrue(second.installed)
        self.assertFalse(second.changed)
        self.assertFalse(second.path_added)
        self.assertTrue(second.path_already_present)
        self.assertEqual(len(state["writes"]), 1)
        self.assertEqual(out2, [])

    def test_refreshes_shim_when_project_path_changes(self):
        state, read_path, write_path = self.make_path_io()
        sw.install_l4g_shim(
            self.project, bin_dir=self.bin_dir, read_path=read_path, write_path=write_path,
            detect_conflict=False, out=lambda _line: None,
        )
        moved = self.base / "Moved_4gent"
        moved.mkdir()
        (moved / "agent.py").write_text("print('ok')\n", encoding="utf-8")
        out = []
        result = sw.install_l4g_shim(
            moved, bin_dir=self.bin_dir, read_path=read_path, write_path=write_path,
            detect_conflict=False, out=out.append,
        )
        self.assertTrue(result.changed)
        self.assertFalse(result.path_added)
        self.assertTrue(result.path_already_present)
        content = (self.bin_dir / "l4g.cmd").read_text(encoding="utf-8")
        self.assertIn(str(moved.resolve()), content)
        self.assertTrue(any("already on your PATH" in line for line in out))

    def test_does_not_overwrite_unrelated_l4g_file(self):
        self.bin_dir.mkdir(parents=True)
        shim_path = self.bin_dir / "l4g.cmd"
        shim_path.write_text("@echo off\r\necho my own command\r\n", encoding="utf-8", newline="")

        def fail_io(_value=None):
            raise AssertionError("PATH must not be changed when the shim file conflicts")

        out = []
        result = sw.install_l4g_shim(
            self.project, bin_dir=self.bin_dir, read_path=fail_io, write_path=fail_io,
            detect_conflict=False, out=out.append,
        )
        self.assertFalse(result.installed)
        self.assertIn("left unchanged", result.warning)
        self.assertEqual(shim_path.read_bytes(), b"@echo off\r\necho my own command\r\n")
        self.assertTrue(any("WARNING" in line for line in out))

    def test_path_update_failure_keeps_shim_and_warns(self):
        state, read_path, _write_path = self.make_path_io()

        def failing_write(_value):
            raise OSError("access denied")

        out = []
        result = sw.install_l4g_shim(
            self.project, bin_dir=self.bin_dir, read_path=read_path, write_path=failing_write,
            detect_conflict=False, out=out.append,
        )
        self.assertTrue(result.installed)
        self.assertTrue(result.changed)
        self.assertFalse(result.path_added)
        self.assertIn("access denied", result.warning)
        self.assertTrue((self.bin_dir / "l4g.cmd").is_file())
        self.assertTrue(any("WARNING" in line for line in out))
        self.assertTrue(any("run it directly" in line for line in out))

    def test_warns_when_another_l4g_command_exists(self):
        state, read_path, write_path = self.make_path_io(r"C:\Windows")
        other = self.base / "OtherTools"
        other.mkdir()
        (other / "l4g.cmd").write_text("@echo off\r\necho other\r\n", encoding="utf-8")
        out = []
        with patch.dict(os.environ, {"PATH": str(other)}):
            result = sw.install_l4g_shim(
                self.project, bin_dir=self.bin_dir, read_path=read_path, write_path=write_path,
                detect_conflict=True, out=out.append,
            )
        self.assertTrue(result.installed)
        self.assertEqual(result.conflict, str(other / "l4g.cmd"))
        self.assertTrue(any("Another l4g command" in line for line in out))

        out2 = []
        with patch.dict(os.environ, {"PATH": str(other)}):
            second = sw.install_l4g_shim(
                self.project, bin_dir=self.bin_dir, read_path=read_path, write_path=write_path,
                detect_conflict=True, out=out2.append,
            )
        self.assertTrue(second.installed)
        self.assertEqual(second.conflict, str(other / "l4g.cmd"))
        self.assertEqual(out2, [])


class UninstallTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.project = self.base / "Local_4gent"
        self.project.mkdir()
        (self.project / "agent.py").write_text("print('ok')\n", encoding="utf-8")
        (self.project / "notes.txt").write_text("keep me\n", encoding="utf-8")
        self.venv = self.project / ".venv"
        (self.venv / "Scripts").mkdir(parents=True)
        (self.venv / "Scripts" / "python.exe").write_bytes(b"fake")
        self.bin_dir = self.base / "LocalAppData" / "Local_4gent" / "bin"
        self.bin_dir.mkdir(parents=True)
        self.shim = self.bin_dir / "l4g.cmd"
        self.shim.write_text(sw.build_l4g_shim(self.project), encoding="utf-8", newline="")
        self.path_state = {"path": r"C:\Windows;" + str(self.bin_dir), "writes": []}
        (self.project / ".env").write_text(
            "LOCAL_4GENT_PROVIDER=groq\nGROQ_API_KEY=placeholder-secret-value\n",
            encoding="utf-8",
        )
        (self.project / "state").mkdir()
        (self.project / "state" / "local_4gent.sqlite3").write_text("fake db", encoding="utf-8")
        (self.project / "browser_profile").mkdir()
        (self.project / "browser_profile" / "cookie").write_text("fake cookie", encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def read_path(self):
        return self.path_state["path"]

    def write_path(self, value):
        self.path_state["path"] = value
        self.path_state["writes"].append(value)

    def run_uninstall(self, answers=(), **kwargs):
        source = iter(answers)
        out = []
        options = {
            "bin_dir": self.bin_dir,
            "read_path": self.read_path,
            "write_path": self.write_path,
            "interactive": True,
            "out": out.append,
        }
        options.update(kwargs)
        if "input_fn" not in options:
            options["input_fn"] = lambda _prompt: next(source)
        result = sw.uninstall(self.project, **options)
        return result, out

    def test_removes_shim_path_venv_and_keeps_data_by_default(self):
        result, out = self.run_uninstall(["", "yes"])
        self.assertTrue(result.shim_removed)
        self.assertTrue(result.path_changed)
        self.assertTrue(result.venv_removed)
        self.assertFalse(result.data_removed)
        self.assertEqual(result.warnings, [])
        self.assertFalse(self.shim.exists())
        self.assertFalse(self.venv.exists())
        self.assertFalse(self.bin_dir.exists())
        self.assertFalse(self.bin_dir.parent.exists())
        self.assertEqual(self.path_state["path"], r"C:\Windows")
        self.assertEqual(self.path_state["writes"], [r"C:\Windows"])
        self.assertTrue((self.project / ".env").is_file())
        self.assertTrue((self.project / "state" / "local_4gent.sqlite3").is_file())
        self.assertTrue((self.project / "browser_profile" / "cookie").is_file())
        self.assertTrue((self.project / "notes.txt").is_file())
        displayed = "\n".join(out)
        self.assertNotIn("placeholder-secret-value", displayed)
        self.assertIn("Keeping local data.", displayed)
        self.assertIn("The project folder was not deleted", displayed)

    def test_keeps_venv_when_answered_no_and_deletes_data_after_delete(self):
        for name in ("chrome_profile", "screenshots", "traces"):
            (self.project / name).mkdir()
            (self.project / name / "item.txt").write_text("fake", encoding="utf-8")
        (self.project / "memory_store.json").write_text("{}", encoding="utf-8")
        result, out = self.run_uninstall(["no", "  delete  "])
        self.assertTrue(result.shim_removed)
        self.assertFalse(result.venv_removed)
        self.assertTrue(result.data_removed)
        self.assertTrue(self.venv.is_dir())
        for name in (".env", "state", "browser_profile", "chrome_profile",
                     "screenshots", "traces", "memory_store.json"):
            self.assertFalse((self.project / name).exists(), name)
        self.assertTrue((self.project / "notes.txt").is_file())
        self.assertTrue((self.project / "agent.py").is_file())
        self.assertNotIn("placeholder-secret-value", "\n".join(out))

    def test_data_is_kept_unless_exact_delete_is_typed(self):
        result, out = self.run_uninstall(["n", "delete now"])
        self.assertFalse(result.data_removed)
        self.assertTrue((self.project / ".env").is_file())
        self.assertTrue((self.project / "state").is_dir())
        self.assertIn("Keeping local data.", out)

    def test_cancel_on_eof_changes_nothing(self):
        def closed_input(_prompt):
            raise EOFError

        result, out = self.run_uninstall(input_fn=closed_input)
        self.assertTrue(result.cancelled)
        self.assertTrue(self.shim.is_file())
        self.assertEqual(self.path_state["path"], r"C:\Windows;" + str(self.bin_dir))
        self.assertEqual(self.path_state["writes"], [])
        self.assertTrue(self.venv.is_dir())
        self.assertTrue((self.project / ".env").is_file())
        self.assertIn("Uninstall cancelled. Nothing was changed.", out)

    def test_invalid_yes_no_answer_reprompts(self):
        result, out = self.run_uninstall(["maybe", "n", ""])
        self.assertFalse(result.venv_removed)
        self.assertTrue(self.venv.is_dir())
        self.assertIn("Please answer y or n.", out)

    def test_unrelated_l4g_file_is_left_unchanged_and_warns(self):
        original = b"@echo off\r\necho my own command\r\n"
        self.shim.write_bytes(original)
        result, out = self.run_uninstall(["n", ""])
        self.assertFalse(result.shim_removed)
        self.assertEqual(result.shim_left_unchanged, str(self.shim))
        self.assertEqual(self.shim.read_bytes(), original)
        self.assertTrue(result.path_changed)
        self.assertEqual(self.path_state["path"], r"C:\Windows")
        self.assertTrue(any("left unchanged" in warning for warning in result.warnings))
        self.assertTrue(any("left unchanged" in line for line in out))

    def test_venv_removal_failure_is_reported_and_other_steps_continue(self):
        original_remove = sw._remove_tree

        def fake_remove(path):
            if Path(path).name == ".venv":
                raise OSError("file is in use")
            return original_remove(path)

        with patch.object(sw, "_remove_tree", fake_remove):
            result, out = self.run_uninstall(["", "DELETE"])
        self.assertFalse(result.venv_removed)
        self.assertTrue(self.venv.is_dir())
        self.assertTrue(result.shim_removed)
        self.assertTrue(result.data_removed)
        self.assertTrue(any("file is in use" in warning for warning in result.warnings))
        self.assertTrue(any("Uninstall.bat" in warning for warning in result.warnings))

    def test_running_from_project_venv_leaves_venv_and_warns(self):
        with patch.object(sw.sys, "prefix", str(self.venv)):
            result, out = self.run_uninstall([""])
        self.assertFalse(result.venv_removed)
        self.assertTrue(self.venv.is_dir())
        self.assertTrue(result.shim_removed)
        self.assertTrue(any(".venv" in warning and "in use" in warning for warning in result.warnings))
        self.assertIn("WARNING", "\n".join(out))

    def test_path_write_failure_warns_but_shim_is_removed(self):
        def failing_write(_value):
            raise OSError("registry denied")

        result, out = self.run_uninstall(["n", ""], write_path=failing_write)
        self.assertTrue(result.shim_removed)
        self.assertFalse(result.path_changed)
        self.assertEqual(self.path_state["path"], r"C:\Windows;" + str(self.bin_dir))
        self.assertTrue(any("registry denied" in warning for warning in result.warnings))

    def test_noninteractive_removes_only_shim_and_path(self):
        def unexpected_prompt(_prompt):
            raise AssertionError("non-interactive uninstall must not prompt")

        result, out = self.run_uninstall(
            interactive=False, input_fn=unexpected_prompt,
        )
        self.assertTrue(result.shim_removed)
        self.assertTrue(result.path_changed)
        self.assertFalse(result.venv_removed)
        self.assertFalse(result.data_removed)
        self.assertTrue(self.venv.is_dir())
        self.assertTrue((self.project / ".env").is_file())
        self.assertIn("No interactive terminal detected", "\n".join(out))

    def test_not_installed_needs_no_prompts(self):
        shutil.rmtree(self.venv)
        for name in (".env", "state", "browser_profile"):
            target = self.project / name
            if target.is_dir():
                shutil.rmtree(target)
            else:
                target.unlink()
        self.shim.unlink()
        self.path_state["path"] = r"C:\Windows"

        def unexpected_prompt(_prompt):
            raise AssertionError("nothing to ask about")

        result, out = self.run_uninstall(input_fn=unexpected_prompt)
        self.assertFalse(result.shim_removed)
        self.assertFalse(result.path_changed)
        self.assertEqual(result.warnings, [])
        self.assertEqual(self.path_state["writes"], [])
        displayed = "\n".join(out)
        self.assertIn("was not installed", displayed)
        self.assertIn("was not on your user PATH", displayed)

    def test_bin_folder_with_other_files_is_not_removed(self):
        other = self.bin_dir / "other.txt"
        other.write_text("keep\n", encoding="utf-8")
        result, out = self.run_uninstall(["n", ""])
        self.assertTrue(result.shim_removed)
        self.assertTrue(self.bin_dir.is_dir())
        self.assertTrue(other.is_file())
        self.assertFalse(self.shim.exists())


class UninstallBatchTests(unittest.TestCase):
    def test_uninstall_bat_is_ascii_with_crlf_and_calls_wizard(self):
        raw = (REPO_ROOT / "Uninstall.bat").read_bytes()
        self.assertTrue(all(byte < 128 for byte in raw))
        self.assertIn(b"\r\n", raw)
        self.assertNotIn(b"\n", raw.replace(b"\r\n", b""))
        text = raw.decode("ascii")
        self.assertIn("setup_wizard.py", text)
        self.assertIn("--uninstall", text)
        self.assertNotIn(".venv\\Scripts\\python.exe", text)

    @unittest.skipUnless(os.name == "nt", "Uninstall.bat uses cmd.exe")
    def test_uninstall_bat_runs_wizard_with_system_python(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "Uninstall.bat").write_bytes((REPO_ROOT / "Uninstall.bat").read_bytes())
            (base / "setup_wizard.py").write_text(
                "import json, sys\n"
                "from pathlib import Path\n"
                "Path('wizard-args.json').write_text(json.dumps(sys.argv[1:]), encoding='utf-8')\n"
                "print('placeholder wizard ran')\n",
                encoding="utf-8",
            )
            env = os.environ.copy()
            python_dir = str(Path(sys.executable).parent)
            env["PATH"] = python_dir + os.pathsep + env.get("PATH", "")
            proc = subprocess.run(
                [os.environ.get("ComSpec", "cmd.exe"), "/d", "/c", str(base / "Uninstall.bat")],
                cwd=str(base), env=env, stdin=subprocess.DEVNULL,
                capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            args = json.loads((base / "wizard-args.json").read_text(encoding="utf-8"))
            self.assertIn("--uninstall", args)
            self.assertIn("placeholder wizard ran", proc.stdout)
            self.assertIn("Done.", proc.stdout)


class UninstallMainTests(unittest.TestCase):
    class TtyBuffer(io.StringIO):
        def isatty(self):
            return True

    def run_main(self, result):
        captured = self.TtyBuffer()
        with patch.object(sw, "uninstall", return_value=result) as called, \
                patch.object(sw.sys, "stdin", SimpleNamespace(isatty=lambda: True)), \
                contextlib.redirect_stdout(captured):
            code = sw.main(["--uninstall"])
        return code, captured.getvalue(), called

    def test_main_dispatches_uninstall_and_maps_exit_codes(self):
        cases = [
            (SimpleNamespace(cancelled=False, warnings=[]), 0, "Uninstall complete."),
            (SimpleNamespace(cancelled=False, warnings=["problem"]), 1, "finished with warnings"),
            (SimpleNamespace(cancelled=True, warnings=[]), 2, ""),
        ]
        for result, expected_code, expected_text in cases:
            with self.subTest(expected_code=expected_code):
                code, output, called = self.run_main(result)
                self.assertEqual(code, expected_code)
                self.assertTrue(called.called)
                if expected_text:
                    self.assertIn(expected_text, output)

    def test_main_requires_interactive_terminal(self):
        captured = io.StringIO()
        with patch.object(sw.sys, "stdin", SimpleNamespace(isatty=lambda: False)), \
                contextlib.redirect_stdout(captured):
            code = sw.main(["--uninstall"])
        self.assertEqual(code, 1)
        self.assertIn("needs an interactive terminal", captured.getvalue())


@unittest.skipUnless(os.name == "nt", "generated l4g shim uses cmd.exe")
class ShimExecutionTests(unittest.TestCase):
    def test_generated_shim_runs_agent_and_returns_its_exit_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "Local_4gent Test"
            home.mkdir()
            venv.EnvBuilder(with_pip=False).create(home / ".venv")
            (home / "agent.py").write_text(
                "import sys\nprint('AGENT-ARGS', sys.argv[1:])\nraise SystemExit(7)\n",
                encoding="utf-8",
            )
            shim = Path(tmp) / "l4g.cmd"
            shim.write_text(sw.build_l4g_shim(home), encoding="utf-8", newline="")
            proc = subprocess.run(
                ["cmd.exe", "/d", "/c", str(shim), "first", "two words", "--flag"],
                capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(proc.returncode, 7, proc.stderr)
            self.assertIn("AGENT-ARGS", proc.stdout)
            self.assertIn("two words", proc.stdout)
            self.assertIn("--flag", proc.stdout)

    def test_missing_venv_gives_actionable_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "NotSetUp"
            home.mkdir()
            (home / "agent.py").write_text("print('should not run')\n", encoding="utf-8")
            shim = Path(tmp) / "l4g.cmd"
            shim.write_text(sw.build_l4g_shim(home), encoding="utf-8", newline="")
            proc = subprocess.run(
                ["cmd.exe", "/d", "/c", str(shim)], capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(proc.returncode, 1)
            self.assertIn("not set up yet", proc.stdout)
            self.assertIn("Local_4gent.bat", proc.stdout)

    def test_non_ascii_and_percent_paths_work_in_cmd(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            for folder in ("Jos\u00e9 & Co", "A %TEMP% B"):
                with self.subTest(folder=folder):
                    home = base / folder
                    home.mkdir()
                    venv.EnvBuilder(with_pip=False).create(home / ".venv")
                    (home / "agent.py").write_text(
                        "import sys\nprint('OK', sys.argv[1])\n", encoding="utf-8",
                    )
                    shim = base / (folder[:4].strip() + ".cmd")
                    shim.write_text(sw.build_l4g_shim(home), encoding="utf-8", newline="")
                    proc = subprocess.run(
                        ["cmd.exe", "/d", "/c", str(shim), "hello"],
                        capture_output=True, text=True, timeout=60,
                    )
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    self.assertIn("OK hello", proc.stdout)


if __name__ == "__main__":
    unittest.main()
