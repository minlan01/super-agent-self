"""Anthropic Messages API transport.

Data path extracted from AnthropicProvider's message conversion
(system separation, cache_control, thinking blocks) and response
parsing (text/thinking extraction, usage mapping) — behavior preserved.
"""

from __future__ import annotations

from typing import Any

from packages.llm_gateway.base import LLMMessage
from packages.llm_gateway.transports.base import NormalizedResponse, ProviderTransport


class AnthropicTransport(ProviderTransport):
    """Data path for the Anthropic Messages API."""

    def __init__(
        self,
        *,
        model: str = "",
        max_tokens: int = 4096,
        temperature: float = 0.1,
        thinking_config: dict[str, Any] | None = None,
    ) -> None:
        super().__init__()
        self.model = model
        self.max_tokens = max_tokens
        self.temperature = temperature
        self.thinking_config = thinking_config or {}
        # Anthropic stop_reason -> OpenAI-style finish reason; unknown -> "stop".
        self._STOP_REASON_MAP = {
            "end_turn": "stop",
            "max_tokens": "length",
            "stop_sequence": "stop",
            "tool_use": "tool_calls",
            "refusal": "content_filter",
            "pause_turn": "stop",
        }

    @property
    def api_mode(self) -> str:
        return "anthropic_messages"

    def convert_messages(self, messages: list[LLMMessage]) -> tuple[str, list[dict[str, Any]]]:
        """Split system messages from conversation messages.

        Anthropic requires system as a separate top-level parameter.
        Returns (system_text, messages_list).
        """
        system_parts: list[str] = []
        converted: list[dict[str, Any]] = []

        for msg in messages:
            if msg.role == "system":
                system_parts.append(msg.content)
                continue

            content: list[dict[str, Any]] = [{"type": "text", "text": msg.content}]

            # Add cache_control hint if present
            if msg.cache_control:
                content[0]["cache_control"] = msg.cache_control

            # msg.thinking is deliberately dropped. LLMMessage carries no
            # signature, and the Messages API rejects an unsigned thinking
            # block with HTTP 400 -- e.g. DeepSeek reasoning_content relayed
            # through a failover chain. Only Claude's own signed blocks may
            # go back, and those never travel on LLMMessage.thinking.

            converted.append({"role": msg.role, "content": content})

        system_text = "\n\n".join(system_parts)
        return system_text, converted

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
        system_text, converted = converted_messages

        body: dict[str, Any] = {
            "model": self.model,
            "max_tokens": kwargs.pop("max_tokens", self.max_tokens),
            "messages": converted,
        }

        if system_text:
            body["system"] = system_text

        if self.thinking_config.get("enabled"):
            body["thinking"] = {
                "type": "enabled",
                "budget_tokens": self.thinking_config.get("budget_tokens", 10000),
            }
        elif not json_mode:
            body["temperature"] = kwargs.pop("temperature", self.temperature)

        return body

    def extract_text(self, data: dict[str, Any]) -> str:
        """Extract text content from Anthropic response blocks."""
        content_blocks = data.get("content", [])
        text_parts: list[str] = []
        for block in content_blocks:
            if block.get("type") == "text":
                text_parts.append(block.get("text", ""))
        return "\n".join(text_parts)

    def extract_thinking(self, data: dict[str, Any]) -> str | None:
        """Extract thinking content from response blocks."""
        content_blocks = data.get("content", [])
        thinking_parts: list[str] = []
        for block in content_blocks:
            if block.get("type") == "thinking":
                thinking_parts.append(block.get("thinking", ""))
        return "\n".join(thinking_parts) if thinking_parts else None

    def extract_usage(self, raw: dict[str, Any]) -> dict[str, int]:
        """Extract token usage from the full raw response payload."""
        usage = raw.get("usage", {})
        return {
            "prompt_tokens": usage.get("input_tokens", 0),
            "completion_tokens": usage.get("output_tokens", 0),
        }

    def normalize_response(self, raw: dict[str, Any]) -> NormalizedResponse:
        finish_reason = raw.get("stop_reason") or "stop"
        return NormalizedResponse(
            content=self.extract_text(raw),
            finish_reason=self.map_finish_reason(finish_reason),
            raw=raw,
        )
