"""Image Input Routing — capability-probed multi-backend vision analysis.

Adapted from Hermes Agent's agent/image_routing.py (MIT license). Instead of
hardcoding one vision backend, probe the configured providers:

1. Read ``supports_vision`` (and optional ``vision_model``) flags from
   configs/models.yaml.
2. Keep only providers whose API key env var is actually set.
3. Try each in order until one answers; callers get ``(answer, provider)``.

Native vs text mode: when any vision-capable provider is available we go
"native" (image goes to the model directly). Otherwise callers fall back to
metadata-only analysis — the "text" degradation path.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import httpx
import structlog

logger = structlog.get_logger()

_CONFIG_PATHS = [
    Path("configs/models.yaml"),
    Path(__file__).resolve().parents[2] / "configs" / "models.yaml",
]


def _load_providers() -> dict[str, dict[str, Any]]:
    import yaml

    for path in _CONFIG_PATHS:
        if path.is_file():
            try:
                data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
                providers = data.get("providers") or {}
                if isinstance(providers, dict):
                    return providers
            except Exception:
                logger.warning("Failed to load %s", path)
    return {}


def provider_supports_vision(provider_name: str) -> bool:
    cfg = _load_providers().get(provider_name) or {}
    return bool(cfg.get("supports_vision"))


def available_vision_providers() -> list[tuple[str, dict[str, Any]]]:
    """Vision-capable providers whose credentials exist, in config order."""
    out: list[tuple[str, dict[str, Any]]] = []
    for name, cfg in _load_providers().items():
        if not isinstance(cfg, dict) or not cfg.get("supports_vision"):
            continue
        env_keys = cfg.get("env_keys") or []
        if env_keys and not any(os.environ.get(k) for k in env_keys):
            continue
        out.append((name, cfg))
    return out


def decide_image_input_mode() -> str:
    """"native" when a vision backend is reachable, else "text" (metadata)."""
    return "native" if available_vision_providers() else "text"


async def analyze_image(
    image_bytes: bytes,
    mime: str,
    question: str,
) -> tuple[str, str]:
    """Analyze an image with the first working vision provider.

    Returns (answer, provider_name). Raises RuntimeError when every backend
    fails so the caller can degrade to metadata.
    """
    import base64

    b64 = base64.b64encode(image_bytes).decode("utf-8")
    errors: list[str] = []

    for name, cfg in available_vision_providers():
        try:
            if cfg.get("type") == "gemini":
                answer = await _analyze_gemini(cfg, b64, mime, question)
            elif cfg.get("type") == "anthropic":
                answer = await _analyze_anthropic(cfg, b64, mime, question)
            else:
                answer = await _analyze_openai_compatible(cfg, b64, mime, question)
            if answer and answer.strip():
                return answer, name
            errors.append(f"{name}: empty answer")
        except Exception as exc:  # noqa: BLE001 — try the next backend
            errors.append(f"{name}: {exc}")
            logger.info("Vision backend %s failed, trying next: %s", name, exc)

    raise RuntimeError("; ".join(errors) or "no vision provider available")


async def _analyze_openai_compatible(
    cfg: dict[str, Any], b64: str, mime: str, question: str
) -> str:
    key = _first_env(cfg.get("env_keys") or [])
    model = cfg.get("vision_model") or cfg.get("model")
    resp = await httpx.AsyncClient(timeout=60).post(
        f"{cfg['base_url'].rstrip('/')}/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "model": model,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": question},
                        {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
                    ],
                }
            ],
        },
    )
    resp.raise_for_status()
    return resp.json().get("choices", [{}])[0].get("message", {}).get("content", "")


async def _analyze_gemini(cfg: dict[str, Any], b64: str, mime: str, question: str) -> str:
    key = _first_env(cfg.get("env_keys") or [])
    model = cfg.get("vision_model") or cfg.get("model")
    resp = await httpx.AsyncClient(timeout=60).post(
        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
        params={"key": key},
        json={
            "contents": [
                {
                    "parts": [
                        {"text": question},
                        {"inline_data": {"mime_type": mime, "data": b64}},
                    ]
                }
            ]
        },
    )
    resp.raise_for_status()
    parts = resp.json().get("candidates", [{}])[0].get("content", {}).get("parts", [])
    return "".join(p.get("text", "") for p in parts)


async def _analyze_anthropic(
    cfg: dict[str, Any], b64: str, mime: str, question: str
) -> str:
    key = _first_env(cfg.get("env_keys") or [])
    model = cfg.get("vision_model") or cfg.get("model")
    media = mime.split("/")[1]
    if media == "jpg":
        media = "jpeg"
    resp = await httpx.AsyncClient(timeout=60).post(
        "https://api.anthropic.com/v1/messages",
        headers={"x-api-key": key, "anthropic-version": "2023-06-01"},
        json={
            "model": model,
            "max_tokens": 1024,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "image",
                            "source": {"type": "base64", "media_type": f"image/{media}", "data": b64},
                        },
                        {"type": "text", "text": question},
                    ],
                }
            ],
        },
    )
    resp.raise_for_status()
    return "".join(b.get("text", "") for b in resp.json().get("content", []))


def _first_env(keys: list[str]) -> str:
    for k in keys:
        if os.environ.get(k):
            return os.environ[k]
    return ""
