"""Tests for guarded HTTP — every hop of a download passes the SSRF guard."""

from __future__ import annotations

import httpx
import pytest

from packages.executor.tools import image_gen_tool
from packages.executor.tools.image_gen_tool import ImageGenTool
from packages.security.safe_http import (
    BlockedURLError,
    TooManyRedirectsError,
    get_guarded,
)

# IP literals only: validate_url resolves hostnames for real, so the tests
# must not depend on DNS or on the outside world.
PUBLIC = "https://8.8.8.8"
PRIVATE = "http://127.0.0.1:9/x"


class _FakeOrigin:
    """MockTransport handler that records every request it receives."""

    def __init__(self, handler):
        self._handler = handler
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self._handler(request)

    @property
    def paths(self) -> list[str]:
        return [request.url.path for request in self.requests]

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self)


# ── get_guarded ─────────────────────────────────────────────────────────────


class TestGetGuarded:
    def test_first_hop_to_private_address_sends_nothing(self):
        origin = _FakeOrigin(lambda request: httpx.Response(200))

        with pytest.raises(BlockedURLError):
            get_guarded(PRIVATE, timeout=1, transport=origin.transport())

        assert origin.requests == []

    def test_redirect_to_private_address_stops_before_second_hop(self):
        origin = _FakeOrigin(lambda request: httpx.Response(302, headers={"Location": PRIVATE}))

        with pytest.raises(BlockedURLError):
            get_guarded(PUBLIC + "/start", timeout=1, transport=origin.transport())

        assert origin.paths == ["/start"]

    def test_relative_location_to_private_address_stops_before_second_hop(self):
        # "//host/path" inherits the scheme of the public first hop — the
        # guard must see the resolved absolute URL, not the raw header.
        origin = _FakeOrigin(
            lambda request: httpx.Response(302, headers={"Location": "//127.0.0.1:9/x"})
        )

        with pytest.raises(BlockedURLError):
            get_guarded(PUBLIC + "/start", timeout=1, transport=origin.transport())

        assert origin.paths == ["/start"]

    def test_six_redirects_raise_too_many(self):
        origin = _FakeOrigin(
            lambda request: httpx.Response(302, headers={"Location": f"/hop{len(origin.requests)}"})
        )

        with pytest.raises(TooManyRedirectsError):
            get_guarded(PUBLIC + "/start", timeout=1, transport=origin.transport())

        # max_redirects (5) follow-ups plus the first request — never a 7th
        assert len(origin.requests) == 6

    def test_five_redirects_then_200_is_allowed(self):
        def handler(request):
            if len(origin.requests) <= 5:
                return httpx.Response(302, headers={"Location": f"/hop{len(origin.requests)}"})
            return httpx.Response(200, content=b"image")

        origin = _FakeOrigin(handler)

        response = get_guarded(PUBLIC + "/start", timeout=1, transport=origin.transport())

        assert response.status_code == 200
        assert len(origin.requests) == 6

    def test_plain_200_returns_the_response(self):
        origin = _FakeOrigin(lambda request: httpx.Response(200, content=b"image"))

        response = get_guarded(PUBLIC + "/img", timeout=1, transport=origin.transport())

        assert response.status_code == 200
        assert response.content == b"image"
        assert origin.paths == ["/img"]

    def test_redirect_to_public_address_returns_final_response(self):
        def handler(request):
            if request.url.path == "/start":
                return httpx.Response(302, headers={"Location": "/final"})
            return httpx.Response(200, content=b"image")

        origin = _FakeOrigin(handler)

        response = get_guarded(PUBLIC + "/start", timeout=1, transport=origin.transport())

        assert response.status_code == 200
        assert response.content == b"image"
        assert origin.paths == ["/start", "/final"]

    def test_redirect_without_location_is_returned_as_is(self):
        origin = _FakeOrigin(lambda request: httpx.Response(302))

        response = get_guarded(PUBLIC + "/start", timeout=1, transport=origin.transport())

        assert response.status_code == 302
        assert len(origin.requests) == 1

    def test_non_redirect_status_is_returned_as_is(self):
        origin = _FakeOrigin(lambda request: httpx.Response(404))

        response = get_guarded(PUBLIC + "/missing", timeout=1, transport=origin.transport())

        assert response.status_code == 404

    def test_location_with_userinfo_is_blocked_before_the_second_hop(self):
        # 8.8.8.8 is public, but user:pass@host is rejected outright — the
        # guard must judge the resolved next URL, not just its host.
        origin = _FakeOrigin(
            lambda request: httpx.Response(302, headers={"Location": "http://u:p@8.8.8.8/x"})
        )

        with pytest.raises(BlockedURLError):
            get_guarded(PUBLIC + "/start", timeout=1, transport=origin.transport())

        assert origin.paths == ["/start"]

    @pytest.mark.parametrize("status", [301, 303, 307, 308])
    def test_public_to_public_redirect_is_followed_for_every_status(self, status):
        def handler(request):
            if request.url.path == "/start":
                return httpx.Response(status, headers={"Location": "/final"})
            return httpx.Response(200, content=b"image")

        origin = _FakeOrigin(handler)

        response = get_guarded(PUBLIC + "/start", timeout=1, transport=origin.transport())

        assert response.status_code == 200
        assert response.content == b"image"
        assert origin.paths == ["/start", "/final"]

    def test_location_with_non_http_scheme_is_blocked(self):
        origin = _FakeOrigin(
            lambda request: httpx.Response(302, headers={"Location": "ftp://8.8.8.8/x"})
        )

        with pytest.raises(BlockedURLError):
            get_guarded(PUBLIC + "/start", timeout=1, transport=origin.transport())

        assert origin.paths == ["/start"]

    def test_relative_location_resolves_against_the_current_url(self):
        def handler(request):
            if request.url.path == "/a/start":
                return httpx.Response(302, headers={"Location": "../b"})
            return httpx.Response(200, content=b"image")

        origin = _FakeOrigin(handler)

        response = get_guarded(PUBLIC + "/a/start", timeout=1, transport=origin.transport())

        assert response.status_code == 200
        assert [str(request.url) for request in origin.requests] == [
            PUBLIC + "/a/start", PUBLIC + "/b",
        ]


# ── image.generate download ─────────────────────────────────────────────────


class TestImageGenDownloadGuard:
    """image.generate downloads a URL taken from the upstream response body."""

    _IMAGE_URL = PUBLIC + "/out.png"

    @pytest.fixture(autouse=True)
    def _fake_upstream(self, monkeypatch):
        monkeypatch.setenv("ZHIPUAI_API_KEY", "test-key")
        monkeypatch.setattr(
            httpx,
            "post",
            lambda *args, **kwargs: httpx.Response(200, json={"data": [{"url": self._IMAGE_URL}]}),
        )

    @pytest.mark.asyncio
    async def test_blocked_download_fails_the_tool(self, monkeypatch):
        def guarded(url, *, timeout, **kwargs):
            raise BlockedURLError("Blocked hostname: 127.0.0.1")

        monkeypatch.setattr(image_gen_tool, "get_guarded", guarded)

        result = await ImageGenTool().execute({"prompt": "a cat"}, None)

        assert result.success is False
        assert "SSRF" in result.error
        assert "blocked by SSRF guard" in result.error

    @pytest.mark.asyncio
    async def test_too_many_redirects_fails_the_tool(self, monkeypatch):
        def guarded(url, *, timeout, **kwargs):
            raise TooManyRedirectsError("too many redirects (>5)")

        monkeypatch.setattr(image_gen_tool, "get_guarded", guarded)

        result = await ImageGenTool().execute({"prompt": "a cat"}, None)

        assert result.success is False
        assert "SSRF" in result.error
        assert "blocked by SSRF guard" in result.error

    @pytest.mark.asyncio
    async def test_download_timeout_is_not_reported_as_a_cogview_timeout(self, monkeypatch):
        # ReadTimeout (a TimeoutException) raised by the download must be
        # attributed to the download, not to the 60s CogView API call.
        def guarded(url, *, timeout, **kwargs):
            raise httpx.ReadTimeout("read timed out")

        monkeypatch.setattr(image_gen_tool, "get_guarded", guarded)

        result = await ImageGenTool().execute({"prompt": "a cat"}, None)

        assert result.success is False
        assert "download" in result.error
        assert "CogView" not in result.error
        assert "30 seconds" in result.error

    @pytest.mark.asyncio
    async def test_download_connect_error_is_not_reported_as_a_zhipu_error(self, monkeypatch):
        def guarded(url, *, timeout, **kwargs):
            raise httpx.ConnectError("connection refused")

        monkeypatch.setattr(image_gen_tool, "get_guarded", guarded)

        result = await ImageGenTool().execute({"prompt": "a cat"}, None)

        assert result.success is False
        assert "image host" in result.error
        assert "ZhipuAI" not in result.error
        assert "CogView" not in result.error

    @pytest.mark.asyncio
    async def test_api_call_errors_keep_their_cogview_wording(self, monkeypatch):
        # The CogView leg is unchanged: its timeouts still read as CogView's.
        def post(*args, **kwargs):
            raise httpx.ReadTimeout("read timed out")

        monkeypatch.setattr(httpx, "post", post)

        result = await ImageGenTool().execute({"prompt": "a cat"}, None)

        assert result.success is False
        assert result.error == "CogView API timeout (60 seconds)"

    @pytest.mark.asyncio
    async def test_download_goes_through_the_guard(self, monkeypatch, tmp_path):
        monkeypatch.setenv("ZCODE_DATA_DIR", str(tmp_path))
        calls = []

        def guarded(url, *, timeout, **kwargs):
            calls.append((url, timeout))
            return httpx.Response(200, content=b"png-bytes")

        monkeypatch.setattr(image_gen_tool, "get_guarded", guarded)

        # ``success`` is deliberately not asserted here: this test only pins
        # the download call. The success branch (building the ``ToolResult``
        # included) is covered by tests/unit/test_tool_result_success_paths.py.
        await ImageGenTool().execute({"prompt": "a cat"}, None)

        assert calls == [(self._IMAGE_URL, 30)]
        written = list((tmp_path / "workspace" / "outputs").glob("*.png"))
        assert [path.read_bytes() for path in written] == [b"png-bytes"]
