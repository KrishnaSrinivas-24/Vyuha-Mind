"""Suite 2: consistency.

* Repeatability: the same input run several times should give the same score.
  Deterministic mode must be exactly repeatable; LLM mode reports the spread.
* Metamorphic relations: changes with a known direction must not move the score
  the wrong way (beyond a tolerance): a higher price, a recession instead of a
  boom, fewer features.
"""

from __future__ import annotations

import statistics
from typing import Any, Dict, List

from app.evaluation import evaluate
from app.input_handler import build_config
from app.orchestrator import run_simulation

from evals.common import rate
from evals.inputs import PRODUCTS, REGIONS, grid, make_input

STEPS = 5


def score(raw: Dict[str, Any]) -> int:
    sim = run_simulation(build_config(raw), num_steps=STEPS)
    return int(evaluate(sim["final_state"], sim["history"])["success_score"])


def run(mode: str, repeats: int, repeat_inputs: int) -> Dict[str, Any]:
    tolerance = 0 if mode == "deterministic" else 2

    spreads: List[float] = []
    identical = 0
    for raw in grid(limit=repeat_inputs):
        scores = [score(raw) for _ in range(repeats)]
        spreads.append(max(scores) - min(scores))
        identical += len(set(scores)) == 1

    relations: Dict[str, List[bool]] = {"price_up_not_better": [], "boom_not_worse_than_recession": [], "more_features_not_worse": []}
    examples: Dict[str, List[Dict[str, Any]]] = {k: [] for k in relations}
    for p in range(len(PRODUCTS)):
        for region in REGIONS:
            for strategy in ["Penetration", "Value-Based", "Premium"]:
                base = dict(product=p, region=region, strategy=strategy)
                cheap, dear = score(make_input(price_ratio=0.8, **base)), score(make_input(price_ratio=1.6, **base))
                ok = dear <= cheap + tolerance
                relations["price_up_not_better"].append(ok)
                if not ok:
                    examples["price_up_not_better"].append({**base, "price_0.8x": cheap, "price_1.6x": dear})

                boom = score(make_input(scenario="Economic boom and strong growth", **base))
                rec = score(make_input(scenario="Recession and layoffs", **base))
                ok = boom + tolerance >= rec
                relations["boom_not_worse_than_recession"].append(ok)
                if not ok:
                    examples["boom_not_worse_than_recession"].append({**base, "boom": boom, "recession": rec})

                few, many = score(make_input(n_features=1, **base)), score(make_input(n_features=6, **base))
                ok = many + tolerance >= few
                relations["more_features_not_worse"].append(ok)
                if not ok:
                    examples["more_features_not_worse"].append({**base, "1_feature": few, "6_features": many})

    return {
        "repeatability": {
            "inputs": repeat_inputs,
            "repeats": repeats,
            "identical_scores": rate(identical, repeat_inputs),
            "max_spread_points": max(spreads) if spreads else None,
            "mean_spread_points": round(statistics.mean(spreads), 2) if spreads else None,
        },
        "tolerance_points": tolerance,
        "relations": {k: rate(sum(v), len(v)) for k, v in relations.items()},
        "violations": {k: v[:5] for k, v in examples.items() if v},
    }
