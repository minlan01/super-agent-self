"""OpenAI-compatible (chat completions) transport.

Data path extracted from DeepSeekProvider's OpenAI-compatible body
building and response parsing (behavior preserved).
"""

from __future__ import annotations

from typing import Any

from packages.llm_gateway.base import LLMMessage
from packages.llm_gateway.transports.base import NormalizedResponse, ProviderTransport


class OpenAICompatibleTransport(ProviderTransport):
    """Data path for OpenAI-compatible chat completions APIs."""

    def __init__(
        self,
        *,
        model: str = "",
        max_tokens: int = 4096,
        temperature: float = 0.1,
        extra_body: dict[str, Any] | None = None,
        emit_reasoning_content: bool = False,
    ) -> None:
        super().__init__()
        self.model = model
        self.max_tokens = max_tokens
        self.temperature = temperature
        self.extra_body = extra_body or {}
        # DeepSeek-only: echo ``reasoning_content`` on assistant turns. Other
        # OpenAI-compatible endpoints may 400 on the unknown message field.
        self.emit_reasoning_content = emit_reasoning_content

    @property
    def api_mode(self) -> str:
        return "chat_completions"

    def convert_messages(self, messages: list[LLMMessage]) -> list[dict[str, str]]:
        converted: list[dict[str, str]] = []
        for m in messages:
            msg = {"role": m.role, "content": m.content}
            if self.emit_reasoning_content and m.role == "assistant" and m.thinking:
                # DeepSeek requires the chain-of-thought on every reasoning
                # assistant turn; dropping it silently shifts the signature.
                msg["reasoning_content"] = m.thinking
            converted.append(msg)
        return converted

    def convert_tools(self, tools: list[Any] | None) -> list[Any]:
        # The gateway has no tool path yet; pass through unchanged.
        return list(tools) if tools else []

    def build_kwargs(
        self,
        converted_messages: Any,
        converted_tools: Any = None,
        *,
        json_mode: bool = False,
        **kwargs: Any,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": self.model,
            "messages": converted_messages,
            "max_tokens": kwargs.get("max_tokens", self.max_tokens),
            "temperature": kwargs.get("temperature", self.temperature),
        }
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        if self.extra_body:
            body.update(self.extra_body)
        return body

    def validate_response(self, raw: Any) -> bool:
        """Require a non-empty choices list, mirroring DeepSeekProvider's guard."""
        choices = raw.get("choices")
        return isinstance(choices, list) and len(choices) > 0

    def extract_usage(self, raw: dict[str, Any]) -> dict[str, int]:
        """Extract token usage from the full raw response payload."""
        raw_usage = raw.get("usage")
        if not raw_usage or not isinstance(raw_usage, dict):
            return {}
        return {
            "prompt_tokens": raw_usage.get("prompt_tokens", 0),
            "completion_tokens": raw_usage.get("completion_tokens", 0),
        }

    def normalize_response(self, raw: dict[str, Any]) -> NormalizedResponse:
        choice = raw["choices"][0]
        msg = choice.get("message") or {}
        finish_reason = choice.get("finish_reason") or "stop"
        # DeepSeek R1/V3 chain-of-thought; some endpoints use ``reasoning``.
        reasoning = msg.get("reasoning_content") or msg.get("reasoning") or ""
        return NormalizedResponse(
            content=msg.get("content", ""),
            finish_reason=self.map_finish_reason(finish_reason),
            raw=raw,
            reasoning_content=reasoning,
        )
