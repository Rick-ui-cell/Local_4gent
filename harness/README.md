# Agent harness

The runtime that sits between the model and the tools. `agent.py` is only the
chat frontend (REPL + approvals); everything with a failure mode lives here.

V3 runtime features — persistent sessions, automatic memory extraction
(`memory.py`), task scheduling and permission profiles (`state.py`,
`permissions.py`, `runtime.py`), unattended guarded desktop tasks and the
Windows logon startup task (`startup.py`) — are documented in
[`../V3_RUNTIME.md`](../V3_RUNTIME.md).

```
harness/
  types.py      Message, ToolCall, ToolResult(kind), LLMResponse, Usage
  llm.py        Ollama client: NDJSON streaming, cancellation, retries
  registry.py   tool schemas, argument validation, timeouts, @tool decorator
  context.py    History (repair/trim/compaction) + ContextBudget
  terminal.py   persistent shell with marker-based completion
  trace.py      JSONL event log (traces/)
  loop.py       Agent.run(): the step loop, budgets, approval gates
  adapters.py   wraps the existing tools.py registry (no tool rewrites)
  policy.py     risk tiers, desktop scope policy, per-job run budgets
  control.py    stop flag, heartbeat, stall watchdog, emergency hotkey
  notify.py     toast / webhook / Discord / Telegram job notifications
  remote_approval.py  opt-in HTTP approval hook for red actions
  events.py     event bus: subscriptions, bounded ring, JSONL persistence
  daemon.py     loopback HTTP daemon/API + DaemonClient discovery
  providers.py  provider presets, API-key headers, fallback client
  sdk.py        plugin tool SDK and plugins/ loader
  recipes.py    trusted unattended runbooks: validated templates + scope/budgets
  evaluation.py offline scripted regression and live model evaluation suites
```

Phase 2 adds the local daemon (`python agent.py --daemon`), the event stream
(`--events`), model provider presets/fallback (`LOCAL_4GENT_PROVIDER`,
`LOCAL_4GENT_FALLBACK`) and the plugin SDK (`plugins/`). See
[`../V3_RUNTIME.md`](../V3_RUNTIME.md#phase-2-daemon-event-bus-providers-and-plugin-sdk).

Phase 3 adds read-only `desktop_wait`, reusable recipes under `recipes/`
(`/recipes`, `/task add --recipe`, daemon `GET /recipes` and `POST /tasks` with
`recipe`) and deterministic evaluation suites (`python agent.py --eval`). See
[`../V3_RUNTIME.md`](../V3_RUNTIME.md#phase-3-expert-unattended-operation-and-evaluation)
and [`../recipes/README.md`](../recipes/README.md).

## Local_4gent V2

Run from the project directory with the existing Bonsai server running:

```powershell
python agent.py
```

`Local_4gent.bat` (or `setup_wizard.py`) installs an `l4g.cmd` shim in
`%LOCALAPPDATA%\Local_4gent\bin`, adds that folder to your user `PATH`, and
runs the project's `.venv\Scripts\python.exe agent.py` from any terminal. It
forwards arguments and returns the agent's exit code, so previews and options
work the same way: `l4g --ui-preview`, `l4g --plain`, `l4g --no-worker`. Open a
new terminal after the first setup so it picks up the updated `PATH`.

Dependencies are installed once per project folder into `.venv`; later runs
skip pip when the installed packages already satisfy `requirements.txt`.
First-run/update setup uses the Windows PowerShell/WPF splash
(`scripts\splash.ps1`) with a provider dropdown, masked API key and Show/Hide
eye button, expandable live details and an explicit Y/N winget prompt when
Python is missing; it falls back to the console wizard (also the hidden,
Ctrl+V-friendly key prompt where each pasted character is shown as `*`, never
the key itself) if PowerShell/WPF is unavailable or `LOCAL_4GENT_NO_SPLASH=1`.
The shared first-run provider list is in `provider_catalog.json` and omits
Groq; the Groq backend preset remains available through `.env` or `/model`.

`Uninstall.bat` reverses the setup: it removes the generated `l4g.cmd` and its
user PATH entry, asks before deleting `.venv`, and deletes local data
(`.env`, `state/`, browser profiles, screenshots, traces) only after you type
`DELETE`. The project folder itself is left for manual removal.

### Terminal appearance

The startup banner uses the Rebecca ASCII artwork in
`assets/rebecca-ascii.txt` alongside the Local_4gent wordmark, model/context
details and a creator credit (default `Rick-ui-cell`, override with
the `LOCAL_4GENT_CREDIT` environment variable or the `name=` argument). The
banner fits the terminal width up to 113 columns, with a maximum portrait size
of 65 columns by 33 rows, and stacks the artwork above the title on narrow
terminals. Type `/art` for a larger view without the title. At 135 columns or
wider, it preserves every dot in the original. This command runs locally without
a model call.

Aurora is the default palette for dark terminals. Type `/theme` to see the
palettes, `/theme ember` for warmer colors, or `/theme daylight` for a light
terminal. Palette changes last for the session. To choose a startup palette
for this PowerShell window, set `$env:LOCAL_4GENT_THEME = "ember"` before
running the agent. The terminal keeps its own background and font.

Type `/help` for a compact command map (`/help all` adds detailed descriptions and the CLI reference; `/help cli` shows just the worker/daemon flags). A one-line status rail sits above the composer:
`READY` shows the model, active category, last context use and approval state
(plus the active background task count when any work is running or queued);
`WORKING` replaces it while a turn runs with the current activity, step, elapsed
time and stop hint; `ATTENTION` flags pending approvals or failed, blocked and
interrupted background tasks, also shows the active (running or queued) task
count when there is any, and its hint points to `approve`/`deny` or `/tasks`.
Narrow terminals drop metadata first, then shorten the detail and stop
hint instead of wrapping. The rail is plain ASCII when Rich is unavailable.

Replies are lean turns rather than boxed panels: a `LOCAL_4GENT` header carries
the status and elapsed time, ordinary prose and Markdown stay borderless, and a
thin `RECEIPT` line reports only harness-known facts (tool calls, tool time,
context use, answer completion). Tool calls collapse onto one completed-step
trail; only the command palette and approval cards use bordered cards. Use
`/details` to toggle successful tool output previews and `/trace` to see the
active log path. Rich handles colors and formatting on supported terminals.

In an interactive terminal, the status rail sits above the composer and typing
`/` opens a command palette between them. Keep typing to filter fuzzily by
command name, tag or description word; commands that take arguments show
suggestions after a space (try `/theme `, `/reasoning `, `/memory ` or
`/task add `). Up/Down move the selection, Tab completes without running, Enter
accepts a partial selection or runs an already-exact command, and Esc closes the
palette. The palette uses the active theme's colours.

Pending approvals appear as a bordered card between the rail and the input,
using the same amber attention rule as the preview. Focus always starts on
`Deny`: Left/Right moves focus (clamped at the ends, so it never wraps from
Details onto Approve), Enter selects, and `Details` expands the request ID, tool
and exact raw arguments without interpreting markup. With several pending
requests, Up/Down switches between them and resets focus to Deny. Typing
anywhere disarms card navigation until the field is empty again. You can still
type `approve <id>` or `deny <id>` directly; selecting a choice only returns that
same explicit command, so the approval policy and flow are unchanged. The card is
dismissed as soon as the prompt is answered, so it never lingers over the
follow-up turn; while an approved action executes, the status rail shows
`WORKING` with the action ID, and a new card appears only if the next turn asks
for another approval (with a fresh ID).

`/tasks` opens a read-only task inbox from the same state database, ordered for
action: `NEEDS ATTENTION` first (failed, blocked and interrupted tasks, with the
first line of their last result), then `ACTIVE` (running and queued work with
schedule or start time), then compact `RECENT` history (succeeded and cancelled).
`/task show <id>` renders one task's status, schedule, scope limits and last
result in the same borderless style, with next-step hints such as `/task runs`
and `/task retry`. `/task runs <id>` lists stored runs with status colours,
start/end times, results and compact recorded events. `/task add` confirms with
a lean `TASK QUEUED` block (task row, schedule, show/cancel hints and the
worker command) instead of the legacy one-line dump and raw `Scope: {...}`
dictionary. `/task retry` confirms with `TASK REQUEUED` and reminds you that
previous side effects may already exist; `/task cancel` shows `TASK CANCELLED`
for queued work or `CANCEL REQUESTED` for a running task (an in-flight action
may finish). Headless callers still get the existing runtime command output.
Queuing, cancelling and retrying change the same store fields through the
existing state methods, and the inbox never changes scheduling, permissions or
task state. The attention rail uses the same failed/blocked/interrupted rule.
Inbox, detail, run history and task-command confirmation rendering live in
`cli_tasks.py`.

### Full-screen TUI

On an interactive terminal `python agent.py` (or `l4g`) opens an
alternate-screen TUI. The startup banner above is unchanged; below it, a fresh
session shows a borderless `NEW SESSION` landing block with the session ID and
a short `START` list (`/tasks`, `/sessions`, `/help`). A resumed session shows a
compact `SESSION` header and the most recent turns under `HISTORY` (older
messages collapse into `… N earlier messages · /history shows all`); `/history`
renders the complete conversation again. The status rail, approval card and
command palette sit between the transcript and a boxed input that keeps the
same `/` palette and approval-key behaviour as the inline composer. Task
views render in the transcript like other output. Leaving the TUI (exit,
Ctrl+C, or an error) restores the normal terminal screen.

Transcript blocks in the TUI:

* **Thought.** Streamed reasoning is one foldable block: `+ Thought · 2.3s`
  collapsed and `- Thought · 2.3s` expanded to the muted reasoning text plus
  per-step timing/cache telemetry. While it streams the header reads `Thinking`.
  Empty or whitespace-only reasoning is dropped.
* **Tool calls.** Every tool call has its own block. Successful calls and
  pending approvals start collapsed as a single header line,
  `+ terminal_run · 0.8s · 14 lines [dir]`, with a bracketed primary argument
  hint; raw arguments and result code stay hidden until the block is expanded.
  Errors, timeouts and denials expand automatically. Expanding shows the exact
  arguments and the result body; terminal tools (`terminal_run`,
  `terminal_send`, `run_shell_command`) expand as `COMMAND` and `OUTPUT`
  sections, with the command preview capped to its first lines and a note for
  any hidden remainder. Display text is capped head-and-tail at
  12,000 characters (the model still receives the normal tool result, and
  traces omit the display text unless `HARNESS_TRACE_CONTENT=1`).
  `browser_type` and `type_text` never reveal typed text or results, and
  sensitive argument keys (`password`, `token`, `api_key`, ...) are masked.
  `/details` toggles whether new Thought and tool blocks start expanded.
* **Trace tree.** Consecutive Thought and tool blocks are drawn as one
  connected chain: the first header starts with `┌─`, intermediate headers use
  `├─`, the last uses `└─`, and expanded detail lines continue the `│` rail
  while another block follows. A non-trace block such as a reply or user
  message closes the chain; a lone block shows the closing `└─` branch.

Keyboard controls (the mouse is optional):

| Key | Action |
| --- | --- |
| `Ctrl+Up` / `Ctrl+Down` (also `Shift+Up` / `Shift+Down`) | Move block focus between foldable blocks |
| `Enter` or `Space` on a focused block | Toggle that block in place |
| `Ctrl+B` | Focus the background dock / return to the input (wide terminals) |
| `Up` / `Down` (also `Left` / `Right`) in the dock | Move the dock selection |
| `Enter` in the dock | Activate the selected button or expand a task |
| `Esc` | Return focus to the input; closes the picker or palette first |
| `PgUp` / `PgDn` | Scroll the transcript |
| `Ctrl+Home` / `Ctrl+End` | Jump to the top / follow new output again |
| `Esc Esc` (or `Ctrl+C` during a turn) | Stop the running turn |
| `Ctrl+C` at an idle prompt | Exit |

Scrolling up stops following new output until you scroll back to the bottom
(or press `Ctrl+End`). Once a block has focus, the rail hint switches to the
block keys; typing a character returns focus to the input and keeps that
character. Clicking a block header toggles it, clicking a block body selects
it, the mouse wheel scrolls, and clicking the rail, input box or its borders
returns to the input. In the background dock, clicking a button or task row
activates it, clicking a blank area focuses the dock, and the mouse wheel
moves the dock selection; typing anywhere returns focus to the input.

**Theme surface.** The full-screen TUI paints the active theme's backdrop
(`aurora` midnight, `ember` charcoal, `daylight` paper) across the whole
window. The palette, approval card, session picker and assistant reply text sit
on the matching raised surface, and `/theme` recolours the backdrop and
transcript in place; `daylight` also uses dark default text so prose and typed
input stay readable on paper. The startup banner keeps its natural panel width
so on very wide terminals its right-hand wordmark and details are not clipped.
Aurora's identity colour is teal (`#54c4b6`) instead of purple; the rest of the
palette is unchanged.

**Dashboard header.** When the terminal leaves at least 40 columns beside the
existing banner, the free space is filled with two live telemetry panels:
`SESSION STATUS` (session ID, host, engine, browser, uptime, commands) and
`GPU SPECS` (VRAM bar and GPU name from `nvidia-smi` when present, token speed
and KV-cache usage from the last model response, context usage, and status).
Metrics that are unavailable show `—` quietly. GPU sampling runs on a
background daemon thread at a low interval and never blocks the UI. On narrow
terminals the telemetry panels are hidden and the banner stays as before. On
tall terminals where at least eight transcript rows remain below the header,
the banner and telemetry band are pinned above the scrolling transcript so the
dashboard stays live during a conversation; on shorter terminals the header
scrolls with the transcript so the input and footer always fit.

**Background dock.** On terminals at least 120 columns wide, a 40-column
`BACKGROUND` dock stays visible on the right side of the TUI, with the main
transcript, cards, input and status rail in the columns to its left (a pinned
dashboard header spans the full width above both). It shows three live
sections:

* `WORKER` — the embedded terminal worker (on/off/paused/running, last job) with
  `Turn on`/`Turn off` and `Run due now` controls.
* `DAEMON` — the separate loopback daemon discovered from `state/daemon.json`
  (`running` with host/port/pid/uptime or quietly `off`) with
  `Start`/`Stop`, `Status` and `Health` controls.
* `TASKS` — the same attention-first grouping as the task inbox with per-task
  controls: expand a task to see its prompt, last result, recent runs,
  `Details`, `Runs`, `Cancel`, `Retry` and `Run now` (queued tasks), plus
  `Queue task` (points at `/task add ...`) and `Open inbox` (adds the inbox to
  the transcript).

Actions are explicit wrappers over the existing `/worker`, `/task` and daemon
operations, so scheduling, runtime locks, permissions, approval policy and
retry side-effect warnings are unchanged. Retry re-queues with the task's
original stored permissions; cancel asks an in-flight task to stop; `Run now`
marks a queued task due immediately and asks the worker to claim it. A short
status note under the sections reports each result (or a quiet fallback when a
worker/daemon is unavailable). Sampling and daemon probes run on background
daemon threads at a low interval and never block typing or rendering. Narrow
terminals below 120 columns and test/no-store hosts hide the dock and use the
full width; the dock is implemented in `cli_background.py` and covered by
`tests/test_background_dock.py`.

**Sizing.** The TUI reads the terminal size live and reflows when the window
is resized: transcript blocks (including the landing page and history), the
status rail, cards and the boxed input fill the window width from 20 columns
upward, so wide full-screen terminals are used instead of leaving the right
half empty. The status rail sits below the input box as a footer, while
approval and command cards stay above the input. The status rail, at least one
transcript row and the input box always fit: the approval card and command
palette shrink to fit (dropping details first, then the palette), the picker
shows fewer rows, and if an approval card cannot show its summary and all
three action buttons at once, the card says the terminal is too short and
approval has to be typed (`approve <id>` / `deny <id>`).

`/sessions` opens a `SESSIONS` overlay above the input. Type to filter by
session name, ID or first message; `Up`/`Down` move, `Enter` switches to the
selected session (the current session just closes the overlay), `Ctrl+N` starts
a new session and `Esc` closes it without changing anything. Unnamed sessions
show their first user message as the row label. Rows include message count and
relative age, and the selected session's preview appears underneath.
`/new`, `/reset`, `/session new` and switching sessions replace the current
transcript with a clean launch-like view (banner plus the fresh landing page or
resumed history) instead of appending to the previous conversation. Changing
models with `/model` updates the confirmation and status rail without
redrawing the banner. `/session new|use|delete` and every typed command keep
working as before.

Fallback: `--plain`, `LOCAL_4GENT_TUI=0`, `TERM=dumb`, redirected stdin/stdout,
or a Python environment without `prompt_toolkit` skip the full-screen TUI and
run the existing inline composer (status rail, palette and approval card above
the prompt). `LOCAL_4GENT_PLAIN_INPUT=1` additionally keeps the plain `input()`
prompt with a static approval card above it. In the inline path Thought blocks
remain one-line summaries rather than collapsible blocks. The TUI host lives in
`cli_tui.py`, dashboard telemetry in `cli_telemetry.py`, and the background
dock in `cli_background.py`; `tests/test_tui.py` covers ANSI capture, block
toggling, picker filtering, approvals, controls, telemetry and the fallback
paths, while `tests/test_background_dock.py` covers the dock sections,
selection, controls, responsive visibility and store `run_now`.

Typed commands work the same way in every mode. The inline composer, approval
card and task inbox live in `cli_composer.py`, `cli_approvals.py` and
`cli_tasks.py`; checks are in `tests/test_cli_composer.py`,
`tests/test_phase3_ui.py` (rail and turn rendering), `tests/test_phase4_ui.py`
(approval cards and selection), `tests/test_phase5_ui.py` (task inbox and
attention status), `tests/test_phase6_ui.py` (task-command confirmations, run
history, malformed task data and broken-store fallbacks) and `tests/test_tui.py`
(full-screen TUI and fallbacks).

Preview the lean CLI visual language without starting a model, worker or
session:

```powershell
python agent.py --ui-preview
python agent.py --ui-preview --theme ember --width 60
python agent.py --ui-preview --theme daylight --bg none
python agent.py --ui-preview --bg "#101418"
python agent.py --ui-preview --surface "#1f2a3d"
python agent.py --ui-preview --plain --width 40
```

The gallery shows the status rail, command palette, step trail, receipt, task
inbox, approval card and outcome copy at 40–100 columns. It uses the existing
Aurora/Ember/Daylight palette roles (`focus`, `identity`, `meta`, `rule`, `ok`,
`attention`, `error`); `--plain` renders the borderless ASCII fallback.

Because the terminal's own background can hide how a palette reads, the preview
paints a full-width backdrop behind every row so the surface can be judged
consistently. `--bg auto` (the default) picks midnight for Aurora, charcoal for
Ember and paper for Daylight; `--bg none` uses your real terminal background,
and `--bg` also accepts `black`, `midnight`, `charcoal`, `paper` or a
`#rrggbb` colour.

Bordered surfaces (the command palette and approval cards) sit on a slightly
lighter raised fill derived from that backdrop, so they stand out without a
new accent colour. `--surface auto` (the default) picks the lighter shade,
`--surface none` turns the fill off, and `--surface #rrggbb` sets it directly.
Both the backdrop and the surface fill are preview-only: the live CLI never
paints its own background. The preview does not change the banner or any
approval behaviour; the live REPL uses the same rail, header, step-trail, prose
and receipt primitives while keeping the terminal's own background.
Implementation and rendering checks live in `cli_design.py` and
`tests/test_ui_design.py`.

Use `/reasoning` to see the current reasoning effort, or
`/reasoning <low|medium|high|xhigh|default>` to select it for later requests.
The choice is saved in the state database and applies to interactive turns,
workers and the daemon. `default` omits the request field so the model/server
decides. Bonsai accepts `low`, `medium` and `xhigh`; its template rejects
`high`, so Local_4gent sends `high` as `xhigh` for Bonsai models.
The CLI respects `NO_COLOR` and works without Rich in plain text.

### Windows desktop navigation

The `desktop` toolset lets models, including Bonsai, observe and navigate
native Windows applications through Windows UI Automation. If needed, install
its optional desktop dependencies:

```powershell
python -m pip install pywinauto pywin32 pyautogui psutil
```

Try asking: `Open Notepad, type a short test note, and verify what's in it without saving.`
The agent can launch the app, inspect its accessible controls, select an Edit
or Document control by ID, type into it, and inspect the result. To read
accessible field/document text (not just control labels), `desktop_inspect`
accepts `include_text=true`.

| Tool | Purpose |
| --- | --- |
| `desktop_list_windows` | List visible windows and their IDs |
| `desktop_inspect` | Read window controls, bounds, focus, and optional text |
| `desktop_focus_window` | Activate an observed window and inspect it |
| `desktop_click` | Physically click an observed, visible control |
| `desktop_type` | Focus an Edit/Document control and type literal text |
| `desktop_press_key` | Navigate with allowed keys and shortcuts |
| `desktop_scroll` | Scroll an observed control using the mouse wheel |
| `desktop_drag` | Drag between observed controls or a bounded in-window offset |
| `desktop_move_resize` | Move/resize an observed window within screen bounds |
| `desktop_clipboard` | Get/set/clear the text clipboard (untrusted data) |
| `desktop_look` | Annotated screenshot with numbered targets and logical coordinates |
| `desktop_click_point` | Click a label or point grounded in a fresh `desktop_look` |
| `desktop_verify` | Screen-diff and/or text assertion against a baseline |
| `desktop_wait` | Read-only wait (max 15s) for text, a window, close, title or screen change |

Control IDs expire on the next observation/action. Input is tied to the current
foreground window and rechecked against the control's live identity, bounds,
enabled state, and point hit-test. Actions return a fresh observation; they do
not by themselves prove the user's task succeeded. UIA runs in a dedicated,
serialized worker, with a bounded report, query filter, and pagination. Protected
inputs, obvious destructive/payment/send controls, browser windows, shell
windows, and secure Windows dialogs are blocked in this toolset. The
`browser_*` tools drive only the dedicated automation Chrome window; to open a
page or search in another installed browser (for example Brave), use
`open_application("Brave", "https://search.brave.com/search?q=...")`, which
resolves the executable via PATH / Windows App Paths and passes the URL as an
argument. The desktop guards
reduce accidental actions; they are not a security sandbox or a replacement for
user authorization. The legacy mouse and keyboard tools remain available in
the system toolset, but the prompt directs the model not to guess coordinates.

UI Automation exposes accessibility data, not pixels. Custom-rendered apps,
games, some elevated windows, or an unavailable/locked Windows session can
provide incomplete or no controls. For visual observations, the agent can now
use `take_screenshot` (desktop/system toolsets) or `browser_screenshot` (browser).
GUI automation still requires an interactive desktop; this change does not add
a background scheduler or remote gateway.

### Screenshot vision

When using a compatible OpenAI-style vision endpoint (such as Bonsai's local
llama-server with its multimodal projector loaded), the screenshot tools send
one actual image in the next inference request alongside the intact tool-call
history. The original screenshot is saved in `screenshots/`; the transmitted
image is resized to a configurable maximum edge, uses PNG or JPEG, and is
discarded after that inference. Raw pixels/base64 are not serialized into chat
history or tool traces. The screenshot result shows original/transmitted sizes.
Prefer structured UI inspection for routine navigation; screenshots cost more
context and can become stale after a UI change. For privacy, remote endpoints
do not receive screenshots unless explicitly opted in. If a model has no vision
projector, set `LLM_VISION_ENABLED=0`.

### Prompt cache, responsiveness and input

The interactive loop is tuned for a local server's prefix cache instead of
re-evaluating the whole prompt on every step:

* **No blocking startup.** MCP servers connect on a background daemon thread.
  `list_mcp_servers` / `reload_mcp_servers` are available immediately and each
  server's tools are added to the live registry when its connection finishes.
  Server stderr goes to `state/mcp-<server>.log`, and startup failures are shown
  at the next prompt instead of corrupting it.
* **Stable toolsets.** Tool schemas sit at the start of the cached prompt
  prefix, and llama.cpp re-reads the whole conversation whenever the tool list
  changes. Every built-in category (diagnostics, browser, files, system,
  desktop, office) is therefore exposed from the first request and never
  swapped or routed mid-session. The large external MCP toolset stays opt-in:
  when the model needs it, `select_toolset` appends it once at the end of the
  tool list (the oldest optional add-on is dropped after
  `AgentConfig.max_loaded_categories`, default 4). Loopback requests send
  `cache_prompt: true`.
* **Cache-aware telemetry.** `llm_response` reports `cached_tokens`,
  `new_prompt_tokens`, `first_token_s`, `elapsed_s`, `prompt_tps` and `gen_tps`
  (from `prompt_tokens_details.cached_tokens` or llama.cpp `timings`). The CLI
  shows a compact `Step N · time · prompt (cached) · new · tok/s` line.
* **Stable system prompt.** Saved memory and unattended-job scope/safety notes
  are appended as a transient trailing note (not stored in history), so changing
  them never invalidates the system+tools prefix.
* **Streaming and immediate stop.** Streamed text is previewed live with elapsed
  time and a stop hint. Cancel (Ctrl+C or double-Esc) returns immediately and
  closes local request sockets — including a request still waiting for its first
  token — so the server sees the disconnect. `LLM_FIRST_TOKEN_TIMEOUT` and
  `LLM_IDLE_TIMEOUT` bound stalls, and a long timeout is not retried blindly.
* **Context hygiene.** Compaction starts at 72% of the usable window, old tool
  results are shortened first, and the loop caps any single tool result
  (`AgentConfig.max_tool_chars`, default 12,000; the registry's own limit
  remains `MAX_TOOL_RESULT_CHARS`).
* **Input UX.** On a real terminal the prompt uses `prompt_toolkit`: `/`
  completion for commands and common options, persistent input history in
  `state/input_history.txt`, and Up/Down history search. Set
  `LOCAL_4GENT_PLAIN_INPUT=1` to force the plain `input()` prompt.

### Runtime

The model configuration and public `run_agent(...)` signature are unchanged.
All built-in toolsets are available from the first request, so a typical RAM
question requires one tool call and two model responses instead of a separate
category-selection response. Diagnostics still run only when the model
requests a tool.

| New tool | Purpose |
| --- | --- |
| get_memory_info | Total, available and used physical RAM; optional swap metrics |
| get_system_info | OS, processor name, cores, current CPU usage and RAM |
| get_gpu_info | NVIDIA VRAM, utilization and temperature; Windows adapter fallback |
| get_disk_info | Free/used capacity for mounted drives or a particular path |
| get_network_info | Local adapters, IP addresses, link state and speed |
| get_process_usage | Top processes by resident memory or sampled CPU usage |
| get_file_info | Exact path, size, type and modification time |
| list_directory_details | Paginated folder details |
| search_file_text | Bounded literal text search with matching line numbers |

RAM and disk sizes use GiB (1024^3 bytes); VRAM and process RAM use MiB.
Unavailable readings are null or explicitly described. Network link state is
not a test of internet connectivity. Process visibility depends on local permissions.

**Reliability:** nonzero shell exits and PowerShell failures are classified as
errors. Three failed calls in the same tool family block that approach for the
turn; five consecutive failures stop the turn. Shell timeouts halt further
execution and leave the persistent session available to inspect or close.
Malformed tool-call JSON and truncated model tool calls do not execute.
PowerShell commands are evaluated in the existing session, preserving variables.

**Approvals:** pending requests render as a card above the composer (or as a
static card when the plain prompt is used). The card starts focused on `Deny`;
use Left/Right and Enter to choose a displayed action, or type the explicit human
terminal commands `approve <id>` or `deny <id>` (the ID is optional if only one
request is pending). `Details` expands the exact raw arguments. Approving always
takes deliberate navigation; the model has no approval-resolution tool or
single-key approval shortcut. In the TUI an approved action appears as a live
collapsible tool block while it runs and collapses when it succeeds (failures
expand); the plain/inline path prints approved terminal actions as a boxed
`APPROVED` card with `COMMAND` and `OUTPUT` sections. Destructive-pattern checks cover
one-shot and persistent shell entry points. Payments require the item, amount,
page URL and inspected button selector; a token is valid for only one matching
click. These checks reduce accidental actions during ordinary tool use. Arbitrary
shell access, desktop interaction, and external MCP servers remain powerful
and are not a security sandbox. Review risky commands before approving them.

**Tracing:** logs retain tool names, timings, status and token counts by default.
Set `HARNESS_TRACE_CONTENT=1` to opt in to raw prompts, arguments and result
previews for local debugging. Old transcripts are unchanged.

**Tests:** `python -B -m unittest discover -s tests -v` runs the original tests
and V2 regression tests without loading Bonsai or external MCP servers.

## What changed vs. the old loop

| Old behaviour | Harness behaviour |
| --- | --- |
| `startswith("ERROR")` everywhere | `ToolResult.kind` (`ok/error/timeout/pending/denied/unknown`) |
| tool call could hang forever | per-tool timeout, then a clear timeout result |
| pipes decoded with the console code page | UTF-8 + `errors="replace"`; a glyph can't kill the reader |
| sleep after `terminal_send`, hope output arrived | `terminal_run` waits for a unique end marker |
| trim by message count, may orphan tool messages | `repair()` + trim only at turn boundaries |
| no way to stop a generation | streaming + `Cancelled` checked between chunks |
| only `print()` for debugging | JSONL trace of every request/tool/token/compaction |
| retry only on `URLError` | retry on connection/timeout/5xx, with backoff |

## Using it directly

```python
from harness import Agent, AgentConfig, OpenAIClient, Trace
from harness.adapters import build_registry

client = OpenAIClient(base_url="http://127.0.0.1:8080/v1", model="bonsai-2.5-27b", num_ctx=32768)
agent = Agent(client, build_registry(), system_prompt, trace=Trace())
result = agent.run("open the downloads folder")
print(result.text, result.status, result.usage)
```

`result.status` is one of `ok`, `cancelled`, `halted_approval`, `denied`,
`max_steps`, `max_tool_calls`, `verification_loop`, `timeout`, `tool_timeout`,
`tool_failure`, `incomplete`, `error`, `empty`.

`observer(event_type, data)` receives `turn_start`, `llm_request`,
`llm_response`, `tool_call`, `tool_result`, `toolset`, `toolset_dropped`,
`context_shrink`, `context_refreshed`, `compaction`, `llm_retry`,
`duplicate_blocked`, `verification_loop`, `turn_end`, `error`.

`cancel` can be a `threading.Event`; it is checked between streamed chunks and
between tool calls, and local HTTP requests are aborted by closing their socket
so cancellation is prompt even while waiting for the first token. `on_token`
receives streamed assistant text; `context_note` adds a transient trailing user
note that is sent to the model but never written to history.

## Terminal semantics

* `terminal_run(command, timeout=30)` — preferred. Returns when the command
  finishes, with `exit_code`, `ok`, output, or a timeout notice.
* `terminal_send` / `terminal_read` — only for interactive programs (REPLs,
  prompts, servers). Reads stop when the stream has been quiet for a moment.
* `terminal_close` — kills the shell **and its children** (`taskkill /T`).

PowerShell is started with `-NoProfile` by default so a shell profile (e.g.
fastfetch) cannot pollute the agent's output. Set
`HARNESS_TERMINAL_PROFILE=1` to keep the profile, `HARNESS_SHELL=...` to
override the shell.

PowerShell commands are sent as base64 and expanded inside a script block, because
PowerShell reads a redirected stdin using the console code page.

## Environment

| Variable | Default | Meaning |
| --- | --- | --- |
| `HARNESS_TRACE` | `1` | set `0` to disable JSONL traces |
| `HARNESS_TRACE_CONTENT` | `0` | set `1` to include sensitive raw content when debugging |
| `HARNESS_TERMINAL_PROFILE` | `0` | `1` loads the PowerShell profile |
| `HARNESS_SHELL` | auto | shell command override |
| `LLM_MAX_RETRIES` | `3` | transient LLM retries |
| `LLM_FIRST_TOKEN_TIMEOUT` | `180` | seconds to wait for response headers/first token before aborting (`0` falls back to `LLM_TIMEOUT`) |
| `LLM_IDLE_TIMEOUT` | `90` | max gap between streamed chunks after the first token (`0` disables) |
| `MAX_TURN_SECONDS` | `900` | wall-clock budget per user turn |
| `LOCAL_4GENT_MAX_TOOL_ITERATIONS` | `60` | max model/tool steps per interactive turn (`config.MAX_TOOL_ITERATIONS`) |
| `LOCAL_4GENT_MAX_TOOL_CALLS` | `60` | max tool calls per interactive turn (`config.MAX_TOOL_CALLS`) |
| `LLM_BASE_URL` | `http://127.0.0.1:8080/v1` | OpenAI-compatible llama-server endpoint |
| `LLM_MODEL` | `bonsai-2.5-27b` | model alias sent in requests |
| `LLM_NUM_CTX` | `32768` | context window used for budgeting (match `-c`) |
| `LLM_VISION_ENABLED` | `1` | send screenshot pixels to compatible local endpoint; `0` disables |
| `LLM_VISION_MAX_EDGE` | `1280` | maximum transmitted image dimension (640–1920) |
| `LLM_ALLOW_REMOTE_VISION` | `0` | explicit opt-in to screenshot transfer to non-local endpoints |
| `LOCAL_4GENT_REASONING_EFFORT` | unset | initial reasoning effort (`low`, `medium`, `high`, `xhigh` or `default`); `/reasoning` overrides and saves it |
| `LOCAL_4GENT_PLAIN_INPUT` | `0` | set `1` to disable the `prompt_toolkit` prompt (no slash completion/history) |
| `LOCAL_4GENT_TUI` | `1` | set `0` to skip the full-screen TUI and use the inline composer |
| `LOCAL_4GENT_INPUT_HISTORY` | `state/input_history.txt` | input history file used by `prompt_toolkit` |

## Tests

```
python -m unittest discover -s tests -v
```

No model or network needed; the LLM is a scripted fake. The terminal tests
spawn a real PowerShell and are skipped off Windows.
