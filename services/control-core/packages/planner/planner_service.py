"""Planner service — orchestrates LLM planning with validation and retry."""

from __future__ import annotations

import json
from typing import Any

import structlog

from packages.llm_gateway.base import LLMMessage
from packages.llm_gateway.provider_router import ProviderRouter
from packages.planner.plan_validator import Plan, PlanValidator
from packages.planner.prompt_templates import build_planning_prompt

logger = structlog.get_logger()

# Rough estimate: 1 token ≈ 4 chars for mixed CJK/English
CHARS_PER_TOKEN = 4
# Context length used for compression trigger (tokens)
DEFAULT_CONTEXT_LENGTH = 8192
_MAX_RETRY_MESSAGES = 6


class PlannerService:
    """Generates, validates, and retries plans via the LLM gateway."""

    def __init__(
        self,
        provider_router: ProviderRouter,
        tool_registry: Any,
        max_retries: int = 2,
        context_compressor: Any | None = None,
    ):
        self.provider_router = provider_router
        self.tool_registry = tool_registry
        self.validator = PlanValidator(tool_registry)
        self.max_retries = max_retries
        self.context_compressor = context_compressor
        self._downshift_providers = self._load_downshift_providers()

    @staticmethod
    def _load_downshift_providers() -> list[str]:
        """Long-window providers tried on context overflow (E3)."""
        try:
            from pathlib import Path

            import yaml

            for candidate in (
                Path("configs/models.yaml"),
                Path(__file__).resolve().parents[1] / "configs" / "models.yaml",
                Path(__file__).resolve().parents[2] / "configs" / "models.yaml",
            ):
                if candidate.is_file():
                    data = yaml.safe_load(candidate.read_text(encoding="utf-8")) or {}
                    providers = (data.get("defaults") or {}).get("downshift_providers")
                    if isinstance(providers, list):
                        return [str(p) for p in providers]
        except Exception:
            pass
        return []

    async def plan(
        self,
        goal: str,
        edition: str = "enterprise",
        memories: list[dict[str, Any]] | None = None,
        skills: list[dict[str, Any]] | None = None,
    ) -> Plan:
        """Generate and validate a plan for the given goal.

        Retries up to max_retries times if parsing or validation fails,
        sending the error message back to the LLM for correction.

        Args:
            goal: The task goal description.
            edition: "enterprise" or "personal".
            memories: Optional past experiences to inject into the prompt.
            skills: Optional approved skills to inject into the prompt.

        Returns:
            A validated Plan object.

        Raises:
            RuntimeError: If all retry attempts fail.
        """
        tools_summary = self.tool_registry.get_tools_summary(edition=edition)
        # On-demand tool injection (BaiLongma pattern): full 48-tool schemas
        # cost 6-9K tokens per call and hurt selection accuracy.
        from packages.planner.tool_selector import select_tools

        tools_summary = select_tools(tools_summary, goal)
        messages = list(build_planning_prompt(goal, tools_summary, edition, memories, skills))

        last_error: Exception | None = None
        empty_responses = 0
        downshift_idx = 0
        for attempt in range(self.max_retries + 1):
            try:
                messages = await self._maybe_compress(messages)

                # E3 downshift (Codex ModelDownshift): when a previous
                # attempt overflowed, retry on a longer-window provider
                # before paying for compression.
                downshift_kwargs = (
                    {"provider": self._downshift_providers[downshift_idx - 1]}
                    if downshift_idx
                    and downshift_idx <= len(self._downshift_providers)
                    else {}
                )
                response = await self.provider_router.generate_json(messages, **downshift_kwargs)

                # Empty-response guard (Hermes pattern): an empty completion
                # gets a targeted nudge; after MAX_EMPTY_RESPONSES in a row,
                # stop burning tokens on a deterministic failure.
                if not (response.content or "").strip():
                    empty_responses += 1
                    if empty_responses >= 3:
                        raise RuntimeError(
                            "LLM returned empty content 3 times in a row — aborting"
                        )
                    logger.warning(
                        "Plan attempt %d: empty LLM response (%d/3) — nudging",
                        attempt + 1, empty_responses,
                    )
                    # Retry request must carry the assistant turn's reasoning
                    # (reasoning_content) or DeepSeek loses the CoT context (B5-W1).
                    messages.append(LLMMessage(
                        role="assistant",
                        content="(empty response)",
                        thinking=getattr(response, "thinking_content", None) or None,
                    ))
                    messages.append(LLMMessage(
                        role="user",
                        content="Your previous response was empty. Reply with the "
                                "required JSON plan object only — no blank output.",
                    ))
                    continue

                plan_dict = self._parse_json(response.content)
                plan = self.validator.validate(plan_dict)
                logger.info(
                    "Plan generated: %d steps for goal: %s",
                    len(plan.steps),
                    goal[:50],
                )
                return plan
            except Exception as e:
                last_error = e
                logger.warning(
                    "Plan attempt %d failed: %s", attempt + 1, str(e)
                )

                # Context overflow → E3 downshift to a longer-window
                # provider first; only compress when downshift is exhausted.
                try:
                    from packages.llm_gateway.error_classifier import (
                        ErrorCategory,
                        classify_error,
                    )

                    if classify_error(e).category == ErrorCategory.CONTEXT_OVERFLOW:
                        if downshift_idx < len(self._downshift_providers):
                            downshift_idx += 1
                            logger.info(
                                "Context overflow — downshifting to provider '%s' before retry",
                                self._downshift_providers[downshift_idx - 1],
                            )
                        elif self.context_compressor is not None:
                            logger.info(
                                "Context overflow, downshift exhausted — forcing compression before retry"
                            )
                            messages = await self.context_compressor.compress(
                                messages, DEFAULT_CONTEXT_LENGTH
                            )
                except Exception:
                    pass  # classification/compression must never mask the retry

                try:
                    failure_thinking = getattr(response, "thinking_content", None) or None
                except NameError:
                    failure_thinking = None  # generate() itself raised, no response
                messages.append(
                    LLMMessage(role="assistant", content="{}", thinking=failure_thinking)
                )
                # Truncation guard (Pi pattern): unbalanced braces mean the
                # JSON was cut off by max_tokens — executing a partial plan
                # is dangerous, and a generic "invalid JSON" nudge makes the
                # model retry at the same length and truncate again.
                content = ""
                try:
                    content = response.content or ""
                except Exception:
                    pass
                if content and content.count("{") != content.count("}"):
                    correction = (
                        "Your JSON output was cut off before it was complete. "
                        "Reduce the plan to at most 6 steps and output the "
                        "COMPLETE JSON object."
                    )
                else:
                    correction = (
                        f"The previous plan was invalid: {str(e)}. "
                        "Please fix and return valid JSON."
                    )
                messages.append(
                    LLMMessage(role="user", content=correction)
                )
                if len(messages) > _MAX_RETRY_MESSAGES:
                    messages = messages[-_MAX_RETRY_MESSAGES:]

        raise RuntimeError(
            f"Failed to generate valid plan after {self.max_retries + 1} attempts: {last_error}"
        )

    async def _maybe_compress(self, messages: list[LLMMessage]) -> list[LLMMessage]:
        """Trigger context compression if message list exceeds threshold."""
        if self.context_compressor is None:
            return messages

        total_chars = sum(len(m.content) for m in messages)
        token_estimate = total_chars // CHARS_PER_TOKEN

        if self.context_compressor.should_compress(token_estimate, DEFAULT_CONTEXT_LENGTH):
            logger.info(
                "Context compression triggered: ~%d tokens estimated, compressing",
                token_estimate,
            )
            return await self.context_compressor.compress(messages, DEFAULT_CONTEXT_LENGTH)
        return messages

    @staticmethod
    def _parse_json(content: str) -> dict[str, Any]:
        """Extract JSON from LLM response content.

        Handles markdown code fences that some providers wrap around JSON.
        """
        content = content.strip()
        # Remove markdown code blocks if present
        if content.startswith("```"):
            lines = content.split("\n")
            lines = [line for line in lines if not line.startswith("```")]
            content = "\n".join(lines)
        return json.loads(content)
