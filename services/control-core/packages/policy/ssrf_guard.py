"""SSRF Protection — validates outbound URLs against internal network access.

Prevents Server-Side Request Forgery by blocking requests to:
- Loopback addresses (127.0.0.0/8, ::1, localhost)
- Private networks (10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16)
- Link-local addresses (169.254.0.0/16, fe80::/10)
- Cloud metadata endpoints (169.254.169.254)
- Unspecified address (0.0.0.0), multicast and reserved ranges
- Carrier-grade NAT 100.64.0.0/10 (RFC 6598: Alibaba Cloud metadata
  100.100.100.200, Tailscale local API 100.100.100.100) and any other
  address the stdlib does not consider globally routable (fail-closed)
- Hostname-based internal access (localhost, *.local, *.internal)
- Non-dotted IPv4 encodings (decimal 2130706433, octal 0177.0.0.1,
  hex 0x7f000001, shortened 127.1) and IPv4-mapped IPv6 (::ffff:127.0.0.1)
- URLs carrying userinfo (user@host)
- Hostname normalization tricks: any percent-escape in the host (httpx
  connects to the raw, undecoded name while browsers decode first, so there
  is no safe consistent reading), fullwidth dots, trailing dots (fail-closed
  on residual anomalies); IDN encoded with the ``idna`` package exactly like
  httpx (IDNA 2008 / UTS #46, not the stdlib's IDNA 2003)
- NAT64 prefixes (64:ff9b::/96, 64:ff9b:1::/48) treated as internal
- DNS rebinding via IP resolution (resolve_dns=True)

``allow_loopback=True`` (default False) lifts exactly one rule: loopback —
the loopback hostnames, loopback address literals and IPs that resolve to
loopback (also through the IPv4-mapped / 6to4 wrappers). Every other rule
stays as is, so private, link-local, metadata and CGNAT targets are still
blocked while the switch is on.

Used by browser tools, web extract, MCP HTTP connections, and any
outbound HTTP request made on behalf of a user.
"""

from __future__ import annotations

import ipaddress
import logging
import re
import socket
import unicodedata
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

_METADATA_IP = ipaddress.ip_address("169.254.169.254")

# RFC 6052 well-known and RFC 8215 local-use NAT64 prefixes. On CPython the
# first also happens to fall under is_reserved (100::/8) — blocked here
# explicitly so the guard does not hinge on that stdlib list.
_NAT64_NETWORKS = (
    ipaddress.ip_network("64:ff9b::/96"),
    ipaddress.ip_network("64:ff9b:1::/48"),
)

# RFC 6598 carrier-grade NAT shared address space. Not in the stdlib's
# is_private list, yet Alibaba Cloud metadata (100.100.100.200) and the
# Tailscale local API (100.100.100.100) live here.
_CGNAT_NETWORK = ipaddress.ip_network("100.64.0.0/10")

# Special-purpose ranges with no legitimate web origin that the stdlib may
# still call globally routable: 192.88.99.0/24 (6to4 relay anycast,
# deprecated by RFC 7526), 5f00::/16 (SRv6 segment identifiers) and
# fec0::/10 (site-local, deprecated by RFC 3879). Blocked explicitly so the
# guard does not hinge on the stdlib's is_global / is_reserved lists. The
# tuple mixes versions on purpose — a cross-version membership test is just False.
_NON_WEB_SPECIAL_NETWORKS = (
    ipaddress.ip_network("192.88.99.0/24"),
    ipaddress.ip_network("5f00::/16"),
    ipaddress.ip_network("fec0::/10"),
)

# Only legal characters for a hostname that is not an IP literal. Underscores
# are included on purpose (_dmarc.example.com etc. are real hostnames); IP
# literals (IPv4 non-dotted forms, IPv6) are exempt via _parse_host_ip.
_LEGAL_HOSTNAME_RE = re.compile(r"[A-Za-z0-9._-]+")

# Characters the IPv4 notations socket.inet_aton defines are written with:
# decimal and octal digits, hex digits with their 0x / 0X prefix, and dots.
# inet_aton on Windows also parses trailing garbage after a numeric prefix
# ("8.8.8.8 .example.com" -> 8.8.8.8) that httpx connects to as a different
# name, so only hosts made of these characters count as IPv4 literals.
_INET_ATON_RE = re.compile(r"[0-9a-fA-FxX.]+")

_BLOCKED_HOSTNAMES = {
    "localhost",
    "localhost.localdomain",
    "ip6-localhost",
    "ip6-loopback",
}

_BLOCKED_SUFFIXES = (
    ".local",
    ".internal",
    ".localhost",
    ".test",
    ".example",
    ".invalid",
    ".onion",
)

_ALLOWED_SCHEMES = {"http", "https"}
_BROWSER_SAFE_SCHEMES = {"about"}


def _is_private_ip(ip_str: str, *, allow_loopback: bool = False) -> bool:
    """True if *ip_str* is loopback / private (RFC1918 + fc00::/7) /
    link-local (incl. cloud metadata 169.254.169.254) / unspecified /
    multicast / reserved / carrier-grade NAT (100.64.0.0/10) / anything the
    stdlib does not consider globally routable. IPv4-mapped and 6to4 IPv6
    addresses are unwrapped and re-checked; NAT64 prefixes are judged
    internal outright. Non-web special ranges (192.88.99.0/24, 5f00::/16,
    fec0::/10) are blocked explicitly regardless of is_global. Unparseable
    input counts as private (fail-closed).

    *allow_loopback* exempts the loopback range only, judged after the
    unwrapping (so ``::ffff:127.0.0.1`` and ``2002:7f00:1::`` pass with it).
    Metadata, CGNAT, NAT64 and the special ranges do not overlap loopback
    and are checked first, so they are blocked either way.
    """
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return True
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped
        elif addr.sixtofour is not None:
            return _is_private_ip(str(addr.sixtofour), allow_loopback=allow_loopback)
        elif any(addr in net for net in _NAT64_NETWORKS):
            return True
    if addr == _METADATA_IP:
        return True
    if addr in _CGNAT_NETWORK:
        return True
    # checked after the unwrapping above so IPv4-mapped and 6to4 forms of
    # 192.88.99.0/24 are judged as the IPv4 address they denote
    if any(addr in net for net in _NON_WEB_SPECIAL_NETWORKS):
        return True
    if allow_loopback and addr.is_loopback:
        return False
    return (
        addr.is_loopback
        or addr.is_private
        or addr.is_link_local
        or addr.is_unspecified
        or addr.is_multicast
        or addr.is_reserved
        # catch-all for special-purpose ranges the explicit checks above
        # may miss (e.g. when the stdlib's lists change between versions)
        or not addr.is_global
    )


def _parse_host_ip(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """Return the IP address a hostname literal denotes, else None.

    ``socket.inet_aton`` accepts the non-dotted IPv4 forms that HTTP
    clients also accept — decimal (``2130706433``), octal (``0177.0.0.1``),
    hex (``0x7f000001``) and shortened (``127.1``) — so those are decoded
    here instead of being string-matched. The result only counts for hosts
    made of the characters those notations are written with
    (``_INET_ATON_RE``): on Windows ``inet_aton`` also parses trailing
    garbage (``"8.8.8.8 .example.com"`` -> 8.8.8.8), a name httpx connects
    to as a whole. IPv6 literals (including ``::ffff:x.x.x.x`` mapped
    form) fall through to ``ip_address``.
    """
    if _INET_ATON_RE.fullmatch(host):
        try:
            return ipaddress.IPv4Address(socket.inet_aton(host))
        except (OSError, ValueError):
            pass
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return None


def _is_blocked_hostname(hostname: str, *, allow_loopback: bool = False) -> bool:
    lower = hostname.lower()
    if lower in _BLOCKED_HOSTNAMES:
        # the loopback names are the only hostnames the switch lifts; the
        # suffix rules below (e.g. *.localhost) are untouched by it
        return not allow_loopback
    for suffix in _BLOCKED_SUFFIXES:
        if lower.endswith(suffix) or lower == suffix[1:]:
            return True
    addr = _parse_host_ip(lower)
    if addr is not None and _is_private_ip(str(addr), allow_loopback=allow_loopback):
        return True
    return False


def _encode_idn_host(hostname: str) -> str:
    """Encode a non-ASCII (IDN) hostname exactly the way httpx does.

    ``httpx._urlparse.encode_host`` runs ``idna.encode(host.lower())`` — the
    ``idna`` package implements IDNA 2008 / UTS #46, under which ``faß.de``
    stays ``xn--fa-hia.de``. The stdlib's ``str.encode("idna")`` is IDNA 2003
    (``ß`` -> ``ss``, zero-width joiners silently dropped), so the name the
    guard resolved could differ from the one the HTTP client connects to.

    Raises ValueError when the ``idna`` package is unavailable or refuses
    the hostname (httpx raises InvalidURL for the same input) — callers
    treat that as blocked (fail-closed).
    """
    try:
        import idna
    except ImportError as e:
        raise ValueError("idna package unavailable, cannot encode IDN hostname") from e
    try:
        return idna.encode(hostname.lower()).decode("ascii")
    except Exception as e:
        raise ValueError(f"IDNA encoding failed for hostname {hostname!r}: {e}") from e


def _normalize_host(hostname: str) -> str:
    """Normalize a parsed hostname so literal-IP aliases cannot slip past
    the hostname checks.

    A percent-escape anywhere in the host is rejected outright, never
    decoded: httpx hands the raw, undecoded name to ``getaddrinfo`` while
    browser-style clients decode it first, so the name checked here could
    differ from the name actually connected to. Otherwise NFKC is applied
    and fullwidth/ideographic dot variants are folded to ``.``, trailing
    dots are stripped and non-ASCII (IDN) labels are converted to Punycode
    with the same encoder httpx uses. The result is always lowercase ASCII.

    Raises ValueError when the host carries a percent escape, would be
    empty, still carries control characters, or is neither an IP literal
    nor composed of legal hostname characters — callers treat that as
    blocked (fail-closed).
    """
    if "%" in hostname:
        raise ValueError("host contains percent escape")
    hostname = unicodedata.normalize("NFKC", hostname)
    for ch in ("\u3002", "\uff0e", "\uff61"):
        hostname = hostname.replace(ch, ".")
    hostname = hostname.rstrip(".")
    if not hostname:
        raise ValueError("empty host after normalization")
    if not hostname.isascii():
        hostname = _encode_idn_host(hostname)
    hostname = hostname.lower()
    if not hostname.isascii():
        raise ValueError("host is not ASCII after normalization")
    # NFKC folds the fullwidth / small percent signs (U+FF05, U+FE6A) to '%',
    # so the percent check is repeated here; control characters and whitespace
    # (incl. NBSP, which NFKC folds to a plain space) have no business in a
    # host either.
    if "%" in hostname or any(
        ord(c) <= 0x1F or ord(c) == 0x7F or c.isspace() for c in hostname
    ):
        raise ValueError("host contains percent escapes or control characters")
    if _parse_host_ip(hostname) is None and not _LEGAL_HOSTNAME_RE.fullmatch(hostname):
        # Anomalies — '@', '/', '\', spaces etc. smuggled into the host —
        # are not legal hostname characters; block them outright.
        raise ValueError("host contains characters illegal in a hostname")
    return hostname


def validate_url(
    url: str, *, resolve_dns: bool = True, allow_loopback: bool = False
) -> tuple[bool, str]:
    """Validate a URL for SSRF safety.

    Args:
        url: The URL to validate.
        resolve_dns: If True, resolve the hostname and check the IP.
            Set to False when DNS resolution is not desired (e.g. offline).
        allow_loopback: If True, exempt loopback only (loopback hostnames,
            loopback address literals and hostnames resolving to loopback).
            Default False keeps every rule in force.

    Returns:
        (is_safe, reason) — is_safe is True if the URL is allowed.
    """
    try:
        parsed = urlparse(url)
    except Exception as e:
        logger.warning("URL parsing failed for SSRF check: %s — %s", url[:80], e)
        return False, "Invalid URL format"

    scheme = parsed.scheme.lower()
    if scheme not in _ALLOWED_SCHEMES:
        if scheme in _BROWSER_SAFE_SCHEMES and parsed.netloc == "" and parsed.path in ("blank", "srcdoc"):
            return True, "ok"
        return False, f"Blocked scheme: {scheme}"

    # userinfo (user[:pass]@host) cannot be normalized reliably — reject
    # outright so it cannot smuggle a target past hostname checks.
    if "@" in (parsed.netloc or ""):
        return False, "Blocked URL with embedded userinfo"

    hostname = parsed.hostname
    if not hostname:
        return False, "No hostname in URL"

    try:
        hostname = _normalize_host(hostname)
    except Exception:
        # fail-closed: a percent escape in the host, an empty host after
        # normalization, control characters or broken IDNA all block the URL.
        return False, "Blocked hostname: invalid characters"

    if _is_blocked_hostname(hostname, allow_loopback=allow_loopback):
        addr = _parse_host_ip(hostname)
        detail = f" (numeric form of {addr})" if addr is not None else ""
        return False, f"Blocked hostname: {hostname}{detail}"

    if resolve_dns:
        try:
            addr_infos = socket.getaddrinfo(hostname, None, socket.AF_UNSPEC, socket.SOCK_STREAM)
        except socket.gaierror as e:
            logger.warning("DNS resolution failed for SSRF check on hostname '%s': %s", hostname, e)
            return False, f"DNS resolution failed for hostname '{hostname}': {e}"
        except Exception as e:
            logger.warning("DNS lookup error for SSRF check on hostname '%s': %s", hostname, e)
            return False, f"DNS lookup error for hostname '{hostname}': {e}"

        for family, _type, _proto, _canon, sockaddr in addr_infos:
            ip_str = sockaddr[0]
            if _is_private_ip(ip_str, allow_loopback=allow_loopback):
                return False, f"Resolved to private IP: {ip_str} for hostname {hostname}"

    return True, "ok"


def validate_url_fast(url: str, *, allow_loopback: bool = False) -> tuple[bool, str]:
    """Fast SSRF check without DNS resolution.

    Use this for high-frequency checks where DNS resolution would be
    too slow. Falls back to hostname-based checks only. *allow_loopback*
    exempts loopback hostnames and address literals (see ``validate_url``).
    """
    return validate_url(url, resolve_dns=False, allow_loopback=allow_loopback)


def is_internal_ip(ip: str, *, allow_loopback: bool = False) -> bool:
    """True if *ip* is an internal address (loopback, RFC1918, link-local,
    metadata, CGNAT, NAT64, anything not globally routable).

    Public wrapper around the guard's IP classification for callers that
    already hold a peer address instead of a URL — the browser egress guard
    judges the IP a response actually came from, which no URL check can
    vouch for. Unparseable input counts as internal (fail-closed).
    *allow_loopback* exempts the loopback range only.
    """
    return _is_private_ip(ip, allow_loopback=allow_loopback)
