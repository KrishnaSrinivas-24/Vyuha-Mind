"""Gemini calls through Google ADK, with bounded failure handling and telemetry.

Every call goes through ``AdkJsonAgentRunner.run_json_agent``, which records
model, token usage, latency and outcome via ``app.llm_telemetry``. Any failure
returns ``None`` so the calling agent falls back to its deterministic value.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import urllib.request
from typing import Any, Dict, Optional, Tuple
from uuid import uuid4

from app import llm_telemetry

logger = logging.getLogger(__name__)

ADK_AVAILABLE = False

try:
    from google.adk import Runner
    from google.adk.agents import LlmAgent
    from google.adk.sessions import InMemorySessionService
    from google.genai import types

    ADK_AVAILABLE = True
except Exception:  # pragma: no cover - depends on optional install
    ADK_AVAILABLE = False

# Current stable, low-cost Gemini model. Override with GEMINI_MODEL.
DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"
# After this many consecutive failures the circuit breaker opens: LLM calls are
# skipped (deterministic fallback) for LLM_BREAKER_COOLDOWN_SECONDS, then one
# trial call is allowed. A success closes the breaker; a failure reopens it.
MAX_CONSECUTIVE_FAILURES = 3
BREAKER_COOLDOWN_SECONDS = float(os.getenv("LLM_BREAKER_COOLDOWN_SECONDS", "30"))
# Rate limits (429) and server errors (5xx) are usually transient: retry once
# after a short backoff before counting the call as failed.
RETRY_BACKOFF_SECONDS = float(os.getenv("LLM_RETRY_BACKOFF_SECONDS", "2"))


def _as_bool(value: str) -> bool:
    return value.strip().lower() in {"1", "true", "yes", "y", "on"}


def gemini_api_key() -> Optional[str]:
    """One key, read from GOOGLE_API_KEY or GEMINI_API_KEY. No key pools or rotation."""
    key = os.getenv("GOOGLE_API_KEY") or os.getenv("GEMINI_API_KEY")
    if key and not os.getenv("GOOGLE_API_KEY"):
        os.environ["GOOGLE_API_KEY"] = key  # google-genai / ADK read GOOGLE_API_KEY
    return key


def gemini_model() -> str:
    return os.getenv("GEMINI_MODEL") or os.getenv("ADK_MODEL") or DEFAULT_GEMINI_MODEL


def llm_provider() -> str:
    """Which LLM backs the agents: "gemini" (default, via Google ADK) or "ollama" (local)."""
    return (os.getenv("LLM_PROVIDER") or "gemini").strip().lower()


def ollama_model() -> str:
    return os.getenv("OLLAMA_MODEL") or "gemma4:e2b"


def active_model() -> str:
    return ollama_model() if llm_provider() == "ollama" else gemini_model()


def adk_is_enabled() -> bool:
    """True when agent LLM calls are switched on and the chosen provider is usable."""
    if not _as_bool(os.getenv("ENABLE_ADK_AGENTS", "false")):
        return False
    if llm_provider() == "ollama":
        return True  # a local server: no key; a connection error falls back like any failure
    if not ADK_AVAILABLE:
        return False
    return bool(gemini_api_key())


def ollama_chat(
    system: str, prompt: str, json_format: Any = "json", max_tokens: int = 1500
) -> Tuple[str, Optional[int], Optional[int]]:
    """One call to a local Ollama server's /api/chat. Returns (text, input tokens, output tokens).

    ``json_format`` is passed as Ollama's ``format``: "json", or a JSON schema
    the reply must follow. Raises on HTTP or connection errors.
    """
    url = (os.getenv("OLLAMA_URL") or "http://localhost:11434").rstrip("/") + "/api/chat"
    body = {
        "model": ollama_model(),
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}],
        "format": json_format,
        "stream": False,
        "options": {"temperature": 0, "num_predict": max_tokens},
    }
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=float(os.getenv("OLLAMA_TIMEOUT_SECONDS", "120"))) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    text = (data.get("message") or {}).get("content") or ""
    return text, data.get("prompt_eval_count"), data.get("eval_count")


def _extract_json_text(text: str) -> Optional[Dict[str, Any]]:
    cleaned = text.strip()
    if not cleaned:
        return None
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`")
        if cleaned.lower().startswith("json"):
            cleaned = cleaned[4:].strip()
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        return None
    return None


def _usage(event: Any) -> tuple[Optional[int], Optional[int]]:
    meta = getattr(event, "usage_metadata", None)
    if meta is None:
        return None, None
    return getattr(meta, "prompt_token_count", None), getattr(meta, "candidates_token_count", None)


def _is_transient(outcome: str) -> bool:
    return outcome == "rate_limited" or outcome == "server_error"


def _classify_error(exc: Exception) -> str:
    msg = str(exc).lower()
    if "resource_exhausted" in msg or "quota" in msg or "429" in msg:
        return "rate_limited"
    if type(exc).__name__ == "ServerError" or "http error 5" in msg or "503" in msg or "500 internal" in msg or "unavailable" in msg or "overloaded" in msg:
        return "server_error"
    return f"error:{type(exc).__name__}"


class AdkJsonAgentRunner:
    def __init__(self) -> None:
        self._enabled = adk_is_enabled()
        self._provider = llm_provider()
        self._model = active_model()
        self._telemetry_name = "ollama" if self._provider == "ollama" else "gemini-adk"
        self._app_name = "vyuha-mind-simulator"
        self._session_service = (
            InMemorySessionService() if self._enabled and self._provider != "ollama" else None
        )
        self._consecutive_failures = 0
        self._breaker_open_until = 0.0

    @property
    def breaker_open(self) -> bool:
        return time.monotonic() < self._breaker_open_until

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def model(self) -> str:
        return self._model

    def run_json_agent(
        self,
        *,
        name: str,
        instruction: str,
        prompt: str,
        output_schema: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        if not self._enabled or llm_telemetry.llm_disabled():
            return None
        if self._provider != "ollama" and not self._session_service:
            return None
        if self.breaker_open:
            # Recorded so a run shows which agents fell back and why.
            llm_telemetry.record(
                provider=self._telemetry_name, model=self._model, agent=name,
                latency_ms=0.0, outcome="skipped_breaker_open",
            )
            return None

        started = time.perf_counter()
        in_tokens: Optional[int] = None
        out_tokens: Optional[int] = None

        def _done(outcome: str, result: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
            llm_telemetry.record(
                provider=self._telemetry_name,
                model=self._model,
                agent=name,
                latency_ms=(time.perf_counter() - started) * 1000.0,
                outcome=outcome,
                input_tokens=in_tokens,
                output_tokens=out_tokens,
            )
            if result is not None:
                self._consecutive_failures = 0
            else:
                self._consecutive_failures += 1
                if self._consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                    logger.warning(
                        "LLM breaker open for %.0f s after %d consecutive failures",
                        BREAKER_COOLDOWN_SECONDS, self._consecutive_failures,
                    )
                    self._breaker_open_until = time.monotonic() + BREAKER_COOLDOWN_SECONDS
            return result

        session_id = str(uuid4())
        user_id = "sim-user"
        usage = {"in": None, "out": None}

        async def _invoke() -> Optional[Dict[str, Any]]:
            agent = LlmAgent(
                name=name,
                model=self._model,
                instruction=instruction,
                output_schema=output_schema,
                output_key="result",
            )
            runner = Runner(app_name=self._app_name, agent=agent, session_service=self._session_service)
            await self._session_service.create_session(app_name=self._app_name, user_id=user_id, session_id=session_id)
            message = types.Content(role="user", parts=[types.Part(text=prompt)])
            latest_text = ""
            result: Optional[Dict[str, Any]] = None
            try:
                # run_async raises model errors here, unlike the sync Runner.run,
                # which swallows them in a background thread.
                async for event in runner.run_async(user_id=user_id, session_id=session_id, new_message=message):
                    ev_in, ev_out = _usage(event)
                    if ev_in is not None:
                        usage["in"] = (usage["in"] or 0) + ev_in
                    if ev_out is not None:
                        usage["out"] = (usage["out"] or 0) + ev_out
                    state_delta: Any = {}
                    if getattr(event, "actions", None):
                        state_delta = getattr(event.actions, "state_delta", None) or {}
                    if result is None and isinstance(state_delta, dict) and "result" in state_delta:
                        raw = state_delta["result"]
                        if isinstance(raw, dict):
                            result = raw
                        elif isinstance(raw, str):
                            result = _extract_json_text(raw)
                    content = getattr(event, "content", None)
                    if content and getattr(content, "parts", None):
                        for part in content.parts:
                            text = getattr(part, "text", None)
                            if text:
                                latest_text = text
            finally:
                try:
                    await self._session_service.delete_session(
                        app_name=self._app_name, user_id=user_id, session_id=session_id
                    )
                except Exception:
                    pass
            if result is None and latest_text:
                result = _extract_json_text(latest_text)
            return result

        def _invoke_ollama() -> Optional[Dict[str, Any]]:
            text, usage["in"], usage["out"] = ollama_chat(
                instruction + "\nReply with one JSON object only.", prompt, json_format=output_schema, max_tokens=512
            )
            return _extract_json_text(text)

        for attempt in range(2):
            try:
                # Agent calls run in worker threads (see orchestrator._run_with_timeout),
                # which have no event loop of their own.
                result = _invoke_ollama() if self._provider == "ollama" else asyncio.run(_invoke())
            except Exception as exc:
                in_tokens, out_tokens = usage["in"], usage["out"]
                outcome = _classify_error(exc)
                logger.warning("LLM call %s failed: %s", name, type(exc).__name__)
                if attempt == 0 and _is_transient(outcome):
                    # Record the failed attempt, then retry once. Only the final
                    # attempt counts toward the circuit breaker.
                    llm_telemetry.record(
                        provider=self._telemetry_name, model=self._model, agent=name,
                        latency_ms=(time.perf_counter() - started) * 1000.0,
                        outcome=outcome, input_tokens=in_tokens, output_tokens=out_tokens,
                    )
                    time.sleep(RETRY_BACKOFF_SECONDS)
                    started = time.perf_counter()
                    usage["in"] = usage["out"] = None
                    continue
                return _done(outcome, None)
            in_tokens, out_tokens = usage["in"], usage["out"]
            return _done("ok" if result is not None else "parse_fail", result)
        return _done("error:retries_exhausted", None)
