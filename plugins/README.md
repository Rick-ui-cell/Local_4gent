# Local_4gent plugins

Trusted local Python tools loaded into the interactive `plugins` toolset.

A plugin is a `.py` file in this folder (or in `LOCAL_4GENT_PLUGINS`) exposing
either `register(api)` or `TOOLS` (a list of `ToolSpec` objects):

```python
def register(api):
    @api.tool(timeout=10)
    def local_time() -> str:
        """Return the current local time."""
        import datetime
        return datetime.datetime.now().isoformat(timespec="seconds")
```

Schemas are derived from type hints and the docstring; pass `name=`,
`description=`, `parameters=` or `timeout=` to override. Files starting with
`_` are ignored. A broken plugin is reported in `registry.plugin_report` and
cannot stop the built-in tools from loading.

Plugin tools are **interactive only**: unattended task profiles (`read`,
`workspace`, `browser`, `desktop`) never expose them. Plugins run with full
Python privileges, so only place code here that you trust.
