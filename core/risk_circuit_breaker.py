"""Persistent manual-reset circuit breaker for abnormal realized losses."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from config import CATASTROPHIC_LOSS_MULTIPLIER
from json_store import atomic_write_json, load_json
from trading_math import max_loss_usd_from_amount
from trading_environment import ENVIRONMENT

STATE_FILE = ENVIRONMENT.risk_state_file
HISTORY_FILE = ENVIRONMENT.history_file


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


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


def load_circuit_state(state_file: str | Path = STATE_FILE) -> dict[str, Any]:
    state = load_json(state_file, {})
    return state if isinstance(state, dict) else {"tripped": True, "reason": "invalid state"}


def trip_risk_circuit(
    reason: str,
    *,
    details: dict[str, Any] | None = None,
    state_file: str | Path = STATE_FILE,
) -> dict[str, Any]:
    state = load_circuit_state(state_file)
    state.update(
        {
            "tripped": True,
            "reason": str(reason),
            "trippedAtUTC": utc_now_iso(),
            "manualResetRequired": True,
        }
    )
    if details:
        state["details"] = details
    atomic_write_json(state_file, state)
    return state


def evaluate_history_and_trip(
    history: list[dict[str, Any]] | None = None,
    *,
    history_file: str | Path = HISTORY_FILE,
    state_file: str | Path = STATE_FILE,
) -> dict[str, Any]:
    state = load_circuit_state(state_file)
    if state.get("tripped"):
        return state
    if history is None:
        loaded = load_json(history_file, [])
        if not isinstance(loaded, list):
            return trip_risk_circuit(
                "Agent trade history is invalid",
                state_file=state_file,
            )
        history = [item for item in loaded if isinstance(item, dict)]

    acknowledged_through = parse_datetime(state.get("acknowledgedThroughUTC"))
    candidates: list[tuple[datetime, dict[str, Any], float, float]] = []
    for record in history:
        closed_at = parse_datetime(record.get("closeTimestamp"))
        if closed_at is None:
            continue
        if acknowledged_through is not None and closed_at <= acknowledged_through:
            continue
        try:
            pnl = float(record.get("finalPnL"))
            margin = float(record.get("margin"))
        except (TypeError, ValueError):
            continue
        allowed_loss = abs(max_loss_usd_from_amount(margin))
        if pnl <= -(allowed_loss * CATASTROPHIC_LOSS_MULTIPLIER):
            candidates.append((closed_at, record, pnl, allowed_loss))

    if not candidates:
        return state

    closed_at, record, pnl, allowed_loss = max(candidates, key=lambda item: item[0])
    return trip_risk_circuit(
        "CATASTROPHIC REALIZED LOSS",
        details={
            "positionId": record.get("positionId"),
            "finalPnL": pnl,
            "configuredMaxLoss": -allowed_loss,
            "tripThreshold": -(allowed_loss * CATASTROPHIC_LOSS_MULTIPLIER),
            "closeTimestamp": closed_at.isoformat(),
        },
        state_file=state_file,
    )


def risk_entry_allowed(
    *,
    history_file: str | Path = HISTORY_FILE,
    state_file: str | Path = STATE_FILE,
) -> tuple[bool, str]:
    state = evaluate_history_and_trip(
        history_file=history_file,
        state_file=state_file,
    )
    if state.get("tripped"):
        details = state.get("details") if isinstance(state.get("details"), dict) else {}
        position_id = details.get("positionId")
        suffix = f" position {position_id}" if position_id is not None else ""
        return False, f"RISK CIRCUIT TRIPPED:{suffix}; manual reset required"
    return True, "Risk circuit clear"
