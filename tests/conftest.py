"""Test defaults: no LLM calls, no live network sources, no rate limit."""

import os

os.environ.setdefault("ENABLE_ADK_AGENTS", "false")
os.environ.setdefault("DISABLE_LIVE_MARKET_SOURCES", "true")
os.environ.setdefault("RATE_LIMIT_PER_MINUTE", "0")
os.environ["GROK_API_KEY"] = ""
