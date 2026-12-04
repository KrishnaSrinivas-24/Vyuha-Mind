"""Suite 1: PRD extraction accuracy against hand-labelled PRDs.

Runs ``app.prd_extractor.extract_prd_fields`` on every PRD in
``evals/datasets/prd`` (development set) or ``evals/datasets/prd_holdout``
(held-out set) and compares each field with ``labels.json``.
Deterministic mode measures the heuristic parser; LLM mode measures Gemini
(with the heuristic as its fallback, which is counted, not hidden).
"""

from __future__ import annotations

import json
import time
from typing import Any, Dict, List

from app import llm_telemetry
from app.input_handler import build_config
from app.prd_extractor import extract_prd_fields
from app.utils import audience_type, region_code

from evals.common import outcome_counts, EVALS_DIR, cost_usd, norm, percentile, rate, tokens

CATEGORICAL = ["product_name", "price", "region", "pricing_strategy", "target_audience", "scenario_tag"]

STRATEGY_SYNONYMS = {
    "penetration": "penetration",
    "penetration pricing": "penetration",
    "premium": "premium",
    "premium pricing": "premium",
    "skimming": "skimming",
    "price skimming": "skimming",
    "competitive": "competitive",
    "competitive pricing": "competitive",
    "value based": "competitive",
}


def _strategy(value: Any) -> str:
    return STRATEGY_SYNONYMS.get(norm(value), norm(value))


def _scenario_tag(extracted: Dict[str, Any]) -> str:
    """Scenario as the simulator would see it: run the extracted text through build_config."""
    raw = {
        "product_name": extracted.get("product_name") or "x",
        "product_description": extracted.get("product_description") or "x",
        "features": [str(f) for f in (extracted.get("features") or [])],
        "price": extracted.get("price") or 1,
        "pricing_strategy": str(extracted.get("pricing_strategy") or ""),
        "target_audience": str(extracted.get("target_audience") or ""),
        "market_scenario": str(extracted.get("market_scenario") or ""),
        "region": str(extracted.get("region") or ""),
    }
    return build_config(raw)["market"]["scenario_tag"]


def _price_ok(got: Any, gold: Any) -> bool:
    if gold is None:
        return got in (None, "", 0)
    try:
        return abs(float(got) - float(gold)) <= 0.01 * float(gold)
    except (TypeError, ValueError):
        return False


def _feature_prf(got: List[Any], gold: List[str]) -> Dict[str, float]:
    """Greedy one-to-one match on token Jaccard >= 0.5."""
    got_sets = [tokens(g) for g in (got or []) if tokens(g)]
    gold_sets = [tokens(g) for g in gold]
    used = set()
    matched = 0
    for gs in gold_sets:
        best, best_j = None, 0.0
        for i, cand in enumerate(got_sets):
            if i in used:
                continue
            j = len(gs & cand) / len(gs | cand)
            if j > best_j:
                best, best_j = i, j
        if best is not None and best_j >= 0.5:
            used.add(best)
            matched += 1
    precision = matched / len(got_sets) if got_sets else 0.0
    recall = matched / len(gold_sets) if gold_sets else 0.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    return {"precision": precision, "recall": recall, "f1": f1}


def score_one(extracted: Dict[str, Any], gold: Dict[str, Any]) -> Dict[str, Any]:
    checks = {
        "product_name": norm(extracted.get("product_name")) == norm(gold["product_name"]),
        "price": _price_ok(extracted.get("price"), gold["price"]),
        "region": region_code(str(extracted.get("region") or "")) == gold["region"],
        "pricing_strategy": _strategy(extracted.get("pricing_strategy")) == gold["pricing_strategy"],
        "target_audience": audience_type(str(extracted.get("target_audience") or "")) == gold["target_audience"],
        "scenario_tag": _scenario_tag(extracted) == gold["scenario_tag"],
    }
    return {"checks": checks, "features": _feature_prf(extracted.get("features"), gold["features"])}


def run(mode: str, dataset: str = "prd") -> Dict[str, Any]:
    folder = EVALS_DIR / "datasets" / dataset
    labels = json.loads((folder / "labels.json").read_text(encoding="utf-8"))
    rows = []
    latencies = []
    all_calls: List[Dict[str, Any]] = []
    for name in sorted(k for k in labels if not k.startswith("_")):
        text = (folder / name).read_text(encoding="utf-8")
        token = llm_telemetry.start_run()
        started = time.perf_counter()
        extracted = extract_prd_fields(text)
        latencies.append((time.perf_counter() - started) * 1000.0)
        all_calls.extend(llm_telemetry.end_run(token))
        scored = score_one(extracted, labels[name])
        rows.append({
            "prd": name,
            "extraction_mode": extracted.get("extraction_mode"),
            "checks": scored["checks"],
            "features_f1": round(scored["features"]["f1"], 3),
            "misses": {k: {"got": extracted.get(k if k != "scenario_tag" else "market_scenario"), "gold": labels[name][k]}
                       for k, ok in scored["checks"].items() if not ok},
        })

    n = len(rows)
    per_field = {f: rate(sum(r["checks"][f] for r in rows), n) for f in CATEGORICAL}
    field_total = sum(sum(r["checks"].values()) for r in rows)
    modes = {}
    for r in rows:
        modes[r["extraction_mode"]] = modes.get(r["extraction_mode"], 0) + 1
    return {
        "dataset": dataset,
        "n_prds": n,
        "extraction_modes": modes,
        "field_accuracy": rate(field_total, n * len(CATEGORICAL)),
        "per_field": per_field,
        "all_fields_correct": rate(sum(all(r["checks"].values()) for r in rows), n),
        "features_f1_mean": round(sum(r["features_f1"] for r in rows) / n, 3),
        "latency_ms": {"p50": percentile(latencies, 50), "p95": percentile(latencies, 95)},
        "llm": {"calls": len(all_calls), "outcomes": outcome_counts(all_calls), "cost": cost_usd(all_calls)},
        "rows": rows,
    }
