"""Vision Analyze — describe and analyze images.

Activates the vision package. Uses LLM with vision capability
or falls back to basic image metadata.
"""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Any

from packages.executor.tools.base import ExecutionContext, ToolBase, ToolResult
from packages.policy.unified_registry import tool_registry

MAX_IMAGE_SIZE = 5 * 1024 * 1024  # 5MB
SUPPORTED_FORMATS = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp"}


@tool_registry.register(
    category="media",
    risk_level="low",
    emoji="👁",
    params_schema={
        "type": "object",
        "required": ["image_path"],
        "properties": {
            "image_path": {
                "type": "string",
                "description": "Path to the image file",
            },
            "question": {
                "type": "string",
                "description": "What to analyze about the image (default: general description)",
            },
        },
    },
)
class VisionAnalyzeTool(ToolBase):
    """Analyze an image using vision AI or basic metadata."""

    name = "vision.analyze"
    description = (
        "Analyze an image: describe content, extract text (OCR), "
        "identify objects, or answer questions about the image."
    )

    async def execute(self, args: dict[str, Any], context: ExecutionContext) -> ToolResult:
        image_path_str = str(args.get("image_path", "")).strip()
        question = str(args.get("question", "Describe this image in detail.")).strip()

        if not image_path_str:
            return ToolResult(success=False, error="image_path is required")

        image_path = Path(image_path_str)
        if not image_path.exists():
            return ToolResult(success=False, error=f"Image not found: {image_path_str}")

        if image_path.suffix.lower() not in SUPPORTED_FORMATS:
            return ToolResult(
                success=False,
                error=f"Unsupported format: {image_path.suffix}. Supported: {', '.join(sorted(SUPPORTED_FORMATS))}",
            )

        size = image_path.stat().st_size
        if size > MAX_IMAGE_SIZE:
            return ToolResult(success=False, error=f"Image too large: {size} bytes (max {MAX_IMAGE_SIZE})")

        # Try vision LLM first (capability-probed routing across providers)
        try:
            return await self._analyze_with_llm(image_path, question)
        except Exception:
            # Fallback to basic info
            return self._basic_info(image_path, size)

    async def _analyze_with_llm(self, image_path: Path, question: str) -> ToolResult:
        """Analyze via image routing: first working vision-capable provider."""
        from packages.vision.image_routing import analyze_image, decide_image_input_mode

        image_data = image_path.read_bytes()
        mime = f"image/{image_path.suffix.lstrip('.').lower()}"
        if mime == "image/jpg":
            mime = "image/jpeg"

        if decide_image_input_mode() == "text":
            raise ValueError("no vision-capable provider configured")

        answer, provider = await analyze_image(image_data, mime, question)
        return ToolResult(
            success=True,
            output=f"[vision:{provider}] {answer or '(no response from vision model)'}",
        )

    def _basic_info(self, image_path: Path, size: int) -> ToolResult:
        """Fallback: basic image metadata without AI."""
        info = {
            "file": image_path.name,
            "format": image_path.suffix.upper().lstrip("."),
            "size_bytes": size,
            "size_human": f"{size / 1024:.1f} KB" if size < 1024 * 1024 else f"{size / 1024 / 1024:.1f} MB",
        }

        # Try to get dimensions
        try:
            from PIL import Image

            with Image.open(str(image_path)) as img:
                info["width"] = img.width
                info["height"] = img.height
                info["mode"] = img.mode
        except ImportError:
            info["note"] = "PIL not installed — dimensions unavailable"
        except Exception:
            pass

        lines = [f"👁 Image: {info['file']}", f"  Format: {info['format']}"]
        if "width" in info:
            lines.append(f"  Dimensions: {info['width']}x{info['height']}")
        lines.append(f"  Size: {info['size_human']}")

        return ToolResult(
            success=True,
            output="\n".join(lines) + "\n\n(For AI analysis, set ZHIPUAI_API_KEY)",
        )
