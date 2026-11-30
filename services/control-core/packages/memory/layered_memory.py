"""Layered Memory — file-based persistent memory (WorkBuddy inspired).

Layers:
  MEMORY.md   — long-term knowledge, auto-maintained by the agent
  USER.md     — user profile, learned from interactions
  IDENTITY.md — agent persona, editable by the user
  CONTEXT.md  — rolling session context, auto-refreshed
"""

from __future__ import annotations

import logging
import os
import re
from datetime import UTC, datetime
from pathlib import Path

logger = logging.getLogger(__name__)

_MAX_FILE_SIZE = 64 * 1024  # 64KB per layer file
_MAX_CONTEXT_INJECTION = 2048  # tokens (approximate chars / 2)


class LayeredMemory:
    """File-based layered memory stored under data_dir/memory/."""

    def __init__(self, data_dir: str):
        self.base = Path(data_dir) / "memory"
        self.base.mkdir(parents=True, exist_ok=True)
        self._files = {
            "memory": self.base / "MEMORY.md",
            "user": self.base / "USER.md",
            "identity": self.base / "IDENTITY.md",
            "context": self.base / "CONTEXT.md",
        }
        # Ensure files exist with headers
        defaults = {
            "memory": "# Agent Memory\n\nLong-term knowledge and facts.\n",
            "user": "# User Profile\n\nLearned preferences and characteristics.\n",
            "identity": "# Agent Identity\n\nYou are SuperSelf Agent, a helpful local AI assistant.\n",
            "context": "# Session Context\n\nMost recent interactions.\n",
        }
        for key, path in self._files.items():
            if not path.exists():
                path.write_text(defaults[key], encoding="utf-8")

    def read(self, layer: str) -> str:
        """Read a memory layer. Returns empty string if unavailable."""
        path = self._files.get(layer)
        if not path or not path.exists():
            return ""
        try:
            content = path.read_text(encoding="utf-8")
            if len(content) > _MAX_FILE_SIZE:
                # Truncate to most recent content (keep tail)
                return content[-_MAX_FILE_SIZE:]
            return content
        except Exception as e:
            logger.warning("Failed to read memory layer %s: %s", layer, e)
            return ""

    def write(self, layer: str, content: str) -> bool:
        """Overwrite a memory layer."""
        path = self._files.get(layer)
        if not path:
            return False
        try:
            path.write_text(content, encoding="utf-8")
            return True
        except Exception as e:
            logger.warning("Failed to write memory layer %s: %s", layer, e)
            return False

    def append(self, layer: str, content: str) -> bool:
        """Append to a memory layer with timestamp."""
        path = self._files.get(layer)
        if not path:
            return False
        try:
            ts = datetime.now(UTC).strftime("%Y-%m-%d %H:%M")
            with open(path, "a", encoding="utf-8") as f:
                f.write(f"\n## [{ts}]\n{content}\n")
            return True
        except Exception as e:
            logger.warning("Failed to append memory layer %s: %s", layer, e)
            return False

    def update_user_profile(self, message: str) -> bool:
        """Extract user characteristics from a message and update USER.md."""
        # Questions are recall queries, never preferences to memorize —
        # "我喜欢什么语言?" contains 喜欢 but must not be saved as a preference.
        m = message.strip()
        if m.endswith(("?", "？")) or re.match(
            r"^(什么|为什么|怎么|怎样|如何|哪个|哪些|谁|多少|是不是|有没有|"
            r"do |does |did |is |are |was |were |what |why |how |which |who |where |"
            r"can |could |should |would )",
            m.lower(),
        ):
            return False

        updates: list[str] = []

        # Chinese patterns
        if re.search(r"我喜欢|我偏好|我习惯|我喜欢用|我爱用|我最喜欢", message):
            updates.append(f"- 偏好: {message[:120]}")
        if re.search(r"我是|我在做|我的工作是|我是做|我的职业|我是一名", message):
            updates.append(f"- 身份: {message[:120]}")
        if re.search(r"记住|别忘了|以后要|帮我记", message):
            updates.append(f"- 要求记住: {message[:120]}")

        # English patterns
        if re.search(r"\bI like\b|\bI prefer\b|\bI love\b|\bI enjoy\b|\bmy favorite\b", message, re.I):
            updates.append(f"- Preference: {message[:120]}")
        if re.search(r"\bI am\b|\bI work\b|\bI'm a\b|\bmy job\b|\bI do\b", message, re.I):
            updates.append(f"- Identity: {message[:120]}")
        if re.search(r"\bremember\b|\bdon't forget\b|\bnote that\b", message, re.I):
            updates.append(f"- Remember: {message[:120]}")

        if not updates:
            return False

        for u in updates:
            self.append("user", u)
        return True

    def build_context_injection(self, max_chars: int = _MAX_CONTEXT_INJECTION) -> str:
        """Build context block for LLM prompt injection."""
        parts: list[str] = []

        identity = self.read("identity")
        if identity:
            # Strip markdown header, keep first 200 chars of content
            content = re.sub(r"^#.*\n+", "", identity).strip()
            if content:
                parts.append(f"[Agent Identity]\n{content[:200]}")

        user = self.read("user")
        if user:
            content = re.sub(r"^#.*\n+", "", user).strip()
            # Keep last 500 chars (most recent)
            if content:
                parts.append(f"[User Profile]\n...{content[-500:]}")

        context = self.read("context")
        if context:
            content = re.sub(r"^#.*\n+", "", context).strip()
            if content:
                parts.append(f"[Recent Context]\n...{content[-300:]}")

        result = "\n\n".join(parts)
        if len(result) > max_chars:
            result = result[-max_chars:]
        return result

    def record_interaction(self, user_msg: str, agent_msg: str) -> None:
        """Record an interaction for context."""
        # Update user profile
        self.update_user_profile(user_msg)

        # Append to context (keep it short)
        summary = f"用户: {user_msg[:80]}\n助手: {agent_msg[:80]}"
        self.append("context", summary)

        # Trim context file if too large
        ctx_path = self._files["context"]
        try:
            content = ctx_path.read_text(encoding="utf-8")
            if len(content) > _MAX_FILE_SIZE * 2:
                # Keep only the tail half
                ctx_path.write_text(content[-_MAX_FILE_SIZE:], encoding="utf-8")
        except Exception:
            pass

    def get_layer_paths(self) -> dict[str, str]:
        """Return file paths for each layer (for UI editing)."""
        return {k: str(v) for k, v in self._files.items()}
