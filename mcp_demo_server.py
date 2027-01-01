"""Tiny MCP server (stdio transport) used as the first test target for
mcp_client.py. Needs nothing beyond the 'mcp' pip package that the client
already requires — no Node.js, no API keys, no downloads.

Added to mcp_config.json out of the box; it proves the MCP plumbing works
end-to-end (spawn -> initialize -> list tools -> call tool).
"""
from mcp.server.mcpserver import MCPServer

mcp = MCPServer("demo")


@mcp.tool()
def add(a: int, b: int) -> int:
    """Add two integers (test tool)."""
    return a + b


@mcp.tool()
def reverse(text: str) -> str:
    """Return the text reversed (test tool)."""
    return text[::-1]


@mcp.tool()
def now_utc() -> str:
    """Current UTC date and time (test tool)."""
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


if __name__ == "__main__":
    mcp.run()
