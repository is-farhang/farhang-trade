"""Persistent price-jump circuit breaker for new GOLD demo entries."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from config import (
    MAX_ENTRY_PRICE_JUMP_PERCENT,
    PRICE_JUMP_COOLDOWN_SECONDS,
    PRICE_JUMP_LOOKBACK_SECONDS,
)
from json_store import atomic_write_json, load_json
from trading_environment import ENVIRONMENT

STATE_FILE = ENVIRONMENT.market_safety_file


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


def assess_market_gap(
    rate: dict[str, Any],
    *,
    now: datetime | None = None,
    state_file: str | Path = STATE_FILE,
) -> tuple[bool, str]:
    observed_at = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    try:
        bid = float(rate["bid"])
        ask = float(rate["ask"])
    except (KeyError, TypeError, ValueError):
        return False, "GAP GUARD: invalid BID / ASK"
    if bid <= 0 or ask <= 0 or ask < bid:
        return False, "GAP GUARD: invalid market price"

    current_mid = (bid + ask) / 2.0
    current_rate_time = parse_datetime(rate.get("date")) or observed_at
    state = load_json(state_file, {})
    if not isinstance(state, dict):
        return False, "GAP GUARD: invalid persistent state"

    cooldown_until = parse_datetime(state.get("cooldownUntilUTC"))
    previous_mid = state.get("lastMid")
    previous_time = parse_datetime(state.get("lastRateTimestamp"))
    jump_percent: float | None = None
    if previous_mid is not None and previous_time is not None:
        try:
            previous_value = float(previous_mid)
            elapsed = (current_rate_time - previous_time).total_seconds()
            if previous_value > 0 and 0.0 <= elapsed <= PRICE_JUMP_LOOKBACK_SECONDS:
                jump_percent = abs(current_mid - previous_value) / previous_value * 100.0
        except (TypeError, ValueError):
            return False, "GAP GUARD: corrupt prior price state"

    state.update(
        {
            "lastMid": current_mid,
            "lastRateTimestamp": current_rate_time.isoformat(),
            "lastObservedAtUTC": observed_at.isoformat(),
        }
    )

    if cooldown_until is not None and observed_at < cooldown_until:
        atomic_write_json(state_file, state)
        remaining = (cooldown_until - observed_at).total_seconds()
        return False, f"GAP COOLDOWN ACTIVE: {remaining:.0f}s remaining"

    if jump_percent is not None and jump_percent >= MAX_ENTRY_PRICE_JUMP_PERCENT:
        cooldown_until = observed_at + timedelta(seconds=PRICE_JUMP_COOLDOWN_SECONDS)
        state.update(
            {
                "cooldownUntilUTC": cooldown_until.isoformat(),
                "lastGapPercent": jump_percent,
                "lastGapDetectedAtUTC": observed_at.isoformat(),
            }
        )
        atomic_write_json(state_file, state)
        return False, (
            f"PRICE GAP DETECTED: {jump_percent:.3f}% >= "
            f"{MAX_ENTRY_PRICE_JUMP_PERCENT:.3f}%; cooldown armed"
        )

    state.pop("cooldownUntilUTC", None)
    atomic_write_json(state_file, state)
    if jump_percent is None:
        return True, "GAP GUARD: baseline recorded"
    return True, f"GAP GUARD: price change {jump_percent:.3f}%"
