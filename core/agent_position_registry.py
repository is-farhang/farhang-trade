"""Registry boundary between agent-owned and manually opened positions."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from json_store import atomic_write_json, exclusive_file_lock, load_json
from trading_environment import ENVIRONMENT

REGISTRY_FILE = ENVIRONMENT.registry_file
REGISTRY_LOCK_FILE = ENVIRONMENT.registry_lock_file


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalized_registry(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        data = {}
    if not isinstance(data.get("positions"), dict):
        data["positions"] = {}
    return data


def load_registry() -> dict[str, Any]:
    return _normalized_registry(load_json(REGISTRY_FILE, {"positions": {}}))


def save_registry(data: dict[str, Any]) -> None:
    with exclusive_file_lock(REGISTRY_LOCK_FILE):
        atomic_write_json(REGISTRY_FILE, _normalized_registry(data))


def update_registry(mutator: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
    """Atomically perform one load-modify-save transaction."""

    with exclusive_file_lock(REGISTRY_LOCK_FILE):
        data = load_registry()
        mutator(data)
        atomic_write_json(REGISTRY_FILE, _normalized_registry(data))
        return data


def register_agent_position(
    position_id: int | str,
    order_id: int | str,
    asset: str,
    direction: str,
    margin: float | None,
    leverage: int | float | None,
    *,
    opened_at_utc: str | None = None,
    request_id: str | None = None,
    initial_stop_loss_rate: float | None = None,
    entry_context: dict[str, Any] | None = None,
) -> None:
    def mutate(data: dict[str, Any]) -> None:
        key = str(position_id)
        existing = data["positions"].get(key, {})
        if not isinstance(existing, dict):
            existing = {}
        existing.update(
            {
                "positionId": position_id,
                "orderId": order_id,
                "asset": str(asset).upper(),
                "direction": str(direction).upper(),
                "margin": margin,
                "leverage": leverage,
                "managedByAgent": True,
                "status": "OPEN",
                "openedAtUTC": opened_at_utc or existing.get("openedAtUTC"),
                "registeredAtUTC": existing.get("registeredAtUTC") or utc_now_iso(),
                "requestId": request_id or existing.get("requestId"),
                "initialStopLossRate": initial_stop_loss_rate
                if initial_stop_loss_rate is not None
                else existing.get("initialStopLossRate"),
                "entryContext": entry_context or existing.get("entryContext"),
            }
        )
        data["positions"][key] = existing

    update_registry(mutate)


def mark_position_closed(position_id: int | str) -> bool:
    changed = False

    def mutate(data: dict[str, Any]) -> None:
        nonlocal changed
        position = data["positions"].get(str(position_id))
        if not isinstance(position, dict):
            return
        position["status"] = "CLOSED"
        position["closedDetectedAtUTC"] = utc_now_iso()
        changed = True

    update_registry(mutate)
    return changed


def is_agent_position(position_id: int | str) -> bool:
    position = load_registry()["positions"].get(str(position_id))
    return bool(isinstance(position, dict) and position.get("managedByAgent"))


def get_open_agent_positions() -> list[dict[str, Any]]:
    return [
        position
        for position in load_registry()["positions"].values()
        if isinstance(position, dict)
        and position.get("managedByAgent")
        and str(position.get("status", "")).upper() == "OPEN"
    ]


if __name__ == "__main__":
    registry = load_registry()
    print("REGISTERED POSITIONS:", len(registry["positions"]))
    print("OPEN AGENT POSITIONS:", len(get_open_agent_positions()))
