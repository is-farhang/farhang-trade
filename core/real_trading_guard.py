"""Explicit, expiring authorization and loss caps for Real entries only."""

from __future__ import annotations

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
    active = bool(payload.get("armed") and expires_at and observed_at < expires_at)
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
    if float(amount) > max_trade_usd:
        return False, f"Real margin ${amount:.2f} exceeds ${max_trade_usd:.2f} cap"
    if int(open_positions) >= max_open_positions:
        return False, f"Real position cap reached: {open_positions}/{max_open_positions}"
    loss = realized_loss_today(history, now=now)
    if loss >= daily_loss_limit_usd:
        return False, (
            f"Real daily loss cap reached: ${loss:.2f}/${daily_loss_limit_usd:.2f}"
        )
    return True, (
        f"Real authorization active; daily realized loss "
        f"${loss:.2f}/${daily_loss_limit_usd:.2f}"
    )
