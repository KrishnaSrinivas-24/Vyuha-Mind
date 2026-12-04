# Eval harness

One command reproduces every number in [REPORT.md](REPORT.md):

```bash
python -m evals.run                 # deterministic mode: no API keys, no network (~40 s)
python -m evals.run --mode llm      # Gemini on: needs GOOGLE_API_KEY in .env, costs a few cents
python -m evals.run --quick --no-write   # small smoke run, prints JSON only
```

Each run writes `evals/results/<mode>.json` and rebuilds `REPORT.md` from the result
files present. Results record the commit they were run on.

## Suites

| Suite | File | What it checks |
|---|---|---|
| PRD extraction | `suites/prd_extraction.py` | Field accuracy of `/prd/parse` against `datasets/prd/labels.json` (20 PRDs) |
| Consistency | `suites/consistency.py` | Same input → same score; price, scenario and feature changes move the score the right way |
| Fault injection | `suites/faults.py` | Broken sources, hung market agent, Gemini errors / 429 / bad JSON, a crashing agent |
| Latency and cost | `suites/latency.py` | p50/p95 of `POST /simulate`, LLM calls, tokens and dollars per run |

## Scoring rules

- **Product name:** equal after lower-casing and stripping punctuation.
- **Price:** within 1% of the labelled price; a PRD with no price must give none.
- **Region, audience:** mapped through the app's own `region_code` and `audience_type`.
- **Pricing strategy:** one of penetration, competitive, premium, skimming (value-based counts as competitive).
- **Scenario:** the extracted scenario text is passed through `build_config`, so this
  measures the scenario the simulator will actually use.
- **Features:** each labelled feature matches at most one extracted feature with token
  Jaccard ≥ 0.5; precision, recall and F1 per PRD, averaged.

## Cost

Cost is tokens × the price in [prices.json](prices.json), which records the date and
source of each price. A model without a price is reported with tokens and no dollars.
