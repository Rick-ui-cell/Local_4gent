# Local_4gent recipes

Reusable unattended runbooks. A recipe bundles an expert prompt with a
conservative profile, scope and budgets. Each `.json` file in this folder (or
in `LOCAL_4GENT_RECIPES`) is discovered automatically; files starting with `_`
are ignored and a broken recipe is reported without disabling the others.

```json
{
  "name": "notepad-note",
  "description": "Type a note into a new Notepad document.",
  "profile": "desktop",
  "apps": ["notepad.exe"],
  "window_titles": ["*Notepad*"],
  "limits": {"max_steps": 12, "max_actions": 15, "max_seconds": 120, "max_failures": 2},
  "prompt": "Open Notepad, create a new blank document, type exactly: {note}. Verify it and do not save."
}
```

Allowed keys: `name` (2-48 lowercase `a-z0-9_-`), `description`, `prompt`,
`profile` (`read`, `workspace`, `browser`, `desktop`), `root`, `origins`,
`apps`, `window_titles`, `allowed_verbs`, `allowed_keys`, `limits`
(`max_steps`, `max_actions`, `max_seconds`, `max_failures`) and optional
`repeat_seconds` (60 seconds to 365 days). Unknown keys are rejected.

Placeholders like `{note}` or `{folder}` may appear in `prompt` and any scope
string. Use only simple variable names; formatting specs and conversions are
rejected. Every placeholder must be supplied when queueing, and extra variables
are rejected. The final prompt and scope are validated by the same
`scope_for` rules as `/task add` — a recipe cannot grant tools, apps, URLs,
keys or budgets outside the existing permission profiles.

## Queueing

```powershell
python agent.py            # interactive shell
/recipes
/task add --recipe ram-check
```

Supply each variable with its own `--var`:

```text
/task add --recipe system-health-report --var "folder=C:\Reports" --var "filename=health-2026-12-30.md"
/task add --recipe notepad-note --var "note=Call the vendor tomorrow" --in 5m
```

Schedule flags `--in`, `--at` and `--every` override or add timing; a recipe's
own `repeat_seconds` applies unless `--every` is given. Scope, profile and
limits always come from the recipe (passing `--profile`, `--app`, `--max-*`,
etc. with `--recipe` is an error).

Daemon equivalents:

```
GET  /recipes
POST /tasks  {"recipe": "ram-check"}
POST /tasks  {"recipe": "notepad-note", "vars": {"note": "Call the vendor"}, "in": "5m"}
```

`POST /tasks` with a recipe accepts only `recipe`, `vars`, `in`, `at`, `due`,
`every` and `repeat_seconds`; any prompt/profile/scope/limit override is
rejected with HTTP 400.

Recipes only package instructions and limits. Safety still comes from the
unattended permission profiles, red-action blocking, per-job budgets and
approval gates. Treat recipe files as code you trust: do not install recipes
from untrusted sources.
