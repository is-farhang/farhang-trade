"""Read-only, secret-free data model for the local operator dashboard."""

from __future__ import annotations

import math
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import config
from event_risk_guard import event_risk_status, parse_datetime
from json_store import JsonReadError, load_json
from operator_settings import load_operator_settings
from runtime_control import load_runtime_control
from real_trading_guard import authorization_status, realized_loss_today
from trading_environment import get_trading_environment

PROJECT_DIR = Path(__file__).resolve().parent
DUBAI_TZ = ZoneInfo("Asia/Dubai")


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _safe_float(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _read_json(
    filename: str,
    default: Any,
    errors: list[str],
) -> Any:
    path = PROJECT_DIR / filename
    try:
        return load_json(path, default)
    except JsonReadError as exc:
        errors.append(str(exc))
        return default


def _file_status(filename: str, now: datetime) -> dict[str, Any]:
    path = PROJECT_DIR / filename
    try:
        stat = path.stat()
    except OSError:
        return {"exists": False, "ageSeconds": None}
    age = max(0.0, now.timestamp() - stat.st_mtime)
    return {"exists": True, "ageSeconds": round(age, 1)}


def _runner_status() -> dict[str, Any]:
    lock_path = PROJECT_DIR / ".agent_runner.lock"
    try:
        pid = int(lock_path.read_text(encoding="utf-8").strip())
    except (OSError, TypeError, ValueError):
        return {"running": False, "pid": None, "command": None}

    try:
        os.kill(pid, 0)
    except (OSError, ProcessLookupError, PermissionError):
        return {"running": False, "pid": pid, "command": None}

    command: str | None = None
    try:
        result = subprocess.run(
            ["ps", "-p", str(pid), "-o", "command="],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        command = result.stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        pass
    running = bool(command and "agent_runner.py" in command)
    return {"running": running, "pid": pid, "command": command}


def _history_metrics(
    history: Any,
    *,
    since: datetime | None,
) -> dict[str, Any]:
    rows = [row for row in history if isinstance(row, dict)] if isinstance(history, list) else []
    normalized: list[dict[str, Any]] = []
    for row in rows:
        pnl = _safe_float(row.get("finalPnL"))
        closed_at = parse_datetime(row.get("closeTimestamp"))
        if pnl is None or closed_at is None:
            continue
        normalized.append({**row, "_pnl": pnl, "_closed_at": closed_at})

    normalized.sort(key=lambda row: row["_closed_at"])
    selected = [row for row in normalized if since is None or row["_closed_at"] > since]
    now_local_date = utc_now().astimezone(DUBAI_TZ).date()
    today = [
        row
        for row in selected
        if row["_closed_at"].astimezone(DUBAI_TZ).date() == now_local_date
    ]
    wins = [row["_pnl"] for row in selected if row["_pnl"] > 0]
    losses = [row["_pnl"] for row in selected if row["_pnl"] < 0]
    gross_profit = sum(wins)
    gross_loss = abs(sum(losses))
    total = len(selected)
    cumulative = 0.0
    curve: list[dict[str, Any]] = []
    for row in selected[-120:]:
        cumulative += row["_pnl"]
        curve.append(
            {
                "timestamp": row["_closed_at"].isoformat(),
                "value": round(cumulative, 2),
            }
        )

    recent: list[dict[str, Any]] = []
    for row in reversed(selected[-20:]):
        recent.append(
            {
                "positionId": row.get("positionId"),
                "asset": row.get("asset"),
                "direction": row.get("direction"),
                "margin": _safe_float(row.get("margin")),
                "finalPnL": row["_pnl"],
                "entryPrice": _safe_float(row.get("entryPrice")),
                "exitPrice": _safe_float(row.get("exitPrice")),
                "closeReason": row.get("closeReason"),
                "closeTimestamp": row["_closed_at"].isoformat(),
            }
        )

    return {
        "count": total,
        "totalPnL": round(sum(row["_pnl"] for row in selected), 2),
        "todayPnL": round(sum(row["_pnl"] for row in today), 2),
        "wins": len(wins),
        "losses": len(losses),
        "breakeven": total - len(wins) - len(losses),
        "winRate": round(len(wins) / total * 100.0, 1) if total else 0.0,
        "averageWin": round(gross_profit / len(wins), 2) if wins else 0.0,
        "averageLoss": round(-gross_loss / len(losses), 2) if losses else 0.0,
        "profitFactor": round(gross_profit / gross_loss, 2) if gross_loss else None,
        "bestTrade": round(max((row["_pnl"] for row in selected), default=0.0), 2),
        "worstTrade": round(min((row["_pnl"] for row in selected), default=0.0), 2),
        "equityCurve": curve,
        "recent": recent,
    }


def _open_positions(registry: Any, trailing: Any) -> list[dict[str, Any]]:
    registered = registry.get("positions", {}) if isinstance(registry, dict) else {}
    trailing_rows = trailing if isinstance(trailing, dict) else {}
    if not isinstance(registered, dict):
        registered = {}
    result: list[dict[str, Any]] = []
    for key, row in registered.items():
        if not isinstance(row, dict) or str(row.get("status", "")).upper() != "OPEN":
            continue
        position_id = str(row.get("positionId", key))
        live = trailing_rows.get(position_id, {})
        if not isinstance(live, dict):
            live = {}
        merged = {**row, **live}
        result.append(
            {
                "positionId": merged.get("positionId", position_id),
                "asset": str(merged.get("asset") or "GOLD").upper(),
                "direction": str(merged.get("direction") or "").upper(),
                "margin": _safe_float(merged.get("margin")),
                "entryPrice": _safe_float(merged.get("entryPrice")),
                "currentProfit": _safe_float(merged.get("currentProfit")),
                "peakProfit": _safe_float(merged.get("peakProfit")),
                "profitFloor": _safe_float(merged.get("profitFloor")),
                "maxLossUsd": _safe_float(merged.get("maxLossUsd")),
                "currentBrokerStop": _safe_float(merged.get("currentBrokerStop")),
                "state": merged.get("state") or merged.get("status"),
                "openedAtUTC": merged.get("openedAtUTC"),
                "lastObservedAtUTC": merged.get("lastObservedAtUTC"),
            }
        )
    result.sort(key=lambda row: str(row.get("openedAtUTC") or ""), reverse=True)
    return result


def _next_event(schedule: Any, now: datetime) -> dict[str, Any] | None:
    events = schedule.get("events", []) if isinstance(schedule, dict) else []
    upcoming: list[tuple[datetime, dict[str, Any]]] = []
    for event in events if isinstance(events, list) else []:
        if not isinstance(event, dict):
            continue
        timestamp = parse_datetime(event.get("timestampUTC"))
        if timestamp is not None and timestamp >= now:
            upcoming.append((timestamp, event))
    if not upcoming:
        return None
    timestamp, event = min(upcoming, key=lambda item: item[0])
    return {
        "name": event.get("name"),
        "timestampUTC": timestamp.isoformat(),
        "timestampDubai": timestamp.astimezone(DUBAI_TZ).isoformat(),
        "minutesAway": round((timestamp - now).total_seconds() / 60.0, 1),
    }


def build_dashboard_snapshot() -> dict[str, Any]:
    """Build one JSON-serializable dashboard snapshot without exposing secrets."""

    now = utc_now()
    errors: list[str] = []
    try:
        operator_settings = load_operator_settings(strict=True)
    except (JsonReadError, ValueError) as exc:
        errors.append(f"Operator settings invalid: {exc}")
        operator_settings = load_operator_settings()
    environment = get_trading_environment(operator_settings["TRADING_MODE"])
    registry = _read_json(str(environment.registry_file), {"positions": {}}, errors)
    trailing = _read_json(str(environment.trailing_state_file), {}, errors)
    history = _read_json(str(environment.history_file), [], errors)
    decision = _read_json("decision_snapshot.json", {}, errors)
    technical = _read_json("technical_snapshot.json", {}, errors)
    ai_news = _read_json("ai_news_snapshot.json", {}, errors)
    macro = _read_json("macro_snapshot.json", {}, errors)
    eth_observer = _read_json("eth_observer_snapshot.json", {}, errors)
    order = _read_json(str(environment.order_state_file), {}, errors)
    circuit = _read_json(str(environment.risk_state_file), {}, errors)
    market_safety = _read_json(str(environment.market_safety_file), {}, errors)
    schedule = _read_json("high_impact_events.json", {}, errors)
    real_authorization = authorization_status(now=now)

    acknowledged = parse_datetime(circuit.get("acknowledgedThroughUTC")) if isinstance(circuit, dict) else None
    gold_decision = decision.get("decisions", {}).get("GOLD", {}) if isinstance(decision, dict) else {}
    gold_technical = technical.get("GOLD", {}) if isinstance(technical, dict) else {}
    gold_news = ai_news.get("ai_news", {}).get("GOLD", {}) if isinstance(ai_news, dict) else {}
    positions = _open_positions(registry, trailing)
    event_status = event_risk_status(now=now)

    watched_files = (
        str(environment.registry_file),
        str(environment.trailing_state_file),
        str(environment.history_file),
        "decision_snapshot.json",
        "technical_snapshot.json",
        "ai_news_snapshot.json",
        "macro_snapshot.json",
        "eth_observer_snapshot.json",
        str(environment.risk_state_file),
    )

    return {
        "generatedAtUTC": now.isoformat(),
        "generatedAtDubai": now.astimezone(DUBAI_TZ).isoformat(),
        "runner": _runner_status(),
        "mode": {
            "selected": environment.mode,
            "executionEnabled": bool(operator_settings["EXECUTION_ENABLED"]),
            "realTrading": bool(
                environment.is_real
                and operator_settings["EXECUTION_ENABLED"]
                and real_authorization["armed"]
            ),
            "demoExecution": bool(
                not environment.is_real and operator_settings["EXECUTION_ENABLED"]
            ),
            "realAuthorization": real_authorization,
            "realDailyRealizedLoss": realized_loss_today(history, now=now)
            if environment.is_real
            else 0.0,
            "activeAssets": list(config.ACTIVE_ASSETS),
            "stateNamespace": "real" if environment.is_real else "demo",
        },
        "operatorControl": load_runtime_control(),
        "risk": {
            "circuitTripped": bool(isinstance(circuit, dict) and circuit.get("tripped")),
            "circuitReason": circuit.get("reason") if isinstance(circuit, dict) else None,
            "event": event_status,
            "nextEvent": _next_event(schedule, now),
            "marketSafety": market_safety if isinstance(market_safety, dict) else {},
        },
        "positions": positions,
        "positionSummary": {
            "managedOpen": len(positions),
            "floatingPnL": round(
                sum(row.get("currentProfit") or 0.0 for row in positions), 2
            ),
        },
        "decision": gold_decision if isinstance(gold_decision, dict) else {},
        "decisionMeta": {
            "updatedAt": decision.get("updated_at") if isinstance(decision, dict) else None,
            "entryThreshold": decision.get("entry_threshold") if isinstance(decision, dict) else None,
            "weights": decision.get("weights") if isinstance(decision, dict) else {},
        },
        "technical": gold_technical if isinstance(gold_technical, dict) else {},
        "news": {
            **(gold_news if isinstance(gold_news, dict) else {}),
            "updatedAt": ai_news.get("updated_at") if isinstance(ai_news, dict) else None,
            "model": ai_news.get("model") if isinstance(ai_news, dict) else None,
        },
        "macro": macro if isinstance(macro, dict) else {},
        "ethObserver": eth_observer if isinstance(eth_observer, dict) else {},
        "order": {
            "pending": bool(isinstance(order, dict) and order.get("pending")),
            "status": order.get("status") if isinstance(order, dict) else None,
            "submissionUncertain": bool(
                isinstance(order, dict) and order.get("submissionUncertain")
            ),
            "safetyBlock": bool(isinstance(order, dict) and order.get("safetyBlock")),
        },
        "performance": {
            "allTime": _history_metrics(history, since=None),
            "sinceSafetyReset": _history_metrics(history, since=acknowledged),
            "safetyResetAt": acknowledged.isoformat() if acknowledged else None,
        },
        "settings": {
            "entryThresholdPercent": operator_settings["MIN_SIGNAL_STRENGTH"],
            "technicalWeight": operator_settings["TECHNICAL_WEIGHT"],
            "macroWeight": operator_settings["MACRO_WEIGHT"],
            "newsWeight": operator_settings["NEWS_WEIGHT"],
            "minTradeUsd": operator_settings["MIN_TRADE_USD"],
            "maxTradeUsd": operator_settings["MAX_TRADE_USD"],
            "dynamicStopMinUsd": operator_settings["DYNAMIC_STOP_MIN_USD"],
            "maxPositionLossUsd": operator_settings["MAX_POSITION_LOSS_USD"],
            "firstProfitArmUsd": operator_settings["EARLY_PROFIT_ARM_USD"],
            "firstProfitFloorUsd": operator_settings["EARLY_PROFIT_FLOOR_USD"],
            "secondProfitArmUsd": operator_settings["SECOND_PROFIT_ARM_USD"],
            "secondProfitFloorUsd": operator_settings["SECOND_PROFIT_FLOOR_USD"],
            "takeProfitUsd": operator_settings["TAKE_PROFIT_USD"],
            "eventBlockBeforeMinutes": operator_settings["HIGH_IMPACT_ENTRY_BLOCK_BEFORE_SECONDS"] / 60,
            "eventBlockAfterMinutes": operator_settings["HIGH_IMPACT_ENTRY_BLOCK_AFTER_SECONDS"] / 60,
            "eventForceExitBeforeMinutes": operator_settings["HIGH_IMPACT_FORCE_EXIT_BEFORE_SECONDS"] / 60,
        },
        "operatorSettings": operator_settings,
        "eventSchedule": schedule if isinstance(schedule, dict) else {},
        "freshness": {name: _file_status(name, now) for name in watched_files},
        "errors": errors,
    }


if __name__ == "__main__":
    import json

    print(json.dumps(build_dashboard_snapshot(), indent=2, ensure_ascii=False))
