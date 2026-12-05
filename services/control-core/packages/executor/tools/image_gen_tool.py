"""Image Generation Tool 鈥?creates images from text via ZhipuAI CogView API."""

from __future__ import annotations

import os
from pathlib import Path

from packages.executor.tools._doc_utils import output_dir
from packages.executor.tools.base import ExecutionContext, ToolBase, ToolResult
from packages.security.safe_http import BlockedURLError, TooManyRedirectsError, get_guarded

_ALLOWED_SIZES = frozenset({
    "768x768", "1024x1024", "768x1344", "864x1152",
    "1344x768", "1152x864", "1440x720", "720x1440",
})

_API_BASE = "https://open.bigmodel.cn"
_API_PATH = "/api/paas/v4/images/generations"


class ImageGenTool(ToolBase):
    """Generate an image from a text description using ZhipuAI CogView."""

    name = "image.generate"
    description = "Generate an image from text description. Requires ZHIPUAI_API_KEY."
    risk_level = "medium"

    parameters = {
        "type": "object",
        "properties": {
            "prompt": {"type": "string", "description": "Image description"},
            "size": {
                "type": "string",
                "enum": sorted(_ALLOWED_SIZES),
                "description": "Image dimensions (default 1024x1024)",
            },
        },
        "required": ["prompt"],
    }

    async def execute(self, args: dict, context=None) -> ToolResult:
        api_key = os.environ.get("ZHIPUAI_API_KEY", "")
        if not api_key:
            return ToolResult(
                success=False,
                error="ZHIPUAI_API_KEY not set. Get one from https://open.bigmodel.cn",
            )

        prompt_text = args.get("prompt", "")
        image_size = args.get("size", "1024x1024")

        if not prompt_text:
            return ToolResult(success=False, error="prompt is required")
        if image_size not in _ALLOWED_SIZES:
            image_size = "1024x1024"

        try:
            import httpx

            # Call CogView API (fixed domain, no dynamic URL construction)
            api_response = httpx.post(
                _API_BASE + _API_PATH,
                headers={
                    "Authorization": "Bearer " + api_key,
                    "Content-Type": "application/json",
                },
                json={
                    "model": "cogview-3-plus",
                    "prompt": prompt_text,
                    "size": image_size,
                },
                timeout=60,
            )

            if api_response.status_code != 200:
                return ToolResult(
                    success=False,
                    error="CogView API returned HTTP " + str(api_response.status_code),
                )

            response_data = api_response.json()
            image_entries = response_data.get("data", [])

            if not image_entries:
                return ToolResult(success=False, error="No image data in response")

            # Get the image URL from the trusted API response
            image_url = image_entries[0].get("url", "")
            if not image_url:
                return ToolResult(success=False, error="No image URL in response")

            # Validate URL is from trusted domain
            if not image_url.startswith("https://"):
                return ToolResult(success=False, error="Invalid image URL protocol")

            # Download the generated image. The URL comes from the upstream
            # response body, so every hop (redirects included) goes through
            # the SSRF guard instead of follow_redirects=True. Wrapped on its
            # own so a failure down here is never reported as a CogView error.
            try:
                image_response = get_guarded(image_url, timeout=30)
            except httpx.TimeoutException:
                return ToolResult(success=False, error="Image download timeout (30 seconds)")
            except httpx.ConnectError:
                return ToolResult(success=False, error="Cannot connect to image host")

            if image_response.status_code != 200:
                return ToolResult(success=False, error="Failed to download generated image")

            # Save to workspace outputs
            from packages.executor.tools._doc_utils import make_path

            output_path = make_path(prompt_text[:20] or "generated", "png")
            output_path.write_bytes(image_response.content)
            size_bytes = len(image_response.content)

        except (BlockedURLError, TooManyRedirectsError) as error:
            return ToolResult(
                success=False,
                error="Image download blocked by SSRF guard: " + str(error),
            )
        except httpx.TimeoutException:
            return ToolResult(success=False, error="CogView API timeout (60 seconds)")
        except httpx.ConnectError:
            return ToolResult(success=False, error="Cannot connect to ZhipuAI API")
        except Exception as error:
            return ToolResult(success=False, error="Image generation failed: " + str(error))

        # Returned from outside the try: a failure while building this result
        # must surface as a real exception, not as "Image generation failed".
        return ToolResult(
            success=True,
            output=f"Image saved: {output_path} ({image_size}, {size_bytes} bytes)",
            artifacts=[str(output_path)],
        )
