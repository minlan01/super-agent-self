"""Unit tests for llm_gateway transports and api_mode resolution.

Structure ported from Hermes-agent ``agent/transports/``.
Portions Copyright (c) 2025 Nous Research, MIT License.
"""

import pytest

from packages.llm_gateway.anthropic_provider import AnthropicProvider
from packages.llm_gateway.base import LLMMessage
from packages.llm_gateway.deepseek_provider import DeepSeekProvider
from packages.llm_gateway.provider_router import (
    _TRANSPORTS,
    ProviderRouter,
    resolve_transport,
)
from packages.llm_gateway.transports.anthropic import AnthropicTransport
from packages.llm_gateway.transports.base import NormalizedResponse
from packages.llm_gateway.transports.openai_compatible import OpenAICompatibleTransport


@pytest.mark.unit
class TestTransportRegistry:
    def test_registry_has_both_api_modes(self):
        assert set(_TRANSPORTS) == {"chat_completions", "anthropic_messages"}

    def test_anthropic_provider_type_resolves_anthropic_transport(self):
        transport = resolve_transport(provider_type="anthropic")
        assert isinstance(transport, AnthropicTransport)
        assert transport.api_mode == "anthropic_messages"

    def test_default_resolves_chat_completions_transport(self):
        transport = resolve_transport()
        assert isinstance(transport, OpenAICompatibleTransport)
        assert transport.api_mode == "chat_completions"


@pytest.mark.unit
class TestResolveTransportOrder:
    def test_explicit_api_mode_beats_provider_type(self):
        transport = resolve_transport(api_mode="chat_completions", provider_type="anthropic")
        assert isinstance(transport, OpenAICompatibleTransport)

    def test_provider_type_beats_base_url_heuristic(self):
        transport = resolve_transport(
            provider_type="anthropic", base_url="https://api.deepseek.com/v1"
        )
        assert isinstance(transport, AnthropicTransport)

    def test_base_url_heuristic_applies_when_type_unknown(self):
        # No provider_type at all — the URL heuristic decides.
        transport = resolve_transport(base_url="https://api.anthropic.com/v1")
        assert isinstance(transport, AnthropicTransport)

    def test_falls_back_to_chat_completions(self):
        transport = resolve_transport(
            provider_type="deepseek", base_url="https://api.deepseek.com/v1"
        )
        assert isinstance(transport, OpenAICompatibleTransport)

    def test_known_type_without_mapping_raises(self, monkeypatch):
        # B3-W1: any provider_type without an api_mode mapping raises, even a
        # "known" one. No real known-but-unmapped type exists today, so a
        # ghost registration is patched in; the anthropic base_url proves the
        # URL heuristic no longer rescues mapping-less types.
        monkeypatch.setattr(
            "packages.llm_gateway.provider_router._PROVIDER_TYPES",
            {"legacy_gateway": object},
        )
        with pytest.raises(ValueError, match="has no api_mode mapping"):
            resolve_transport(
                provider_type="legacy_gateway", base_url="https://api.anthropic.com/v1"
            )

    def test_other_known_types_bypass_base_url_heuristic(self):
        for provider_type in ("mock", "openai_compatible", "ollama", "gemini"):
            transport = resolve_transport(
                provider_type=provider_type, base_url="https://api.anthropic.com/v1"
            )
            assert isinstance(transport, OpenAICompatibleTransport)

    def test_unknown_provider_type_raises(self):
        # B3-W1: unknown and known-but-unmapped types share one verdict:
        # ValueError("... has no api_mode mapping").
        with pytest.raises(ValueError, match="has no api_mode mapping"):
            resolve_transport(provider_type="no_such_provider")

    def test_unknown_explicit_api_mode_raises(self):
        with pytest.raises(ValueError, match="Unknown api_mode"):
            resolve_transport(api_mode="nope")


@pytest.mark.unit
class TestMapFinishReason:
    def test_mapped_reason_is_translated(self):
        assert AnthropicTransport().map_finish_reason("max_tokens") == "length"
        assert AnthropicTransport().map_finish_reason("end_turn") == "stop"

    def test_no_mapping_passes_through(self):
        assert OpenAICompatibleTransport().map_finish_reason("tool_calls") == "tool_calls"

    def test_unknown_reason_falls_back_to_stop(self):
        assert AnthropicTransport().map_finish_reason("weird_reason") == "stop"


@pytest.mark.unit
class TestDataPaths:
    def test_anthropic_convert_messages_splits_system(self):
        transport = AnthropicTransport()
        messages = [
            LLMMessage(role="system", content="be brief"),
            LLMMessage(role="user", content="hi", cache_control={"type": "ephemeral"}),
        ]
        system_text, converted = transport.convert_messages(messages)
        assert system_text == "be brief"
        assert converted == [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "hi", "cache_control": {"type": "ephemeral"}}
                ],
            }
        ]

    def test_openai_convert_messages_plain_dicts(self):
        transport = OpenAICompatibleTransport()
        converted = transport.convert_messages([LLMMessage(role="user", content="hi")])
        assert converted == [{"role": "user", "content": "hi"}]

    def test_anthropic_normalize_response(self):
        transport = AnthropicTransport()
        raw = {
            "content": [{"type": "text", "text": "hello"}],
            "stop_reason": "max_tokens",
            "usage": {"input_tokens": 11, "output_tokens": 3},
        }
        normalized = transport.normalize_response(raw)
        assert isinstance(normalized, NormalizedResponse)
        assert normalized.content == "hello"
        assert normalized.finish_reason == "length"
        assert normalized.raw is raw
        assert transport.extract_usage(raw) == {
            "prompt_tokens": 11,
            "completion_tokens": 3,
        }

    def test_openai_normalize_response(self):
        transport = OpenAICompatibleTransport()
        raw = {
            "choices": [
                {"message": {"role": "assistant", "content": "hey"}, "finish_reason": "stop"}
            ]
        }
        normalized = transport.normalize_response(raw)
        assert normalized.content == "hey"
        assert normalized.finish_reason == "stop"

    def test_openai_validate_response_rejects_empty_choices(self):
        transport = OpenAICompatibleTransport()
        assert transport.validate_response({"choices": []}) is False
        assert transport.validate_response({}) is False
        assert transport.validate_response({"choices": [{"message": {"content": "x"}}]}) is True


# ── Runtime equivalence: providers delegating through transports ─────────
# These run against the network-free seam (_request) so they double as
# behavior-preservation evidence vs the pre-transport providers.

DEEPSEEK_RAW = {
    "model": "deepseek-chat",
    "choices": [
        {"message": {"role": "assistant", "content": "pong"}, "finish_reason": "stop"}
    ],
    "usage": {"prompt_tokens": 7, "completion_tokens": 2},
}

ANTHROPIC_RAW = {
    "model": "claude-sonnet-4-20250514",
    "content": [
        {"type": "thinking", "thinking": "pondering"},
        {"type": "text", "text": "pong"},
    ],
    "stop_reason": "end_turn",
    "usage": {"input_tokens": 11, "output_tokens": 3, "cache_read_input_tokens": 4},
}


@pytest.mark.unit
class TestDeepSeekProviderRuntime:
    async def test_generate_sends_inline_messages_and_parses(self, monkeypatch):
        captured = {}
        provider = DeepSeekProvider({"name": "deepseek"})

        async def fake_request(body):
            captured["body"] = body
            return DEEPSEEK_RAW

        monkeypatch.setattr(provider, "_request", fake_request)
        messages = [
            LLMMessage(role="system", content="be brief"),
            LLMMessage(role="user", content="ping"),
        ]
        response = await provider.generate(messages)
        assert captured["body"]["messages"] == [
            {"role": "system", "content": "be brief"},
            {"role": "user", "content": "ping"},
        ]
        assert response.content == "pong"
        assert response.model == "deepseek-chat"
        assert response.provider == "deepseek"
        assert response.usage == {"prompt_tokens": 7, "completion_tokens": 2}
        assert response.raw["choices"][0]["finish_reason"] == "stop"

    async def test_generate_missing_choices_raises(self, monkeypatch):
        provider = DeepSeekProvider({"name": "deepseek"})

        async def fake_request(body):
            return {"error": "no choices"}

        monkeypatch.setattr(provider, "_request", fake_request)
        with pytest.raises(RuntimeError, match="DeepSeek API returned no choices"):
            await provider.generate([LLMMessage(role="user", content="ping")])

    async def test_generate_invalid_message_raises(self, monkeypatch):
        provider = DeepSeekProvider({"name": "deepseek"})

        async def fake_request(body):
            return {"choices": [{"finish_reason": "stop"}]}

        monkeypatch.setattr(provider, "_request", fake_request)
        with pytest.raises(
            RuntimeError, match="DeepSeek API returned invalid message in choice"
        ):
            await provider.generate([LLMMessage(role="user", content="ping")])


@pytest.mark.unit
class TestAnthropicProviderRuntime:
    async def test_generate_splits_system_and_preserves_blocks(self, monkeypatch):
        captured = {}
        provider = AnthropicProvider({"name": "anthropic-test"})

        async def fake_request(body):
            captured["body"] = body
            return ANTHROPIC_RAW

        monkeypatch.setattr(provider, "_request", fake_request)
        messages = [
            LLMMessage(role="system", content="be brief"),
            LLMMessage(role="user", content="hi", thinking="pondering"),
        ]
        response = await provider.generate(messages)
        body = captured["body"]
        assert body["system"] == "be brief"
        # Request side: unsigned thinking is dropped (see the guard test below).
        # "preserves_blocks" is the response side, asserted next.
        assert body["messages"] == [
            {"role": "user", "content": [{"type": "text", "text": "hi"}]}
        ]
        assert response.content == "pong"
        assert response.thinking_content == "pondering"
        assert response.provider == "anthropic"
        # Cached tokens are not part of the canonical usage mapping.
        assert response.usage == {"prompt_tokens": 11, "completion_tokens": 3}

    async def test_generate_drops_thinking_from_history(self, monkeypatch):
        """History carrying DeepSeek reasoning_content must not reach Claude as
        a thinking block: LLMMessage has no signature, so the block would be
        unsigned and the Messages API answers 400."""
        captured = {}
        provider = AnthropicProvider({"name": "anthropic-test"})

        async def fake_request(body):
            captured["body"] = body
            return ANTHROPIC_RAW

        monkeypatch.setattr(provider, "_request", fake_request)
        messages = [
            LLMMessage(role="user", content="q1"),
            LLMMessage(role="assistant", content="a1", thinking="deepseek cot"),
            LLMMessage(role="user", content="q2"),
        ]
        await provider.generate(messages)

        sent = captured["body"]["messages"]
        assert [m["role"] for m in sent] == ["user", "assistant", "user"]
        assert [m["content"] for m in sent] == [
            [{"type": "text", "text": "q1"}],
            [{"type": "text", "text": "a1"}],
            [{"type": "text", "text": "q2"}],
        ]
        thinking_blocks = [
            block for m in sent for block in m["content"] if block["type"] == "thinking"
        ]
        assert thinking_blocks == []

    async def test_generate_missing_content_returns_empty_text(self, monkeypatch):
        provider = AnthropicProvider({"name": "anthropic-test"})

        async def fake_request(body):
            return {"model": "claude-sonnet-4-20250514", "stop_reason": "end_turn"}

        monkeypatch.setattr(provider, "_request", fake_request)
        response = await provider.generate([LLMMessage(role="user", content="hi")])
        assert response.content == ""


def _make_router(tmp_path):
    config = tmp_path / "models.yaml"
    config.write_text("providers: {}\ndefaults:\n  provider: mock\n", encoding="utf-8")
    return ProviderRouter(config_path=str(config))


@pytest.mark.unit
class TestRouterTransportValidation:
    async def test_generate_rejects_mismatched_api_mode(self, tmp_path):
        router = _make_router(tmp_path)
        router.providers["ds"] = DeepSeekProvider({"name": "ds"})
        messages = [LLMMessage(role="user", content="hi")]
        with pytest.raises(ValueError, match="does not match provider"):
            await router.generate(messages, provider="ds", api_mode="anthropic_messages")

    async def test_generate_json_rejects_mismatched_api_mode(self, tmp_path):
        router = _make_router(tmp_path)
        router.providers["ds"] = DeepSeekProvider({"name": "ds"})
        messages = [LLMMessage(role="user", content="hi")]
        with pytest.raises(ValueError, match="does not match provider"):
            await router.generate_json(
                messages, provider="ds", api_mode="anthropic_messages"
            )

    async def test_generate_accepts_matching_api_mode(self, tmp_path, monkeypatch):
        router = _make_router(tmp_path)
        provider = DeepSeekProvider({"name": "ds"})

        async def fake_request(body):
            return DEEPSEEK_RAW

        monkeypatch.setattr(provider, "_request", fake_request)
        router.providers["ds"] = provider
        response = await router.generate(
            [LLMMessage(role="user", content="hi")],
            provider="ds",
            api_mode="chat_completions",
        )
        assert response.content == "pong"


@pytest.mark.unit
class TestRouterCachingHints:
    async def test_anthropic_path_applies_caching_hints(self, tmp_path, monkeypatch):
        router = _make_router(tmp_path)
        provider = AnthropicProvider({"name": "cl"})
        captured = {}

        async def fake_request(body):
            captured["body"] = body
            return ANTHROPIC_RAW

        monkeypatch.setattr(provider, "_request", fake_request)
        router.providers["cl"] = provider
        await router.generate([LLMMessage(role="user", content="hi")], provider="cl")
        first_block = captured["body"]["messages"][0]["content"][0]
        assert first_block["cache_control"] == {"type": "ephemeral"}

    async def test_default_path_skips_caching_hints(self, tmp_path, monkeypatch):
        router = _make_router(tmp_path)
        provider = DeepSeekProvider({"name": "ds"})
        captured = {}

        async def fake_request(body):
            captured["body"] = body
            return DEEPSEEK_RAW

        monkeypatch.setattr(provider, "_request", fake_request)
        router.providers["ds"] = provider
        await router.generate([LLMMessage(role="user", content="hi")], provider="ds")
        assert captured["body"]["messages"] == [{"role": "user", "content": "hi"}]
