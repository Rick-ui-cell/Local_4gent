# Local_4gent V3 runtime

The existing interactive agent automatically restores its active conversation and category from a local SQLite database. The previous terminal appearance and interactive tool/approval flow remain. V3 adds persistent sessions, memory, a task manager/scheduler, permission profiles, a background worker, crash recovery, automatic memory extraction, guarded unattended mouse/keyboard control, and an optional Windows logon startup task.

## Start

1. Start Bonsai's local OpenAI-compatible server (configured in config.py), or configure a remote provider with an API key in `.env`.
2. Open a PowerShell terminal in the Local_4gent project and run:
   `python agent.py`
3. Queued and scheduled jobs run automatically in that same interactive terminal through the embedded background scheduler. Manage it with `/worker` (`status`, `on`, `off`, `run`); `python agent.py --no-worker` disables auto-start. An optional headless worker is still available as `python agent.py --worker` (or `--once` for one due job), and the logon startup task is optional.

The interactive scheduler and chat turns share one runtime and serialize agent execution with a thread-aware OS file lock. If a scheduled job is running, chat requests, `/model` switches and manual approvals are temporarily refused; task management commands remain available. Background worker output goes to `state/worker.log`; completion and error notices are queued and shown between prompts instead of printing over the composer. Do not run additional bridge processes calling the tools directly during unattended work.

## Sessions and memory

- `/model`: show the active provider, model, endpoint, context budget, output limit and whether the required API key env var is set (never the key itself). `/model deepseek|groq|gemini|sarvam|local` switches provider, validates the required key/model, rebuilds the client, refreshes the context window and banner, and persists the choice in SQLite. `/model provider model` saves a per-provider model override; `/model default` clears it. Secrets stay in `.env`/environment. The persisted provider wins over `LOCAL_4GENT_PROVIDER`, and automatic memory, worker and daemon runs use it.
- `/worker`: `status` shows whether the in-terminal scheduler is on, the current/last job and the log path; `on` starts/resumes automatic claiming (and clears a stale `--stop` pause); `off` stops claiming new work while letting an active job finish; `run` runs one due task now. The palette suggests all four actions.
- `/reasoning`: show the reasoning effort and available options. `/reasoning low|medium|high|xhigh` selects it and `/reasoning default` lets the model/server decide. The choice is saved in state and applies to later interactive, worker and daemon requests. OpenAI-compatible providers receive `reasoning_effort`; native Ollama receives `think`. For Bonsai, `high` is sent as `xhigh` because its template rejects `high`.
- `/persona`: show the active reply persona, switch with `/persona <name>`, return to the neutral assistant voice with `/persona off`, or list installed personas with `/persona list`. The default is neutral (`off`). The choice is persisted in SQLite and applies to later interactive, worker and daemon turns. Built-in and user-supplied personas are markdown files in `personas/`; the optional `personas/rebecca.md` adds an energetic, blunt, loyal reply style with no roleplay actions or catchphrase spam.
- `/sessions`: list all sessions.
- `/session new Coding`: create and switch to a new named session.
- `/session use ID`: resume an existing session.
- `/session delete ID`: remove a session. `new` or `reset` starts a separate session.
- `/remember editor=Notepad`: store a cross-session preference in the bounded `MEMORY` store.
- `/memory`: show both stores with usage (`MEMORY [n/2200]`, `USER [n/1375]`) and the automatic-extraction state. `/memory show [memory|user]` shows one store. `/memory clear memory|user` permanently removes that store's entries from the local state database (conversation history is not deleted) and reports the count and resulting usage. `/memory auto on|off`: enable or disable automatic extraction.
- `/forget editor`: remove one memory and stop automatic extraction from re-learning that key.

### Persistent memory (Hermes-style)

Two curated, bounded SQLite stores persist across sessions:

- `memory` (limit 2,200 characters): the agent's notes — durable environment facts, project conventions, lessons learned. It also holds automatic-extraction entries and `/remember` entries.
- `user` (limit 1,375 characters): the user's durable profile and preferences.

The agent edits them with the `memory` tool (in the core `memory` category alongside `session_search`). Calls accept a `target` (`memory` or `user`) and an atomic batch of up to 12 `operations` (`add`, `replace` with `old_text`/`content`, `remove`); a single `action`/`content`/`old_text` form is also accepted. Writes validate every entry: 2–1,000 characters, one line, duplicate detection, credential/secret/URL-secret rejection, and rejection of prompt-injection or approval-bypass wording. A failed operation rolls back the whole batch and returns a short usage error (`MEMORY [0/2200]`, `USER [0/1375]`); a successful call returns the updated store and usage. There is no automatic LLM-driven review or write-approval staging: writes happen only when the model calls the tool or the user runs a memory command, and unattended worker jobs cannot call `memory` or `session_search`.

Memory is sent to the model as bounded preference data and can never change tool permissions or instructions. The fixed system prompt stays cacheable; both stores are attached as a transient trailing note on each request with usage labels (`MEMORY [842/2200]`, `USER [120/1375]`), never saved into conversation history or the system prompt, so changing memory does not invalidate the server's cached prompt prefix. Worker jobs receive the same trailing memory note. Older databases are migrated in place; existing rows keep their keys/source/created values and become `memory` entries. Never store passwords, tokens, or sensitive credentials. Session history, memory, and task run histories/results may contain private tool output; they are local plaintext SQLite, not encrypted or synchronized. Deleting a record is not forensic erasure.

### Past-session search

`session_search(query, limit)` searches saved conversation messages and session titles for up to 8 keywords and returns up to 10 matches with bounded snippets, session IDs, roles and timestamps. Messages are indexed in an FTS5 table (`session_fts`) whenever a session is saved, re-indexed when content changes, and removed when a session is deleted; existing sessions are backfilled on startup. Tool messages are not indexed. If FTS5 is unavailable or the search table is missing, a case-insensitive LIKE scan over saved sessions answers instead. Snippets are untrusted data.

### Automatic memory extraction

After a normal completed interactive turn, the agent extracts durable user preferences from the **user's message only** — never from tool output, files, websites, or assistant text. It captures explicit statements such as `remember that my editor is Notepad` or `remember editor=Notepad`, and clear durable preferences such as `I prefer dark mode`, `I always use Vim for quick edits`, or `my name is ...`.

- Automatic facts use an `auto.<hash>` key (or the explicit `key=value` key) and are stored with `source=auto` and the originating session ID. `/memory` marks them with `[auto]`.
- At most 3 facts are added per turn and 100 automatic facts are kept. `auto.<hash>` is derived from the normalized statement, so repeating the same preference does not duplicate it.
- Questions, reminder-style commands (`remember to ...`), URLs, credential-like text (`password is ...`, API keys/tokens, card/SSN-like numbers) and anything over 240 characters are skipped. `/remember` applies the same credential checks.
- Manual `/remember` entries are never overwritten by automatic extraction. `/forget` adds a suppression record, so later conversation cannot silently re-learn a forgotten key until you explicitly `/remember` it again.
- Toggle extraction with `/memory auto on|off` (saved per state database), or set `LOCAL_4GENT_AUTO_MEMORY=0` before state is created to default it off.
- Only the interactive REPL extracts memories. Unattended worker jobs do not modify memory.
- Automatic facts are written only to the `memory` store and respect its 2,200-character budget; the `user` store is edited only by the agent's `memory` tool (or future explicit commands). Clearing a store suppresses automatic re-learning of its keys, just like `/forget` for one key; an explicit `/remember` clears that key's suppression.

### Reply persona

The active persona is appended to the system prompt as a boundary-wrapped style-only overlay; switching persona takes effect on the next turn. It controls only the tone of direct replies to the user: it never overrides safety rules, permissions, approval gates, verification, honesty or any other instruction. Text typed into external apps (WhatsApp, Gmail, code editors such as Colab, filenames, websites, uploads or commands) must stay clean and match the user's exact request; persona voice is never added there unless the user explicitly asked for that wording. Existing databases without a `persona` setting default to neutral (`off`); `/persona off` stores the neutral choice and removes the overlay entirely.

### Faster interactive chat

- The prompt appears before MCP servers connect; they finish loading in the background, and any failure is shown at the next prompt. Server stderr is written to `state/mcp-<server>.log`.
- The toolset is hybrid and cache-friendly. Six core categories — browser (23), diagnostics (7), files (2), system (10), desktop (12) and memory (2), 56 tools total — are exposed from the first request and stay fixed for the session. `get_display_info` reports physical-pixel monitor bounds, work areas, native modes, orientation, refresh rate and DPI/scale; `api_request` sends bounded REST calls with non-GET/HEAD approval and `${ENV:NAME}` header credentials resolved only at request time. `set_alarm(time, label, action)` schedules native one-shot Windows alarms through Task Scheduler (no UWP Clock automation): times like `7:30 AM`, `22:00` or `in 10 minutes`, verified after registration, with `action="list"` and `action="cancel"`. Firing shows a topmost reminder and loops a Windows alarm sound until dismissed, then removes its own task and manifest. Larger or rarer groups (`files_extra`, `desktop_extra`, `system_extra`, `office`, external `mcp` tools) are opt-in: when a task needs one, the model calls `select_toolset` once and that category stays loaded for the rest of the session (up to 6 optional categories). Tool schemas sit at the start of the cached prompt prefix, so categories are never swapped per turn and the model server can reuse its prompt cache.
- The harness reads the model server's real context window from `/v1/models` (`meta.n_ctx`) or `/props` and uses `min(LLM_NUM_CTX, server_n_ctx)`, showing a notice when they differ. Provider presets carry their own default window when `LLM_NUM_CTX` is not set explicitly: local Bonsai 32K (capped by the live server probe, e.g. 20K), Groq 131,072 and DeepSeek/Sarvam 1,000,000. Setting `LLM_NUM_CTX` always wins and is never reduced by a preset. Cloud reply budgets default to 4,096 tokens, or 32,768 for DeepSeek and Sarvam (`LLM_MAX_TOKENS` overrides). The server is re-probed at the start of every turn (`/c` too), so restarting llama-server with a different `-c` refreshes the agent's budget immediately instead of keeping a stale startup value; a failed probe keeps the last known good value. Conversation history is kept intact; the request path never trims by message count, and compacts by tokens at 90% of usable context (`LOCAL_4GENT_COMPACT_AT`, default `0.90`; at 32K with the 2048-token reserve that is 27,648 tokens). Compaction splits at a turn boundary when possible, or inside a long assistant/tool turn at a safe non-tool boundary; in the same pass it accounts for system prompt + tool schemas and elides older oversized tool results or image attachments. A no-op pass does not reset the real prompt counter or claim a cache rebuild. `/c` uses the same logic. If the model stops with `done_reason: length` and no text or tool calls (all reply budget spent on reasoning), the harness compacts for real and retries once; if nothing can be freed it returns an actionable message instead of "(no reply)".
- Model providers: the active provider defaults to Groq Cloud (`LOCAL_4GENT_PROVIDER=groq`, `https://api.groq.com/openai/v1`, default model `qwen/qwen3.8-27b`, overridable with `LOCAL_4GENT_GROQ_MODEL`). `GROQ_API_KEY` is read from the process environment or the gitignored project-root `.env` file (never stored in SQLite, traces or logs); remote screenshots stay off unless `LLM_ALLOW_REMOTE_VISION=1`. The local Bonsai provider is unchanged: set `LOCAL_4GENT_PROVIDER=local` and start llama-server as before. DeepSeek's official API is a first-class preset: `LOCAL_4GENT_PROVIDER=deepseek` with `DEEPSEEK_API_KEY` in the environment or `.env` (base `https://api.deepseek.com`, model `deepseek-flash`, 1M context, 32K output, thinking enabled by default; `/reasoning low|medium|high|xhigh` maps to `low|high|high|max`). Assistant `reasoning_content` is captured from streaming and non-streaming replies, persisted with the message (including across restarts and compaction of kept messages), and sent back on DeepSeek tool-carrying requests as the API requires. Sarvam Token Factory is also a first-class preset: `LOCAL_4GENT_PROVIDER=sarvam` (or `/model sarvam`) with `SARVAM_API_KEY` in the environment or `.env` (base `https://api.sarvam.ai/v2`, default model `deepseekv4.1-flash-1214`, 1M context, 32K output; also serves `sarvam-105b`, `sarvam-105b-conversations`, `glm5.3-flash`, `gemma4` and `kimi-k3.1-pro`). Requests send both `Authorization: Bearer` and `api-subscription-key`; reasoning effort maps `low|medium|high|xhigh` to `low|high|high|max` for DeepSeek/GLM/Kimi models. The startup banner shows the active provider's real model and endpoint.
- Verification guard: read-only checks (`get_page_text`, `find_inputs`, `browser_screenshot`, `browser_wait*`, `desktop_inspect/look/wait/verify`, `take_screenshot`, `wait`, `browser_tabs(action="list")` and `api_request` GET/HEAD) are tracked per turn. After an action the cycle resets. The second identical unchanged result and the third consecutive read-only check add "stop verifying" notes; the next read-only call is refused once with a corrective strategy-switch message (`verification_blocked`), and a further read-only call ends the turn with status `verification_loop` and a request to report the verified state or blocker. The prompt also says one confirmed proof is enough and login/DRM/approval/timeout blockers should be reported immediately. Every turn's prompt tail carries a volatile local date/time note (never saved in history).
- Streamed replies show live text, elapsed time, cached/new prompt tokens and generation speed. Press Ctrl+C or double-Esc to stop immediately; local requests are aborted at the socket even while waiting for the first token. `LLM_FIRST_TOKEN_TIMEOUT` (default 180s) and `LLM_IDLE_TIMEOUT` (default 90s) bound stalls.
- The input line supports `/` command completion and persistent history (`state/input_history.txt`). Set `LOCAL_4GENT_PLAIN_INPUT=1` to use the old plain prompt.

### Automation browser

- Browser tasks run in the agent's own visible automation window (Brave, Chrome or Edge, driven by Patchright persistent contexts by default), never in the user's personal browser. Patchright is a patched Playwright driver that avoids common CDP/automation fingerprint leaks; set `LOCAL_4GENT_BROWSER_BACKEND=playwright` to use standard Playwright as a fallback. `AUTOMATION_BROWSER` (default `brave`; env `LOCAL_4GENT_BROWSER`) chooses the default installed browser, and `LOCAL_4GENT_BROWSER_EXE_<NAME>` can override an executable path. Desktop click/type tools intentionally refuse browser windows.
- Each browser keeps a dedicated persistent profile under `browser_profile/<name>/`, so cookies and logins survive `browser_close` and restarts. Log in once inside the agent's window when a site requires it; never type credentials for the user, and pause for login walls, 2FA or CAPTCHA.
- `browser_open(url, browser=...)` opens a page; `browser_tabs` lists, opens, switches and closes tabs; `find_inputs` returns exact selectors for visible controls; `browser_click`, `browser_type`, `browser_press_enter`, `browser_scroll`, `browser_wait`, `get_page_text` and `browser_screenshot` inspect and drive it. Action results include compact post-action evidence: `browser_open`, `browser_click`, `browser_click_text`, `browser_type`, `browser_type_into`, `browser_fill`, `browser_press_enter` and `browser_scroll` return current URL/title plus up to 25 visible controls (open `role="dialog"`/`aria-modal` controls first, password fields excluded, input values never read) with reusable `data-agent-id` selectors after a short bounded settle wait. The first observation of a page lists the controls; later observations on the same unchanged page report a compact delta (`New/changed controls since last action`, `[new]`/`[changed]` markers, gone labels, and an unchanged count with reuse hint) or `Visible interactive elements unchanged`, so repeated action calls do not resend the full list. One-call composites cut round trips: `browser_click_text(text, index)` finds a visible control by label and clicks it (a unique match or unique exact match wins; ambiguous matches click nothing and return a numbered candidate list, and `index` picks one), `browser_type_into(target, text, index)` types into a visible input or Monaco/CodeMirror code editor by label/placeholder or returned selector, `browser_fill(label, text, submit)` finds an input by label/placeholder and fills it (Enter is pressed for single-line inputs unless `submit=false`; ambiguous labels return candidates without filling), and `browser_wait_for(text, selector, url, timeout)` waits for any combination of conditions (up to 120s) and returns whether they were met plus a bounded page-text excerpt. Scans and actions cover Monaco/CodeMirror editors and open shadow roots. These share the same payment gate as the low-level tools. `browser_upload` attaches a file to an input only after approval; `browser_download` saves files under `Downloads/Local_4gent`; `browser_clipboard` reads or writes the page clipboard; `browser_close` closes the automation window.
- Launches clear only saved tab sessions and crash markers (cookies, logins and site storage are preserved), so interrupted runs cannot accumulate restored tabs. Launch is bounded to 30s; if a browser action times out, only this process's automation browser and driver are reset so the next call starts cleanly. If the profile is already open in another Local_4gent automation window, launch returns a clear error instead of hanging.
- The automation window opens as a real maximized window (`no_viewport=True` + `--start-maximized`, no fixed 1366x900 viewport) and is brought to the front after launch; a best-effort Win32 fallback maximizes and foregrounds the profile's own top-level window. Chromium's sandbox stays enabled (`chromium_sandbox=True`, with one fallback retry on machines where it cannot start). Patchright handles automation-flag patches itself (it adds `--disable-blink-features=AutomationControlled` internally), so the extra AutomationControlled flag and webdriver init script are only applied when the standard Playwright fallback is selected. `--test-type` is kept on both backends because it suppresses Chromium's unsupported-command-line-flag infobar for that flag.
- Safety is code-enforced: external sends, uploads and account changes are approval-gated; `browser_upload` attaches a file but does not submit it; payment-like buttons require confirmation.

## Task manager and scheduler

Enter commands inside the agent REPL, not PowerShell:

```
/task add -- Check current RAM and GPU usage
/task add --in 10m -- Check available disk space
/task add --every 1h -- Report memory and GPU usage
/task add --at 2026-12-30T09:00 -- Check system load
/tasks
/task show ID
/task runs ID
/task cancel ID
/task retry ID
/permissions
```

Time is local to the PC. A recurring task without --in or --at is due immediately; intervals must be at least 1 minute. Successful runs requeue at the next interval, skipping missed ticks. Failed, blocked and interrupted jobs do not automatically rerun. Cancellation is cooperative and cannot undo completed side effects. If the worker crashes, the next worker marks the running job interrupted; verify the prior action before retry. Task status succeeded means the harness received a normal final model response, not independent proof that every requested action succeeded. Inspect results/events to confirm.

In the interactive agent REPL, `/tasks`, `/task details`, `/task show`, `/task runs`, `/task add`, `/task retry` and `/task cancel` render as lean task sections and confirmations; headless callers using the runtime command helper keep the original line output for show/runs, gain plain-text `/task details` output, and task state, scheduling and permission rules are unchanged. Errors from task commands always include the task ID.

## Permission profiles

The default read profile permits explicit diagnostic tools. Optional file access requires a user-granted existing directory:

```
/task add --profile read --root "C:\Users\YourName\Documents" -- Summarize notes.txt
/task add --profile workspace --root "C:\Users\YourName\Documents" -- Create a report named health.txt with a brief summary of available RAM
/task add --profile browser --origin https://example.com -- Open https://example.com and summarize its page
/task add --profile desktop --app notepad.exe -- Open Notepad, type a short test note, and verify the text without saving
```

- read: diagnostics, optional scoped file reads.
- workspace: read access plus exclusive creation of new .txt, .md, .csv, and .json files; no overwrites or executable files.
- browser: navigation and text extraction on explicitly named HTTPS origins in a separate task tab, plus same-origin GET/HEAD `api_request` calls without `${ENV:...}` expansion; no clicks, typing, or credential entry. Best-effort blocking of non-GET/HEAD requests and cross-origin navigation, not a network sandbox. Sites that rely on POST/XHR may not work.
- desktop: diagnostics plus guarded Windows UI Automation mouse/keyboard tools (`desktop_list_windows`, `desktop_inspect`, `desktop_focus_window`, `desktop_click`, `desktop_click_text`, `desktop_type`, `desktop_type_into`, `desktop_press_key`, `desktop_scroll`, `desktop_drag`, `desktop_look`, `desktop_click_point`, `desktop_verify`, `desktop_wait`, `desktop_clipboard`, `desktop_move_resize`), `wait`, and `open_application` limited to the apps granted with `--app` (repeatable; names are normalized to lowercase `.exe` basenames). Every desktop action must target an observed, visible, enabled control or window owned by a granted app; stale IDs, covered/moved controls, protected inputs and red-risk controls (destructive, financial, external-send, security/system — delete, purchase/pay, send, submit, uninstall, shutdown, sign out, run as administrator, etc.) remain blocked. `desktop_inspect` lists actionable controls first and returns a `changes` delta (`new`/`changed`/`removed` or `unchanged`) plus `focused_edit`/`edited_control` after typing; action results embed the same fresh observation. `desktop_click_text(text, index)` and `desktop_type_into(target, text, index)` auto-inspect by label, never auto-press Enter, return indexed candidates when ambiguous, and share the same foreground/hit/risk checks and action budget as `desktop_click`/`desktop_type`. `desktop_focus_window` accepts an observed `window_id` or a unique title/app name.
- Desktop jobs cannot be granted browsers, terminal shells, Explorer, Task Manager, Registry Editor, `mshta`/`wscript`/`cscript`, `control.exe`, MMC, or secure Windows processes (`consent.exe`, `logonui.exe`, etc.). Blind raw coordinate tools (`move_mouse`, `click`, `type_text`, `press_key`), `take_screenshot`, file tools, shell, Python scripts, MCP, payments and messages are not granted to unattended jobs.
- Interactive chat retains its existing desktop/browser tools and approval gates.

Unattended desktop control runs in the logged-in interactive desktop: the user must be logged on and the workstation unlocked and not on a secure desktop. Windows may refuse foreground focus; the worker reports that instead of bypassing it. Because clicks and keystrokes use the real mouse and keyboard, leave sensitive apps closed or signed out while unattended desktop jobs are active. Scopes are enforced in the tool policy, not by an OS sandbox — grant only narrow trusted apps and use a dedicated Windows account or VM for stronger isolation.

### Phase 1: policy, budgets, stop/watchdog, notifications

- **Risk tiers** (`harness/policy.py`): green = read-only/navigation, yellow = ordinary state change inside the granted scope, red = destructive, financial, external-send or security/system. Red actions are always refused unless a human explicitly uses an approval-gated path (or an opt-in remote approver, below). Blocked Windows/system keys (`Win+*`, `Alt+F4`, `Alt+Tab`, `Ctrl+Esc`, `Ctrl+Shift+Esc`, `Ctrl+Alt+Del`, `PrtSc`) are never sent; the safe key map also covers `Ctrl+C/V/X/Z/Y/S/N/O/P/F/H/A`, `F1–F12`, arrows, `Home/End/PageUp/PageDown`, `Alt+Left/Right` and selection chords.
- **Optional desktop scope narrowing**: `--window-title "Report*"` (one or more glob patterns; a bare `*` is rejected), `--allow-verb desktop_click` (repeatable; read-only tools are always available), and `--allow-key ctrl+c` (repeatable; only these keys are sent; red keys are rejected at scope time).
- **Per-job budgets**: `--max-actions N` (physical input actions; default 50), `--max-seconds N` (wall clock; default 300), `--max-steps N`, `--max-failures N`. The action budget is reserved in the policy wrapper before a desktop input tool runs; exhausted budgets return an error without sending input.
- **Annotated look / grounded point clicks / verification**: `desktop_look` captures the observed window, draws numbered boxes for non-protected controls, attaches the image when vision is enabled, and returns logical screen coordinates. `desktop_click_point` accepts a label from that fresh look or an x/y inside the active window, checks foreground, screen/window bounds, covering windows and the hit control's policy, and refuses blind coordinates. Any input invalidates the look. `desktop_verify` compares the current screenshot with the previous look/verify baseline (`changed_fraction`, `expect_changed`, `min_change`, `max_change`) and/or checks `expect_text` via UI Automation and local OCR if `winocr` or `pytesseract` is installed.
- **Rich input**: `desktop_drag`, `desktop_move_resize` (virtual-desktop bounds), `desktop_clipboard` (get/set/clear; clipboard text is untrusted and must not be exfiltrated), right/double clicks, and an action journal at `state/desktop_journal.jsonl` with timestamp, job, target, risk, before/after window pixel hashes, ok/error.
- **Emergency stop and watchdog**: `python agent.py --stop` writes `state/stop.flag`; a running worker (and the global `Ctrl+Alt+Shift+F12` hotkey, when registered) cancels the active job between steps/actions and exits without claiming another task. The next worker clears a stale flag at startup. The worker writes `state/worker.heartbeat`; with `LOCAL_4GENT_STALL_SECONDS` (default 600, `0` disables) a stalled provider/tool triggers a stop flag and marks the job failed. In-flight mouse/keyboard calls finish atomically.
- **Notifications**: best-effort local Windows toast (disable with `LOCAL_4GENT_TOAST=0`), generic JSON webhook (`LOCAL_4GENT_NOTIFY_WEBHOOK`), Discord webhook (same variable) or Telegram (`LOCAL_4GENT_TELEGRAM_BOT_TOKEN` + `LOCAL_4GENT_TELEGRAM_CHAT_ID`). Disable all with `LOCAL_4GENT_NOTIFY=0`. Payloads carry event, title, message and job ID; failures never affect job results.
- **Remote approval (opt-in)**: set `LOCAL_4GENT_REMOTE_APPROVAL_URL` (optional `LOCAL_4GENT_REMOTE_APPROVAL_TOKEN`, `LOCAL_4GENT_REMOTE_APPROVAL_TIMEOUT`, default 12s) to let a red desktop action be approved for that single exact control/action. The worker POSTs `{id, job_id, tool, summary, risk, detail, created, expires, poll_url}` and expects `{"decision":"approve"|"deny"}` (or polls `GET <url>/<id>` for it). Any error, timeout, or non-approval means denied. Without the URL, red actions stay blocked.

## Phase 2: daemon, event bus, providers and plugin SDK

### Daemon + HTTP API

```
python agent.py --daemon [--port 8770] [--no-hotkey] [--wait-for-model]
python agent.py --daemon-status
python agent.py --events [--after N] [--limit N] [--type "job_*"]
python agent.py --daemon-stop
```

`--daemon` runs the same task worker as `--worker` plus a loopback-only JSON HTTP API and an event stream. It binds only to `127.0.0.1`/`localhost` (other hosts are rejected), requires `Authorization: Bearer <token>`, and writes discovery files under the state directory: `daemon.json` (host, port, pid, paths; removed on clean shutdown) and `daemon.token` (0600 where supported; override with `LOCAL_4GENT_DAEMON_TOKEN`). `LOCAL_4GENT_DAEMON_PORT` changes the default port. `GET /health` is the only unauthenticated route.

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/health` | Liveness (no auth, no task data) |
| GET | `/status` | Worker heartbeat/alive, task counts, running job, stop flag, provider, last event id |
| GET | `/permissions` | Profiles, desktop limit ranges, daemon binding info |
| GET | `/recipes` | Discovered recipes (name, profile, description, variables) and load errors |
| GET/POST | `/tasks` | List tasks / enqueue a task (same scope validation as `/task add`) |
| GET | `/tasks/<id>` | Task + last 10 runs |
| GET | `/tasks/<id>/runs` | Runs with their recorded events |
| POST | `/tasks/<id>/cancel`, `/tasks/<id>/retry` | Cooperative cancel / requeue |

Provider retries: transient 5xx/connection failures use exponential backoff with jitter; HTTP 429 honors `Retry-After` (seconds, duration or HTTP-date) and common `x-ratelimit-reset*` headers, capped at 120 seconds per wait. Retries remain cancellable, are recorded as `llm_retry` events, and after a recovered rate limit the client applies a short provider cooldown (up to 5 seconds) before the next model call. The interactive status rail shows the retry/cooldown state instead of printing one line per attempt; if the retry budget is exhausted the turn ends with an actionable provider-rate-limit error instead of looping.
| GET | `/events?after=ID&limit=N&type=glob&wait=SECONDS` | Event history; `wait` gives a bounded long-poll |
| POST | `/stop`, `/shutdown` | Request stop flag; `{"shutdown": true}` also stops HTTP/worker |

Example enqueue:

```json
POST /tasks
{"prompt": "Check RAM", "profile": "read"}
{"prompt": "Compose note", "profile": "desktop", "apps": ["notepad.exe"],
 "window_titles": ["Untitled - Notepad*"], "allowed_verbs": ["desktop_click"],
 "limits": {"max_actions": 25, "max_seconds": 180}, "in": "2m"}
```

`profile`, `root`, `origins`, `apps`, `window_titles`, `allowed_verbs`, `allowed_keys` and `limits` mirror the CLI flags; `in`/`at`/`due` and `every`/`repeat_seconds` schedule the task. A task can instead be queued from a recipe with `{"recipe": "ram-check"}` or `{"recipe": "notepad-note", "vars": {"note": "Hello"}, "in": "5m"}`; recipe requests accept only `recipe`, `vars` and schedule fields (see Phase 3). Invalid scope, limits or schedules return 400; unknown ids 404; invalid state transitions 409; bodies over 64 KiB 413. The token is a local credential: never expose the port through an unauthenticated proxy. `--daemon-stop` requests shutdown; `--events` falls back to reading `state/events.jsonl` when the daemon is offline.

**Event bus** (`harness/events.py`): every daemon/worker event is `{id, ts, type, data}` with a monotonic id, persisted to `state/events.jsonl`, kept in a bounded ring, and fanned out to subscribers (glob filters like `job_*`; bounded queues). Worker events include `worker_started`, `task_queued`, `job_claimed`, agent telemetry (`turn_start`, `llm_request`, `llm_response`, `tool_call`, `tool_result`, `turn_end`, `llm_retry`, `llm_fallback`), `watchdog_stalled`, `job_finished`, `stop_requested`, `worker_stopped`, `daemon_started`, `daemon_stopped`. Sensitive keys (api_key, token, secret, password, authorization, cookie, ...) are redacted and long strings capped before persistence. Job cancellation that wins a race with the final model reply is reported as `cancelled` in the task, event and notification.

### Providers and fallback

`LOCAL_4GENT_PROVIDER` selects the model backend (code default `groq`; set `LOCAL_4GENT_PROVIDER=local` in `.env`/environment for the existing OpenAI-compatible Bonsai/llama.cpp endpoint using `LLM_BASE_URL`/`LLM_MODEL`). Direct-preset options: `local`, `ollama`, `lmstudio`, `vllm`, `openai`, `anthropic`, `groq`, `together`, `gemini`, `nvidia`, `deepseek`, `sarvam`, `alibaba`; unknown names are rejected with the list. Third-party gateway presets (OpenRouter, OpenCode) are not included. Per-preset overrides use `LOCAL_4GENT_<NAME>_BASE_URL` and `LOCAL_4GENT_<NAME>_MODEL` (e.g. `LOCAL_4GENT_OLLAMA_MODEL=qwen3`); API keys come only from `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GROQ_API_KEY`, `TOGETHER_API_KEY`, `GEMINI_API_KEY`, `NVIDIA_API_KEY`, `DEEPSEEK_API_KEY`, `SARVAM_API_KEY` or `DASHSCOPE_API_KEY` (local servers may use `LLM_API_KEY`). `deepseek` targets `https://api.deepseek.com` (default `deepseek-flash`, 1M context, 32K output). `sarvam` targets Sarvam Token Factory V2 `https://api.sarvam.ai/v2` (default `deepseekv4.1-flash-1214`, 1M context, 32K output; model IDs are case-sensitive). `anthropic` uses the native Messages API (default `claude-sonnet-4-5`), and `alibaba` uses DashScope's OpenAI-compatible endpoint (default `qwen-plus`). Missing required key/model fails fast with a clear error. Keys are never stored in SQLite or logs; `Authorization` headers are only sent to the configured endpoint.

`LOCAL_4GENT_FALLBACK="ollama, deepseek"` builds a `FallbackClient`: providers are tried in order when the current one fails before emitting any tokens (connection errors, timeouts, 5xx/429 after that provider's own retries). It never splices two partial streamed answers: if tokens were already emitted the error propagates. The context budget uses the smallest `num_ctx` in the chain, and image/vision attachment is enabled only when every provider in the chain can safely accept images; remote vision still requires `LLM_ALLOW_REMOTE_VISION=1`. `--wait-for-model` and daemon readiness checks use the provider's actual endpoint (`/models` or Ollama `/api/tags`).

### Plugin SDK

Drop trusted `.py` files in `plugins/` (or set `LOCAL_4GENT_PLUGINS`) exposing `register(api)` or `TOOLS`:

```python
# plugins/clock.py
def register(api):
    @api.tool(timeout=10)
    def local_time(timezone: str = "local") -> str:
        """Return the current local time text."""
        import datetime
        return datetime.datetime.now().isoformat(timespec="seconds")
```

Plugin tools are added to the interactive `plugins` toolset with schemas derived from type hints/docstrings (or explicit `parameters=`, `description=`, `name=`, `timeout=`). A failing plugin is isolated: its error is recorded in `registry.plugin_report`, half-registered tools are removed, and the rest of the tools load normally. **Plugin tools are interactive-only** — unattended profiles (`read`, `workspace`, `browser`, `desktop`) never expose them unless you explicitly extend the permission policy in code. Plugins are arbitrary Python running with your user's privileges; only install code you trust.

## Phase 3: expert unattended operation and evaluation

### Read-only waiting (`desktop_wait`)

Slow apps and dialogs no longer require repeated `desktop_inspect`/`desktop_verify` polling. `desktop_wait` sends no mouse or keyboard input and waits up to `timeout` seconds (0.2–15, capped by the job deadline) for one condition:

- `text_appears` — a visible UI Automation control's name, type, automation ID or `include_text` content contains `text` (case-insensitive).
- `window_appears` — a matching allowed window is present; `text` is an optional title glob (`*`/`?`).
- `window_closes` — a window ID or title glob in `text` no longer matches.
- `title_matches` — the active/observed window title matches the glob in `text`.
- `screen_changes` — the window screenshot differs from the latest `desktop_look`/`desktop_verify`/wait baseline (or the first frame of this wait) by more than `min_change`.

It returns `{"condition", "met", "waited_s", "attempts", ...}` plus a fresh `observation` and matching controls/window details when met. A timeout returns `met: false` with the last detail and sends nothing; inspect again before acting. The wait is a read-only verb: it is always available in desktop scopes (even when `--allow-verb` narrows input), respects granted apps and window-title patterns (filtering `window_appears`/`window_closes` rather than revealing other windows), does not consume the action budget, and runs in the serialized desktop worker with a bounded timeout.

### Recipes (`harness/recipes.py`, `recipes/`)

Recipes are trusted JSON runbooks discovered from `recipes/*.json` (override with `LOCAL_4GENT_RECIPES`; `_*.json` is ignored). Each bundles an expert prompt with a profile, scope and budgets:

```json
{
  "name": "notepad-note",
  "description": "Type a note into a new blank Notepad document and leave it unsaved.",
  "profile": "desktop",
  "apps": ["notepad.exe"],
  "window_titles": ["*Notepad*"],
  "limits": {"max_steps": 12, "max_actions": 15, "max_seconds": 120, "max_failures": 2},
  "prompt": "Type exactly the following note: {note}. Verify it and do not save."
}
```

Allowed keys: `name` (2–48 chars `a-z0-9_-`), `description`, `prompt`, `profile`, `root`, `origins`, `apps`, `window_titles`, `allowed_verbs`, `allowed_keys`, `limits`, and optional `repeat_seconds` (60s–365d). The `limits` object accepts `max_steps`, `max_actions`, `max_seconds` and `max_failures` within the same ranges as `/task add`; unknown keys and bad types/ranges are rejected. `{variable}` placeholders (in `prompt` or scope strings) must be simple names — attribute/index access, `!conversion` and `:format_spec` are rejected; `{{`/`}}` are literal braces. Every variable must be supplied when queueing; missing, extra or oversized/control-character values fail. The rendered prompt and scope are validated through the same `scope_for` rules as `/task add`, so a recipe cannot grant tools, apps, origins, files, keys or budgets outside the existing profiles. Rendering is single-pass; variable text cannot inject new placeholders. Static recipes are validated at discovery; a broken file is reported and skipped without disabling valid recipes.

Built-in recipes: `ram-check` (read-only memory report), `system-health-report` (new Markdown report in a granted folder), `notepad-note` (new blank Notepad note, unsaved). See [`recipes/README.md`](recipes/README.md) for more examples and trust notes.

CLI:

```
/recipes
/task add --recipe ram-check
/task add --recipe system-health-report --var "folder=C:\Reports" --var "filename=health-2026-12-30.md"
/task add --recipe notepad-note --var "note=Call the vendor tomorrow" --in 5m
```

`--in`, `--at` and `--every` set schedule overrides; `--profile`, `--app`, `--max-*`, an inline prompt and other scope flags are rejected with `--recipe`. Daemon: `GET /recipes`; `POST /tasks` with `{"recipe": "ram-check"}`, `{"recipe": "notepad-note", "vars": {"note": "Hi"}, "in": "5m"}`; any prompt/profile/scope/limit override returns HTTP 400.

Recipes are code you trust: they package instructions and limits, not new authority. Safety still comes from the unattended profiles, red-action blocking, per-job budgets and approval gates. Do not install recipes from untrusted sources.

### Evaluation (`harness/evaluation.py`)

```
python agent.py --eval                 # deterministic offline regression suite (no model/network)
python agent.py --eval --list          # list scenarios
python agent.py --eval --json          # machine-readable report
python agent.py --eval --suite PATH    # load custom JSON scenarios
python agent.py --eval --live          # live read-only diagnostics with the configured provider
```

The offline suite runs the real `Agent` loop with `ScriptedClient` responses against a small fixture registry, covering direct answers, diagnostics use, policy denial and approval-gate halts, repeated-failure and failure-group circuit breakers, duplicate-call blocking, tool/step budgets, cancellation and malformed tool arguments. Scenarios are JSON objects with `id`, `prompt`, `checks` and either a scripted `script` (offline) or a live `profile` + `scope` (which uses the configured client and real base registry through the restricted unattended permission profile). Checks (`status`, `text_contains`/`text_not_contains`/`text_regex`, `tool_called`/`tool_not_called`/`tool_order`/`tool_kind`, `denied`/`no_denials`, `event`, `max_tool_calls`/`max_llm_requests`, `no_tool_errors`) inspect the finished trajectory; unknown keys, invalid regexes, bad config/scope and duplicate IDs fail fast. Live scenarios never receive plugins or tools outside their profile's allowlist; invalid live scopes fail the scenario cleanly.

Reports for every run are written under `state/evals/<label>-<timestamp>.json` with `state/evals/latest.json` pointing at the newest; the process exits `0` only when every scenario passes and `1` on failures or suite errors. `--live` makes real model/tool calls (read-only built-ins); the default offline suite is safe for CI and quick post-change verification.

## Windows startup task

```
python agent.py --install-startup            # start the worker at logon
python agent.py --install-startup --with-model   # also start the model via LOCAL_4GENT_MODEL_START
python agent.py --install-startup --with-model "C:\Models\start-model.ps1" --model-args "-Ctx 32768 -LoraOn -Background"
python agent.py --startup-status
python agent.py --uninstall-startup
```

This installs a per-user Task Scheduler logon task named `Local_4gent Worker` rather than a classic Windows service: services run in Session 0 without the interactive desktop, which would break UI Automation and unattended mouse/keyboard jobs. Registration needs no administrator rights and stores no password; the task runs only while that Windows user is logged on, with a 15-second logon delay, `IgnoreNew` multiple-instance policy, no execution time limit, start-when-available, and up to 3 one-minute restart attempts if the task fails.

- The worker action is `pythonw.exe "<project>\agent.py" --worker --wait-for-model` in the project folder (falls back to `python.exe` if `pythonw.exe` is unavailable). Output is appended to `state/worker.log` (rotated to `worker.log.1` past 1 MB) because a windowless process has no console.
- `--wait-for-model` (used by the installed task) makes the worker wait, without claiming jobs, while the configured LLM `/models` endpoint is unreachable. Due tasks stay queued instead of failing while Bonsai is still loading at logon.
- `--with-model` adds a first action that runs your PowerShell model start script (pass `SCRIPT` or set `LOCAL_4GENT_MODEL_START`; `LOCAL_4GENT_MODEL_START_ARGS` overrides the default arguments). Omit it to start the model yourself.
- Start immediately without logging off: `schtasks /Run /TN "Local_4gent Worker"`. Stop it: `schtasks /End /TN "Local_4gent Worker"` or Task Scheduler. Status shows the task's state, last result, next run time and action.

Limitations: the task does not wake the PC, does not run for other Windows users, and stops when you sign out. On battery it is allowed to run. A locked workstation or secure desktop can make desktop jobs fail; check `/task runs ID` and `state/worker.log`. If Task Scheduler denies creation, run the same `--install-startup` command once from an elevated PowerShell. The startup task is not installed automatically — only when you run the command.

State lives at state/local_4gent.sqlite3 (override with LOCAL_4GENT_STATE_PATH). The corresponding lock file protects one runtime for that database. The ignored state, traces, browser profiles, screenshots and worker log must not be published.
