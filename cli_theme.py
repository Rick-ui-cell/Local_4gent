"""Rendering for the Local_4gent terminal. Rich is optional."""
import os
import re
import sys
import threading
import time
from contextlib import nullcontext
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

try:
    from rich.console import Console, Group
    from rich.markdown import Markdown
    from rich.panel import Panel
    from rich.text import Text
except ImportError:
    Console = None
    Group = None


# Accent, secondary, muted, outline, success, warning and error.
PALETTES = {
    "aurora": ("#62e6d5", "#54c4b6", "#99acc4", "#526683", "#88dea9", "#ffc976", "#ff869b"),
    "ember": ("#ffb170", "#ff90a8", "#c1a9a5", "#7e5b59", "#a1de9c", "#ffda80", "#ff8282"),
    "daylight": ("#006f74", "#623ab1", "#51627b", "#8393aa", "#147346", "#975000", "#b41e40"),
}
_FIELDS = ("accent", "secondary", "muted", "edge", "good", "warn", "bad")
_CONTROLS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")

# Default banner portrait (Rebecca dot-art), published with the project.
_BANNER_PATH = Path(__file__).resolve().parent / "assets" / "rebecca-ascii.txt"
_DEFAULT_CREDIT = "Rick-ui-cell"
_BRAILLE_BITS = ((1, 8), (2, 16), (4, 32), (64, 128))
_ART_MAX_COLUMNS = 135  # Two dots per column cover the 270-character original.
_BANNER_ART_COLUMNS = 65
_BANNER_INFO_COLUMNS = 41
_BANNER_MAX_WIDTH = _BANNER_ART_COLUMNS + _BANNER_INFO_COLUMNS + 7


@lru_cache(maxsize=16)
def _banner_cells(columns):
    """Reduce the original dot grid to two-by-four braille cells, preserving its negative space."""
    try:
        source = _BANNER_PATH.read_text(encoding="ascii").splitlines()
    except (OSError, UnicodeError):
        return ()
    if not source or not source[0] or any(len(row) != len(source[0]) for row in source):
        return ()
    width, height = len(source[0]), len(source)
    rows = max(1, round(columns * height / width))
    pixels_w, pixels_h = columns * 2, rows * 4

    def dot(x, y):
        x0, x1 = x * width // pixels_w, (x + 1) * width // pixels_w
        y0, y1 = y * height // pixels_h, (y + 1) * height // pixels_h
        x1, y1 = max(x0 + 1, x1), max(y0 + 1, y1)
        count = sum(source[i][x0:x1].count(".") for i in range(y0, y1))
        return count * 2 >= (x1 - x0) * (y1 - y0)

    grid = []
    for row in range(rows):
        cells = []
        for col in range(columns):
            mask = sum(_BRAILLE_BITS[dy][dx] for dy in range(4) for dx in range(2)
                       if dot(col * 2 + dx, row * 4 + dy))
            cells.append(mask)
        grid.append(tuple(cells))
    return tuple(grid)


# Banner-only colors keep the portrait, typography and details in one hue.
# The rest of the interface retains the selected palette.
_BANNER_COLORS = {
    "aurora": ("#83bfae", "#8fe9c7", "#dcfff0", "#a3c9ba", "#416b60"),
    "ember": ("#c69478", "#ffbc90", "#ffe1c7", "#d4b6a6", "#80584a"),
    "daylight": ("#387b69", "#146b53", "#07523c", "#496f63", "#82a99b"),
}
_BANNER_FIELDS = ("banner_art", "banner_title", "banner_four", "banner_muted", "banner_edge")


# A continuous, eleven-row 4 anchors the two stacked five-row words.
# Use a two-cell stroke for the numeral so it has enough visual weight.
_FOUR = (
    "      ██",
    "     ███",
    "    ████",
    "   ██ ██",
    "  ██  ██",
    " ██   ██",
    "██    ██",
    "████████",
    "████████",
    "      ██",
    "      ██",
)
_GLYPHS = {
    "L": ("█   ", "█   ", "█   ", "█   ", "████"),
    "O": ("████", "█  █", "█  █", "█  █", "████"),
    "C": ("████", "█   ", "█   ", "█   ", "████"),
    "A": ("████", "█  █", "████", "█  █", "█  █"),
    "G": ("████", "█   ", "█ ██", "█  █", "████"),
    "E": ("████", "█   ", "███ ", "█   ", "████"),
    "N": ("█  █", "██ █", "█ ██", "█  █", "█  █"),
    "T": ("████", " ██ ", " ██ ", " ██ ", " ██ "),
}
_WORDMARK_TOP = tuple("  ".join(_GLYPHS[c][row] for c in "GENT") for row in range(5))
_WORDMARK_BOTTOM = tuple(" ".join(_GLYPHS[c][row] for c in "LOCAL") for row in range(5))
_WORDMARK_WIDTH = len(_FOUR[0]) + 2 + len(_WORDMARK_BOTTOM[0])

# Slash-command metadata for input completion (also mirrored in help()).
_SLASH_COMMANDS = (
    ("/new", "Start a fresh conversation"),
    ("/reset", "Start a fresh conversation"),
    ("/history", "Show this conversation again"),
    ("/c", "Compact chat history"),
    ("/theme", "List themes or switch with /theme <name>"),
    ("/reasoning", "Show or set reasoning effort"),
    ("/model", "Show or switch model provider and model"),
    ("/persona", "Show or switch the reply persona"),
    ("/art", "Show the portrait at full terminal width"),
    ("/trace", "Show the current trace file"),
    ("/details", "Toggle successful tool previews"),
    ("/memory", "Show, clear or configure saved memory"),
    ("/help", "Show commands"),
    ("/tasks", "Open the task inbox: attention, active and recent background work"),
    ("/task", "Add, inspect, cancel or retry a background task"),
    ("/worker", "Run, pause or inspect automatic tasks in this terminal"),
    ("/recipes", "List saved recipes"),
    ("/remember", "Save a preference: /remember key=value"),
    ("/forget", "Remove a saved preference"),
    ("/sessions", "List or switch saved conversations"),
)
_SLASH_OPTIONS = {
    "/theme": ("aurora", "ember", "daylight"),
    "/reasoning": ("low", "medium", "high", "xhigh", "default"),
    "/model": ("local", "deepseek", "groq", "gemini", "openai", "openrouter",
               "sarvam", "together", "ollama", "lmstudio", "vllm", "opencode", "default"),
    "/persona": ("rebecca", "off", "list"),
    "/worker": ("status", "on", "off", "run"),
    "/memory": ("show", "clear", "auto"),
    "/task": ("add", "details", "show", "runs", "cancel", "retry"),
}


class _SlashCompleter:
    """prompt_toolkit completer for slash commands and their first argument."""

    def get_completions(self, document, complete_event):
        from prompt_toolkit.completion import Completion

        before = document.text_before_cursor
        if not before.startswith("/"):
            return
        if " " not in before:
            for command, description in _SLASH_COMMANDS:
                if command.startswith(before):
                    yield Completion(command, start_position=-len(before), display_meta=description)
            return
        command, _, fragment = before.partition(" ")
        for option in _SLASH_OPTIONS.get(command, ()):
            if option.startswith(fragment):
                yield Completion(option, start_position=-len(fragment))


def clean(value):
    """Keep terminal controls out of model, tool and user-supplied output."""
    return _CONTROLS.sub("", str(value).replace("\r\n", "\n"))


def endpoint_label(url):
    try:
        parts = urlsplit(url)
        return parts.netloc.rsplit("@", 1)[-1] or "Custom endpoint"
    except ValueError:
        return "Custom endpoint"


def duration(seconds):
    if seconds < .1:
        return f"{round(seconds * 1000)}ms"
    if seconds < 60:
        return f"{seconds:.1f}s"
    return f"{int(seconds // 60)}m {int(seconds % 60):02d}s"


class TerminalUI:
    def __init__(self, console=None, theme=None):
        self.console = console or (Console(highlight=False, markup=False, emoji=False) if Console else None)
        self.details = False
        self.stop_hint = "Ctrl+C"
        self.context_used = 0
        self._status = {"state": "ready", "detail": "", "meta": "", "hint": ""}
        self._lock = threading.RLock()
        self._pt_session_obj = None
        self._pt_completer = None
        # Alternate-screen host (cli_tui.TuiHost) when the interactive TUI runs.
        self.tui = None
        # Last model banner facts, also used by the live TUI telemetry panels.
        self._model_info = {"model": "", "host": "", "context": 0}
        self.set_theme(theme or os.getenv("LOCAL_4GENT_THEME", "aurora").lower())

    def update_model_meta(self, model, url, context):
        """Record the active model/endpoint/context for banner and telemetry."""
        self._model_info = {
            "model": clean(model),
            "host": clean(endpoint_label(url)),
            "context": int(context or 0),
        }
        if self.tui is not None:
            self.tui._invalidate()

    def set_theme(self, name):
        self.name = name if name in PALETTES else "aurora"
        self.colors = dict(zip(_FIELDS, PALETTES[self.name]))
        self.colors.update(zip(_BANNER_FIELDS, _BANNER_COLORS[self.name]))
        if self.tui is not None:
            self.tui._invalidate()

    def set_status(self, state="ready", detail="", meta="", hint=""):
        """Set the one-line status rail shown above the next composer."""
        state = state if state in ("ready", "working", "attention") else "ready"
        self._status = {
            "state": state,
            "detail": clean(detail),
            "meta": clean(meta),
            "hint": clean(hint),
        }
        if self.tui is not None:
            self.tui._invalidate()
        return self._status

    def rail_segments(self, width=None):
        """Styled segments for the current status rail at this terminal width."""
        from cli_design import DesignKit

        state = self._status
        return DesignKit(self).status_rail_segments(
            state["state"], state["detail"], state["meta"], state["hint"],
            width=width if width is not None else self.width,
        )

    def print_status(self, blank_before=False):
        """Print the current status rail (plain terminals get ASCII)."""
        from cli_design import DesignKit

        if blank_before:
            if self.console:
                self.console.print()
            else:
                print()
        state = self._status
        DesignKit(self).status_rail(
            state["state"], state["detail"], state["meta"], state["hint"],
            width=self.width,
        )

    def paragraph(self, text, role="default", width=None, *, markdown=False):
        from cli_design import DesignKit

        DesignKit(self).paragraph(text, role=role,
                                  width=width if width is not None else self.width,
                                  markdown=markdown)

    def receipt(self, items, width=None):
        from cli_design import DesignKit

        DesignKit(self).receipt(items, width=width if width is not None else self.width)

    def action_card(self, tool, command, output, *, elapsed=None, ok=True, label=None, width=None):
        """Print an approved/failed terminal action as one boxed transcript block."""
        from cli_design import DesignKit, terminal_action_lines

        lines = terminal_action_lines(
            self, tool=tool, command=command, output=output, elapsed=elapsed,
            ok=ok, label=label, width=width,
        )
        with self._lock:
            if self.console and Group is not None:
                kit = DesignKit(self)
                self.console.print(Group(*(kit._text(segs) for segs in lines)), width=self.width)
            else:
                for segs in lines:
                    print("".join(clean(value) for value, _ in segs))

    @property
    def width(self):
        if not self.console:
            return 80
        # The full-screen TUI uses the whole terminal; inline/plain output
        # keeps the 100-column reading width.
        if getattr(self, "tui", None) is not None:
            return max(20, self.console.width)
        return min(100, self.console.width)

    @property
    def decorated(self):
        return bool(self.console and self.console.is_terminal and not self.console.is_dumb_terminal
                    and not self.console.legacy_windows)

    @property
    def interactive_console(self):
        """True only for the real interactive terminal (not captured/test consoles)."""
        try:
            return bool(self.console and self.decorated and self.console.is_interactive
                        and self.console.file is sys.stdout)
        except Exception:
            return False

    def text(self, *parts):
        line = Text()
        for segment in parts:
            if isinstance(segment, tuple):
                value, role = segment
                style = " ".join(self.colors.get(token, token) for token in role.split())
                line.append(clean(value), style=style)
            else:
                line.append(clean(segment))
        return line

    def line(self, *parts):
        with self._lock:
            if self.console:
                self.console.print(self.text(*parts), width=self.width)
            else:
                print("".join(clean(part[0] if isinstance(part, tuple) else part) for part in parts))

    def _art_lines(self, columns):
        grid = _banner_cells(columns)
        lines = []
        for cells in grid:
            chars = "".join(chr(0x2800 + mask) if mask else " " for mask in cells)
            lines.append(Text().append(chars, style=self.colors["banner_art"]))
        return lines

    def portrait(self):
        """Use the whole terminal width for an optional close-up."""
        if not self.decorated:
            self.line("Open assets/rebecca-ascii.txt to view the original portrait.")
            return
        art = self._art_lines(min(self.console.width, _ART_MAX_COLUMNS))
        if art:
            self.console.print(Text("\n").join(art))
        else:
            self.line(("Portrait unavailable.", "warn"))

    def _banner_info(self, model, host, context, trace, double_esc, name, width, show_host=True):
        value_width = max(8, width - 10)
        stop = "Esc Esc" if double_esc else "Ctrl+C"

        def one_line(value):
            text = clean(value).replace("\n", " ")
            return text if len(text) <= value_width else text[:value_width - 1] + "…"

        def row(label, value, role="banner_muted"):
            return self.text((f"{label:<9} ", "banner_muted"), (value, role))

        dot = ("● ", "banner_title") if trace else ("○ ", "banner_muted")
        rows = [self.text(("Created by ", "banner_muted"), (one_line(name), "bold banner_title"))]
        rows.append(row("Model", one_line(model), "bold banner_title"))
        rows.append(row("Context", one_line(f"{context:,} tokens")))
        rows.append(self.text((f"{'Trace':<9} ", "banner_muted"), dot,
                              ("on" if trace else "off", "banner_title" if trace else "banner_muted")))
        if show_host and host:
            rows.append(row("Endpoint", one_line(host), "banner_muted"))
        rows.append(self.text(("/help", "banner_title"), (" · ", "banner_edge"), ("/theme", "banner_title"),
                              (" · ", "banner_edge"), (stop, "banner_title")))
        return rows

    def _banner_panel(self, lines, width):
        body = Text("\n").join(lines)
        self.console.print(Panel(body, padding=(0, 1), width=width,
                                 border_style=self.colors["banner_edge"]))

    def _wordmark(self):
        words = (*_WORDMARK_TOP, "", *_WORDMARK_BOTTOM)
        return [
            self.text((numeral, "bold banner_four"), "  ", (word, "bold banner_title"))
            for numeral, word in zip(_FOUR, words)
        ]

    def banner(self, model, url, context, trace, double_esc, name=None):
        if name is None:
            name = os.environ.get("LOCAL_4GENT_CREDIT") or _DEFAULT_CREDIT
        model, name = clean(model), clean(name)
        host = clean(endpoint_label(url))
        self.update_model_meta(model, url, context)
        stop = "Esc Esc" if double_esc else "Ctrl+C"
        self.stop_hint = stop
        tui = getattr(self, "tui", None)
        capture = (tui.banner_capture()
                   if tui is not None and hasattr(tui, "banner_capture") else nullcontext())
        with capture:
            if not self.decorated or self.width < 48:
                self.line(("Local_4gent  ", "bold accent"), ("V2", "bold secondary"),
                          ("   Created by ", "muted"), (name.replace("\n", " "), "bold secondary"))
                self.line(model, ("  /  ", "muted"), host)
                self.line((f"{context:,} tokens  /  Trace {'on' if trace else 'off'}", "muted"))
                self.line(("/help", "accent"), "  Commands    ", (stop, "accent"), "  Stop")
                return

            banner_width = min(_BANNER_MAX_WIDTH, self.console.width)
            inner_width = banner_width - 4
            side_by_side = banner_width >= 72
            right_width = min(_BANNER_INFO_COLUMNS, max(_WORDMARK_WIDTH, round(inner_width * .43))) if side_by_side else inner_width
            art_width = inner_width - right_width - 3 if side_by_side else min(36, inner_width)
            info = self._banner_info(model, host, context, trace, double_esc, name, right_width)
            body = self._wordmark()
            body += [self.text(""), self.text(("Local_4gent", "bold banner_muted"),
                                              ("   V2", "bold banner_title")), info[0],
                     self.text(""), *info[1:]]
            art = self._art_lines(art_width)
            if not side_by_side:
                pad = (inner_width - art_width) // 2
                lines = [self.text(" " * pad).append_text(row) for row in art]
                lines += [self.text(""), *body] if art else body
            elif not art:
                lines = body
            else:
                height = max(len(art), len(body))
                left_top = (height - len(art)) // 2
                right_top = (height - len(body)) // 2
                lines = []
                for i in range(height):
                    line = Text()
                    line.append_text(art[i - left_top] if left_top <= i < left_top + len(art)
                                     else self.text(" " * art_width))
                    line.append("   ")
                    if right_top <= i < right_top + len(body):
                        line.append_text(body[i - right_top])
                    lines.append(line)
            self._banner_panel(lines, banner_width)


    def help(self, double_esc, *, full: bool = False):
        stop = "Esc Esc" if double_esc else "Ctrl+C"
        if not full:
            self.line(("Commands", "bold accent"))
            for label, value in (
                ("Chat", "/new /reset  /history  /c  /details  /art  /trace"),
                ("Tune", "/model  /reasoning  /theme  /worker"),
                ("Style", "/persona  /persona off  /persona rebecca  /persona list"),
                ("Sessions", "/sessions  /session new NAME  /session use ID  /session delete ID"),
                ("Task inbox", "/tasks  /task details [id]  /task show <id>"),
                ("Task actions", "/task runs <id>  /task cancel <id>  /task retry <id>  /task add"),
                ("Memory", "/remember key=value  /forget key  /memory [show|clear] [memory|user]  /memory auto on|off"),
                ("Access", "/permissions  /recipes  approve <id>  deny <id>"),
                ("Stop", f"{stop} stops a turn  ·  exit / quit closes"),
            ):
                self.line((f"  {label:<11}", "bold secondary"), (value, "default"))
            self.line((f"  {'More':<11}", "muted"),
                      ("/help all", "secondary"), (" complete list  ·  ", "muted"),
                      ("/help cli", "secondary"), (" worker/daemon flags", "muted"))
            return
        self.line(("All commands", "bold accent"))
        for key, description in (
            ("/new / reset", "Start a fresh conversation"),
            ("/history", "Show this conversation again"),
            ("/c", "Compact chat history"),
            ("/theme", "List themes or switch with /theme <name>"),
            ("/reasoning", "Show or set reasoning effort: low, medium, high, xhigh or default"),
            ("/model", "Show or switch provider: /model [provider [model] | default]"),
            ("/persona", "Show or switch reply style: /persona [list | off | NAME]"),
            ("/worker", "Background worker in this terminal: status, on, off or run"),
            ("/art", "Show the portrait at full terminal width"),
            ("/trace", "Show the current trace file"),
            ("/details", "Toggle successful tool previews"),
            ("/tasks", "Task inbox: attention, active and recent work"),
            ("/task details [id]", "Show the latest outcome and stored result for one task"),
            ("/task show <id>", "Inspect a task's schedule, scope and last result"),
            ("/task add", "Queue a prompt or recipe for background work"),
            ("approve <id>", "Run a pending action"),
            ("deny <id>", "Decline a pending action"),
            ("Esc Esc" if double_esc else "Ctrl+C", "Stop the current turn"),
            ("exit / quit", "Close Local_4gent"),
        ):
            self.line((f"  {key:<16}", "secondary"), description)

    def themes(self, name=""):
        if name in PALETTES:
            self.set_theme(name)
            self.line(("Theme  ", "muted"), (self.name.capitalize(), "bold accent"))
            return
        if name:
            self.line(("Unknown theme", "warn"))
        self.line(("Choose a theme with ", "muted"), ("/theme <name>", "bold accent"))
        for key, palette in PALETTES.items():
            pick = "*" if self.name == key else " "
            swatches = [(("██" if self.decorated else "--"), color) for color in palette[:3]]
            self.line((f" {pick} ", "accent"), *swatches, (f"  {key}", "bold" if pick == "*" else "default"))

    def _use_prompt_toolkit(self):
        if os.environ.get("LOCAL_4GENT_PLAIN_INPUT") == "1":
            return False
        if not self.interactive_console:
            return False
        try:
            if not (sys.stdin.isatty() and sys.stdout.isatty()):
                return False
            import prompt_toolkit  # noqa: F401
            return True
        except Exception:
            return False

    def _input_history_path(self):
        history_path = os.environ.get("LOCAL_4GENT_INPUT_HISTORY") or str(
            Path(__file__).resolve().parent / "state" / "input_history.txt"
        )
        try:
            Path(history_path).parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            return None
        return history_path

    def _pt_session(self):
        if self._pt_session_obj is not None:
            return self._pt_session_obj
        from prompt_toolkit import PromptSession
        from prompt_toolkit.history import FileHistory

        if self._pt_completer is None:
            self._pt_completer = _SlashCompleter()
        history_path = self._input_history_path()
        self._pt_session_obj = PromptSession(
            history=FileHistory(history_path) if history_path else None,
            completer=self._pt_completer,
            complete_while_typing=True,
            mouse_support=False,
            enable_history_search=True,
            erase_when_done=False,
        )
        return self._pt_session_obj

    def take_interrupt(self):
        """True once when the TUI asked to stop the running turn."""
        host = self.tui
        return bool(host is not None and host.take_interrupt())

    def prompt(self, choices=0, pending=None):
        hint = f"  1-{choices} or type a reply" if choices else ""
        items = [item for item in (pending or ()) if isinstance(item, dict)]
        if self.tui is not None:
            return self.tui.prompt(hint=hint, pending=items).strip()
        rail_printed = False
        pending_printed = False

        def show_header():
            nonlocal rail_printed, pending_printed
            if not rail_printed:
                self.print_status(blank_before=True)
                rail_printed = True
            if items and not pending_printed:
                self.pending(items)
                pending_printed = True

        if self._use_prompt_toolkit():
            try:
                from cli_composer import run_composer

                # The custom composer paints the rail, approval card, palette
                # and input as one compact block above the prompt line.
                return run_composer(self, hint=hint, history_path=self._input_history_path(),
                                    pending=items).strip()
            except (EOFError, KeyboardInterrupt):
                raise
            except Exception:
                pass  # fall back to the legacy prompt below
            try:
                from prompt_toolkit.formatted_text import FormattedText

                show_header()
                fragments = FormattedText([
                    ("bold fg:" + self.colors["secondary"], "You"),
                    ("fg:" + self.colors["muted"], hint),
                    ("bold fg:" + self.colors["accent"], "  ❯ "),
                ])
                return self._pt_session().prompt(fragments, completer=self._pt_completer).strip()
            except (EOFError, KeyboardInterrupt):
                raise
            except Exception:
                pass  # fall back to the plain input below
        show_header()
        if not self.console:
            return input(f"You{hint} > ").strip()
        self.console.print(self.text(("You", "bold secondary"), (hint, "muted"),
                                     ("  ❯ " if self.decorated else " > ", "bold accent")), end="")
        return input().strip()

    def history(self, messages):
        """Render the visible transcript loaded from a saved session."""
        if self.tui is not None:
            self.tui.show_history(messages, full=True)
            return
        entries = []
        for item in messages or []:
            if not isinstance(item, dict):
                continue
            role = item.get("role")
            content = clean(item.get("content") or "").strip()
            if role in ("user", "assistant") and content:
                entries.append((role, content))
        if not entries:
            return
        self.line(("Conversation history", "bold accent"))
        for role, content in entries:
            label, style = ("You", "bold secondary") if role == "user" else ("Local_4gent", "bold accent")
            if not self.console:
                self.line((f"{label}  ", style), content)
                continue
            self.console.print()
            self.console.print(self.text((label, style)))
            if role == "assistant" and self.decorated and self.width >= 38:
                self.console.print(Markdown(content, code_theme="friendly" if self.name == "daylight" else "monokai"))
            else:
                self.console.print(self.text((content, "secondary" if role == "user" else "")))
        self.line()

    def reply(self, message, status="ok", *, meta="", receipt=None, elapsed=None):
        """Render one lean assistant turn: header, plain prose, optional receipt."""
        message = clean(message or "(no reply)")
        if status == "ok":
            label, marker_role, meta_role = "DONE", "identity", "meta"
        elif status in ("cancelled", "denied", "halted_approval", "verification_loop"):
            label, marker_role, meta_role = {
                "cancelled": "STOPPED",
                "denied": "DENIED",
                "halted_approval": "APPROVAL NEEDED",
                "verification_loop": "STOPPED VERIFYING",
            }[status], "attention", "attention"
        else:
            label = "ERROR" if status == "error" else "INCOMPLETE"
            marker_role, meta_role = "error", "error"
        if not meta:
            meta = label if elapsed is None else f"{label} | {duration(elapsed)}"
        from cli_design import DesignKit

        kit = DesignKit(self)
        kit.message_header("Local_4gent", meta, role=marker_role, meta_role=meta_role,
                           width=self.width)
        tui = getattr(self, "tui", None)
        if tui is not None and hasattr(tui, "surface_capture"):
            # The full-screen TUI paints the reply on the raised surface so it
            # stands out from the transcript backdrop like the other cards.
            with tui.surface_capture():
                kit.paragraph(message, role="default", width=self.width,
                              markdown=(status == "ok"))
        else:
            kit.paragraph(message, role="default", width=self.width,
                          markdown=(status == "ok"))
        if receipt:
            kit.receipt(receipt, width=self.width)

    def pending(self, items):
        """Render static approval cards for non-interactive fallback terminals."""
        from cli_approvals import approval_base_lines, approval_items, approval_meta
        from cli_design import DesignKit

        entries = approval_items(items)
        if not entries:
            return
        kit = DesignKit(self)
        now = time.time()
        sep = f" {kit.glyph('separator')} "
        for index, item in enumerate(entries):
            lines = approval_base_lines(item)
            aid = str(item.get("id") or "").strip()
            footer = f"approve {aid}   /   deny {aid}" if aid else "approve   /   deny"
            meta = approval_meta(item, index=index, total=len(entries), now=now, sep=sep)
            kit.card("Approval required", lines, meta=meta, footer=footer,
                     role="attention", width=self.width)

    def tasks(self, tasks):
        """Render the read-only task inbox: attention first, then active, then recent."""
        from cli_tasks import render_inbox

        render_inbox(self, tasks, width=self.width)

    def task(self, task):
        """Render one background task's status, scope and last result."""
        from cli_tasks import render_task

        render_task(self, task, width=self.width)

    def task_details(self, task, runs=None):
        """Render one background task's latest outcome and stored result."""
        from cli_tasks import render_details

        render_details(self, task, runs, width=self.width)

    def queued_task(self, task):
        """Render a lean confirmation for a newly queued task."""
        from cli_tasks import render_queued

        render_queued(self, task, width=self.width)

    def requeued_task(self, task):
        """Render a lean confirmation for a retried task."""
        from cli_tasks import render_requeued

        render_requeued(self, task, width=self.width)

    def cancelled_task(self, task, requested=False):
        """Render a confirmation for a cancelled or cancel-requested task."""
        from cli_tasks import render_cancelled

        render_cancelled(self, task, requested=requested, width=self.width)

    def task_runs(self, task, runs, events=None):
        """Render one task's stored run history."""
        from cli_tasks import render_runs

        render_runs(self, task, runs, events=events, width=self.width)

    def summary(self, elapsed, count, used, limit):
        sep = "  ·  " if self.decorated else "  /  "
        parts = [("  " + duration(elapsed), "muted")]
        if count:
            parts += [(sep, "edge"), (f"{count} call" + ("s" if count != 1 else ""), "muted")]
        if used and limit:
            pct = min(1, used / limit)
            role = "good" if pct < .6 else "warn" if pct < .85 else "bad"
            parts += [(sep, "edge"), ("Context ", "muted")]
            if self.decorated and self.width >= 66:
                filled = round(12 * pct)
                parts += [("━" * filled, role), ("─" * (12 - filled) + " ", "edge")]
            parts += [(f"{pct:.0%}", role)]
            if self.width >= 72:
                parts += [(f"  {used:,} / {limit:,}", "muted")]
        self.line(*parts)


class _Activity:
    """Transient WORKING rail that Rich refreshes in place while a turn runs."""
    def __init__(self, observer):
        self.observer = observer

    def __rich__(self):
        from cli_design import DesignKit

        obs = self.observer
        elapsed = duration(time.monotonic() - obs.start)
        meta = f"step {obs.step} | {elapsed}" if obs.step else elapsed
        kit = DesignKit(obs.ui)
        segments = kit.status_rail_segments(
            "working", obs.stage, meta=meta, hint=f"{obs.stop_hint} to stop",
            width=obs.ui.width,
        )
        return kit._text(segments)


class _StreamView:
    """Transient live preview of streamed assistant text."""
    def __init__(self, observer):
        self.observer = observer

    def __rich__(self):
        obs = self.observer
        elapsed = time.monotonic() - (obs._stream_started or time.monotonic())
        text = "".join(obs._stream_parts)
        if len(text) > 1600:
            text = "…" + text[-1599:]
        tps = (obs._stream_count / 4.0) / max(elapsed, 0.05)
        from cli_design import DesignKit

        kit = DesignKit(obs.ui)
        header = kit._text([
            (" " * 2 + kit.glyph("selected"), "identity"),
            (" LOCAL_4GENT", "bold identity"),
            (f"  {duration(elapsed)}  ·  ~{tps:.1f} tok/s  ·  {obs.stop_hint} to stop", "meta"),
        ])
        return Group(header, obs.ui.text((text, "")))


class ConsoleObserver:
    def __init__(self, ui, context, verbose=True, animate=False, receipt=True):
        self.ui, self.context, self.verbose = ui, context, verbose
        self.tui = getattr(ui, "tui", None)
        self.animate = animate
        self.receipt_enabled = bool(receipt)
        self.live = None
        self.stream_live = None
        self._closed = False
        self.start = time.monotonic()
        self.stage = "Thinking"
        self.step = 0
        self.used = self.count = 0
        self.tool_seconds = 0.0
        self.trail = []
        self.thought = []
        self.thought_start = None
        self.stop_hint = getattr(ui, "stop_hint", "Ctrl+C")
        # Only drive the transient live preview on a real interactive terminal;
        # captured/test consoles keep the deterministic event-line output.
        # The full-screen TUI paints streamed reasoning/tool blocks itself.
        self.stream_enabled = bool(animate and getattr(ui, "interactive_console", False)
                                   and self.tui is None)
        self._stream_parts = []
        self._stream_count = 0
        self._stream_started = None

    def close(self):
        self._closed = True
        self._stop_activity()
        self._stop_stream()
        if self.tui is not None:
            self.tui.end_turn()

    def _sync_working_status(self):
        elapsed = duration(time.monotonic() - self.start)
        meta = f"step {self.step} | {elapsed}" if self.step else elapsed
        self.ui.set_status("working", self.stage, meta=meta,
                           hint=f"{self.stop_hint} to stop")

    def _start_activity(self):
        ui = self.ui
        if self.tui is not None:
            return
        if self._closed or not self.animate or not ui.decorated or ui.console is None or not ui.console.is_interactive:
            return
        if self.live is not None:
            return
        try:
            from rich.live import Live
            self.live = Live(
                _Activity(self), console=ui.console, transient=True,
                refresh_per_second=12, vertical_overflow="visible",
            )
            self.live.start()
        except Exception:
            self.live = None

    def elapsed(self):
        return max(0.0, time.monotonic() - self.start)

    def receipt_items(self, status="ok", calls=None):
        """Harness-known facts for the final turn receipt."""
        if calls is None:
            calls = self.count
        items = []
        if calls:
            items.append(("ok", f"{calls} call" + ("s" if calls != 1 else "")))
        if self.tool_seconds > 0:
            items.append((None, f"{duration(self.tool_seconds)} tools"))
        if self.used and self.context:
            pct = min(1.0, self.used / self.context)
            items.append((None, f"Context {pct:.0%}"))
        if status == "ok":
            items.append(("ok", "answer complete"))
        elif status == "cancelled":
            items.append(("attention", "stopped by user"))
        return items

    def _flush_trail(self):
        if not self.trail:
            return
        from cli_design import DesignKit

        names, self.trail = list(self.trail), []
        DesignKit(self.ui).steps(done=names, active="", width=self.ui.width)

    def _stop_activity(self):
        if self.live is not None:
            try:
                self.live.stop()
            except Exception:
                pass
            self.live = None

    def _stop_stream(self):
        if self.stream_live is not None:
            try:
                self.stream_live.stop()
            except Exception:
                pass
            self.stream_live = None

    def _reset_stream(self):
        self._stream_parts = []
        self._stream_count = 0
        self._stream_started = None

    def token(self, delta):
        """Receive streamed assistant text (wired through Agent.on_token)."""
        if self._closed or not self.verbose or not self.stream_enabled or not delta:
            return
        chunk = str(delta)
        if self._stream_started is None:
            self._stream_started = time.monotonic()
            self._stream_parts = []
            self._stream_count = 0
            self._stop_activity()
            try:
                from rich.live import Live
                self.stream_live = Live(
                    _StreamView(self), console=self.ui.console, transient=True,
                    refresh_per_second=12, vertical_overflow="visible",
                )
                self.stream_live.start()
            except Exception:
                self.stream_live = None
        self._stream_parts.append(chunk)
        self._stream_count += len(chunk)
        if self.stream_live is not None:
            try:
                self.stream_live.update(_StreamView(self))
            except Exception:
                pass

    def _finish_stream(self, has_tool_calls=False):
        text = "".join(self._stream_parts).strip()
        self._stop_stream()
        self._reset_stream()
        if text and has_tool_calls:
            if len(text) > 700:
                text = text[:700].rstrip() + " …"
            self.ui.line(("  " + text.replace("\n", "\n  "), "muted"))

    def _flush_thought(self):
        if not self.thought:
            return
        text = "".join(self.thought).strip()
        started, self.thought_start = self.thought_start, None
        self.thought = []
        if not text:
            if self.tui is not None:
                # Drop a transient Thinking block built from empty chunks.
                self.tui.finish_thought("")
            return
        self._stop_activity()
        elapsed = time.monotonic() - (started if started is not None else time.monotonic())
        if self.tui is not None:
            self.tui.finish_thought(text, elapsed)
            return
        # Inline terminals keep the original scrollback rendering; the full
        # screen TUI folds this into a collapsible Thought block instead.
        self.ui.line(("  Thought", "muted"), ("  " + duration(elapsed), "muted"))
        if len(text) > 4000:
            text = text[:4000].rstrip() + " …"
        self.ui.line(("  " + text.replace("\n", "\n  "), "muted"))

    def _model_meta(self, data) -> str:
        """Compact per-step timing/cache telemetry text ('' when empty)."""
        elapsed = float(data.get("elapsed_s") or 0.0)
        prompt = int(data.get("prompt_tokens") or 0)
        cached = int(data.get("cached_tokens") or 0)
        new = data.get("new_prompt_tokens")
        if new is None:
            new = max(0, prompt - cached)
        completion = int(data.get("completion_tokens") or 0)
        parts = []
        if elapsed:
            parts.append(duration(elapsed))
        if prompt:
            if cached:
                parts.append(f"{prompt:,} prompt ({cached:,} cached, {round(100 * cached / prompt)}%)")
            else:
                parts.append(f"{prompt:,} prompt")
        if new:
            parts.append(f"{new:,} new")
        tps = float(data.get("gen_tps") or 0.0)
        if not tps and completion and elapsed:
            tps = completion / max(elapsed, 0.05)
        if tps:
            parts.append(f"{tps:.1f} tok/s")
        step = data.get("step")
        label = f"Step {step}" if step else "Model"
        if not parts:
            return ""
        return label + "  " + "  ·  ".join(parts)

    def _model_line(self, data):
        """Compact per-step timing/cache telemetry after each model response."""
        meta = self._model_meta(data)
        if not meta:
            return
        if self.tui is not None:
            # Attached to the matching Thought block; visible when expanded.
            self.tui.model_meta(meta)
            return
        self.ui.line(("  " + meta, "muted"))

    def __call__(self, event, data):
        if not self.verbose:
            return
        ui = self.ui
        if event == "turn_start":
            self.start = time.monotonic()
            self._closed = False
            self.stage = "Thinking"
            self.step = 0
            self.used = self.count = 0
            self.tool_seconds = 0.0
            self.trail = []
            self._reset_stream()
            if self.tui is not None:
                self.tui.begin_turn()
            self._sync_working_status()
            self._start_activity()
        elif event == "llm_request":
            self.step = int(data.get("step") or self.step or 1)
            self.stage = "Thinking" if self.step == 1 else "Reviewing results"
            self._sync_working_status()
            self._start_activity()
        elif event == "llm_reasoning":
            chunk = str(data.get("text") or "")
            if chunk:
                if self.thought_start is None:
                    self.thought_start = time.monotonic()
                self.thought.append(chunk)
                if self.tui is not None:
                    self.tui.reasoning_delta(chunk)
        elif event == "llm_response":
            self._finish_stream(bool(data.get("tool_calls")))
            self._flush_thought()
            if self.tui is not None:
                self.tui.note_model(data)
            self.used = (data.get("prompt_tokens") or 0) + (data.get("completion_tokens") or 0)
            ui.context_used = self.used
            self._model_line(data)
            if data.get("tool_calls"):
                self.stage = "Working"
                self._sync_working_status()
                self._start_activity()
        elif event == "llm_retry":
            attempt = data.get("attempt")
            limit = data.get("max_retries")
            # Provider throttling and server hiccups use a neutral label so the
            # rail reads as routine progress rather than a network fault.
            verb = "Retrying" if data.get("status") else "Reconnecting"
            label = f"{verb} {attempt}/{limit}" if attempt and limit is not None else verb
            self.stage = f"{label} in {float(data.get('delay') or 0):.1f}s"
            self._sync_working_status()
        elif event == "llm_cooldown":
            self.stage = f"Pacing requests {float(data.get('delay') or 0):.1f}s"
            self._sync_working_status()
        elif event == "llm_fallback":
            ui.line(("  Fallback  ", "warn"), str(data.get("provider") or ""))
        elif event == "toolset":
            label = "Tools" if data.get("automatic") else "Load"
            ui.line(("  " + label.ljust(6) + "  ", "muted"), (data.get("category"), "secondary"))
        elif event == "toolset_dropped":
            ui.line(("  Tools  ", "muted"), (f"unloaded {data.get('category')} to keep the prompt small", "muted"))
        elif event == "tool_call":
            name = clean(data["name"])
            self.count += 1
            self.stage = "Running " + name
            self._sync_working_status()
            if self.tui is not None:
                self.tui.start_tool(data, expand_default=bool(ui.details))
        elif event == "tool_result":
            from cli_design import DesignKit

            kind = data.get("kind")
            name = clean(data.get("name", ""))
            elapsed = data.get("duration_s")
            if elapsed is not None:
                try:
                    self.tool_seconds += max(0.0, float(elapsed))
                except (TypeError, ValueError):
                    pass
            if self.tui is not None:
                self.tui.finish_tool(data, expand_default=bool(ui.details))
                if kind == "ok":
                    self.stage = "Working"
                else:
                    self.stage = {
                        "pending_approval": "Pending",
                        "denied": "Denied",
                        "timeout": "Timeout",
                    }.get(kind, "Failed")
                self._sync_working_status()
                return
            if kind == "ok" and name == "select_toolset":
                return
            detail = duration(elapsed) if elapsed is not None else ""
            if kind == "ok":
                if name:
                    self.trail.append(name)
                self.stage = "Working"
            else:
                label, semantic = {
                    "pending_approval": ("Pending", "attention"),
                    "denied": ("Denied", "attention"),
                    "timeout": ("Timeout", "error"),
                }.get(kind, ("Failed", "error"))
                state = "attention" if semantic == "attention" else "error"
                # Keep the trail chronological: completed steps first, then
                # the step that needs attention.
                self._flush_trail()
                DesignKit(ui).steps(active=f"{label}: {name} {detail}".strip(),
                                    active_state=state, width=ui.width)
                self.stage = label
            self._sync_working_status()
            if kind not in ("ok", "pending_approval") or (kind == "ok" and ui.details):
                if data.get("preview") and name not in ("browser_type", "browser_type_into",
                                                        "desktop_type", "desktop_type_into", "type_text"):
                    ui.paragraph(str(data["preview"]), role="meta", width=ui.width)
        elif event == "failure_limit":
            ui.line(("  Recovery limit reached  ", "bad"), data.get("group"))
        elif event == "duplicate_blocked":
            ui.line(("  Skipped repeated failure  ", "warn"), data.get("tool"))
        elif event == "context_shrink":
            ui.line((f"  Shortened {data.get('elided')} older tool results", "muted"))
        elif event == "compaction" and not data.get("manual"):
            summarized, elided = data.get("summarized", 0), data.get("elided", 0)
            if summarized:
                detail = f"  + {elided} results elided" if elided else ""
                ui.line((f"  Summarized {summarized} messages{detail}", "muted"))
            elif elided:
                ui.line((f"  Elided {elided} older tool results to free context", "muted"))
        elif event == "length_retry":
            ui.line(("  Reply hit the output limit with no answer; context compacted, retrying", "warn"))
        elif event == "turn_end":
            self._finish_stream(False)
            self._flush_thought()
            self.close()
            self._flush_trail()
            if self.receipt_enabled:
                calls = data.get("tool_calls")
                if calls is None:
                    calls = self.count
                ui.receipt(self.receipt_items(data.get("status", "ok"), calls), width=ui.width)
