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
from app.adk_runtime import gemini_api_key, gemini_model

logger = logging.getLogger(__name__)

MAX_PRD_CHARS = 20000


def heuristic_parse_prd_text(text_content: str) -> Dict[str, Any]:
    lines = [ln.strip() for ln in text_content.splitlines() if ln.strip()]
    lower = text_content.lower()

    # Product name: prefer explicit header, otherwise first non-empty line.
    product_name = "Untitled Product"
    name_match = re.search(r"(?:product\s*name|name)\s*[:\-]\s*(.+)", text_content, re.IGNORECASE)
    if name_match:
        product_name = name_match.group(1).strip()
    elif lines:
        product_name = lines[0][:80]

    # Description: first paragraph-like sentence block after explicit label.
    desc_match = re.search(
        r"(?:product\s*description|description|overview|summary)\s*[:\-]\s*(.+)",
        text_content,
        re.IGNORECASE,
    )
    if desc_match:
        product_description = desc_match.group(1).strip()[:220]
    else:
        product_description = " ".join(lines[1:4])[:220] if len(lines) > 1 else "No description available"

    # Features: bullet extraction first, then keyword fallback.
    feature_lines = re.findall(r"(?:^|\n)\s*[-*•]\s+([^\n]+)", text_content)
    features = [f.strip()[:60] for f in feature_lines if f.strip()]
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

    # Price extraction (supports INR and plain numbers).
    price = None
    price_match = re.search(r"(?:₹|INR\s*)(\d[\d,]*)", text_content, re.IGNORECASE)
    if not price_match:
        price_match = re.search(r"(?:price|base\s*price)\s*[:\-]\s*(\d[\d,]*)", text_content, re.IGNORECASE)
    if price_match:
        try:
            price = float(price_match.group(1).replace(",", ""))
        except ValueError:
            price = None

    pricing_strategy = "competitive"
    if "penetration" in lower:
        pricing_strategy = "penetration"
    elif "premium" in lower:
        pricing_strategy = "premium"
    elif "skimming" in lower:
        pricing_strategy = "skimming"

    target_audience = "middle_income"
    if any(k in lower for k in ["budget", "price-sensitive", "price sensitive"]):
        target_audience = "budget"
    elif any(k in lower for k in ["enterprise", "b2b"]):
        target_audience = "enterprise"
    elif "premium" in lower:
        target_audience = "premium"

    region = "IN"
    if any(k in lower for k in ["united states", "usa", " us "]):
        region = "US"
    elif any(k in lower for k in ["europe", "eu"]):
        region = "EU"
    elif any(k in lower for k in ["south east asia", "southeast asia", "se asia"]):
        region = "SE_ASIA"
    elif any(k in lower for k in ["mena", "middle east", "africa"]):
        region = "MENA"

    market_scenario = "Standard market conditions"
    scenario_match = re.search(r"(?:market\s*scenario|market\s*context|scenario)\s*[:\-]\s*(.+)", text_content, re.IGNORECASE)
    if scenario_match:
        market_scenario = scenario_match.group(1).strip()[:400]
    elif len(lines) > 3:
        market_scenario = " ".join(lines[3:8])[:400]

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
    "product_name": "string - the product name",
    "product_description": "string - brief product description (max 200 chars)",
    "features": ["array", "of", "key", "features"],
    "price": number or null (if mentioned),
    "pricing_strategy": "one of: penetration, competitive, premium, skimming",
    "target_audience": "one of: budget, middle_income, premium, enterprise",
    "market_scenario": "string - market context and challenges described in PRD",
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


def _call_gemini(prompt: str) -> Optional[str]:
    """One Gemini call at temperature 0, retried once after a short wait if rate-limited."""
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
            msg = str(exc).lower()
            limited = "resource_exhausted" in msg or "quota" in msg or "429" in msg
            llm_telemetry.record(
                provider="gemini",
                model=model,
                agent="prd_extractor",
                latency_ms=(time.perf_counter() - started) * 1000.0,
                outcome="rate_limited" if limited else f"error:{type(exc).__name__}",
            )
            logger.warning("PRD extraction call failed: %s", type(exc).__name__)
            if limited and attempt == 0:
                time.sleep(2.0)
                continue
            return None
    return None


def extract_prd_fields(text_content: str) -> Dict[str, Any]:
    """Return the extracted fields plus ``extraction_mode`` ("gemini" or "heuristic")."""
    text_content = text_content[:MAX_PRD_CHARS]
    raw = _call_gemini(build_extraction_prompt(text_content))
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
    parsed["extraction_mode"] = "gemini"
    return parsed
