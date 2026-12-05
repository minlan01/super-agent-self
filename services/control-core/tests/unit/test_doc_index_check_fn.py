"""Tests for doc.index check_fn — path shape validation (UNC / control chars)."""

import os

os.environ["TESTING"] = "1"

import pytest

from packages.executor.tools.doc_index_tool import _doc_index_check_fn
from packages.policy.unified_registry import tool_registry


@pytest.mark.unit
class TestDocIndexCheckFn:
    def test_check_fn_registered(self):
        entry = tool_registry.get_tool("doc.index")
        assert entry is not None
        assert entry.check_fn is _doc_index_check_fn

    @pytest.mark.parametrize(
        "path",
        [
            "docs",
            "docs/sub",
            # absolute paths are legitimate — workspace roots are absolute
            "D:/agent/workspace/docs",
            "C:\\Users\\me\\Documents",
            "my docs (2026)",
            "文档",
            "a" * 1024,
        ],
    )
    def test_valid_paths_pass(self, path):
        ok, why = _doc_index_check_fn({"path": path})
        assert ok is True, why

    @pytest.mark.parametrize("path", [123, None, ["docs"]])
    def test_non_string_rejected(self, path):
        ok, why = _doc_index_check_fn({"path": path})
        assert ok is False
        assert "path must be a string" in why

    def test_missing_path_rejected(self):
        # a missing path reads as None — same message shape as software.install
        ok, why = _doc_index_check_fn({})
        assert ok is False
        assert "path must be a string" in why

    def test_empty_path_rejected(self):
        ok, why = _doc_index_check_fn({"path": ""})
        assert ok is False
        assert "path is required" in why

    def test_whitespace_only_path_rejected(self):
        ok, why = _doc_index_check_fn({"path": "   "})
        assert ok is False
        assert "path is required" in why

    def test_too_long_path_rejected(self):
        ok, why = _doc_index_check_fn({"path": "a" * 1025})
        assert ok is False
        assert "too long" in why

    def test_backslash_unc_rejected(self):
        ok, why = _doc_index_check_fn({"path": "\\\\server\\share\\docs"})
        assert ok is False
        assert "UNC" in why

    def test_forward_slash_unc_rejected(self):
        ok, why = _doc_index_check_fn({"path": "//server/share/docs"})
        assert ok is False
        assert "UNC" in why

    @pytest.mark.parametrize(
        "path",
        [
            "docs\x00trick",
            "docs\nmore",
            "docs\tmore",
            "docs\x7f",
            "docs\x85",  # C1 range (0x80-0x9F), e.g. U+0085 NEL
        ],
    )
    def test_control_characters_rejected(self, path):
        ok, why = _doc_index_check_fn({"path": path})
        assert ok is False
        assert "control characters" in why
