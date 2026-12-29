#!/usr/bin/env python3
"""Read-only bridge from the local FARHANG agent to the mobile dashboard.

This process only reads local dashboard snapshots and one-minute candle history.
It cannot place, edit, or close a trade.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import statistics
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

SITE_URL = os.environ.get("FARHANG_SITE_URL", "").rstrip("/")
SYNC_TOKEN = os.environ.get("FARHANG_SYNC_TOKEN", "")
SITES_AUTHORIZATION = os.environ.get("FARHANG_SITES_AUTHORIZATION", "")
LOCAL_SNAPSHOT_URL = os.environ.get("FARHANG_LOCAL_SNAPSHOT_URL", "http://127.0.0.1:8765/api/snapshot")
ASSETS = ("GOLD", "BTC", "ETH")
WEIGHTS = {"technical": 65, "macro": 20, "aiNews": 15}
SYNC_INTERVAL_SECONDS = 10.0
SYNC_VERSION = "1.2"


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def number(value: Any, default: float = 0.0) -> float:
    try:
        result = float(value)
        return result if math.isfinite(result) else default
    except (TypeError, ValueError):
        return default


def read_json(path: Path, default: Any) -> Any:
    try:
        with path.open("r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return default


def fetch_dashboard() -> dict[str, Any]:
    request = urllib.request.Request(LOCAL_SNAPSHOT_URL, headers={"Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=8) as response:
        value = json.load(response)
    if not isinstance(value, dict):
        raise RuntimeError("Local dashboard returned invalid JSON")
    return value


def parse_date(value: Any) -> datetime | None:
    if not value:
        return None
    text = str(value).strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        try:
            parsed = parsedate_to_datetime(text)
        except (TypeError, ValueError, OverflowError):
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def signal_from_score(score: float) -> str:
    if score >= 0.60:
        return "STRONG BUY"
    if score >= 0.15:
        return "BUY"
    if score <= -0.60:
        return "STRONG SELL"
    if score <= -0.15:
        return "SELL"
    return "WAIT"


def normalize_signal(value: Any, score: float = 0.0) -> str:
    text = str(value or "").strip().upper()
    mapping = {
        "BULLISH": "BUY",
        "BEARISH": "SELL",
        "NEUTRAL": "WAIT",
        "HOLD": "WAIT",
        "NONE": "WAIT",
    }
    text = mapping.get(text, text)
    if text in {"STRONG BUY", "BUY", "WAIT", "SELL", "STRONG SELL"}:
        return text
    return signal_from_score(score)


def confidence(score: float, supplied: Any = None) -> float:
    if supplied is not None:
        return round(clamp(number(supplied), 0.0, 100.0), 1)
    return round(clamp(50.0 + abs(score) * 50.0, 0.0, 100.0), 1)


def signal_point(
    signal: Any,
    score: Any,
    supplied_confidence: Any = None,
    reason: Any = "",
    sparkline: list[float] | None = None,
    *,
    updated_at: Any = None,
    candle_closed_at: Any = None,
    source: str | None = None,
) -> dict[str, Any]:
    numeric = clamp(number(score), -1.0, 1.0)
    result = {
        "signal": normalize_signal(signal, numeric),
        "confidence": confidence(numeric, supplied_confidence),
        "score": round(numeric, 4),
        "reason": str(reason or ""),
        "sparkline": [round(number(item), 6) for item in (sparkline or [])[-16:]],
    }
    if updated_at:
        result["updatedAt"] = str(updated_at)
    if candle_closed_at:
        result["candleClosedAt"] = str(candle_closed_at)
    if source:
        result["source"] = source
    return result


def load_candles(agent_dir: Path, asset: str) -> list[dict[str, Any]]:
    names = {
        "GOLD": "technical_candle_history.json",
        "ETH": "eth_technical_history.json",
        "BTC": "btc_technical_history.json",
    }
    raw = read_json(agent_dir / names[asset], {})
    rows = raw.get("candles", []) if isinstance(raw, dict) else []
    valid: list[dict[str, Any]] = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict) or parse_date(row.get("timestamp")) is None:
            continue
        try:
            close = float(row["close"])
            high = float(row.get("high", close))
            low = float(row.get("low", close))
            opened = float(row.get("open", close))
        except (KeyError, TypeError, ValueError):
            continue
        if min(opened, high, low, close) <= 0:
            continue
        valid.append({
            "timestamp": str(row["timestamp"]),
            "open": opened,
            "high": high,
            "low": low,
            "close": close,
        })
    valid.sort(key=lambda row: parse_date(row["timestamp"]) or datetime.min.replace(tzinfo=timezone.utc))
    return valid[-3000:]


def aggregate_candles(candles: list[dict[str, Any]], minutes: int) -> list[dict[str, Any]]:
    buckets: dict[int, list[dict[str, Any]]] = {}
    for candle in candles:
        stamp = parse_date(candle.get("timestamp"))
        if stamp is None:
            continue
        bucket = int(stamp.timestamp()) // (minutes * 60) * (minutes * 60)
        buckets.setdefault(bucket, []).append(candle)
    now_epoch = int(datetime.now(timezone.utc).timestamp())
    completed: list[dict[str, Any]] = []
    for bucket, rows in sorted(buckets.items()):
        if bucket + minutes * 60 > now_epoch or len(rows) < minutes:
            continue
        rows.sort(key=lambda row: parse_date(row["timestamp"]) or datetime.min.replace(tzinfo=timezone.utc))
        completed.append({
            "timestamp": datetime.fromtimestamp(bucket, timezone.utc).isoformat(),
            "open": rows[0]["open"],
            "high": max(row["high"] for row in rows),
            "low": min(row["low"] for row in rows),
            "close": rows[-1]["close"],
        })
    return completed


def completed_candle_at(candles: list[dict[str, Any]], minutes: int) -> str | None:
    if not candles:
        return None
    started = parse_date(candles[-1].get("timestamp"))
    if started is None:
        return None
    return (started + timedelta(minutes=minutes)).isoformat()


def rsi(prices: list[float], period: int = 14) -> float | None:
    if len(prices) < period + 1:
        return None
    changes = [b - a for a, b in zip(prices[-period - 1:-1], prices[-period:])]
    gains = sum(max(change, 0.0) for change in changes) / period
    losses = sum(max(-change, 0.0) for change in changes) / period
    if losses == 0:
        return 100.0
    if gains == 0:
        return 0.0
    strength = gains / losses
    return 100.0 - 100.0 / (1.0 + strength)


def analyze_candles(candles: list[dict[str, Any]]) -> dict[str, Any]:
    closes = [number(row.get("close")) for row in candles if number(row.get("close")) > 0]
    if len(closes) < 20:
        return signal_point("WAIT", 0.0, 0.0, "Collecting completed candles", closes)
    fast = statistics.fmean(closes[-5:])
    slow = statistics.fmean(closes[-20:])
    momentum = (closes[-1] - closes[-4]) / closes[-4] if closes[-4] else 0.0
    current_rsi = rsi(closes)
    score = 0.0
    reasons: list[str] = []
    if fast > slow:
        score += 0.45
        reasons.append("short average above long average")
    elif fast < slow:
        score -= 0.45
        reasons.append("short average below long average")
    if momentum > 0:
        score += 0.25
        reasons.append("positive momentum")
    elif momentum < 0:
        score -= 0.25
        reasons.append("negative momentum")
    if current_rsi is not None:
        if 52 <= current_rsi < 72:
            score += 0.30
            reasons.append("supportive RSI")
        elif 28 < current_rsi <= 48:
            score -= 0.30
            reasons.append("weak RSI")
        elif current_rsi >= 75:
            score -= 0.15
            reasons.append("overbought risk")
        elif current_rsi <= 25:
            score += 0.15
            reasons.append("oversold rebound risk")
    score = clamp(score, -1.0, 1.0)
    return signal_point(signal_from_score(score), score, None, ", ".join(reasons), closes)


def derived_timeframe(candles: list[dict[str, Any]], minutes: int) -> dict[str, Any]:
    aggregated = aggregate_candles(candles, minutes)
    point = analyze_candles(aggregated)
    closed_at = completed_candle_at(aggregated, minutes)
    if closed_at:
        point["updatedAt"] = closed_at
        point["candleClosedAt"] = closed_at
    point["source"] = f"completed_{minutes}m_candles_from_1m"
    return point


def long_term_point(
    section: Any,
    candles: list[dict[str, Any]],
    minutes: int,
) -> dict[str, Any]:
    item = section if isinstance(section, dict) else {}
    score = clamp(number(item.get("score")), -1.0, 1.0)
    status = str(item.get("status", "")).lower()
    aggregated = aggregate_candles(candles, minutes)
    closes = [number(row.get("close")) for row in aggregated if number(row.get("close")) > 0]
    closed_at = completed_candle_at(aggregated, minutes)
    source = str(item.get("interval") or f"broker_{minutes}m_completed_candles")
    if status not in {"ok", "partial"}:
        return signal_point(
            "WAIT",
            0.0,
            0.0,
            item.get("reason", "Waiting for completed candles"),
            closes,
            updated_at=item.get("updated_at"),
            candle_closed_at=closed_at,
            source=source,
        )
    supplied = item.get("strength")
    return signal_point(
        item.get("bias"),
        score,
        supplied,
        item.get("reason"),
        closes,
        updated_at=item.get("updated_at"),
        candle_closed_at=closed_at,
        source=source,
    )


def gold_market_closed(now: datetime) -> bool:
    weekday = now.weekday()
    if weekday == 5:
        return True
    if weekday == 6 and now.hour < 22:
        return True
    if weekday == 4 and now.hour >= 22:
        return True
    return False


def market_freshness(asset: str, updated_at: Any) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    updated = parse_date(updated_at)
    age_seconds = None if updated is None else max(0.0, (now - updated).total_seconds())
    if asset == "GOLD" and gold_market_closed(now):
        status = "CLOSED"
    elif age_seconds is None or age_seconds > 150:
        status = "STALE"
    else:
        status = "LIVE"
    return {
        "marketStatus": status,
        "isFresh": status == "LIVE",
        "dataAgeSeconds": None if age_seconds is None else round(age_seconds, 1),
        "lastSourceUpdate": None if updated is None else updated.isoformat(),
    }


def article_rows(agent_dir: Path, observer: dict[str, Any]) -> list[dict[str, Any]]:
    news_file = read_json(agent_dir / "news_snapshot.json", {})
    local_news = news_file.get("news", {}) if isinstance(news_file, dict) else {}
    rows: list[dict[str, Any]] = []
    for asset in ASSETS:
        candidates = local_news.get(asset, []) if isinstance(local_news, dict) else []
        if not candidates and asset == "ETH":
            candidates = observer.get("news", {}).get("articles", [])
        if not candidates and asset == "BTC":
            candidates = observer.get("btcNews", {}).get("articles", [])
        score_source = (
            observer.get("news", {}) if asset == "ETH"
            else observer.get("btcNews", {}) if asset == "BTC"
            else {}
        )
        score = number(score_source.get("score")) if isinstance(score_source, dict) else 0.0
        sentiment = "POSITIVE" if score > 0.15 else "NEGATIVE" if score < -0.15 else "NEUTRAL"
        for row in candidates[:8] if isinstance(candidates, list) else []:
            if not isinstance(row, dict) or not row.get("title"):
                continue
            rows.append({
                "title": str(row["title"]),
                "link": row.get("link"),
                "published": str(row.get("published") or datetime.now(timezone.utc).isoformat()),
                "source": str(row.get("source") or "Market feed"),
                "asset": asset,
                "sentiment": sentiment,
            })
    rows.sort(key=lambda row: parse_date(row["published"]) or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    return rows[:24]


def event_rows(agent_dir: Path) -> list[dict[str, Any]]:
    raw = read_json(agent_dir / "high_impact_events.json", {})
    candidates = raw.get("events", []) if isinstance(raw, dict) else []
    rows: list[dict[str, Any]] = []
    for item in candidates if isinstance(candidates, list) else []:
        if not isinstance(item, dict) or parse_date(item.get("timestampUTC")) is None:
            continue
        impact = str(item.get("impact") or "HIGH").upper()
        rows.append({
            "name": str(item.get("name") or "Market event"),
            "timestampUTC": parse_date(item["timestampUTC"]).isoformat(),
            "impact": impact if impact in {"HIGH", "MEDIUM", "LOW"} else "HIGH",
            "affectedAssets": list(item.get("affectedAssets") or ASSETS),
        })
    return rows


def generic_plan(
    overview: dict[str, Any],
    price: float,
    timeframes: dict[str, dict[str, Any]],
    long_sections: dict[str, Any],
) -> dict[str, Any]:
    direction = overview["signal"]
    sign = 1 if "BUY" in direction else -1 if "SELL" in direction else 0
    one_hour = timeframes["1h"]
    four_hour = timeframes["4h"]
    one_hour_sign = 1 if "BUY" in one_hour["signal"] else -1 if "SELL" in one_hour["signal"] else 0
    four_hour_sign = 1 if "BUY" in four_hour["signal"] else -1 if "SELL" in four_hour["signal"] else 0
    if sign == 0 or one_hour_sign not in {0, sign} or four_hour_sign == -sign:
        return {
            "status": "WAIT",
            "direction": "WAIT",
            "confidence": overview["confidence"],
            "timeframe": "NO ENTRY",
            "expectedHold": "—",
            "entryLow": None,
            "entryHigh": None,
            "stop": None,
            "tp1": None,
            "tp2": None,
            "exitRule": "Wait until the weighted result and higher timeframes agree.",
            "reason": "Timeframe alignment is incomplete or conflicting.",
        }
    section = long_sections.get("1h", {}) if isinstance(long_sections, dict) else {}
    atr = max(number(section.get("atr14")), price * 0.003)
    if sign > 0:
        entry_low, entry_high = price - 0.25 * atr, price + 0.05 * atr
        stop = price - 1.75 * atr
        risk = price - stop
        tp1, tp2 = price + 1.5 * risk, price + 2.5 * risk
        exit_rule = "Re-evaluate on a completed 1H close below invalidation or if the overview changes to SELL."
    else:
        entry_low, entry_high = price - 0.05 * atr, price + 0.25 * atr
        stop = price + 1.75 * atr
        risk = stop - price
        tp1, tp2 = price - 1.5 * risk, price - 2.5 * risk
        exit_rule = "Re-evaluate on a completed 1H close above invalidation or if the overview changes to BUY."
    return {
        "status": "INFORMATION ONLY",
        "direction": "BUY" if sign > 0 else "SELL",
        "confidence": overview["confidence"],
        "timeframe": "1H SWING",
        "expectedHold": "6–36 hours",
        "entryLow": round(entry_low, 2),
        "entryHigh": round(entry_high, 2),
        "stop": round(stop, 2),
        "tp1": round(tp1, 2),
        "tp2": round(tp2, 2),
        "exitRule": exit_rule,
        "reason": "Weighted overview and completed 1H/4H candles are aligned.",
    }


def normalize_btc_plan(raw: Any, overview: dict[str, Any]) -> dict[str, Any]:
    item = raw if isinstance(raw, dict) else {}
    return {
        "status": str(item.get("entry_status") or item.get("status") or "WAIT"),
        "direction": normalize_signal(item.get("direction"), number(item.get("score"))),
        "confidence": overview["confidence"],
        "timeframe": str(item.get("timeframe") or "NO ENTRY"),
        "expectedHold": str(item.get("expected_hold") or "—"),
        "entryLow": item.get("entry_low"),
        "entryHigh": item.get("entry_high"),
        "stop": item.get("stop_loss"),
        "tp1": item.get("take_profit_1"),
        "tp2": item.get("take_profit_2"),
        "exitRule": str(item.get("exit_condition") or "Re-evaluate when the weighted overview changes."),
        "reason": str(item.get("reason") or "Waiting for aligned completed candles."),
    }


def build_asset(agent_dir: Path, dashboard: dict[str, Any], asset: str) -> dict[str, Any]:
    observer = dashboard.get("ethObserver", {})
    observer = observer if isinstance(observer, dict) else {}
    histories = load_candles(agent_dir, asset)
    closes = [number(row.get("close")) for row in histories][-16:]
    long_root = observer.get("longTerm", {})
    assets_root = long_root.get("assets", {}) if isinstance(long_root, dict) else {}
    long_asset = assets_root.get(asset, {}) if isinstance(assets_root, dict) else {}
    long_sections = long_asset.get("timeframes", {}) if isinstance(long_asset, dict) else {}

    if asset == "GOLD":
        technical = dashboard.get("technical", {})
        decision = dashboard.get("decision", {})
        news = dashboard.get("news", {})
        technical = technical if isinstance(technical, dict) else {}
        decision = decision if isinstance(decision, dict) else {}
        news = news if isinstance(news, dict) else {}
        price = (number(technical.get("bid")) + number(technical.get("ask"))) / 2.0
        tech_score = number(decision.get("technical_score"), clamp(number(technical.get("score")) / 4.0, -1.0, 1.0))
        macro_score = number(decision.get("macro_score"))
        news_score = number(decision.get("news_score"))
        overall_score = number(decision.get("final_score"))
        updated_at = str(technical.get("updated_at") or dashboard.get("generatedAtUTC") or "")
        candle_closed_at = completed_candle_at(histories, 1)
        overview = signal_point(
            decision.get("decision"),
            overall_score,
            decision.get("signal_strength"),
            decision.get("block_reason") or "Weighted GOLD overview",
            closes,
            updated_at=decision.get("updated_at") or updated_at,
            candle_closed_at=candle_closed_at,
            source="weighted_technical_macro_news",
        )
        technical_point = signal_point(
            technical.get("signal"),
            tech_score,
            None,
            technical.get("reason"),
            closes,
            updated_at=updated_at,
            candle_closed_at=candle_closed_at,
            source="completed_1m_candles",
        )
        news_point = signal_point(news.get("bias"), news_score, news.get("confidence"), news.get("reason"))
        macro_point = signal_point(None, macro_score, None, "USD, yields, rates and inflation inputs")
        spread = number(technical.get("spread_percent"))
    else:
        technical_key = "btcTechnical" if asset == "BTC" else "technical"
        news_key = "btcNews" if asset == "BTC" else "news"
        alignment_key = "btcAlignment" if asset == "BTC" else "alignment"
        technical = observer.get(technical_key, {})
        news = observer.get(news_key, {})
        macro = observer.get("macro", {})
        alignment = observer.get(alignment_key, {})
        technical = technical if isinstance(technical, dict) else {}
        news = news if isinstance(news, dict) else {}
        macro = macro if isinstance(macro, dict) else {}
        alignment = alignment if isinstance(alignment, dict) else {}
        price = number(technical.get("mid"))
        updated_at = str(technical.get("updated_at") or dashboard.get("generatedAtUTC") or "")
        candle_closed_at = completed_candle_at(histories, 1)
        overview = signal_point(
            alignment.get("direction"),
            alignment.get("score"),
            alignment.get("confidence"),
            alignment.get("reason"),
            closes,
            updated_at=alignment.get("updated_at") or updated_at,
            candle_closed_at=candle_closed_at,
            source="weighted_technical_macro_news",
        )
        technical_point = signal_point(
            technical.get("signal"),
            technical.get("score"),
            None,
            technical.get("reason"),
            closes,
            updated_at=updated_at,
            candle_closed_at=candle_closed_at,
            source="completed_1m_candles",
        )
        news_point = signal_point(news.get("bias"), news.get("score"), news.get("confidence"), news.get("reason"))
        macro_point = signal_point(macro.get("bias"), macro.get("score"), None, macro.get("reason"))
        spread = number(technical.get("spread_percent"))

    timeframes = {
        "1m": technical_point,
        "2m": derived_timeframe(histories, 2),
        "3m": derived_timeframe(histories, 3),
        "5m": derived_timeframe(histories, 5),
        "15m": long_term_point(
            long_sections.get("15m") if isinstance(long_sections, dict) else {},
            histories,
            15,
        ),
        "1h": long_term_point(
            long_sections.get("1h") if isinstance(long_sections, dict) else {},
            histories,
            60,
        ),
        "4h": long_term_point(
            long_sections.get("4h") if isinstance(long_sections, dict) else {},
            histories,
            240,
        ),
    }
    previous = histories[-2]["close"] if len(histories) > 1 else price
    change = ((price - previous) / previous) * 100.0 if price and previous else 0.0
    if asset == "BTC":
        plan = normalize_btc_plan(observer.get("btcTradePlan"), overview)
    else:
        plan = generic_plan(overview, price, timeframes, long_sections if isinstance(long_sections, dict) else {})
    return {
        "symbol": asset,
        "name": {"GOLD": "Gold", "BTC": "Bitcoin", "ETH": "Ethereum"}[asset],
        "price": round(price, 6),
        "change1m": round(change, 4),
        "spread": round(spread, 4),
        "updatedAt": updated_at,
        **market_freshness(asset, updated_at),
        "overview": overview,
        "breakdown": {
            "technical": {**technical_point, "weight": WEIGHTS["technical"]},
            "aiNews": {**news_point, "weight": WEIGHTS["aiNews"]},
            "macro": {**macro_point, "weight": WEIGHTS["macro"]},
        },
        "timeframes": timeframes,
        "plan": plan,
        "whyChanged": (
            f"Technical {technical_point['signal']}; AI News {news_point['signal']}; "
            f"Macro {macro_point['signal']}. Completed candles only."
        ),
    }


def build_payload(agent_dir: Path, *, dashboard: dict[str, Any] | None = None) -> dict[str, Any]:
    if dashboard is None:
        dashboard = fetch_dashboard()
    observer = dashboard.get("ethObserver", {})
    observer = observer if isinstance(observer, dict) else {}
    now = datetime.now(timezone.utc)
    return {
        "generatedAtUTC": now.isoformat(),
        "generatedAtDubai": now.astimezone(ZoneInfo("Asia/Dubai")).isoformat(),
        "assets": {asset: build_asset(agent_dir, dashboard, asset) for asset in ASSETS},
        "articles": article_rows(agent_dir, observer),
        "events": event_rows(agent_dir),
    }


def validate_send_configuration() -> None:
    """Fail closed: no external request without explicit configured credentials."""
    if not SITE_URL.startswith("https://") or not SYNC_TOKEN or not SITES_AUTHORIZATION:
        raise RuntimeError(
            "External sync is disabled. Configure FARHANG_SITE_URL (HTTPS), "
            "FARHANG_SYNC_TOKEN and FARHANG_SITES_AUTHORIZATION first."
        )


def send_payload(payload: dict[str, Any]) -> None:
    validate_send_configuration()
    body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        SITE_URL + "/api/ingest",
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "X-Sync-Token": SYNC_TOKEN,
            "OAI-Sites-Authorization": "Bearer " + SITES_AUTHORIZATION,
            "User-Agent": f"FARHANG-Trade-Sync/{SYNC_VERSION}",
        },
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        if response.status != 200:
            raise RuntimeError(f"Mobile app returned HTTP {response.status}")


def resolve_agent_dir(value: str | None) -> Path:
    candidates = [
        Path(value).expanduser() if value else None,
        Path.cwd(),
        Path.home() / "Documents" / "etoro-trading-agent-clean",
    ]
    for candidate in candidates:
        if candidate and (candidate / "dashboard_data.py").exists():
            return candidate.resolve()
    raise RuntimeError(
        "Agent folder not found. Run with --agent-dir /path/to/etoro-trading-agent-clean"
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="FARHANG Trade read-only dashboard sync")
    parser.add_argument("--agent-dir", help="Path to the local agent directory")
    parser.add_argument("--once", action="store_true", help="Perform one update and exit")
    parser.add_argument("--send", action="store_true", help="Explicitly enable external dashboard sync")
    args = parser.parse_args()
    try:
        if args.send:
            validate_send_configuration()
        agent_dir = resolve_agent_dir(args.agent_dir)
    except RuntimeError as exc:
        print("SETUP ERROR:", exc)
        return 2
    once = args.once or not args.send
    print(f"FARHANG Trade sync {SYNC_VERSION}: READ-ONLY")
    while True:
        started = time.monotonic()
        try:
            payload = build_payload(agent_dir)
            if args.send:
                send_payload(payload)
                print(datetime.now().strftime("%H:%M:%S"), "GOLD / BTC / ETH updated")
            else:
                print("PREVIEW ONLY — no external upload")
                print(json.dumps(payload, ensure_ascii=False, indent=2))
        except (OSError, RuntimeError, urllib.error.URLError, ValueError) as exc:
            print(datetime.now().strftime("%H:%M:%S"), "SYNC ERROR:", type(exc).__name__, str(exc))
            if once:
                return 1
        if once:
            return 0
        try:
            time.sleep(max(1.0, SYNC_INTERVAL_SECONDS - (time.monotonic() - started)))
        except KeyboardInterrupt:
            print("FARHANG Trade sync stopped.")
            return 0


if __name__ == "__main__":
    raise SystemExit(main())
