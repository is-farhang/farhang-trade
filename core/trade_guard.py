"""Fail-closed pre-trade checks for GOLD orders in the selected mode."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests

from agent_position_registry import get_open_agent_positions, load_registry
from config import (
    ACTIVE_ASSETS,
    API_TIMEOUT_SECONDS,
    DEFAULT_TRADE_USD,
    ENTRY_WINDOW_SECONDS,
    MAX_OPEN_POSITIONS,
    MAX_POSITIONS_PER_ASSET,
    MAX_SAME_DIRECTION_POSITIONS,
    MAX_TRADE_USD,
    MIN_CASH_BUFFER_USD,
    MIN_SIGNAL_STRENGTH,
    MIN_TRADE_USD,
    NORMAL_ENTRIES_PER_WINDOW,
    STRONG_ENTRIES_PER_WINDOW,
    STRONG_SIGNAL_THRESHOLD,
    TRADING_MODE,
)
from json_store import load_json
from event_risk_guard import entry_allowed_for_event
from risk_circuit_breaker import risk_entry_allowed
from runtime_control import operator_entry_allowed
from real_trading_guard import real_entry_allowed
from trading_environment import ENVIRONMENT
from trading_credentials import credentials_for_mode

CREDENTIALS = credentials_for_mode(ENVIRONMENT.mode)
API_KEY = CREDENTIALS.api_key
USER_KEY = CREDENTIALS.user_key
PNL_URL = ENVIRONMENT.pnl_url
ORDER_STATE_FILE = ENVIRONMENT.order_state_file
HISTORY_FILE = ENVIRONMENT.history_file


def get_headers() -> dict[str, str | None]:
    return {
        "x-api-key": API_KEY,
        "x-user-key": USER_KEY,
        "x-request-id": str(uuid.uuid4()),
    }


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


def entry_limit_for_confidence(confidence: float) -> int:
    return (
        STRONG_ENTRIES_PER_WINDOW
        if float(confidence) >= STRONG_SIGNAL_THRESHOLD
        else NORMAL_ENTRIES_PER_WINDOW
    )


def count_recent_entries(
    asset: str,
    window_seconds: int = ENTRY_WINDOW_SECONDS,
    *,
    now: datetime | None = None,
) -> int:
    """Count registered agent fills inside the rolling 60-second window."""

    normalized_asset = str(asset).upper()
    observed_at = now or datetime.now(timezone.utc)
    count = 0
    registry = load_registry()
    positions = registry.get("positions", {}) if isinstance(registry, dict) else {}
    if not isinstance(positions, dict):
        return 0

    for position in positions.values():
        if not isinstance(position, dict) or not position.get("managedByAgent"):
            continue
        if str(position.get("asset", "")).upper() != normalized_asset:
            continue
        timestamp = parse_datetime(
            position.get("openedAtUTC") or position.get("registeredAtUTC")
        )
        if timestamp is None:
            continue
        age = (observed_at - timestamp).total_seconds()
        if 0.0 <= age < float(window_seconds):
            count += 1
    return count


def get_available_cash() -> float | None:
    if not API_KEY or not USER_KEY:
        return None
    try:
        response = requests.get(
            PNL_URL, headers=get_headers(), timeout=API_TIMEOUT_SECONDS
        )
    except requests.RequestException:
        return None
    if response.status_code != 200:
        return None
    try:
        payload = response.json()
    except ValueError:
        return None

    account = payload.get("data") or payload.get("clientPortfolio") or payload
    if not isinstance(account, dict):
        return None
    try:
        credit = float(account.get("credit", 0.0))
    except (TypeError, ValueError):
        return None

    pending_cash = 0.0
    for key in ("ordersForOpen", "orders"):
        for order in account.get(key, []) or []:
            if not isinstance(order, dict):
                continue
            if key == "ordersForOpen":
                mirror_id = order.get("mirrorID", order.get("mirrorId", 0))
                if mirror_id not in (0, "0", None):
                    continue
            try:
                pending_cash += float(order.get("amount", 0.0))
            except (TypeError, ValueError):
                pass
    return credit - pending_cash


def can_open_new_trade(
    asset: str,
    amount: float = DEFAULT_TRADE_USD,
    direction: str | None = None,
    confidence: float = 0.0,
) -> tuple[bool, str]:
    asset = str(asset).upper()
    direction = str(direction or "").upper()
    confidence = max(0.0, min(100.0, float(confidence)))
    amount = float(amount)

    if asset not in ACTIVE_ASSETS:
        return False, f"Asset {asset} is not active."
    if direction not in {"BUY", "SELL"}:
        return False, "Direction must be BUY or SELL."
    if confidence < MIN_SIGNAL_STRENGTH:
        return False, f"Confidence {confidence:.1f}% is below {MIN_SIGNAL_STRENGTH:.1f}%."
    if not MIN_TRADE_USD <= amount <= MAX_TRADE_USD:
        return False, f"Margin ${amount:.2f} is outside ${MIN_TRADE_USD:.0f}-${MAX_TRADE_USD:.0f}."

    operator_allowed, operator_reason = operator_entry_allowed()
    if not operator_allowed:
        return False, operator_reason

    event_allowed, event_reason = entry_allowed_for_event()
    if not event_allowed:
        return False, event_reason

    circuit_allowed, circuit_reason = risk_entry_allowed()
    if not circuit_allowed:
        return False, circuit_reason

    order_state = load_json(ORDER_STATE_FILE, {})
    if isinstance(order_state, dict) and any(
        order_state.get(key)
        for key in ("pending", "submissionUncertain", "safetyBlock")
    ):
        return False, "A previous order is pending, uncertain, or safety-blocked."

    recent_entries = count_recent_entries(asset)
    window_limit = entry_limit_for_confidence(confidence)
    if recent_entries >= window_limit:
        return False, (
            f"{asset} rolling-minute entry limit reached: "
            f"{recent_entries}/{window_limit}."
        )

    positions = get_open_agent_positions()
    total_open = len(positions)
    asset_open = sum(
        str(position.get("asset", "")).upper() == asset for position in positions
    )
    same_direction = sum(
        str(position.get("asset", "")).upper() == asset
        and str(position.get("direction", "")).upper() == direction
        for position in positions
    )
    if total_open >= MAX_OPEN_POSITIONS:
        return False, f"Total position cap reached: {total_open}/{MAX_OPEN_POSITIONS}."
    if asset_open >= MAX_POSITIONS_PER_ASSET:
        return False, f"{asset} position cap reached: {asset_open}/{MAX_POSITIONS_PER_ASSET}."
    if same_direction >= MAX_SAME_DIRECTION_POSITIONS:
        return False, (
            f"{asset} {direction} cap reached: "
            f"{same_direction}/{MAX_SAME_DIRECTION_POSITIONS}."
        )

    if TRADING_MODE == "REAL":
        real_history = load_json(HISTORY_FILE, [])
        if not isinstance(real_history, list):
            return False, "Real history is unreadable; entry blocked"
        real_allowed, real_reason = real_entry_allowed(
            amount=amount,
            open_positions=total_open,
            history=real_history,
        )
        if not real_allowed:
            return False, real_reason

    available_cash = get_available_cash()
    if available_cash is None:
        return False, f"Available {TRADING_MODE.lower()} cash could not be verified."
    required_cash = amount + MIN_CASH_BUFFER_USD
    if available_cash < required_cash:
        return False, (
            f"Insufficient {TRADING_MODE.lower()} cash: ${available_cash:.2f}; "
            f"at least ${required_cash:.2f} required."
        )

    return True, (
        f"Allowed: entries {recent_entries}/{window_limit}; "
        f"positions {total_open}/{MAX_OPEN_POSITIONS}; cash ${available_cash:.2f}."
    )


if __name__ == "__main__":
    for side in ("BUY", "SELL"):
        allowed, reason = can_open_new_trade("GOLD", 60.0, side, 60.0)
        print(side, allowed, reason)
