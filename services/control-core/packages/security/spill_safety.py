"""Spill Safety — prevent sensitive data from leaking into logs and outputs.

Adapted from Hermes spill_safety.py. Detects and redacts API keys,
tokens, passwords, and other secrets from tool outputs before they
reach the LLM or logs.
"""

from __future__ import annotations

import re

# API key patterns (prefix + length heuristic)
_SECRET_PATTERNS = [
    # OpenAI-style: sk-...
    (re.compile(r"\bsk-[A-Za-z0-9]{20,}\b"), "sk-***REDACTED***"),
    # Anthropic: sk-ant-...
    (re.compile(r"\bsk-ant-[A-Za-z0-9]{20,}\b"), "sk-ant-***REDACTED***"),
    # DeepSeek
    (re.compile(r"\bsk-[a-f0-9]{32}\b"), "sk-***REDACTED***"),
    # Generic Bearer tokens
    (re.compile(r"\bBearer\s+[A-Za-z0-9\-_\.]{20,}\b"), "Bearer ***REDACTED***"),
    # AWS access keys
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "AKIA***REDACTED***"),
    # GitHub tokens
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b"), "gh*_***REDACTED***"),
    # Generic API key assignments
    (re.compile(r"\b(?:api[_-]?key|token|secret|password)\s*[=:]\s*['\"]?[A-Za-z0-9\-_]{16,}['\"]?", re.I), "***REDACTED***"),
]

# Environment variable patterns
_ENV_SECRET_RE = re.compile(
    r"\b([A-Z_]*(?:KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL)[A-Z_]*)\s*=\s*(\S{8,})",
    re.IGNORECASE,
)


def redact_secrets(text: str) -> str:
    """Redact sensitive data from text. Returns cleaned text."""
    if not text:
        return text

    result = text

    # Apply pattern-based redaction
    for pattern, replacement in _SECRET_PATTERNS:
        result = pattern.sub(replacement, result)

    # Redact env var secrets
    def _redact_env(match):
        name = match.group(1)
        return f"{name}=***REDACTED***"

    result = _ENV_SECRET_RE.sub(_redact_env, result)

    return result


def redact_dict(data: dict) -> dict:
    """Recursively redact secrets in a dictionary."""
    if isinstance(data, str):
        return redact_secrets(data)
    elif isinstance(data, dict):
        return {k: redact_dict(v) for k, v in data.items()}
    elif isinstance(data, list):
        return [redact_dict(v) for v in data]
    return data


def has_secrets(text: str) -> bool:
    """Check if text contains any detectable secrets (without redacting)."""
    for pattern, _ in _SECRET_PATTERNS:
        if pattern.search(text):
            return True
    if _ENV_SECRET_RE.search(text):
        return True
    return False


def safe_log(text: str, max_len: int = 500) -> str:
    """Create a safe version of text for logging."""
    redacted = redact_secrets(text)
    if len(redacted) > max_len:
        redacted = redacted[:max_len] + "…"
    return redacted
