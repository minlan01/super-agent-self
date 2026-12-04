"""Guarded HTTP — outbound GET with every hop checked by the SSRF guard.

``httpx.get(url, follow_redirects=True)`` validates nothing: a public URL
whose response redirects to ``http://127.0.0.1/`` is followed straight into
the internal network (blind SSRF via redirect). ``get_guarded`` walks the
redirect chain itself, so the unified guard (``validate_url``, with DNS
resolution) sees the exact URL of every hop — the first one included —
before a request is sent to it, and fails closed: a blocked hop raises
``BlockedURLError``, a chain longer than ``max_redirects`` raises
``TooManyRedirectsError``. Any other error propagates to the caller.
"""

from __future__ import annotations

import httpx

from packages.policy.ssrf_guard import validate_url

_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})


class BlockedURLError(Exception):
    """A hop of the request pointed at a URL the SSRF guard rejected."""


class TooManyRedirectsError(Exception):
    """The redirect chain was longer than ``max_redirects``."""


def get_guarded(
    url: str,
    *,
    timeout: float,
    max_redirects: int = 5,
    transport: httpx.BaseTransport | None = None,
) -> httpx.Response:
    """GET ``url``, re-running the SSRF guard on every redirect hop.

    Args:
        url: First-hop URL — checked like every other hop, so callers that
            already validated it pay one extra guard call.
        timeout: Per-request timeout in seconds.
        max_redirects: Redirects followed before ``TooManyRedirectsError``.
        transport: Optional ``httpx`` transport (``httpx.MockTransport`` in tests).

    Returns:
        The first response that does not redirect any further (any status
        code — callers decide which ones they accept), body already read.

    Raises:
        BlockedURLError: A hop's URL failed ``validate_url`` — raised before
            the request to that URL is sent.
        TooManyRedirectsError: More than ``max_redirects`` redirects.
    """
    with httpx.Client(follow_redirects=False, timeout=timeout, transport=transport) as client:
        current_url = url
        for redirects_left in range(max_redirects, -1, -1):
            safe, reason = validate_url(current_url)
            if not safe:
                raise BlockedURLError(reason)
            response = client.get(current_url)
            # next_request is set only for a redirect that carries a Location
            if response.status_code not in _REDIRECT_STATUSES or response.next_request is None:
                return response
            if redirects_left == 0:
                raise TooManyRedirectsError(f"too many redirects (>{max_redirects})")
            current_url = str(response.next_request.url)
