"""Regression tests for GeminiProvider request timeout wiring.

The base class only sets ``self._timeout`` (packages/llm_gateway/base.py:95)
and gemini_provider.generate() passes ``timeout=self.timeout`` per request,
so the provider must expose ``self.timeout`` itself. These tests run against
the network-free seam (_get_client), mirroring test_provider_transports.py.
"""

from unittest.mock import MagicMock

import pytest

from packages.llm_gateway.base import LLMMessage, LLMResponse
from packages.llm_gateway.gemini_provider import GeminiProvider

GEMINI_RAW = {
    "candidates": [
        {"content": {"parts": [{"text": "pong"}]}, "finishReason": "STOP"}
    ],
    "usageMetadata": {"promptTokenCount": 7, "candidatesTokenCount": 2},
}


def _make_provider(monkeypatch, payload):
    """GeminiProvider with a mocked httpx client; returns (provider, captured)."""
    provider = GeminiProvider({"name": "g", "timeout": 30.0})
    mock_resp = MagicMock(status_code=200)
    mock_resp.json.return_value = payload
    captured = {}

    async def fake_post(url, json=None, headers=None, timeout=None):
        captured["timeout"] = timeout
        return mock_resp

    mock_client = MagicMock()
    mock_client.post = fake_post

    async def fake_get_client():
        return mock_client

    monkeypatch.setattr(provider, "_get_client", fake_get_client)
    return provider, captured


@pytest.mark.unit
class TestGeminiProviderTimeout:
    async def test_generate_passes_configured_timeout_and_parses(self, monkeypatch):
        provider, captured = _make_provider(monkeypatch, GEMINI_RAW)
        response = await provider.generate([LLMMessage(role="user", content="ping")])
        assert isinstance(response, LLMResponse)
        assert response.content == "pong"
        assert response.provider == "gemini"
        assert captured["timeout"] == 30.0

    async def test_generate_missing_candidates_returns_empty_content(self, monkeypatch):
        provider, _ = _make_provider(monkeypatch, {"error": "no candidates"})
        response = await provider.generate([LLMMessage(role="user", content="ping")])
        assert response.content == ""
