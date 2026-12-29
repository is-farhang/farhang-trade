"""Safety-gated actions used by the loopback dashboard server."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests
from dotenv import load_dotenv

from config import GOLD_INSTRUMENT_ID, GOLD_LEVERAGE
from dashboard_data import build_dashboard_snapshot
from event_risk_guard import parse_datetime
from json_store import JsonReadError, atomic_write_json, exclusive_file_lock, load_json
from operator_settings import (
    ALLOWED_KEYS,
    SETTINGS_FILE,
    SettingsValidationError,
    load_operator_settings,
    save_operator_settings,
    validate_settings,
)
from real_trading_guard import arm_real_authorization, disarm_real_authorization
from runtime_control import load_runtime_control, set_entries_paused
from trading_environment import get_trading_environment, normalize_mode
from trading_credentials import credentials_for_mode

load_dotenv()

PROJECT_DIR = Path(__file__).resolve().parent
AUDIT_FILE = PROJECT_DIR / "dashboard_audit_log.json"
AUDIT_LOCK = PROJECT_DIR / ".dashboard_audit.lock"
RUNNER_LOCK_FILE = PROJECT_DIR / ".agent_runner.lock"
RUNNER_LOG_FILE = PROJECT_DIR / "dashboard_runner.log"
EVENT_FILE = PROJECT_DIR / "high_impact_events.json"
REAL_ELIGIBILITY_URL = "https://public-api.etoro.com/api/v2/trading/info/eligibility"


class ControlError(RuntimeError):
    """A refused dashboard action with a user-safe explanation."""


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _audit(action: str, outcome: str, details: dict[str, Any] | None = None) -> None:
    record = {
        "timestampUTC": utc_now().isoformat(),
        "action": str(action),
        "outcome": str(outcome),
        "details": details or {},
    }
    with exclusive_file_lock(AUDIT_LOCK):
        try:
            rows = load_json(AUDIT_FILE, [])
        except JsonReadError:
            rows = []
        if not isinstance(rows, list):
            rows = []
        rows.append(record)
        atomic_write_json(AUDIT_FILE, rows[-500:])


def recent_audit(limit: int = 30) -> list[dict[str, Any]]:
    try:
        rows = load_json(AUDIT_FILE, [])
    except JsonReadError:
        return []
    if not isinstance(rows, list):
        return []
    return [row for row in rows[-max(1, min(int(limit), 100)):] if isinstance(row, dict)]


def _safe_state(*, require_stopped: bool) -> dict[str, Any]:
    snapshot = build_dashboard_snapshot()
    if snapshot["positionSummary"]["managedOpen"]:
        raise ControlError("Refused: managed positions are still open")
    if snapshot["order"]["pending"] or snapshot["order"]["submissionUncertain"]:
        raise ControlError("Refused: an order is pending or its outcome is uncertain")
    if require_stopped and snapshot["runner"]["running"]:
        raise ControlError("Refused: safely stop the runner before this change")
    return snapshot


def _safe_mode_switch_state() -> dict[str, Any]:
    snapshot = _safe_state(require_stopped=True)
    for mode in ("DEMO", "REAL"):
        environment = get_trading_environment(mode)
        registry = load_json(PROJECT_DIR / environment.registry_file, {"positions": {}})
        positions = registry.get("positions", {}) if isinstance(registry, dict) else {}
        if not isinstance(positions, dict):
            positions = {}
        open_positions = [
            row
            for row in positions.values()
            if isinstance(row, dict)
            and row.get("managedByAgent")
            and str(row.get("status", "")).upper() == "OPEN"
        ]
        order = load_json(PROJECT_DIR / environment.order_state_file, {})
        if open_positions:
            raise ControlError(f"Refused: {mode} agent registry still has open positions")
        if isinstance(order, dict) and (order.get("pending") or order.get("submissionUncertain")):
            raise ControlError(f"Refused: {mode} has a pending or uncertain order")
    if not load_runtime_control()["entriesPaused"]:
        raise ControlError("Pause new entries before changing trading mode")
    return snapshot


def _runner_pid() -> int | None:
    status = build_dashboard_snapshot()["runner"]
    return int(status["pid"]) if status.get("running") and status.get("pid") else None


def pause_entries(reason: str = "Paused from local dashboard") -> dict[str, Any]:
    state = set_entries_paused(True, reason)
    _audit("pause_entries", "accepted", {"reason": state["reason"]})
    return state


def resume_entries() -> dict[str, Any]:
    snapshot = build_dashboard_snapshot()
    if not snapshot["mode"]["executionEnabled"]:
        raise ControlError(f"{snapshot['mode']['selected']} execution is OFF")
    if snapshot["mode"]["selected"] == "REAL" and not snapshot["mode"]["realAuthorization"]["armed"]:
        raise ControlError("Real authorization is not active; arm Real mode while stopped")
    if snapshot["risk"]["circuitTripped"]:
        raise ControlError("Risk circuit is tripped; review and reset it first")
    mode = snapshot["mode"]["selected"]
    state = set_entries_paused(False, f"Operator resumed {mode} entries")
    _audit("resume_entries", "accepted", {"mode": mode})
    return {**state, "eventGuard": snapshot["risk"]["event"]}


def _preflight() -> str:
    environment = dict(os.environ)
    result = subprocess.run(
        [sys.executable, str(PROJECT_DIR / "validate_clean_project.py")],
        cwd=PROJECT_DIR,
        env=environment,
        capture_output=True,
        text=True,
        timeout=45,
        check=False,
    )
    if result.returncode != 0:
        detail = (result.stdout + "\n" + result.stderr).strip().splitlines()[-1:]
        raise ControlError("Preflight validation failed" + (f": {detail[0]}" if detail else ""))
    return "validation passed"


def start_runner() -> dict[str, Any]:
    if _runner_pid() is not None:
        raise ControlError("Runner is already active")
    snapshot = build_dashboard_snapshot()
    if (
        snapshot["mode"]["selected"] == "REAL"
        and snapshot["mode"]["executionEnabled"]
        and not snapshot["mode"]["realAuthorization"]["armed"]
    ):
        raise ControlError("Real execution is not armed or its authorization expired")
    _preflight()
    command = [sys.executable, "-u", str(PROJECT_DIR / "agent_runner.py")]
    caffeinate = shutil.which("caffeinate")
    if caffeinate:
        command = [caffeinate, "-dimsu", *command]
    with RUNNER_LOG_FILE.open("a", encoding="utf-8") as log:
        process = subprocess.Popen(
            command,
            cwd=PROJECT_DIR,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        status = build_dashboard_snapshot()["runner"]
        if status["running"]:
            _audit("start_runner", "accepted", {"pid": status["pid"]})
            return status
        if process.poll() is not None:
            raise ControlError(f"Runner exited during startup with code {process.returncode}")
        time.sleep(0.1)
    raise ControlError("Runner startup could not be verified")


def stop_runner() -> dict[str, Any]:
    _safe_state(require_stopped=False)
    pid = _runner_pid()
    if pid is None:
        return {"running": False, "message": "Runner is already stopped"}
    os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + 15.0
    while time.monotonic() < deadline:
        if _runner_pid() is None:
            _audit("stop_runner", "accepted", {"pid": pid})
            return {"running": False, "message": "Runner stopped safely"}
        time.sleep(0.2)
    _audit("stop_runner", "timeout", {"pid": pid})
    raise ControlError("Runner did not stop within 15 seconds; no force-kill was used")


def restart_runner() -> dict[str, Any]:
    _safe_state(require_stopped=False)
    stop_runner()
    result = start_runner()
    _audit("restart_runner", "accepted", {"pid": result.get("pid")})
    return result


def apply_settings(values: Any) -> dict[str, Any]:
    _safe_state(require_stopped=True)
    if not isinstance(values, dict):
        raise ControlError("Settings payload must be an object")
    mode_keys = {"TRADING_MODE", "EXECUTION_ENABLED"}
    direct_mode_keys = sorted(set(values).intersection(mode_keys))
    if direct_mode_keys:
        raise ControlError("Use Trading Mode controls for: " + ", ".join(direct_mode_keys))
    forbidden = sorted(set(values) - (ALLOWED_KEYS - mode_keys))
    if forbidden:
        raise ControlError("Unsupported or locked settings: " + ", ".join(forbidden))
    try:
        previous = load_operator_settings(strict=True)
        normalized = validate_settings(values, base=previous)
        saved = save_operator_settings(normalized, SETTINGS_FILE)
    except (JsonReadError, SettingsValidationError) as exc:
        raise ControlError(str(exc)) from exc
    changed = {
        key: {"from": previous.get(key), "to": saved.get(key)}
        for key in saved
        if previous.get(key) != saved.get(key)
    }
    if any(key.startswith("REAL_") for key in changed):
        disarm_real_authorization("Real risk limits changed; explicit re-arm required")
        saved = save_operator_settings({**saved, "EXECUTION_ENABLED": False}, SETTINGS_FILE)
        changed["EXECUTION_ENABLED"] = {
            "from": previous.get("EXECUTION_ENABLED"),
            "to": False,
        }
    _audit("apply_settings", "accepted", {"changed": changed})
    return {"settings": saved, "changed": changed, "restartRequired": True}


def _validate_real_gold_eligibility(
    payload: Any,
    *,
    max_trade_usd: float,
) -> dict[str, Any]:
    """Require the authenticated Real account to support both GOLD directions."""

    if not isinstance(payload, dict) or not isinstance(payload.get("eligibilities"), list):
        raise ControlError("Real GOLD eligibility returned invalid data")
    eligibility = next(
        (
            row
            for row in payload["eligibilities"]
            if isinstance(row, dict)
            and str(row.get("instrumentId")) == str(GOLD_INSTRUMENT_ID)
        ),
        None,
    )
    if eligibility is None:
        raise ControlError("GOLD is not available to this Real API account")
    if eligibility.get("allowOpenPosition") is not True:
        raise ControlError("Opening GOLD positions is disabled for this Real API account")

    leverage_configs = eligibility.get("leverageConfigs")
    if not isinstance(leverage_configs, list):
        raise ControlError("Real GOLD leverage eligibility is unavailable")

    supported: dict[str, dict[str, Any]] = {}
    for row in leverage_configs:
        if not isinstance(row, dict):
            continue
        direction = str(row.get("direction") or "").upper()
        settlement = str(row.get("settlementType") or "").upper()
        if direction not in {"LONG", "SHORT"} or settlement != "CFD":
            continue
        try:
            leverages = {int(value) for value in row.get("leverageValues", [])}
        except (TypeError, ValueError):
            leverages = set()
        if GOLD_LEVERAGE not in leverages:
            continue
        try:
            minimum = float(row["minPositionAmount"])
        except (KeyError, TypeError, ValueError):
            continue
        if minimum <= float(max_trade_usd):
            supported[direction] = {
                "leverage": GOLD_LEVERAGE,
                "minPositionAmount": minimum,
            }

    missing = sorted({"LONG", "SHORT"} - set(supported))
    if missing:
        raise ControlError(
            "Real GOLD is not eligible for the configured $"
            f"{float(max_trade_usd):.2f} / X{GOLD_LEVERAGE} profile: "
            + ", ".join(missing)
        )
    return {
        "instrumentId": GOLD_INSTRUMENT_ID,
        "allowOpenPosition": True,
        "directions": supported,
    }


def _real_preflight() -> dict[str, Any]:
    credentials = credentials_for_mode("REAL")
    if not credentials.api_key:
        raise ControlError("Real public API key is missing")
    if not credentials.user_key:
        raise ControlError("ETORO_REAL_USER_KEY is missing")
    environment = get_trading_environment("REAL")
    headers = {
        "x-api-key": credentials.api_key,
        "x-user-key": credentials.user_key,
        "x-request-id": str(uuid.uuid4()),
    }
    checks: dict[str, Any] = {}
    for label, url in (("portfolio", environment.portfolio_url), ("pnl", environment.pnl_url)):
        try:
            response = requests.get(url, headers=headers, timeout=20)
        except requests.RequestException as exc:
            raise ControlError(f"Real {label} preflight failed: {exc}") from exc
        if response.status_code != 200:
            raise ControlError(f"Real {label} preflight returned HTTP {response.status_code}")
        try:
            payload = response.json()
        except ValueError as exc:
            raise ControlError(f"Real {label} preflight returned invalid JSON") from exc
        checks[label] = payload

    settings = load_operator_settings(strict=True)
    try:
        eligibility_response = requests.post(
            REAL_ELIGIBILITY_URL,
            headers={**headers, "Content-Type": "application/json"},
            json={"instrumentIds": [GOLD_INSTRUMENT_ID], "currency": "USD"},
            timeout=20,
        )
    except requests.RequestException as exc:
        raise ControlError(
            f"Real GOLD eligibility preflight failed: {type(exc).__name__}"
        ) from exc
    if eligibility_response.status_code != 200:
        raise ControlError(
            "Real GOLD eligibility preflight returned HTTP "
            f"{eligibility_response.status_code}"
        )
    try:
        eligibility_payload = eligibility_response.json()
    except ValueError as exc:
        raise ControlError("Real GOLD eligibility preflight returned invalid JSON") from exc
    gold_eligibility = _validate_real_gold_eligibility(
        eligibility_payload,
        max_trade_usd=float(settings["REAL_MAX_TRADE_USD"]),
    )

    portfolio_payload = checks["portfolio"]
    portfolio = (
        portfolio_payload.get("data")
        or portfolio_payload.get("clientPortfolio")
        or portfolio_payload
        if isinstance(portfolio_payload, dict)
        else {}
    )
    positions = portfolio.get("positions", []) if isinstance(portfolio, dict) else []
    if not isinstance(positions, list):
        raise ControlError("Real portfolio preflight returned invalid positions")
    return {
        "verifiedAtUTC": utc_now().isoformat(),
        "portfolioHttp": 200,
        "pnlHttp": 200,
        "brokerOpenPositions": len(positions),
        "credentialsVerified": True,
        "goldEligibility": gold_eligibility,
    }


def select_trading_mode(mode: str) -> dict[str, Any]:
    _safe_mode_switch_state()
    selected = normalize_mode(mode)
    previous = load_operator_settings(strict=True)
    preflight = _real_preflight() if selected == "REAL" else None
    saved = save_operator_settings(
        {
            **previous,
            "TRADING_MODE": selected,
            "EXECUTION_ENABLED": selected == "DEMO",
        },
        SETTINGS_FILE,
    )
    disarm_real_authorization(f"Trading mode selected: {selected}")
    _audit(
        "select_trading_mode",
        "accepted",
        {"from": previous["TRADING_MODE"], "to": selected, "preflight": preflight},
    )
    return {
        "mode": selected,
        "executionEnabled": saved["EXECUTION_ENABLED"],
        "realPreflight": preflight,
        "restartRequired": True,
    }


def arm_real_mode() -> dict[str, Any]:
    _safe_mode_switch_state()
    settings = load_operator_settings(strict=True)
    if settings["TRADING_MODE"] != "REAL":
        raise ControlError("Select REAL mode before arming it")
    preflight = _real_preflight()
    authorization = arm_real_authorization(preflight=preflight)
    save_operator_settings({**settings, "EXECUTION_ENABLED": True}, SETTINGS_FILE)
    _audit(
        "arm_real_mode",
        "accepted",
        {
            "expiresAtUTC": authorization["expiresAtUTC"],
            "realMaxTradeUsd": settings["REAL_MAX_TRADE_USD"],
            "realMaxOpenPositions": settings["REAL_MAX_OPEN_POSITIONS"],
            "realDailyLossLimitUsd": settings["REAL_DAILY_LOSS_LIMIT_USD"],
        },
    )
    return {"authorization": authorization, "restartRequired": True}


def disable_execution() -> dict[str, Any]:
    settings = load_operator_settings(strict=True)
    set_entries_paused(True, "Execution disabled from local dashboard")
    saved = save_operator_settings({**settings, "EXECUTION_ENABLED": False}, SETTINGS_FILE)
    authorization = disarm_real_authorization("Execution disabled from local dashboard")
    _audit("disable_execution", "accepted", {"mode": settings["TRADING_MODE"]})
    return {"mode": saved["TRADING_MODE"], "executionEnabled": False, "authorization": authorization}


def _validate_event_schedule(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ControlError("Event schedule must be a JSON object")
    allowed = {"timezone", "coverageThroughUTC", "sources", "events"}
    unknown = sorted(set(payload) - allowed)
    if unknown:
        raise ControlError("Unsupported event fields: " + ", ".join(unknown))
    if payload.get("timezone") != "UTC":
        raise ControlError("Event schedule timezone must be UTC")
    coverage = parse_datetime(payload.get("coverageThroughUTC"))
    if coverage is None or coverage <= utc_now():
        raise ControlError("Calendar coverage must end in the future")
    events = payload.get("events")
    if not isinstance(events, list) or not events:
        raise ControlError("At least one high-impact event is required")
    normalized_events: list[dict[str, str]] = []
    identifiers: set[str] = set()
    for item in events:
        if not isinstance(item, dict):
            raise ControlError("Every event must be an object")
        identifier = str(item.get("id") or "").strip()
        name = str(item.get("name") or "").strip()
        timestamp = parse_datetime(item.get("timestampUTC"))
        if not identifier or not name or timestamp is None:
            raise ControlError("Every event requires id, name, and valid timestampUTC")
        if identifier in identifiers:
            raise ControlError(f"Duplicate event id: {identifier}")
        identifiers.add(identifier)
        normalized_events.append(
            {"id": identifier[:100], "name": name[:200], "timestampUTC": timestamp.isoformat()}
        )
    normalized_events.sort(key=lambda item: item["timestampUTC"])
    sources = payload.get("sources", [])
    if not isinstance(sources, list) or not all(isinstance(item, str) for item in sources):
        raise ControlError("Calendar sources must be a list of text values")
    return {
        "timezone": "UTC",
        "coverageThroughUTC": coverage.isoformat(),
        "sources": [item[:500] for item in sources[:20]],
        "events": normalized_events,
    }


def apply_event_schedule(payload: Any) -> dict[str, Any]:
    _safe_state(require_stopped=True)
    normalized = _validate_event_schedule(payload)
    atomic_write_json(EVENT_FILE, normalized)
    _audit(
        "apply_event_schedule",
        "accepted",
        {"events": len(normalized["events"]), "coverageThroughUTC": normalized["coverageThroughUTC"]},
    )
    return normalized


def reset_risk_circuit() -> dict[str, Any]:
    _safe_state(require_stopped=True)
    control = load_runtime_control()
    if not control["entriesPaused"]:
        raise ControlError("Pause new entries before resetting the risk circuit")
    settings = load_operator_settings(strict=True)
    environment = get_trading_environment(settings["TRADING_MODE"])
    history_file = PROJECT_DIR / environment.history_file
    risk_file = PROJECT_DIR / environment.risk_state_file
    history = load_json(history_file, [])
    latest = utc_now()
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
        "resetAtUTC": utc_now().isoformat(),
        "reason": "Reset from local dashboard while stopped and entry-paused",
    }
    atomic_write_json(risk_file, state)
    _audit("reset_risk_circuit", "accepted", {"acknowledgedThroughUTC": latest.isoformat()})
    return state


def record_refusal(action: str, reason: str) -> None:
    _audit(action, "refused", {"reason": str(reason)[:500]})
