"""Pure trading calculations used by the Demo/Real GOLD agent.

These functions do not access the network or modify files, so they can be
validated safely before the live demo runner is started.
"""

from __future__ import annotations

import math
from config import (
    DYNAMIC_STOP_MIN_USD,
    EARLY_PROFIT_ARM_USD,
    EARLY_PROFIT_FLOOR_USD,
    EARLY_PROFIT_PROTECTION_ENABLED,
    MAX_POSITION_LOSS_USD,
    MAX_TRADE_USD,
    MIN_TRADE_USD,
    SECOND_PROFIT_ARM_USD,
    SECOND_PROFIT_FLOOR_USD,
)


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, float(value)))


def trade_amount_from_confidence(confidence: float) -> float:
    """Double margin: 50%=$100 through 100%=$200."""
    return round(
        clamp(float(confidence) * 2.0, MIN_TRADE_USD, MAX_TRADE_USD),
        2,
    )

def max_loss_usd_from_amount(amount_usd: float) -> float:
    """Return negative max-loss target based on entry amount.

    $50 -> -$0.99
    $60 -> -$1.03
    $70 -> -$1.07
    $80 -> -$1.12
    $90 -> -$1.16
    $100 -> -$1.20
    """
    amount = clamp(amount_usd, MIN_TRADE_USD, MAX_TRADE_USD)
    span = MAX_TRADE_USD - MIN_TRADE_USD
    fraction = 0.0 if span == 0 else (amount - MIN_TRADE_USD) / span
    loss = DYNAMIC_STOP_MIN_USD + fraction * (
        MAX_POSITION_LOSS_USD - DYNAMIC_STOP_MIN_USD
    )
    return -round(loss, 2)


def calculate_profit_floor(peak_profit: float) -> float | None:
    """Open-ended $0.25 ladder; protect one complete step below peak."""
    peak = float(peak_profit)
    if not EARLY_PROFIT_PROTECTION_ENABLED or peak < float(EARLY_PROFIT_ARM_USD):
        return None

    step = 0.25
    reached = math.floor((peak + 1e-9) / step) * step
    return round(max(step, reached - step), 2)


def calculate_hard_stop(
    direction: str,
    entry_price: float,
    amount: float,
    leverage: int | float,
    max_loss_usd: float,
) -> float:
    """Convert a dollar loss budget into an approximate broker stop rate."""

    normalized_direction = str(direction).strip().upper()
    entry = float(entry_price)
    exposure = float(amount) * float(leverage)

    if entry <= 0 or exposure <= 0:
        raise ValueError("Entry price and exposure must be positive.")

    units = exposure / entry
    distance = abs(float(max_loss_usd)) / units

    if normalized_direction == "BUY":
        stop_rate = entry - distance
    elif normalized_direction == "SELL":
        stop_rate = entry + distance
    else:
        raise ValueError("Direction must be BUY or SELL.")

    return round(stop_rate, 2)


def calculate_locked_profit_stop(
    direction: str,
    open_rate: float,
    units: float,
    profit_floor_usd: float,
) -> float:
    """Convert a dollar profit floor into a broker stop rate."""

    normalized_direction = str(direction).strip().upper()
    entry = float(open_rate)
    absolute_units = abs(float(units))
    floor = float(profit_floor_usd)

    if entry <= 0 or absolute_units <= 0:
        raise ValueError("Open rate and units must be positive.")
    if floor < 0:
        raise ValueError("Profit floor cannot be negative.")

    distance = floor / absolute_units
    if normalized_direction == "BUY":
        stop_rate = entry + distance
    elif normalized_direction == "SELL":
        stop_rate = entry - distance
    else:
        raise ValueError("Direction must be BUY or SELL.")

    return round(stop_rate, 2)


def is_better_stop(
    direction: str,
    new_stop: float | None,
    current_stop: float | None,
    *,
    tolerance: float = 1e-9,
) -> bool:
    """Return True only when the new stop moves in the safer direction."""

    if new_stop is None:
        return False
    if current_stop is None:
        return True

    normalized_direction = str(direction).strip().upper()
    new_value = float(new_stop)
    current_value = float(current_stop)

    if normalized_direction == "BUY":
        return new_value > current_value + tolerance
    if normalized_direction == "SELL":
        return new_value < current_value - tolerance
    return False
