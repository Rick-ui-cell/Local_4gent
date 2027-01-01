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

## Features

- **Interactive CLI/TUI** with command palette, themes, foldable tool/thought
  blocks, a background-task dock and streamed replies.
- **Model providers**: local OpenAI-compatible servers (llama.cpp / Bonsai,
  Ollama, LM Studio, vLLM) and cloud APIs (Groq, DeepSeek, Sarvam, OpenAI,
  OpenRouter, Gemini, Together, NVIDIA, OpenCode). Optional fallback chain.
- **Browser automation** through Patchright (default) or Playwright, in a
  separate agent-owned persistent browser profile — never your personal browser
  window. Login walls, 2FA, CAPTCHA and anti-bot gates pause for a human.
- **Windows desktop automation** with Windows UI Automation, visual inspection,
  bounded budgets and risk tiers. Blocks browser windows, protected inputs and
  obvious destructive/payment/send actions.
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
- **Python 3.11+** (tested on Python 3.13).
- **Brave, Google Chrome or Microsoft Edge** installed for browser automation.
  The agent launches its own automation window and keeps profiles under
  `browser_profile/`.
- **Node.js/npx** only if you enable external MCP servers from
  `mcp_config.json`.
- Optional: Tesseract OCR for `pytesseract` text checks on screenshots.

## Installation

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
| LM Studio / vLLM | `lmstudio` / `vllm` | local OpenAI-compatible servers |
| Groq | `groq` | `GROQ_API_KEY` (code default provider) |
| DeepSeek | `deepseek` | `DEEPSEEK_API_KEY` |
| Sarvam Token Factory | `sarvam` | `SARVAM_API_KEY` |
| OpenAI / OpenRouter | `openai` / `openrouter` | `OPENAI_API_KEY` / `OPENROUTER_API_KEY` |
| Gemini / Together / NVIDIA | `gemini` / `together` / `nvidia` | respective API key env var |
| OpenCode gateway | `opencode` | `OPENCODE_API_KEY`; optional `OPENCODE_ORG_ID` |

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

- `python agent.py` runs the embedded worker automatically; closing the
  terminal stops it and marks any in-flight task as interrupted (queued tasks
  remain and run when you reopen the app). Use `--no-worker` to disable it.
- `python agent.py --worker` runs a separate headless worker.
- `python agent.py --daemon` runs a worker plus a loopback-only HTTP API
  (`127.0.0.1:8770` by default) authenticated with `state/daemon.token`.
- `python agent.py --install-startup` optionally registers a per-user Windows
  logon task. It is never installed automatically.

## Security and privacy

- **Approval gates:** external sends, uploads, account changes and destructive
  actions require explicit human approval. Payment-like actions require exact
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
