"""LLM calls for the agents (Gemini or a local Ollama model), with bounded failure handling and telemetry.

Gemini is called through the google-genai SDK with a JSON schema for the reply.
(Google ADK was used until Dec 2026; it was dropped because it pulled ~450 MB
of unused Google Cloud clients into the deploy bundle and these calls are
single-turn JSON requests that need no agent framework.)

Every call goes through ``JsonAgentRunner.run_json_agent``, which records
model, token usage, latency and outcome via ``app.llm_telemetry``. Any failure
returns ``None`` so the calling agent falls back to its deterministic value.
"""

from __future__ import annotations

import json
import logging
import os
import time
import urllib.error
import urllib.request
from typing import Any, Dict, Optional, Tuple

from app import llm_telemetry

logger = logging.getLogger(__name__)

GENAI_AVAILABLE = False

try:
    from google import genai
    from google.genai import types

    GENAI_AVAILABLE = True
except Exception:  # pragma: no cover - depends on optional install
    GENAI_AVAILABLE = False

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
        os.environ["GOOGLE_API_KEY"] = key  # google-genai reads GOOGLE_API_KEY
    return key


def gemini_model() -> str:
    return os.getenv("GEMINI_MODEL") or os.getenv("ADK_MODEL") or DEFAULT_GEMINI_MODEL


def llm_provider() -> str:
    """Which LLM backs the agents: "gemini" (default, via google-genai) or "ollama" (local)."""
    return (os.getenv("LLM_PROVIDER") or "gemini").strip().lower()


def ollama_model() -> str:
    return os.getenv("OLLAMA_MODEL") or "gemma4:e2b"


def active_model() -> str:
    return ollama_model() if llm_provider() == "ollama" else gemini_model()


def llm_agents_enabled() -> bool:
    """True when agent LLM calls are switched on and the chosen provider is usable.

    ENABLE_LLM_AGENTS switches them on; ENABLE_ADK_AGENTS is still read so
    existing .env files and deploy settings keep working.
    """
    flag = os.getenv("ENABLE_LLM_AGENTS") or os.getenv("ENABLE_ADK_AGENTS") or "false"
    if not _as_bool(flag):
        return False
    if llm_provider() == "ollama":
        return True  # a local server: no key; a connection error falls back like any failure
    if not GENAI_AVAILABLE:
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
        # Thinking models (Gemma 4, Qwen 3) otherwise spend the token budget on
        # reasoning and the JSON gets cut off.
        "think": False,
    }
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=float(os.getenv("OLLAMA_TIMEOUT_SECONDS", "120"))) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        # Ollama puts the reason in the body, e.g. {"error": "model 'x' not found"}.
        try:
            reason = json.loads(exc.read().decode("utf-8")).get("error", "")
        except Exception:
            reason = ""
        logger.warning("Ollama HTTP %s for model %s: %s", exc.code, body["model"], reason[:200])
        if exc.code == 400 and "think" in reason.lower():
            # Model without a thinking mode: ask again without the flag.
            body.pop("think")
            req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=float(os.getenv("OLLAMA_TIMEOUT_SECONDS", "120"))) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        else:
            raise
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
        pass
    # Small local models sometimes wrap the object in prose or <think> text.
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if 0 <= start < end:
        try:
            parsed = json.loads(cleaned[start:end + 1])
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            return None
    return None


def _is_transient(outcome: str) -> bool:
    return outcome == "rate_limited" or outcome == "server_error"


def _classify_error(exc: Exception) -> str:
    code = getattr(exc, "code", None)
    if isinstance(exc, urllib.error.HTTPError) and isinstance(code, int):
        if code == 429:
            return "rate_limited"
        if code >= 500:
            return "server_error"
        return f"error:http_{code}"
    msg = str(exc).lower()
    if "resource_exhausted" in msg or "quota" in msg or "429" in msg:
        return "rate_limited"
    if type(exc).__name__ == "ServerError" or "http error 5" in msg or "503" in msg or "500 internal" in msg or "unavailable" in msg or "overloaded" in msg:
        return "server_error"
    return f"error:{type(exc).__name__}"


def gemini_generate(
    model: str, system: str, prompt: str, schema: Optional[Dict[str, Any]] = None, max_tokens: int = 512
) -> Tuple[str, Optional[int], Optional[int]]:
    """One Gemini call at temperature 0. Returns (text, input tokens, output tokens).

    With ``schema``, Gemini is asked for JSON that follows it. Raises on API errors.
    """
    # Without an HTTP timeout a stalled request can hold a worker thread for
    # minutes after the orchestrator has already given up on it.
    timeout_ms = int(float(os.getenv("LLM_CALL_TIMEOUT_SECONDS", "10")) * 1000)
    client = genai.Client(api_key=gemini_api_key(), http_options=types.HttpOptions(timeout=timeout_ms))
    config = types.GenerateContentConfig(
        system_instruction=system,
        temperature=0.0,
        max_output_tokens=max_tokens,
        response_mime_type="application/json",
        response_json_schema=schema,
    )
    response = client.models.generate_content(model=model, contents=prompt, config=config)
    usage = getattr(response, "usage_metadata", None)
    return (
        response.text or "",
        getattr(usage, "prompt_token_count", None),
        getattr(usage, "candidates_token_count", None),
    )


class JsonAgentRunner:
    def __init__(self) -> None:
        self._enabled = llm_agents_enabled()
        self._provider = llm_provider()
        self._model = active_model()
        self._telemetry_name = "ollama" if self._provider == "ollama" else "gemini"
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

        usage = {"in": None, "out": None}

        def _invoke_gemini() -> Optional[Dict[str, Any]]:
            text, usage["in"], usage["out"] = gemini_generate(self._model, instruction, prompt, output_schema)
            return _extract_json_text(text)

        def _invoke_ollama() -> Optional[Dict[str, Any]]:
            text, usage["in"], usage["out"] = ollama_chat(
                instruction + "\nReply with one JSON object only.", prompt, json_format=output_schema, max_tokens=512
            )
            return _extract_json_text(text)

        for attempt in range(2):
            try:
                result = _invoke_ollama() if self._provider == "ollama" else _invoke_gemini()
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
