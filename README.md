# Local_4gent

A Windows-first, terminal-based AI assistant with guarded browser, desktop,
file, shell and diagnostics tools; persistent sessions and memory; scheduled
background tasks; and optional OpenAI-compatible cloud or local models.

Local_4gent is built around explicit, code-enforced guardrails: approval gates
for external or destructive actions, agent-owned browser profiles, conservative
unattended permission profiles and bounded local memory.

> **Safety note:** this project can run commands, edit files, drive browsers and
> control desktop applications. It is not a security sandbox. Review what you
> ask it to do, approve risky actions deliberately and grant only the access a
> task needs. See [Security](#security-and-privacy) below and
> [`SECURITY.md`](SECURITY.md).

![Local_4gent drawing a pencil in Paint](assets/demo-pencil.gif)

*Recorded demo: "Open a new blank Paint canvas and draw a pencil."*

## Features

- **Interactive CLI/TUI** with command palette, themes, foldable tool/thought
  blocks, a background-task dock and streamed replies.
- **Model providers**: local servers (llama.cpp / Bonsai, Ollama, LM Studio,
  vLLM) and direct cloud APIs (OpenAI, Anthropic, Sarvam, DeepSeek, Alibaba
  DashScope, Together AI, NVIDIA, Gemini, plus Groq via `.env`). Optional
  fallback chain.
- **Browser automation** through Patchright (default) or Playwright, in a
  separate agent-owned persistent browser profile — never your personal browser
  window. Login walls, 2FA, CAPTCHA and anti-bot gates pause for a human.
- **Windows desktop automation** with Windows UI Automation, visual inspection,
  native monitor layout/DPI diagnostics, bounded budgets and risk tiers. Blocks
  browser windows, protected inputs and obvious destructive/payment/send
  actions.
- **Unified action surfaces**: shell, API and GUI tools with one approval policy
  and read-only loop guard. Ordinary commands run in a persistent PowerShell
  session; multi-line `.ps1`/`.py` file scripts run with bounded timeouts; REST
  calls can inject credentials through `${ENV:NAME}` header references without
  writing secrets into arguments or output; a corrective strategy-switch refusal
  stops repeated no-progress inspection before the turn is terminated.
- **Persistent local state** in SQLite: sessions, task queue/schedules, and
  bounded Hermes-style memory (`memory` + `user` stores) with session search.
- **Background work**: an embedded in-terminal worker plus optional `--worker`
  process, loopback-only daemon/API, recipes and evaluation suites.
- **Reply personas**: neutral by default; switch with `/persona <name>` or off
  with `/persona off`. The startup banner includes a default ASCII portrait.
- **Safety-first design**: approval cards/commands for pending actions,
  confirmation-gated payments, stop flags, watchdog and secret redaction.

## Requirements

- **Windows 10/11** for the full desktop automation, startup-task and Office
  integration. Some core CLI and harness pieces are portable, but this project
  targets Windows.
- **Python 3.11+** (tested on Python 3.13). If Python is missing, the splash
  (or console fallback) asks a Y/N question before running
  `winget install -e --id Python.Python.3.13 --scope user`; if you decline or
  winget is unavailable/fails, it shows the manual install command and link.
- **Brave, Google Chrome or Microsoft Edge** installed for browser automation.
  The agent launches its own automation window and keeps profiles under
  `browser_profile/`.
- **Node.js/npx** only if you enable external MCP servers from
  `mcp_config.json`.
- Optional: Tesseract OCR for `pytesseract` text checks on screenshots.

## Install on Windows (two steps)

1. On GitHub, click **Code -> Download ZIP** and extract the ZIP (for example
   to `Documents\Local_4gent`).
2. Double-click **`Local_4gent.bat`** in the extracted folder.

The first run (or a requirements update) opens the LOCAL_4GENT bootstrap splash
and sets everything up:

- checks for Python 3.11+, asking **Yes (Y)** or **No (N)** before any winget
  install (never silently); creates a private `.venv` inside the project folder;
- installs the dependencies from `requirements.txt` into that `.venv` (this can
  take a few minutes; click **Details** to watch the hidden live setup log);
- lets you pick a model provider from one dropdown and type or paste its API
  key. The key is masked by default; the **Show/Hide** eye button reveals or
  hides it. The key is sent to the setup worker over its stdin only, is never
  printed or logged, and is saved only in the gitignored `.env` file. An
  existing `.env` is left untouched;
- installs the `l4g` command (see below);
- starts Local_4gent.

The splash is rendered with Windows' built-in PowerShell/WPF, so it needs no
extra package. If WPF/PowerShell is unavailable, or if you set
`LOCAL_4GENT_NO_SPLASH=1`, `Local_4gent.bat` falls back to the console wizard
with the same hidden, Ctrl+V-friendly key prompt. Set
`LOCAL_4GENT_NO_WINGET=1` to skip the automatic Python offer in the console
fallback. If a setup step fails, the splash opens **Details** automatically
with the live log, a **Copy log** button and a **Retry** button.

On later runs in the same folder, just double-click `Local_4gent.bat` again:
installed dependencies are detected and pip is skipped (even when an older
install did not write its setup marker), changed requirements are detected and
installed via the splash, and the app launches directly. The GitHub ZIP does
not include `.venv` or `.env`, so each freshly extracted or copied folder sets
up once the first time you run it there. If anything fails, the window stays
open with the error. Arguments are forwarded, so `Local_4gent.bat --ui-preview`
works too.

If Ctrl+V does not paste into the hidden prompt in your terminal, right-click
to paste, or press Enter to skip the key, finish setup, and add the key to
`.env` in Notepad later.

No administrator rights, logon tasks, background services or silent software
installs are added. Automatic Python installation only runs after you answer
Yes in the splash/console prompt and uses winget's per-user scope.

### Run with `l4g`

The installer writes `l4g.cmd` to `%LOCALAPPDATA%\Local_4gent\bin` and appends
that folder to your **user PATH**. Open a **new** terminal (PowerShell,
Command Prompt or Windows Terminal) after setup and run:

```powershell
l4g
l4g --ui-preview
l4g --plain
```

`l4g` launches the same `.venv\Scripts\python.exe agent.py`, forwards all
arguments and returns the same exit code, from any folder. Terminals that were
already open before setup keep their old PATH, so open a fresh one.

- If another `l4g` command already exists earlier on your PATH, Windows may run
  that instead; the installer prints a warning if it finds one.
- Moved the project folder? Double-click `Local_4gent.bat` once in the new
  location to refresh the `l4g` command.
- To remove the command, its PATH entry and optionally local files, use
  `Uninstall.bat` (see [Uninstall](#uninstall)).

### Uninstall

Double-click **`Uninstall.bat`** in the project folder. It runs with the system
Python (not `.venv`) and:

- removes the generated `l4g.cmd` command and its folder from your user PATH
  (an unrelated file at that path is left untouched and reported);
- asks whether to delete `.venv` to free disk space;
- lists the private local data it found (`.env`, `state/`, browser profiles,
  screenshots, traces, `memory_store.json`), and deletes it only if you type
  `DELETE`;
- keeps the project folder itself, so you can delete it manually after saving
  anything you still need.

If you enabled the optional startup task separately, remove it first with
`l4g --uninstall-startup` (or
`.\.venv\Scripts\python.exe agent.py --uninstall-startup`). The installer
itself never creates logon tasks.

If Python is not found, `Uninstall.bat` prints the manual steps: delete
`%LOCALAPPDATA%\Local_4gent\bin\l4g.cmd`, remove
`%LOCALAPPDATA%\Local_4gent\bin` from your user PATH in Windows Environment
Variables, and delete the project folder.

Advanced terminal equivalent (run with a Python outside the project `.venv`):

```powershell
py -3 setup_wizard.py --uninstall
```

### First-run provider choices

The splash and console wizard share the same first-run provider list
(`provider_catalog.json`), which lists direct providers only and intentionally
omits Groq and third-party gateways. The single dropdown offers: OpenAI,
Anthropic, Sarvam AI, DeepSeek, Alibaba (DashScope), Ollama, vLLM, Together AI,
NVIDIA, Gemini, Local model server, LM Studio and Skip for now.

| Choice | What you need |
| --- | --- |
| OpenAI / Anthropic / Sarvam AI / DeepSeek / Alibaba (DashScope) / Together AI / NVIDIA / Gemini | An API key for that provider; type or paste it (masked with `*`, eye button to show/hide). Together gets a default model written to `.env` |
| Local model server / LM Studio / vLLM / Ollama | No API key; start the matching local server. vLLM and LM Studio auto-detect the loaded model from `/models` |
| Skip for now | Creates a default `.env`; edit it later |

To change the provider or key later, edit `.env`, use `/model` inside the app,
or run:

```powershell
.\.venv\Scripts\python.exe setup_wizard.py --configure
```

Groq remains supported as a backend preset for existing `.env` files and
`/model` (see [Model configuration](#model-configuration)); it is only left
out of the first-run provider selector.

## Manual installation (advanced)

`Local_4gent.bat` automates these steps. Use this section only if you prefer
to manage the environment yourself.

1. Clone the repository and enter the folder:

   ```powershell
   git clone https://github.com/Rick-ui-cell/Local_4gent.git
   cd Local_4gent
   ```

2. Create and activate a virtual environment:

   ```powershell
   py -3 -m venv .venv
   .\.venv\Scripts\Activate.ps1
   python -m pip install --upgrade pip
   ```

   If PowerShell blocks activation, run
   `Set-ExecutionPolicy -Scope Process Bypass` for the current session first.

3. Install dependencies:

   ```powershell
   python -m pip install -r requirements.txt
   ```

   Optional OCR helpers:

   ```powershell
   python -m pip install -r requirements-optional.txt
   ```

4. Create your local environment file:

   ```powershell
   Copy-Item .env.example .env
   ```

   Edit `.env` and select a provider. The example defaults to a local
   OpenAI-compatible server at `http://127.0.0.1:8080/v1`. To use a cloud
   provider, set `LOCAL_4GENT_PROVIDER` and the matching API key. Never commit
   `.env`.

   To let the wizard configure `.env` and install the `l4g` command without
   touching your manual dependency setup:

   ```powershell
   .\.venv\Scripts\python.exe setup_wizard.py --skip-install
   ```

   Add `--no-shim` if you do not want the global `l4g` command.

5. Run a quick check of the test suite (no model or network needed):

   ```powershell
   python -B -m unittest discover -s tests
   ```

6. Start Local_4gent:

   ```powershell
   python agent.py
   ```

   Type `/help` for commands and `exit` or `quit` to close. You can preview the
   terminal design without starting a model, worker or session:

   ```powershell
   python agent.py --ui-preview
   ```

## Model configuration

Configuration is read from environment variables and an optional gitignored
`.env` file in the project root. Keys are never stored in SQLite or written to
traces/logs.

| Provider | Set `LOCAL_4GENT_PROVIDER` to | Key / notes |
| --- | --- | --- |
| Local llama.cpp / Bonsai | `local` | `LLM_BASE_URL`, `LLM_MODEL`; optional `LLM_API_KEY` |
| Ollama | `ollama` | native Ollama server; `LOCAL_4GENT_OLLAMA_MODEL` |
| LM Studio / vLLM | `lmstudio` / `vllm` | local OpenAI-compatible servers; model auto-detected from `/models` |
| OpenAI | `openai` | `OPENAI_API_KEY`; default `gpt-4.1-mini` |
| Anthropic | `anthropic` | `ANTHROPIC_API_KEY`; native Messages API, default `claude-sonnet-4-5` |
| Together AI | `together` | `TOGETHER_API_KEY`; wizard writes a default model (`LOCAL_4GENT_TOGETHER_MODEL` overrides) |
| DeepSeek | `deepseek` | `DEEPSEEK_API_KEY`; default `deepseek-flash` |
| Sarvam Token Factory | `sarvam` | `SARVAM_API_KEY` |
| Alibaba DashScope | `alibaba` | `DASHSCOPE_API_KEY`; OpenAI-compatible endpoint, default `qwen-plus` |
| Gemini / NVIDIA | `gemini` / `nvidia` | respective API key env var |
| Groq (backend only) | `groq` | `GROQ_API_KEY` (code default provider; omitted from first-run UI) |

Inside the app, `/model` shows the active provider/model/endpoint and whether
the key is set (never the key itself). `/model <provider>` switches and
persists the provider; `/model provider model` saves a per-provider model
override; `/reasoning` controls reasoning effort. See
[`.env.example`](.env.example) for all supported variables.

Remote vision (sending screenshots to a non-local endpoint) stays off unless
`LLM_ALLOW_REMOTE_VISION=1` is set explicitly.

## Quick command reference

| Command | Purpose |
| --- | --- |
| `/help` or `/help all` | Compact or full command reference |
| `/model`, `/reasoning`, `/theme`, `/worker` | Switch model/provider, reasoning effort, theme; manage the in-terminal worker |
| `/persona [off\|NAME\|list]` | Show or switch reply style; neutral (`off`) is the default |
| `/sessions`, `/session new NAME`, `/session use ID`, `/session delete ID` | Manage saved conversations |
| `/remember key=value`, `/forget key`, `/memory [show\|clear\|auto]` | Manage bounded local memory |
| `/tasks`, `/task details [id]`, `/task show ID`, `/task runs ID` | Inspect background tasks and outcomes |
| `/task add ...`, `/task cancel ID`, `/task retry ID`, `/recipes` | Queue, cancel, retry and inspect recipes |
| `approve <id>`, `deny <id>` | Resolve a pending approval explicitly |

Background worker/scheduler details, permission profiles, the daemon HTTP API,
recipes, plugins, evaluation suites, remote approval and startup-task options
are documented in [`V3_RUNTIME.md`](V3_RUNTIME.md) and
[`harness/README.md`](harness/README.md).

### Background work and startup

- `python agent.py` (or `l4g`) runs the embedded worker automatically; closing
  the terminal stops it and marks any in-flight task as interrupted (queued
  tasks remain and run when you reopen the app). Use `--no-worker` to disable
  it.
- `python agent.py --worker` runs a separate headless worker.
- `python agent.py --daemon` runs a worker plus a loopback-only HTTP API
  (`127.0.0.1:8770` by default) authenticated with `state/daemon.token`.
- `python agent.py --install-startup` optionally registers a per-user Windows
  logon task. It is never installed automatically.

## Security and privacy

- **Approval gates:** external sends, uploads, account changes and destructive
  actions require explicit human approval. This includes `POST`/`PUT`/`PATCH`/
  `DELETE` API requests and PowerShell scripts that contain destructive commands
  (approval is bound to the exact file hash). Payment-like actions require exact
  confirmation and a single-use token. The model cannot approve its own
  pending action.
- **Browsers:** Local_4gent drives only its own persistent automation profile
  under `browser_profile/`. Desktop tools refuse to send input to browser
  windows. Do not automate credentials, 2FA, CAPTCHA or anti-bot gates; complete
  those steps yourself in the automation window.
- **Secrets:** keep API keys in `.env` or environment variables only. Rotate any
  key that has been exposed in chat, logs, screenshots or commits. Never commit
  `.env`, `state/`, browser profiles, screenshots or traces.
- **Local data is plaintext:** default state lives at
  `state/local_4gent.sqlite3` and may contain conversation history, memory,
  task results and tool output. It is not encrypted or synchronized. Deleting a
  record is not forensic erasure.
- **Trusted extensions:** plugins, recipes, MCP servers and model start scripts
  run with your user privileges. Install only code you trust.
- **Not a sandbox:** scopes and approval rules reduce accidents; they do not
  isolate a malicious model, plugin or MCP server. Use a dedicated Windows
  account or VM for stronger isolation.

## Persona and banner

The assistant uses a neutral voice by default. Optional personas are markdown
files in `personas/`; for example, `/persona rebecca` enables the built-in
energetic, blunt style, and `/persona off` returns to neutral. Persona changes
affect only direct replies — never safety rules or text typed into external
apps.

The startup banner shows the Local_4gent wordmark, model information and the
Rebecca ASCII portrait in `assets/rebecca-ascii.txt`, with creator credit
defaulting to `Rick-ui-cell`. Override the credit with
`LOCAL_4GENT_CREDIT` or the `name=` argument to `TerminalUI.banner()`.

## Project layout

| Path | Purpose |
| --- | --- |
| `Local_4gent.bat` | Windows one-click first-run setup and launcher |
| `Uninstall.bat` | Windows one-click uninstaller: `l4g` command, PATH entry, optional `.venv` and local data |
| `setup_wizard.py` | Standard-library helper: dependencies, `.env` prompt, `l4g` command, user PATH and uninstaller |
| `agent.py` | Interactive CLI/TUI frontend and approval flow |
| `harness/` | Agent loop, providers, context, permissions, state, memory, daemon, evaluation |
| `tools.py`, `desktop_tools.py`, `file_tools.py`, `office_tools.py`, `system_tools.py` | Tool implementations |
| `cli_*.py` | Terminal UI, composer, tasks, approvals, background dock and design preview |
| `personas/` | Optional reply-style markdown files |
| `recipes/` | Trusted reusable unattended runbooks |
| `plugins/` | Trusted local plugin tools |
| `assets/` | Default banner portrait |
| `tests/` | Unit and regression tests (no model/network required) |

## Tests

```powershell
python -B -m unittest discover -s tests
```

The suite uses scripted fake models and does not require a running model server
or network access. Some Windows-specific tests are skipped on other platforms.

## License

MIT — see [`LICENSE`](LICENSE).
