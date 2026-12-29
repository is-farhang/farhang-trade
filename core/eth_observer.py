"""Read-only ETH technical, macro, and news observer for the local dashboard.

This module deliberately has no imports from the decision, order, reversal,
position-management, or execution layers.  It only performs GET requests and
writes ETH-specific observer JSON files for display by the dashboard.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import statistics
import threading
import time
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Iterable

import requests
from dotenv import load_dotenv

try:
    from openai import OpenAI
except ImportError:  # Display a neutral status when the optional client is absent.
    OpenAI = None  # type: ignore[assignment]

from config import (
    API_TIMEOUT_SECONDS,
    GOLD_INSTRUMENT_ID,
    OPENAI_NEWS_MODEL,
    OPENAI_TIMEOUT_SECONDS,
    TECHNICAL_CANDLE_CLOSE_GRACE_SECONDS,
    TECHNICAL_CANDLE_COUNT,
    TECHNICAL_CANDLE_INTERVAL,
)
from json_store import atomic_write_json, load_json
from trading_credentials import credentials_for_mode
from trading_environment import ENVIRONMENT

load_dotenv()

ASSET = "ETH"
ETH_INSTRUMENT_ID = 100001
BTC_INSTRUMENT_ID = 100000
OUTPUT_FILE = Path("eth_observer_snapshot.json")
HISTORY_FILE = Path("eth_technical_history.json")
BTC_HISTORY_FILE = Path("btc_technical_history.json")
RATES_URL = "https://public-api.etoro.com/api/v1/market-data/instruments/rates"
INSTRUMENTS_URL = "https://public-api.etoro.com/api/v1/market-data/search"
CANDLES_URL_TEMPLATE = (
    "https://public-api.etoro.com/api/v1/market-data/instruments/"
    "{instrument_id}/history/candles/{direction}/{interval}/{count}"
)
FRED_URL = "https://api.stlouisfed.org/fred/series/observations"
BING_NEWS_URL = "https://www.bing.com/news/search"

TECHNICAL_INTERVAL_SECONDS = 60
NEWS_INTERVAL_SECONDS = 120
MACRO_INTERVAL_SECONDS = 180
LONG_TERM_INTERVAL_SECONDS = 300
MAX_HISTORY_SAMPLES = 2000
NEWS_MAX_AGE_HOURS = 48
ALIGNMENT_WEIGHTS = {"technical": 0.65, "macro": 0.20, "news": 0.15}
LONG_TERM_WEIGHTS = {"15m": 0.15, "1h": 0.25, "4h": 0.30, "1d": 0.30}
LONG_TERM_TIMEFRAMES = {
    "15m": ("FifteenMinutes", timedelta(minutes=15)),
    "1h": ("OneHour", timedelta(hours=1)),
    "4h": ("FourHours", timedelta(hours=4)),
    "1d": ("OneDay", timedelta(days=1)),
}
LONG_TERM_ASSETS = {
    "GOLD": GOLD_INSTRUMENT_ID,
    "ETH": ETH_INSTRUMENT_ID,
    "BTC": BTC_INSTRUMENT_ID,
}

FRED_SERIES = {
    "US_10Y_YIELD": "DGS10",
    "FED_FUNDS_RATE": "DFF",
    "USD_BROAD_INDEX": "DTWEXBGS",
    "BREAKEVEN_INFLATION_10Y": "T10YIE",
}
NEWS_QUERIES = (
    "Ethereum price",
    "ETH cryptocurrency",
    "Ethereum ETF SEC",
)
BTC_NEWS_QUERIES = (
    "Bitcoin price",
    "BTC cryptocurrency",
    "Bitcoin ETF SEC institutional flows",
)

_instrument_cache: dict[str, Any] | None = None


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def utc_now_iso() -> str:
    return utc_now().isoformat()


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def parse_datetime(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def safe_error(exc: Exception) -> str:
    status = getattr(getattr(exc, "response", None), "status_code", None)
    label = type(exc).__name__
    return f"{label} (HTTP {status})" if status is not None else label


def market_headers() -> dict[str, str]:
    credentials = credentials_for_mode(ENVIRONMENT.mode)
    api_key = getattr(credentials, "api_key", None)
    user_key = getattr(credentials, "user_key", None)
    if not api_key or not user_key:
        raise RuntimeError(f"eToro market-data credentials are unavailable for {ENVIRONMENT.mode}")
    return {
        "x-api-key": str(api_key),
        "x-user-key": str(user_key),
        "x-request-id": str(uuid.uuid4()),
    }


def resolve_eth_instrument() -> dict[str, Any]:
    """Return eToro's immutable ETH instrument ID for read-only market data.

    The ID is published in eToro's official API example and was verified on
    this account against both the live-rate and candle endpoints.  Avoiding a
    metadata lookup is intentional because this account receives HTTP 403 from
    v2 search and an empty result from the v1 symbol search.
    """

    global _instrument_cache
    if _instrument_cache is not None:
        return dict(_instrument_cache)

    _instrument_cache = {
        "instrumentId": ETH_INSTRUMENT_ID,
        "symbol": ASSET,
        "displayName": "Ethereum",
        "type": "Crypto",
    }
    return dict(_instrument_cache)


def fetch_live_rate(instrument_id: int) -> dict[str, Any]:
    response = requests.get(
        RATES_URL,
        headers=market_headers(),
        params={"instrumentIds": str(instrument_id)},
        timeout=API_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    payload = response.json()
    rows = payload.get("rates", []) if isinstance(payload, dict) else []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        raw_id = row.get("instrumentID", row.get("instrumentId"))
        try:
            if int(raw_id) != instrument_id:
                continue
            bid = float(row["bid"])
            ask = float(row["ask"])
        except (KeyError, TypeError, ValueError):
            continue
        if bid <= 0 or ask <= 0 or ask < bid:
            continue
        return {**row, "bid": bid, "ask": ask, "mid": (bid + ask) / 2.0}
    raise RuntimeError("No valid live ETH rate was returned")


def _walk_candles(value: Any) -> Iterable[dict[str, Any]]:
    if isinstance(value, dict):
        has_time = any(key in value for key in ("fromDate", "time", "timestamp"))
        has_prices = all(key in value for key in ("open", "high", "low", "close"))
        if has_time and has_prices:
            yield value
            return
        for nested in value.values():
            yield from _walk_candles(nested)
    elif isinstance(value, list):
        for item in value:
            yield from _walk_candles(item)


def normalize_candle(raw: dict[str, Any], instrument_id: int) -> dict[str, Any] | None:
    opened_at = parse_datetime(raw.get("fromDate") or raw.get("time") or raw.get("timestamp"))
    if opened_at is None:
        return None
    raw_id = raw.get("instrumentID", raw.get("instrumentId", instrument_id))
    try:
        if int(raw_id) != instrument_id:
            return None
        opened = float(raw["open"])
        high = float(raw["high"])
        low = float(raw["low"])
        close = float(raw["close"])
        volume = float(raw.get("volume", 0.0) or 0.0)
    except (KeyError, TypeError, ValueError):
        return None
    if min(opened, high, low, close) <= 0:
        return None
    if high < max(opened, close) or low > min(opened, close) or high < low:
        return None
    minute = opened_at.replace(second=0, microsecond=0)
    return {
        "timestamp": minute.isoformat(),
        "open": opened,
        "high": high,
        "low": low,
        "close": close,
        "volume": volume,
        "source": "broker_one_minute_candle",
    }


def fetch_completed_candles(instrument_id: int) -> tuple[list[dict[str, Any]], str]:
    cutoff = utc_now() - timedelta(seconds=TECHNICAL_CANDLE_CLOSE_GRACE_SECONDS)
    failures: list[str] = []
    for direction in ("desc", "asc"):
        url = CANDLES_URL_TEMPLATE.format(
            instrument_id=instrument_id,
            direction=direction,
            interval=TECHNICAL_CANDLE_INTERVAL,
            count=TECHNICAL_CANDLE_COUNT,
        )
        try:
            response = requests.get(
                url,
                headers=market_headers(),
                timeout=API_TIMEOUT_SECONDS,
            )
            response.raise_for_status()
            payload = response.json()
        except (requests.RequestException, ValueError) as exc:
            failures.append(f"{direction}: {safe_error(exc)}")
            continue

        by_time: dict[str, dict[str, Any]] = {}
        for raw in _walk_candles(payload):
            candle = normalize_candle(raw, instrument_id)
            if candle is None:
                continue
            started = parse_datetime(candle["timestamp"])
            if started is None or started + timedelta(minutes=1) > cutoff:
                continue
            by_time[candle["timestamp"]] = candle
        if by_time:
            return [by_time[key] for key in sorted(by_time)], f"broker candles ({direction})"
        failures.append(f"{direction}: no completed candles")
    raise RuntimeError("; ".join(failures) or "ETH candles unavailable")


def fetch_long_term_candles(
    instrument_id: int,
    interval: str,
    duration: timedelta,
    count: int = 120,
) -> list[dict[str, Any]]:
    """Fetch completed multi-timeframe candles using read-only GET requests."""

    url = CANDLES_URL_TEMPLATE.format(
        instrument_id=instrument_id,
        direction="desc",
        interval=interval,
        count=count,
    )
    response = requests.get(url, headers=market_headers(), timeout=API_TIMEOUT_SECONDS)
    response.raise_for_status()
    payload = response.json()
    cutoff = utc_now() - timedelta(seconds=TECHNICAL_CANDLE_CLOSE_GRACE_SECONDS)
    by_time: dict[str, dict[str, Any]] = {}
    for raw in _walk_candles(payload):
        candle = normalize_candle(raw, instrument_id)
        if candle is None:
            continue
        started = parse_datetime(candle["timestamp"])
        if started is None or started + duration > cutoff:
            continue
        candle["source"] = f"broker_{interval}_candle"
        by_time[candle["timestamp"]] = candle
    candles = [by_time[key] for key in sorted(by_time)]
    if not candles:
        raise RuntimeError(f"No completed {interval} candles were returned")
    return candles


def _sma(values: list[float], period: int) -> float | None:
    return sum(values[-period:]) / period if len(values) >= period else None


def _rsi(values: list[float], period: int = 14) -> float | None:
    if len(values) < period + 1:
        return None
    sample = values[-(period + 1) :]
    changes = [current - previous for previous, current in zip(sample, sample[1:])]
    average_gain = sum(max(change, 0.0) for change in changes) / period
    average_loss = sum(max(-change, 0.0) for change in changes) / period
    if average_loss == 0:
        return 100.0
    if average_gain == 0:
        return 0.0
    relative_strength = average_gain / average_loss
    return 100.0 - 100.0 / (1.0 + relative_strength)


def analyze_prices(prices: list[float]) -> dict[str, Any]:
    """Return an informational one-minute indicator; never an order decision."""

    if len(prices) < 20:
        return {
            "signal": "WAIT",
            "score": 0.0,
            "rsi": None,
            "momentum": None,
            "volatility": None,
            "reason": "Collecting at least 20 completed one-minute candles",
            "samples": len(prices),
        }

    fast = _sma(prices, 5)
    slow = _sma(prices, 20)
    rsi = _rsi(prices)
    momentum = ((prices[-1] - prices[-5]) / prices[-5]) * 100.0
    returns = [
        ((current - previous) / previous) * 100.0
        for previous, current in zip(prices[-20:-1], prices[-19:])
        if previous
    ]
    volatility = statistics.pstdev(returns) if len(returns) >= 2 else 0.0

    points = 0
    reasons: list[str] = []
    if fast is not None and slow is not None:
        if fast > slow:
            points += 2
            reasons.append("short MA above long MA")
        elif fast < slow:
            points -= 2
            reasons.append("short MA below long MA")
        else:
            reasons.append("moving averages flat")
    if momentum > 0.08:
        points += 1
        reasons.append("positive momentum")
    elif momentum < -0.08:
        points -= 1
        reasons.append("negative momentum")
    else:
        reasons.append("momentum neutral")
    if rsi is not None:
        if 50 < rsi < 70:
            points += 1
            reasons.append("bullish RSI")
        elif 30 < rsi < 50:
            points -= 1
            reasons.append("weak RSI")
        elif rsi >= 75:
            points -= 1
            reasons.append("overbought")
        elif rsi <= 25:
            points += 1
            reasons.append("oversold")
        else:
            reasons.append("RSI neutral")

    signal = "BUY" if points >= 3 else "SELL" if points <= -3 else "WAIT"
    return {
        "signal": signal,
        "score": round(clamp(points / 4.0, -1.0, 1.0), 4),
        "rsi": None if rsi is None else round(rsi, 2),
        "momentum": round(momentum, 4),
        "volatility": round(volatility, 4),
        "reason": ", ".join(reasons),
        "samples": len(prices),
    }


def analyze_long_term_candles(candles: list[dict[str, Any]]) -> dict[str, Any]:
    """Score one informational timeframe; never create an order decision."""

    prices = [float(candle["close"]) for candle in candles]
    if len(prices) < 50:
        return {
            "status": "collecting",
            "bias": "NEUTRAL",
            "score": 0.0,
            "strength": 0.0,
            "samples": len(prices),
            "reason": "Collecting at least 50 completed candles",
        }

    close = prices[-1]
    sma20 = _sma(prices, 20)
    sma50 = _sma(prices, 50)
    rsi = _rsi(prices)
    momentum5 = ((close - prices[-6]) / prices[-6]) * 100.0
    change20 = ((close - prices[-21]) / prices[-21]) * 100.0
    true_ranges: list[float] = []
    for index in range(max(1, len(candles) - 14), len(candles)):
        candle = candles[index]
        previous_close = float(candles[index - 1]["close"])
        high = float(candle["high"])
        low = float(candle["low"])
        true_ranges.append(
            max(high - low, abs(high - previous_close), abs(low - previous_close))
        )
    atr14 = statistics.fmean(true_ranges)
    recent = candles[-10:]
    swing_low_10 = min(float(candle["low"]) for candle in recent)
    swing_high_10 = max(float(candle["high"]) for candle in recent)
    score = 0.0
    reasons: list[str] = []

    if close > float(sma20):
        score += 0.25
        reasons.append("price above SMA20")
    elif close < float(sma20):
        score -= 0.25
        reasons.append("price below SMA20")
    if float(sma20) > float(sma50):
        score += 0.35
        reasons.append("SMA20 above SMA50")
    elif float(sma20) < float(sma50):
        score -= 0.35
        reasons.append("SMA20 below SMA50")
    if rsi is not None and rsi >= 55.0:
        score += 0.20
        reasons.append("RSI bullish")
    elif rsi is not None and rsi <= 45.0:
        score -= 0.20
        reasons.append("RSI bearish")
    if momentum5 > 0:
        score += 0.10
    elif momentum5 < 0:
        score -= 0.10
    if change20 > 0:
        score += 0.10
    elif change20 < 0:
        score -= 0.10

    score = clamp(score, -1.0, 1.0)
    bias = "BULLISH" if score >= 0.20 else "BEARISH" if score <= -0.20 else "NEUTRAL"
    return {
        "status": "ok",
        "updated_at": utc_now_iso(),
        "bias": bias,
        "score": round(score, 4),
        "strength": round(abs(score) * 100.0, 1),
        "close": round(close, 6),
        "sma20": round(float(sma20), 6),
        "sma50": round(float(sma50), 6),
        "rsi": None if rsi is None else round(rsi, 2),
        "momentum5": round(momentum5, 4),
        "change20": round(change20, 4),
        "atr14": round(atr14, 6),
        "swing_low_10": round(swing_low_10, 6),
        "swing_high_10": round(swing_high_10, 6),
        "samples": len(prices),
        "reason": ", ".join(reasons),
    }


def combine_long_term_timeframes(timeframes: dict[str, Any]) -> dict[str, Any]:
    available: dict[str, float] = {}
    for key in LONG_TERM_WEIGHTS:
        section = timeframes.get(key)
        if isinstance(section, dict) and section.get("status") == "ok":
            available[key] = clamp(float(section.get("score", 0.0)), -1.0, 1.0)
    weight_total = sum(LONG_TERM_WEIGHTS[key] for key in available)
    if not available or weight_total <= 0:
        return {
            "status": "error",
            "updated_at": utc_now_iso(),
            "bias": "NEUTRAL",
            "score": 0.0,
            "strength": 0.0,
            "reason": "No live long-term timeframe is available",
        }
    score = sum(available[key] * LONG_TERM_WEIGHTS[key] for key in available) / weight_total
    score = clamp(score, -1.0, 1.0)
    bias = "BULLISH" if score >= 0.20 else "BEARISH" if score <= -0.20 else "NEUTRAL"
    return {
        "status": "ok" if len(available) == len(LONG_TERM_WEIGHTS) else "partial",
        "updated_at": utc_now_iso(),
        "bias": bias,
        "score": round(score, 4),
        "strength": round(abs(score) * 100.0, 1),
        "weights": dict(LONG_TERM_WEIGHTS),
        "available_timeframes": list(available),
        "reason": "Read-only multi-timeframe trend; not a trade command",
    }


def update_long_term() -> dict[str, Any]:
    assets: dict[str, Any] = {}
    for asset, instrument_id in LONG_TERM_ASSETS.items():
        timeframes: dict[str, Any] = {}
        for key, (interval, duration) in LONG_TERM_TIMEFRAMES.items():
            try:
                candles = fetch_long_term_candles(instrument_id, interval, duration)
                timeframes[key] = {
                    **analyze_long_term_candles(candles),
                    "interval": interval,
                }
            except Exception as exc:
                timeframes[key] = {
                    "status": "error",
                    "updated_at": utc_now_iso(),
                    "interval": interval,
                    "bias": "NEUTRAL",
                    "score": 0.0,
                    "reason": safe_error(exc),
                }
        assets[asset] = {
            "asset": asset,
            "instrument_id": instrument_id,
            "timeframes": timeframes,
            **combine_long_term_timeframes(timeframes),
        }
    return {
        "status": "ok" if any(item.get("status") in {"ok", "partial"} for item in assets.values()) else "error",
        "updated_at": utc_now_iso(),
        "refresh_seconds": LONG_TERM_INTERVAL_SECONDS,
        "trade_access": "NONE",
        "assets": assets,
    }


def update_asset_technical(
    *,
    asset: str,
    instrument: dict[str, Any],
    history_file: Path,
) -> dict[str, Any]:
    """Build one read-only live technical snapshot for a display asset."""

    instrument_id = int(instrument["instrumentId"])
    live = fetch_live_rate(instrument_id)
    incoming, source_note = fetch_completed_candles(instrument_id)

    history = load_json(history_file, {})
    if not isinstance(history, dict) or history.get("instrument_id") != instrument_id:
        history = {"asset": asset, "instrument_id": instrument_id, "candles": []}
    existing = history.get("candles", [])
    if not isinstance(existing, list):
        existing = []
    merged: dict[str, dict[str, Any]] = {}
    for candle in [*existing, *incoming]:
        if isinstance(candle, dict) and candle.get("timestamp"):
            merged[str(candle["timestamp"])] = candle
    candles = [merged[key] for key in sorted(merged)][-MAX_HISTORY_SAMPLES:]
    history.update({"candles": candles, "updated_at": utc_now_iso()})
    atomic_write_json(history_file, history)

    prices = [float(candle["close"]) for candle in candles]
    result = analyze_prices(prices)
    bid = float(live["bid"])
    ask = float(live["ask"])
    mid = float(live["mid"])
    spread = ((ask - bid) / mid) * 100.0
    latest = candles[-1].get("timestamp") if candles else None
    latest_time = parse_datetime(latest)
    candle_age = (utc_now() - latest_time - timedelta(minutes=1)).total_seconds() if latest_time else None
    return {
        "status": "ok",
        "updated_at": utc_now_iso(),
        "instrument": instrument,
        "bid": bid,
        "ask": ask,
        "mid": mid,
        "spread_percent": round(spread, 4),
        "rate_timestamp": live.get("date"),
        "latest_completed_candle": latest,
        "latest_candle_age_seconds": None if candle_age is None else round(candle_age, 1),
        "data_source": "eToro one-minute candles",
        "source_note": source_note,
        **result,
    }


def update_technical() -> dict[str, Any]:
    return update_asset_technical(
        asset=ASSET,
        instrument=resolve_eth_instrument(),
        history_file=HISTORY_FILE,
    )


def update_btc_technical() -> dict[str, Any]:
    return update_asset_technical(
        asset="BTC",
        instrument={
            "instrumentId": BTC_INSTRUMENT_ID,
            "symbol": "BTC",
            "displayName": "Bitcoin",
            "type": "Crypto",
        },
        history_file=BTC_HISTORY_FILE,
    )


def _parse_rss_date(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = parsedate_to_datetime(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _mostly_english(title: str) -> bool:
    letters = [character for character in title if character.isalpha()]
    if not letters:
        return False
    latin = sum("a" <= character.lower() <= "z" for character in letters)
    return latin / len(letters) >= 0.7


def fetch_eth_headlines() -> list[dict[str, str | None]]:
    now = utc_now()
    seen: set[str] = set()
    articles: list[dict[str, str | None]] = []
    for query in NEWS_QUERIES:
        response = requests.get(
            BING_NEWS_URL,
            params={"q": query, "format": "rss", "setlang": "en-US", "cc": "US"},
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=API_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        root = ET.fromstring(response.content)
        for item in root.findall(".//item"):
            title = (item.findtext("title") or "").strip()
            published = item.findtext("pubDate")
            published_at = _parse_rss_date(published)
            key = " ".join(title.lower().split())
            if not title or not _mostly_english(title) or key in seen or published_at is None:
                continue
            age = now - published_at
            if not timedelta(minutes=-5) <= age <= timedelta(hours=NEWS_MAX_AGE_HOURS):
                continue
            seen.add(key)
            articles.append({"title": title, "link": item.findtext("link"), "published": published})
    articles.sort(key=lambda row: _parse_rss_date(row.get("published")) or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    return articles[:10]


def fetch_btc_headlines() -> list[dict[str, str | None]]:
    now = utc_now()
    seen: set[str] = set()
    articles: list[dict[str, str | None]] = []
    for query in BTC_NEWS_QUERIES:
        response = requests.get(
            BING_NEWS_URL,
            params={"q": query, "format": "rss", "setlang": "en-US", "cc": "US"},
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=API_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        root = ET.fromstring(response.content)
        for item in root.findall(".//item"):
            title = (item.findtext("title") or "").strip()
            published = item.findtext("pubDate")
            published_at = _parse_rss_date(published)
            key = " ".join(title.lower().split())
            if not title or not _mostly_english(title) or key in seen or published_at is None:
                continue
            age = now - published_at
            if not timedelta(minutes=-5) <= age <= timedelta(hours=NEWS_MAX_AGE_HOURS):
                continue
            seen.add(key)
            articles.append({"title": title, "link": item.findtext("link"), "published": published})
    articles.sort(key=lambda row: _parse_rss_date(row.get("published")) or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    return articles[:10]


def _headline_digest(headlines: list[str]) -> str:
    return hashlib.sha256("\n".join(headlines).encode("utf-8")).hexdigest()


def _parse_ai_json(text: str | None) -> dict[str, Any] | None:
    if not text:
        return None
    cleaned = text.strip().replace("```json", "").replace("```", "").strip()
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError:
        start, end = cleaned.find("{"), cleaned.rfind("}")
        if start < 0 or end <= start:
            return None
        try:
            parsed = json.loads(cleaned[start : end + 1])
        except json.JSONDecodeError:
            return None
    return parsed if isinstance(parsed, dict) else None


def _normalize_news_result(data: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(data, dict):
        return {"bias": "NEUTRAL", "score": 0.0, "confidence": 0.0, "reason": "AI response could not be parsed", "status": "error"}
    bias = str(data.get("bias") or "NEUTRAL").upper()
    if bias not in {"BULLISH", "BEARISH", "NEUTRAL"}:
        bias = "NEUTRAL"
    try:
        score = clamp(float(data.get("score", 0.0)), -1.0, 1.0)
        confidence = clamp(float(data.get("confidence", 0.0)), 0.0, 100.0)
    except (TypeError, ValueError):
        score, confidence = 0.0, 0.0
    return {
        "bias": bias,
        "score": round(score, 4),
        "confidence": round(confidence, 1),
        "reason": str(data.get("reason") or ""),
        "status": "ok",
    }


def update_news(previous: dict[str, Any] | None = None) -> dict[str, Any]:
    articles = fetch_eth_headlines()
    headlines = [str(row["title"]) for row in articles if row.get("title")]
    digest = _headline_digest(headlines)
    previous = previous if isinstance(previous, dict) else {}
    if previous.get("headline_hash") == digest and previous.get("status") == "ok":
        return {**previous, "updated_at": utc_now_iso(), "cache_hit": True}
    if not headlines:
        return {
            "status": "no_data", "updated_at": utc_now_iso(), "bias": "NEUTRAL",
            "score": 0.0, "confidence": 0.0, "reason": "No recent ETH headlines available",
            "headline_count": 0, "headline_hash": digest, "articles": [], "model": OPENAI_NEWS_MODEL,
        }
    if OpenAI is None or not os.getenv("OPENAI_API_KEY"):
        return {
            "status": "error", "updated_at": utc_now_iso(), "bias": "NEUTRAL",
            "score": 0.0, "confidence": 0.0, "reason": "OpenAI client or API key is unavailable",
            "headline_count": len(headlines), "headline_hash": digest, "articles": articles, "model": OPENAI_NEWS_MODEL,
        }

    prompt = f"""
Analyze the likely short-term directional effect of the supplied headlines on
Ethereum (ETH). Consider crypto-market risk appetite, Bitcoin spillover,
Ethereum network or protocol developments, regulation, spot-ETF flows,
liquidations, and institutional demand. Use only the supplied headlines.
Conflicting headlines must reduce confidence. This is an informational
dashboard indicator and must not be phrased as an instruction to trade.

Return only valid JSON:
{{"bias":"BULLISH|BEARISH|NEUTRAL","score":0.0,"confidence":0,"reason":"short explanation"}}

Rules: score is -1 to +1; confidence is 0 to 100.

HEADLINES:
{chr(10).join(f'- {headline}' for headline in headlines)}
""".strip()
    try:
        client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"), timeout=float(OPENAI_TIMEOUT_SECONDS))
        response = client.responses.create(model=OPENAI_NEWS_MODEL, input=prompt)
        result = _normalize_news_result(_parse_ai_json(response.output_text))
    except Exception as exc:
        result = {
            "bias": "NEUTRAL", "score": 0.0, "confidence": 0.0,
            "reason": f"OpenAI request failed: {safe_error(exc)}", "status": "error",
        }
    return {
        **result,
        "updated_at": utc_now_iso(),
        "headline_count": len(headlines),
        "headline_hash": digest,
        "cache_hit": False,
        "articles": articles,
        "model": OPENAI_NEWS_MODEL,
    }


def update_btc_news(previous: dict[str, Any] | None = None) -> dict[str, Any]:
    articles = fetch_btc_headlines()
    headlines = [str(row["title"]) for row in articles if row.get("title")]
    digest = _headline_digest(headlines)
    previous = previous if isinstance(previous, dict) else {}
    if previous.get("headline_hash") == digest and previous.get("status") == "ok":
        return {**previous, "updated_at": utc_now_iso(), "cache_hit": True}
    if not headlines:
        return {
            "status": "no_data", "updated_at": utc_now_iso(), "bias": "NEUTRAL",
            "score": 0.0, "confidence": 0.0, "reason": "No recent BTC headlines available",
            "headline_count": 0, "headline_hash": digest, "articles": [], "model": OPENAI_NEWS_MODEL,
        }
    if OpenAI is None or not os.getenv("OPENAI_API_KEY"):
        return {
            "status": "error", "updated_at": utc_now_iso(), "bias": "NEUTRAL",
            "score": 0.0, "confidence": 0.0, "reason": "OpenAI client or API key is unavailable",
            "headline_count": len(headlines), "headline_hash": digest, "articles": articles, "model": OPENAI_NEWS_MODEL,
        }

    prompt = f"""
Analyze the likely short-term directional effect of the supplied headlines on
Bitcoin (BTC). Consider crypto-market risk appetite, spot-ETF flows,
liquidations, regulation, miner or network developments, macro liquidity,
and institutional demand. Use only the supplied headlines. Conflicting
headlines must reduce confidence. This is an informational dashboard
indicator and must not be phrased as an instruction to trade.

Return only valid JSON:
{{"bias":"BULLISH|BEARISH|NEUTRAL","score":0.0,"confidence":0,"reason":"short explanation"}}

Rules: score is -1 to +1; confidence is 0 to 100.

HEADLINES:
{chr(10).join(f'- {headline}' for headline in headlines)}
""".strip()
    try:
        client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"), timeout=float(OPENAI_TIMEOUT_SECONDS))
        response = client.responses.create(model=OPENAI_NEWS_MODEL, input=prompt)
        result = _normalize_news_result(_parse_ai_json(response.output_text))
    except Exception as exc:
        result = {
            "bias": "NEUTRAL", "score": 0.0, "confidence": 0.0,
            "reason": f"OpenAI request failed: {safe_error(exc)}", "status": "error",
        }
    return {
        **result,
        "updated_at": utc_now_iso(),
        "headline_count": len(headlines),
        "headline_hash": digest,
        "cache_hit": False,
        "articles": articles,
        "model": OPENAI_NEWS_MODEL,
    }


def _fred_latest(series_id: str, api_key: str) -> dict[str, Any] | None:
    response = requests.get(
        FRED_URL,
        params={"series_id": series_id, "api_key": api_key, "file_type": "json", "sort_order": "desc", "limit": 10},
        timeout=API_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    valid: list[dict[str, Any]] = []
    for observation in response.json().get("observations", []):
        value = observation.get("value")
        if value and value != ".":
            valid.append({"date": observation.get("date"), "value": float(value)})
        if len(valid) == 2:
            break
    if not valid:
        return None
    previous = valid[1] if len(valid) > 1 else None
    return {
        "latest": valid[0],
        "previous": previous,
        "change": valid[0]["value"] - previous["value"] if previous else None,
    }


def score_macro(series: dict[str, Any]) -> dict[str, Any]:
    """Estimate ETH macro pressure from USD/rate changes for display only."""

    definitions = (
        ("USD_BROAD_INDEX", "USD index", -1.0, 0.20, 0.50),
        ("US_10Y_YIELD", "US 10Y yield", -1.0, 0.05, 0.35),
        ("FED_FUNDS_RATE", "Fed funds", -1.0, 0.05, 0.15),
    )
    total = 0.0
    weight_total = 0.0
    reasons: list[str] = []
    for key, label, direction, scale, weight in definitions:
        row = series.get(key)
        change = row.get("change") if isinstance(row, dict) else None
        if change is None:
            continue
        numeric = float(change)
        total += direction * clamp(numeric / scale, -1.0, 1.0) * weight
        weight_total += weight
        movement = "rose" if numeric > 0 else "fell" if numeric < 0 else "was flat"
        reasons.append(f"{label} {movement}")
    score = clamp(total / weight_total, -1.0, 1.0) if weight_total else 0.0
    bias = "BULLISH" if score >= 0.15 else "BEARISH" if score <= -0.15 else "NEUTRAL"
    return {
        "bias": bias,
        "score": round(score, 4),
        "reason": "; ".join(reasons) or "Macro observations are unavailable",
    }


def update_macro() -> dict[str, Any]:
    api_key = os.getenv("FRED_API_KEY")
    if not api_key:
        return {
            "status": "error", "updated_at": utc_now_iso(), "bias": "NEUTRAL",
            "score": 0.0, "reason": "FRED_API_KEY is unavailable",
            "macro": {name: None for name in FRED_SERIES},
        }
    series: dict[str, Any] = {}
    errors: dict[str, str] = {}
    for name, series_id in FRED_SERIES.items():
        try:
            series[name] = _fred_latest(series_id, api_key)
        except (requests.RequestException, ValueError) as exc:
            series[name] = None
            errors[name] = safe_error(exc)
    score = score_macro(series)
    return {
        "status": "ok" if any(value is not None for value in series.values()) else "error",
        "updated_at": utc_now_iso(),
        "macro": series,
        "errors": errors,
        **score,
    }


def _error_section(exc: Exception) -> dict[str, Any]:
    return {
        "status": "error",
        "updated_at": utc_now_iso(),
        "reason": safe_error(exc),
    }


def build_alignment(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Combine the three display signals without creating a trade decision."""

    components: dict[str, float] = {}
    for name in ALIGNMENT_WEIGHTS:
        section = snapshot.get(name)
        if not isinstance(section, dict) or section.get("status") != "ok":
            return {
                "status": "waiting",
                "updated_at": utc_now_iso(),
                "direction": "NEUTRAL",
                "score": 0.0,
                "confidence": 0.0,
                "weights": dict(ALIGNMENT_WEIGHTS),
                "components": components,
                "reason": "Waiting for live Technical, Macro, and News inputs",
            }
        try:
            components[name] = clamp(float(section.get("score", 0.0)), -1.0, 1.0)
        except (TypeError, ValueError):
            components[name] = 0.0

    score = sum(components[name] * ALIGNMENT_WEIGHTS[name] for name in ALIGNMENT_WEIGHTS)
    score = clamp(score, -1.0, 1.0)
    direction = "BULLISH" if score >= 0.15 else "BEARISH" if score <= -0.15 else "NEUTRAL"
    return {
        "status": "ok",
        "updated_at": utc_now_iso(),
        "direction": direction,
        "score": round(score, 4),
        "confidence": round(abs(score) * 100.0, 1),
        "weights": dict(ALIGNMENT_WEIGHTS),
        "components": components,
        "reason": "Read-only weighted outlook: Technical 65% · Macro 20% · News 15%",
    }


def build_btc_alignment(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Combine BTC technical, shared crypto macro, and BTC AI News display signals."""

    source_keys = {
        "technical": "btcTechnical",
        "macro": "macro",
        "news": "btcNews",
    }
    components: dict[str, float] = {}
    for name, source_key in source_keys.items():
        section = snapshot.get(source_key)
        if not isinstance(section, dict) or section.get("status") != "ok":
            return {
                "status": "waiting",
                "updated_at": utc_now_iso(),
                "direction": "WAIT",
                "score": 0.0,
                "confidence": 0.0,
                "weights": dict(ALIGNMENT_WEIGHTS),
                "components": components,
                "reason": "Waiting for live BTC Technical, Macro, and AI News inputs",
            }
        try:
            components[name] = clamp(float(section.get("score", 0.0)), -1.0, 1.0)
        except (TypeError, ValueError):
            components[name] = 0.0

    score = sum(components[name] * ALIGNMENT_WEIGHTS[name] for name in ALIGNMENT_WEIGHTS)
    score = clamp(score, -1.0, 1.0)
    if score >= 0.60:
        direction = "STRONG BUY"
    elif score >= 0.15:
        direction = "BUY"
    elif score <= -0.60:
        direction = "STRONG SELL"
    elif score <= -0.15:
        direction = "SELL"
    else:
        direction = "WAIT"
    return {
        "status": "ok",
        "updated_at": utc_now_iso(),
        "direction": direction,
        "score": round(score, 4),
        "confidence": round(abs(score) * 100.0, 1),
        "weights": dict(ALIGNMENT_WEIGHTS),
        "components": components,
        "reason": "BTC weighted overview: Technical 65% · Macro 20% · AI News 15%",
    }


def _direction_sign(score: Any, threshold: float = 0.20) -> int:
    try:
        numeric = float(score)
    except (TypeError, ValueError):
        return 0
    if numeric >= threshold:
        return 1
    if numeric <= -threshold:
        return -1
    return 0


def _btc_wait_plan(
    reason: str,
    *,
    score: float = 0.0,
    direction: str = "WAIT",
) -> dict[str, Any]:
    up_pressure = round(clamp((score + 1.0) * 50.0, 0.0, 100.0), 1)
    return {
        "status": "waiting",
        "updated_at": utc_now_iso(),
        "entry_status": "WAIT",
        "direction": direction,
        "score": round(score, 4),
        "up_pressure": up_pressure,
        "down_pressure": round(100.0 - up_pressure, 1),
        "timeframe": "NONE",
        "expected_hold": "—",
        "entry_low": None,
        "entry_high": None,
        "stop_loss": None,
        "take_profit_1": None,
        "take_profit_2": None,
        "risk_reward_1": None,
        "risk_reward_2": None,
        "exit_condition": "No entry while the required signals are incomplete or conflicting.",
        "reason": reason,
        "trade_access": "NONE",
    }


def build_btc_trade_plan(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Create an informational BTC entry/exit plan; never submit an order."""

    alignment = snapshot.get("btcAlignment")
    technical = snapshot.get("btcTechnical")
    long_term = snapshot.get("longTerm")
    if not isinstance(alignment, dict) or alignment.get("status") != "ok":
        return _btc_wait_plan("Waiting for the weighted BTC overview")
    try:
        score = clamp(float(alignment.get("score", 0.0)), -1.0, 1.0)
    except (TypeError, ValueError):
        score = 0.0
    direction_sign = _direction_sign(score, 0.15)
    direction = "BUY" if direction_sign > 0 else "SELL" if direction_sign < 0 else "WAIT"
    if direction_sign == 0:
        return _btc_wait_plan(
            "Weighted pressure is neutral; wait for a clear direction",
            score=score,
        )
    if not isinstance(technical, dict) or technical.get("status") != "ok":
        return _btc_wait_plan(
            "Waiting for a fresh BTC price and one-minute trigger",
            score=score,
            direction=direction,
        )
    try:
        price = float(technical["mid"])
    except (KeyError, TypeError, ValueError):
        return _btc_wait_plan(
            "Fresh BTC midpoint is unavailable",
            score=score,
            direction=direction,
        )

    assets = long_term.get("assets", {}) if isinstance(long_term, dict) else {}
    btc = assets.get("BTC", {}) if isinstance(assets, dict) else {}
    timeframes = btc.get("timeframes", {}) if isinstance(btc, dict) else {}
    required = {key: timeframes.get(key) for key in ("15m", "1h", "4h", "1d")}
    if any(not isinstance(section, dict) or section.get("status") != "ok" for section in required.values()):
        return _btc_wait_plan(
            "Waiting for completed BTC candles on 15m, 1h, 4h, and 1D",
            score=score,
            direction=direction,
        )

    signs = {key: _direction_sign(section.get("score")) for key, section in required.items()}
    if signs["1h"] and signs["4h"] and signs["1h"] != signs["4h"]:
        return _btc_wait_plan(
            "1H and 4H trends conflict; no entry until they agree",
            score=score,
            direction=direction,
        )
    if signs["4h"] == -direction_sign:
        return _btc_wait_plan(
            "The 4H trend opposes the weighted direction",
            score=score,
            direction=direction,
        )

    if signs["1d"] == direction_sign and signs["4h"] == direction_sign and signs["1h"] in (0, direction_sign):
        timeframe = "4H SWING"
        timeframe_key = "4h"
        expected_hold = "2–7 days"
    elif signs["4h"] == direction_sign and signs["1h"] == direction_sign:
        timeframe = "1H SWING"
        timeframe_key = "1h"
        expected_hold = "6–36 hours"
    elif signs["1h"] == direction_sign and signs["15m"] == direction_sign:
        timeframe = "15M INTRADAY"
        timeframe_key = "15m"
        expected_hold = "1–6 hours"
    else:
        return _btc_wait_plan(
            "Higher timeframes do not yet support a safe entry horizon",
            score=score,
            direction=direction,
        )

    selected = required[timeframe_key]
    try:
        atr = float(selected["atr14"])
        swing_low = float(selected["swing_low_10"])
        swing_high = float(selected["swing_high_10"])
    except (KeyError, TypeError, ValueError):
        return _btc_wait_plan(
            f"Waiting for {timeframe_key.upper()} ATR and swing levels",
            score=score,
            direction=direction,
        )
    if price <= 0 or atr <= 0:
        return _btc_wait_plan(
            "BTC price or ATR is invalid",
            score=score,
            direction=direction,
        )

    live_sign = _direction_sign(technical.get("score"))
    fifteen_sign = signs["15m"]
    if fifteen_sign == -direction_sign:
        entry_status = "WAIT FOR 15M CONFIRMATION"
    elif live_sign == -direction_sign:
        entry_status = "WAIT — 1M OPPOSES"
    elif fifteen_sign == direction_sign and live_sign == direction_sign:
        entry_status = "ENTRY READY"
    else:
        entry_status = "WAIT FOR 1M CONFIRMATION"

    if direction_sign > 0:
        entry_low = price - (0.25 * atr)
        entry_high = price + (0.05 * atr)
        structural_stop = swing_low - (0.10 * atr)
        stop_loss = max(min(structural_stop, price - (1.50 * atr)), price - (2.50 * atr))
        risk = price - stop_loss
        take_profit_1 = price + (1.50 * risk)
        take_profit_2 = price + (2.50 * risk)
        exit_condition = (
            f"Re-evaluate on a {timeframe_key.upper()} close below the stop/invalidation level "
            "or when the weighted overview changes to SELL."
        )
    else:
        entry_low = price - (0.05 * atr)
        entry_high = price + (0.25 * atr)
        structural_stop = swing_high + (0.10 * atr)
        stop_loss = min(max(structural_stop, price + (1.50 * atr)), price + (2.50 * atr))
        risk = stop_loss - price
        take_profit_1 = price - (1.50 * risk)
        take_profit_2 = price - (2.50 * risk)
        exit_condition = (
            f"Re-evaluate on a {timeframe_key.upper()} close above the stop/invalidation level "
            "or when the weighted overview changes to BUY."
        )

    up_pressure = round(clamp((score + 1.0) * 50.0, 0.0, 100.0), 1)
    return {
        "status": "ok",
        "updated_at": utc_now_iso(),
        "entry_status": entry_status,
        "direction": direction,
        "score": round(score, 4),
        "up_pressure": up_pressure,
        "down_pressure": round(100.0 - up_pressure, 1),
        "timeframe": timeframe,
        "timeframe_key": timeframe_key,
        "expected_hold": expected_hold,
        "reference_price": round(price, 2),
        "atr14": round(atr, 2),
        "entry_low": round(entry_low, 2),
        "entry_high": round(entry_high, 2),
        "stop_loss": round(stop_loss, 2),
        "take_profit_1": round(take_profit_1, 2),
        "take_profit_2": round(take_profit_2, 2),
        "risk_reward_1": 1.5,
        "risk_reward_2": 2.5,
        "exit_condition": exit_condition,
        "reason": (
            f"{timeframe} selected from aligned completed candles; levels use {timeframe_key.upper()} "
            "ATR(14) plus the latest 10-candle swing."
        ),
        "trade_access": "NONE",
    }


def run_forever(stop_event: threading.Event) -> None:
    """Refresh independent display data until the dashboard asks us to stop."""

    snapshot = load_json(OUTPUT_FILE, {})
    if not isinstance(snapshot, dict):
        snapshot = {}
    snapshot.update(
        {
            "asset": ASSET,
            "mode": "READ_ONLY",
            "execution_enabled": False,
            "trade_access": "NONE",
            "intervals": {
                "technicalSeconds": TECHNICAL_INTERVAL_SECONDS,
                "btcTechnicalSeconds": TECHNICAL_INTERVAL_SECONDS,
                "newsSeconds": NEWS_INTERVAL_SECONDS,
                "btcNewsSeconds": NEWS_INTERVAL_SECONDS,
                "macroSeconds": MACRO_INTERVAL_SECONDS,
                "longTermSeconds": LONG_TERM_INTERVAL_SECONDS,
            },
        }
    )
    next_due = {
        "technical": 0.0,
        "btcTechnical": 0.0,
        "news": 0.0,
        "btcNews": 0.0,
        "macro": 0.0,
        "longTerm": 0.0,
    }
    intervals = {
        "technical": TECHNICAL_INTERVAL_SECONDS,
        "btcTechnical": TECHNICAL_INTERVAL_SECONDS,
        "news": NEWS_INTERVAL_SECONDS,
        "btcNews": NEWS_INTERVAL_SECONDS,
        "macro": MACRO_INTERVAL_SECONDS,
        "longTerm": LONG_TERM_INTERVAL_SECONDS,
    }
    print("ETH READ-ONLY OBSERVER: STARTED")
    print("TRADE ACCESS: NONE")

    while not stop_event.is_set():
        now_monotonic = time.monotonic()
        for name in ("technical", "btcTechnical", "macro", "news", "btcNews", "longTerm"):
            if now_monotonic < next_due[name]:
                continue
            try:
                if name == "technical":
                    snapshot[name] = update_technical()
                elif name == "btcTechnical":
                    snapshot[name] = update_btc_technical()
                elif name == "macro":
                    snapshot[name] = update_macro()
                elif name == "news":
                    snapshot[name] = update_news(snapshot.get("news"))
                elif name == "btcNews":
                    snapshot[name] = update_btc_news(snapshot.get("btcNews"))
                else:
                    snapshot[name] = update_long_term()
                display_name = {
                    "btcTechnical": "BTC TECHNICAL",
                    "btcNews": "BTC AI NEWS",
                }.get(name, f"ETH {name.upper()}")
                print(f"{display_name}: {snapshot[name].get('status', 'ok')}")
            except Exception as exc:
                snapshot[name] = _error_section(exc)
                display_name = {
                    "btcTechnical": "BTC TECHNICAL",
                    "btcNews": "BTC AI NEWS",
                }.get(name, f"ETH {name.upper()}")
                print(f"{display_name} ERROR: {safe_error(exc)}")
            next_due[name] = time.monotonic() + intervals[name]
            snapshot["alignment"] = build_alignment(snapshot)
            snapshot["btcAlignment"] = build_btc_alignment(snapshot)
            snapshot["btcTradePlan"] = build_btc_trade_plan(snapshot)
            snapshot["updated_at"] = utc_now_iso()
            atomic_write_json(OUTPUT_FILE, snapshot)

        wait_seconds = max(0.25, min(next_due.values()) - time.monotonic())
        stop_event.wait(min(wait_seconds, 5.0))

    print("ETH READ-ONLY OBSERVER: STOPPED")


def main() -> int:
    stop_event = threading.Event()
    try:
        run_forever(stop_event)
    except KeyboardInterrupt:
        stop_event.set()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
