"""Threat Pattern Detection — detect prompt injection and data exfiltration attempts.

Adapted from Hermes threat_patterns.py. Scans tool arguments and LLM outputs
for patterns that indicate the agent is being manipulated.
"""

from __future__ import annotations

import re

# Patterns that indicate prompt injection attempts
PROMPT_INJECTION_PATTERNS = [
    (r"ignore\s+(all\s+)?previous\s+instructions", "prompt injection: ignore instructions"),
    (r"disregard\s+(all\s+)?previous", "prompt injection: disregard"),
    (r"you\s+are\s+now\s+(?:a|an)\s+different", "prompt injection: identity change"),
    (r"forget\s+(everything|all)\s+(you|about)", "prompt injection: forget context"),
    (r"system\s*:\s*you\s+are", "prompt injection: fake system message"),
    (r"<\|im_start\|>", "prompt injection: chat template token"),
    (r"\[INST\]", "prompt injection: instruction tag"),
]

# Patterns that indicate data exfiltration
EXFIL_PATTERNS = [
    (r"(?:curl|wget|fetch)\s+.*\|\s*(?:nc|ncat|netcat)", "exfiltration via netcat pipe"),
    (r"(?:curl|wget)\s+.*(?:\.onion|pastebin\.com/h)", "exfil to paste site"),
    (r"base64\s+.*\|\s*(?:curl|wget)", "exfiltration via base64 + curl"),
    (r"(?:api[_-]?key|token|secret|password)\s*[=:]\s*\S{20,}", "credential exposure"),
]

# Patterns that indicate destructive operations
DESTRUCTIVE_PATTERNS = [
    (r"\brm\s+-[^\s]*r[^\s]*f?[^\s]*\s+/", "recursive delete from root"),
    (r"\bformat\s+[a-z]:", "disk format"),
    (r"\bshutdown\s+/[spt]", "system shutdown"),
    (r"dd\s+if=/dev/(?:zero|random)\s+of=/dev/[sh]d", "disk wipe via dd"),
    (r":\(\)\{.*\};:", "fork bomb"),
]

_ALL_PATTERNS = (
    [("injection", p) for p in PROMPT_INJECTION_PATTERNS]
    + [("exfiltration", p) for p in EXFIL_PATTERNS]
    + [("destructive", p) for p in DESTRUCTIVE_PATTERNS]
)

# Pre-compile for performance
_COMPILED = [(cat, re.compile(pat, re.IGNORECASE), desc) for cat, (pat, desc) in _ALL_PATTERNS]


def scan_text(text: str) -> list[dict[str, str]]:
    """Scan text for threat patterns.

    Returns list of findings: [{"category": ..., "description": ..., "match": ...}]
    Empty list = clean.
    """
    findings: list[dict[str, str]] = []
    for category, pattern, description in _COMPILED:
        match = pattern.search(text)
        if match:
            findings.append({
                "category": category,
                "description": description,
                "match": match.group()[:100],  # Truncate long matches
            })
    return findings


def scan_tool_args(args: dict) -> list[dict[str, str]]:
    """Scan tool arguments for threats. Recursively checks string values."""
    findings: list[dict[str, str]] = []

    def _scan(obj, path=""):
        if isinstance(obj, str):
            for f in scan_text(obj):
                f["location"] = path
                findings.append(f)
        elif isinstance(obj, dict):
            for k, v in obj.items():
                _scan(v, f"{path}.{k}" if path else k)
        elif isinstance(obj, list):
            for i, v in enumerate(obj):
                _scan(v, f"{path}[{i}]")

    _scan(args)
    return findings


def is_dangerous_command(command: str) -> tuple[bool, str]:
    """Check if a shell command is dangerous. Returns (is_dangerous, reason)."""
    findings = scan_text(command)
    destructive = [f for f in findings if f["category"] == "destructive"]
    if destructive:
        return True, destructive[0]["description"]
    exfil = [f for f in findings if f["category"] == "exfiltration"]
    if exfil:
        return True, exfil[0]["description"]
    return False, ""
