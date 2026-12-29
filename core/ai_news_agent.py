"""Score separate headlines for every active asset with OpenAI."""

from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

try:
    from openai import OpenAI
except ImportError:  # validated at runtime with a neutral fallback
    OpenAI = None  # type: ignore[assignment]

from config import ACTIVE_ASSETS, OPENAI_NEWS_MODEL, OPENAI_TIMEOUT_SECONDS
from json_store import atomic_write_json, load_json

load_dotenv()

OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
NEWS_FILE = Path("news_snapshot.json")
OUTPUT_FILE = Path("ai_news_snapshot.json")

ASSET_CONTEXT = {
    "GOLD": (
        "GOLD / XAUUSD. Account for the Federal Reserve, US dollar, Treasury "
        "yields, inflation, geopolitical risk, and safe-haven demand. "
        "BULLISH supports GOLD and BEARISH pressures GOLD."
    )
}


def get_asset_headlines(news_data: dict[str, Any], asset: str) -> list[str]:
    news = news_data.get("news", {})
    articles = news.get(asset.upper(), []) if isinstance(news, dict) else []
    if not isinstance(articles, list):
        return []
    return [
        str(article["title"])
        for article in articles[:10]
        if isinstance(article, dict) and article.get("title")
    ]


def get_gold_headlines(news_data: dict[str, Any]) -> list[str]:
    return get_asset_headlines(news_data, "GOLD")


def headline_digest(headlines: list[str]) -> str:
    normalized = "\n".join(line.strip() for line in headlines if line.strip())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def reusable_previous_result(
    previous: dict[str, Any], asset: str, digest: str
) -> dict[str, Any] | None:
    if not isinstance(previous, dict):
        return None
    hashes = previous.get("headline_hashes", {})
    previous_digest = hashes.get(asset) if isinstance(hashes, dict) else None
    if previous_digest is None and asset == "GOLD":
        previous_digest = previous.get("headline_hash")
    if previous_digest != digest:
        return None
    ai_news = previous.get("ai_news", {})
    result = ai_news.get(asset) if isinstance(ai_news, dict) else None
    if not isinstance(result, dict):
        return None
    if result.get("status") != "ok":
        return None
    required = {"bias", "score", "confidence", "reason"}
    return dict(result) if required.issubset(result) else None


def parse_ai_json(text: str | None) -> dict[str, Any] | None:
    if not text:
        return None
    cleaned = text.strip().replace("```json", "").replace("```", "").strip()
    try:
        parsed = json.loads(cleaned)
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start < 0 or end <= start:
            return None
        try:
            parsed = json.loads(cleaned[start : end + 1])
            return parsed if isinstance(parsed, dict) else None
        except json.JSONDecodeError:
            return None


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def neutral_result(reason: str, status: str = "error") -> dict[str, Any]:
    return {
        "bias": "NEUTRAL",
        "score": 0.0,
        "confidence": 0.0,
        "reason": reason,
        "status": status,
    }


def safe_openai_error(exc: Exception) -> str:
    status_code = getattr(exc, "status_code", None)
    if status_code is None:
        response = getattr(exc, "response", None)
        status_code = getattr(response, "status_code", None)
    label = type(exc).__name__
    return f"{label} (status {status_code})" if status_code else label


def normalize_result(data: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(data, dict):
        return neutral_result("AI response could not be parsed.")

    bias = str(data.get("bias", "NEUTRAL")).strip().upper()
    if bias not in {"BULLISH", "BEARISH", "NEUTRAL"}:
        bias = "NEUTRAL"
    try:
        score = clamp(float(data.get("score", 0.0)), -1.0, 1.0)
    except (TypeError, ValueError):
        score = 0.0
    try:
        confidence = clamp(float(data.get("confidence", 0.0)), 0.0, 100.0)
    except (TypeError, ValueError):
        confidence = 0.0

    return {
        "bias": bias,
        "score": round(score, 4),
        "confidence": round(confidence, 1),
        "reason": str(data.get("reason", "")),
        "status": "ok",
    }


def analyze_asset_news(asset: str, headlines: list[str]) -> dict[str, Any]:
    if not headlines:
        return neutral_result(f"No {asset} headlines available.", "no_data")
    if OpenAI is None:
        return neutral_result("The openai Python package is not installed.")
    if not OPENAI_API_KEY:
        return neutral_result("OPENAI_API_KEY is not configured.")

    context = ASSET_CONTEXT.get(
        asset,
        f"{asset}. BULLISH supports {asset} and BEARISH pressures {asset}.",
    )
    headline_text = "\n".join(f"- {headline}" for headline in headlines)
    prompt = f"""
Analyze the likely short-term directional effect of these headlines on {context}
Use only the supplied headlines. Conflicting headlines must reduce confidence.
Long-term price targets are weak short-term evidence.

Return only valid JSON in exactly this form:
{{
  "bias": "BULLISH|BEARISH|NEUTRAL",
  "score": 0.0,
  "confidence": 0,
  "reason": "short explanation"
}}

Rules:
- score must be between -1 and +1
- confidence must be between 0 and 100

HEADLINES:
{headline_text}
""".strip()

    try:
        client = OpenAI(
            api_key=OPENAI_API_KEY,
            timeout=float(OPENAI_TIMEOUT_SECONDS),
        )
        response = client.responses.create(model=OPENAI_NEWS_MODEL, input=prompt)
        return normalize_result(parse_ai_json(response.output_text))
    except Exception as exc:
        safe_error = safe_openai_error(exc)
        print(asset, "OPENAI ERROR:", safe_error)
        return neutral_result(f"OpenAI request failed: {safe_error}. Will retry.")


def analyze_gold_news(headlines: list[str]) -> dict[str, Any]:
    return analyze_asset_news("GOLD", headlines)


def main() -> None:
    print("\n" + "=" * 60)
    print("GOLD AI NEWS AGENT")
    print("=" * 60)
    print("MODEL:", OPENAI_NEWS_MODEL)
    print("ACTIVE ASSETS:", ACTIVE_ASSETS)

    news_data = load_json(NEWS_FILE, {})
    if not isinstance(news_data, dict):
        news_data = {}
    previous = load_json(OUTPUT_FILE, {})
    if not isinstance(previous, dict):
        previous = {}

    results: dict[str, dict[str, Any]] = {}
    headline_counts: dict[str, int] = {}
    headline_hashes: dict[str, str] = {}
    cache_hits: dict[str, bool] = {}

    for configured_asset in ACTIVE_ASSETS:
        asset = str(configured_asset).upper()
        headlines = get_asset_headlines(news_data, asset)
        digest = headline_digest(headlines)
        cached_result = reusable_previous_result(previous, asset, digest)

        print("\n" + "-" * 60)
        print(asset, "AI NEWS AGENT")
        print("-" * 60)
        print(asset, "HEADLINES:", len(headlines))
        if cached_result is not None:
            print("AI ANALYSIS: REUSED (headlines unchanged)")
            result = cached_result
            cache_hit = True
        else:
            print("AI ANALYSIS: NEW OPENAI REQUEST")
            result = analyze_asset_news(asset, headlines)
            cache_hit = False

        print("BIAS:", result["bias"])
        print("SCORE:", result["score"])
        print("CONFIDENCE:", result["confidence"])
        print("REASON:", result["reason"])
        results[asset] = result
        headline_counts[asset] = len(headlines)
        headline_hashes[asset] = digest
        cache_hits[asset] = cache_hit

    combined_hash = headline_digest(
        [f"{asset}:{headline_hashes[asset]}" for asset in sorted(headline_hashes)]
    )
    snapshot = {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "source_news_updated_at": news_data.get("updated_at"),
        "model": OPENAI_NEWS_MODEL,
        "active_assets": [str(asset).upper() for asset in ACTIVE_ASSETS],
        "headline_count": sum(headline_counts.values()),
        "headline_counts": headline_counts,
        "headline_hash": combined_hash,
        "headline_hashes": headline_hashes,
        "cache_hit": all(cache_hits.values()) if cache_hits else False,
        "cache_hits": cache_hits,
        "ai_news": results,
    }
    atomic_write_json(OUTPUT_FILE, snapshot)
    print("\nSaved:", OUTPUT_FILE)


if __name__ == "__main__":
    main()
