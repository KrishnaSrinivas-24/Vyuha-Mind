"""A fixed grid of simulation inputs shared by the consistency, fault and latency suites."""

from __future__ import annotations

import itertools
from typing import Any, Dict, List

REFERENCE = {"India": 5000.0, "US": 60.0, "EU": 55.0}

PRODUCTS = [
    ("Electric Cooker", "Induction cooker for home kitchens", ["fast heating", "auto shutoff", "timer"]),
    ("Fleet Router", "Route optimisation SaaS for delivery fleets", ["route optimisation", "fuel tracking", "driver app"]),
    ("Smart Ring", "Sleep and recovery tracking ring", ["sleep staging", "heart rate", "7-day battery"]),
]
SCENARIOS = ["Stable market", "Economic boom and strong growth", "Recession and layoffs", "LPG crisis energy shortage"]
REGIONS = ["India", "US", "EU"]
STRATEGIES = ["Penetration", "Value-Based", "Premium"]
AUDIENCES = ["budget", "middle class", "premium"]


def make_input(product=0, scenario="Stable market", region="India", price_ratio=1.0,
               strategy="Value-Based", audience="middle class", n_features=3) -> Dict[str, Any]:
    name, desc, feats = PRODUCTS[product]
    features = (feats + [f"extra feature {i}" for i in range(10)])[:n_features]
    return {
        "product_name": name,
        "product_description": desc,
        "features": features,
        "price": round(REFERENCE[region] * price_ratio, 2),
        "pricing_strategy": strategy,
        "target_audience": audience,
        "market_scenario": scenario,
        "region": region,
    }


def grid(limit: int | None = None) -> List[Dict[str, Any]]:
    """Product x scenario x region x strategy (108 inputs), audience rotated, in a stable order."""
    rows = []
    for i, (p, s, r, st) in enumerate(itertools.product(range(len(PRODUCTS)), SCENARIOS, REGIONS, STRATEGIES)):
        rows.append(make_input(product=p, scenario=s, region=r, strategy=st, audience=AUDIENCES[i % 3]))
    return rows[:limit] if limit else rows
