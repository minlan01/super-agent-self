"""DeepSeek reasoning_content extraction and per-turn round-trip tests.

Covers B5: the chain-of-thought DeepSeek reasoning models return in
``reasoning_content`` must be (a) extracted into NormalizedResponse and
LLMResponse.thinking_content, (b) streamed on the final chunk's thinking,
and (c) echoed back on assistant turns in follow-up requests -- DeepSeek
only. The shared OpenAI-compatible transport keeps the field off by
default because other endpoints reject unknown message fields.
"""

import json

import httpx
import pytest

from packages.llm_gateway.base import LLMMessage
from packages.llm_gateway.deepseek_provider import DeepSeekProvider
from packages.llm_gateway.transports.openai_compatible import OpenAICompatibleTransport


REASONING_RAW = {
    "model": "deepseek-reasoner",
    "choices": [
        {
            "message": {
                "role": "assistant",
                "content": "answer",
                "reasoning_content": "step by step",
            },
            "finish_reason": "stop",
        }
    ],
    "usage": {"prompt_tokens": 5, "completion_tokens": 3},
}

EMPTY_WITH_REASONING_RAW = {
    "model": "deepseek-reasoner",
    "choices": [
        {
            "message": {
                "role": "assistant",
                "content": "",
                "reasoning_content": "step by step",
            },
            "finish_reason": "stop",
        }
    ],
    "usage": {"prompt_tokens": 5, "completion_tokens": 3},
}


@pytest.mark.unit
class TestNormalizeReasoningContent:
    def test_extracts_reasoning_content(self):
        transport = OpenAICompatibleTransport()
        normalized = transport.normalize_response(REASONING_RAW)
        assert normalized.reasoning_content == "step by step"

    def test_extracts_reasoning_alias(self):
        # Some OpenAI-compatible endpoints name the chain-of-thought "reasoning".
        transport = OpenAICompatibleTransport()
        raw = {
            "choices": [
                {
                    "message": {"role": "assistant", "content": "a", "reasoning": "r"},
                    "finish_reason": "stop",
                }
            ]
        }
        assert transport.normalize_response(raw).reasoning_content == "r"

    def test_without_reasoning_defaults_to_empty(self):
        transport = OpenAICompatibleTransport()
        raw = {
            "choices": [
                {"message": {"role": "assistant", "content": "a"}, "finish_reason": "stop"}
            ]
        }
        assert transport.normalize_response(raw).reasoning_content == ""


@pytest.mark.unit
class TestReasoningRoundTrip:
    @pytest.mark.asyncio
    async def test_generate_fills_thinking_content_and_echoes_reasoning(
        self, monkeypatch
    ):
        provider = DeepSeekProvider({"name": "deepseek"})
        captured = {}

        async def fake_request(body):
            captured["body"] = body
            return REASONING_RAW

        monkeypatch.setattr(provider, "_request", fake_request)
        messages = [
            LLMMessage(role="user", content="q"),
            LLMMessage(role="assistant", content="earlier", thinking="prior cot"),
        ]
        response = await provider.generate(messages)
        # Extraction side: thinking_content comes from reasoning_content.
        assert response.thinking_content == "step by step"
        # Round-trip side: assistant thinking is echoed as reasoning_content.
        assert captured["body"]["messages"][-1] == {
            "role": "assistant",
            "content": "earlier",
            "reasoning_content": "prior cot",
        }

    def test_emit_disabled_by_default_for_shared_transport(self):
        # Other openai_compatible endpoints must not see the extra field.
        transport = OpenAICompatibleTransport()
        converted = transport.convert_messages(
            [LLMMessage(role="assistant", content="a", thinking="cot")]
        )
        assert converted == [{"role": "assistant", "content": "a"}]

    def test_emit_enabled_without_thinking_stays_plain(self):
        transport = OpenAICompatibleTransport(emit_reasoning_content=True)
        converted = transport.convert_messages(
            [
                LLMMessage(role="user", content="hi"),
                LLMMessage(role="assistant", content="a"),
            ]
        )
        assert converted == [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "a"},
        ]

    def test_deepseek_provider_transport_emits(self):
        provider = DeepSeekProvider({"name": "deepseek"})
        assert provider._transport.emit_reasoning_content is True

    def test_resolve_transport_deepseek_emits(self):
        from packages.llm_gateway.provider_router import resolve_transport

        transport = resolve_transport(provider_type="deepseek")
        assert transport.emit_reasoning_content is True

    def test_resolve_transport_api_mode_deepseek_emits(self):
        # B5-W3: an explicit api_mode must not drop the DeepSeek emit flag.
        from packages.llm_gateway.provider_router import resolve_transport

        transport = resolve_transport(
            api_mode="chat_completions", provider_type="deepseek"
        )
        assert transport.emit_reasoning_content is True


@pytest.mark.unit
class TestStreamingReasoning:
    @pytest.mark.asyncio
    async def test_stream_accumulates_thinking_on_final_chunk(self):
        sse = (
            'data: {"model":"deepseek-reasoner",'
            '"choices":[{"delta":{"reasoning_content":"why"}}]}\n\n'
            'data: {"model":"deepseek-reasoner","choices":[{"delta":{"content":"ans"}}]}\n\n'
            "data: [DONE]\n\n"
        )
        captured = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["body"] = json.loads(request.content.decode("utf-8"))
            return httpx.Response(200, content=sse.encode("utf-8"))

        provider = DeepSeekProvider({"name": "deepseek"})
        provider._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        try:
            chunks = []
            async for chunk in provider.stream([LLMMessage(role="user", content="q")]):
                chunks.append(chunk)
        finally:
            await provider.close()

        # Reasoning must not leak into the content stream.
        content_deltas = [c.delta for c in chunks if not c.finished]
        assert content_deltas == ["ans"]
        assert chunks[-1].finished is True
        assert chunks[-1].thinking == "why"
        assert captured["body"]["messages"] == [{"role": "user", "content": "q"}]


@pytest.mark.unit
class TestReasoningSurvivesIntoNextRequest:
    """B5-W1 end-to-end: a network reply carrying reasoning_content must reach
    the follow-up request's assistant message through the production wiring
    (planner retry nudges), not hand-built test messages."""

    @pytest.mark.asyncio
    async def test_planner_retry_echoes_reasoning(self, monkeypatch):
        from packages.planner.planner_service import PlannerService

        provider = DeepSeekProvider({"name": "deepseek"})
        request_bodies = []

        async def fake_request(body):
            request_bodies.append(body)
            if len(request_bodies) == 1:
                return EMPTY_WITH_REASONING_RAW  # empty content, reasoning only
            return REASONING_RAW

        monkeypatch.setattr(provider, "_request", fake_request)

        class _Router:
            async def generate_json(self, messages, **kwargs):
                return await provider.generate(messages)

        class _Registry:
            def get_tools_summary(self, edition=None):
                return []

        service = PlannerService(
            provider_router=_Router(), tool_registry=_Registry(), max_retries=2
        )
        # "answer" is not a JSON plan, so plan() exhausts its retries and
        # raises -- by then every follow-up request body is captured.
        with pytest.raises(RuntimeError):
            await service.plan(goal="demo goal")

        assert len(request_bodies) >= 2
        first = request_bodies[0]
        assert not [m for m in first["messages"] if m["role"] == "assistant"]
        # The empty-content nudge carried round-1 reasoning into round 2.
        second_assistant = [
            m for m in request_bodies[1]["messages"] if m["role"] == "assistant"
        ]
        assert second_assistant, "assistant nudge missing from second request"
        assert second_assistant[-1].get("reasoning_content") == "step by step"
        # Later retries keep echoing it on every assistant turn.
        last_assistant = [
            m for m in request_bodies[-1]["messages"] if m["role"] == "assistant"
        ]
        assert last_assistant, "assistant nudge missing from last request"
        assert last_assistant[-1].get("reasoning_content") == "step by step"


@pytest.mark.unit
class TestRequestErrorPaths:
    @pytest.mark.asyncio
    async def test_connect_timeout_raises_runtime_error_with_timeout(self, monkeypatch):
        """ConnectTimeout must surface as RuntimeError carrying the configured
        timeout from the base class (regression: the branch read a nonexistent
        ``self.timeout`` and raised AttributeError instead)."""
        provider = DeepSeekProvider({"name": "deepseek"})  # default timeout: 120s

        class _TimeoutClient:
            async def post(self, *args, **kwargs):
                raise httpx.ConnectTimeout("simulated connect timeout")

        async def fake_get_client():
            return _TimeoutClient()

        monkeypatch.setattr(provider, "_get_client", fake_get_client)
        with pytest.raises(RuntimeError, match="connection timeout after 120s"):
            await provider._request({})
