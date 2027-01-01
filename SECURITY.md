# Security policy

Local_4gent controls a Windows desktop, files, shells, browsers and external
services. Treat it as powerful automation software, not as a security sandbox.

## Reporting a vulnerability

Please report security issues privately through this repository's GitHub
**Security → Report a vulnerability** (private advisory). Do not open a public
issue for an unreported vulnerability, and do not include real API keys,
tokens, cookies, passwords or private state data in a report.

Include the affected file/version, steps to reproduce, impact and any suggested
mitigation. You can replace secrets with obvious placeholders.

## Secrets and private data

- API keys belong only in environment variables or the gitignored `.env` file.
  They are never required in source code, SQLite state, traces, screenshots or
  logs. The first-run wizard asks for a key with hidden input and writes it
  only to `.env`; it never prints the key or changes an existing `.env`.
- The installer adds `%LOCALAPPDATA%\Local_4gent\bin` to the per-user `PATH` so
  the `l4g` command works. It does not request administrator rights, install a
  logon task or overwrite an unrelated `l4g` command.
- `Uninstall.bat` removes only the `l4g.cmd` carrying the installer's marker and
  its PATH entry. `.venv` is deleted only when confirmed, and local data is
  deleted only after typing `DELETE`; the project folder is left in place for
  manual removal.
- `.env`, `state/`, `browser_profile/`, `chrome_profile/`, `screenshots/`,
  `traces/` and `*.log` are gitignored. Never commit them.
- Rotate any key that was ever posted in chat, a screenshot, a commit or a log.
  Removing the file does not make an exposed key safe.
- Local state is plaintext SQLite (`state/local_4gent.sqlite3` by default) and
  may contain conversation history, saved memory, task results and tool output.
  It is not encrypted or synchronized. Treat backups and screenshots the same
  way.
- The optional daemon binds to loopback only and requires a bearer token from
  `state/daemon.token`. Do not expose its port through an unauthenticated
  proxy.

## Trust boundaries

- Plugins (`plugins/`), recipes (`recipes/`), MCP servers (`mcp_config.json`)
  and local model servers are trusted code/config you choose to run. Install
  only sources you trust.
- Browser login walls, two-factor prompts, CAPTCHAs and anti-bot gates are
  intentionally left for a human. Local_4gent does not bypass them.
- Approval gates are part of the safety design. Do not add tools, plugins or
  prompt changes that let the model approve its own actions.
- Grant unattended tasks the narrowest profile, app list, folder and origin
  they need. Use a dedicated Windows account or VM for stronger isolation.

## Supported versions

Security fixes are applied to the latest code on the default branch.
