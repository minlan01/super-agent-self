"""Unit tests: tool.search discoverability (core selection + params in results).

Pins three things:
- tool.search is core-selected even when the goal has no search keyword;
- tool.search results carry param names + required, matching the fields the
  planner tool listing renders (``get_tools_summary`` / ``_format_tools``);
- the planner tool listing stays one-line-per-tool plain text, never JSON.
"""

import asyncio

import packages.executor.tools.file_tools  # noqa: F401  (registers file.read)
from packages.executor.tools.tool_search_tool import ToolSearchTool, search_tools
from packages.planner import tool_selector
from packages.planner.prompt_templates import _format_tools


def test_tool_search_is_core_selected_without_keywords():
    """tool.search is a core tool: selected without any goal keyword."""
    assert any(p in "tool.search" for p in tool_selector._CORE_PATTERNS)
    tool_selector.reset_actionlog()
    summary = [
        {"name": "tool.search"},
        {"name": "web.search"},
        {"name": "file.read"},
        {"name": "shell.run"},
    ]
    # min_tools=0 disables the fallback pad, so only core matches survive.
    selected = tool_selector.select_tools(summary, "帮我随便看看", min_tools=0)
    names = [t["name"] for t in selected]
    assert "tool.search" in names
    assert "web.search" not in names  # keyword/fallback paths would pull it in


def test_tool_search_returns_params_and_required():
    """Results expose param names + required so the model can call the tool."""
    results = search_tools("file.read")
    assert results, "file.read must be discoverable via tool.search"
    item = next(t for t in results if t["name"] == "file.read")
    assert "path" in item["params"]
    assert item["required"] == ["path"]
    # The rendered text the model sees must carry the same information.
    out = asyncio.run(ToolSearchTool().execute({"query": "file.read"}, None)).output
    assert "params: path" in out
    assert "required: path" in out


def test_format_tools_shape_is_one_line_per_tool():
    """Listing stays compact text: one line per tool with param names, no JSON."""
    summary = [
        {
            "name": "file.read",
            "description": "Read a file from disk. Supports text encodings.",
            "params": {"path": {"type": "string"}, "encoding": {"type": "string"}},
            "required_params": ["path"],
        },
        {
            "name": "session.search",
            "description": "Search past session history.",
            "params": {},
            "required_params": [],
        },
    ]
    out = _format_tools(summary)
    lines = out.splitlines()
    tool_lines = [ln for ln in lines if ln.startswith("- ")]
    assert len(tool_lines) == 2  # exactly one line per tool, no extra bullets
    assert lines[0].startswith("- file.read:")
    assert "params: path, encoding" in lines[0]
    assert "required: path" in lines[0]
    assert lines[1].startswith("- session.search:")
    assert "params" not in lines[1]
    # Description is a first-sentence snippet, not the full text.
    assert "Supports text encodings" not in out
    # Never a full JSON schema dump.
    assert "{" not in out and "}" not in out
