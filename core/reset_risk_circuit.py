"""Explicitly acknowledge losses in the selected mode and reset its circuit."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone

from config import EXECUTION_ENABLED, TRADING_MODE
from json_store import atomic_write_json, load_json
from risk_circuit_breaker import HISTORY_FILE, STATE_FILE, parse_datetime


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--confirm-reset", action="store_true")
    parser.add_argument("--confirm-demo-reset", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if EXECUTION_ENABLED:
        print(f"REFUSED: reset is allowed only while {TRADING_MODE} execution is OFF")
        return 1
    if not (args.confirm_reset or args.confirm_demo_reset):
        print("REFUSED: add --confirm-reset after reviewing the loss")
        return 1

    now = datetime.now(timezone.utc)
    history = load_json(HISTORY_FILE, [])
    latest = now
    if isinstance(history, list):
        for record in history:
            if not isinstance(record, dict):
                continue
            closed_at = parse_datetime(record.get("closeTimestamp"))
            if closed_at is not None and closed_at > latest:
                latest = closed_at
    state = {
        "tripped": False,
        "manualResetRequired": False,
        "acknowledgedThroughUTC": latest.isoformat(),
        "resetAtUTC": now.isoformat(),
        "reason": "Manually reset while execution was disabled",
    }
    atomic_write_json(STATE_FILE, state)
    print(f"{TRADING_MODE} RISK CIRCUIT RESET THROUGH:", latest.isoformat())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
