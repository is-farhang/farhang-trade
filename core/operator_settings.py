"""Validated, local-only operator overrides for the dual-mode GOLD agent."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from json_store import JsonReadError, atomic_write_json, load_json

PROJECT_DIR = Path(__file__).resolve().parent
SETTINGS_FILE = PROJECT_DIR / "operator_settings.json"

SAFE_DEFAULTS: dict[str, Any] = {
    "TRADING_MODE": "DEMO",
    "EXECUTION_ENABLED": False,
    "POSITION_CHECK_INTERVAL_SECONDS": 2,
    "ANALYSIS_INTERVAL_SECONDS": 60,
    "MIN_SIGNAL_STRENGTH": 50.0,
    "TECHNICAL_WEIGHT": 0.65,
    "MACRO_WEIGHT": 0.20,
    "NEWS_WEIGHT": 0.15,
    "MIN_TRADE_USD": 100.0,
    "MAX_TRADE_USD": 200.0,
    "MAX_OPEN_POSITIONS": 15,
    "MAX_POSITIONS_PER_ASSET": 15,
    "MAX_SAME_DIRECTION_POSITIONS": 15,
    "DYNAMIC_STOP_MIN_USD": 0.99,
    "MAX_POSITION_LOSS_USD": 1.20,
    "EARLY_PROFIT_ARM_USD": 0.50,
    "EARLY_PROFIT_FLOOR_USD": 0.25,
    "SECOND_PROFIT_ARM_USD": 0.75,
    "SECOND_PROFIT_FLOOR_USD": 0.50,
    "TAKE_PROFIT_USD": 0.99,
    "OPPOSITE_REVERSAL_EXIT_THRESHOLD": 0.80,
    "MAX_RATE_AGE_SECONDS": 30,
    "MAX_ENTRY_SPREAD_PERCENT": 0.10,
    "MAX_ENTRY_PRICE_JUMP_PERCENT": 0.25,
    "PRICE_JUMP_COOLDOWN_SECONDS": 900,
    "HIGH_IMPACT_ENTRY_BLOCK_BEFORE_SECONDS": 1800,
    "HIGH_IMPACT_ENTRY_BLOCK_AFTER_SECONDS": 1800,
    "HIGH_IMPACT_FORCE_EXIT_BEFORE_SECONDS": 300,
    "CATASTROPHIC_LOSS_MULTIPLIER": 2.0,
    "REAL_MAX_TRADE_USD": 100.0,
    "REAL_MAX_OPEN_POSITIONS": 1,
    "REAL_DAILY_LOSS_LIMIT_USD": 3.0,
    "REAL_AUTHORIZATION_HOURS": 12,
}

BOOLEAN_KEYS = {"EXECUTION_ENABLED"}
ENUM_VALUES = {"TRADING_MODE": {"DEMO", "REAL"}}
INTEGER_RANGES = {
    "POSITION_CHECK_INTERVAL_SECONDS": (2, 60),
    "ANALYSIS_INTERVAL_SECONDS": (30, 300),
    "MAX_OPEN_POSITIONS": (1, 15),
    "MAX_POSITIONS_PER_ASSET": (1, 15),
    "MAX_SAME_DIRECTION_POSITIONS": (1, 15),
    "MAX_RATE_AGE_SECONDS": (5, 120),
    "PRICE_JUMP_COOLDOWN_SECONDS": (60, 3600),
    "HIGH_IMPACT_ENTRY_BLOCK_BEFORE_SECONDS": (60, 14400),
    "HIGH_IMPACT_ENTRY_BLOCK_AFTER_SECONDS": (60, 14400),
    "HIGH_IMPACT_FORCE_EXIT_BEFORE_SECONDS": (0, 3600),
    "REAL_MAX_OPEN_POSITIONS": (1, 3),
    "REAL_AUTHORIZATION_HOURS": (1, 24),
}
FLOAT_RANGES = {
    "MIN_SIGNAL_STRENGTH": (50.0, 90.0),
    "TECHNICAL_WEIGHT": (0.0, 1.0),
    "MACRO_WEIGHT": (0.0, 1.0),
    "NEWS_WEIGHT": (0.0, 1.0),
    "MIN_TRADE_USD": (100.0, 200.0),
    "MAX_TRADE_USD": (100.0, 200.0),
    "DYNAMIC_STOP_MIN_USD": (0.25, 5.0),
    "MAX_POSITION_LOSS_USD": (0.25, 5.0),
    "EARLY_PROFIT_ARM_USD": (0.05, 10.0),
    "EARLY_PROFIT_FLOOR_USD": (0.0, 10.0),
    "SECOND_PROFIT_ARM_USD": (0.05, 10.0),
    "SECOND_PROFIT_FLOOR_USD": (0.0, 10.0),
    "TAKE_PROFIT_USD": (0.10, 20.0),
    "OPPOSITE_REVERSAL_EXIT_THRESHOLD": (0.50, 1.0),
    "MAX_ENTRY_SPREAD_PERCENT": (0.01, 1.0),
    "MAX_ENTRY_PRICE_JUMP_PERCENT": (0.05, 5.0),
    "CATASTROPHIC_LOSS_MULTIPLIER": (1.0, 10.0),
    "REAL_MAX_TRADE_USD": (100.0, 200.0),
    "REAL_DAILY_LOSS_LIMIT_USD": (0.99, 100.0),
}
ALLOWED_KEYS = set(SAFE_DEFAULTS)


class SettingsValidationError(ValueError):
    """Raised before an unsafe or malformed setting can be persisted."""


def _number(value: Any, *, integer: bool) -> int | float:
    if isinstance(value, bool):
        raise SettingsValidationError("Boolean is not a numeric setting")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise SettingsValidationError(f"Expected a number, received {value!r}") from exc
    if integer:
        if not number.is_integer():
            raise SettingsValidationError(f"Expected a whole number, received {value!r}")
        return int(number)
    return round(number, 6)


def validate_settings(
    values: Any,
    *,
    base: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if not isinstance(values, dict):
        raise SettingsValidationError("Settings must be a JSON object")
    unknown = sorted(set(values) - ALLOWED_KEYS)
    if unknown:
        raise SettingsValidationError("Unsupported settings: " + ", ".join(unknown))

    normalized = dict(SAFE_DEFAULTS if base is None else base)
    for key, value in values.items():
        if key in ENUM_VALUES:
            parsed_text = str(value).strip().upper()
            if parsed_text not in ENUM_VALUES[key]:
                allowed = ", ".join(sorted(ENUM_VALUES[key]))
                raise SettingsValidationError(f"{key} must be one of: {allowed}")
            normalized[key] = parsed_text
            continue
        if key in BOOLEAN_KEYS:
            if not isinstance(value, bool):
                raise SettingsValidationError(f"{key} must be true or false")
            normalized[key] = value
            continue
        if key in INTEGER_RANGES:
            parsed = _number(value, integer=True)
            low, high = INTEGER_RANGES[key]
        elif key in FLOAT_RANGES:
            parsed = _number(value, integer=False)
            low, high = FLOAT_RANGES[key]
        else:
            raise SettingsValidationError(f"No validator for {key}")
        if not low <= parsed <= high:
            raise SettingsValidationError(f"{key} must be between {low} and {high}")
        normalized[key] = parsed

    weights = sum(
        float(normalized[key])
        for key in ("TECHNICAL_WEIGHT", "MACRO_WEIGHT", "NEWS_WEIGHT")
    )
    if abs(weights - 1.0) > 1e-6:
        raise SettingsValidationError("Technical, macro, and news weights must total 1.0")
    if normalized["MIN_TRADE_USD"] > normalized["MAX_TRADE_USD"]:
        raise SettingsValidationError("Minimum margin cannot exceed maximum margin")
    if normalized["DYNAMIC_STOP_MIN_USD"] > normalized["MAX_POSITION_LOSS_USD"]:
        raise SettingsValidationError("Minimum loss budget cannot exceed maximum loss budget")
    if normalized["MAX_POSITIONS_PER_ASSET"] > normalized["MAX_OPEN_POSITIONS"]:
        raise SettingsValidationError("Per-asset cap cannot exceed total position cap")
    if normalized["MAX_SAME_DIRECTION_POSITIONS"] > normalized["MAX_POSITIONS_PER_ASSET"]:
        raise SettingsValidationError("Same-direction cap cannot exceed per-asset cap")

    first_arm = float(normalized["EARLY_PROFIT_ARM_USD"])
    first_floor = float(normalized["EARLY_PROFIT_FLOOR_USD"])
    second_arm = float(normalized["SECOND_PROFIT_ARM_USD"])
    second_floor = float(normalized["SECOND_PROFIT_FLOOR_USD"])
    take_profit = float(normalized["TAKE_PROFIT_USD"])
    if not (0 <= first_floor < first_arm < second_arm < take_profit):
        raise SettingsValidationError(
            "Profit levels must satisfy floor 1 < arm 1 < arm 2 < take profit"
        )
    if not first_floor <= second_floor < second_arm:
        raise SettingsValidationError("Second protected floor must be below its arm level")
    if (
        normalized["HIGH_IMPACT_FORCE_EXIT_BEFORE_SECONDS"]
        > normalized["HIGH_IMPACT_ENTRY_BLOCK_BEFORE_SECONDS"]
    ):
        raise SettingsValidationError("Event force-exit lead cannot exceed entry-block lead")
    return normalized


def load_operator_settings(
    settings_file: str | Path = SETTINGS_FILE,
    *,
    strict: bool = False,
) -> dict[str, Any]:
    if os.getenv("AGENT_IGNORE_OPERATOR_SETTINGS") == "1":
        return dict(SAFE_DEFAULTS)
    try:
        payload = load_json(settings_file, {})
        # One-time compatibility with the earlier demo-only dashboard schema.
        if isinstance(payload, dict) and "DEMO_EXECUTION_ENABLED" in payload:
            payload = dict(payload)
            legacy_enabled = payload.pop("DEMO_EXECUTION_ENABLED")
            payload.setdefault("TRADING_MODE", "DEMO")
            payload.setdefault("EXECUTION_ENABLED", bool(legacy_enabled))
        return validate_settings(payload)
    except (JsonReadError, SettingsValidationError):
        if strict:
            raise
        # Runtime components retain the conservative reviewed defaults.
        return dict(SAFE_DEFAULTS)


def save_operator_settings(
    values: Any,
    settings_file: str | Path = SETTINGS_FILE,
) -> dict[str, Any]:
    normalized = validate_settings(values)
    atomic_write_json(settings_file, normalized)
    return normalized
