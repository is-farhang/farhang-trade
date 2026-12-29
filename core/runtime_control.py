"""Fail-closed runtime pause control shared by dashboard and trade guard."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from json_store import JsonReadError, atomic_write_json, load_json

PROJECT_DIR = Path(__file__).resolve().parent
CONTROL_FILE = PROJECT_DIR / "runtime_control.json"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def load_runtime_control(
    control_file: str | Path = CONTROL_FILE,
) -> dict[str, Any]:
    try:
        state = load_json(control_file, {})
    except JsonReadError as exc:
        return {
            "entriesPaused": True,
            "reason": f"Runtime control unreadable: {exc}",
            "failClosed": True,
        }
    if not isinstance(state, dict):
        return {
            "entriesPaused": True,
            "reason": "Runtime control schema invalid",
            "failClosed": True,
        }
    return {
        "entriesPaused": bool(state.get("entriesPaused", False)),
        "reason": str(state.get("reason") or "Operator control"),
        "updatedAtUTC": state.get("updatedAtUTC"),
        "failClosed": False,
    }


def set_entries_paused(
    paused: bool,
    reason: str,
    control_file: str | Path = CONTROL_FILE,
) -> dict[str, Any]:
    state = {
        "entriesPaused": bool(paused),
        "reason": str(reason).strip()[:240] or "Operator control",
        "updatedAtUTC": utc_now_iso(),
    }
    atomic_write_json(control_file, state)
    return state


def operator_entry_allowed(
    control_file: str | Path = CONTROL_FILE,
) -> tuple[bool, str]:
    state = load_runtime_control(control_file)
    if state["entriesPaused"]:
        return False, f"OPERATOR PAUSE: {state['reason']}"
    return True, "Operator entry control clear"

