"""Error Classifier — categorizes errors for smarter retry and recovery.

Classifies errors into categories that determine the appropriate response:
- TRANSIENT: Temporary failures that may resolve on retry (timeouts, 429, 503)
- PERMANENT: Failures that won't resolve by retrying (401, 403, bad request)
- RATE_LIMITED: Explicit rate limit responses with cooldown period
- NETWORK: Connection failures, DNS errors, unreachable hosts
- TIMEOUT: Request exceeded time limit
- UNKNOWN: Unclassified errors

Used by ProviderRouter for retry decisions and by ExecutorService for
recovery planning.

Portions Copyright (c) 2026 Earendil Inc., MIT License. Source:
pi packages/ai/src/utils/retry.ts:7-170 (provider error pattern tables).
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

logger = logging.getLogger(__name__)


class ErrorCategory(StrEnum):
    TRANSIENT = "transient"
    PERMANENT = "permanent"
    RATE_LIMITED = "rate_limited"
    NETWORK = "network"
    TIMEOUT = "timeout"
    CONTEXT_OVERFLOW = "context_overflow"
    UNKNOWN = "unknown"


@dataclass
class ClassifiedError:
    category: ErrorCategory
    original_error: str
    retry_after: float | None = None
    should_retry: bool = False
    suggested_delay: float = 0.0
    should_compress: bool = False  # context too long — compress before retry

    def to_dict(self) -> dict[str, Any]:
        return {
            "category": self.category.value,
            "should_retry": self.should_retry,
            "suggested_delay": self.suggested_delay,
            "retry_after": self.retry_after,
            "should_compress": self.should_compress,
        }


# Pi's non-retryable provider-limit table is tested first (right after the
# explicit retry_after branch): a real overflow text (e.g. "maximum context
# length is 4097 tokens... you requested 5000") contains no quota wording,
# so it still classifies as CONTEXT_OVERFLOW.
_CONTEXT_OVERFLOW_PATTERNS = [
    re.compile(r"context\s*(length|window|limit|size)", re.I),
    re.compile(r"maximum\s+context", re.I),
    re.compile(r"too\s+many\s+tokens", re.I),
    re.compile(r"prompt\s+is\s+too\s+long", re.I),
    re.compile(r"input\s+length", re.I),
    re.compile(r"reduce\s+the\s+length", re.I),
    re.compile(r"payload\s+too\s+large", re.I),
    re.compile(r"content\s+too\s+large", re.I),
    re.compile(r"request\s+(entity\s+)?too\s+large", re.I),
    re.compile(r"\b413\b"),
    re.compile(r"max_tokens.*exceed", re.I),
]

_TRANSIENT_PATTERNS = [
    re.compile(r"5[0-9]{2}", re.I),
    re.compile(r"server\s+error", re.I),
    re.compile(r"service\s+unavailable", re.I),
    re.compile(r"bad\s+gateway", re.I),
    re.compile(r"gateway\s+timeout", re.I),
    re.compile(r"internal\s+server\s+error", re.I),
    re.compile(r"overloaded", re.I),
    re.compile(r"capacity", re.I),
]

_PERMANENT_PATTERNS = [
    re.compile(r"\b401\b"),
    re.compile(r"\b403\b"),
    re.compile(r"\b404\b"),
    re.compile(r"\b405\b"),
    re.compile(r"\b409\b"),
    re.compile(r"\b422\b"),
    re.compile(r"auth(entication|orization)?\s*(fail|error|invalid)", re.I),
    re.compile(r"permission\s+denied", re.I),
    re.compile(r"not\s+found", re.I),
    re.compile(r"invalid\s+api\s+key", re.I),
    re.compile(r"forbidden", re.I),
    re.compile(r"conflict", re.I),
]

_RATE_LIMIT_PATTERNS = [
    re.compile(r"\b429\b"),
    re.compile(r"rate\s*limit", re.I),
    re.compile(r"too\s+many\s+requests", re.I),
    re.compile(r"quota\s+exceeded", re.I),
    re.compile(r"throttl", re.I),
]

_NETWORK_PATTERNS = [
    re.compile(r"connection\s*(refused|reset|failed|error)", re.I),
    re.compile(r"could\s+not\s+resolve", re.I),
    re.compile(r"name\s+or\s+service\s+not\s+known", re.I),
    re.compile(r"network\s+is\s+unreachable", re.I),
    re.compile(r"no\s+route\s+to\s+host", re.I),
    re.compile(r"connect\s+timeout", re.I),
    re.compile(r"connecttimeout", re.I),
    re.compile(r"connectionerror", re.I),
]

_TIMEOUT_PATTERNS = [
    re.compile(r"timed?\s*out", re.I),
    re.compile(r"timeout", re.I),
    re.compile(r"deadline\s+exceeded", re.I),
]

# Provider error pattern tables ported verbatim from Pi (MIT), where
# buildProviderErrorPattern joins each list into one case-insensitive regex
# and non-retryable is tested before retryable. Entries that are regex
# fragments in the TS source (e.g. the Zhipu 1308 JSON probe) stay regexes.
NON_RETRYABLE_PROVIDER_LIMIT_PATTERNS = [
    # OpenCode Go/free-tier limits returned as 429 JSON error types by OpenCode's
    # Zen API. These are subscription/account limits, not transient throttles.
    r"GoUsageLimitError",
    r"FreeUsageLimitError",

    # OpenCode Go subscription-limit text asks users to enable available-balance
    # usage after rolling/weekly/monthly limits are reached.
    "Monthly usage limit reached",
    "available balance",

    # Generic quota/budget/billing exhaustion. `insufficient_quota` is OpenAI's
    # quota/billing error code; the other strings cover common gateway wording.
    r"insufficient_quota",
    "out of budget",
    "quota exceeded",
    "billing",

    # Sign in with ChatGPT: the subscription's shared usage limit, which resets
    # after hours rather than seconds.
    "subscription_sharing_usage_limit_exceeded",
    # Sign in with ChatGPT on a ChatGPT Business plan: a usage limit set by the
    # workspace admin. Only the admin can raise it.
    "subscription_sharing_workplace_individual_usage_limit_exceeded",

    # Zhipu/Z.ai (open.bigmodel.cn) error code 1308: the plan's usage limit is
    # reached, sent as HTTP 429. It resets after hours, not seconds (#11537).
    r'"code"\s*:\s*"?1308(?![0-9])',
]

RETRYABLE_PROVIDER_ERROR_PATTERNS = [
    # Generic provider load, HTTP status, and server-side transient failures.
    "overloaded",
    "server_busy",
    "servers are currently busy",
    "currently experiencing high demand",
    "model is at capacity",
    # A request that waited too long in the provider's queue, e.g. sference's "waited 73.4s in
    # queue, reaching this model's admission ceiling of 60s; retry after the hinted delay".
    "admission ceiling",
    r"rate.?limit",
    "too many requests",
    # OpenAI 429 `slow_down` (Codex) and Alibaba Qwen throttle wording (#12240, #2952).
    "rate increased too quickly",
    # Status codes must not be part of a longer word or number, e.g. a request id or byte
    # count (#11057). 520, 524 and 525 are Cloudflare's: an unknown error, a timeout, and a
    # failed TLS handshake between Cloudflare and the provider's origin, usually while it
    # restarts.
    r"(?<![a-z0-9])(?:429|500|502|503|504|520|524|525)(?![a-z0-9])",
    # Also matches "The service is temporarily unavailable" (#10965).
    r"service.?(?:is.?)?(?:temporarily.?)?unavailable",
    # Gateway wording such as "The provider is temporarily unavailable. Retry shortly."
    # (#12227). "temporarily" is required: a plain "provider unavailable" is often a
    # lasting routing error.
    r"provider.?(?:is.?)?temporarily.?unavailable",
    r"server.?error",
    r"internal.?error",

    # Wrapper/provider text for transient upstream failures, including OpenRouter
    # "Provider returned error" responses (#2264) and gateway wording such as
    # "The upstream provider returned an error" (#10842).
    r"provider.?returned.?(?:an.?)?error",
    # Anthropic's internal error, which it sends as HTTP 500 before streaming and as an
    # event without a status once the stream has started, e.g. {"type":"error","error":
    # {"type":"api_error","message":"Unable to complete this request right now.
    # Please try again."}}. Gateways that copy Anthropic's format use it for their own
    # upstream failures as well.
    r'"type"\s*:\s*"api_error"',
    "exceeded request buffer limit while retrying upstream",
    # Gateway failure relaying the upstream response stream, sent as an OpenAI
    # Responses `response.failed` event without an error code (#10920).
    "unable to forward upstream",
    # Other gateway upstream failures relayed as `response.failed` error codes (#10920).
    r"upstream.?request.?failed",
    "upstream_stream_read_error",
    "stream was interrupted",
    r"http/?2 stream failed",

    # Network, proxy, and fetch transport failures. This includes OpenAI Codex
    # raw-fetch failures such as "upstream connect", "connection refused", and
    # "reset before headers" (#733), plus OpenRouter connection drops (#3317).
    r"network.?error",
    r"connection.?error",
    r"connection.?refused",
    r"connection.?lost",
    # A gateway's mid-stream drop, e.g. "Connection closed." (#12064).
    r"connection.?closed",
    "other side closed",
    "fetch failed",
    # node-fetch system errors, e.g. the Google ADC OAuth token refresh used by
    # google-vertex. The reason is often empty (#10996).
    r"request to \S+ failed, reason:",
    "getaddrinfo",
    # Bare Node socket error codes, e.g. "read ECONNRESET", "write EPIPE", or
    # "connect ETIMEDOUT 1.2.3.4:443" when a transport reports only the code (#12128).
    # The codes must not be part of a longer identifier.
    r"(?<![a-z0-9_])(?:ECONNRESET|ECONNABORTED|ECONNREFUSED|ETIMEDOUT|EPIPE)(?![a-z0-9_])",
    "connection reset by peer",
    "ENOTFOUND",
    "EAI_AGAIN",
    r"upstream.?connect",
    "reset before headers",
    "socket hang up",
    "socket connection was closed",
    r"timed? out",
    "timeout",
    "terminated",

    # WebSocket transports can report close/error text instead of HTTP/fetch text.
    r"websocket.?closed",
    r"websocket.?error",
    # Codex 60-minute WebSocket lifetime limit, as code `websocket_connection_limit_reached`
    # or as text "Responses websocket connection limit reached". A retry opens a fresh
    # connection (#12124).
    r"websocket.?connection.?limit.?reached",

    # Premature stream endings from SDKs and transports. Anthropic can throw
    # "stream ended without ..." and "Anthropic stream ended before message_stop"
    # (#4433); Bedrock/Smithy can throw an HTTP/2 no-response error (#3594).
    "ended without",
    "stream ended before message_stop",
    "stream ended before a terminal response event",
    "http2 request did not get a response",
    # An OpenAI-compatible stream that ended with `finish_reason: "error"`, which
    # OpenRouter sends when its provider fails mid-stream; see `mapStopReason` in
    # openai-completions.ts.
    "provider finish_reason: error",
    # Mistral's `finish_reason: "error"` for a transient server failure; see
    # `mapChatStopReason` in mistral-conversations.ts (#10487).
    "provider stopped with: error",
    # OpenRouter: "Provider returned an empty response", and its wrapper for a provider
    # that gave up, e.g. "Upstream error from Relace: The model stopped before completing
    # the response."
    "returned an empty response",
    "stopped before completing the response",
    # Codex CLI mid-stream disconnect, relayed by proxies that wrap the Codex CLI,
    # e.g. "stream disconnected before completion: stream closed before
    # response.completed" (#11057).
    "stream disconnected before completion",
    # Magpie gateway relaying a dropped upstream Anthropic stream, e.g.
    # "Claude Code's stream from Anthropic was cut short after the reply had begun"
    # (#11879).
    "cut short after the reply had begun",
    # Gateway mid-stream failures relayed as SSE `event: error` frames without a
    # status code, e.g. "The provider ended the response before it was complete."
    # (#12227).
    "ended the response before it was complete",
    "connection to the provider was reset",
    "reported a failure while generating the response",
    # Node ERR_HTTP2_STREAM_CANCEL: the HTTP/2 session died before the request was
    # sent, e.g. after the Bedrock SDK's 5-minute session timeout (#10379).
    "pending stream has been canceled",

    # Provider-requested retry delay cap failures should flow through the outer
    # retry policy so callers can surface/abort the backoff (#1123).
    "retry delay",

    # Explicit retry guidance emitted mid-stream by OpenAI Responses and Bedrock
    # stream exceptions (#6019).
    "you can retry your request",
    "try your request again",
    "please retry your request",
    # recursive: "Unable to process request. Repeat the request later."
    "repeat the request later",

    # gRPC based providers (e.g. NVIDIA NIM)
    "ResourceExhausted",

    # Sign in with ChatGPT: usage or user data temporarily unavailable. Usage
    # failures can arrive mid-stream without an HTTP 503 in the message.
    "subscription_sharing_usage_unavailable",
    "subscription_sharing_user_unavailable",
]

# Pi joins each table into a single regex ("i" flag) — same here.
_NON_RETRYABLE_PROVIDER_LIMIT_RE = re.compile(
    "|".join(NON_RETRYABLE_PROVIDER_LIMIT_PATTERNS), re.IGNORECASE
)
_RETRYABLE_PROVIDER_ERROR_RE = re.compile(
    "|".join(RETRYABLE_PROVIDER_ERROR_PATTERNS), re.IGNORECASE
)


def classify_error(error: str | Exception, *, retry_after: float | None = None) -> ClassifiedError:
    """Classify an error into a category with retry guidance.

    Args:
        error: The error string or exception to classify.
        retry_after: Explicit retry-after value from HTTP headers (seconds).

    Returns:
        ClassifiedError with category and retry guidance.
    """
    if isinstance(error, Exception):
        error_str = f"{type(error).__name__}: {error}"
    else:
        error_str = str(error)

    if retry_after is not None:
        return ClassifiedError(
            category=ErrorCategory.RATE_LIMITED,
            original_error=error_str,
            retry_after=retry_after,
            should_retry=True,
            suggested_delay=retry_after,
        )

    # Pi's non-retryable provider limits win over every retryable verdict
    # below, but NOT over an explicit retry_after: a 429 carrying Retry-After
    # is handled by the server-directed branch above even when the text hits
    # this table (e.g. Zhipu 1308 + retry_after -> RATE_LIMITED). The
    # production call site (_retry_with_backoff) passes no retry_after, so
    # plain 1308 still classifies PERMANENT there.
    if _NON_RETRYABLE_PROVIDER_LIMIT_RE.search(error_str):
        return ClassifiedError(
            category=ErrorCategory.PERMANENT,
            original_error=error_str,
            should_retry=False,
            suggested_delay=0.0,
        )

    for pattern in _CONTEXT_OVERFLOW_PATTERNS:
        if pattern.search(error_str):
            return ClassifiedError(
                category=ErrorCategory.CONTEXT_OVERFLOW,
                original_error=error_str,
                should_retry=True,
                suggested_delay=0.0,
                should_compress=True,
            )

    for pattern in _RATE_LIMIT_PATTERNS:
        if pattern.search(error_str):
            return ClassifiedError(
                category=ErrorCategory.RATE_LIMITED,
                original_error=error_str,
                retry_after=60.0,
                should_retry=True,
                suggested_delay=60.0,
            )

    for pattern in _TIMEOUT_PATTERNS:
        if pattern.search(error_str):
            return ClassifiedError(
                category=ErrorCategory.TIMEOUT,
                original_error=error_str,
                should_retry=True,
                suggested_delay=2.0,
            )

    for pattern in _NETWORK_PATTERNS:
        if pattern.search(error_str):
            return ClassifiedError(
                category=ErrorCategory.NETWORK,
                original_error=error_str,
                should_retry=True,
                suggested_delay=5.0,
            )

    for pattern in _PERMANENT_PATTERNS:
        if pattern.search(error_str):
            return ClassifiedError(
                category=ErrorCategory.PERMANENT,
                original_error=error_str,
                should_retry=False,
                suggested_delay=0.0,
            )

    for pattern in _TRANSIENT_PATTERNS:
        if pattern.search(error_str):
            return ClassifiedError(
                category=ErrorCategory.TRANSIENT,
                original_error=error_str,
                should_retry=True,
                suggested_delay=3.0,
            )

    # Pi's retryable provider-error table runs last as a broad catch-all: the
    # local tables above keep their finer categories (RATE_LIMITED / TIMEOUT /
    # NETWORK / TRANSIENT); anything they miss but Pi deems transient falls
    # back to TRANSIENT instead of UNKNOWN.
    if _RETRYABLE_PROVIDER_ERROR_RE.search(error_str):
        return ClassifiedError(
            category=ErrorCategory.TRANSIENT,
            original_error=error_str,
            should_retry=True,
            suggested_delay=3.0,
        )

    return ClassifiedError(
        category=ErrorCategory.UNKNOWN,
        original_error=error_str,
        should_retry=False,
        suggested_delay=0.0,
    )
