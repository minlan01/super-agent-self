"""Provider transports — one api_mode's request/response data path.

Structure ported from Hermes-agent ``agent/transports/base.py``.
Portions Copyright (c) 2025 Nous Research, MIT License.

A ProviderTransport owns exactly one api_mode's data path:
convert_messages -> convert_tools -> build_kwargs -> normalize_response.
Client construction, streaming, credentials, caching hints, retries and
interruption stay in the providers / router (mirroring Hermes, where they
stay in the agent loop).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

from packages.llm_gateway.base import LLMMessage


@dataclass
class NormalizedResponse:
    """Transport-agnostic normalized completion."""

    content: str
    tool_calls: list = field(default_factory=list)
    finish_reason: str = "stop"
    raw: Any = None
    # Chain-of-thought from reasoning models (DeepSeek ``reasoning_content``).
    reasoning_content: str = ""


class ProviderTransport(ABC):
    """Base class for a single api_mode's data path.

    Transports are stateless with respect to requests: they convert
    inputs into wire format and normalize raw responses back. Anything
    connection-scoped (client, credentials, streaming) stays in the
    provider classes.
    """

    def __init__(self) -> None:
        # Provider-native stop reason -> canonical (OpenAI-style) reason.
        # Transports without provider-native reasons keep this empty, which
        # makes map_finish_reason a passthrough.
        self._STOP_REASON_MAP: dict[str, str] = {}

    @property
    @abstractmethod
    def api_mode(self) -> str:
        """Identifier of the api_mode this transport handles."""
        ...

    @abstractmethod
    def convert_messages(self, messages: list[LLMMessage]) -> Any:
        """Convert gateway messages into this api_mode's wire format."""
        ...

    @abstractmethod
    def convert_tools(self, tools: list[Any] | None) -> Any:
        """Convert tool definitions into this api_mode's wire format."""
        ...

    @abstractmethod
    def build_kwargs(
        self,
        converted_messages: Any,
        converted_tools: Any = None,
        *,
        json_mode: bool = False,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Assemble the request body from converted messages and tools."""
        ...

    @abstractmethod
    def normalize_response(self, raw: Any) -> NormalizedResponse:
        """Normalize a raw api-mode payload into a NormalizedResponse."""
        ...

    def validate_response(self, raw: Any) -> bool:
        """Return True if the raw payload is well-formed enough to parse."""
        return True

    def extract_cache_stats(self, raw: Any) -> dict[str, int] | None:
        """Return cache hit/miss stats from the raw payload, if any."""
        return None

    def extract_usage(self, raw: Any) -> dict[str, int] | None:
        """Extract token usage from the full raw response payload, if any.

        Like ``extract_cache_stats``, this hook receives the whole raw
        response (not a sub-dict) so every api_mode agrees on the input.
        Default: no usage info.
        """
        return None

    def map_finish_reason(self, reason: str) -> str:
        """Map a provider-native stop reason to the canonical form.

        Utility for callers that need a canonical finish_reason; the
        mapped value is kept on ``NormalizedResponse.finish_reason``.
        Transports without a mapping pass the reason through; reasons not
        present in a mapping fall back to ``"stop"``.
        """
        if not self._STOP_REASON_MAP:
            return reason
        return self._STOP_REASON_MAP.get(reason, "stop")
