"""Encode only freshly captured tool screenshots for local multimodal inference."""
from __future__ import annotations

from io import BytesIO
from pathlib import Path

from .types import ImageAttachment, ToolKind, ToolResult


def screenshot_result(path: str, source: str, max_edge: int = 1280) -> ToolResult:
    """Preserve the saved screenshot while returning bounded transient pixels.

    Call only from trusted screenshot capture tools, never with an arbitrary
    model-provided file path. The caller owns the original file.
    """
    try:
        from PIL import Image
        max_edge = max(640, min(1920, int(max_edge)))
        with Image.open(path) as original:
            ow, oh = original.size
            image = original.convert("RGB")
            image.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)
            width, height = image.size
            buf = BytesIO()
            image.save(buf, format="PNG", optimize=True)
            mime = "image/png"
            if buf.tell() > 1024 * 1024:
                buf = BytesIO()
                image.save(buf, format="JPEG", quality=88, optimize=True)
                mime = "image/jpeg"
            if buf.tell() > 2 * 1024 * 1024:
                raise ValueError("encoded screenshot exceeds 2 MiB")
        attachment = ImageAttachment(buf.getvalue(), mime, source, width, height, ow, oh)
        return ToolResult(ToolKind.OK,
            f"{source} captured. Original {ow}x{oh}; model image {width}x{height}. "
            f"Saved locally: {Path(path)}. Use the actual attached image, not file tools, to inspect visual content.",
            image=attachment)
    except Exception as exc:
        return ToolResult(ToolKind.ERROR,
            f"ERROR encoding {source} for vision: {type(exc).__name__}: {exc}. Screenshot saved locally at {path}.")
