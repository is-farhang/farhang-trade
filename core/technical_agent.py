"""Build the GOLD technical snapshot from eToro one-minute market data.

The preferred source is eToro's one-minute OHLC candle endpoint. The live rate
endpoint is used for the current bid/ask, spread, and provisional intra-minute
view. If broker candles are temporarily unavailable, a conservative local
one-minute fallback candle is built from rate snapshots.

Only completed one-minute candles drive the persisted technical score used by
the decision engine. The provisional intra-minute view is logged separately and
does not directly authorize an entry.
"""

from __future__ import annotations

import json
import math
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

import requests

from config import (
    API_TIMEOUT_SECONDS,
    GOLD_INSTRUMENT_ID,
    MAX_ENTRY_SPREAD_PERCENT,
    MAX_RATE_AGE_SECONDS,
    MAX_TECHNICAL_HISTORY_SAMPLES,
    TECHNICAL_CANDLE_CLOSE_GRACE_SECONDS,
    TECHNICAL_CANDLE_COUNT,
    TECHNICAL_CANDLE_DIRECTION,
    TECHNICAL_CANDLE_ENDPOINT_ENABLED,
    TECHNICAL_CANDLE_INTERVAL,
    TECHNICAL_SAMPLE_INTERVAL_SECONDS,
)
from json_store import atomic_write_json
from trading_credentials import credentials_for_mode
from trading_environment import ENVIRONMENT

CREDENTIALS = credentials_for_mode(ENVIRONMENT.mode)
API_KEY = CREDENTIALS.api_key
USER_KEY = CREDENTIALS.user_key

GOLD_ID = GOLD_INSTRUMENT_ID
ASSET = "GOLD"

RATES_URL = "https://public-api.etoro.com/api/v1/market-data/instruments/rates"
CANDLES_URL_TEMPLATE = (
    "https://public-api.etoro.com/api/v1/market-data/instruments/"
    "{instrument_id}/history/candles/{direction}/{interval}/{count}"
)

HISTORY_FILE = Path("technical_candle_history.json")
SNAPSHOT_FILE = Path("technical_snapshot.json")

SAMPLE_INTERVAL_SECONDS = TECHNICAL_SAMPLE_INTERVAL_SECONDS
MAX_HISTORY_SAMPLES = MAX_TECHNICAL_HISTORY_SAMPLES
FAST_MA_PERIOD = 5
SLOW_MA_PERIOD = 20
RSI_PERIOD = 14
VOLATILITY_PERIOD = 20
MOMENTUM_LOOKBACK = 4
MAX_SPREAD_PERCENT = MAX_ENTRY_SPREAD_PERCENT


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def utc_now_iso() -> str:
    return utc_now().isoformat()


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


def minute_start(value: datetime) -> datetime:
    return value.astimezone(timezone.utc).replace(second=0, microsecond=0)


def get_headers() -> dict[str, str | None]:
    return {
        "x-api-key": API_KEY,
        "x-user-key": USER_KEY,
        "x-request-id": str(uuid.uuid4()),
    }


def get_live_rate() -> dict[str, Any] | None:
    try:
        response = requests.get(
            RATES_URL,
            headers=get_headers(),
            params={"instrumentIds": str(GOLD_ID)},
            timeout=API_TIMEOUT_SECONDS,
        )
    except requests.RequestException as exc:
        print("RATE REQUEST ERROR:", exc)
        return None

    if response.status_code != 200:
        print("RATE HTTP:", response.status_code)
        print(response.text)
        return None

    try:
        payload = response.json()
    except ValueError:
        print("INVALID RATE RESPONSE")
        return None

    rates = payload.get("rates", []) if isinstance(payload, dict) else []
    if not isinstance(rates, list):
        return None

    for rate in rates:
        if not isinstance(rate, dict):
            continue
        instrument_id = rate.get("instrumentID", rate.get("instrumentId"))
        try:
            instrument_id = int(instrument_id)
        except (TypeError, ValueError):
            continue
        if instrument_id != GOLD_ID:
            continue
        try:
            bid = float(rate["bid"])
            ask = float(rate["ask"])
        except (KeyError, TypeError, ValueError):
            continue
        if bid <= 0 or ask <= 0 or ask < bid:
            continue
        result = dict(rate)
        result.update({"bid": bid, "ask": ask, "mid": (bid + ask) / 2.0})
        return result

    return None


def _walk_candle_rows(value: Any) -> Iterable[dict[str, Any]]:
    """Yield candle-shaped dictionaries from wrapped or direct API payloads."""

    if isinstance(value, dict):
        has_time = any(key in value for key in ("fromDate", "time", "timestamp"))
        has_ohlc = all(key in value for key in ("open", "high", "low", "close"))
        if has_time and has_ohlc:
            yield value
            return
        for nested in value.values():
            yield from _walk_candle_rows(nested)
    elif isinstance(value, list):
        for item in value:
            yield from _walk_candle_rows(item)


def normalize_candle(raw: dict[str, Any], *, source: str) -> dict[str, Any] | None:
    timestamp = raw.get("fromDate") or raw.get("time") or raw.get("timestamp")
    opened_at = parse_datetime(timestamp)
    if opened_at is None:
        return None

    instrument_id = raw.get("instrumentID", raw.get("instrumentId", GOLD_ID))
    try:
        if int(instrument_id) != GOLD_ID:
            return None
    except (TypeError, ValueError):
        return None

    try:
        open_price = float(raw["open"])
        high = float(raw["high"])
        low = float(raw["low"])
        close = float(raw["close"])
        volume = float(raw.get("volume", 0.0) or 0.0)
    except (KeyError, TypeError, ValueError):
        return None

    if min(open_price, high, low, close) <= 0:
        return None
    if high < max(open_price, close) or low > min(open_price, close) or high < low:
        return None

    return {
        "timestamp": minute_start(opened_at).isoformat(),
        "open": open_price,
        "high": high,
        "low": low,
        "close": close,
        "volume": volume,
        "source": source,
    }


def completed_candles(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    cutoff = utc_now() - timedelta(seconds=TECHNICAL_CANDLE_CLOSE_GRACE_SECONDS)
    by_timestamp: dict[str, dict[str, Any]] = {}

    for row in rows:
        normalized = normalize_candle(row, source="broker_one_minute_candle")
        if normalized is None:
            continue
        start = parse_datetime(normalized["timestamp"])
        if start is None:
            continue
        if start + timedelta(seconds=SAMPLE_INTERVAL_SECONDS) > cutoff:
            # Do not let a still-forming candle authorize an entry.
            continue
        by_timestamp[normalized["timestamp"]] = normalized

    return [by_timestamp[key] for key in sorted(by_timestamp)]


def fetch_broker_candles() -> tuple[list[dict[str, Any]] | None, str]:
    if not TECHNICAL_CANDLE_ENDPOINT_ENABLED:
        return None, "Broker candle endpoint disabled"

    configured = str(TECHNICAL_CANDLE_DIRECTION).strip().lower() or "desc"
    directions = [configured]
    opposite = "asc" if configured == "desc" else "desc"
    if opposite not in directions:
        directions.append(opposite)

    failures: list[str] = []
    for direction in directions:
        url = CANDLES_URL_TEMPLATE.format(
            instrument_id=GOLD_ID,
            direction=direction,
            interval=TECHNICAL_CANDLE_INTERVAL,
            count=TECHNICAL_CANDLE_COUNT,
        )
        try:
            response = requests.get(
                url,
                headers=get_headers(),
                timeout=API_TIMEOUT_SECONDS,
            )
        except requests.RequestException as exc:
            failures.append(f"{direction}: {exc}")
            continue

        if response.status_code != 200:
            failures.append(f"{direction}: HTTP {response.status_code}")
            continue

        try:
            payload = response.json()
        except ValueError:
            failures.append(f"{direction}: invalid JSON")
            continue

        candles = completed_candles(_walk_candle_rows(payload))
        if candles:
            return candles, f"broker candles ({direction})"
        failures.append(f"{direction}: no completed candles")

    return None, "; ".join(failures) or "Broker candles unavailable"


def default_history() -> dict[str, Any]:
    return {
        "version": 2,
        "asset": ASSET,
        "instrument_id": GOLD_ID,
        "interval": TECHNICAL_CANDLE_INTERVAL,
        "candles": [],
        "fallback_pending": None,
    }


def load_history() -> dict[str, Any]:
    try:
        with HISTORY_FILE.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return default_history()

    if not isinstance(data, dict):
        return default_history()
    try:
        stored_instrument_id = int(data.get("instrument_id"))
    except (TypeError, ValueError):
        return default_history()
    if stored_instrument_id != GOLD_ID:
        return default_history()
    candles = data.get("candles", [])
    if not isinstance(candles, list):
        candles = []

    cleaned: list[dict[str, Any]] = []
    for item in candles:
        if not isinstance(item, dict):
            continue
        normalized = normalize_candle(item, source=str(item.get("source") or "local"))
        if normalized is not None:
            cleaned.append(normalized)

    result = default_history()
    result.update(data)
    result["candles"] = merge_candles([], cleaned)
    if not isinstance(result.get("fallback_pending"), dict):
        result["fallback_pending"] = None
    return result


def merge_candles(
    existing: list[dict[str, Any]], incoming: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    by_timestamp: dict[str, dict[str, Any]] = {}
    for item in [*existing, *incoming]:
        if not isinstance(item, dict) or not item.get("timestamp"):
            continue
        key = str(item["timestamp"])
        current = by_timestamp.get(key)
        # Broker OHLC wins over a locally sampled fallback for the same minute.
        if current is None or str(item.get("source", "")).startswith("broker"):
            by_timestamp[key] = item
    ordered = [by_timestamp[key] for key in sorted(by_timestamp)]
    return ordered[-MAX_HISTORY_SAMPLES:]


def update_fallback_candles(
    history: dict[str, Any], live_mid: float
) -> tuple[list[dict[str, Any]], bool]:
    """Build a conservative minute candle from available rate snapshots."""

    now_minute = minute_start(utc_now())
    current_key = now_minute.isoformat()
    pending = history.get("fallback_pending")
    if not isinstance(pending, dict) or pending.get("timestamp") != current_key:
        completed: list[dict[str, Any]] = []
        if isinstance(pending, dict):
            normalized = normalize_candle(pending, source="rate_snapshot_fallback")
            if normalized is not None:
                completed.append(normalized)
        history["fallback_pending"] = {
            "timestamp": current_key,
            "open": live_mid,
            "high": live_mid,
            "low": live_mid,
            "close": live_mid,
            "volume": 0.0,
            "source": "rate_snapshot_fallback",
        }
        return completed, bool(completed)

    try:
        pending["high"] = max(float(pending["high"]), live_mid)
        pending["low"] = min(float(pending["low"]), live_mid)
        pending["close"] = live_mid
    except (KeyError, TypeError, ValueError):
        history["fallback_pending"] = {
            "timestamp": current_key,
            "open": live_mid,
            "high": live_mid,
            "low": live_mid,
            "close": live_mid,
            "volume": 0.0,
            "source": "rate_snapshot_fallback",
        }
    return [], False


def sma(values: list[float], period: int) -> float | None:
    if len(values) < period:
        return None
    return sum(values[-period:]) / period


def calculate_rsi(values: list[float], period: int = 14) -> float | None:
    if len(values) < period + 1:
        return None
    recent = values[-(period + 1) :]
    gains: list[float] = []
    losses: list[float] = []
    for previous, current in zip(recent, recent[1:]):
        change = current - previous
        gains.append(max(change, 0.0))
        losses.append(max(-change, 0.0))
    average_gain = sum(gains) / period
    average_loss = sum(losses) / period
    if average_loss == 0:
        return 100.0
    if average_gain == 0:
        return 0.0
    relative_strength = average_gain / average_loss
    return 100.0 - (100.0 / (1.0 + relative_strength))


def calculate_volatility(values: list[float], period: int = 20) -> float | None:
    if len(values) < period:
        return None
    sample = values[-period:]
    mean = sum(sample) / len(sample)
    variance = sum((value - mean) ** 2 for value in sample) / len(sample)
    return math.sqrt(variance)


def calculate_momentum(values: list[float], lookback: int) -> float | None:
    if len(values) <= lookback:
        return None
    current = values[-1]
    previous = values[-(lookback + 1)]
    if previous == 0:
        return None
    return ((current - previous) / previous) * 100.0


def analyze(prices: list[float], bid: float, ask: float) -> dict[str, Any]:
    minimum_samples = max(
        SLOW_MA_PERIOD,
        RSI_PERIOD + 1,
        VOLATILITY_PERIOD,
        MOMENTUM_LOOKBACK + 1,
    )
    if len(prices) < minimum_samples:
        return {
            "signal": "WAIT",
            "score": 0,
            "reason": "Collecting technical history",
            "rsi": None,
            "momentum": None,
            "volatility": None,
            "spread_percent": None,
            "samples": len(prices),
        }

    fast_ma = sma(prices, FAST_MA_PERIOD)
    slow_ma = sma(prices, SLOW_MA_PERIOD)
    rsi = calculate_rsi(prices, RSI_PERIOD)
    volatility = calculate_volatility(prices, VOLATILITY_PERIOD)
    momentum = calculate_momentum(prices, MOMENTUM_LOOKBACK)
    current = prices[-1]
    spread_percent = ((ask - bid) / current) * 100.0

    score = 0
    reasons: list[str] = []

    if fast_ma is not None and slow_ma is not None:
        if fast_ma > slow_ma:
            score += 2
            reasons.append("uptrend")
        elif fast_ma < slow_ma:
            score -= 2
            reasons.append("downtrend")
        else:
            reasons.append("flat trend")

    if momentum is not None:
        if momentum > 0.03:
            score += 1
            reasons.append("positive momentum")
        elif momentum < -0.03:
            score -= 1
            reasons.append("negative momentum")
        else:
            reasons.append("neutral momentum")

    if rsi is not None:
        if 50 < rsi < 70:
            score += 1
            reasons.append("healthy bullish RSI")
        elif 30 < rsi < 50:
            score -= 1
            reasons.append("weak RSI")
        elif rsi >= 75:
            score -= 1
            reasons.append("overbought")
        elif rsi <= 25:
            score += 1
            reasons.append("oversold")
        else:
            reasons.append("neutral RSI")

    if spread_percent > MAX_SPREAD_PERCENT:
        return {
            "signal": "WAIT",
            "score": score,
            "reason": "Spread too high",
            "rsi": rsi,
            "momentum": momentum,
            "volatility": volatility,
            "spread_percent": spread_percent,
            "samples": len(prices),
        }

    # The final decision engine applies the approved technical veto. This
    # module only produces the closed-candle signal and numeric score.
    if score >= 3:
        signal = "BUY"
    elif score <= -3:
        signal = "SELL"
    else:
        signal = "WAIT"

    if rsi is not None and rsi <= 25:
        reasons.append("deeply oversold")
    elif rsi is not None and rsi >= 75:
        reasons.append("deeply overbought")

    return {
        "signal": signal,
        "score": score,
        "reason": ", ".join(reasons),
        "rsi": rsi,
        "momentum": momentum,
        "volatility": volatility,
        "spread_percent": spread_percent,
        "samples": len(prices),
    }


def latest_candle_age(candles: list[dict[str, Any]]) -> float | None:
    if not candles:
        return None
    started_at = parse_datetime(candles[-1].get("timestamp"))
    if started_at is None:
        return None
    closed_at = started_at + timedelta(seconds=SAMPLE_INTERVAL_SECONDS)
    return (utc_now() - closed_at).total_seconds()


def main() -> int:
    print("\n" + "=" * 64)
    print(f"{ASSET} TECHNICAL AGENT - ONE-MINUTE CANDLES")
    print("=" * 64)

    live = get_live_rate()
    if live is None:
        print("NO LIVE RATE FOR:", ASSET)
        return 1

    bid = float(live["bid"])
    ask = float(live["ask"])
    mid = float(live["mid"])
    history = load_history()
    existing = history.get("candles", [])
    existing = existing if isinstance(existing, list) else []
    previous_latest = existing[-1].get("timestamp") if existing else None

    broker_candles, candle_note = fetch_broker_candles()
    if broker_candles is not None:
        merged = merge_candles(existing, broker_candles)
        history["candles"] = merged
        history["fallback_pending"] = None
        data_source = "broker_one_minute_candles"
    else:
        completed_fallback, _ = update_fallback_candles(history, mid)
        merged = merge_candles(existing, completed_fallback)
        history["candles"] = merged
        data_source = "rate_snapshot_fallback"

    candles = history["candles"]
    current_latest = candles[-1].get("timestamp") if candles else None
    sample_added = bool(current_latest and current_latest != previous_latest)
    closes = [float(candle["close"]) for candle in candles]

    closed_result = analyze(closes, bid, ask)
    live_prices = [*closes, mid] if closes else []
    live_result = analyze(live_prices, bid, ask) if live_prices else closed_result

    rate_time = parse_datetime(live.get("date"))
    rate_age = (utc_now() - rate_time).total_seconds() if rate_time else None
    candle_age = latest_candle_age(candles)
    spread_percent = ((ask - bid) / mid) * 100.0

    data_quality_ok = True
    quality_reasons: list[str] = []
    if rate_age is None:
        data_quality_ok = False
        quality_reasons.append("Missing broker rate timestamp")
    elif rate_age < -30:
        data_quality_ok = False
        quality_reasons.append("Broker rate timestamp is in the future")
    elif rate_age > MAX_RATE_AGE_SECONDS:
        data_quality_ok = False
        quality_reasons.append(f"Broker rate stale: {rate_age:.0f}s")
    if spread_percent > MAX_SPREAD_PERCENT:
        data_quality_ok = False
        quality_reasons.append(f"Spread too high: {spread_percent:.4f}%")
    if not candles:
        data_quality_ok = False
        quality_reasons.append("No completed one-minute candles")
    elif candle_age is None:
        data_quality_ok = False
        quality_reasons.append("Latest candle timestamp unavailable")
    elif candle_age > max(180.0, SAMPLE_INTERVAL_SECONDS * 3.0):
        data_quality_ok = False
        quality_reasons.append(f"Latest candle stale: {candle_age:.0f}s")

    history.update(
        {
            "version": 2,
            "asset": ASSET,
            "interval": TECHNICAL_CANDLE_INTERVAL,
            "updated_at": utc_now_iso(),
            "data_source": data_source,
        }
    )
    atomic_write_json(HISTORY_FILE, history)

    snapshot = {
        ASSET: {
            "updated_at": utc_now_iso(),
            "instrument_id": GOLD_ID,
            "bid": bid,
            "ask": ask,
            "rate_timestamp": live.get("date"),
            "rate_age_seconds": None if rate_age is None else round(rate_age, 1),
            "sample_interval_seconds": SAMPLE_INTERVAL_SECONDS,
            "sample_added": sample_added,
            "latest_completed_candle": current_latest,
            "latest_candle_age_seconds": (
                None if candle_age is None else round(candle_age, 1)
            ),
            "data_source": data_source,
            "candle_endpoint_note": candle_note,
            "data_quality_ok": data_quality_ok,
            "data_quality_reason": "; ".join(quality_reasons) or None,
            **closed_result,
            "live_signal": live_result.get("signal"),
            "live_score": live_result.get("score"),
            "live_rsi": live_result.get("rsi"),
            "live_momentum": live_result.get("momentum"),
        }
    }
    atomic_write_json(SNAPSHOT_FILE, snapshot)

    print("SOURCE:", data_source)
    print("CANDLE ENDPOINT:", candle_note)
    print("BID / ASK:", bid, "/", ask)
    print("NEW CLOSED 1-MIN CANDLE:", sample_added)
    print("LATEST CLOSED CANDLE:", current_latest)
    print("CLOSED-CANDLE SIGNAL:", closed_result["signal"])
    print("CLOSED-CANDLE SCORE:", closed_result["score"])
    print("LIVE PROVISIONAL VIEW:", live_result.get("signal"), live_result.get("score"))
    print("RSI:", None if closed_result["rsi"] is None else round(closed_result["rsi"], 2))
    print(
        "MOMENTUM:",
        None
        if closed_result["momentum"] is None
        else f"{closed_result['momentum']:.4f}%",
    )
    print("SPREAD:", f"{spread_percent:.4f}%")
    print("DATA QUALITY:", "OK" if data_quality_ok else "BLOCKED")
    if quality_reasons:
        print("DATA QUALITY REASON:", "; ".join(quality_reasons))
    print("REASON:", closed_result["reason"])
    print("Saved:", SNAPSHOT_FILE)
    return 0



if __name__ == "__main__":
    raise SystemExit(main())
