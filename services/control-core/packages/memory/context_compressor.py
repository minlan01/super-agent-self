"""Context Compressor — auto-compresses long conversations to fit token limits.

Based on Hermes Agent's context_engine.py design.
Fires when estimated token count exceeds threshold; summarizes early turns
while preserving recent N turns verbatim.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)

# Rough estimate: 1 Chinese char ≈ 1.5 tokens, 1 English word ≈ 1.3 tokens
_CHARS_PER_TOKEN = 2.0

_COMPRESS_THRESHOLD = 6000  # tokens — compress when exceeding this
_KEEP_RECENT_TURNS = 6  # number of recent turns to keep verbatim

_COMPRESS_PROMPT = """请将以下对话历史压缩为简洁的摘要。保留：
1. 用户的身份、偏好和重要信息
2. 讨论的核心主题和结论
3. 任何未完成的任务或承诺
用中文输出，不超过300字。

对话历史：
{history}

摘要："""


@dataclass
class ConversationTurn:
    role: str  # "user" | "assistant" | "system"
    content: str

    @property
    def estimated_tokens(self) -> int:
        return int(len(self.content) / _CHARS_PER_TOKEN)


@dataclass
class CompressionResult:
    original_tokens: int
    compressed_tokens: int
    summary: str
    kept_turns: list[ConversationTurn] = field(default_factory=list)

    @property
    def saved_tokens(self) -> int:
        return self.original_tokens - self.compressed_tokens


class ContextCompressor:
    """Manages conversation context size and compression."""

    def __init__(self, threshold: int = _COMPRESS_THRESHOLD, keep_recent: int = _KEEP_RECENT_TURNS):
        self.threshold = threshold
        self.keep_recent = keep_recent
        self._last_compression_at_turn = 0

    def should_compress(self, turns: list[ConversationTurn]) -> bool:
        """Check if the conversation exceeds the token threshold."""
        total = sum(t.estimated_tokens for t in turns)
        return total > self.threshold

    def estimate_tokens(self, turns: list[ConversationTurn]) -> int:
        """Estimate total token count for the conversation."""
        return sum(t.estimated_tokens for t in turns)

    async def compress(
        self,
        turns: list[ConversationTurn],
        llm_generate=None,
    ) -> CompressionResult:
        """Compress a conversation by summarizing early turns.

        Args:
            turns: Full conversation history
            llm_generate: Async callable(messages) -> str, for LLM summarization.
                          If None, uses simple truncation.
        """
        original_tokens = self.estimate_tokens(turns)

        # Split: early turns (to compress) + recent turns (to keep)
        if len(turns) <= self.keep_recent:
            # Nothing to compress
            return CompressionResult(
                original_tokens=original_tokens,
                compressed_tokens=original_tokens,
                summary="",
                kept_turns=turns,
            )

        early = turns[:-self.keep_recent]
        recent = turns[-self.keep_recent:]

        # Try LLM summarization
        summary = ""
        if llm_generate:
            try:
                history_text = "\n".join(
                    f"[{t.role}] {t.content[:200]}" for t in early[-20:]  # last 20 early turns
                )
                prompt = _COMPRESS_PROMPT.format(history=history_text)
                summary = await llm_generate([ConversationTurn("user", prompt)])
            except Exception as e:
                logger.warning("LLM summarization failed, using truncation: %s", e)

        if not summary:
            # Fallback: simple truncation with key info preservation
            summary = self._truncation_summary(early)

        # Build compressed result
        summary_turn = ConversationTurn("system", f"[对话摘要] {summary}")
        kept_turns = [summary_turn] + recent
        compressed_tokens = sum(t.estimated_tokens for t in kept_turns)

        result = CompressionResult(
            original_tokens=original_tokens,
            compressed_tokens=compressed_tokens,
            summary=summary,
            kept_turns=kept_turns,
        )

        logger.info(
            "Context compressed: %d → %d tokens (saved %d)",
            result.original_tokens,
            result.compressed_tokens,
            result.saved_tokens,
        )
        return result

    def _truncation_summary(self, turns: list[ConversationTurn]) -> str:
        """Create a summary without LLM (extractive)."""
        user_msgs = [t.content[:60] for t in turns if t.role == "user"]
        if not user_msgs:
            return "（早期对话已压缩）"

        topics = list(set(user_msgs))[:5]
        return f"之前讨论过: {'; '.join(topics)}"
