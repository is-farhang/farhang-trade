"""Combine GOLD technical, macro and AI-news inputs into one fresh decision."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from config import (
    ACTIVE_ASSETS,
    GOLD_INSTRUMENT_ID,
    MACRO_WEIGHT,
    MAX_DECISION_HISTORY_RECORDS,
    MAX_MACRO_OBSERVATION_AGE_DAYS,
    MAX_MACRO_SNAPSHOT_AGE_SECONDS,
    MAX_NEWS_SNAPSHOT_AGE_SECONDS,
    MAX_TECHNICAL_SNAPSHOT_AGE_SECONDS,
    MIN_SIGNAL_STRENGTH,
    NEWS_WEIGHT,
    TECHNICAL_WAIT_MIN_STRENGTH,
    TECHNICAL_WEIGHT,
)
from json_store import atomic_write_json, load_json

TECH_FILE = Path("technical_snapshot.json")
MACRO_FILE = Path("macro_snapshot.json")
AI_NEWS_FILE = Path("ai_news_snapshot.json")
OUTPUT_FILE = Path("decision_snapshot.json")
HISTORY_FILE = Path("decision_history.json")


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def parse_datetime(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        result = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if result.tzinfo is None:
        result = result.replace(tzinfo=timezone.utc)
    return result.astimezone(timezone.utc)


def age_seconds(value: Any) -> float | None:
    timestamp = parse_datetime(value)
    if timestamp is None:
        return None
    return (utc_now() - timestamp).total_seconds()


def clamp(value: float, low: float = -1.0, high: float = 1.0) -> float:
    return max(low, min(high, float(value)))


def safe_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def normalize_signal(value: Any) -> str:
    signal = str(value or "WAIT").strip().upper()
    return signal if signal in {"BUY", "SELL"} else "WAIT"


def technical_data(snapshot: dict[str, Any], asset: str = "GOLD") -> dict[str, Any]:
    data = snapshot.get(asset, {}) if isinstance(snapshot, dict) else {}
    if not isinstance(data, dict):
        data = {}

    raw_score = safe_float(data.get("score"))
    normalized_score = clamp(raw_score / 4.0)
    signal = normalize_signal(data.get("signal"))
    updated_at = data.get("updated_at") or snapshot.get("updated_at")
    snapshot_age = age_seconds(updated_at)
    block_reason: str | None = None

    if not data:
        block_reason = "Technical snapshot unavailable"
    elif str(data.get("instrument_id")) != str(GOLD_INSTRUMENT_ID):
        block_reason = "Technical snapshot belongs to a different instrument"
    elif data.get("data_quality_ok") is not True:
        block_reason = str(
            data.get("data_quality_reason") or "Technical data-quality check failed"
        )
    elif snapshot_age is None:
        block_reason = "Technical timestamp unavailable"
    elif snapshot_age < -30:
        block_reason = "Technical timestamp is in the future"
    elif snapshot_age > MAX_TECHNICAL_SNAPSHOT_AGE_SECONDS:
        block_reason = f"Technical snapshot stale: {snapshot_age:.0f}s old"
    elif "collecting technical history" in str(data.get("reason", "")).lower():
        block_reason = "Technical history not ready"

    return {
        "score": normalized_score,
        "raw_score": raw_score,
        "signal": signal,
        "reason": str(data.get("reason", "")),
        "rsi": data.get("rsi"),
        "snapshot_age_seconds": snapshot_age,
        "data_block_reason": block_reason,
        "data_source": data.get("data_source"),
        "latest_completed_candle": data.get("latest_completed_candle"),
    }


def _macro_change(snapshot: dict[str, Any], key: str) -> float:
    data = snapshot.get("macro", {}).get(key)
    return safe_float(data.get("change")) if isinstance(data, dict) else 0.0


def macro_observation_age_days(snapshot: dict[str, Any], key: str) -> int | None:
    macro = snapshot.get("macro", {}) if isinstance(snapshot, dict) else {}
    data = macro.get(key) if isinstance(macro, dict) else None
    latest = data.get("latest") if isinstance(data, dict) else None
    value = latest.get("date") if isinstance(latest, dict) else None
    try:
        observed_date = datetime.strptime(str(value), "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None
    return (utc_now().date() - observed_date).days


def macro_score(snapshot: dict[str, Any]) -> tuple[float, str | None]:
    age = age_seconds(snapshot.get("updated_at")) if isinstance(snapshot, dict) else None
    if age is None or age < -30 or age > MAX_MACRO_SNAPSHOT_AGE_SECONDS:
        return 0.0, "Macro snapshot unavailable or stale; neutralized"

    required_series = (
        "USD_BROAD_INDEX",
        "US_10Y_YIELD",
        "BREAKEVEN_INFLATION_10Y",
        "FED_FUNDS_RATE",
    )
    observation_ages = {
        key: macro_observation_age_days(snapshot, key)
        for key in required_series
    }
    max_observation_age_days = {
        "USD_BROAD_INDEX": 14,
        "US_10Y_YIELD": 7,
        "BREAKEVEN_INFLATION_10Y": 7,
        "FED_FUNDS_RATE": 7,
    }
    invalid = {
        key: value
        for key, value in observation_ages.items()
        if value is None
        or value < 0
        or value > max_observation_age_days[key]
    }
    if invalid:
        details = ", ".join(
            f"{key}={value if value is not None else 'missing'}d"
            for key, value in invalid.items()
        )
        return 0.0, f"Macro observation stale ({details}); neutralized"

    # Magnitude-aware macro scoring for GOLD.
    usd_change = _macro_change(snapshot, "USD_BROAD_INDEX")
    yield_change = _macro_change(snapshot, "US_10Y_YIELD")
    breakeven_change = _macro_change(snapshot, "BREAKEVEN_INFLATION_10Y")
    fed_change = _macro_change(snapshot, "FED_FUNDS_RATE")

    contributions = (
        -0.40 * clamp(usd_change / 0.50),
        -0.35 * clamp(yield_change / 0.10),
         0.15 * clamp(breakeven_change / 0.05),
        -0.10 * clamp(fed_change / 0.25),
    )
    return clamp(sum(contributions)), None


def news_score(snapshot: dict[str, Any], asset: str = "GOLD") -> tuple[float, str | None]:
    age = age_seconds(snapshot.get("updated_at")) if isinstance(snapshot, dict) else None
    if age is None or age < -30 or age > MAX_NEWS_SNAPSHOT_AGE_SECONDS:
        return 0.0, "AI-news snapshot unavailable or stale; neutralized"
    data = snapshot.get("ai_news", {}).get(asset, {})
    if not isinstance(data, dict):
        return 0.0, "AI-news GOLD data unavailable; neutralized"
    score = clamp(safe_float(data.get("score")))
    confidence = max(0.0, min(100.0, safe_float(data.get("confidence"))))
    return clamp(score * confidence / 100.0), None


def weighted_score(technical: float, macro: float, news: float) -> float:
    return clamp(
        technical * TECHNICAL_WEIGHT + macro * MACRO_WEIGHT + news * NEWS_WEIGHT
    )


def direction_from_score(final_score: float) -> str:
    threshold = MIN_SIGNAL_STRENGTH / 100.0
    if final_score >= threshold:
        return "BUY"
    if final_score <= -threshold:
        return "SELL"
    return "WAIT"


def apply_technical_veto(
    candidate: str, confidence: float, technical_signal: str
) -> tuple[str, str | None]:
    """Apply the approved conflict veto and separate technical-WAIT rule."""

    candidate = normalize_signal(candidate)
    technical_signal = normalize_signal(technical_signal)
    if candidate == "WAIT":
        return "WAIT", f"Final score below {MIN_SIGNAL_STRENGTH:.0f}%"
    if technical_signal in {"BUY", "SELL"} and technical_signal != candidate:
        return "WAIT", f"Technical veto: {technical_signal} opposes {candidate}"
    if technical_signal == "WAIT" and confidence < TECHNICAL_WAIT_MIN_STRENGTH:
        return (
            "WAIT",
            f"Technical WAIT requires at least {TECHNICAL_WAIT_MIN_STRENGTH:.0f}%",
        )
    return candidate, None


def main() -> int:
    technical_snapshot = load_json(TECH_FILE, {})
    macro_snapshot = load_json(MACRO_FILE, {})
    ai_news_snapshot = load_json(AI_NEWS_FILE, {})
    decisions: dict[str, Any] = {}

    print("\n" + "=" * 60)
    print("GOLD FINAL DECISION ENGINE")
    print("=" * 60)
    print("ENTRY THRESHOLD:", f"{MIN_SIGNAL_STRENGTH:.1f}%")
    print(
        "WEIGHTS:",
        f"TECH {TECHNICAL_WEIGHT:.0%} | MACRO {MACRO_WEIGHT:.0%} | NEWS {NEWS_WEIGHT:.0%}",
    )

    for asset in ACTIVE_ASSETS:
        tech = technical_data(technical_snapshot, asset)
        macro_value, macro_note = macro_score(macro_snapshot)
        news_value, news_note = news_score(ai_news_snapshot, asset)
        final_score = weighted_score(tech["score"], macro_value, news_value)
        confidence = min(100.0, abs(final_score) * 100.0)
        candidate = direction_from_score(final_score)

        if tech["data_block_reason"]:
            decision = "WAIT"
            veto_reason = tech["data_block_reason"]
        else:
            decision, veto_reason = apply_technical_veto(
                candidate, confidence, tech["signal"]
            )

        notes = [note for note in (macro_note, news_note) if note]
        decisions[asset] = {
            "decision": decision,
            "entry_eligible": decision in {"BUY", "SELL"},
            "direction_candidate": candidate,
            "signal_strength": round(confidence, 1),
            # Keep full precision so 79.999% cannot round up to the 80% rule.
            "final_score": final_score,
            "technical_signal": tech["signal"],
            "technical_score": round(tech["score"], 4),
            "technical_raw_score": tech["raw_score"],
            "technical_reason": tech["reason"],
            "technical_rsi": tech["rsi"],
            "technical_snapshot_age_seconds": None
            if tech["snapshot_age_seconds"] is None
            else round(tech["snapshot_age_seconds"], 1),
            "technical_data_source": tech["data_source"],
            "technical_latest_completed_candle": tech["latest_completed_candle"],
            "macro_score": round(macro_value, 4),
            "news_score": round(news_value, 4),
            "technical_veto_reason": veto_reason,
            "blocked": decision == "WAIT" and bool(veto_reason),
            "block_reason": veto_reason,
            "notes": notes,
        }

        print("\nASSET:", asset)
        print("FINAL SCORE:", f"{final_score:+.4f} ({confidence:.1f}%)")
        print("TECHNICAL:", tech["signal"], f"{tech['score']:+.4f}")
        print("MACRO:", f"{macro_value:+.4f}")
        print("NEWS:", f"{news_value:+.4f}")
        print("DECISION:", decision)
        if veto_reason:
            print("BLOCK / VETO:", veto_reason)

    now_iso = utc_now().isoformat()
    snapshot = {
        "updated_at": now_iso,
        "decision_id": now_iso,
        "active_assets": list(ACTIVE_ASSETS),
        "entry_threshold": MIN_SIGNAL_STRENGTH / 100.0,
        "weights": {
            "technical": TECHNICAL_WEIGHT,
            "macro": MACRO_WEIGHT,
            "news": NEWS_WEIGHT,
        },
        "decisions": decisions,
    }
    history = load_json(HISTORY_FILE, [])
    if not isinstance(history, list):
        history = []
    history.append(snapshot)
    atomic_write_json(HISTORY_FILE, history[-MAX_DECISION_HISTORY_RECORDS:])
    atomic_write_json(OUTPUT_FILE, snapshot)
    print("Saved:", OUTPUT_FILE)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
