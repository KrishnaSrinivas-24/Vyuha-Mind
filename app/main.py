from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from collections import defaultdict, deque
from copy import deepcopy
from pathlib import Path
from typing import Any, Dict, List
from uuid import uuid4

# Load .env before importing app modules: they read ENABLE_LLM_AGENTS, GEMINI_MODEL
# and API keys at import time.
try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:  # pragma: no cover
    pass

import numpy as np
from fastapi import Request
from fastapi.responses import JSONResponse
from fastapi import FastAPI, HTTPException, UploadFile, File, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from docx import Document
import pdfplumber

from app.evaluation import evaluate
from app.input_handler import build_config
from app.llm_runtime import active_model, llm_agents_enabled, llm_provider
from app.models import EngineStatus, RecommendRequest, SimulateRequest, SimulateResponse, PRDParseResponse
from app.orchestrator import run_simulation, run_simulation_with_fixed_market
from app.recommendation import recommend
from app.prd_extractor import extract_prd_fields
from app import llm_telemetry
from app.utils import LPG_CRISIS_2026, E10_E20_TRANSITION, SCENARIO_DEFAULTS

app = FastAPI(title="Product Strategy Simulator", version="2.0.0")
ROOT_DIR = Path(__file__).resolve().parents[1]
WARROOM_HTML = ROOT_DIR / "warroom-ui.html"

_cors_origins = [o.strip() for o in os.getenv("CORS_ORIGINS", "*").split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials="*" not in _cors_origins,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Simple in-memory, per-IP limit on POST requests (each can trigger many LLM calls).
RATE_LIMIT_PER_MINUTE = int(os.getenv("RATE_LIMIT_PER_MINUTE", "30"))
_request_log: Dict[str, deque] = defaultdict(deque)
_rate_lock = threading.Lock()


@app.middleware("http")
async def rate_limit(request: Request, call_next):
    if request.method == "POST" and RATE_LIMIT_PER_MINUTE > 0:
        ip = request.client.host if request.client else "unknown"
        now = time.monotonic()
        with _rate_lock:
            log = _request_log[ip]
            while log and now - log[0] > 60.0:
                log.popleft()
            if len(log) >= RATE_LIMIT_PER_MINUTE:
                return JSONResponse(status_code=429, content={"detail": "rate_limited"})
            log.append(now)
    return await call_next(request)


@app.get("/health", response_model=EngineStatus)
def health() -> EngineStatus:
    enabled = llm_agents_enabled()
    return EngineStatus(
        status="ok",
        llm_agents=enabled,
        llm_provider=llm_provider() if enabled else None,
        llm_model=active_model() if enabled else None,
        grok_configured=bool(os.getenv("GROK_API_KEY") or os.getenv("XAI_API_KEY")),
    )


@app.get("/")
def warroom_dashboard() -> FileResponse:
    if not WARROOM_HTML.exists():
        raise HTTPException(status_code=404, detail="warroom_ui_not_found")
    return FileResponse(str(WARROOM_HTML))


@app.post("/prd/parse", response_model=PRDParseResponse)
async def parse_prd(file: UploadFile = File(...)) -> PRDParseResponse:
    """Parse PRD file (PDF, DOC, DOCX, TXT, MD) and extract product information using Gemini."""
    try:
        # Read file content
        content = await file.read()
        filename = file.filename.lower()
        
        if not content:
            raise HTTPException(status_code=400, detail="File is empty.")
        
        # Extract text based on file type
        text_content = ""
        
        if filename.endswith('.pdf'):
            try:
                import io
                pdf_file = io.BytesIO(content)
                with pdfplumber.open(pdf_file) as pdf:
                    for page in pdf.pages:
                        text_content += page.extract_text() or ""
                        text_content += "\n"
            except Exception as e:
                raise HTTPException(status_code=400, detail=f"Failed to parse PDF: {str(e)}") from e
        
        elif filename.endswith(('.doc', '.docx')):
            try:
                import io
                doc_file = io.BytesIO(content)
                doc = Document(doc_file)
                for paragraph in doc.paragraphs:
                    text_content += paragraph.text + "\n"
                for table in doc.tables:
                    for row in table.rows:
                        for cell in row.cells:
                            text_content += cell.text + " | "
                    text_content += "\n"
            except Exception as e:
                raise HTTPException(status_code=400, detail=f"Failed to parse DOC/DOCX: {str(e)}") from e
        
        elif filename.endswith(('.txt', '.md')):
            try:
                text_content = content.decode('utf-8')
            except UnicodeDecodeError:
                raise HTTPException(status_code=400, detail="Invalid file encoding. Please use UTF-8.")
        
        else:
            raise HTTPException(
                status_code=400,
                detail="Unsupported file type. Please use: PDF, DOC, DOCX, TXT, or MD"
            )
        
        if not text_content.strip():
            raise HTTPException(status_code=400, detail="No text content could be extracted from file.")
        
        parsed = extract_prd_fields(text_content)

        # Validate and construct response
        result = PRDParseResponse(
            product_name=parsed.get("product_name", "Untitled Product"),
            product_description=parsed.get("product_description", "No description available"),
            features=parsed.get("features", ["Core capability"]),
            price=parsed.get("price"),
            pricing_strategy=parsed.get("pricing_strategy", "competitive"),
            target_audience=parsed.get("target_audience", "middle_income"),
            market_scenario=parsed.get("market_scenario", "Standard market conditions"),
            region=parsed.get("region", "IN"),
            extraction_confidence=parsed.get("extraction_confidence", 0.8),
            warnings=parsed.get("warnings", []),
        )
        
        return result
        
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"PRD parsing error: {str(e)}") from e


@app.post("/simulate", response_model=SimulateResponse)
def simulate(payload: SimulateRequest) -> SimulateResponse:
    try:
        config = build_config(payload.input.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    sim = run_simulation(config, num_steps=payload.num_steps)
    evaluation = evaluate(sim["final_state"], sim["history"])

    market_values: Dict[str, Any] = {
        "fuel_price_index": sim["final_state"]["fuel_price_index"],
        "supply_disruption": sim["final_state"]["supply_disruption"],
        "demand_shift": sim["final_state"]["demand_shift"],
        "market_volatility": sim["final_state"]["market_volatility"],
        "price_sensitivity": sim["final_state"]["price_sensitivity"],
        "market_pressure": sim["final_state"]["market_pressure"],
        "consumer_stress": sim["final_state"]["consumer_stress"],
        "feature_score": sim["final_state"]["feature_score"],
    }

    recommendation = recommend(
        config=config,
        original_score=evaluation["success_score"],
        market_context_values=market_values,
        market_context=sim.get("market_context", {}),
        trends=evaluation.get("trends", {}),
        num_steps=payload.num_steps,
    )

    return SimulateResponse(
        simulation_id=str(uuid4()),
        steps_run=len(sim["history"]),
        history=sim["history"],
        agent_logs=sim["agent_logs"],
        market_context=sim["market_context"],
        evaluation=evaluation,
        recommendation=recommendation,
        final_state=sim["final_state"],
        warnings=config.get("warnings", []) + sim.get("warnings", []),
        diagnostics=sim.get("diagnostics", {}),
    )


@app.post("/pipeline/run")
def run_pipeline(payload: SimulateRequest) -> Dict[str, Any]:
    try:
        config = build_config(payload.input.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    sim = run_simulation(config, num_steps=payload.num_steps)
    evaluation = evaluate(sim["final_state"], sim["history"])

    market_values: Dict[str, Any] = {
        "fuel_price_index": sim["final_state"]["fuel_price_index"],
        "supply_disruption": sim["final_state"]["supply_disruption"],
        "demand_shift": sim["final_state"]["demand_shift"],
        "market_volatility": sim["final_state"]["market_volatility"],
        "price_sensitivity": sim["final_state"]["price_sensitivity"],
        "market_pressure": sim["final_state"]["market_pressure"],
        "consumer_stress": sim["final_state"]["consumer_stress"],
        "feature_score": sim["final_state"]["feature_score"],
    }

    recommendation = recommend(
        config=config,
        original_score=evaluation["success_score"],
        market_context_values=market_values,
        market_context=sim.get("market_context", {}),
        trends=evaluation.get("trends", {}),
        num_steps=payload.num_steps,
    )

    return {
        "pipeline_id": str(uuid4()),
        "input_handler": {
            "normalized_config": config,
            "warnings": config.get("warnings", []),
        },
        "orchestrator": {
            "steps_requested": payload.num_steps,
            "steps_run": len(sim["history"]),
            "warnings": sim.get("warnings", []),
            "diagnostics": sim.get("diagnostics", {}),
        },
        "market_analyzer_agent": {
            "market_context": sim.get("market_context", {}),
            "market_state": {
                "fuel_price_index": sim["final_state"].get("fuel_price_index", 0.0),
                "supply_disruption": sim["final_state"].get("supply_disruption", 0.0),
                "demand_shift": sim["final_state"].get("demand_shift", 0.0),
                "market_volatility": sim["final_state"].get("market_volatility", 0.0),
                "price_sensitivity": sim["final_state"].get("price_sensitivity", 0.0),
                "market_pressure": sim["final_state"].get("market_pressure", 0.0),
                "consumer_stress": sim["final_state"].get("consumer_stress", 0.0),
            },
        },
        "simulation_loop": {
            "history": sim.get("history", []),
            "agent_logs": sim.get("agent_logs", []),
            "final_state": sim.get("final_state", {}),
        },
        "evaluation_engine": evaluation,
        "recommendation_engine": recommendation,
    }


@app.post("/recommend")
def recommend_endpoint(payload: RecommendRequest) -> Dict[str, Any]:
    required_keys = [
        "fuel_price_index",
        "supply_disruption",
        "demand_shift",
        "market_volatility",
        "price_sensitivity",
        "market_pressure",
        "consumer_stress",
        "feature_score",
    ]

    if payload.current_state:
        market_values = {k: payload.current_state.get(k, 0.5) for k in required_keys}
    else:
        market_values = {k: 0.5 for k in required_keys}

    try:
        return recommend(
            config=payload.config,
            original_score=payload.current_score,
            market_context_values=market_values,
            market_context=payload.market_context,
            num_steps=payload.num_steps,
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"recommendation_failed:{exc}") from exc


@app.post("/diagnostics/simulate")
def simulate_diagnostics(payload: SimulateRequest) -> Dict[str, Any]:
    try:
        config = build_config(payload.input.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    sim = run_simulation(config, num_steps=payload.num_steps)
    evaluation = evaluate(sim["final_state"], sim["history"])

    return {
        "simulation_id": str(uuid4()),
        "steps_run": len(sim["history"]),
        "market_context": sim.get("market_context", {}),
        "warnings": config.get("warnings", []) + sim.get("warnings", []),
        "diagnostics": sim.get("diagnostics", {}),
        "evaluation": {
            "success_score": evaluation.get("success_score"),
            "status": evaluation.get("status"),
            "trends": evaluation.get("trends", {}),
        },
    }


# ── March 2026 LPG Crisis Scenario Endpoint ──────────────────────────
@app.get("/scenarios/lpg-crisis-2026")
def get_lpg_crisis_scenario() -> Dict[str, Any]:
    """Return full metadata for the March 2026 South Asian LPG Crisis."""
    return LPG_CRISIS_2026


# ── E10/E20 Fuel Transition Scenario Endpoint ────────────────────────
@app.get("/scenarios/e10-e20-transition")
def get_e10_e20_scenario() -> Dict[str, Any]:
    """Return full metadata for the E10/E20 Fuel Transition Crisis."""
    return E10_E20_TRANSITION


# ── List All Available Scenarios ──────────────────────────────────────
@app.get("/scenarios")
def list_scenarios() -> Dict[str, Any]:
    """Return a list of all available pre-planned stress-test scenarios."""
    return {
        "scenarios": [
            {
                "id": "lpg_crisis_2026",
                "name": LPG_CRISIS_2026["name"],
                "description": LPG_CRISIS_2026["description"],
                "type": "macro_shock",
            },
            {
                "id": "e10_e20_transition",
                "name": E10_E20_TRANSITION["name"],
                "description": E10_E20_TRANSITION["description"],
                "type": "regulatory_shift",
            },
        ]
    }


# ── Monte Carlo Simulation Endpoint ──────────────────────────────────
MONTE_CARLO_MAX_RUNS = 200
MONTE_CARLO_MAX_STEPS = 20


@app.post("/simulate/monte-carlo")
def run_monte_carlo(payload: SimulateRequest, num_runs: int = 200) -> Dict[str, Any]:
    """Run N deterministic micro-simulations with random market perturbations (σ=0.01).

    Capped at MONTE_CARLO_MAX_RUNS runs and MONTE_CARLO_MAX_STEPS steps, and the
    perturbed runs never call an LLM, so one request has a bounded cost.
    Returns distribution statistics: mean, std, percentiles for the score.
    """
    try:
        config = build_config(payload.input.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    num_runs = max(10, min(num_runs, MONTE_CARLO_MAX_RUNS))
    num_steps = min(payload.num_steps, MONTE_CARLO_MAX_STEPS)
    scores: List[float] = []
    rng = np.random.default_rng(42)

    # Run the base simulation once to get market context values
    base_sim = run_simulation(config, num_steps=num_steps)
    base_market: Dict[str, Any] = {
        k: base_sim["final_state"][k]
        for k in [
            "fuel_price_index", "supply_disruption", "demand_shift",
            "market_volatility", "price_sensitivity", "market_pressure",
            "consumer_stress", "feature_score",
        ]
    }

    with llm_telemetry.llm_off():
        for _ in range(num_runs):
            perturbed = deepcopy(base_market)
            for key in perturbed:
                noise = rng.normal(0, 0.01)
                perturbed[key] = max(0.0, min(1.0, float(perturbed[key]) + noise))
            try:
                state, history = run_simulation_with_fixed_market(
                    deepcopy(config), perturbed, num_steps,
                )
                ev = evaluate(state, history)
                scores.append(float(ev["success_score"]))
            except Exception:
                continue

    if not scores:
        raise HTTPException(status_code=500, detail="All Monte Carlo runs failed")

    arr = np.array(scores)
    return {
        "simulation_id": str(uuid4()),
        "num_runs": len(scores),
        "mean_score": round(float(arr.mean()), 2),
        "std_score": round(float(arr.std()), 2),
        "min_score": round(float(arr.min()), 2),
        "max_score": round(float(arr.max()), 2),
        "percentile_5": round(float(np.percentile(arr, 5)), 2),
        "percentile_25": round(float(np.percentile(arr, 25)), 2),
        "percentile_50": round(float(np.percentile(arr, 50)), 2),
        "percentile_75": round(float(np.percentile(arr, 75)), 2),
        "percentile_95": round(float(np.percentile(arr, 95)), 2),
        "distribution": [round(float(s), 1) for s in sorted(scores)],
    }


# ── WebSocket: Real-time Simulation Streaming ────────────────────────
@app.websocket("/ws/simulation")
async def ws_simulation(ws: WebSocket) -> None:
    """Stream simulation step-by-step to the frontend in real-time."""
    await ws.accept()
    try:
        raw = await ws.receive_text()
        payload_dict = json.loads(raw)
        req = SimulateRequest(**payload_dict)
        config = build_config(req.input.model_dump())

        sim = run_simulation(config, num_steps=req.num_steps)
        history = sim.get("history", [])
        agent_logs = sim.get("agent_logs", [])

        # Stream step-by-step
        for idx, step_state in enumerate(history):
            step_log = agent_logs[idx] if idx < len(agent_logs) else {}
            event = {
                "type": "step",
                "step": idx + 1,
                "total_steps": len(history),
                "state": step_state,
                "agent_log": step_log,
            }
            await ws.send_json(event)
            await asyncio.sleep(0.3)  # Simulate real-time cadence

        # Send final results
        ev = evaluate(sim["final_state"], history)
        await ws.send_json({
            "type": "complete",
            "evaluation": ev,
            "market_context": sim.get("market_context", {}),
            "final_state": sim["final_state"],
            "warnings": sim.get("warnings", []),
        })
    except WebSocketDisconnect:
        pass
    except Exception as exc:
        try:
            await ws.send_json({"type": "error", "message": str(exc)})
        except Exception:
            pass
