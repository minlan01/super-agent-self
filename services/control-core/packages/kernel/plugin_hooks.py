"""Plugin Hooks — tool_call/tool_result interception chain (F2-1).

Pi extensions idea, Python-shaped: an approved plugin module may define

    async def on_tool_call(tool_name: str, args: dict) -> dict | None
        # return rewritten args, or raise HookBlocked to veto the call

    def on_tool_result(tool_name: str, success: bool, output: str) -> str
        # return (possibly rewritten) output for the step record

Hooks are registered by plugin_loader when the module loads; the
executor consults them around every step. Hooks from unapproved plugins
never load (same approval gate as plugin tools).
"""

from __future__ import annotations

import logging
from typing import Any, Callable

logger = logging.getLogger(__name__)


class HookBlocked(Exception):
    """Raised by an on_tool_call hook to veto a tool call."""


_on_tool_call_hooks: list[Callable] = []
_on_tool_result_hooks: list[Callable] = []


def reset_hooks() -> None:
    _on_tool_call_hooks.clear()
    _on_tool_result_hooks.clear()


def register_module_hooks(module: Any) -> None:
    call_hook = getattr(module, "on_tool_call", None)
    result_hook = getattr(module, "on_tool_result", None)
    if callable(call_hook):
        _on_tool_call_hooks.append(call_hook)
        logger.info("plugin hook registered: on_tool_call from %s", module.__name__)
    if callable(result_hook):
        _on_tool_result_hooks.append(result_hook)
        logger.info("plugin hook registered: on_tool_result from %s", module.__name__)


async def run_tool_call_hooks(tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
    """Apply every on_tool_call hook in order; any may rewrite or veto."""
    current = dict(args)
    for hook in _on_tool_call_hooks:
        try:
            ret = hook(tool_name, current)
            if ret is not None and isinstance(ret, dict):
                current = ret
        except HookBlocked:
            raise
        except Exception:
            logger.debug("on_tool_call hook failed", exc_info=True)
    return current


def run_tool_result_hooks(tool_name: str, success: bool, output: str) -> str:
    current = output
    for hook in _on_tool_result_hooks:
        try:
            ret = hook(tool_name, success, current)
            if isinstance(ret, str):
                current = ret
        except Exception:
            logger.debug("on_tool_result hook failed", exc_info=True)
    return current


def hook_counts() -> dict[str, int]:
    return {
        "on_tool_call": len(_on_tool_call_hooks),
        "on_tool_result": len(_on_tool_result_hooks),
    }
