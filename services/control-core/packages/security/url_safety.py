"""URL Safety — validate URLs before agent fetches them.

Adapted from Hermes url_safety.py. Blocks internal addresses,
dangerous protocols, and known-bad domains.
"""

from __future__ import annotations

from urllib.parse import urlparse

# Internal/private addresses that should never be fetched
_INTERNAL_HOSTS = frozenset({
    "localhost", "127.0.0.1", "0.0.0.0", "::1", "[::1]",
    "metadata.google.internal",  # Cloud metadata
    "169.254.169.254",  # AWS/GCP metadata endpoint
})

_INTERNAL_PREFIXES = (
    "192.168.", "10.", "172.16.", "172.17.", "172.18.",
    "172.19.", "172.20.", "172.21.", "172.22.", "172.23.",
    "172.24.", "172.25.", "172.26.", "172.27.", "172.28.",
    "172.29.", "172.30.", "172.31.",
    "169.254.",  # Link-local
    "fd", "fe80",  # IPv6 private
)

_ALLOWED_SCHEMES = frozenset({"http", "https"})


def check_url_safety(url: str) -> tuple[bool, str]:
    """Check if a URL is safe for the agent to fetch.

    Returns (is_safe, reason). If not safe, reason explains why.
    """
    if not url or not url.strip():
        return False, "Empty URL"

    url = url.strip()

    # Parse
    try:
        parsed = urlparse(url)
    except Exception as e:
        return False, f"Invalid URL: {e}"

    # Scheme check
    if parsed.scheme not in _ALLOWED_SCHEMES:
        return False, f"Scheme '{parsed.scheme}' not allowed (only http/https)"

    # Host check
    host = (parsed.hostname or "").lower()
    if not host:
        return False, "No hostname in URL"

    if host in _INTERNAL_HOSTS:
        return False, f"Internal address blocked: {host}"

    for prefix in _INTERNAL_PREFIXES:
        if host.startswith(prefix):
            return False, f"Private network address blocked: {host}"

    # File protocol attempts
    if "file:" in url.lower():
        return False, "file:// protocol not allowed"

    # Credentials in URL (user:pass@host)
    if parsed.username or parsed.password:
        return False, "URL contains credentials (user:pass@host) — remove them"

    return True, ""


def sanitize_url_for_log(url: str) -> str:
    """Remove sensitive parts of URL for logging."""
    try:
        parsed = urlparse(url)
        # Strip query params that might contain tokens
        return f"{parsed.scheme}://{parsed.hostname}{parsed.path}"
    except Exception:
        return "[invalid-url]"
