"""Tests for stale-gated desktop input and WGC screenshot tools."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from packages.executor.tools.desktop_tools import (
    _SELECTOR_KEYS,
    DesktopClick,
    DesktopScreenshot,
    DesktopType,
    _desktop_click_check_fn,
)
from packages.platform.shared.contracts import Screenshot
from packages.platform.windows.desktop import CoordinateClickResult, DesktopActionResult
from packages.policy.unified_registry import tool_registry
from packages.protocol.schemas.enums import Classification


def _adapter(*, window_provider=None, screen_capture=None):  # type: ignore[no-untyped-def]
    adapter = MagicMock()
    adapter.window_provider.return_value = window_provider or MagicMock()
    adapter.screen_capture.return_value = screen_capture or MagicMock()
    return adapter


class TestDesktopClick:
    def test_name(self) -> None:
        assert DesktopClick().name == "desktop.click"

    @pytest.mark.asyncio
    async def test_requires_window_and_digest(self) -> None:
        result = await DesktopClick(adapter=_adapter()).execute({}, MagicMock())

        assert result.success is False
        assert "window_id" in result.error
        assert "expected_ui_digest" in result.error

    @pytest.mark.asyncio
    async def test_coordinate_click_is_disabled_without_explicit_approval(self) -> None:
        provider = MagicMock()
        provider.coordinate_click = AsyncMock()
        tool = DesktopClick(adapter=_adapter(window_provider=provider))

        result = await tool.execute(
            {
                "window_id": "win32:1",
                "expected_ui_digest": "digest",
                "x": 10,
                "y": 20,
            },
            MagicMock(),
        )

        assert result.success is False
        assert "explicit approval" in result.error
        provider.coordinate_click.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_semantic_uia_click(self) -> None:
        provider = MagicMock()
        provider.invoke = AsyncMock(
            return_value=DesktopActionResult(
                success=True,
                window_id="win32:1",
                action="invoke",
                pre_digest="digest",
                post_digest="new-digest",
            )
        )
        tool = DesktopClick(adapter=_adapter(window_provider=provider))

        result = await tool.execute(
            {
                "window_id": "win32:1",
                "expected_ui_digest": "digest",
                "automation_id": "save-button",
                "control_type": "Button",
            },
            MagicMock(),
        )

        assert result.success is True
        assert result.output["pre_digest"] == "digest"
        assert result.output["post_digest"] == "new-digest"
        provider.invoke.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_approved_coordinate_fallback(self) -> None:
        provider = MagicMock()
        provider.coordinate_click = AsyncMock(
            return_value=CoordinateClickResult(
                success=True,
                window_id="win32:1",
                pre_digest="digest",
                post_digest="new-digest",
                physical_coords=(10, 20),
                logical_coords=(10, 20),
                dpi=96,
                monitor_id="m1",
                error=None,
            )
        )
        tool = DesktopClick(adapter=_adapter(window_provider=provider))

        result = await tool.execute(
            {
                "window_id": "win32:1",
                "expected_ui_digest": "digest",
                "x": 10,
                "y": 20,
                "coordinate_fallback_approved": True,
            },
            MagicMock(),
        )

        assert result.success is True
        provider.coordinate_click.assert_awaited_once()


class TestDesktopClickCheckFn:
    """Parameter-shape gate for desktop.click (registered via check_fn=)."""

    def test_check_fn_registered(self) -> None:
        entry = tool_registry.get_tool("desktop.click")
        assert entry is not None
        assert entry.check_fn is _desktop_click_check_fn
        # stale-state gate: both identifiers are mandatory at the schema too
        assert entry.params_schema["required"] == ["window_id", "expected_ui_digest"]

    @pytest.mark.parametrize(
        "args",
        [
            {"window_id": "win32:1", "expected_ui_digest": "d", "automation_id": "save"},
            {
                "window_id": "win32:1",
                "expected_ui_digest": "d",
                "control_type": "Button",
            },
            {"window_id": "win32:1", "expected_ui_digest": "d", "name": "Save"},
            {
                "window_id": "win32:1",
                "expected_ui_digest": "d",
                "class_name": "Btn",
            },
            {
                "window_id": "w" * 200,
                "expected_ui_digest": "d" * 200,
                "name": "n" * 200,
            },
            {
                "window_id": "win32:1",
                "expected_ui_digest": "d",
                "x": 10,
                "y": 20,
                "coordinate_fallback_approved": True,
            },
        ],
    )
    def test_valid_args_pass(self, args) -> None:
        ok, why = _desktop_click_check_fn(args)
        assert ok is True, why

    @pytest.mark.parametrize("window_id", [None, "", "   ", 123, ["win32:1"]])
    def test_bad_window_id_rejected(self, window_id) -> None:
        ok, why = _desktop_click_check_fn(
            {"window_id": window_id, "expected_ui_digest": "d", "name": "Save"}
        )
        assert ok is False
        assert "window_id must be a non-empty string" in why

    @pytest.mark.parametrize("digest", [None, "", 42])
    def test_bad_expected_ui_digest_rejected(self, digest) -> None:
        ok, why = _desktop_click_check_fn(
            {"window_id": "win32:1", "expected_ui_digest": digest, "name": "Save"}
        )
        assert ok is False
        assert "expected_ui_digest must be a non-empty string" in why

    def test_coordinates_without_both_rejected(self) -> None:
        ok, why = _desktop_click_check_fn(
            {
                "window_id": "win32:1",
                "expected_ui_digest": "d",
                "x": 10,
                "coordinate_fallback_approved": True,
            }
        )
        assert ok is False
        assert "x and y must both be integers" in why

    @pytest.mark.parametrize(
        "coords",
        [{"x": "10", "y": 20}, {"x": 10, "y": 20.5}, {"x": True, "y": 20}],
    )
    def test_non_integer_coordinates_rejected(self, coords) -> None:
        ok, why = _desktop_click_check_fn(
            {
                "window_id": "win32:1",
                "expected_ui_digest": "d",
                **coords,
                "coordinate_fallback_approved": True,
            }
        )
        assert ok is False
        assert "x and y must both be integers" in why

    @pytest.mark.parametrize("approval", ["true", 1])
    def test_truthy_but_not_boolean_approval_rejected(self, approval) -> None:
        # strict ``is True`` on both sides — a truthy string/number is not
        # an explicit approval
        ok, why = _desktop_click_check_fn(
            {
                "window_id": "win32:1",
                "expected_ui_digest": "d",
                "x": 10,
                "y": 20,
                "coordinate_fallback_approved": approval,
            }
        )
        assert ok is False
        assert "explicit approval" in why

    @pytest.mark.asyncio
    async def test_string_approval_is_not_explicit_approval(self) -> None:
        provider = MagicMock()
        provider.coordinate_click = AsyncMock()
        tool = DesktopClick(adapter=_adapter(window_provider=provider))

        result = await tool.execute(
            {
                "window_id": "win32:1",
                "expected_ui_digest": "digest",
                "x": 10,
                "y": 20,
                "coordinate_fallback_approved": "true",
            },
            MagicMock(),
        )

        assert result.success is False
        assert "explicit approval" in result.error
        provider.coordinate_click.assert_not_awaited()

    def test_coordinates_without_approval_rejected(self) -> None:
        ok, why = _desktop_click_check_fn(
            {"window_id": "win32:1", "expected_ui_digest": "d", "x": 10, "y": 20}
        )
        assert ok is False
        assert "coordinate fallback requires explicit approval" in why

    def test_no_coordinates_no_selector_rejected(self) -> None:
        ok, why = _desktop_click_check_fn(
            {"window_id": "win32:1", "expected_ui_digest": "d"}
        )
        assert ok is False
        assert "at least one semantic UIA selector" in why

    def test_too_long_string_rejected(self) -> None:
        # non-``name`` strings stay at the 200-char cap
        ok, why = _desktop_click_check_fn(
            {
                "window_id": "win32:1",
                "expected_ui_digest": "d",
                "automation_id": "a" * 201,
            }
        )
        assert ok is False
        assert "automation_id is too long (max 200 characters)" in why

    def test_name_gets_wider_500_char_cap(self) -> None:
        # UIA ``name`` mirrors element titles (browser tab captions) and gets
        # the same 500-char cap as desktop.type's text (_MAX_TEXT_LENGTH)
        ok, why = _desktop_click_check_fn(
            {"window_id": "win32:1", "expected_ui_digest": "d", "name": "n" * 201}
        )
        assert ok is True, why
        ok, why = _desktop_click_check_fn(
            {"window_id": "win32:1", "expected_ui_digest": "d", "name": "n" * 501}
        )
        assert ok is False
        assert "name is too long (max 500 characters)" in why

    def test_too_long_window_id_rejected(self) -> None:
        ok, why = _desktop_click_check_fn(
            {"window_id": "w" * 201, "expected_ui_digest": "d", "name": "Save"}
        )
        assert ok is False
        assert "window_id is too long (max 200 characters)" in why

    def test_normalized_non_string_selector_over_cap_rejected(self) -> None:
        # _selectors() str()s non-string selectors before execute() uses
        # them — the cap must judge the normalized value, not the raw arg
        ok, why = _desktop_click_check_fn(
            {
                "window_id": "win32:1",
                "expected_ui_digest": "d",
                "automation_id": ["a"] * 120,  # str() -> ~600 chars
            }
        )
        assert ok is False
        assert "automation_id is too long (max 200 characters)" in why

    def test_schema_properties_pinned_to_selector_keys(self) -> None:
        # the schema hard-codes the four selector keys — pin it to the
        # module constant so the two cannot drift apart silently
        schema = tool_registry.get_tool("desktop.click").params_schema
        assert set(schema["properties"]) == {
            "window_id",
            "expected_ui_digest",
            "x",
            "y",
            "coordinate_fallback_approved",
        } | set(_SELECTOR_KEYS)


class TestDesktopType:
    def test_name(self) -> None:
        assert DesktopType().name == "desktop.type"

    @pytest.mark.asyncio
    async def test_requires_semantic_target(self) -> None:
        result = await DesktopType(adapter=_adapter()).execute(
            {"text": "hello", "window_id": "win32:1", "expected_ui_digest": "digest"},
            MagicMock(),
        )

        assert result.success is False
        assert "semantic UIA selector" in result.error

    @pytest.mark.asyncio
    async def test_text_too_long(self) -> None:
        result = await DesktopType(adapter=_adapter()).execute(
            {
                "text": "a" * 501,
                "window_id": "win32:1",
                "expected_ui_digest": "digest",
                "automation_id": "input",
            },
            MagicMock(),
        )

        assert result.success is False
        assert "too long" in result.error.lower()

    @pytest.mark.asyncio
    async def test_type_uses_uia_value_pattern(self) -> None:
        provider = MagicMock()
        provider.set_text = AsyncMock(
            return_value=DesktopActionResult(
                success=True,
                window_id="win32:1",
                action="set_value",
                pre_digest="digest",
                post_digest="new-digest",
            )
        )
        tool = DesktopType(adapter=_adapter(window_provider=provider))

        result = await tool.execute(
            {
                "text": "Hello World",
                "window_id": "win32:1",
                "expected_ui_digest": "digest",
                "automation_id": "input",
                "control_type": "Edit",
            },
            MagicMock(),
        )

        assert result.success is True
        assert result.output["chars"] == 11
        provider.set_text.assert_awaited_once()


class TestDesktopScreenshot:
    def test_name(self) -> None:
        assert DesktopScreenshot().name == "desktop.screenshot"

    @pytest.mark.asyncio
    async def test_screenshot_is_workspace_relative_and_confidential(self, tmp_path) -> None:
        capture = MagicMock()
        capture.grab = AsyncMock(
            return_value=Screenshot(
                data=b"\x89PNG\r\n\x1a\ncontent",
                mime_type="image/png",
                width=640,
                height=480,
                taken_at=datetime.now(UTC),
            )
        )
        tool = DesktopScreenshot(adapter=_adapter(screen_capture=capture))

        result = await tool.execute(
            {"window_id": "win32:1"},
            MagicMock(workspace_root=str(tmp_path)),
        )

        assert result.success is True
        assert len(result.artifacts) == 1
        assert not result.artifacts[0].startswith(str(tmp_path))
        assert result.output["artifact"]["classification"] == Classification.CONFIDENTIAL.value
        assert (tmp_path / result.artifacts[0]).read_bytes().startswith(b"\x89PNG")
        capture.grab.assert_awaited_once_with(window_id="win32:1")

    @pytest.mark.asyncio
    async def test_capture_failure_does_not_create_artifact(self, tmp_path) -> None:
        capture = MagicMock()
        capture.grab = AsyncMock(side_effect=PermissionError("capture denied"))
        tool = DesktopScreenshot(adapter=_adapter(screen_capture=capture))

        result = await tool.execute({}, MagicMock(workspace_root=str(tmp_path)))

        assert result.success is False
        assert result.artifacts == []
        assert not (tmp_path / "screenshots").exists()
