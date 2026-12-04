"""Shared helpers for the eval suites: statistics, pricing and timing."""

from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

EVALS_DIR = Path(__file__).resolve().parent
PRICES = json.loads((EVALS_DIR / "prices.json").read_text(encoding="utf-8"))


def percentile(values: List[float], pct: float) -> Optional[float]:
    """Nearest-rank percentile, the same method the API's telemetry uses."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil(pct / 100.0 * len(ordered)))
    return round(ordered[rank - 1], 1)


def wilson_interval(successes: int, total: int, z: float = 1.96) -> List[Optional[float]]:
    """95% Wilson score interval for a proportion; honest error bars on small samples."""
    if total == 0:
        return [None, None]
    p = successes / total
    denom = 1 + z * z / total
    centre = (p + z * z / (2 * total)) / denom
    half = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total)) / denom
    return [round(max(0.0, centre - half), 3), round(min(1.0, centre + half), 3)]


def rate(successes: int, total: int) -> Dict[str, Any]:
    return {
        "rate": round(successes / total, 3) if total else None,
        "n": total,
        "ci95": wilson_interval(successes, total),
    }


def cost_usd(calls: Iterable[Dict[str, Any]]) -> Dict[str, Any]:
    """Dollar cost of recorded LLM calls from token counts and prices.json."""
    total = 0.0
    unpriced_models = set()
    calls_without_usage = 0
    for call in calls:
        if call.get("outcome") == "skipped_breaker_open":
            continue  # never sent, costs nothing
        if call.get("provider") == "ollama":
            continue  # runs on your own machine: no per-token price (electricity not counted)
        model = call.get("model")
        price = PRICES.get(model) if model else None
        if price is None:
            unpriced_models.add(model)
            continue
        if call.get("input_tokens") is None and call.get("output_tokens") is None:
            calls_without_usage += 1
            continue
        total += (call.get("input_tokens") or 0) / 1e6 * price["input_per_m"]
        total += (call.get("output_tokens") or 0) / 1e6 * price["output_per_m"]
    return {
        "usd": round(total, 6),
        "unpriced_models": sorted(m for m in unpriced_models if m),
        "calls_without_usage": calls_without_usage,
    }


def norm(text: Any) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).strip()


def tokens(text: Any) -> set:
    return set(norm(text).split())


def outcome_counts(calls: Iterable[Dict[str, Any]]) -> Dict[str, int]:
    """How many recorded LLM calls ended ok, timed out, failed, or were skipped."""
    counts: Dict[str, int] = {}
    for call in calls:
        key = call.get("outcome") or "unknown"
        counts[key] = counts.get(key, 0) + 1
    return dict(sorted(counts.items()))
