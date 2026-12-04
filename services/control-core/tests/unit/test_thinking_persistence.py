"""DeepSeek thinking persistence — conversation_messages.thinking write/read path.

Covers the pieces between the LLM gateway and the database:

* ``ConversationRepository.add_message`` stores thinking (NULL for none/empty)
* ``_handle_info`` puts stored thinking back into the history dicts
* ``_llm_chat_reply`` sends and returns thinking only when the whole route is
  openai_compatible (DeepSeek) providers: the named provider, or every
  configured member of the default failover chain when none is named
* HTTP ``/chat``, WebSocket ``/ws/chat`` and SSE ``/chat/stream`` persist the
  assistant turn's thinking and never send it to the client
* ``ChatResponse.thinking`` is internal (excluded from every payload)

The wire formats themselves (``reasoning_content`` for DeepSeek, unsigned
thinking blocks dropped for Anthropic) are pinned in test_deepseek_reasoning.py
and test_provider_transports.py.
"""

import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from apps.api_server.routes.chat import (
    ChatRequest,
    ChatResponse,
    _fallback_chat_reply,
    _handle_info,
    _llm_chat_reply,
    _uses_deepseek,
    chat,
    chat_stream,
)
from apps.api_server.routes.ws import _handle_chat_message
from packages.db.models import Base
from packages.db.repositories.conversation_repo import ConversationRepository
from packages.llm_gateway.anthropic_provider import AnthropicProvider
from packages.llm_gateway.base import LLMResponse, LLMStreamChunk
from packages.llm_gateway.deepseek_provider import DeepSeekProvider
from packages.llm_gateway.gemini_provider import GeminiProvider
from packages.llm_gateway.mock_provider import MockProvider
from packages.llm_gateway.ollama_provider import OllamaProvider

_INFO = {"intent": "info", "confidence": 1.0, "extracted": "hi"}

_GET_ROUTER = "apps.api_server.dependencies.get_provider_router"
_CHAT_REPLY = "apps.api_server.routes.chat._llm_chat_reply"

# configs/models.yaml's default chain: every member is type openai_compatible,
# which ProviderRouter instantiates as a DeepSeekProvider.
_DEFAULT_CHAIN = ("llamacpp", "deepseek", "glm", "kimi")


@pytest.fixture
def chat_engine():
    """File-less SQLite shared by the test thread and run_async's workers."""
    eng = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(eng)
    yield eng
    eng.dispose()


@pytest.fixture
def isolated_chat(monkeypatch, chat_engine):
    """A chat stack that touches neither the network nor the real data dir.

    Every ``SessionLocal`` (request-owned and ``run_async``'s) is pointed at a
    throwaway in-memory database; the factory is returned so tests can seed
    and read back.  Layered memory and skills use ``ZCODE_DATA_DIR`` and the
    heartbeat service saves state on every chat message, so all three are
    stubbed.  Intent is always ``info`` and the LLM answers ``("Hello!", "cot")``.
    """
    factory = sessionmaker(bind=chat_engine, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr("packages.db.session.SessionLocal", factory)
    monkeypatch.delenv("ZCODE_DATA_DIR", raising=False)
    monkeypatch.setattr("apps.api_server.routes.chat._get_layered_memory", lambda: None)
    monkeypatch.setattr("apps.api_server.routes.chat._get_skill_loader", lambda: None)
    monkeypatch.setattr("packages.kernel.heartbeat.get_heartbeat_service", MagicMock())
    monkeypatch.setattr(
        "apps.api_server.routes.chat._classify_intent", AsyncMock(return_value=_INFO)
    )
    monkeypatch.setattr(_CHAT_REPLY, AsyncMock(return_value=("Hello!", "cot")))
    monkeypatch.setattr("apps.api_server.routes.ws.manager", MagicMock())
    monkeypatch.setattr("apps.api_server.routes.ws.chat_manager", MagicMock())
    return factory


class _RecordingRouter:
    """ProviderRouter double: real provider objects, generate()/stream() recorded."""

    def __init__(self, providers, response=None, chunks=(), chain=None):
        self.providers = providers
        # The chain is every provider unless the test names its own members
        # (which may include names that have no provider).
        self.failover_chains = {"default": list(providers) if chain is None else list(chain)}
        self.default_provider = next(iter(providers), "mock")
        self.response = response
        self.chunks = chunks
        self.calls = []

    async def generate(self, messages, provider=None, chain=None, **kwargs):
        self.calls.append({"provider": provider, "chain": chain, "messages": messages})
        return self.response

    async def stream(self, messages, provider=None, **kwargs):
        self.calls.append({"provider": provider, "chain": None, "messages": messages})
        for chunk in self.chunks:
            yield chunk


def _deepseek_router(response=None, chunks=(), name="deepseek"):
    return _RecordingRouter({name: DeepSeekProvider({"name": name})}, response, chunks)


def _anthropic_router(response=None, chunks=()):
    provider = AnthropicProvider({"name": "anthropic"})
    return _RecordingRouter({"anthropic": provider}, response, chunks)


def _default_chain_router(response=None):
    """Shaped like the real router's default chain (requests naming no provider)."""
    providers = {name: DeepSeekProvider({"name": name}) for name in _DEFAULT_CHAIN}
    return _RecordingRouter(providers, response)


def _stored_turns(factory, conversation_id):
    """Read a conversation back through a fresh session: (role, content, thinking)."""
    with factory() as reader:
        messages = ConversationRepository.get_messages(reader, conversation_id)
        return [(m.role, m.content, m.thinking) for m in messages]


def _only_conversation_id(factory):
    with factory() as reader:
        return reader.execute(text("SELECT id FROM conversations")).scalar_one()


def _seed_turns(factory):
    """One conversation with thinking on a1 only (a3 was stored as empty text)."""
    with factory() as db:
        conv = ConversationRepository.create_conversation(db, user_id="u1")
        ConversationRepository.add_message(db, conv.id, "user", "q1")
        ConversationRepository.add_message(db, conv.id, "assistant", "a1", thinking="cot")
        ConversationRepository.add_message(db, conv.id, "user", "q2")
        ConversationRepository.add_message(db, conv.id, "assistant", "a2")
        ConversationRepository.add_message(db, conv.id, "assistant", "a3", thinking="")
        db.commit()
        return conv.id


def _ws_reply(ws):
    """The single assistant message a /ws/chat handler pushed to the socket."""
    sent = [json.loads(call.args[0]) for call in ws.send_text.call_args_list]
    return next(m for m in sent if m["type"] == "message")


# ── Repository ──────────────────────────────────────────────────────────────


@pytest.mark.unit
class TestAddMessageThinking:
    def test_thinking_round_trips_through_an_independent_session(self, isolated_chat):
        with isolated_chat() as db:
            conv = ConversationRepository.create_conversation(db, user_id="u1")
            ConversationRepository.add_message(
                db, conv.id, "assistant", "answer", thinking="step by step"
            )
            db.commit()

        assert _stored_turns(isolated_chat, conv.id) == [
            ("assistant", "answer", "step by step")
        ]

    @pytest.mark.parametrize(
        "kwargs",
        [{}, {"thinking": None}, {"thinking": ""}],
        ids=["omitted", "none", "empty"],
    )
    def test_no_thinking_is_stored_as_null(self, isolated_chat, kwargs):
        with isolated_chat() as db:
            conv = ConversationRepository.create_conversation(db, user_id="u1")
            ConversationRepository.add_message(db, conv.id, "assistant", "a", **kwargs)
            db.commit()
            raw = db.execute(text("SELECT thinking FROM conversation_messages")).scalar_one()

        assert raw is None


# ── _handle_info: DB rows -> history dicts -> LLM ───────────────────────────


@pytest.mark.unit
class TestHandleInfoHistory:
    async def test_history_carries_only_non_empty_thinking(self, isolated_chat, monkeypatch):
        conversation_id = _seed_turns(isolated_chat)
        seen = {}

        async def fake_reply(message, history, memory_context="", provider_override=None):
            seen["history"] = history
            return "reply", None

        monkeypatch.setattr(_CHAT_REPLY, fake_reply)
        response = await _handle_info(
            ChatRequest(message="q3", user_id="u1", conversation_id=conversation_id),
            None,
        )

        assert seen["history"] == [
            {"role": "user", "content": "q1"},
            {"role": "assistant", "content": "a1", "thinking": "cot"},
            {"role": "user", "content": "q2"},
            {"role": "assistant", "content": "a2"},
            {"role": "assistant", "content": "a3"},
        ]
        assert response.reply == "reply"
        assert response.thinking is None

    async def test_stored_thinking_reaches_the_deepseek_request(self, isolated_chat, monkeypatch):
        """DB row -> history dict -> LLMMessage, through the real _llm_chat_reply."""
        conversation_id = _seed_turns(isolated_chat)
        router = _deepseek_router(
            response=LLMResponse(content="  reply  ", thinking_content="new cot")
        )
        # The fixture stubs the LLM reply; this test wants the real function.
        monkeypatch.setattr(_CHAT_REPLY, _llm_chat_reply)
        monkeypatch.setattr(_GET_ROUTER, lambda: router)

        response = await _handle_info(
            ChatRequest(
                message="q3", user_id="u1",
                conversation_id=conversation_id, provider="deepseek",
            ),
            None,
        )

        sent = router.calls[0]["messages"]
        assert sent[0].role == "system"
        assert [(m.role, m.content, m.thinking) for m in sent[1:]] == [
            ("user", "q1", None),
            ("assistant", "a1", "cot"),
            ("user", "q2", None),
            ("assistant", "a2", None),
            ("assistant", "a3", None),
            ("user", "q3", None),
        ]
        assert router.calls[0]["provider"] == "deepseek"
        assert (response.reply, response.thinking) == ("reply", "new cot")

    async def test_llm_failure_falls_back_without_thinking(self, isolated_chat, monkeypatch):
        monkeypatch.setattr(_CHAT_REPLY, AsyncMock(side_effect=RuntimeError("providers down")))
        response = await _handle_info(ChatRequest(message="hi", user_id="u1"), None)

        assert response.reply == _fallback_chat_reply("hi")
        assert response.thinking is None


# ── _llm_chat_reply: DeepSeek-only gate ─────────────────────────────────────


@pytest.mark.unit
class TestLlmChatReply:
    HISTORY = [
        {"role": "user", "content": "q1"},
        {"role": "assistant", "content": "a1", "thinking": "prior cot"},
    ]

    async def _reply(self, monkeypatch, router, provider_override="deepseek"):
        monkeypatch.setattr(_GET_ROUTER, lambda: router)
        return await _llm_chat_reply("q2", self.HISTORY, provider_override=provider_override)

    @staticmethod
    def _sent_thinking(router):
        return [m.thinking for m in router.calls[0]["messages"] if m.role == "assistant"]

    @pytest.mark.asyncio
    async def test_deepseek_provider_sends_and_returns_thinking(self, monkeypatch):
        router = _deepseek_router(
            response=LLMResponse(content="  answer  ", thinking_content="step by step")
        )

        reply, thinking = await self._reply(monkeypatch, router)

        assert (reply, thinking) == ("answer", "step by step")
        assert self._sent_thinking(router) == ["prior cot"]
        assert router.calls[0]["provider"] == "deepseek"

    @pytest.mark.asyncio
    async def test_openai_compatible_provider_counts_as_deepseek(self, monkeypatch):
        # Same class-name derivation as provider_router.generate(): every
        # openai_compatible provider is a DeepSeekProvider, matching B5.
        router = _deepseek_router(
            response=LLMResponse(content="answer", thinking_content="glm cot"), name="glm"
        )

        _, thinking = await self._reply(monkeypatch, router, provider_override="glm")

        assert thinking == "glm cot"
        assert self._sent_thinking(router) == ["prior cot"]

    @pytest.mark.asyncio
    async def test_other_provider_neither_sends_nor_returns_thinking(self, monkeypatch):
        router = _anthropic_router(
            response=LLMResponse(content="answer", thinking_content="claude cot")
        )

        reply, thinking = await self._reply(monkeypatch, router, provider_override="anthropic")

        assert (reply, thinking) == ("answer", None)
        assert self._sent_thinking(router) == [None]
        assert router.calls[0]["provider"] == "anthropic"

    @pytest.mark.asyncio
    async def test_default_chain_sends_and_returns_thinking(self, monkeypatch):
        # No provider named: the request goes down the failover chain. Every
        # configured member is openai_compatible, so whichever answers accepts
        # reasoning_content and its thinking is worth keeping.
        router = _default_chain_router(
            response=LLMResponse(content="answer", thinking_content="cot")
        )

        reply, thinking = await self._reply(monkeypatch, router, provider_override=None)

        assert (reply, thinking) == ("answer", "cot")
        assert self._sent_thinking(router) == ["prior cot"]
        assert router.calls[0]["chain"] == "default"

    @pytest.mark.asyncio
    async def test_chain_with_an_anthropic_member_neither_sends_nor_returns_thinking(
        self, monkeypatch
    ):
        router = _RecordingRouter(
            {
                "llamacpp": DeepSeekProvider({"name": "llamacpp"}),
                "anthropic": AnthropicProvider({"name": "anthropic"}),
            },
            response=LLMResponse(content="answer", thinking_content="cot"),
        )

        reply, thinking = await self._reply(monkeypatch, router, provider_override=None)

        assert (reply, thinking) == ("answer", None)
        assert self._sent_thinking(router) == [None]
        assert router.calls[0]["chain"] == "default"

    @pytest.mark.asyncio
    async def test_chain_member_without_a_provider_is_ignored(self, monkeypatch):
        # "llamacpp" is in the chain but has no provider: failover skips it,
        # so the gate skips it too.
        router = _RecordingRouter(
            {
                "deepseek": DeepSeekProvider({"name": "deepseek"}),
                "glm": DeepSeekProvider({"name": "glm"}),
            },
            response=LLMResponse(content="answer", thinking_content="cot"),
            chain=["llamacpp", "deepseek", "glm"],
        )

        _, thinking = await self._reply(monkeypatch, router, provider_override=None)

        assert thinking == "cot"
        assert self._sent_thinking(router) == ["prior cot"]

    @pytest.mark.asyncio
    async def test_empty_reasoning_content_becomes_none(self, monkeypatch):
        router = _deepseek_router(response=LLMResponse(content="answer", thinking_content=""))

        _, thinking = await self._reply(monkeypatch, router)

        assert thinking is None

    def test_only_a_configured_deepseek_provider_is_deepseek(self):
        deepseek = _deepseek_router()
        anthropic = _anthropic_router()

        assert _uses_deepseek(deepseek, "deepseek") is True
        # A configured non-DeepSeek provider, and an unconfigured name.
        assert _uses_deepseek(anthropic, "anthropic") is False
        assert _uses_deepseek(deepseek, "no-such-provider") is False
        # No provider named: the whole default chain is judged instead.
        assert _uses_deepseek(deepseek, None) is True
        assert _uses_deepseek(anthropic, None) is False

    def test_named_provider_decides_regardless_of_the_chain(self):
        router = _RecordingRouter(
            {
                "glm": DeepSeekProvider({"name": "glm"}),
                "anthropic": AnthropicProvider({"name": "anthropic"}),
            }
        )

        # Chain members glm (openai_compatible) and anthropic; only the
        # provider actually asked for counts.
        assert _uses_deepseek(router, "glm") is True
        assert _uses_deepseek(router, "anthropic") is False

    @pytest.mark.parametrize(
        "other",
        [AnthropicProvider, OllamaProvider, GeminiProvider, MockProvider],
        ids=lambda cls: cls.__name__,
    )
    def test_any_chain_member_of_another_class_turns_thinking_off(self, other):
        router = _RecordingRouter(
            {
                "llamacpp": DeepSeekProvider({"name": "llamacpp"}),
                "other": other({"name": "other"}),
                "deepseek": DeepSeekProvider({"name": "deepseek"}),
            },
            chain=["llamacpp", "other", "deepseek"],
        )

        assert _uses_deepseek(router, None) is False

    @pytest.mark.parametrize(
        "chains",
        [{"default": []}, {}, {"default": ["llamacpp", "glm"]}],
        ids=["empty", "missing", "only-names-without-a-provider"],
    )
    def test_empty_missing_or_unconfigured_chain_never_counts(self, chains):
        router = _RecordingRouter({"deepseek": DeepSeekProvider({"name": "deepseek"})})
        router.failover_chains = chains

        assert _uses_deepseek(router, None) is False


# ── ChatResponse: thinking stays internal ───────────────────────────────────

_PUBLIC_PAYLOAD = {
    "reply": "r",
    "task_id": None,
    "action": "none",
    "conversation_id": None,
}


@pytest.mark.unit
class TestChatResponseHidesThinking:
    def test_thinking_survives_on_the_instance_but_not_in_serialization(self):
        response = ChatResponse(reply="r", thinking="cot")

        assert response.thinking == "cot"
        assert response.model_dump() == _PUBLIC_PAYLOAD
        assert "thinking" not in response.model_dump_json()

    def test_fastapi_response_model_emits_the_unchanged_payload(self):
        app = FastAPI()

        @app.post("/chat", response_model=ChatResponse)
        async def _chat():
            return ChatResponse(reply="r", thinking="cot")

        with TestClient(app) as client:
            payload = client.post("/chat").json()

        assert payload == _PUBLIC_PAYLOAD


# ── Write points: HTTP /chat and WebSocket /ws/chat ─────────────────────────


@pytest.mark.unit
class TestRoutesPersistThinking:
    @pytest.mark.asyncio
    async def test_http_chat_persists_assistant_thinking(self, isolated_chat):
        with isolated_chat() as db:
            response = await chat(ChatRequest(message="hi", user_id="default"), db, MagicMock())

        assert response.reply == "Hello!"
        assert response.thinking == "cot"
        assert _stored_turns(isolated_chat, response.conversation_id) == [
            ("user", "hi", None),
            ("assistant", "Hello!", "cot"),
        ]

    @pytest.mark.asyncio
    async def test_http_chat_without_provider_stores_default_chain_thinking(
        self, isolated_chat, monkeypatch
    ):
        """What real clients send: no provider, so the default chain answers."""
        router = _default_chain_router(
            response=LLMResponse(content="  Hello!  ", thinking_content="cot")
        )
        # The fixture stubs the LLM reply; this test wants the real function.
        monkeypatch.setattr(_CHAT_REPLY, _llm_chat_reply)
        monkeypatch.setattr(_GET_ROUTER, lambda: router)

        with isolated_chat() as db:
            response = await chat(ChatRequest(message="hi", user_id="default"), db, MagicMock())

        assert router.calls[0]["chain"] == "default"
        assert _stored_turns(isolated_chat, response.conversation_id) == [
            ("user", "hi", None),
            ("assistant", "Hello!", "cot"),
        ]

    @pytest.mark.asyncio
    async def test_ws_chat_persists_assistant_thinking(self, isolated_chat):
        ws = AsyncMock()

        await _handle_chat_message(
            websocket=ws, user_id="default", message="hi", conversation_id=None
        )

        message = _ws_reply(ws)
        # Same envelope as before the column: no thinking key for the client.
        assert message == {
            "type": "message",
            "role": "assistant",
            "content": "Hello!",
            "conversation_id": message["conversation_id"],
        }
        assert _stored_turns(isolated_chat, message["conversation_id"]) == [
            ("user", "hi", None),
            ("assistant", "Hello!", "cot"),
        ]

    @pytest.mark.asyncio
    async def test_reply_without_thinking_stores_null(self, isolated_chat, monkeypatch):
        monkeypatch.setattr(_CHAT_REPLY, AsyncMock(return_value=("Hello!", None)))
        ws = AsyncMock()

        await _handle_chat_message(
            websocket=ws, user_id="default", message="hi", conversation_id=None
        )

        message = _ws_reply(ws)
        assert _stored_turns(isolated_chat, message["conversation_id"]) == [
            ("user", "hi", None),
            ("assistant", "Hello!", None),
        ]


# ── Write point: SSE /chat/stream ───────────────────────────────────────────


@pytest.mark.unit
class TestStreamChatThinking:
    @staticmethod
    async def _stream(monkeypatch, router, **request_fields):
        """Drive the SSE generator to the end and return its raw events."""
        monkeypatch.setattr(_GET_ROUTER, lambda: router)
        body = ChatRequest(message="hi", user_id="default", **request_fields)
        response = await chat_stream(body, None, None)
        return [event async for event in response.body_iterator]

    @pytest.mark.asyncio
    async def test_stream_persists_final_chunk_thinking_for_deepseek(
        self, isolated_chat, monkeypatch
    ):
        router = _deepseek_router(
            chunks=[
                LLMStreamChunk(delta="Hel", provider="deepseek"),
                LLMStreamChunk(delta="lo", provider="deepseek"),
                LLMStreamChunk(delta="", provider="deepseek", finished=True, thinking="cot"),
            ]
        )

        events = await self._stream(monkeypatch, router)

        assert any('"llm.complete"' in event for event in events)
        assert events[-1] == "data: [DONE]\n\n"
        # Thinking rides the final chunk but is never streamed to the client.
        assert not any("cot" in event for event in events)
        assert _stored_turns(isolated_chat, _only_conversation_id(isolated_chat)) == [
            ("user", "hi", None),
            ("assistant", "Hello", "cot"),
        ]

    @pytest.mark.asyncio
    async def test_stream_ignores_thinking_from_other_providers(self, isolated_chat, monkeypatch):
        final = LLMStreamChunk(delta="Hello", provider="anthropic", finished=True, thinking="x")
        router = _anthropic_router(chunks=[final])

        # The request names the non-DeepSeek provider, so the gate -- not a
        # missing "deepseek" entry -- is what keeps its thinking out.
        await self._stream(monkeypatch, router, provider="anthropic")

        assert _stored_turns(isolated_chat, _only_conversation_id(isolated_chat)) == [
            ("user", "hi", None),
            ("assistant", "Hello", None),
        ]

    @pytest.mark.asyncio
    async def test_stream_fallback_to_generate_persists_thinking_for_deepseek(
        self, isolated_chat, monkeypatch
    ):
        """The stream yields no token, so the non-streaming fallback answers."""
        # No chunks: stream() completes empty, generate() is what gets persisted.
        router = _deepseek_router(
            response=LLMResponse(content="  Hello!  ", thinking_content="cot")
        )

        events = await self._stream(monkeypatch, router)

        assert len(router.calls) == 2  # stream(), then the generate() fallback
        assert any('"llm.complete"' in event for event in events)
        assert events[-1] == "data: [DONE]\n\n"
        assert not any("cot" in event for event in events)
        assert _stored_turns(isolated_chat, _only_conversation_id(isolated_chat)) == [
            ("user", "hi", None),
            ("assistant", "Hello!", "cot"),
        ]
