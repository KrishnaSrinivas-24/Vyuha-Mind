"""PRD -> simulation input extraction, with Gemini and a heuristic fallback.

``extract_prd_fields(text)`` is used by the /prd/parse endpoint and is the unit
the eval harness measures (field-level accuracy against hand-labelled PRDs).
"""

from __future__ import annotations

import json
import logging
import re
import time
from typing import Any, Dict, Optional

from app import llm_telemetry
from app.adk_runtime import (
    RETRY_BACKOFF_SECONDS,
    _classify_error,
    _is_transient,
    gemini_api_key,
    gemini_model,
    llm_provider,
    ollama_chat,
    ollama_model,
)
from app.utils import region_code

logger = logging.getLogger(__name__)

MAX_PRD_CHARS = 20000


_LABEL_SEP = r"\s*(?:\*\*)?\s*(?:[:\-–—|]|\*\*\s*[:\-–—|])\s*(?:\*\*)?\s*"
_CURRENCY = r"(?:₹|rs\.?|inr|\$|usd|us\$|€|eur|£|gbp)"
_AMOUNT = r"(\d[\d,]*(?:\.\d+)?)\s*(k)?"


def _labelled(text: str, labels: str) -> Optional[str]:
    """Value of a labelled field in any of the usual PRD layouts.

    Handles "Label: value", "**Label:** value", "Label - value", table rows
    ("| Label | value |") and a markdown heading followed by the value on the
    next non-empty line ("## Label" / "value").
    """
    m = re.search(rf"^\s*(?:[-*]\s*)?(?:\*\*)?(?:{labels})(?:\*\*)?{_LABEL_SEP}(.+)$", text, re.IGNORECASE | re.MULTILINE)
    if m:
        value = m.group(1).strip().strip("|").strip().strip("*").strip()
        if value:
            return value
    m = re.search(rf"^\s*\|\s*(?:\*\*)?(?:{labels})(?:\*\*)?\s*\|\s*([^|\n]+)\|", text, re.IGNORECASE | re.MULTILINE)
    if m:
        return m.group(1).strip().strip("*").strip()
    m = re.search(rf"^\s*#+\s*(?:{labels})\s*$\n+\s*([^\n#].*)$", text, re.IGNORECASE | re.MULTILINE)
    if m:
        return m.group(1).strip()
    return None


def _clean_title(line: str) -> str:
    """Product name from a title line: drop markdown, "PRD:" prefixes and trailing taglines."""
    t = re.sub(r"^[#*\s]+|[*\s]+$", "", line)
    t = re.sub(r"^(?:product\s+requirements?(?:\s+document)?|prd)\s*(?:\(prd\))?\s*[:\-–—]\s*", "", t, flags=re.IGNORECASE)
    t = re.sub(r"^(?:product|name)\s*[:\-–—]\s*", "", t, flags=re.IGNORECASE)
    t = re.split(r"\s+[—–-]\s+|\s*:\s+", t)[0]
    return t.strip()[:80] or "Untitled Product"


def _extract_price(text: str) -> Optional[float]:
    """First price with a currency, preferring lines that talk about price; None if not stated."""
    candidates = []
    for line in text.splitlines():
        low = line.lower()
        for m in re.finditer(rf"{_CURRENCY}\s*{_AMOUNT}|{_AMOUNT}\s*(?:₹|inr|usd|eur|rupees)", line, re.IGNORECASE):
            groups = [g for g in m.groups()]
            amount = groups[0] or groups[2]
            thousands = groups[1] or groups[3]
            if not amount:
                continue
            value = float(amount.replace(",", "")) * (1000 if thousands else 1)
            priced = any(k in low for k in ["price", "pricing", "launch", "list", "sell", "monetization", "per month", "/month", "cost"])
            income = any(k in low for k in ["income", "salary", "budget of", "ad spend", "revenue"])
            candidates.append((not priced, income, value))
    if not candidates:
        m = re.search(r"(?:price|base\s*price)[^\n\d]{0,20}(\d[\d,]*(?:\.\d+)?)", text, re.IGNORECASE)
        return float(m.group(1).replace(",", "")) if m else None
    candidates.sort(key=lambda c: (c[1], c[0]))  # stable: keeps document order within a group
    return candidates[0][2]


_REGION_TERMS = {
    "IN": [r"\bindia\b", r"\bindian\b", r"₹", r"\brs\.?\s*\d", r"\binr\b"],
    "US": [r"\bunited states\b", r"\busa\b", r"\bu\.s\.", r"\bUS\b", r"\$", r"\busd\b", r"\bamerican?\b"],
    "EU": [r"\beurope\b", r"\beuropean\b", r"\bEU\b", r"€", r"\beur\b"],
}


def _extract_region(text: str) -> str:
    label = _labelled(text, r"region|geographic(?:al)?\s+(?:market|focus)|market\s+region|country")
    if label:
        code = region_code(label)
        if code != "GLOBAL":
            return code
        for code, terms in _REGION_TERMS.items():
            if any(re.search(t, label, re.IGNORECASE if t.islower() else 0) for t in terms):
                return code
    counts = {
        code: sum(len(re.findall(t, text, 0 if not t.islower() else re.IGNORECASE)) for t in terms)
        for code, terms in _REGION_TERMS.items()
    }
    best = max(counts, key=counts.get)
    return best if counts[best] > 0 else "IN"


def heuristic_parse_prd_text(text_content: str) -> Dict[str, Any]:
    lines = [ln.strip() for ln in text_content.splitlines() if ln.strip()]
    lower = text_content.lower()

    product_name = _labelled(text_content, r"product\s*name|name")
    if not product_name and lines:
        product_name = _clean_title(lines[0])
    product_name = re.split(r"\s+[—–]\s+|\s*\(", product_name or "Untitled Product")[0].strip()[:80]

    desc = _labelled(text_content, r"product\s*description|description|overview|summary|executive\s+summary")
    product_description = (desc or " ".join(lines[1:4]) or "No description available")[:220]

    # Features: bullet or numbered list items, then keyword fallback.
    feature_lines = re.findall(r"(?:^|\n)\s*(?:[-*•]|\d+[.)])\s+([^\n]+)", text_content)
    features = []
    for f in feature_lines:
        f = re.sub(r"\*\*", "", f).strip()
        if f and not re.match(r"(?:product\s*name|price|region|audience|strategy|pricing)\b", f, re.IGNORECASE):
            features.append(f[:60])
    if not features:
        keyword_map = {
            "smart": "Smart Control",
            "portable": "Portability",
            "timer": "Smart Timer",
            "auto": "Auto Automation",
            "energy": "Energy Efficient",
            "app": "App Integration",
        }
        features = [val for key, val in keyword_map.items() if key in lower]
    if not features:
        features = ["Core capability"]

    price = _extract_price(text_content)

    strategy_text = (
        _labelled(text_content, r"pricing\s*strategy")
        or _labelled(text_content, r"pricing\s*approach|strategy")
        or _labelled(text_content, r"pricing")
        or ""
    ).lower()
    pricing_strategy = "competitive"
    for source in (strategy_text, lower):
        if "skimming" in source:
            pricing_strategy = "skimming"
        elif "penetration" in source:
            pricing_strategy = "penetration"
        elif "premium" in source:
            pricing_strategy = "premium"
        elif "competitive" in source:
            pricing_strategy = "competitive"
        else:
            continue
        break

    audience_text = (_labelled(text_content, r"target\s*audience|audience|target\s*market|customers|target\s*segments?") or "").lower()
    audience_terms = {
        "enterprise": ["enterprise", "b2b", "companies", "institutional", "teams", "operators"],
        "budget": ["budget", "price-sensitive", "price sensitive", "low-income", "low income", "tight budget"],
        "middle_income": ["middle", "mid-income"],
        "premium": ["premium", "affluent", "luxury", "high-income", "high income"],
    }
    target_audience = "middle_income"
    for source in (audience_text, lower):
        counts = {k: sum(source.count(t) for t in terms) for k, terms in audience_terms.items()}
        best = max(counts, key=counts.get)  # ties keep the order above
        if counts[best] > 0:
            target_audience = best
            break

    region = _extract_region(text_content)

    market_scenario = _labelled(text_content, r"market\s*scenario|market\s*context|scenario") or _labelled(text_content, r"market")
    if not market_scenario:
        # A section whose heading mentions the market context: take its first paragraph.
        m = re.search(
            r"^\s*#+[^\n]*(?:scenario|context|rationale|market)[^\n]*\n+((?:[^\n#|].*\n?)+)",
            text_content,
            re.IGNORECASE | re.MULTILINE,
        )
        market_scenario = " ".join(m.group(1).split()) if m else " ".join(lines)
    market_scenario = (market_scenario or "Standard market conditions")[:400]

    return {
        "product_name": product_name,
        "product_description": product_description,
        "features": features[:10],
        "price": price,
        "pricing_strategy": pricing_strategy,
        "target_audience": target_audience,
        "market_scenario": market_scenario,
        "region": region,
        "extraction_confidence": 0.45,
        "warnings": ["Gemini unavailable. Used heuristic parser fallback."],
    }


def build_extraction_prompt(text_content: str) -> str:
    return f"""You are a product business analyst. Extract structured information from this PRD (Product Requirements Document).

PRD Content:
{text_content}

Extract and return ONLY valid JSON (no markdown, no explanation) with these fields:
{{
    "product_name": "string - the product's name only, without taglines, subtitles or module/edition suffixes",
    "product_description": "string - brief product description (max 200 chars)",
    "features": ["array", "of", "key", "features"],
    "price": number or null (if mentioned),
    "pricing_strategy": "one of: penetration, competitive, premium, skimming",
    "target_audience": "one of: budget, middle_income, premium, enterprise",
    "market_scenario": "string - the PRD's own sentence(s) describing the market context, copied word for word (keep named events, dates and scenario names)",
    "region": "two-letter code: IN, US, EU, SE_ASIA, MENA or similar",
    "extraction_confidence": 0.0-1.0 (how confident in the extraction),
    "warnings": ["any", "important", "caveats"]
}}

If a field is not clear from the PRD, use sensible defaults:
- Default pricing_strategy: "competitive"
- Default target_audience: "middle_income"
- Default region: "IN"
- Default price: null (will be set manually)

Return ONLY the JSON object, nothing else."""


def _strip_fences(text: str) -> str:
    text = text.strip()
    if text.startswith("```"):
        text = text.split("```")[1]
        if text.startswith("json"):
            text = text[4:]
    return text.strip()


def _call_ollama(prompt: str) -> Optional[str]:
    """Same contract as _call_gemini, against a local Ollama server."""
    if llm_telemetry.llm_disabled():
        return None
    model = ollama_model()
    for attempt in range(2):
        started = time.perf_counter()
        try:
            text, in_tok, out_tok = ollama_chat(
                "You extract structured fields from product documents.", prompt, json_format="json"
            )
            llm_telemetry.record(provider="ollama", model=model, agent="prd_extractor",
                                 latency_ms=(time.perf_counter() - started) * 1000.0, outcome="ok",
                                 input_tokens=in_tok, output_tokens=out_tok)
            return text
        except Exception as exc:
            outcome = _classify_error(exc)
            llm_telemetry.record(provider="ollama", model=model, agent="prd_extractor",
                                 latency_ms=(time.perf_counter() - started) * 1000.0, outcome=outcome)
            logger.warning("PRD extraction call failed: %s", type(exc).__name__)
            if attempt == 0 and _is_transient(outcome):
                time.sleep(RETRY_BACKOFF_SECONDS)
                continue
            return None
    return None


def _call_llm(prompt: str) -> Optional[str]:
    return _call_ollama(prompt) if llm_provider() == "ollama" else _call_gemini(prompt)


def _call_gemini(prompt: str) -> Optional[str]:
    """One Gemini call at temperature 0, retried once after a short wait on a 429 or 5xx."""
    key = gemini_api_key()
    if not key or llm_telemetry.llm_disabled():
        return None
    try:
        from google import genai
        from google.genai import types
    except Exception:  # pragma: no cover - optional install
        return None

    client = genai.Client(api_key=key)
    model = gemini_model()
    for attempt in range(2):
        started = time.perf_counter()
        try:
            response = client.models.generate_content(
                model=model,
                contents=prompt,
                config=types.GenerateContentConfig(
                    temperature=0.0,
                    max_output_tokens=1500,
                    response_mime_type="application/json",
                ),
            )
            usage = getattr(response, "usage_metadata", None)
            llm_telemetry.record(
                provider="gemini",
                model=model,
                agent="prd_extractor",
                latency_ms=(time.perf_counter() - started) * 1000.0,
                outcome="ok",
                input_tokens=getattr(usage, "prompt_token_count", None),
                output_tokens=getattr(usage, "candidates_token_count", None),
            )
            return response.text or ""
        except Exception as exc:
            outcome = _classify_error(exc)
            llm_telemetry.record(
                provider="gemini",
                model=model,
                agent="prd_extractor",
                latency_ms=(time.perf_counter() - started) * 1000.0,
                outcome=outcome,
            )
            logger.warning("PRD extraction call failed: %s", type(exc).__name__)
            if attempt == 0 and _is_transient(outcome):
                time.sleep(RETRY_BACKOFF_SECONDS)
                continue
            return None
    return None


def extract_prd_fields(text_content: str) -> Dict[str, Any]:
    """Return the extracted fields plus ``extraction_mode`` ("gemini", "ollama" or "heuristic")."""
    text_content = text_content[:MAX_PRD_CHARS]
    raw = _call_llm(build_extraction_prompt(text_content))
    if raw is None:
        parsed = heuristic_parse_prd_text(text_content)
        parsed["extraction_mode"] = "heuristic"
        return parsed
    try:
        parsed = json.loads(_strip_fences(raw))
        if not isinstance(parsed, dict):
            raise ValueError("not an object")
    except (json.JSONDecodeError, ValueError):
        parsed = heuristic_parse_prd_text(text_content)
        parsed["warnings"] = ["Gemini response was not valid JSON. Used heuristic parser fallback."]
        parsed["extraction_mode"] = "heuristic"
        return parsed
    parsed.setdefault("warnings", [])
    parsed["extraction_mode"] = llm_provider()
    return parsed
