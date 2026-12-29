"""Explicit, expiring authorization and loss caps for Real entries only."""

from __future__ import annotations

import math

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from json_store import JsonReadError, atomic_write_json, load_json
from operator_settings import load_operator_settings

PROJECT_DIR = Path(__file__).resolve().parent
AUTHORIZATION_FILE = PROJECT_DIR / "real_mode_authorization.json"


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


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


def load_real_authorization(
    authorization_file: str | Path = AUTHORIZATION_FILE,
) -> dict[str, Any]:
    try:
        payload = load_json(authorization_file, {})
    except JsonReadError:
        return {"armed": False, "reason": "authorization file is unreadable"}
    return payload if isinstance(payload, dict) else {"armed": False, "reason": "invalid authorization"}


def authorization_status(
    *,
    now: datetime | None = None,
    authorization_file: str | Path = AUTHORIZATION_FILE,
) -> dict[str, Any]:
    observed_at = now or utc_now()
    payload = load_real_authorization(authorization_file)
    expires_at = parse_datetime(payload.get("expiresAtUTC"))
    active = bool(payload.get("armed") is True and expires_at and observed_at < expires_at)
    reason = "Real authorization active" if active else str(
        payload.get("reason")
        or ("Real authorization expired" if expires_at else "Real authorization not armed")
    )
    return {
        **payload,
        "armed": active,
        "reason": reason,
        "expiresAtUTC": expires_at.isoformat() if expires_at else None,
        "remainingSeconds": max(0, int((expires_at - observed_at).total_seconds()))
        if expires_at
        else 0,
    }


def arm_real_authorization(
    *,
    preflight: dict[str, Any],
    authorization_file: str | Path = AUTHORIZATION_FILE,
) -> dict[str, Any]:
    now = utc_now()
    settings = load_operator_settings()
    authorization_hours = int(settings["REAL_AUTHORIZATION_HOURS"])
    payload = {
        "armed": True,
        "mode": "REAL",
        "authorizedAtUTC": now.isoformat(),
        "expiresAtUTC": (now + timedelta(hours=authorization_hours)).isoformat(),
        "maxTradeUsd": float(settings["REAL_MAX_TRADE_USD"]),
        "maxOpenPositions": int(settings["REAL_MAX_OPEN_POSITIONS"]),
        "dailyLossLimitUsd": float(settings["REAL_DAILY_LOSS_LIMIT_USD"]),
        "preflight": preflight,
        "reason": "Explicitly armed from the loopback dashboard",
    }
    atomic_write_json(authorization_file, payload)
    return authorization_status(authorization_file=authorization_file)


def disarm_real_authorization(
    reason: str,
    authorization_file: str | Path = AUTHORIZATION_FILE,
) -> dict[str, Any]:
    payload = {
        "armed": False,
        "disarmedAtUTC": utc_now().isoformat(),
        "reason": str(reason),
    }
    atomic_write_json(authorization_file, payload)
    return authorization_status(authorization_file=authorization_file)


def realized_loss_today(history: Any, *, now: datetime | None = None) -> float:
    observed_at = now or utc_now()
    total = 0.0
    for row in history if isinstance(history, list) else []:
        if not isinstance(row, dict):
            continue
        closed_at = parse_datetime(row.get("closeTimestamp"))
        if closed_at is None or closed_at.date() != observed_at.date():
            continue
        try:
            pnl = float(row.get("finalPnL"))
        except (TypeError, ValueError):
            continue
        if pnl < 0:
            total += abs(pnl)
    return round(total, 6)


def real_entry_allowed(
    *,
    amount: float,
    open_positions: int,
    history: Any,
    now: datetime | None = None,
    authorization_file: str | Path = AUTHORIZATION_FILE,
) -> tuple[bool, str]:
    settings = load_operator_settings()
    max_trade_usd = float(settings["REAL_MAX_TRADE_USD"])
    max_open_positions = int(settings["REAL_MAX_OPEN_POSITIONS"])
    daily_loss_limit_usd = float(settings["REAL_DAILY_LOSS_LIMIT_USD"])
    status = authorization_status(now=now, authorization_file=authorization_file)
    if not status["armed"]:
        return False, status["reason"]
    try:
        if isinstance(amount, bool):
            raise ValueError("boolean amount")
        amount = float(amount)
        if not math.isfinite(amount) or amount <= 0:
            raise ValueError("nonpositive or nonfinite amount")
    except (TypeError, ValueError, OverflowError):
        return False, "Invalid real order amount"
    try:
        if isinstance(open_positions, bool):
            raise ValueError("boolean count")
        count = float(open_positions)
        if not math.isfinite(count) or count < 0 or not count.is_integer():
            raise ValueError("invalid count")
        open_positions = int(count)
    except (TypeError, ValueError, OverflowError):
        return False, "Invalid open position count"
    if amount > max_trade_usd:
        return False, f"Real margin ${amount:.2f} exceeds ${max_trade_usd:.2f} cap"
    if open_positions >= max_open_positions:
        return False, f"Real position cap reached: {open_positions}/{max_open_positions}"
    # Unknown realized losses must not be interpreted as zero in Real mode.
    if not isinstance(history, list):
        return False, "Invalid real trading history"
    observed_at = now or utc_now()
    for row in history:
        if not isinstance(row, dict):
            return False, "Invalid real trading history row"
        closed_at = parse_datetime(row.get("closeTimestamp"))
        if closed_at is None:
            return False, "Invalid real trading history timestamp"
        if closed_at.date() != observed_at.date():
            continue
        try:
            if isinstance(row.get("finalPnL"), bool):
                raise ValueError("boolean PnL")
            pnl = float(row.get("finalPnL"))
            if not math.isfinite(pnl):
                raise ValueError("nonfinite PnL")
        except (TypeError, ValueError, OverflowError):
            return False, "Invalid real trading history PnL"
    loss = realized_loss_today(history, now=observed_at)
    if loss >= daily_loss_limit_usd:
        return False, (
            f"Real daily loss cap reached: ${loss:.2f}/${daily_loss_limit_usd:.2f}"
        )
    return True, (
        f"Real authorization active; daily realized loss "
        f"${loss:.2f}/${daily_loss_limit_usd:.2f}"
    )
