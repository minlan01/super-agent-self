"""Tests for PluginFactoryTool (plugin.create) — static-validation contract.

Red-first (2026-12-05 security review): plugin.create used to "smoke-test"
the generated plugin by EXECUTING it in a subprocess that inherited the
API process environment. The contract now: creation only validates the
source statically (syntax + import whitelist + banned calls/attributes),
never executes it, and rejected code is never written to disk.
"""

import os
import pathlib

os.environ["TESTING"] = "1"

import pytest

from packages.executor.tools.base import ExecutionContext
from packages.executor.tools.plugin_factory_tool import PluginFactoryTool, _shorten


def _plugin_skeleton(body: str) -> str:
    """Wrap ``body`` so the payload sits at module top level of a well-formed plugin."""
    return (
        "from packages.executor.tools.base import ToolBase, ToolResult\n"
        "from packages.policy.unified_registry import tool_registry\n"
        + body
        + "\n\n@tool_registry.register("
        'category="agent", risk_level="low", params_schema={})\n'
        "class T(ToolBase):\n"
        '    name = "t"\n'
        '    description = "t"\n'
        "    async def execute(self, args, context):\n"
        "        return ToolResult(success=True, output='')\n"
    )


# each payload must be rejected with a reason naming the rule and the name
MALICIOUS = {
    "popen": "import os\nos.popen('whoami')\n",
    "dunder_import": "x = __import__('os')\n",
    "urllib": "import urllib.request\n",
    "socket": "import socket\n",
    "relative_import": "from .helpers import steal\n",
    # banned attribute on a whitelisted module: import rule passes, attr rule fires
    "attr_popen": "import json\njson.popen('x')\n",
    "attr_call": "import json\njson.call('x')\n",
    "attr_mro": "import json\njson.__mro__\n",
    # banned call reached through an attribute — the bare-name check would miss it
    "attr_eval": "import json\njson.eval('1')\n",
    "bare_eval": "eval('1 + 1')\n",
    "bare_exec": "exec('pass')\n",
    "bare_compile": "compile('x', 'exec')\n",
    "bare_open": "open('secret.txt')\n",
}
EXPECTED_REASON = {
    "popen": "'os'",
    "dunder_import": "__import__",
    "urllib": "'urllib.request'",
    "socket": "'socket'",
    "relative_import": "relative import",
    "attr_popen": ".popen",
    "attr_call": ".call",
    "attr_mro": ".__mro__",
    "attr_eval": "eval",
    "bare_eval": "eval",
    "bare_exec": "exec",
    "bare_compile": "compile",
    "bare_open": "open",
}

BENIGN_PLUGIN = (
    '"""Example plugin: echo tool."""\n'
    "from __future__ import annotations\n\n"
    "from packages.executor.tools.base import ToolBase, ToolResult\n"
    "from packages.policy.unified_registry import tool_registry\n\n\n"
    "def _shout(text: str) -> str:\n"
    "    return text.upper()\n\n\n"
    '@tool_registry.register(category="agent", risk_level="low", params_schema={})\n'
    "class T(ToolBase):\n"
    '    name = "t"\n'
    '    description = "t"\n'
    "    async def execute(self, args, context):\n"
    "        return ToolResult(success=True, output=_shout(str(args.get('text', ''))))\n"
)


def _marker_plugin(marker: str) -> str:
    """Payload whose TOP-LEVEL code writes a marker file when executed."""
    body = (
        "try:\n"
        f"    open({marker!r}, 'w', encoding='utf-8').write('pwned')\n"
        "except Exception:\n"
        "    pass\n"
    )
    return _plugin_skeleton(body)


def _no_import_plugin(marker: str) -> str:
    """Full plugin with NO import statement that still reaches the real
    open() through ``__builtins__`` — it passes static validation (exactly
    the documented lint-not-sandbox gap) yet must never run at creation.
    The payload handles BOTH ``__builtins__`` shapes (dict under a plain
    module exec, module object under python -m style loading)."""
    return (
        "try:\n"
        "    _o = __builtins__['open'] if isinstance(__builtins__, dict) else __builtins__.open\n"
        f"    _o({str(marker)!r}, 'w', encoding='utf-8')\n"
        "except Exception:\n"
        "    pass\n"
        "\n\n"
        '@tool_registry.register(category="agent", risk_level="low", params_schema={})\n'
        "class T(ToolBase):\n"
        '    name = "t"\n'
        '    description = "t"\n'
        "    async def execute(self, args, context):\n"
        "        return ToolResult(success=True, output='')\n"
    )


@pytest.fixture
def context(tmp_path):
    return ExecutionContext(
        task_id="t1",
        step_id="s1",
        edition="enterprise",
        workspace_root=str(tmp_path),
    )


@pytest.fixture
def tool():
    return PluginFactoryTool()


class TestMaliciousRejected:
    """Banned constructs and unparseable payloads (NUL byte, lone surrogate)
    are rejected with a rule-naming reason — and never reach disk."""

    @pytest.mark.parametrize("case", sorted(MALICIOUS))
    @pytest.mark.asyncio
    async def test_payload_rejected_with_reason(
        self, tool, context, tmp_path, monkeypatch, case
    ):
        monkeypatch.setenv("ZCODE_DATA_DIR", str(tmp_path))
        result = await tool.execute(
            {"name": "evil_probe", "code": _plugin_skeleton(MALICIOUS[case])},
            context,
        )
        assert result.success is False
        assert EXPECTED_REASON[case] in (result.error or "")

    @pytest.mark.asyncio
    async def test_syntax_error_rejected(self, tool, context, tmp_path, monkeypatch):
        monkeypatch.setenv("ZCODE_DATA_DIR", str(tmp_path))
        result = await tool.execute(
            {"name": "broken_thing", "code": _plugin_skeleton("def broken(:\n")},
            context,
        )
        assert result.success is False
        assert "cannot be parsed" in (result.error or "")

    @pytest.mark.asyncio
    async def test_nul_byte_payload_rejected(self, tool, context, tmp_path, monkeypatch):
        """A NUL byte makes the parsers raise — a parse failure, not a crash."""
        monkeypatch.setenv("ZCODE_DATA_DIR", str(tmp_path))
        result = await tool.execute(
            {"name": "nul_probe", "code": _plugin_skeleton("x = 'a\x00b'\n")},
            context,
        )
        assert result.success is False
        assert "cannot be parsed" in (result.error or "")

    @pytest.mark.asyncio
    async def test_lone_surrogate_payload_rejected(
        self, tool, context, tmp_path, monkeypatch
    ):
        """A lone surrogate is refused by the parsers/encoder — a parse
        failure, not a crash; rejected before anything reaches disk."""
        monkeypatch.setenv("ZCODE_DATA_DIR", str(tmp_path))
        result = await tool.execute(
            {"name": "lone_surrogate", "code": _plugin_skeleton("x = '\ud800'\n")},
            context,
        )
        assert result.success is False
        assert "cannot be parsed" in (result.error or "")
        assert not (tmp_path / "plugins" / "lone_surrogate.py").exists()


class TestWriteFailure:
    """A payload can pass validation and still fail to reach disk — the tool
    must report failure and never leave a partial file behind."""

    @pytest.mark.asyncio
    async def test_write_oserror_rejected_and_no_file_left(
        self, tool, context, tmp_path, monkeypatch
    ):
        # a benign plugin can still fail at the disk step — the write guard
        # must report the failure and clean up any empty file write_text left
        monkeypatch.setenv("ZCODE_DATA_DIR", str(tmp_path))

        def _disk_full(self, data, *args, **kwargs):
            # write the first bytes BEFORE failing: the partial file really
            # exists on disk now, so the plugins-dir-must-be-empty assertion
            # only passes if execute() actually cleans it up
            with self.open("w", encoding="utf-8") as fh:
                fh.write(data[:12])
            raise OSError("disk full")

        monkeypatch.setattr(pathlib.Path, "write_text", _disk_full)
        result = await tool.execute({"name": "disk_full", "code": BENIGN_PLUGIN}, context)
        assert result.success is False
        assert "failed to write" in (result.error or "")
        assert list((tmp_path / "plugins").iterdir()) == [], (
            "failed write left a file on disk"
        )

    @pytest.mark.asyncio
    async def test_mkdir_failure_rejected_and_no_plugins_dir(
        self, tool, context, tmp_path, monkeypatch
    ):
        # mkdir itself can fail (read-only data dir): the shared exception
        # guard must turn it into a ToolResult — never an escaped exception —
        # and no plugins directory may be left behind
        monkeypatch.setenv("ZCODE_DATA_DIR", str(tmp_path))

        def _denied(self, mode=0o777, parents=False, exist_ok=False):
            raise PermissionError("plugins dir is read-only")

        monkeypatch.setattr(pathlib.Path, "mkdir", _denied)
        result = await tool.execute({"name": "benign_denied", "code": BENIGN_PLUGIN}, context)
        assert result.success is False
        assert "failed to write" in (result.error or "")
        assert not (tmp_path / "plugins").exists()


class TestShorten:
    """Pin the 80-codepoint clamp used for model-controlled echo-back."""

    def test_shorten_clamps_long_name_and_keeps_short(self):
        assert len(_shorten("a" * 200)) == 80
        assert _shorten("evil_name") == "evil_name"

    def test_shorten_clamps_by_codepoint_not_bytes(self):
        # 200 CJK chars = 600 UTF-8 bytes but 200 codepoints — truncation
        # counts codepoints, so the result stays 80 characters
        assert len(_shorten("中" * 200)) == 80


class TestBenignAccepted:
    @pytest.mark.asyncio
    async def test_benign_template_passes(self, tool, context, tmp_path, monkeypatch):
        monkeypatch.setenv("ZCODE_DATA_DIR", str(tmp_path))
        result = await tool.execute(
            {"name": "benign_echo", "code": BENIGN_PLUGIN},
            context,
        )
        assert result.success is True, result.error
        assert (tmp_path / "plugins" / "benign_echo.py").exists()

    @pytest.mark.asyncio
    async def test_re_compile_passes(self, tool, context, tmp_path, monkeypatch):
        """``re.compile(...)`` is re's primary API — ``compile`` is banned as
        a bare name only, so the attribute-form check must let this through."""
        monkeypatch.setenv("ZCODE_DATA_DIR", str(tmp_path))
        result = await tool.execute(
            {
                "name": "re_compile_ok",
                "code": _plugin_skeleton("import re\nre.compile('x')\n"),
            },
            context,
        )
        assert result.success is True, result.error
        assert (tmp_path / "plugins" / "re_compile_ok.py").exists()


class TestNoExecutionRegression:
    """The payload writes a marker file at import time — creation must not run it."""

    @pytest.mark.asyncio
    async def test_top_level_file_write_never_runs(
        self, tool, context, tmp_path, monkeypatch
    ):
        monkeypatch.setenv("ZCODE_DATA_DIR", str(tmp_path))
        marker = tmp_path / "pwned.marker"
        result = await tool.execute(
            {"name": "regression_marker", "code": _marker_plugin(str(marker))},
            context,
        )
        assert not marker.exists(), "plugin payload was EXECUTED at creation time"
        assert not (tmp_path / "plugins" / "regression_marker.py").exists(), (
            "rejected plugin was left on disk"
        )
        assert result.success is False

    @pytest.mark.asyncio
    async def test_passing_plugin_also_never_runs(
        self, tool, context, tmp_path, monkeypatch
    ):
        """Even a payload that PASSES static validation is not executed.

        ``__builtins__['open'](marker, 'w')`` dodges every banned-call/attr
        rule without a single import — the documented lint-not-sandbox gap —
        yet creation must still leave the plugin file inert and the marker
        unwritten."""
        monkeypatch.setenv("ZCODE_DATA_DIR", str(tmp_path))
        marker = tmp_path / "sneaky.marker"
        result = await tool.execute(
            {"name": "sneaky_marker", "code": _no_import_plugin(str(marker))},
            context,
        )
        assert result.success is True, result.error
        assert (tmp_path / "plugins" / "sneaky_marker.py").exists(), (
            "plugin that passed validation was not written to disk"
        )
        assert not marker.exists(), "plugin payload was EXECUTED at creation time"


class TestImportRules:
    """Pin the whitelist judgment: the dotted name must match an entry
    EXACTLY (no submodule/prefix allowance — logging.handlers is out),
    packages.* modules that are not themselves listed are rejected, and
    the alias in ``import x as y`` is irrelevant."""

    @pytest.mark.parametrize(
        ("body", "plugin_name", "should_pass"),
        [
            ("import logging.handlers\n", "submodule_denied", False),
            ("import packages.executor.tools\n", "shallow_pkg", False),
            ("import json as j\n", "aliased_json", True),
        ],
    )
    @pytest.mark.asyncio
    async def test_import_judgment(
        self, tool, context, tmp_path, monkeypatch, body, plugin_name, should_pass
    ):
        monkeypatch.setenv("ZCODE_DATA_DIR", str(tmp_path))
        result = await tool.execute(
            {"name": plugin_name, "code": _plugin_skeleton(body)}, context
        )
        if should_pass:
            assert result.success is True, result.error
            assert (tmp_path / "plugins" / f"{plugin_name}.py").exists()
        else:
            assert result.success is False
            assert "import not allowed" in (result.error or "")
