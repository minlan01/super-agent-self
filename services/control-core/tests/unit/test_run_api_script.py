"""Tests for scripts/run_api.py（开发服务默认只绑本机；desktop 路由表须显式放行）.

脚本不在任何包里，按路径加载：import 时只做 sys.path.insert 和 import uvicorn，不会
启动服务（main() 只在 __main__ 下调用）。用 monkeypatch 把脚本模块里的 uvicorn 换成
只记参数的假对象，再按用例设置环境变量、直接调 main()，用 capsys 看 stderr。
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[2]  # services/control-core
_SCRIPT = _ROOT / "scripts" / "run_api.py"

_HOST_ENV = "ZCODE_API_HOST"
_PROFILE_ENV = "ZCODE_API_PROFILE"
_ALLOW_ENV = "ZCODE_ALLOW_UNGATED_DESKTOP"

_APP = "apps.api_server.main:app"


class _FakeUvicorn:
    """顶替脚本模块里的 uvicorn：run 只记参数，不真正起服务。"""

    def __init__(self) -> None:
        self.calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    def run(self, *args: object, **kwargs: object) -> None:
        self.calls.append((args, kwargs))

    @property
    def last(self) -> dict[str, object]:
        return self.calls[-1][1]


@pytest.fixture
def run_api(monkeypatch):
    """加载脚本，替换 uvicorn，清掉三个环境变量（各用例按需再设）。"""
    # 脚本 import 时会 sys.path.insert；先换成副本，用例结束后原样还原。
    monkeypatch.setattr(sys, "path", list(sys.path))
    for name in (_HOST_ENV, _PROFILE_ENV, _ALLOW_ENV):
        monkeypatch.delenv(name, raising=False)

    spec = importlib.util.spec_from_file_location("run_api", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    fake = _FakeUvicorn()
    monkeypatch.setattr(mod, "uvicorn", fake)
    return mod, fake


def test_host_defaults_to_loopback_when_unset(run_api):
    mod, fake = run_api

    mod.main()

    assert fake.calls == [((_APP,), {"host": "127.0.0.1", "port": 8000, "reload": True})]


def test_empty_host_env_is_treated_as_unset(run_api, monkeypatch):
    # 空值不能原样透传：host="" 不会被 uvicorn 当成 127.0.0.1。
    mod, fake = run_api
    monkeypatch.setenv(_HOST_ENV, "")

    mod.main()

    assert fake.last["host"] == "127.0.0.1"


def test_explicit_host_is_honoured(run_api, monkeypatch, capsys):
    # 完整路由表（profile 默认 full）下对外监听是允许的：不能出 desktop 那条警告。
    mod, fake = run_api
    monkeypatch.setenv(_HOST_ENV, "0.0.0.0")

    mod.main()

    assert fake.calls == [((_APP,), {"host": "0.0.0.0", "port": 8000, "reload": True})]
    assert capsys.readouterr().err == ""


def test_desktop_profile_without_opt_in_refuses_to_start(run_api, monkeypatch, capsys):
    mod, fake = run_api
    monkeypatch.setenv(_PROFILE_ENV, "desktop")

    with pytest.raises(SystemExit) as exc_info:
        mod.main()

    assert exc_info.value.code == 2
    assert fake.calls == []
    err = capsys.readouterr().err
    assert "desktop" in err
    assert "敏感接口" in err
    assert "ZCODE_ALLOW_UNGATED_DESKTOP=1" in err
    assert "127.0.0.1" in err


def test_desktop_profile_with_opt_in_starts_on_loopback(run_api, monkeypatch, capsys):
    mod, fake = run_api
    monkeypatch.setenv(_PROFILE_ENV, "desktop")
    monkeypatch.setenv(_ALLOW_ENV, "1")

    mod.main()

    assert fake.last["host"] == "127.0.0.1"
    assert fake.last["port"] == 8000
    assert capsys.readouterr().err == ""


def test_desktop_opt_in_on_non_loopback_host_warns(run_api, monkeypatch, capsys):
    # 放行不等于可以对外监听：照常启动，但 stderr 必须有醒目的警告。
    mod, fake = run_api
    monkeypatch.setenv(_PROFILE_ENV, "desktop")
    monkeypatch.setenv(_ALLOW_ENV, "1")
    monkeypatch.setenv(_HOST_ENV, "0.0.0.0")

    mod.main()

    assert fake.calls == [((_APP,), {"host": "0.0.0.0", "port": 8000, "reload": True})]
    err = capsys.readouterr().err
    assert "警告" in err
    assert "敏感接口" in err
    assert "sidecar token 门" in err
    assert "0.0.0.0" in err
    assert "127.0.0.1" in err


def test_desktop_opt_in_on_loopback_hosts_does_not_warn(run_api, monkeypatch, capsys):
    # 默认值和三种回环写法（大小写不敏感）都算只绑本机，不该出这条警告。
    mod, fake = run_api
    monkeypatch.setenv(_PROFILE_ENV, "desktop")
    monkeypatch.setenv(_ALLOW_ENV, "1")

    for host in (None, "127.0.0.1", "localhost", "::1", "LOCALHOST"):
        if host is None:
            monkeypatch.delenv(_HOST_ENV, raising=False)
        else:
            monkeypatch.setenv(_HOST_ENV, host)

        mod.main()

        assert fake.last["host"] == (host or "127.0.0.1")
        assert capsys.readouterr().err == ""


def test_allow_flag_must_be_exactly_one(run_api, monkeypatch):
    mod, fake = run_api
    monkeypatch.setenv(_PROFILE_ENV, "desktop")
    monkeypatch.setenv(_ALLOW_ENV, "true")

    with pytest.raises(SystemExit) as exc_info:
        mod.main()

    assert exc_info.value.code == 2
    assert fake.calls == []


def test_profile_is_normalised_before_the_check(run_api, monkeypatch):
    mod, fake = run_api
    monkeypatch.setenv(_PROFILE_ENV, " Desktop ")

    with pytest.raises(SystemExit) as exc_info:
        mod.main()

    assert exc_info.value.code == 2
    assert fake.calls == []


def test_full_profile_starts_normally(run_api, monkeypatch):
    mod, fake = run_api
    monkeypatch.setenv(_PROFILE_ENV, "full")

    mod.main()

    assert len(fake.calls) == 1
