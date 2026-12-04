"""Conversational Chat endpoint — personal assistant interaction with LLM intent routing."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from apps.api_server.dependencies import get_current_user, get_db, require_permission
from packages.db.models import User
from packages.db.session import run_async

logger = logging.getLogger(__name__)
router = APIRouter()


class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=5000)
    user_id: str = Field("default", min_length=1, max_length=100, pattern=r"^[a-zA-Z0-9_\-]+$")
    edition: str = "personal"
    conversation_id: str | None = None  # for multi-turn conversation
    provider: str | None = None  # LLM provider override (e.g., "deepseek", "glm")
    ui_context: dict | None = None  # E1: what the user is currently viewing


def _ui_context_line(body: ChatRequest) -> str:
    """E1 (BaiLongma ACI pattern): let the model know what the user sees."""
    ui = getattr(body, "ui_context", None)
    if not isinstance(ui, dict) or not ui:
        return ""
    parts = [f"mode={ui.get('mode') or '?'}", f"view={ui.get('view') or '?'}"]
    if ui.get("model"):
        parts.append(f"model={ui['model']}")
    if ui.get("conversation"):
        parts.append(f"conversation={str(ui['conversation'])[:40]}")
    return (
        f"\n[UI context] The user is currently in: {', '.join(parts)}. "
        "Statements like 'this/that one' may refer to what is on screen."
    )


class ChatResponse(BaseModel):
    reply: str
    task_id: str | None = None
    action: str = "none"  # none | task_created | reminder_created | preference_saved
    conversation_id: str | None = None
    # Internal: DeepSeek chain-of-thought, persisted with the assistant turn.
    # exclude=True keeps it out of every API payload (never shown to clients).
    thinking: str | None = Field(default=None, exclude=True)


# ── LLM Intent Classification ─────────────────────────────────────────────

INTENT_SYSTEM_PROMPT = """你是一个意图分类器。分析用户消息，判断其意图，返回 JSON。

可能的意图:
- "task": 用户想创建并执行一个任务（浏览网页、写文档、搜索、下载、提取信息等）
- "reminder": 用户想设置提醒（提醒我、记住要、别忘了等）
- "preference": 用户在表达个人偏好（我喜欢、我偏好、以后总是用、永远不要等）
- "info": 一般性问题、闲聊、或无法归类的消息

返回格式（只返回 JSON，不要其他内容）:
{"intent": "task" | "reminder" | "preference" | "info", "confidence": 0.0-1.0, "extracted": "提取的关键信息（任务目标/提醒内容/偏好内容）"}

注意: 如果用户用自然语言描述要做某事（如"帮我查一下天气预报"），这是 "task"，不是 "info"。
"""


def _looks_like_question(message: str) -> bool:
    """Detect recall-style questions — they must not be saved as preferences."""
    m = message.strip()
    if m.endswith("?") or m.endswith("？"):
        return True
    return bool(re.search(
        r"^(什么|为什么|怎么|怎样|如何|哪个|哪些|谁|多少|是不是|有没有|是不是|"
        r"do |does |did |is |are |was |were |what |why |how |which |who |where |"
        r"can |could |should |would )",
        m.lower(),
    ))


async def _classify_intent(message: str) -> dict[str, Any]:
    """Use LLM to classify user intent. Falls back to keyword matching on failure."""
    try:
        from apps.api_server.dependencies import get_provider_router
        from packages.llm_gateway.base import LLMMessage

        provider_router = get_provider_router()
        messages = [
            LLMMessage(role="system", content=INTENT_SYSTEM_PROMPT),
            LLMMessage(role="user", content=message),
        ]
        response = await provider_router.generate_json(messages, chain="default")

        # Parse the JSON response
        content = response.content.strip()
        if content.startswith("```"):
            lines = content.split("\n")
            lines = [line for line in lines if not line.startswith("```")]
            content = "\n".join(lines)

        raw = json.loads(content)
        if "intent" not in raw:
            raise ValueError("LLM response missing 'intent' key")
        intent = raw["intent"]
        if intent not in ("task", "reminder", "preference", "info"):
            intent = "info"
        result = {
            "intent": intent,
            "confidence": raw.get("confidence", 0.5),
            "extracted": raw.get("extracted", message),
        }
    except Exception as exc:
        logger.warning("LLM intent classification failed: %s, falling back to keywords", exc)
        result = _keyword_fallback(message)

    # A question is a recall query, never a preference to memorize —
    # otherwise "我喜欢什么语言?" pollutes USER.md as a fake preference.
    if result["intent"] == "preference" and _looks_like_question(message):
        result = {"intent": "info", "confidence": 0.7, "extracted": message}
    return result


def _keyword_fallback(message: str) -> dict[str, Any]:
    """Simple keyword-based fallback when LLM is unavailable."""
    msg = message.lower().strip()

    if any(kw in msg for kw in ("remind", "remember to", "don't forget", "提醒", "别忘了")):
        return {"intent": "reminder", "confidence": 0.6, "extracted": message}
    if any(kw in msg for kw in ("i prefer", "always use", "never", "i like", "我喜欢", "偏好")):
        return {"intent": "preference", "confidence": 0.6, "extracted": message}
    task_kw = ("open", "browse", "scrape", "extract", "write", "save", "download", "search", "find", "create", "打开", "搜索", "写", "帮我", "查一下")
    if any(msg.startswith(kw) for kw in task_kw) or any(f" {kw} " in f" {msg} " for kw in ("帮我", "查一下")):
        return {"intent": "task", "confidence": 0.6, "extracted": message}

    return {"intent": "info", "confidence": 0.6, "extracted": message}


# ── Route Handler ──────────────────────────────────────────────────────────


@router.post("/stream", dependencies=[Depends(require_permission("chat", "write"))])
async def chat_stream(body: ChatRequest, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """Streaming chat endpoint — SSE with real-time tokens and tool events.

    Event types sent:
      llm.token        — streaming LLM token
      llm.complete     — full reply ready
      task.created     — task was created (work mode)
      approval.needed  — task needs approval
    """
    try:
        from packages.kernel.heartbeat import get_heartbeat_service

        get_heartbeat_service().note_user_activity()
    except Exception:
        logger.debug("heartbeat activity hook failed", exc_info=True)

    import asyncio
    import json

    from fastapi.responses import StreamingResponse
    from packages.kernel.event_bus import Event, EventType, get_event_bus

    bus = get_event_bus()
    session_id = body.conversation_id or f"chat-{body.user_id}"
    queue = bus.subscribe(session_id)

    async def generate():
        try:
            # Classify intent in background
            classification = await _classify_intent(body.message)
            intent = classification["intent"]
            extracted = classification.get("extracted", body.message)

            # Send intent event
            yield f"data: {json.dumps({'type': 'llm.intent', 'data': {'intent': intent}}, ensure_ascii=False)}\n\n"

            if intent == "info":
                # Stream LLM tokens for info queries
                from packages.llm_gateway.base import LLMMessage
                from apps.api_server.dependencies import get_provider_router

                mem = _get_layered_memory()
                memory_context = mem.build_context_injection() if mem else ""

                provider_router = get_provider_router()
                messages = [LLMMessage(role="system", content=CHAT_SYSTEM_PROMPT)]
                if memory_context:
                    messages.append(LLMMessage(role="system", content=f"--- Memory ---\n{memory_context}"))
                messages.append(LLMMessage(
                    role="user",
                    content=body.message + _ui_context_line(body),
                ))

                # Get provider and stream real tokens
                provider_name = body.provider or "deepseek"
                full_reply = ""
                # DeepSeek reasoning rides the final chunk; only DeepSeek
                # thinking is persisted (same provider check as _llm_chat_reply).
                thinking: str | None = None
                is_deepseek = _uses_deepseek(provider_router, provider_name)
                try:
                    async for chunk in provider_router.stream(messages, provider=provider_name):
                        if chunk.delta:
                            full_reply += chunk.delta
                            yield f"data: {json.dumps({'type': 'llm.token', 'data': {'token': chunk.delta}}, ensure_ascii=False)}\n\n"
                        if chunk.finished and is_deepseek and chunk.thinking:
                            thinking = chunk.thinking
                except Exception as stream_err:
                    logger.warning("Streaming failed, falling back to non-streaming: %s", stream_err)
                    from packages.kernel.event_bus import emit_stream_error
                    emit_stream_error(bus, session_id, str(stream_err), fallback=True)
                usage: dict | None = None
                if not full_reply:
                    # Fallback: non-streaming generate
                    response = await provider_router.generate(messages, provider=provider_name)
                    full_reply = response.content.strip()
                    usage = getattr(response, "usage", None) or None
                    # Same gate as the stream loop above: this reply is the one
                    # persisted, so its thinking replaces whatever the stream had.
                    if is_deepseek:
                        thinking = response.thinking_content or None
                    yield f"data: {json.dumps({'type': 'llm.token', 'data': {'token': full_reply}}, ensure_ascii=False)}\n\n"
                reply = full_reply.strip()

                # Token usage visibility (Codex TokenCount parity): real
                # numbers on the fallback path, estimates when streaming
                # (providers do not report usage inside SSE chunks).
                try:
                    from packages.kernel.event_bus import emit_token_count

                    if usage is None:
                        usage = {
                            "prompt_tokens_est": sum(len(m.content) for m in messages) // 3,
                            "completion_tokens_est": len(reply) // 3,
                        }
                    emit_token_count(bus, session_id, usage, provider=provider_name)
                except Exception:
                    pass

                # Record to memory
                if mem:
                    try:
                        mem.record_interaction(body.message, reply)
                    except Exception:
                        pass

                yield f"data: {json.dumps({'type': 'llm.complete', 'data': {'reply': reply[:500]}}, ensure_ascii=False)}\n\n"

                # Save conversation
                try:
                    from packages.db.repositories.conversation_repo import ConversationRepository
                    conv = await run_async(
                        ConversationRepository.create_conversation,
                        user_id=body.user_id, edition=body.edition,
                    )
                    await run_async(ConversationRepository.add_message, conv.id, "user", body.message)
                    await run_async(
                        ConversationRepository.add_message,
                        conv.id, "assistant", reply, thinking=thinking,
                    )
                except Exception:
                    pass

            elif intent == "task":
                # Work mode: create task
                task_resp = await _handle_task(db, body, body.message)
                try:
                    db.commit()
                except Exception:
                    db.rollback()
                yield f"data: {json.dumps({'type': 'task.created', 'data': {'task_id': task_resp.task_id, 'reply': task_resp.reply}}, ensure_ascii=False)}\n\n"
                # Execution is triggered by the frontend (POST /tasks/{id}/execute)

            elif intent == "preference":
                try:
                    pref_resp = await _handle_preference(body, extracted or body.message, db)
                    try:
                        db.commit()
                    except Exception:
                        db.rollback()
                    reply_text = pref_resp.reply
                except Exception:
                    logger.exception("Stream preference handler failed")
                    reply_text = "抱歉，保存偏好时出错了。"
                yield f"data: {json.dumps({'type': 'chat.reply', 'data': {'reply': reply_text}}, ensure_ascii=False)}\n\n"

            elif intent == "reminder":
                try:
                    rem_resp = await run_async(_handle_reminder, body, extracted)
                    reply_text = getattr(rem_resp, "reply", "提醒已创建。")
                except Exception:
                    logger.exception("Stream reminder handler failed")
                    reply_text = "抱歉，创建提醒时出错了。"
                yield f"data: {json.dumps({'type': 'chat.reply', 'data': {'reply': reply_text}}, ensure_ascii=False)}\n\n"

            else:
                yield f"data: {json.dumps({'type': 'chat.reply', 'data': {'reply': '收到'}}, ensure_ascii=False)}\n\n"

            yield f"data: [DONE]\n\n"

        except Exception as e:
            logger.exception("Streaming chat error")
            yield f"data: {json.dumps({'type': 'error', 'data': {'message': str(e)}}, ensure_ascii=False)}\n\n"
        finally:
            bus.unsubscribe(queue)

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("", response_model=ChatResponse, dependencies=[Depends(require_permission("chat", "write"))])
async def chat(body: ChatRequest, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """Conversational endpoint — LLM-powered intent detection and action routing."""
    try:
        from packages.kernel.heartbeat import get_heartbeat_service

        get_heartbeat_service().note_user_activity()
    except Exception:
        logger.debug("heartbeat activity hook failed", exc_info=True)

    from packages.db.models import UserRole
    from packages.db.repositories.conversation_repo import ConversationRepository

    # Enforce that user_id matches authenticated user (admins can override)
    if current_user and body.user_id != "default":
        is_admin = current_user.role == UserRole.ADMIN
        if not is_admin and body.user_id != current_user.id:
            body.user_id = current_user.id

    # Get or create conversation
    conv_id = body.conversation_id
    if conv_id:
        conv = await run_async(ConversationRepository.get_conversation, conv_id)
    else:
        conv = None

    if conv is None:
        conv = await run_async(
            ConversationRepository.create_conversation,
            user_id=body.user_id, edition=body.edition,
        )

    # Save user message
    await run_async(
        ConversationRepository.add_message,
        conv.id, "user", body.message,
    )

    # Commit the conversation writes before intent handlers run: handlers
    # may write via independent sessions (memory worker), and holding this
    # open transaction across them causes SQLite write-write lock timeouts.
    try:
        db.commit()
    except Exception:
        db.rollback()

    classification = await _classify_intent(body.message)
    intent = classification["intent"]
    extracted = classification.get("extracted", body.message)

    logger.info(
        "Chat intent: %s (confidence=%.2f) for: %s",
        intent, classification.get("confidence", 0), body.message[:50],
    )

    # Emit kernel event: intent classified
    try:
        from packages.kernel.event_bus import Event, EventType, get_event_bus

        bus = get_event_bus()
        bus.emit(Event(
            EventType.LLM_INTENT,
            session_id=body.conversation_id or "default",
            data={"intent": intent, "confidence": classification.get("confidence", 0)},
        ))
    except ImportError:
        pass  # Kernel not available in older builds

    if intent == "reminder":
        try:
            response = await run_async(_handle_reminder, body, extracted)
        except Exception as exc:
            logger.exception("Chat reminder handler failed: %s", exc)
            raise HTTPException(status_code=500, detail="Failed to create reminder")
    elif intent == "preference":
        try:
            response = await _handle_preference(body, extracted, db)
        except Exception as exc:
            logger.exception("Chat preference handler failed: %s", exc)
            raise HTTPException(status_code=500, detail="Failed to save preference")
    elif intent == "task":
        try:
            response = await run_async(_handle_task, body, extracted)
        except Exception as exc:
            logger.exception("Chat task handler failed: %s", exc)
            raise HTTPException(status_code=500, detail="Failed to create task")
    else:
        response = await _handle_info(body, db)

    # Handlers write via the request session (e.g. memory INSERT) without
    # committing; commit before the independent-session assistant-message
    # write below, otherwise that write blocks on this session's lock
    # until the SQLite busy timeout expires.
    try:
        db.commit()
    except Exception:
        db.rollback()

    # Save assistant message
    await run_async(
        ConversationRepository.add_message,
        conv.id, "assistant", response.reply,
        thinking=response.thinking,
    )

    response.conversation_id = conv.id

    # Emit kernel event: turn completed with full reply
    try:
        from packages.kernel.event_bus import Event, EventType, get_event_bus

        get_event_bus().emit(Event(
            EventType.TURN_COMPLETED,
            session_id=conv.id,
            data={
                "reply": response.reply[:2000],
                "action": response.action,
                "task_id": response.task_id,
            },
        ))
    except ImportError:
        pass

    return response


def _handle_reminder(db: Session, body: ChatRequest, extracted: str) -> ChatResponse:
    """Create a reminder."""
    from packages.personal_context.reminder_service import ReminderService

    svc = ReminderService()
    reminder = svc.create_reminder(
        db, title=extracted[:200], description=body.message,
        user_id=body.user_id, edition=body.edition,
    )
    return ChatResponse(
        reply=f"Got it! I've saved a reminder: {extracted[:80]}",
        task_id=reminder.id,
        action="reminder_created",
    )


async def _handle_preference(body: ChatRequest, extracted: str, db: Session) -> ChatResponse:
    """Save a user preference — writes to BOTH database and LayeredMemory USER.md."""
    # 1. Write to database (old system — for audit/history)
    from packages.memory.memory_service import MemoryService
    from packages.memory.summarizer import MemorySummarizer
    from packages.personal_context.personal_context_service import PersonalContextService

    try:
        mem_svc = MemoryService(summarizer=MemorySummarizer())
        ctx_svc = PersonalContextService(mem_svc)
        await ctx_svc.save_preference(
            db, key=extracted[:50], value=body.message, user_id=body.user_id,
        )
    except Exception as e:
        logger.warning("Database preference save failed (non-critical): %s", e)

    # 2. Write to LayeredMemory USER.md (new system — for context injection)
    mem = _get_layered_memory()
    if mem:
        try:
            mem.append("user", f"- 偏好: {extracted[:100]}")
            logger.info("Preference saved to USER.md: %s", extracted[:50])
        except Exception as e:
            logger.warning("USER.md preference save failed (non-critical): %s", e)

    return ChatResponse(
        reply=f"Noted! I've saved your preference: {extracted[:80]}",
        action="preference_saved",
    )


def _handle_task(db: Session, body: ChatRequest, extracted: str) -> ChatResponse:
    """Create a task."""
    from packages.agent_core.schemas import AuditEventCreate, TaskCreate
    from packages.db.models import AuditEventType
    from packages.db.repositories.audit_repo import AuditRepository
    from packages.db.repositories.task_repo import TaskRepository

    task = TaskRepository.create(db, TaskCreate(
        goal=body.message, edition=body.edition, user_id=body.user_id,
    ))
    AuditRepository.create(db, AuditEventCreate(
        task_id=task.id, edition=body.edition,
        event_type=AuditEventType.TASK_CREATED,
        detail={"goal": body.message, "source": "chat", "intent_extracted": extracted},
    ))
    return ChatResponse(
        reply=f"I've created a task for you: {extracted[:80]}\nTask ID: {task.id}\nI'll start working on it right away.",
        task_id=task.id,
        action="task_created",
    )


def _recent_references(history: list[dict[str, str]] | None) -> str:
    """C3 thread-model subset (BaiLongma): surface recently mentioned
    files/URLs/tasks so '那个文件/上面那个' has something to resolve to."""
    if not history:
        return ""
    refs: list[str] = []
    for msg in history[-8:]:
        content = str(msg.get("content") or "")
        for hit in re.findall(r"[A-Za-z]:[\\/][^\s\"'`）)]+", content):
            if hit not in refs:
                refs.append(hit)
        for hit in re.findall(r"https?://\S+", content):
            if hit not in refs:
                refs.append(hit)
    if not refs:
        return ""
    lines = ", ".join(r[:80] for r in refs[-5:])
    return (
        f"\n\n[Recently referenced in this conversation] {lines}. "
        "User phrases like '那个文件/上面那个' most likely refer to these."
    )


async def _handle_info(body: ChatRequest, db: Session) -> ChatResponse:
    """General conversation handler — uses LLM with layered memory + skill context."""
    from packages.db.repositories.conversation_repo import ConversationRepository

    # Fetch recent conversation history for multi-turn context
    history: list[dict[str, str]] = []
    if body.conversation_id:
        msgs = await run_async(
            ConversationRepository.get_recent_messages, body.conversation_id, 20
        )
        for m in msgs:
            history.append({"role": m.role, "content": m.content})
            # Only turns that carry thinking get the key; _llm_chat_reply
            # decides per provider whether it goes back out.
            if m.thinking:
                history[-1]["thinking"] = m.thinking

    # Inject layered memory context — USER.md is the source of truth for preferences
    mem = _get_layered_memory()
    memory_context = ""
    if mem:
        memory_context = mem.build_context_injection()
        # Log what we're injecting (for debugging memory issues)
        if memory_context:
            logger.info(
                "Memory context injected (%d chars): %s...",
                len(memory_context),
                memory_context[:100].replace("\n", " | "),
            )
        else:
            logger.info("Memory context: EMPTY (no user profile or recent context)")

    # Try to match a skill and inject its instructions
    skill_context = _match_skill(body.message)

    # Combine memory + skill context
    full_context = memory_context
    if skill_context:
        if full_context:
            full_context += "\n\n" + skill_context
        else:
            full_context = skill_context

    # Call LLM with explicit instruction to use memory context
    system_extra = ""
    if memory_context:
        system_extra = (
            "\n\nIMPORTANT: You have memory context below. "
            "Use it to answer questions about the user. "
            "If the user asks about their preferences or past interactions, "
            "check the User Profile section first."
        )

    try:
        reply, thinking = await _llm_chat_reply(
            body.message + _ui_context_line(body) + _recent_references(history),
            history,
            full_context + system_extra,
            body.provider,
        )
    except Exception as exc:
        logger.warning("LLM chat reply failed: %s", exc)
        reply = _fallback_chat_reply(body.message)
        thinking = None

    # Record interaction for memory learning (also writes to USER.md for preferences)
    if mem:
        try:
            mem.record_interaction(body.message, reply)
        except Exception as e:
            logger.debug("Memory recording failed (non-critical): %s", e)

    return ChatResponse(reply=reply, thinking=thinking)


_skill_loader_instance = None


def _get_skill_loader():
    """Lazy-init SkillLoader."""
    global _skill_loader_instance
    if _skill_loader_instance is None:
        import os

        data_dir = os.environ.get("ZCODE_DATA_DIR")
        if data_dir:
            from packages.skills.skill_loader import SkillLoader

            _skill_loader_instance = SkillLoader(data_dir)
    return _skill_loader_instance


def _match_skill(message: str) -> str:
    """Try to match a skill for the message. Returns skill context or empty string.

    Non-critical: any failure here is logged and ignored (chat must work
    even if the skill system is broken).
    """
    try:
        loader = _get_skill_loader()
        if not loader:
            return ""

        skill = loader.match(message)
        if not skill:
            return ""

        logger.info("Skill matched: %s for message: %s", skill.name, message[:50])
        return f"[Active Skill: {skill.name}]\n{skill.content[:2000]}"
    except Exception as e:
        logger.warning("Skill matching failed (non-critical): %s", e)
        return ""


_layered_memory_instance = None


def _get_layered_memory():
    """Lazy-init LayeredMemory with the sidecar's data directory."""
    global _layered_memory_instance
    if _layered_memory_instance is None:
        import os
        data_dir = os.environ.get("ZCODE_DATA_DIR")
        if data_dir:
            from packages.memory.layered_memory import LayeredMemory
            _layered_memory_instance = LayeredMemory(data_dir)
    return _layered_memory_instance


CHAT_SYSTEM_PROMPT = """你是一个友好、专业的个人智能助手。你可以：
- 回答各种问题（技术、知识、建议等）
- 进行自然对话和闲聊
- 用用户的语言回复（中文提问用中文，英文提问用英文）

请直接回答用户的问题，保持简洁有用。如果涉及需要执行的操作（如创建任务、设置提醒），建议用户明确说明。"""


# Failover chain _llm_chat_reply uses when the request names no provider. The
# thinking gate (_uses_deepseek) judges this same chain, so it is spelled once.
_CHAT_CHAIN = "default"


def _uses_deepseek(provider_router: Any, provider_name: str | None) -> bool:
    """True when the request only reaches openai_compatible providers.

    "DeepSeek" here is the openai_compatible provider *class*: every
    ``type: openai_compatible`` entry is instantiated as a ``DeepSeekProvider``
    and the transport only sends ``reasoning_content`` to that class (the
    same class-name derivation ``provider_router.generate()`` uses, B5).
    This gate decides whether stored thinking goes back out with the history
    and whether the reply's thinking is saved.

    * *provider_name* given: that configured provider must be a
      ``DeepSeekProvider`` (an unconfigured name never counts).
    * No provider named: the request goes down the ``_CHAT_CHAIN`` failover
      chain, so every chain member present in ``provider_router.providers``
      must be a ``DeepSeekProvider``. Members without a configured provider
      are ignored (failover skips them too); an empty or missing chain never
      counts.
    anthropic / ollama / gemini / mock anywhere on the route means thinking
    is neither sent nor stored.
    """
    from packages.llm_gateway.provider_router import provider_type_name

    providers: dict[str, Any] = getattr(provider_router, "providers", {})
    if provider_name:
        provider = providers.get(provider_name)
        return provider is not None and provider_type_name(provider) == "deepseek"

    chain = getattr(provider_router, "failover_chains", {}).get(_CHAT_CHAIN) or []
    configured = [providers[name] for name in chain if name in providers]
    if not configured:
        return False
    return all(provider_type_name(provider) == "deepseek" for provider in configured)


async def _llm_chat_reply(
    message: str,
    history: list[dict[str, str]],
    memory_context: str = "",
    provider_override: str | None = None,
) -> tuple[str, str | None]:
    """Call the LLM to generate a conversational reply with memory context.

    Returns ``(reply, thinking)``.  *thinking* is the provider's
    chain-of-thought; it is only sent with the history and only returned
    when the whole route is openai_compatible (DeepSeek) providers -- see
    ``_uses_deepseek``.  With no provider named that is the ``_CHAT_CHAIN``
    failover chain, every configured member of it.
    """
    from apps.api_server.dependencies import get_provider_router
    from packages.llm_gateway.base import LLMMessage

    provider_router = get_provider_router()
    is_deepseek = _uses_deepseek(provider_router, provider_override)

    # Build system prompt with memory injection
    system_prompt = CHAT_SYSTEM_PROMPT
    if memory_context:
        system_prompt += f"\n\n--- Memory Context ---\n{memory_context}\n--- End Memory ---"

    messages = [LLMMessage(role="system", content=system_prompt)]
    for h in history:
        messages.append(
            LLMMessage(
                role=h["role"],
                content=h["content"],
                thinking=h.get("thinking") if is_deepseek else None,
            )
        )
    messages.append(LLMMessage(role="user", content=message))

    if provider_override:
        # Use specific provider
        response = await provider_router.generate(
            messages, provider=provider_override
        )
    else:
        response = await provider_router.generate(messages, chain=_CHAT_CHAIN)

    thinking = None
    if is_deepseek:
        thinking = response.thinking_content or None
    return response.content.strip(), thinking


def _fallback_chat_reply(message: str) -> str:
    """Fallback reply when all LLM providers are unavailable."""
    return (
        "所有模型连接失败，请检查：\n"
        "- 网络/代理是否正常\n"
        "- API Key 是否正确（环境变量）\n"
        "- configs/models.yaml 中 defaults.provider 是否配置正确\n"
        "后端控制台日志中有详细错误信息。"
    )
