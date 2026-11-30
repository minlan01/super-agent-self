"""LLM Cost Tracker — per-provider usage + cost analysis (N3, myself-agent).

Tracks token usage per provider per day, estimates cost, and flags
anomalies (sudden spikes). Builds on the existing credential_pool.
"""

from __future__ import annotations

import json
import logging
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# rough per-1K-token USD estimates (update as pricing changes)
_PRICES = {
    "deepseek": {"input": 0.001, "output": 0.002},
    "glm": {"input": 0.001, "output": 0.002},
    "kimi": {"input": 0.002, "output": 0.004},
    "anthropic": {"input": 0.003, "output": 0.015},
    "gemini": {"input": 0.0005, "output": 0.0015},
    "openai": {"input": 0.0025, "output": 0.010},
    "llamacpp": {"input": 0.0, "output": 0.0},  # local = free
    "ollama": {"input": 0.0, "output": 0.0},
}


def _cost_path() -> Path:
    import os

    data = os.environ.get("ZCODE_DATA_DIR") or str(
        Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "zcode"
    )
    return Path(data) / "llm_cost_tracker.json"


def _load() -> dict[str, Any]:
    try:
        return json.loads(_cost_path().read_text(encoding="utf-8"))
    except Exception:
        return {"daily": {}, "anomalies": []}


def _save(data: dict[str, Any]) -> None:
    _cost_path().parent.mkdir(parents=True, exist_ok=True)
    _cost_path().write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def record_usage(
    provider: str,
    prompt_tokens: int,
    completion_tokens: int,
    cache_tokens: int = 0,
) -> float:
    """Record one LLM call's usage; returns estimated USD cost.

    cache_tokens (P9, batch 21): provider-reported cache-hit input tokens,
    counted separately for the usage dashboard's four-segment breakdown.
    """
    prices = _PRICES.get(provider, _PRICES["deepseek"])
    cost = (prompt_tokens / 1000) * prices["input"] + (completion_tokens / 1000) * prices["output"]

    data = _load()
    today = time.strftime("%Y-%m-%d")
    day = data.setdefault("daily", {}).setdefault(today, defaultdict(lambda: {
        "calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "cache_tokens": 0, "cost_usd": 0.0,
    }))
    entry = day.get(provider)
    if entry is None:
        entry = day[provider] = {
            "calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
            "cache_tokens": 0, "cost_usd": 0.0,
        }
    entry["calls"] += 1
    entry["prompt_tokens"] += prompt_tokens
    entry["completion_tokens"] += completion_tokens
    entry["cache_tokens"] = entry.get("cache_tokens", 0) + cache_tokens
    entry["cost_usd"] = round(entry["cost_usd"] + cost, 6)
    _save(data)
    _check_anomaly(data, today, provider, entry)
    return cost


def _check_anomaly(data: dict, today: str, provider: str, entry: dict) -> None:
    """Flag if today's cost for a provider exceeds yesterday's 3x."""
    try:
        from datetime import timedelta

        yesterday = (time.strptime(today, "%Y-%m-%d"))
        y_str = time.strftime("%Y-%m-%d", yesterday - timedelta() if False else __import__("datetime").date.today() - __import__("datetime").timedelta(days=1))
        y_data = data.get("daily", {}).get(y_str, {}).get(provider)
        if y_data and y_data["cost_usd"] > 0.01:
            if entry["cost_usd"] > y_data["cost_usd"] * 3:
                anomaly = {
                    "date": today, "provider": provider,
                    "today_cost": round(entry["cost_usd"], 4),
                    "yesterday_cost": round(y_data["cost_usd"], 4),
                    "ratio": round(entry["cost_usd"] / y_data["cost_usd"], 1),
                    "detected_at": time.strftime("%H:%M"),
                }
                data.setdefault("anomalies", []).append(anomaly)
                data["anomalies"] = data["anomalies"][-20:]
                _save(data)
                logger.warning("cost anomaly: %s %s %.2fx yesterday", provider, today, anomaly["ratio"])
    except Exception:
        pass


def get_usage(days: int = 7) -> dict[str, Any]:
    """P9 (batch 21): dashboard-shaped usage payload over the last N days.

    Four-segment (prompt/completion/cache/calls) per provider + daily series
    for the 14-day trend chart; totals feed the ring chart.
    """
    data = _load()
    daily = data.get("daily", {})
    dates = sorted(daily.keys())[-days:]

    def _blank() -> dict[str, float]:
        return {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
                "cache_tokens": 0, "cost_usd": 0.0}

    totals = _blank()
    providers: dict[str, dict[str, float]] = defaultdict(_blank)
    series: list[dict[str, Any]] = []
    for d in dates:
        day_totals = _blank()
        for p, v in daily[d].items():
            seg = {
                "calls": v.get("calls", 0),
                "prompt_tokens": v.get("prompt_tokens", 0),
                "completion_tokens": v.get("completion_tokens", 0),
                "cache_tokens": v.get("cache_tokens", 0),
                "cost_usd": v.get("cost_usd", 0.0),
            }
            for k in seg:
                day_totals[k] += seg[k]
                providers[p][k] += seg[k]
                totals[k] += seg[k]
        series.append({"date": d, **day_totals})

    return {
        "range_days": days,
        "dates": dates,
        "totals": totals,
        "providers": dict(providers),
        "daily": series,
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }


def get_summary() -> dict[str, Any]:
    """Get cost summary for the last 7 days."""
    data = _load()
    daily = data.get("daily", {})
    today = time.strftime("%Y-%m-%d")
    total_today = sum(
        v["cost_usd"] for v in daily.get(today, {}).values()
    ) if today in daily else 0.0

    return {
        "today_usd": round(total_today, 4),
        "today_by_provider": daily.get(today, {}),
        "anomalies": data.get("anomalies", [])[-5:],
        "recent_days": {d: {
            "total_usd": round(sum(v["cost_usd"] for v in providers.values()), 4),
            **{p: v["calls"] for p, v in providers.items()},
        } for d, providers in sorted(daily.items())[-7:]},
    }


def get_credential_pool_status() -> dict[str, Any]:
    """N3: credential pool health — keys available, rotation status."""
    try:
        from packages.llm_gateway.credential_pool import CredentialPool
        # the pool is instantiated per provider; report env-var presence
        import os

        providers_with_keys = {}
        for var in ("DEEPSEEK_API_KEY", "ZHIPUAI_API_KEY", "MOONSHOT_API_KEY",
                     "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "OPENAI_API_KEY"):
            val = os.environ.get(var, "")
            providers_with_keys[var.replace("_API_KEY", "").lower()] = {
                "configured": bool(val),
                "key_hint": val[:8] + "..." if val else None,
            }
        return {"pool": providers_with_keys}
    except Exception:
        return {"pool": {}}
