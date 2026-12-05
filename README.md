# Vyuha-Mind: Multi-Agent Product Strategy Simulator

[![Python 3.9+](https://img.shields.io/badge/Python-3.9%2B-blue)](https://www.python.org/downloads/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.135.2-green)](https://fastapi.tiangolo.com/)
[![React](https://img.shields.io/badge/React-18.3.1-61dafb)](https://react.dev/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](./LICENSE)

Vyuha-Mind stress-tests a product launch against a market scenario (for example, an LPG supply crisis in India) and returns a 0–100 viability score with a status band, per-step agent reasoning and a pricing recommendation.

Four agents (Market, Customer, Competitor, Investor) take turns updating a shared market state over several steps. Each agent is a **deterministic model with an optional, bounded LLM adjustment**: Gemini through the [google-genai SDK](https://github.com/googleapis/python-genai) (default model `gemini-3.5-flash-lite`), or a local Ollama model, can nudge an agent's numbers within fixed limits, and every LLM failure falls back to the deterministic value. That way a run always completes and stays explainable.

> Built during a hackathon in March 2026 as a team project.

---

## How it works

```
Input (product, price, features, scenario, region)
  │
  ▼
Market Analysis agent ── tries, in order:
  │   1. Free sources, fetched in parallel (4 s each): Google News RSS, Reddit RSS,
  │      Wikipedia pageviews, pytrends if installed
  │   2. Grok (xAI API, 8 s), if GROK_API_KEY is set
  │   3. The LLM (Gemini or Ollama), if ENABLE_LLM_AGENTS=true
  │   4. Scenario defaults (hand-set values per scenario, adjusted for region and pricing strategy)
  ▼
Simulation loop, up to N steps (agents run one after another each step):
  Customer agent   → demand, sentiment, price verdict
  Competitor agent → competition level, price response
  Investor agent   → confidence, risk, verdict, risk flags
  Stops early when demand changes by < 0.01 for 2 consecutive steps
  ▼
Evaluation → 0–100 score + status band
Recommendation → re-runs the loop at −20%, −10%, +0%, +10% price against the same market
```

### What the LLM does (and doesn't do)

| Agent | Deterministic core | LLM role when `ENABLE_LLM_AGENTS=true` | Bound |
|---|---|---|---|
| Market | Scenario defaults + region/strategy adjustments | Sets market variables if free sources and Grok both fail | Values clamped to [0, 1] |
| Customer | Demand formula from price pressure, market shift, features, competition | Proposes a demand adjustment, sentiment and reasoning | Adjustment clamped to ±0.3, blended 60/40 with the formula |
| Competitor | Threat model (demand × 0.6 + volatility × 0.4) → strategy tier | Proposes strategy, competition delta and price cut | Competition delta ≤ 0.35, price cut ≤ 20%, price floor 40% |
| Investor | Growth, profit and risk signals → confidence | Proposes confidence and risk adjustments, verdict, risk flags | Confidence ±0.2, risk −0.1 to +0.2 |

With `ENABLE_LLM_AGENTS=false` (the default; the older name `ENABLE_ADK_AGENTS` still works), the Customer, Competitor and Investor agents run fully deterministically.

Earlier versions used Google ADK for these calls. It was removed in December 2026: each call is a single JSON request that needs no agent framework, and ADK's Google Cloud dependencies pushed the deploy bundle to 603 MB, over Vercel's 500 MB function limit. Without it the dependencies install to about 150 MB.

**Choosing the LLM.** `LLM_PROVIDER=gemini` (default) calls Gemini through google-genai, asking for JSON that follows each agent's schema, and needs `GOOGLE_API_KEY`. `LLM_PROVIDER=ollama` sends the same prompts and JSON schemas to a local [Ollama](https://ollama.com) server instead (`OLLAMA_URL`, default `http://localhost:11434`; `OLLAMA_MODEL`, default `gemma4:e2b`): no key, no rate limits, no per-token cost. Same bounds, same fallbacks, same telemetry.

### Reliability

- Each Customer, Competitor and Investor call has a 12-second timeout (`AGENT_TIMEOUT_SECONDS`). The Market agent gets 25 seconds (`MARKET_TIMEOUT_SECONDS`), which is more than its tiers need together. If it still times out or fails, the run uses the scenario defaults, not neutral values.
- Agent output is checked for required keys. A timeout, exception or bad output is recorded as `agent_timeout:<agent>`, `agent_fail:<agent>` or `llm_parse_fail:<agent>`, and the previous state is kept for that step.
- Every response includes `diagnostics.step_agent_modes`, showing which mode (`deterministic`, `llm`, `grok`, `free_market_intel`, `deterministic_defaults`) produced each value.
- Every LLM call (Gemini or Ollama, Grok, PRD extraction) is recorded with model, input/output tokens, latency and outcome (`ok`, `parse_fail`, `rate_limited`, `server_error`, `error:<type>`). `/simulate` returns the per-call list in `diagnostics.llm_calls` and a summary in `diagnostics.llm` (call count, outcomes, token totals, p50/p95 latency). Dollar cost is left out on purpose: it is computed by the eval harness from these token counts and a dated price table.
- Each Gemini HTTP request is cut off after 10 s (`LLM_CALL_TIMEOUT_SECONDS`), so a stalled call cannot keep a worker busy after the agent timeout.
- A rate limit (429) or server error (5xx) is retried once after 2 s (`LLM_RETRY_BACKOFF_SECONDS`); both attempts are recorded.
- After 3 consecutive LLM failures a circuit breaker skips LLM calls for 30 s (`LLM_BREAKER_COOLDOWN_SECONDS`), then tries one call again. Skipped calls show up as `skipped_breaker_open` in `diagnostics.llm.outcomes`.
- Cost guards: `/simulate/monte-carlo` is capped at 200 runs × 20 steps, and its perturbed runs never call an LLM. POST requests are rate-limited per IP (`RATE_LIMIT_PER_MINUTE`, default 30).

### Scoring

```
score = 100 × ( 0.35·demand + 0.25·confidence + 0.20·(1 − competition)
              + 0.15·(1 − risk) + 0.05·(1 − volatility) )
```

The weights sum to 1, so the score spans 0–100. Bands: **HIGH_POTENTIAL** ≥ 85, **MODERATE_POTENTIAL** ≥ 65, **RISKY** ≥ 45, otherwise **NOT_RECOMMENDED**. `tests/test_evaluation.py` checks the range, that every band is reachable, and that the score moves the right way when each input changes.

---

## Evaluation status

`python -m evals.run` reproduces every number in [evals/REPORT.md](evals/REPORT.md). Deterministic mode (no LLM, no network) currently measures:

- **PRD extraction (heuristic parser):** the first eval run found 72% field accuracy on 20 development PRDs and 78% on 10 held-out PRDs written before any fix. It exposed real bugs: `$`/`€` prices read as missing, the document title taken as the product name, and a scenario classifier that read "no major supply shocks" as a supply crisis. After the fixes: 100% on both sets (95% CI 97–100% and 94–100%). Both sets are small, clean, and written by the same author, so this shows the fixes generalise to similar documents, not to messy real PRDs.
- **Consistency:** identical scores on repeat runs; a higher price never raised the score, and a boom never scored below a recession (27 pairs each). Adding features lowered the score in 22% of pairs: higher demand draws a stronger competitor response.
- **Fault injection:** 7 injected failures (sources down or hung, market agent hung, Gemini errors, 429s and non-JSON output, a crashing agent). Every run finished, reported the failure, and fell back to the deterministic score where designed to.
- **Latency:** `POST /simulate` p50 15 ms, p95 18 ms over 108 requests with no LLM calls (in process, on the machine in the report).

LLM mode runs with `--mode llm` (Gemini) or `--mode llm --provider ollama` (local model). Measured so far ([evals/results/llm-ollama.json](evals/results/llm-ollama.json), Gemma 4 E2B `gemma4:e2b-it-qat` on a laptop RTX 2050 with 4 GB VRAM, 2026-12-05):

- **PRD extraction with a local model:** the model handled 19 of 20 dev PRDs and 9 of 10 held-out PRDs; one call per set timed out and fell back to the heuristic parser. Field accuracy 100% on dev (120 fields) and 98.3% on held-out (60 fields; one product name wrong). Cost $0. Median time per PRD about 50 s, because the 4.3 GB model does not fit in 4 GB of VRAM and partly runs on the CPU.
- **Not measured yet:** the LLM agents during a simulation (the local run's agent replies were cut off before the JSON ended, fixed after that run) and Gemini (the free-tier daily quota ran out before a clean run). Simulation latency and cost with an LLM are therefore not reported.

### Prices across currencies

Prices are entered in local currency and mapped to a 0–1 `price_index` against a per-region reference price (`REFERENCE_PRICE` in `app/utils.py`: ₹5,000, $60, €55). Twice the reference maps to 1.0. These reference points are modelling assumptions, not market data. They make ₹6,000 in India and $72 in the US mean the same thing to the agents.

## Known limitations

- The deterministic agents are hand-tuned, not fitted to data. Competition starts from the scenario (higher in crowded, high-pressure markets), eases when the product poses little threat, and drifts back toward that starting level. In deterministic mode, across 5,760 input combinations, runs score 24–82: NOT_RECOMMENDED, RISKY and MODERATE_POTENTIAL all occur, but HIGH_POTENTIAL (≥ 85) does not, because a product strong enough to score that high always draws a reactive competitor. The band cut-offs will be revisited with eval-harness data.
- The competitor's price response is applied to the simulated product price, not tracked as a separate competitor price.
- Python threads can't be killed, so an agent call that times out keeps running in the background until its own HTTP timeout ends it.
- `/simulate/monte-carlo` perturbs market inputs by σ = 0.01, so its spread is small and reflects input noise only.
- `/recommend` runs four price variants through the full loop, LLM included when it's enabled.

---

## Tech stack

- **Backend:** Python, FastAPI, Pydantic, Google GenAI SDK (Gemini), Ollama (optional, local), httpx (Grok and free sources), pdfplumber / python-docx (PRD parsing), NumPy
- **Frontend:** React 18, Vite, TailwindCSS, ECharts, Recharts, Framer Motion (`AI-Product-Sim/frontend`)

## Quick start

```bash
git clone https://github.com/KrishnaSrinivas-24/Vyuha-Mind.git
cd Vyuha-Mind
python -m venv .venv
source .venv/bin/activate          # Windows: .\.venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env               # optional: add GOOGLE_API_KEY, set ENABLE_LLM_AGENTS=true, add GROK_API_KEY
uvicorn app.main:app --reload      # API docs at http://127.0.0.1:8000/docs
```

Frontend (in a second terminal):

```bash
cd AI-Product-Sim/frontend
npm install
npm run dev                         # http://localhost:5173
```

Tests (no API keys or network needed; they also run in GitHub Actions on every push):

```bash
python -m pytest tests
```

## API

| Method | Path | Purpose |
|---|---|---|
| GET | `/health` | Liveness check |
| POST | `/simulate` | Run a simulation and return history, agent logs, evaluation and recommendation |
| POST | `/pipeline/run` | Same as `/simulate`, with pipeline-style metadata |
| POST | `/recommend` | Compare price variants against a fixed market |
| POST | `/diagnostics/simulate` | Simulation with full per-step diagnostics |
| POST | `/simulate/monte-carlo` | Repeated runs with small input perturbations |
| POST | `/prd/parse` | Extract simulation input from a PDF, DOC/DOCX, TXT or MD PRD (Gemini) |
| GET | `/scenarios`, `/scenarios/lpg-crisis-2026`, `/scenarios/e10-e20-transition` | Built-in scenarios |
| WS | `/ws/simulation` | Streams simulation steps |

Example request:

```bash
curl -X POST http://127.0.0.1:8000/simulate -H "Content-Type: application/json" -d '{
  "input": {
    "product_name": "Electric Cooker",
    "product_description": "Induction-based electric cooker for home use",
    "features": ["fast heating", "low power consumption", "auto shutoff"],
    "price": 3000,
    "pricing_strategy": "penetration",
    "target_audience": "middle-class households",
    "market_scenario": "LPG shortage in India",
    "region": "India"
  },
  "num_steps": 5
}'
```

## Project layout

```
app/
  main.py               FastAPI app and endpoints
  orchestrator.py       Simulation loop, timeouts, fallbacks, diagnostics
  agents.py             Market, Customer, Competitor, Investor agents
  evaluation.py         0–100 score and status bands
  recommendation.py     Price-variant comparison
  llm_runtime.py        LLM calls (Gemini or Ollama): retry, circuit breaker, telemetry
  llm_telemetry.py      Per-run record of every LLM call (tokens, latency, outcome)
  prd_extractor.py      PRD -> simulation input (Gemini, heuristic fallback)
  grok_market.py        Grok (xAI) market analysis
  free_market_intel.py  News/Reddit/Wikipedia signals
  input_handler.py      Input validation and normalisation
  utils.py              Scenario defaults and helpers
AI-Product-Sim/frontend/  React "War Room" dashboard
docs/                   Scenario PRDs
tests/                  API, diagnostics, scoring and reliability tests
evals/                  Eval harness, labelled PRDs, results and REPORT.md
```

## Resources

- Project assets and slides: [Google Drive folder](https://drive.google.com/drive/folders/1ES2mXXCWrBqfzyGqjR9yEwTbyqSp_JD8?usp=sharing)

## License

MIT. See [LICENSE](./LICENSE).
