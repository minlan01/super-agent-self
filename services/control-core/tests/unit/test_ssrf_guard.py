"""Tests for SSRF Guard — URL validation against internal network access."""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from urllib.parse import urlparse

import pytest

from packages.policy.ssrf_guard import (
    _is_blocked_hostname,
    _is_private_ip,
    _normalize_host,
    _parse_host_ip,
    is_internal_ip,
    validate_url,
    validate_url_fast,
)


class TestPrivateIPDetection:
    def test_loopback_ipv4(self):
        assert _is_private_ip("127.0.0.1") is True

    def test_loopback_ipv6(self):
        assert _is_private_ip("::1") is True

    def test_class_a_private(self):
        assert _is_private_ip("10.0.0.1") is True

    def test_class_b_private(self):
        assert _is_private_ip("172.16.0.1") is True

    def test_class_c_private(self):
        assert _is_private_ip("192.168.1.1") is True

    def test_link_local(self):
        assert _is_private_ip("169.254.1.1") is True

    def test_cloud_metadata(self):
        assert _is_private_ip("169.254.169.254") is True

    def test_public_ip(self):
        assert _is_private_ip("8.8.8.8") is False

    def test_another_public_ip(self):
        assert _is_private_ip("1.1.1.1") is False

    def test_invalid_ip(self):
        # fail-closed: an unparseable address is never treated as public
        assert _is_private_ip("not-an-ip") is True

    def test_ipv6_unique_local(self):
        assert _is_private_ip("fc00::1") is True

    def test_ipv6_link_local(self):
        assert _is_private_ip("fe80::1") is True


class TestBlockedHostname:
    def test_localhost(self):
        assert _is_blocked_hostname("localhost") is True

    def test_localhost_localdomain(self):
        assert _is_blocked_hostname("localhost.localdomain") is True

    def test_local_suffix(self):
        assert _is_blocked_hostname("myhost.local") is True

    def test_internal_suffix(self):
        assert _is_blocked_hostname("myhost.internal") is True

    def test_onion_suffix(self):
        assert _is_blocked_hostname("example.onion") is True

    def test_normal_hostname(self):
        assert _is_blocked_hostname("example.com") is False

    def test_ip_hostname_private(self):
        assert _is_blocked_hostname("192.168.1.1") is True

    def test_ip_hostname_public(self):
        assert _is_blocked_hostname("8.8.8.8") is False


class TestValidateUrlFast:
    def test_http_allowed(self):
        ok, reason = validate_url_fast("http://example.com/path")
        assert ok is True
        assert reason == "ok"

    def test_https_allowed(self):
        ok, reason = validate_url_fast("https://example.com/path")
        assert ok is True
        assert reason == "ok"

    def test_ftp_blocked(self):
        ok, reason = validate_url_fast("ftp://example.com/file")
        assert ok is False
        assert "Blocked scheme" in reason

    def test_file_scheme_blocked(self):
        ok, reason = validate_url_fast("file:///etc/passwd")
        assert ok is False

    def test_localhost_blocked(self):
        ok, reason = validate_url_fast("http://localhost:8080/api")
        assert ok is False
        assert "Blocked hostname" in reason

    def test_127_ip_blocked(self):
        ok, reason = validate_url_fast("http://127.0.0.1:8080/api")
        assert ok is False

    def test_private_ip_blocked(self):
        ok, reason = validate_url_fast("http://192.168.1.1/admin")
        assert ok is False

    def test_10_ip_blocked(self):
        ok, reason = validate_url_fast("http://10.0.0.1/internal")
        assert ok is False

    def test_cloud_metadata_blocked(self):
        ok, reason = validate_url_fast("http://169.254.169.254/latest/meta-data/")
        assert ok is False

    def test_public_domain_allowed(self):
        ok, reason = validate_url_fast("https://api.openai.com/v1/chat")
        assert ok is True

    def test_no_hostname_blocked(self):
        ok, reason = validate_url_fast("http:///path")
        assert ok is False

    def test_internal_suffix_blocked(self):
        ok, reason = validate_url_fast("https://myhost.internal/api")
        assert ok is False

    def test_local_suffix_blocked(self):
        ok, reason = validate_url_fast("https://myhost.local/api")
        assert ok is False


class TestValidateUrlWithDNS:
    def test_public_domain_ok(self):
        ok, reason = validate_url("https://example.com", resolve_dns=False)
        assert ok is True

    def test_localhost_blocked_without_dns(self):
        ok, reason = validate_url("http://localhost:8080", resolve_dns=True)
        assert ok is False


# ---------------------------------------------------------------------------
# W1: bypass-sample matrix — encoded / aliased forms of internal addresses
# ---------------------------------------------------------------------------

_BYPASS_SAMPLES = [
    "http://172.16.0.1/",
    "http://172.31.255.254/",
    "http://169.254.169.254/latest/meta-data/",
    "http://0.0.0.0/",
    "http://[::1]:8080/",
    "http://[::ffff:127.0.0.1]/",
    "HTTP://192.168.1.1/",
    "http://LOCALHOST/",
    "http://192.168.1.1?x=1",
    "http://192.168.1.1#f",
    "http://user@192.168.1.1/",
    "http://2130706433/",
    "http://127.1/",
    "http://0x7f000001/",
    "http://0177.0.0.1/",
    "ftp://example.com/",
    "http://[::ffff:7f00:1]/",
]

_NUMERIC_LOOPBACK = [
    "http://2130706433/",
    "http://127.1/",
    "http://0x7f000001/",
    "http://0177.0.0.1/",
]


def _fake_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    """Resolve every hostname to a public IPv4 (93.184.216.34) — no network."""
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port or 0))]


class TestBypassMatrix:
    @pytest.mark.parametrize("url", _BYPASS_SAMPLES)
    def test_rejected_with_reason(self, url):
        ok, reason = validate_url_fast(url)
        assert ok is False, f"must reject {url!r}"
        assert reason, f"must carry a reason for {url!r}"

    def test_userinfo_rejected_with_reason(self):
        ok, reason = validate_url_fast("http://user@192.168.1.1/")
        assert ok is False
        assert "userinfo" in reason.lower()

    def test_ftp_scheme_rejected_with_reason(self):
        ok, reason = validate_url_fast("ftp://example.com/")
        assert ok is False
        assert "Blocked scheme" in reason

    @pytest.mark.parametrize("url", _NUMERIC_LOOPBACK)
    def test_numeric_loopback_decoded_in_reason(self, url):
        ok, reason = validate_url_fast(url)
        assert ok is False
        assert "127.0.0.1" in reason, reason


class TestAllowSamples:
    def test_public_urls_allowed_with_dns_mock(self, monkeypatch):
        monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo)
        for url in ("https://example.com/", "http://8.8.8.8/", "https://api.openai.com/v1"):
            ok, reason = validate_url(url)
            assert ok is True, (url, reason)

    def test_dns_resolving_to_private_blocked(self, monkeypatch):
        def fake(host, port, family=0, type=0):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", port or 0))]

        monkeypatch.setattr(socket, "getaddrinfo", fake)
        ok, reason = validate_url("https://internal.example.com/")
        assert ok is False
        assert "Resolved to private IP" in reason

    def test_dns_resolving_to_mapped_ipv6_loopback_blocked(self, monkeypatch):
        def fake(host, port, family=0, type=0):
            return [
                (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::ffff:127.0.0.1", 0, 0, 0)),
            ]

        monkeypatch.setattr(socket, "getaddrinfo", fake)
        ok, reason = validate_url("https://v6.example.com/")
        assert ok is False
        assert "Resolved to private IP" in reason


# ---------------------------------------------------------------------------
# W1: policy layer — guard applies to every category, not only browser
# ---------------------------------------------------------------------------


class _StubTool:
    def __init__(self, name="web.extract", category="web", risk_level="low"):
        self.name = name
        self.category = category
        self.risk_level = risk_level
        self.enabled = True
        self.check_fn = None


class _StubRegistry:
    def __init__(self, tool):
        self._tool = tool

    def get_tool(self, name):
        return self._tool if name == self._tool.name else None

    def is_available_for_edition(self, name, edition):
        return True


class _StubIssuer:
    def issue(self, task_id, step_id, tool_name, args):
        return "stub-token"


class TestPolicyLayerGuard:
    def _engine(self, category: str = "web", name: str = "web.extract"):
        from packages.policy.policy_engine import PolicyEngine

        return PolicyEngine(
            _StubRegistry(_StubTool(name=name, category=category)),
            _StubIssuer(),
            config_path="configs/policy-w1-nonexistent.yaml",
        )

    def test_web_tool_encoded_loopback_url_rejected(self):
        result = self._engine("web").check(
            "task-1", "step-1", "web.extract", {"url": "http://2130706433/"},
        )
        assert result.allowed is False
        assert "blocked by SSRF guard" in result.reason

    def test_non_web_non_browser_category_url_rejected(self):
        result = self._engine("file", name="file.fetch").check(
            "task-1", "step-1", "file.fetch", {"url": "http://169.254.169.254/"},
        )
        assert result.allowed is False
        assert "blocked by SSRF guard" in result.reason

    def test_safe_public_url_allowed(self):
        result = self._engine("web").check(
            "task-1", "step-1", "web.extract", {"url": "https://example.com/page"},
        )
        assert result.allowed is True
        assert result.token is not None


# ---------------------------------------------------------------------------
# W1: web.extract — redirects validated hop-by-hop
# ---------------------------------------------------------------------------


class _FakeResponse:
    def __init__(self, status_code, headers, url, text=""):
        self.status_code = status_code
        self.headers = headers
        self.url = url
        self.text = text
        self.content = text.encode()


class _FakeAsyncClient:
    requests: list = []
    responses: list = []

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def get(self, url):
        type(self).requests.append(str(url))
        return type(self).responses.pop(0)


class TestWebExtractRedirectGuard:
    def test_redirect_to_loopback_rejected_without_second_request(self, monkeypatch):
        import packages.executor.tools.web_extract_tool as wet
        from packages.executor.tools.base import ExecutionContext

        _FakeAsyncClient.requests = []
        _FakeAsyncClient.responses = [
            _FakeResponse(302, {"location": "http://127.0.0.1/"}, "https://93.184.216.34/"),
        ]
        monkeypatch.setattr(wet.httpx, "AsyncClient", _FakeAsyncClient)
        monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo)

        tool = wet.WebExtractTool()
        result = asyncio.run(tool.execute(
            {"url": "https://example.com/"},
            ExecutionContext(task_id="t1", step_id="s1"),
        ))

        assert result.success is False
        assert "Redirect blocked by SSRF guard" in result.error
        assert len(_FakeAsyncClient.requests) == 1  # loopback target never requested


# ---------------------------------------------------------------------------
# W2: hostname normalization — trailing dots, fullwidth dots, %-encoding,
# NAT64 prefixes
# ---------------------------------------------------------------------------


class TestHostNormalization:
    @pytest.mark.parametrize("url", [
        "http://127.0.0.1./",                   # trailing dot defeats inet_aton
        "http://127。0。0。1/",                  # ideographic full stop (U+3002)
        "http://127.0.0.1%00.example.com/",     # NUL percent-escape
        "http://%31%32%37.0.0.1/",              # percent-encoded digits ('%' refused)
        "http://%25%31%25%32%25%37.0.0.1/",     # double percent-encoding ('%' refused)
        "http://[64:ff9b::7f00:1]/",            # NAT64 well-known prefix -> 127.0.0.1
        "http://[64:ff9b::a00:1]/",             # NAT64 well-known prefix -> 10.0.0.1
    ])
    def test_must_reject(self, url):
        ok, reason = validate_url_fast(url)
        assert ok is False, f"must reject {url!r}"
        assert reason, f"must carry a reason for {url!r}"

    @pytest.mark.parametrize("url", [
        "https://example.com./",     # trailing root dot folds to example.com
        "https://EXAMPLE.com",       # urlparse case folding untouched
        "https://8.8.8.8",           # plain public IPv4 literal
        "https://例え.jp/",           # IDN -> xn--r8jz45g.jp (public)
    ])
    def test_must_allow(self, url):
        ok, reason = validate_url_fast(url)
        assert ok is True, f"must allow {url!r}: {reason}"
        assert reason == "ok"

    def test_many_trailing_dots_normalize_to_public_host(self):
        # rstrip(".") folds example.com.... to example.com (public) — the
        # host is non-empty after stripping, so it is allowed.
        ok, reason = validate_url_fast("http://example.com..../")
        assert ok is True, reason

    def test_loopback_with_many_trailing_dots_blocked(self):
        # Same normalization must not re-open case (a) with extra dots.
        ok, reason = validate_url_fast("http://127.0.0.1..../")
        assert ok is False
        assert "Blocked hostname" in reason


# ---------------------------------------------------------------------------
# W2: illegal hostname characters in the host must be rejected — '@', '/',
# '\' smuggled in via percent-escapes (refused for the '%' itself, see
# TestPercentInHostRejected) and embedded spaces; underscores, IPv6
# literals, punycode IDNs and trailing root dots must keep passing.
# ---------------------------------------------------------------------------


class TestIllegalHostnameCharacters:
    @pytest.mark.parametrize("url", [
        "http://%40127.0.0.1/",              # '@' smuggled in via percent-escape
        "http://127.0.0.1%2f.example.com/",  # '/' smuggled in via percent-escape
        "http://%5c127.0.0.1/",              # '\' smuggled in via percent-escape
        "http://exa mple.com/",              # embedded space in host
    ])
    def test_must_reject(self, url):
        ok, reason = validate_url_fast(url)
        assert ok is False, f"must reject {url!r}"
        assert reason, f"must carry a reason for {url!r}"

    @pytest.mark.parametrize("url", [
        "https://_dmarc.example.com/",       # underscore labels are real domains
        "https://[2606:4700:4700::1111]/",   # public IPv6 literal
        "https://xn--r8jz45g.jp/",           # punycode IDN (public)
        "https://8.8.8.8./",                 # public IPv4 with trailing root dot
    ])
    def test_must_allow(self, url):
        ok, reason = validate_url_fast(url)
        assert ok is True, f"must allow {url!r}: {reason}"
        assert reason == "ok"


# ---------------------------------------------------------------------------
# A percent-escape in the host has no safe consistent reading: httpx hands
# the raw, undecoded name to getaddrinfo while browser-style clients decode
# it first, so the guard refuses such hosts outright instead of decoding.
# ---------------------------------------------------------------------------

_PERCENT_IN_HOST_URLS = [
    "http://127%2e0%2e0%2e1/",
    "http://127%2e0%2e0%2e1%2eexample.com/",
    "http://a%2eb.example.com/",
    "http://example.com%2e/",
    "http://127.0.0.1%252e0.0.1/",
    "http://example.com%2fpath",
    "http://127.0.0.1%2eexample.com/",
    "http://example.com%00/",
    "http://100.100.100.200%2e/",
    "http://[fe80::1%25eth0]/",
]


class TestPercentInHostRejected:
    @pytest.mark.parametrize("url", _PERCENT_IN_HOST_URLS)
    def test_rejected_by_fast_path(self, url):
        ok, reason = validate_url_fast(url)
        assert ok is False, f"must reject {url!r}"
        assert "Blocked hostname" in reason, reason

    @pytest.mark.parametrize("url", _PERCENT_IN_HOST_URLS)
    def test_normalize_host_raises(self, url):
        host = urlparse(url).hostname
        assert "%" in host, url
        with pytest.raises(ValueError, match="percent escape"):
            _normalize_host(host)


# ---------------------------------------------------------------------------
# W3: carrier-grade NAT 100.64.0.0/10, httpx-aligned IDNA encoding,
# fail-closed on unparseable addresses, non-global catch-all
# ---------------------------------------------------------------------------

# Alibaba Cloud metadata (100.100.100.200) and the Tailscale local API
# (100.100.100.100) sit in RFC 6598 space, which the stdlib does not flag.
_CGNAT_BLOCKED_URLS = [
    "http://100.100.100.200/latest/meta-data/",
    "http://100.100.100.100/localapi/v0/status",
    "http://100.64.0.1/",
    "http://100.127.255.254/",
    "http://[::ffff:100.100.100.200]/",   # IPv4-mapped wrapper
    "http://[::ffff:6464:64c8]/",         # IPv4-mapped, hex form
    "http://[2002:6464:64c8::]/",         # 6to4 wrapper
]

_CGNAT_ALLOWED_URLS = [
    "http://100.63.255.254/",   # last address below the /10
    "http://100.128.0.1/",      # first address above the /10
]


class TestCarrierGradeNat:
    @pytest.mark.parametrize("ip", [
        "100.100.100.200", "100.64.0.1", "100.127.255.254",
        "::ffff:100.100.100.200", "2002:6464:64c8::",
    ])
    def test_range_and_wrappers_are_private(self, ip):
        assert _is_private_ip(ip) is True

    @pytest.mark.parametrize("ip", ["100.63.255.254", "100.128.0.1"])
    def test_neighbours_outside_range_stay_public(self, ip):
        assert _is_private_ip(ip) is False

    @pytest.mark.parametrize("url", _CGNAT_BLOCKED_URLS)
    def test_blocked_fast_path(self, url):
        ok, reason = validate_url_fast(url)
        assert ok is False, f"must reject {url!r}"
        assert "Blocked hostname" in reason

    @pytest.mark.parametrize("url", _CGNAT_ALLOWED_URLS)
    def test_allowed_fast_path(self, url):
        ok, reason = validate_url_fast(url)
        assert ok is True, f"must allow {url!r}: {reason}"
        assert reason == "ok"


class TestIdnaEncodingMatchesHttpx:
    def test_sharp_s_not_folded_to_ss(self):
        # stdlib IDNA 2003 gives 'fass.de'; httpx connects to xn--fa-hia.de
        assert _normalize_host("faß.de") == "xn--fa-hia.de"
        assert _normalize_host("faß.de") != "fass.de"

    def test_zero_width_non_joiner_rejected(self):
        # stdlib IDNA 2003 silently drops U+200C -> 'fab.de'; httpx refuses
        # the URL (InvalidURL), so the guard must refuse it too.
        with pytest.raises(ValueError):
            _normalize_host("fa\u200cb.de")
        ok, reason = validate_url_fast("https://fa\u200cb.de/")
        assert ok is False
        assert "Blocked hostname" in reason

    def test_idna_unavailable_fails_closed(self, monkeypatch):
        import sys

        monkeypatch.setitem(sys.modules, "idna", None)
        with pytest.raises(ValueError):
            _normalize_host("例え.jp")
        ok, _ = validate_url_fast("https://例え.jp/")
        assert ok is False

    def test_guard_name_equals_httpx_raw_host(self):
        # Invariant: the name the guard checks is the name httpx connects
        # to — or, when no consistent reading exists, the guard refuses it.
        httpx = pytest.importorskip("httpx")
        for host in ("例え.jp", "faß.de", "bücher.de", "Bücher.de", "中国.cn",
                     "Α.γρ", "例え。jp", "xn--r8jz45g.jp", "8.8.8.8_.example.com"):
            expected = httpx.URL(f"http://{host}/").raw_host.decode("ascii")
            assert _normalize_host(host) == expected, host
        # httpx leaves '%' in the host undecoded, so there is no name the
        # guard could check safely: these must take the "refuse" branch.
        for url in _PERCENT_IN_HOST_URLS:
            host = urlparse(url).hostname
            raw = httpx.URL(url).raw_host.decode("ascii")
            assert raw == host, (url, raw)
            with pytest.raises(ValueError):
                _normalize_host(host)

    def test_result_is_lowercase_ascii(self):
        for host in ("BÜCHER.de", "Ⅻ.example", "EXAMPLE.com"):
            assert _normalize_host(host) == _normalize_host(host).lower()
            assert _normalize_host(host).isascii()


class TestFailClosed:
    def test_unparseable_address_is_private(self):
        assert _is_private_ip("not-an-ip") is True
        assert _is_private_ip("") is True
        assert _is_private_ip("999.999.999.999") is True


class TestNonGlobalCatchAll:
    """Every IANA special-purpose address the stdlib does not consider
    globally routable must be blocked — `not is_global` is the catch-all
    behind the explicit checks, so this holds on any interpreter version."""

    @pytest.mark.parametrize("ip", [
        "0.0.0.0", "0.1.2.3", "10.0.0.1", "100.64.0.1", "127.0.0.1",
        "169.254.169.254", "172.16.0.1", "192.0.0.1", "192.0.2.1",
        "198.18.0.1", "198.51.100.1", "203.0.113.1", "240.0.0.1",
        "255.255.255.255",
        "::", "::1", "64:ff9b:1::1", "100::1", "2001::1", "2001:2::1",
        "2001:10::1", "2001:db8::1", "3fff::1", "fc00::1", "fd12::1",
        "fe80::1",
    ])
    def test_special_purpose_addresses_blocked(self, ip):
        assert ipaddress.ip_address(ip).is_global is False, ip
        assert _is_private_ip(ip) is True


# ---------------------------------------------------------------------------
# Special-purpose ranges the stdlib still calls globally routable on some
# versions: 192.88.99.0/24 (6to4 relay anycast), 5f00::/16 (SRv6 SIDs),
# fec0::/10 (deprecated site-local) — blocked explicitly, raw and 6to4-wrapped.
# ---------------------------------------------------------------------------


class TestNonWebSpecialRanges:
    @pytest.mark.parametrize("ip", ["192.88.99.1", "fec0::1", "5f00::1"])
    def test_ranges_are_private(self, ip):
        assert _is_private_ip(ip) is True

    @pytest.mark.parametrize("ip", ["192.88.99.0", "192.88.99.255"])
    def test_range_edges_blocked(self, ip):
        # network and broadcast address of the /24 lie inside the range too
        assert _is_private_ip(ip) is True

    @pytest.mark.parametrize("ip", ["192.88.98.1", "192.88.100.1"])
    def test_neighbours_outside_range_stay_public(self, ip):
        assert _is_private_ip(ip) is False

    @pytest.mark.parametrize("url", [
        "http://192.88.99.1/",
        "http://[fec0::1]/",
        "http://[5f00::1]/",
        "http://[2002:c058:6301::]/",   # 6to4 wrapper around 192.88.99.1
        "http://[::ffff:192.88.99.1]/",  # IPv4-mapped wrapper
    ])
    def test_blocked_fast_path(self, url):
        ok, reason = validate_url_fast(url)
        assert ok is False, f"must reject {url!r}"
        assert "Blocked hostname" in reason


# ---------------------------------------------------------------------------
# Review round 3: inet_aton trailing garbage. On Windows "8.8.8.8 .example.com"
# parses as 8.8.8.8 while httpx connects to the whole name (raw_host
# '8.8.8.8%20.example.com') — the guard must not read it as an IP literal.
# ---------------------------------------------------------------------------


class TestInetAtonTrailingGarbage:
    @pytest.mark.parametrize("host", [
        "8.8.8.8 .example.com",     # numeric prefix + space + suffix
        "8.8.8.8_.example.com",    # numeric prefix + underscore + suffix
        "8.8.8.8example.com",      # letters glued to the literal
    ])
    def test_trailing_garbage_is_not_an_ip(self, host):
        assert _parse_host_ip(host) is None, host

    @pytest.mark.parametrize("host", ["2130706433", "0177.0.0.1", "0x7f.0.0.1", "127.1"])
    def test_legal_notations_still_decode(self, host):
        assert _parse_host_ip(host) == ipaddress.IPv4Address("127.0.0.1"), host

    def test_space_suffixed_public_ip_blocked(self):
        # httpx would connect to '8.8.8.8%20.example.com' — a name the guard
        # could never check consistently — so the URL must be refused.
        ok, reason = validate_url_fast("http://8.8.8.8 .example.com/")
        assert ok is False
        assert "Blocked hostname" in reason, reason

    @pytest.mark.parametrize("host", [
        "8.8.8.8 .example.com",
        "8.8.8.8.example.com\u00a0",   # trailing NBSP — NFKC folds it to a space
    ])
    def test_normalize_host_raises(self, host):
        with pytest.raises(ValueError):
            _normalize_host(host)


# ---------------------------------------------------------------------------
# allow_loopback: the browser self-test switch. Lifts the loopback rule and
# nothing else; the default keeps every rule exactly as before.
# ---------------------------------------------------------------------------

_LOOPBACK_URLS = [
    "http://127.0.0.1:8765/",
    "http://localhost:8765/",
    "http://[::1]:8765/",
]

_STILL_BLOCKED_URLS = [
    "http://10.0.0.1/",
    "http://172.16.0.1/",
    "http://192.168.1.1/",
    "http://169.254.169.254/latest/meta-data/",
    "http://100.100.100.200/",
    "http://[fd00::1]/",
    "http://[fe80::1]/",
]


def _fake_loopback_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    """Resolve every hostname to both loopback addresses — no network."""
    return [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port or 0)),
        (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", port or 0, 0, 0)),
    ]


class TestAllowLoopback:
    @pytest.mark.parametrize("url", _LOOPBACK_URLS)
    def test_switch_on_allows_loopback_without_dns(self, url):
        ok, reason = validate_url_fast(url, allow_loopback=True)
        assert ok is True, reason

    @pytest.mark.parametrize("url", _LOOPBACK_URLS)
    def test_switch_on_allows_loopback_resolving_to_loopback(self, monkeypatch, url):
        monkeypatch.setattr(socket, "getaddrinfo", _fake_loopback_getaddrinfo)
        ok, reason = validate_url(url, allow_loopback=True)
        assert ok is True, reason

    def test_switch_on_allows_loopback_literal_through_the_real_resolver(self):
        # 127.0.0.1 is a literal: getaddrinfo answers it locally, no DNS needed
        ok, reason = validate_url("http://127.0.0.1:8765/", allow_loopback=True)
        assert ok is True, reason

    @pytest.mark.parametrize("url", _LOOPBACK_URLS)
    def test_default_still_blocks_loopback(self, url):
        ok, _ = validate_url(url)
        assert ok is False, url
        ok, _ = validate_url_fast(url)
        assert ok is False, url

    @pytest.mark.parametrize("url", _STILL_BLOCKED_URLS)
    def test_switch_on_keeps_the_other_internal_ranges_blocked(self, url):
        ok, reason = validate_url(url, allow_loopback=True)
        assert ok is False, reason
        ok, reason = validate_url_fast(url, allow_loopback=True)
        assert ok is False, reason

    @pytest.mark.parametrize("host", [
        "localhost.localdomain",
        "ip6-localhost",
        "ip6-loopback",
    ])
    def test_switch_on_allows_the_other_loopback_hostnames(self, host):
        ok, reason = validate_url_fast(f"http://{host}:8765/", allow_loopback=True)
        assert ok is True, reason
        ok, _ = validate_url_fast(f"http://{host}:8765/")
        assert ok is False, host

    def test_switch_on_is_case_insensitive(self):
        ok, reason = validate_url_fast("http://LOCALHOST:8765/", allow_loopback=True)
        assert ok is True, reason

    @pytest.mark.parametrize("url", [
        "http://app.localhost:8765/",     # *.localhost is a suffix rule, not the loopback name
        "http://printer.local/",
        "http://db.internal/",
    ])
    def test_switch_on_leaves_the_suffix_rules_alone(self, url):
        ok, reason = validate_url_fast(url, allow_loopback=True)
        assert ok is False, reason

    @pytest.mark.parametrize("url", [
        "http://user@127.0.0.1:8765/",    # userinfo stays rejected
        "ftp://127.0.0.1/",               # scheme stays rejected
        "file://127.0.0.1/etc/passwd",
    ])
    def test_switch_on_leaves_userinfo_and_scheme_rules_alone(self, url):
        ok, reason = validate_url_fast(url, allow_loopback=True)
        assert ok is False, reason

    @pytest.mark.parametrize("url", [
        "http://[::ffff:127.0.0.1]:8765/",   # IPv4-mapped loopback
        "http://[2002:7f00:0001::]:8765/",   # 6to4 wrapping 127.0.0.1
        "http://2130706433:8765/",           # decimal 127.0.0.1
        "http://127.1:8765/",                # shortened 127.0.0.1
    ])
    def test_switch_on_allows_wrapped_loopback_literals(self, url):
        ok, reason = validate_url_fast(url, allow_loopback=True)
        assert ok is True, reason
        ok, _ = validate_url_fast(url)
        assert ok is False, url

    @pytest.mark.parametrize("url", [
        "http://[::ffff:10.0.0.1]:8765/",    # IPv4-mapped private
        "http://[64:ff9b::7f00:1]:8765/",    # NAT64 of 127.0.0.1: internal outright
    ])
    def test_switch_on_keeps_wrappers_and_nat64_blocked(self, url):
        ok, reason = validate_url_fast(url, allow_loopback=True)
        assert ok is False, reason

    def test_switch_on_allows_name_resolving_to_loopback(self, monkeypatch):
        monkeypatch.setattr(socket, "getaddrinfo", _fake_loopback_getaddrinfo)
        ok, reason = validate_url("https://myapp.example.org/", allow_loopback=True)
        assert ok is True, reason
        # without the switch the very same answer is blocked
        ok, reason = validate_url("https://myapp.example.org/")
        assert ok is False
        assert "Resolved to private IP" in reason

    def test_switch_on_blocks_name_resolving_to_private(self, monkeypatch):
        def fake(host, port, family=0, type=0, proto=0, flags=0):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", port or 0))]

        monkeypatch.setattr(socket, "getaddrinfo", fake)
        ok, reason = validate_url("https://myapp.example.org/", allow_loopback=True)
        assert ok is False
        assert "Resolved to private IP: 10.0.0.5" in reason

    def test_switch_on_blocks_name_resolving_to_loopback_and_private(self, monkeypatch):
        def fake(host, port, family=0, type=0, proto=0, flags=0):
            return [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port or 0)),
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.1.20", port or 0)),
            ]

        monkeypatch.setattr(socket, "getaddrinfo", fake)
        ok, reason = validate_url("https://myapp.example.org/", allow_loopback=True)
        assert ok is False
        assert "Resolved to private IP: 192.168.1.20" in reason

    def test_switch_on_fails_closed_when_dns_fails(self, monkeypatch):
        def boom(*args, **kwargs):
            raise socket.gaierror("nope")

        monkeypatch.setattr(socket, "getaddrinfo", boom)
        ok, reason = validate_url("https://myapp.example.org/", allow_loopback=True)
        assert ok is False
        assert reason.startswith("DNS resolution failed")


class TestIsInternalIp:
    @pytest.mark.parametrize("ip", [
        "127.0.0.1",
        "127.8.8.8",
        "::1",
        "::ffff:127.0.0.1",
        "2002:7f00:1::",
        "10.0.0.1",
        "172.16.0.1",
        "192.168.1.1",
        "169.254.169.254",
        "100.100.100.200",
        "fd00::1",
        "fe80::1",
        "0.0.0.0",
        "::ffff:10.0.0.1",
        "64:ff9b::7f00:1",
        "not-an-ip",
        "",
    ])
    def test_internal_by_default(self, ip):
        assert is_internal_ip(ip) is True, ip

    @pytest.mark.parametrize("ip", [
        "8.8.8.8",
        "93.184.216.34",
        "2606:2800:220:1:248:1893:25c8:1946",
    ])
    @pytest.mark.parametrize("allow_loopback", [False, True])
    def test_public_stays_external(self, ip, allow_loopback):
        assert is_internal_ip(ip, allow_loopback=allow_loopback) is False, ip

    @pytest.mark.parametrize("ip", [
        "127.0.0.1",
        "127.8.8.8",
        "::1",
        "::ffff:127.0.0.1",
        "2002:7f00:1::",
    ])
    def test_switch_exempts_loopback_only(self, ip):
        assert is_internal_ip(ip, allow_loopback=True) is False, ip
        assert is_internal_ip(ip, allow_loopback=False) is True, ip

    @pytest.mark.parametrize("ip", [
        "10.0.0.1",
        "169.254.169.254",
        "100.100.100.200",
        "::ffff:10.0.0.1",
        "64:ff9b::7f00:1",
        "fd00::1",
        "not-an-ip",
        "",
    ])
    def test_switch_keeps_everything_else_internal(self, ip):
        assert is_internal_ip(ip, allow_loopback=True) is True, ip
