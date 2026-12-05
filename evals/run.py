"""Vyuha-Mind eval harness: one command reproduces every number in evals/REPORT.md.

    python -m evals.run                      # deterministic mode: no API keys, no network
    python -m evals.run --mode llm           # Gemini on (needs GOOGLE_API_KEY in .env)
    python -m evals.run --mode llm --provider ollama   # local Ollama model (OLLAMA_MODEL, default gemma4:e2b)
    python -m evals.run --quick              # smaller sample, for CI

Results are written to evals/results/<mode>.json and REPORT.md is rebuilt from
whichever result files exist.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
RESULTS = ROOT / "evals" / "results"


def _configure(mode: str, live_sources: bool) -> None:
    """Set flags before any app module is imported (they are read at import time)."""
    try:
        from dotenv import load_dotenv
        load_dotenv(ROOT / ".env")
    except ImportError:
        pass
    os.environ["DISABLE_LIVE_MARKET_SOURCES"] = "false" if live_sources else "true"
    os.environ["RATE_LIMIT_PER_MINUTE"] = "0"
    if mode == "deterministic":
        os.environ["ENABLE_LLM_AGENTS"] = "false"
        os.environ["GROK_API_KEY"] = ""
        os.environ.pop("GOOGLE_API_KEY", None)
        os.environ.pop("GEMINI_API_KEY", None)
    else:
        if os.getenv("LLM_PROVIDER", "gemini").strip().lower() == "ollama":
            # A small local model is slower than an API: give each agent call more time.
            os.environ.setdefault("AGENT_TIMEOUT_SECONDS", "60")
            os.environ.setdefault("MARKET_TIMEOUT_SECONDS", "90")
        elif not (os.getenv("GOOGLE_API_KEY") or os.getenv("GEMINI_API_KEY")):
            sys.exit("LLM mode needs GOOGLE_API_KEY (or GEMINI_API_KEY) in the environment or .env")
        os.environ["ENABLE_LLM_AGENTS"] = "true"


def _git_commit() -> str:
    try:
        sha = subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, text=True).strip()
        dirty = subprocess.check_output(
            ["git", "status", "--porcelain", "--", "app", "evals/suites", "evals/datasets", "evals/run.py", "evals/common.py", "evals/inputs.py"],
            cwd=ROOT, text=True,
        ).strip()
        return f"{sha}+uncommitted changes" if dirty else sha
    except Exception:
        return "unknown"


def _pace(args: argparse.Namespace) -> float:
    """Seconds between latency requests: Gemini's free tier needs room; a local model doesn't."""
    if args.mode != "llm":
        return 0.0
    if args.pace is not None:
        return args.pace
    return 0.0 if os.getenv("LLM_PROVIDER", "gemini").strip().lower() == "ollama" else 20.0


def _ok_llm_calls(out: dict) -> int:
    """Successful LLM calls across all suites in a results dict."""
    total = 0
    for suite in out["suites"].values():
        outcomes = (suite.get("llm") or {}).get("outcomes") or suite.get("llm_outcomes") or {}
        total += int(outcomes.get("ok", 0))
    return total


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--mode", choices=["deterministic", "llm"], default="deterministic")
    parser.add_argument("--suites", default=None,
                        help="comma list; default all five (deterministic) or prd,prd_holdout,latency (llm)")
    parser.add_argument("--provider", choices=["gemini", "ollama"], default=None,
                        help="LLM mode: which LLM (default: LLM_PROVIDER from .env, else gemini)")
    parser.add_argument("--pace", type=float, default=None,
                        help="seconds between /simulate requests in LLM mode (default 20), to stay under the API quota")
    parser.add_argument("--quick", action="store_true", help="smaller samples (CI smoke run)")
    parser.add_argument("--live-sources", action="store_true", help="let the market agent call news/Reddit/Wikipedia")
    parser.add_argument("--no-write", action="store_true", help="print results, don't write files")
    args = parser.parse_args()

    if args.provider:
        os.environ["LLM_PROVIDER"] = args.provider
    _configure(args.mode, args.live_sources)
    import logging
    logging.disable(logging.WARNING)
    # The genai client closes its HTTP pool after asyncio.run() has closed the
    # loop and asyncio logs "Event loop is closed" at ERROR. Harmless; hide it.
    logging.getLogger("asyncio").setLevel(logging.CRITICAL)

    from app.llm_runtime import active_model, llm_provider
    from evals.suites import consistency, faults, latency, prd_extraction

    # LLM calls cost money and time, so LLM mode uses smaller samples by default.
    if args.quick:
        sizes = dict(repeats=2, repeat_inputs=3, fault_inputs=3, latency_runs=5)
    elif args.mode == "llm":
        sizes = dict(repeats=3, repeat_inputs=5, fault_inputs=10, latency_runs=10)
    else:
        sizes = dict(repeats=3, repeat_inputs=20, fault_inputs=20, latency_runs=108)

    # The consistency suite alone would make ~2,000 calls in LLM mode.
    default_suites = "prd,prd_holdout,latency" if args.mode == "llm" else "prd,prd_holdout,consistency,faults,latency"
    wanted = set((args.suites or default_suites).split(","))
    out = {
        "mode": args.mode,
        "provider": llm_provider() if args.mode == "llm" else None,
        "model": active_model() if args.mode == "llm" else None,
        "agent_timeout_seconds": float(os.getenv("AGENT_TIMEOUT_SECONDS", "12")),
        "live_sources": args.live_sources,
        "quick": args.quick,
        "commit": _git_commit(),
        "ran_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "python": platform.python_version(),
        "sizes": sizes,
        "suites": {},
    }
    timers = {}
    for name, fn in [
        ("prd", lambda: prd_extraction.run(args.mode, "prd")),
        ("prd_holdout", lambda: prd_extraction.run(args.mode, "prd_holdout")),
        ("consistency", lambda: consistency.run(args.mode, sizes["repeats"], sizes["repeat_inputs"])),
        ("faults", lambda: faults.run(args.mode, sizes["fault_inputs"])),
        ("latency", lambda: latency.run(args.mode, sizes["latency_runs"],
                                        pace_seconds=_pace(args))),
    ]:
        if name not in wanted:
            continue
        started = time.perf_counter()
        out["suites"][name] = fn()
        timers[name] = round(time.perf_counter() - started, 1)
        print(f"[{name}] done in {timers[name]} s", file=sys.stderr)
    out["suite_seconds"] = timers

    if args.no_write:
        print(json.dumps(out, indent=2))
        return
    RESULTS.mkdir(parents=True, exist_ok=True)
    suffix = "-quick" if args.quick else ""
    name = args.mode
    if args.mode == "llm" and out["provider"] != "gemini":
        name = f"llm-{out['provider']}"  # llm.json stays the Gemini run
    path = RESULTS / f"{name}{suffix}.json"
    text = json.dumps(out, indent=2) + "\n"
    # Keep every run, so a bad rerun never erases a good one.
    history = RESULTS / "history"
    history.mkdir(exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M")
    (history / f"{name}{suffix}-{stamp}.json").write_text(text, encoding="utf-8")
    if args.mode == "llm" and _ok_llm_calls(out) == 0:
        print(f"no LLM call succeeded (quota, model name or server down?); kept the previous {path.name}, "
              f"this run is in results/history/", file=sys.stderr)
        return
    if args.suites and path.exists():
        # A partial rerun (--suites) replaces only those suites in the saved file.
        merged = json.loads(path.read_text(encoding="utf-8"))
        merged.setdefault("suite_meta", {})
        for suite_name, result in out["suites"].items():
            merged["suites"][suite_name] = result
            merged["suite_seconds"][suite_name] = out["suite_seconds"].get(suite_name)
            merged["suite_meta"][suite_name] = {"commit": out["commit"], "ran_at": out["ran_at"], "model": out["model"]}
        text = json.dumps(merged, indent=2) + "\n"
    path.write_text(text, encoding="utf-8")
    from evals.report import write_report
    write_report()
    print(f"wrote {path.relative_to(ROOT)} and evals/REPORT.md", file=sys.stderr)


if __name__ == "__main__":
    main()
