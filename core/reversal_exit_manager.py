"""Close all opposite agent-owned GOLD positions on a fresh 80% reversal."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agent_position_registry import load_registry
from config import (
    DEMO_AUTO_CLOSE_ENABLED,
    GOLD_INSTRUMENT_ID,
    MAX_DECISION_SNAPSHOT_AGE_SECONDS,
    OPPOSITE_REVERSAL_EXIT_ENABLED,
    OPPOSITE_REVERSAL_EXIT_THRESHOLD,
)
from json_store import exclusive_file_lock, load_json
from position_manager import (
    PNL_URL,
    PORTFOLIO_URL,
    POSITION_ACTION_LOCK,
    close_demo_position,
    direction_from_position,
    find_position_pnl,
    get_json,
    instrument_id_from,
    load_state,
    position_id_from,
    save_state,
    utc_now_iso,
)

DECISION_FILE = Path("decision_snapshot.json")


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


def decision_age_seconds(snapshot: dict[str, Any]) -> float | None:
    timestamp = parse_datetime(snapshot.get("updated_at"))
    if timestamp is None:
        return None
    return (datetime.now(timezone.utc) - timestamp).total_seconds()


def opposite_direction(direction: str) -> str | None:
    direction = str(direction).upper()
    if direction == "BUY":
        return "SELL"
    if direction == "SELL":
        return "BUY"
    return None


def should_close_for_reversal(
    *,
    position_direction: str,
    decision: str,
    final_score: float,
    current_pnl: float | None = None,
    threshold: float = OPPOSITE_REVERSAL_EXIT_THRESHOLD,
) -> tuple[bool, str]:
    """Return True for every opposite position, independent of its P/L."""

    position_direction = str(position_direction).upper()
    decision = str(decision).upper()
    if decision not in {"BUY", "SELL"}:
        return False, "final decision is not directional"
    if decision != opposite_direction(position_direction):
        return False, "final decision is not opposite"
    directional_strength = float(final_score) if decision == "BUY" else -float(final_score)
    if directional_strength < float(threshold):
        return False, "opposite final score is below 80%"
    _ = current_pnl  # deliberately irrelevant: profit and loss both close
    return True, "fresh opposite final score is at least 80%"


def _extract_positions(payload: dict[str, Any]) -> list[dict[str, Any]]:
    portfolio = payload.get("data") or payload.get("clientPortfolio") or payload
    if not isinstance(portfolio, dict):
        return []
    positions = portfolio.get("positions", []) or []
    return [item for item in positions if isinstance(item, dict)]


def _main_locked() -> int:
    print("\n" + "=" * 64)
    print("GOLD 80% OPPOSITE REVERSAL EXIT")
    print("=" * 64)
    if not OPPOSITE_REVERSAL_EXIT_ENABLED:
        print("REVERSAL EXIT DISABLED")
        return 0

    snapshot = load_json(DECISION_FILE, {})
    if not isinstance(snapshot, dict):
        print("HOLD: decision unavailable")
        return 0
    age = decision_age_seconds(snapshot)
    if age is None or age < -30 or age > MAX_DECISION_SNAPSHOT_AGE_SECONDS:
        print("HOLD: decision unavailable or stale")
        return 0
    data = snapshot.get("decisions", {}).get("GOLD", {})
    if not isinstance(data, dict):
        print("HOLD: GOLD decision unavailable")
        return 0
    decision = str(data.get("decision") or "WAIT").upper()
    try:
        final_score = float(data.get("final_score", 0.0))
    except (TypeError, ValueError):
        final_score = 0.0

    strong = (
        decision == "BUY" and final_score >= OPPOSITE_REVERSAL_EXIT_THRESHOLD
    ) or (
        decision == "SELL" and final_score <= -OPPOSITE_REVERSAL_EXIT_THRESHOLD
    )
    print("DECISION:", decision, f"{final_score:+.4f}", "AGE:", f"{age:.0f}s")
    if not strong:
        print("NO REVERSAL EXIT")
        return 0

    portfolio_status, portfolio_payload, portfolio_text = get_json(PORTFOLIO_URL)
    if portfolio_status != 200 or not isinstance(portfolio_payload, dict):
        print("HOLD: portfolio unavailable", portfolio_text)
        return 1
    actual_positions = _extract_positions(portfolio_payload)
    actual_by_id = {
        str(position_id_from(item)): item
        for item in actual_positions
        if position_id_from(item) is not None
    }

    # P/L is optional and used only for reporting. It never blocks reversal.
    pnl_status, pnl_payload, _ = get_json(PNL_URL)
    pnl_available = pnl_status == 200 and isinstance(pnl_payload, (dict, list))

    registry = load_registry()
    registered = registry.get("positions", {}) if isinstance(registry, dict) else {}
    state = load_state()
    close_requests = 0

    for position_key, registry_info in sorted(registered.items()):
        if not (
            isinstance(registry_info, dict)
            and registry_info.get("managedByAgent")
            and str(registry_info.get("status", "")).upper() == "OPEN"
            and str(registry_info.get("asset", "")).upper() == "GOLD"
        ):
            continue
        position = actual_by_id.get(str(position_key))
        if position is None or instrument_id_from(position) != GOLD_INSTRUMENT_ID:
            continue
        position_id = position_id_from(position)
        position_direction = direction_from_position(position, registry_info)
        pnl = find_position_pnl(pnl_payload, position_id) if pnl_available else None
        should_close, reason = should_close_for_reversal(
            position_direction=position_direction,
            decision=decision,
            final_score=final_score,
            current_pnl=pnl,
        )
        if not should_close:
            continue

        current = state.get(str(position_key), {})
        if not isinstance(current, dict):
            current = {}
        state[str(position_key)] = current
        if str(current.get("state", "")).upper() == "CLOSE_REQUESTED":
            print("WAIT: close already requested", position_id)
            continue

        print("REVERSAL CLOSE:", position_id, position_direction, "P/L:", pnl)
        print("REASON:", reason)
        if not DEMO_AUTO_CLOSE_ENABLED:
            print("DRY RUN: close not sent")
            continue
        success, http_status, response_payload = close_demo_position(
            position_id, GOLD_INSTRUMENT_ID
        )
        current.update(
            {
                "lastCloseRequestAtUTC": utc_now_iso(),
                "lastCloseHttpStatus": http_status,
                "lastCloseResponse": response_payload,
                "reversalDecision": decision,
                "reversalFinalScore": final_score,
                "reversalThreshold": OPPOSITE_REVERSAL_EXIT_THRESHOLD,
            }
        )
        if success:
            current.update(
                {
                    "state": "CLOSE_REQUESTED",
                    "closeReason": "OPPOSITE_REVERSAL_EXIT",
                    "closeRequestedPnL": pnl,
                }
            )
            close_requests += 1

    save_state(state)
    print("REVERSAL CLOSE REQUESTS:", close_requests)
    return 0


def main() -> int:
    with exclusive_file_lock(POSITION_ACTION_LOCK):
        return _main_locked()


if __name__ == "__main__":
    raise SystemExit(main())
