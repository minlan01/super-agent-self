"""Plugin Factory Tool — the agent writes its own plugin (F3-1).

BaiLongma tool-factory + our D5 approval gate: the agent generates a
plugin .py file, we validate it STATICALLY in-process (syntax check +
import whitelist + banned calls/attributes — the code is NEVER executed
at creation time and no subprocess is spawned), and only then leave it
in data/plugins/ UNAPPROVED — the user must approve via /system/plugins
before it ever loads. Rejected plugins are never written to disk.

Static validation is a lint, not a sandbox: it only proves the file
parses and follows the plugin authoring rules. The security boundary is
still the approval gate — an approved plugin later loads with full
process privileges (see packages/kernel/plugin_loader.py).
"""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Any

from packages.executor.tools.base import ExecutionContext, ToolBase, ToolResult
from packages.policy.unified_registry import tool_registry

_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{2,30}$")

# Import whitelist, default-deny, EXACT match: the dotted name must equal
# an entry — no submodule/prefix allowance (logging.handlers can write
# files and open sockets via its handlers, logging.config.listen() opens
# a port, so they stay out). Basis: the loading contract in
# packages/kernel/plugin_loader.py — a plugin must import tool_registry
# (packages.policy.unified_registry) and ToolBase/ToolResult
# (packages.executor.tools.base) to register a tool, and optionally
# packages.kernel.plugin_hooks (the F2-1 hook collector). The stdlib
# entries are the annotation/declaration/pure-computation modules seen in
# built-in tool boilerplate; none of them can spawn processes or open
# network sockets — but "logging" carries FileHandler in its root module,
# so filesystem writes stay reachable through this whitelist: the real
# boundary is the approval gate, not this static lint. There are no
# example/template plugins in the repo (data/plugins is empty; docs have
# no authoring guide), so anything beyond these needs an explicit
# whitelist addition.
_ALLOWED_IMPORTS: frozenset[str] = frozenset({
    "__future__",
    "dataclasses",
    "datetime",
    "enum",
    "json",
    "logging",
    "math",
    "re",
    "typing",
    "packages.executor.tools.base",
    "packages.kernel.plugin_hooks",
    "packages.policy.unified_registry",
})

# Human-readable whitelist for the tool descriptions and rejection messages:
# the model sees the rule before writing code, and the exact list in the
# reason after a rejected import.
_ALLOWED_IMPORTS_HINT = ", ".join(sorted(_ALLOWED_IMPORTS))

# Calls that must never appear at a call position as a BARE name. "compile"
# is banned in that bare form only — attribute form (``re.compile(...)``)
# is re's primary API and stays legal.
_BANNED_CALLS: frozenset[str] = frozenset({
    "eval", "exec", "compile", "open", "__import__", "input", "breakpoint",
})

# The attribute-form subset (obj.foo(...) checked by attr name): everything
# above except "compile".
_BANNED_ATTR_CALLS: frozenset[str] = _BANNED_CALLS - {"compile"}

# Attribute names that must never appear in plugin code (process spawn,
# dynamic module loading, privilege calls, filesystem/process mutation,
# interpreter-introspection escape hatches). None of these occur in the
# loader contract or the built-in-tool boilerplate a plugin copies.
# "remove"/"replace" are deliberately NOT banned: str.replace and list.remove
# are routine pure-computation ops, and the dangerous forms (os.remove,
# os.symlink, ...) need modules outside the import whitelist — "unlink",
# "rmtree", "rmdir", "symlink" and "truncate" stay banned as defense in
# depth.
_BANNED_ATTRS: frozenset[str] = frozenset({
    "system", "popen", "run", "rmtree", "rmdir", "symlink", "truncate",
    "urlopen", "urlretrieve",
    "execv", "execve", "spawn", "Popen", "load_module", "exec_module",
    "setuid", "setgid", "fork",
    "import_module", "call", "check_output", "startfile",
    "unlink", "environ", "exit", "write_text", "write",
    "rename", "chmod", "kill", "terminate",
    "__globals__", "__subclasses__", "__loader__", "__spec__",
    "__dict__", "__class__", "__base__", "__bases__", "__mro__",
    "__builtins__", "__code__", "__closure__",
})


def _import_allowed(dotted: str) -> bool:
    # exact match only — submodules of an allowed root are NOT allowed
    return dotted in _ALLOWED_IMPORTS


def _exception_brief(e: BaseException) -> str:
    """Exception text clamped to 200 chars — a 100KB bad payload must not
    be echoed back in full inside a ToolResult error."""
    return f"{type(e).__name__}: {e}"[:200]


def _shorten(name: str) -> str:
    """A model-controlled identifier clamped to 80 codepoints for echo-back.

    Rejection reasons quote the offending import name; a 100KB payload must
    not push a 100KB name through a ToolResult error. Python slices str by
    codepoints, so the cut never splits a multibyte character.
    """
    return name[:80]


def _static_check(name: str, code: str) -> str | None:
    """In-process static validation of plugin source.

    Returns a rejection reason (rule + offending name), or None if the
    source passes. The code is never executed here.
    """
    # loader contract: a plugin must register a ToolBase subclass
    if "tool_registry.register" not in code or "ToolBase" not in code:
        return "code must define a ToolBase subclass with @tool_registry.register(...)"
    # A payload can also blow up the parsers themselves: NUL bytes raise
    # SyntaxError/ValueError, lone surrogates raise UnicodeEncodeError, and
    # pathological nesting raises RecursionError/MemoryError — any of those
    # is a parse failure, not a crash.
    try:
        compile(code, f"{name}.py", "exec", dont_inherit=True)  # noqa: S102 — never run
    except (SyntaxError, ValueError, RecursionError, MemoryError) as e:
        return f"code cannot be parsed: {_exception_brief(e)}"
    # ast.parse cannot get past compile() above, but stay defensive all the same
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError, RecursionError, MemoryError) as e:  # pragma: no cover
        return f"code cannot be parsed: {_exception_brief(e)}"
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if not _import_allowed(alias.name):
                    return (
                        f"import not allowed: '{_shorten(alias.name)}' "
                        f"(allowed: {_ALLOWED_IMPORTS_HINT})"
                    )
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                dots = "." * node.level
                # dots and module are both model-controlled — clamp the echo
                echoed = _shorten(dots + (node.module or ""))
                return f"relative import not allowed: 'from {echoed}'"
            module = node.module or ""
            if not _import_allowed(module):
                return (
                    f"import not allowed: '{_shorten(module)}' "
                    f"(allowed: {_ALLOWED_IMPORTS_HINT})"
                )
        elif isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name) and func.id in _BANNED_CALLS:
                return f"banned call: '{func.id}(...)'"
            # attribute-form calls (obj.eval(...)) are checked by attr name
            # too — see _BANNED_ATTR_CALLS for the compile exemption
            if isinstance(func, ast.Attribute) and func.attr in _BANNED_ATTR_CALLS:
                return f"banned call: '{func.attr}(...)'"
        elif isinstance(node, ast.Attribute):
            if node.attr in _BANNED_ATTRS:
                return f"banned attribute: '.{node.attr}'"
    return None


def _plugins_dir() -> Path:
    import os

    data = os.environ.get("ZCODE_DATA_DIR") or str(
        Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "zcode"
    )
    p = Path(data) / "plugins"
    p.mkdir(parents=True, exist_ok=True)
    return p


@tool_registry.register(
    category="agent",
    risk_level="high",
    emoji="🏭",
    params_schema={
        "type": "object",
        "required": ["name", "code"],
        "properties": {
            "name": {
                "type": "string",
                "description": "Plugin name (lowercase snake_case, 3-31 chars)",
            },
            "code": {
                "type": "string",
                "description": (
                    "Full plugin source. Must define a ToolBase subclass with "
                    "@tool_registry.register(...) (same pattern as built-in "
                    f"tools). Allowed imports: {_ALLOWED_IMPORTS_HINT}. "
                    "Plugins are pure computation only — no network access, "
                    "no file I/O, no subprocesses."
                ),
            },
        },
    },
)
class PluginFactoryTool(ToolBase):
    """Generate + statically validate a plugin; nothing executes until approved."""

    name = "plugin.create"
    description = (
        "Create a new tool plugin from Python source code. The code is only "
        "validated statically (syntax, an import whitelist, banned calls/"
        "attributes) — nothing is executed at creation time. Plugins are "
        "pure computation only — no network access, no file I/O, no "
        "subprocesses. On success "
        "the plugin lands in the approval queue — the USER must approve it "
        "(设置→插件) before it loads, and approved plugins run with full "
        "process privileges, so review the code before approving. Never "
        "write secrets or destructive code into plugins."
    )

    async def execute(self, args: dict[str, Any], context: ExecutionContext) -> ToolResult:
        name = str(args.get("name", "")).strip()
        code = str(args.get("code", ""))
        if not _NAME_RE.match(name):
            return ToolResult(
                success=False,
                error="name must be lowercase snake_case, 3-31 chars (e.g. 'word_count')",
            )
        if not code.strip() or len(code) > 100_000:
            return ToolResult(success=False, error="code is empty or too large (>100KB)")
        # static validation only — nothing is executed, nothing written yet
        reason = _static_check(name, code)
        if reason:
            return ToolResult(
                success=False,
                error=f"plugin rejected by static validation: {reason}",
            )

        # mkdir (via _plugins_dir), the duplicate check, the write and the
        # cleanup share one exception guard: any OSError/UnicodeEncodeError on
        # the way becomes a ToolResult, never an escaped exception
        target: Path | None = None
        try:
            target = _plugins_dir() / f"{name}.py"
            if target.exists():
                return ToolResult(success=False, error=f"plugin '{name}' already exists")
            target.write_text(code, encoding="utf-8")
        except (OSError, UnicodeEncodeError) as e:
            # write_text may leave a partial file behind — never keep one, but the
            # unlink itself can fail too (file held by another process): never let
            # that error escape and lose the original failure message
            cleaned = True
            if target is not None:
                try:
                    target.unlink(missing_ok=True)
                except OSError:
                    cleaned = False
            error = f"failed to write plugin file: {_exception_brief(e)}"
            if not cleaned:
                # only claim a leftover file when the cleanup itself failed
                error += f"; partial file may remain at {target}"
            return ToolResult(success=False, error=error)

        return ToolResult(
            success=True,
            output=(
                f"Plugin '{name}' created after static validation (syntax + "
                f"import whitelist + banned calls/attributes). No code was "
                f"executed at creation time; the file stays INERT until the "
                f"user approves it (GET/POST /api/v1/system/plugins). "
                f"Approval loads it with full process privileges — tell the "
                f"user to review the code before approving."
            ),
            artifacts=[str(target)],
        )
