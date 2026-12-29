"""Reconcile the most recently submitted order in the selected environment."""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

import requests

from agent_position_registry import register_agent_position
from config import API_TIMEOUT_SECONDS, GOLD_INSTRUMENT_ID, STOP_VERIFICATION_TOLERANCE
from json_store import atomic_write_json, load_json
from position_manager import close_demo_position
from risk_circuit_breaker import trip_risk_circuit
from trading_environment import ENVIRONMENT
from trading_credentials import credentials_for_mode

CREDENTIALS = credentials_for_mode(ENVIRONMENT.mode)
API_KEY = CREDENTIALS.api_key
USER_KEY = CREDENTIALS.user_key
STATE_FILE = ENVIRONMENT.order_state_file
LOOKUP_URL = ENVIRONMENT.lookup_url
TERMINAL_STATES = {"REJECTED", "CANCELLED", "CANCELED", "FAILED", "EXPIRED"}
STATUS_NAMES_BY_ID = {
    1: "RECEIVED",
    2: "PLACED",
    3: "FILLED",
    4: "REJECTED",
    5: "PARTIALLY_FILLED",
    10: "REJECTED_PARTIALLY_FILLED",
    11: "WAITING_FOR_MARKET",
    12: "PENDING_TRIGGERED_RATE",
}


def load_state() -> dict[str, Any]:
    data = load_json(STATE_FILE, {})
    return data if isinstance(data, dict) else {}


def save_state(data: dict[str, Any]) -> None:
    atomic_write_json(STATE_FILE, data)


def normalize_status(status: Any) -> tuple[str, Any, Any]:
    if isinstance(status, dict):
        lowered = {str(key).lower(): value for key, value in status.items()}
        name = str(lowered.get("name") or "").strip().upper()
        try:
            status_id = int(lowered.get("id"))
        except (TypeError, ValueError):
            status_id = None
        return (
            name or STATUS_NAMES_BY_ID.get(status_id, "UNKNOWN"),
            lowered.get("errorcode"),
            lowered.get("errormessage"),
        )
    if status is None:
        return "UNKNOWN", None, None
    try:
        status_id = int(status)
    except (TypeError, ValueError):
        status_id = None
    if status_id in STATUS_NAMES_BY_ID:
        return STATUS_NAMES_BY_ID[status_id], None, None
    return str(status).strip().upper(), None, None


def normalize_direction(order_data: dict[str, Any], state: dict[str, Any]) -> str:
    transaction = str(order_data.get("transaction", "")).lower()
    if transaction == "buy":
        return "BUY"
    if transaction in {"sell", "sellshort"}:
        return "SELL"
    side = str(order_data.get("asset", {}).get("side", "")).lower()
    if side == "long":
        return "BUY"
    if side == "short":
        return "SELL"
    return str(state.get("direction", "UNKNOWN")).upper()


def extract_asset(order_data: dict[str, Any], state: dict[str, Any]) -> str:
    broker_asset = order_data.get("asset", {})
    if not isinstance(broker_asset, dict):
        broker_asset = {}
    symbol = str(broker_asset.get("symbol", "")).upper()
    if "GOLD" in symbol:
        return "GOLD"
    try:
        instrument_id = int(broker_asset.get("instrumentId"))
    except (TypeError, ValueError):
        instrument_id = None
    if instrument_id == GOLD_INSTRUMENT_ID:
        return "GOLD"
    if symbol or instrument_id is not None:
        return symbol or f"INSTRUMENT_{instrument_id}"
    return str(state.get("asset") or "UNKNOWN").upper()


def execution_open_time(execution: dict[str, Any], order_data: dict[str, Any]) -> str | None:
    opening = execution.get("openingData", {})
    if isinstance(opening, dict):
        return opening.get("executionTime") or opening.get("openTime")
    return order_data.get("lastUpdate") or order_data.get("requestTime")


def broker_stop_is_verified(
    direction: str,
    requested_stop: Any,
    actual_stop: Any,
    *,
    open_rate: Any = None,
    units: Any = None,
    max_loss_usd: Any = None,
) -> bool:
    """Accept a broker stop when its real USD risk stays inside the order budget."""
    normalized_direction = str(direction).strip().upper()

    try:
        actual = float(actual_stop)
    except (TypeError, ValueError):
        return False

    if actual <= 0 or normalized_direction not in {"BUY", "SELL"}:
        return False

    # Preserve the original rate check when the broker stop is equally
    # protective or better than the requested stop.
    try:
        requested = float(requested_stop)
    except (TypeError, ValueError):
        requested = None

    if requested is not None:
        if (
            normalized_direction == "BUY"
            and actual >= requested - STOP_VERIFICATION_TOLERANCE
        ):
            return True
        if (
            normalized_direction == "SELL"
            and actual <= requested + STOP_VERIFICATION_TOLERANCE
        ):
            return True

    # If execution price changed, verify the broker stop using the actual
    # filled price, units, and the max-loss USD saved with this order.
    try:
        entry = float(open_rate)
        absolute_units = abs(float(units))
        loss_budget = abs(float(max_loss_usd))
    except (TypeError, ValueError):
        return False

    if entry <= 0 or absolute_units <= 0 or loss_budget <= 0:
        return False

    if normalized_direction == "BUY":
        actual_risk_usd = max(0.0, (entry - actual) * absolute_units)
    else:
        actual_risk_usd = max(0.0, (actual - entry) * absolute_units)

    rounding_tolerance_usd = max(
        0.01,
        absolute_units * float(STOP_VERIFICATION_TOLERANCE),
    )
    return actual_risk_usd <= loss_budget + rounding_tolerance_usd


def main() -> None:
    print("\n" + "=" * 60)
    print(f"CHECK {ENVIRONMENT.mode} ORDER STATUS")
    print("=" * 60)

    state = load_state()
    if not state:
        print(f"No {ENVIRONMENT.mode.lower()} order state found.")
        return
    if not state.get("pending"):
        print("No pending order to check.")
        return

    order_id = state.get("orderId")
    reference_id = state.get("requestId")
    if not order_id and not reference_id:
        print("PENDING SUBMISSION HAS NO ORDER ID OR REFERENCE ID.")
        print("The outcome may be uncertain; the safety lock remains active.")
        return

    headers = {
        "x-api-key": API_KEY,
        "x-user-key": USER_KEY,
        "x-request-id": str(uuid.uuid4()),
    }
    try:
        response = requests.get(
            LOOKUP_URL,
            headers=headers,
            params={"orderId": order_id} if order_id else {"referenceId": reference_id},
            timeout=API_TIMEOUT_SECONDS,
        )
    except requests.RequestException as exc:
        print("ORDER LOOKUP ERROR:", exc)
        return

    print("HTTP:", response.status_code)
    if response.status_code != 200:
        print(response.text)
        return

    try:
        order_data = response.json()
    except ValueError:
        print("Invalid JSON response:", response.text)
        return

    status_name, error_code, error_message = normalize_status(order_data.get("status"))
    state["lastBrokerResponse"] = order_data
    state["status"] = status_name
    print("STATUS:", status_name)

    returned_order_id = order_data.get("orderId")
    returned_reference_id = order_data.get("referenceId")
    if (
        (order_id is not None and returned_order_id is not None and str(order_id) != str(returned_order_id))
        or (
            order_id is None
            and reference_id
            and returned_reference_id is not None
            and str(reference_id) != str(returned_reference_id)
        )
    ):
        state.update(
            {
                "pending": True,
                "submissionUncertain": True,
                "safetyBlock": True,
                "status": "ORDER_IDENTITY_MISMATCH",
            }
        )
        save_state(state)
        print("SAFETY BLOCK: lookup response does not match the submitted order")
        return

    executions = order_data.get("positionExecutions") or []
    valid_executions = [
        execution
        for execution in executions
        if isinstance(execution, dict) and execution.get("positionId")
    ]

    if valid_executions:
        state["pending"] = False
        state["submissionUncertain"] = False
        state["positionExecutions"] = valid_executions
        direction = normalize_direction(order_data, state)
        asset = extract_asset(order_data, state)
        broker_asset = order_data.get("asset", {})
        try:
            broker_instrument_id = int(broker_asset.get("instrumentId"))
        except (AttributeError, TypeError, ValueError):
            broker_instrument_id = None
        if asset != "GOLD" or (
            broker_instrument_id is not None
            and broker_instrument_id != GOLD_INSTRUMENT_ID
        ):
            state.update(
                {
                    "pending": True,
                    "submissionUncertain": True,
                    "status": "BLOCKED_NON_GOLD_EXECUTION",
                }
            )
            save_state(state)
            print("SAFETY BLOCK: execution is not GOLD; pending lock remains active")
            return
        leverage = order_data.get("asset", {}).get("leverage", state.get("leverage"))
        state.update({"direction": direction, "asset": asset, "leverage": leverage})

        verification_failures: list[dict[str, Any]] = []
        for execution in valid_executions:
            position_id = execution["positionId"]
            execution_margin = (
                execution.get("marginAccountCurrency")
                if execution.get("marginAccountCurrency") is not None
                else state.get("amount")
            )
            register_agent_position(
                position_id=position_id,
                order_id=order_id,
                asset=asset,
                direction=direction,
                margin=execution_margin,
                leverage=leverage,
                opened_at_utc=execution_open_time(execution, order_data),
                request_id=state.get("requestId"),
                initial_stop_loss_rate=(
                    execution.get("stopLossRate") or state.get("stopLossRate")
                ),
                entry_context=state.get("entryDecision"),
            )
            print("REGISTERED AGENT POSITION:", position_id)

            requested_stop = state.get("stopLossRate")
            actual_stop = execution.get("stopLossRate")
            opening_data = execution.get("openingData")
            if not isinstance(opening_data, dict):
                opening_data = {}

            actual_open_rate = opening_data.get("avgPrice")
            actual_units = (
                execution.get("remainingUnits")
                or execution.get("remainingContracts")
                or opening_data.get("units")
                or opening_data.get("contracts")
            )

            if not broker_stop_is_verified(
                direction,
                requested_stop,
                actual_stop,
                open_rate=actual_open_rate,
                units=actual_units,
                max_loss_usd=state.get("maxLossUsd"),
            ):
                print("BROKER STOP VERIFICATION FAILED:", position_id)
                trip_risk_circuit(
                    "BROKER STOP VERIFICATION FAILED",
                    details={
                        "positionId": position_id,
                        "direction": direction,
                        "requestedStop": requested_stop,
                        "actualStop": actual_stop,
                    },
                )
                close_ok, close_http, close_payload = close_demo_position(
                    position_id,
                    order_data.get("asset", {}).get("instrumentId"),
                )
                verification_failures.append(
                    {
                        "positionId": position_id,
                        "requestedStop": requested_stop,
                        "actualStop": actual_stop,
                        "emergencyCloseAccepted": close_ok,
                        "emergencyCloseHttpStatus": close_http,
                        "emergencyCloseResponse": close_payload,
                    }
                )
                print(
                    "EMERGENCY CLOSE:",
                    "ACCEPTED" if close_ok else "FAILED",
                )

        if verification_failures:
            state.update(
                {
                    "status": "FILLED_STOP_VERIFICATION_FAILED",
                    "safetyBlock": True,
                    "stopVerified": False,
                    "stopVerificationFailures": verification_failures,
                }
            )
            print("ORDER FILLED - ENTRY CIRCUIT TRIPPED")
        else:
            state.update(
                {
                    "safetyBlock": False,
                    "stopVerified": True,
                    "stopVerificationFailures": [],
                }
            )
            print("BROKER STOP VERIFIED")
            print("ORDER FILLED - PENDING LOCK RELEASED")

    elif status_name in {"FILLED", "EXECUTED", "COMPLETED"}:
        # A terminal fill without a positionId is not safe to release. The
        # broker may populate positionExecutions on a later lookup.
        state["pending"] = True
        state["submissionUncertain"] = True
        state["status"] = "FILLED_AWAITING_POSITION_EXECUTION"
        print("ORDER REPORTS FILLED BUT NO POSITION EXECUTION IS AVAILABLE.")
        print("PENDING LOCK REMAINS ACTIVE.")

    elif status_name in TERMINAL_STATES:
        # eToro can report 746/747 from the lookup endpoint while the Real UI
        # still retains the accepted order as Received/Pending Open.  Releasing
        # the lock in that contradictory state permits duplicate Real orders.
        # Fail closed until the operator confirms the broker-side order is gone.
        contradictory_real_rejection = (
            ENVIRONMENT.mode == "REAL"
            and status_name == "REJECTED"
            and str(error_code) in {"746", "747"}
        )
        state["errorCode"] = error_code
        state["errorMessage"] = error_message
        if contradictory_real_rejection:
            state["pending"] = True
            state["submissionUncertain"] = True
            state["safetyBlock"] = True
            state["status"] = "BROKER_UI_CONFIRMATION_REQUIRED"
            print("CONTRADICTORY REAL ORDER STATUS: broker UI confirmation required")
            print("PENDING LOCK REMAINS ACTIVE - NEW REAL ORDERS ARE BLOCKED")
            print("ERROR CODE:", error_code)
            print("ERROR MESSAGE:", error_message)
        else:
            state["pending"] = False
            state["submissionUncertain"] = False
            state["safetyBlock"] = False
            print("ORDER NOT FILLED - PENDING LOCK RELEASED")
            print("ERROR CODE:", error_code)
            print("ERROR MESSAGE:", error_message)

    else:
        state["pending"] = True
        print("ORDER STILL UNRESOLVED - PENDING LOCK REMAINS ACTIVE")

    save_state(state)


if __name__ == "__main__":
    main()
