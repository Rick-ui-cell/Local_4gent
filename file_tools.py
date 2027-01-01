"""Small, bounded read-only filesystem utilities."""
from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path


def _path(raw):
    path = Path(os.path.expanduser(raw))
    if not path.is_absolute() and path.parts and path.parts[0].casefold() in {
        "desktop", "documents", "downloads", "pictures", "music", "videos"
    }:
        path = Path.home() / path
    return path


def _info(path):
    stat = path.stat()
    return {"name": path.name, "path": str(path.absolute()),
            "kind": "directory" if path.is_dir() else "file",
            "size_bytes": stat.st_size if path.is_file() else None,
            "modified_local": datetime.fromtimestamp(stat.st_mtime).isoformat(timespec="seconds")}


def get_file_info(path):
    """Get exact path, type, byte size and last modification without reading contents."""
    try:
        return _info(_path(path))
    except OSError as exc:
        return f"ERROR: {exc}"


def list_directory_details(directory, limit=25, offset=0):
    """List directory entries with type, size, modification and pagination."""
    limit = max(1, min(50, int(limit)))
    offset = max(0, int(offset))
    try:
        folder = _path(directory)
        entries = sorted(folder.iterdir(), key=lambda p: p.name.casefold())
        result = []
        for entry in entries[offset:offset + limit]:
            try:
                result.append(_info(entry))
            except OSError as exc:
                result.append({"name": entry.name, "error": str(exc)})
        next_offset = offset + limit if offset + limit < len(entries) else None
        return {"directory": str(folder.absolute()), "total_entries": len(entries),
                "next_offset": next_offset, "entries": result}
    except OSError as exc:
        return f"ERROR: {exc}"


def search_file_text(path, query, case_sensitive=False, max_matches=15):
    """Literal text search with line numbers, capped to the first 8 MiB of one file."""
    if not query:
        return "ERROR: query cannot be empty."
    limit = max(1, min(30, int(max_matches)))
    cap = 8 * 1024 * 1024
    try:
        source = _path(path)
        with source.open("rb") as f:
            raw = f.read(cap + 1)
        if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
            text = raw[:cap].decode("utf-16", errors="replace")
        else:
            if b"\x00" in raw[:4096]:
                return "ERROR: this appears to be a binary file."
            text = raw[:cap].decode("utf-8-sig", errors="replace")
        needle = query if case_sensitive else query.casefold()
        matches = []
        for index, line in enumerate(text.splitlines(), 1):
            haystack = line if case_sensitive else line.casefold()
            if needle in haystack:
                if len(matches) == limit:
                    return {"path": str(source.absolute()), "matches": matches, "more_matches": True,
                            "file_scan_truncated": len(raw) > cap}
                start = max(0, haystack.index(needle) - 80)
                matches.append({"line": index, "text": line[start:start+240]})
        return {"path": str(source.absolute()), "matches": matches, "more_matches": False,
                "file_scan_truncated": len(raw) > cap}
    except OSError as exc:
        return f"ERROR: {exc}"


FUNCTIONS = {fn.__name__: fn for fn in (get_file_info, list_directory_details, search_file_text)}


def _schema(name, description, properties, required):
    return {"type": "function", "function": {"name": name, "description": description,
            "parameters": {"type": "object", "properties": properties, "required": required}}}


TOOL_SCHEMAS = [
    _schema("get_file_info", "Check if a file/folder exists and get its absolute path, type, size and modified time.",
            {"path": {"type": "string"}}, ["path"]),
    _schema("list_directory_details", "List directory entries with size, type and date. Use next_offset for more pages.",
            {"directory": {"type": "string"}, "limit": {"type": "integer", "description": "Default 25, max 50"},
             "offset": {"type": "integer", "description": "Start index, default 0"}}, ["directory"]),
    _schema("search_file_text", "Find literal text in one text file and return matching line numbers and excerpts.",
            {"path": {"type": "string"}, "query": {"type": "string"}, "case_sensitive": {"type": "boolean"},
             "max_matches": {"type": "integer", "description": "Default 15, max 30"}}, ["path", "query"]),
]
