"""Tests for SoftwareInstallTool check_fn — app display-name validation."""

import os

os.environ["TESTING"] = "1"

import pytest

from packages.executor.tools.software_tools import (
    _normalize_app,
    _software_install_check_fn,
)


class TestSoftwareInstallCheckFn:
    @pytest.mark.parametrize(
        "app",
        [
            "QQ",
            "Tencent.QQ",
            "Visual Studio Code",
            "7-Zip",
            # Real winget display names / ids the old allow-list used to reject.
            "Notepad++",
            "Microsoft.VCRedist.2015+.x64",
            "Foo (x64)",
            "O'Reilly Tool",
            "Microsoft Visual C++ 2015-2022 Redistributable (x64) - 14.44",
            "a" * 200,
        ],
    )
    def test_valid_names_pass(self, app):
        ok, why = _software_install_check_fn({"app": app})
        assert ok is True, why

    def test_option_like_rejected(self):
        ok, why = _software_install_check_fn({"app": "-s winget"})
        assert ok is False
        assert "'-'" in why

    def test_empty_rejected(self):
        ok, why = _software_install_check_fn({"app": ""})
        assert ok is False
        assert "required" in why

    def test_whitespace_only_rejected(self):
        ok, why = _software_install_check_fn({"app": "   "})
        assert ok is False
        assert "required" in why

    def test_too_long_rejected(self):
        ok, why = _software_install_check_fn({"app": "a" * 201})
        assert ok is False
        assert "too long" in why

    def test_semicolon_rejected(self):
        ok, why = _software_install_check_fn({"app": "a;b"})
        assert ok is False
        assert "forbidden characters" in why

    def test_double_quote_rejected(self):
        ok, why = _software_install_check_fn({"app": 'My "App"'})
        assert ok is False
        assert "forbidden characters" in why

    def test_newline_rejected(self):
        ok, why = _software_install_check_fn({"app": "App\nName"})
        assert ok is False
        assert "control or invisible characters" in why

    @pytest.mark.parametrize("app", [123, None, ["QQ"]])
    def test_non_string_rejected(self, app):
        ok, why = _software_install_check_fn({"app": app})
        assert ok is False
        assert "app must be a string" in why

    def test_tab_rejected(self):
        # a lone tab strips down to the empty name via _normalize_app —
        # rejected by the required rule, before the printable rule applies
        ok, why = _software_install_check_fn({"app": "\t"})
        assert ok is False
        assert "required" in why

    @pytest.mark.parametrize(
        "app",
        [
            "\x7f",
            "\u202e",  # right-to-left override
            "\u200b",  # zero-width space
            "\ufeff",  # byte-order mark
        ],
    )
    def test_control_or_invisible_rejected(self, app):
        ok, why = _software_install_check_fn({"app": app})
        assert ok is False
        assert "control or invisible characters" in why

    def test_ideographic_space_normalized(self):
        # U+3000 (full-width space) is ordinary in Japanese display names but
        # isprintable() rejects it — _normalize_app turns it into a plain
        # space first, so the name survives
        ok, why = _software_install_check_fn({"app": "VS\u3000Code"})
        assert ok is True, why
        assert _normalize_app({"app": "VS\u3000Code"}) == "VS Code"

    def test_no_break_space_normalized(self):
        # U+00A0: same isprintable() trap, same normalization
        ok, why = _software_install_check_fn({"app": "\xa0Notepad++"})
        assert ok is True, why
        assert _normalize_app({"app": "\xa0Notepad++"}) == "Notepad++"
