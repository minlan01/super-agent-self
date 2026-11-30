"""Prompt templates for the Planner — forces structured JSON output."""

from __future__ import annotations

from typing import Any

from packages.llm_gateway.base import LLMMessage


def _snippet(description: str, limit: int = 60) -> str:
    """First sentence of a tool description, capped — controls prompt bloat
    (Pi promptSnippet pattern: one line per tool in the listing)."""
    text = " ".join(str(description or "").split())
    for sep in (". ", "。", "\n"):
        idx = text.find(sep)
        if idx != -1:
            text = text[: idx + (1 if sep != ". " else 1)]
            break
    return text[:limit].rstrip(".。 ") + ("…" if len(text) > limit else "")


# Usage rules by tool-name substring (Pi promptGuidelines pattern): the
# listing carries one-line snippets, the rules live in a compact section.
_TOOL_GUIDELINES: list[tuple[str, str]] = [
    ("file.write", "Use '/' path separators; absolute paths only for user-named locations."),
    ("shell", "Avoid shell for file writes — prefer file.write_markdown."),
    ("web", "Prefer web.search first, then extract on a concrete URL."),
    ("doc_gen", "Choose format by user wording: 报告→docx, 表格→xlsx, 演示→pptx."),
    ("cron", "ISO-like times plus explicit timezone default Asia/Shanghai."),
    ("clarify", "If the goal is ambiguous, prefer clarify over guessing."),
    ("checkpoint", "Restore only when the user asked to roll back."),
]


def _format_tools(tools_summary: list[dict[str, Any]]) -> str:
    """Format tool definitions for injection into the system prompt."""
    if not tools_summary:
        return "No tools available."
    lines = []
    for t in tools_summary:
        line = f"- {t['name']}: {_snippet(t.get('description', ''))}"
        if t.get("params"):
            line += f" | params: {', '.join(t['params'].keys())}"
        if t.get("required_params"):
            line += f" | required: {', '.join(t['required_params'])}"
        lines.append(line)

    selected_names = " ".join(str(t.get("name", "")).lower() for t in tools_summary)
    guide_lines = [g for pat, g in _TOOL_GUIDELINES if pat in selected_names]
    if guide_lines:
        lines.append("")
        lines.append("Tool guidelines:")
        lines.extend(f"- {g}" for g in guide_lines)
    return "\n".join(lines)


def _format_memories(memories: list[dict[str, Any]] | None) -> str:
    """Format past experiences for prompt injection."""
    if not memories:
        return ""
    lines = ["## Relevant Past Experiences"]
    for m in memories[:5]:  # Respect token budget
        title = m.get("title", "")
        summary = m.get("summary", "")
        lines.append(f"- {title}: {summary}")
    return "\n".join(lines)


def _format_skills(skills: list[dict[str, Any]] | None) -> str:
    """Format approved skills for prompt injection."""
    if not skills:
        return ""
    lines = ["## Approved Skills (Reusable Plans)"]
    for s in skills[:5]:
        name = s.get("name", "")
        description = s.get("description", "")
        lines.append(f"- {name}: {description}")
    return "\n".join(lines)


_SYSTEM_PROMPT = """\
You are a task planner for a controlled agent platform. You MUST output ONLY valid JSON — no markdown, no explanation, no commentary.

## Edition
{edition}

## Available Tools
{tools}

{memories}

{skills}

## Output Format
Return a single JSON object with this exact structure:
```json
{{
  "reasoning": "Brief analysis of the task and approach",
  "steps": [
    {{
      "step_id": 1,
      "tool_name": "tool.name",
      "args": {{}},
      "reasoning": "Why this step is needed"
    }}
  ]
}}
```

## Rules
1. Maximum 20 steps per plan.
2. Only use tools listed in Available Tools above. Tools are injected on
   demand for this task — if a tool you truly need is not listed, note it
   in "reasoning" instead of improvising or substituting.
3. File paths: use relative paths for workspace files. If the user explicitly
   specifies a location outside workspace (e.g., "on my Desktop", "at D:\\projects"),
   use the absolute path for that location — the sandbox whitelist will validate it.
4. Never include shell commands or arbitrary code execution.
5. Each step_id must be a positive integer, sequential starting from 1.
6. The "args" object must match the tool's required and optional parameters.
7. Provide a brief reasoning for each step.
"""


def build_planning_prompt(
    goal: str,
    tools_summary: list[dict[str, Any]],
    edition: str = "enterprise",
    memories: list[dict[str, Any]] | None = None,
    skills: list[dict[str, Any]] | None = None,
) -> list[LLMMessage]:
    """Construct system + user messages for planning.

    Args:
        goal: The task goal description.
        tools_summary: List of tool dicts from ToolRegistry.get_tools_summary().
        edition: "enterprise" or "personal".
        memories: Optional list of past experience dicts with title/summary.
        skills: Optional list of approved skill dicts with name/description.

    Returns:
        A list of LLMMessage objects ready for the LLM gateway.
    """
    tools_text = _format_tools(tools_summary)
    memories_text = _format_memories(memories)
    skills_text = _format_skills(skills)

    # Inject user environment info so LLM uses correct paths
    import os
    from pathlib import Path

    home_dir = str(Path.home()).replace("\\", "/")
    desktop_dir = str(Path.home() / "Desktop").replace("\\", "/")
    workspace_dir = str(Path(os.environ.get("ZCODE_DATA_DIR", "")) / "workspace").replace("\\", "/") if os.environ.get("ZCODE_DATA_DIR") else "workspace"

    env_context = (
        f"\n\n## User Environment\n"
        f"- Home directory: {home_dir}\n"
        f"- Desktop: {desktop_dir}\n"
        f"- Workspace: {workspace_dir}\n"
        f"- When the user says 'Desktop', use: {desktop_dir}\n"
    )

    system_content = _SYSTEM_PROMPT.format(
        edition=edition,
        tools=tools_text,
        memories=memories_text,
        skills=skills_text,
    ) + env_context

    return [
        LLMMessage(role="system", content=system_content),
        LLMMessage(role="user", content=goal),
    ]
