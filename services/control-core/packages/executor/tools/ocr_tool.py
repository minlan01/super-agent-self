"""OCR tool (P6, batch 20) — local text extraction from images.

Wraps pytesseract with graceful degradation: missing python package or
missing Tesseract binary both return a helpful install hint instead of a
stack trace. Language auto-picks chi_sim+eng when the traineddata is
installed, else falls back to eng.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
from pathlib import Path
from typing import Any

from packages.policy.unified_registry import tool_registry

from .base import ExecutionContext, ToolBase, ToolResult

logger = logging.getLogger(__name__)

_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".bmp", ".gif", ".tif", ".tiff", ".webp"}
_MAX_IMAGE_BYTES = 10 * 1024 * 1024

_INSTALL_HINT = (
    "OCR 不可用：未检测到 Tesseract。安装方法：winget install "
    "UB-Mannheim.TesseractOCR（中文识别需在安装时勾选 Additional language "
    "data -> Chinese）；安装后重启本程序。"
)


def _detect_language(pytesseract: Any) -> str:
    """Prefer chi_sim+eng when the traineddata is installed."""
    try:
        langs = set(pytesseract.get_languages(config=""))
    except Exception:
        return "eng"
    has_chi = "chi_sim" in langs
    return "chi_sim+eng" if has_chi else "eng"


@tool_registry.register(
    category="vision",
    risk_level="low",
    emoji="🔤",
    params_schema={
        "type": "object",
        "required": ["image_path"],
        "properties": {
            "image_path": {"type": "string", "description": "Path to the image file"},
            "lang": {
                "type": "string",
                "description": "Tesseract language code (default: auto chi_sim+eng/eng)",
            },
        },
        "additionalProperties": False,
    },
)
class OcrReadTool(ToolBase):
    """Read text from a local image via offline OCR."""

    name = "ocr.read"
    description = (
        "Extract text from a local image using offline OCR (Tesseract). "
        "Use for reading text in screenshots/photos when the vision LLM is "
        "unavailable or the text must be extracted verbatim. Chinese works "
        "when chi_sim traineddata is installed."
    )

    async def execute(self, args: dict[str, Any], context: ExecutionContext) -> ToolResult:
        raw = str(args.get("image_path", "")).strip()
        if not raw:
            return ToolResult(success=False, error="image_path is required")

        p = Path(raw)
        try:
            p = p.resolve()
        except OSError:
            return ToolResult(success=False, error=f"invalid path: {raw}")
        if not p.is_file():
            return ToolResult(success=False, error=f"image not found: {raw}")
        if p.suffix.lower() not in _IMAGE_SUFFIXES:
            return ToolResult(success=False, error=f"unsupported image type: {p.suffix}")
        try:
            if p.stat().st_size > _MAX_IMAGE_BYTES:
                return ToolResult(success=False, error="image too large (max 10MB)")
        except OSError as e:
            return ToolResult(success=False, error=f"cannot read image: {e}")

        try:
            import pytesseract
        except ImportError:
            return ToolResult(success=False, error="pytesseract 未安装（pip install pytesseract）")
        if not shutil.which("tesseract"):
            return ToolResult(success=False, error=_INSTALL_HINT)

        lang = str(args.get("lang", "")).strip() or _detect_language(pytesseract)

        def _ocr() -> str:
            from PIL import Image

            with Image.open(p) as img:
                return pytesseract.image_to_string(img, lang=lang).strip()

        try:
            text = await asyncio.to_thread(_ocr)
        except Exception as e:
            # common cause: requested lang without traineddata
            return ToolResult(success=False, error=f"OCR failed (lang='{lang}'): {e}")

        if not text:
            return ToolResult(
                success=True,
                output=f"(OCR extracted no text from {p.name}, lang='{lang}')",
            )
        return ToolResult(
            success=True,
            output=f"[OCR {p.name} lang='{lang}']\n{text[:6000]}",
        )
