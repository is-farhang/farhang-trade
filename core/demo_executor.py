"""Submit approved GOLD orders to the explicitly selected environment."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests

from config import (
    API_TIMEOUT_SECONDS,
    ASSET_SETTINGS,
    BROKER_HARD_STOP_ENABLED,
    DEMO_EXECUTION_ENABLED,
    MAX_DECISION_SNAPSHOT_AGE_SECONDS,
    MAX_DEMO_ORDERS_PER_CYCLE,
    MAX_ENTRY_SPREAD_PERCENT,
    MAX_RATE_AGE_SECONDS,
    MIN_SIGNAL_STRENGTH,
    REAL_MAX_TRADE_USD,
    REAL_TRADING_ENABLED,
    TECHNICAL_WAIT_MIN_STRENGTH,
    TRADING_MODE,
)
from json_store import atomic_write_json, exclusive_file_lock, load_json
from market_gap_guard import assess_market_gap
from trade_guard import can_open_new_trade, entry_limit_for_confidence
from trading_math import (
    calculate_hard_stop,
    max_loss_usd_from_amount,
    trade_amount_from_confidence,
)
from real_trading_guard import authorization_status
from trading_environment import ENVIRONMENT
from trading_credentials import credentials_for_mode

CREDENTIALS = credentials_for_mode(ENVIRONMENT.mode)
API_KEY = CREDENTIALS.api_key
USER_KEY = CREDENTIALS.user_key
DECISION_FILE = Path("decision_snapshot.json")
ORDER_STATE_FILE = ENVIRONMENT.order_state_file
ORDER_SUBMISSION_LOCK = Path(".order_submission.lock")
ORDER_URL = ENVIRONMENT.order_url
RATES_URL = "https://public-api.etoro.com/api/v1/market-data/instruments/rates"
REAL_ELIGIBILITY_URL = "https://public-api.etoro.com/api/v2/trading/info/eligibility"
TERMINAL_NO_FILL = {"REJECTED", "REJECTED_AT_SUBMISSION", "CANCELLED", "CANCELED", "FAILED", "EXPIRED"}
UNCERTAIN_HTTP_STATUSES = {408, 425, 429}


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def utc_now_iso() -> str:
    return utc_now().isoformat()


def get_headers(request_id: str | None = None) -> dict[str, str | None]:
    return {
        "x-api-key": API_KEY,
        "x-user-key": USER_KEY,
        "x-request-id": request_id or str(uuid.uuid4()),
        "Content-Type": "application/json",
    }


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


def get_live_rate(instrument_id: int) -> dict[str, Any] | None:
    try:
        response = requests.get(
            RATES_URL,
            headers=get_headers(),
            params={"instrumentIds": str(instrument_id)},
            timeout=API_TIMEOUT_SECONDS,
        )
    except requests.RequestException as exc:
        print("RATE REQUEST ERROR:", exc)
        return None
    if response.status_code != 200:
        print("RATE HTTP:", response.status_code)
        return None
    try:
        rates = response.json().get("rates", [])
    except (ValueError, AttributeError):
        return None
    return rates[0] if isinstance(rates, list) and rates else None


def validate_real_order_eligibility(
    payload: Any,
    *,
    instrument_id: int,
    direction: str,
    leverage: int,
    amount: float,
) -> tuple[bool, str]:
    """Require the exact Real GOLD CFD profile immediately before submission."""

    if not isinstance(payload, dict) or not isinstance(payload.get("eligibilities"), list):
        return False, "invalid eligibility response"
    eligibility = next(
        (
            row
            for row in payload["eligibilities"]
            if isinstance(row, dict)
            and str(row.get("instrumentId")) == str(instrument_id)
        ),
        None,
    )
    if eligibility is None:
        return False, f"instrument {instrument_id} missing from eligibility response"
    if eligibility.get("allowOpenPosition") is not True:
        return False, f"opening instrument {instrument_id} is disabled"
    symbol = str(eligibility.get("symbol") or "").strip().upper()
    if symbol and symbol != "GOLD":
        return False, f"instrument {instrument_id} resolved to {symbol}, not GOLD"

    wanted_direction = "LONG" if direction == "BUY" else "SHORT"
    configs = eligibility.get("leverageConfigs")
    if not isinstance(configs, list):
        return False, "eligibility has no leverage configuration"
    for row in configs:
        if not isinstance(row, dict):
            continue
        if str(row.get("settlementType") or "").upper() != "CFD":
            continue
        if str(row.get("direction") or "").upper() != wanted_direction:
            continue
        if row.get("isPotential") is True:
            continue
        try:
            leverages = {int(value) for value in row.get("leverageValues", [])}
            minimum = float(row["minPositionAmount"])
        except (KeyError, TypeError, ValueError):
            continue
        if int(leverage) in leverages and float(amount) >= minimum:
            return (
                True,
                f"GOLD {wanted_direction} CFD X{int(leverage)} allowed; minimum ${minimum:.2f}",
            )
    return (
        False,
        f"GOLD {wanted_direction} CFD X{int(leverage)} is not eligible for ${float(amount):.2f}",
    )


def check_real_order_eligibility(
    *, instrument_id: int, direction: str, leverage: int, amount: float
) -> tuple[bool, str]:
    """Fail closed if live account eligibility cannot be proven."""

    try:
        response = requests.post(
            REAL_ELIGIBILITY_URL,
            headers=get_headers(),
            json={"instrumentIds": [instrument_id], "currency": "USD"},
            timeout=API_TIMEOUT_SECONDS,
        )
    except requests.RequestException as exc:
        return False, f"eligibility request failed: {type(exc).__name__}"
    if response.status_code != 200:
        return False, f"eligibility HTTP {response.status_code}"
    try:
        payload = response.json()
    except ValueError:
        return False, "eligibility returned invalid JSON"
    return validate_real_order_eligibility(
        payload,
        instrument_id=instrument_id,
        direction=direction,
        leverage=leverage,
        amount=amount,
    )


def validate_entry_rate(
    rate: dict[str, Any], *, now: datetime | None = None
) -> tuple[bool, str]:
    if not isinstance(rate, dict):
        return False, "Invalid rate data"
    timestamp = parse_datetime(rate.get("date"))
    if timestamp is None:
        return False, "Missing broker rate timestamp"
    age = ((now or utc_now()) - timestamp).total_seconds()
    if age < -30:
        return False, "Broker rate timestamp is in the future"
    if age > MAX_RATE_AGE_SECONDS:
        return False, f"STALE PRICE: {age:.0f}s old"
    try:
        bid = float(rate["bid"])
        ask = float(rate["ask"])
    except (KeyError, TypeError, ValueError):
        return False, "Invalid BID / ASK"
    if bid <= 0 or ask <= 0 or ask < bid:
        return False, "Invalid market price"
    mid = (bid + ask) / 2.0
    spread_percent = ((ask - bid) / mid) * 100.0
    if spread_percent > MAX_ENTRY_SPREAD_PERCENT:
        return False, f"SPREAD TOO HIGH: {spread_percent:.4f}%"
    return True, f"PRICE FRESH: {age:.0f}s | SPREAD: {spread_percent:.4f}%"


def validate_decision_snapshot(
    snapshot: dict[str, Any], *, now: datetime | None = None
) -> tuple[bool, str]:
    if not isinstance(snapshot, dict):
        return False, "Invalid decision snapshot"
    timestamp = parse_datetime(snapshot.get("updated_at"))
    if timestamp is None:
        return False, "Missing decision timestamp"
    age = ((now or utc_now()) - timestamp).total_seconds()
    if age < -30:
        return False, "Decision timestamp is in the future"
    if age > MAX_DECISION_SNAPSHOT_AGE_SECONDS:
        return False, f"STALE DECISION: {age:.0f}s old"
    return True, f"DECISION FRESH: {age:.0f}s"


def normalize_decision(value: Any) -> str:
    normalized = str(value or "WAIT").strip().upper()
    return normalized if normalized in {"BUY", "SELL"} else "WAIT"


def confidence_from_decision(data: dict[str, Any]) -> float:
    try:
        confidence = abs(float(data.get("final_score"))) * 100.0
    except (TypeError, ValueError):
        confidence = float(data.get("signal_strength", 0.0) or 0.0)
    return max(0.0, min(100.0, confidence))


def technical_veto_allows_entry(
    decision: str, confidence: float, technical_signal: Any
) -> tuple[bool, str]:
    technical = normalize_decision(technical_signal)
    if technical in {"BUY", "SELL"} and technical != decision:
        return False, f"Technical veto: {technical} opposes {decision}"
    if technical == "WAIT" and confidence < TECHNICAL_WAIT_MIN_STRENGTH:
        return False, (
            f"Technical WAIT requires {TECHNICAL_WAIT_MIN_STRENGTH:.0f}% confidence"
        )
    return True, "Technical veto passed"


def get_asset_settings(asset: str, amount: float) -> dict[str, Any] | None:
    raw = ASSET_SETTINGS.get(asset)
    if not isinstance(raw, dict):
        return None
    leverage = int(raw["leverage"])
    exposure = float(amount) * leverage
    if exposure < float(raw["min_exposure_usd"]):
        raise ValueError(f"{asset} exposure ${exposure:.2f} is below broker minimum")
    return {
        "instrument_id": int(raw["instrument_id"]),
        "amount": float(amount),
        "leverage": leverage,
        "exposure": exposure,
        "maxLossUsd": max_loss_usd_from_amount(amount),
    }


def send_demo_order(
    *,
    asset: str,
    direction: str,
    snapshot: dict[str, Any],
    decision_data: dict[str, Any],
    amount: float,
    confidence: float,
) -> int | str | None:
    settings = get_asset_settings(asset, amount)
    if settings is None:
        print("NO SETTINGS FOR:", asset)
        return None

    rate = get_live_rate(settings["instrument_id"])
    if rate is None:
        print("ORDER BLOCKED: fresh rate unavailable")
        return None
    rate_allowed, rate_reason = validate_entry_rate(rate)
    print("ENTRY RATE GUARD:", rate_reason)
    if not rate_allowed:
        return None

    gap_allowed, gap_reason = assess_market_gap(rate)
    print("ENTRY GAP GUARD:", gap_reason)
    if not gap_allowed:
        return None

    if ENVIRONMENT.mode == "REAL":
        eligible, eligibility_reason = check_real_order_eligibility(
            instrument_id=settings["instrument_id"],
            direction=direction,
            leverage=settings["leverage"],
            amount=amount,
        )
        print("REAL ELIGIBILITY GUARD:", eligibility_reason)
        if not eligible:
            print("REAL ORDER BLOCKED: account eligibility not confirmed")
            return None

    bid = float(rate["bid"])
    ask = float(rate["ask"])
    estimated_entry = ask if direction == "BUY" else bid
    max_loss_usd = settings["maxLossUsd"]
    stop_loss_rate = None
    if BROKER_HARD_STOP_ENABLED:
        stop_loss_rate = calculate_hard_stop(
            direction=direction,
            entry_price=estimated_entry,
            amount=amount,
            leverage=settings["leverage"],
            max_loss_usd=max_loss_usd,
        )

    body: dict[str, Any] = {
        "action": "open",
        "transaction": "buy" if direction == "BUY" else "sellShort",
        "instrumentId": settings["instrument_id"],
        "settlementType": "cfd",
        "orderType": "mkt",
        "amount": amount,
        "orderCurrency": "usd",
        "leverage": settings["leverage"],
    }
    if stop_loss_rate is not None:
        body.update({"stopLossRate": stop_loss_rate, "stopLossType": "fixed"})

    print(f"\n{ENVIRONMENT.mode} ORDER:", asset, direction)
    print("CONFIDENCE:", f"{confidence:.2f}%")
    print("MARGIN:", f"${amount:.2f}")
    print("MAX LOSS:", f"-${abs(max_loss_usd):.2f}")
    print("FRESH BID / ASK:", bid, "/", ask)
    print("BROKER STOP:", stop_loss_rate)

    request_id = str(uuid.uuid4())
    submission_state = {
        "pending": True,
        "submissionUncertain": True,
        "status": "SUBMITTING",
        "orderId": None,
        "requestId": request_id,
        "requestedAtUTC": utc_now_iso(),
        "asset": asset,
        "direction": direction,
        "amount": amount,
        "leverage": settings["leverage"],
        "exposure": settings["exposure"],
        "maxLossUsd": max_loss_usd,
        "stopLossRate": stop_loss_rate,
        "entryDecision": decision_data,
        "decisionId": snapshot.get("decision_id"),
        "decisionTimestamp": snapshot.get("updated_at"),
        "brokerRateTimestamp": rate.get("date"),
        "entryBid": bid,
        "entryAsk": ask,
    }
    # Persist the lock before POST so a timeout cannot trigger a duplicate.
    atomic_write_json(ORDER_STATE_FILE, submission_state)

    try:
        response = requests.post(
            ORDER_URL,
            headers=get_headers(request_id),
            json=body,
            timeout=API_TIMEOUT_SECONDS,
        )
    except requests.RequestException as exc:
        print("ORDER REQUEST ERROR:", exc)
        print("OUTCOME UNCERTAIN: pending lock remains active")
        return None

    try:
        response_data = response.json()
    except ValueError:
        response_data = {}

    if not response.ok:
        # A timeout/rate-limit/server failure does not prove that the broker
        # failed to process the idempotent request.  Keep the lock and reconcile
        # with referenceId (our x-request-id) before another order is allowed.
        uncertain = (
            response.status_code >= 500
            or response.status_code in UNCERTAIN_HTTP_STATUSES
        )
        submission_state.update(
            {
                "pending": uncertain,
                "submissionUncertain": uncertain,
                "status": (
                    "SUBMISSION_HTTP_UNCERTAIN"
                    if uncertain
                    else "REJECTED_AT_SUBMISSION"
                ),
                "httpStatus": response.status_code,
                "brokerResponse": response_data or response.text,
            }
        )
        atomic_write_json(ORDER_STATE_FILE, submission_state)
        if uncertain:
            print(f"{ENVIRONMENT.mode} ORDER OUTCOME UNCERTAIN:", response.status_code)
            print("PENDING LOCK REMAINS ACTIVE")
        else:
            print(f"{ENVIRONMENT.mode} ORDER REJECTED:", response.status_code)
        return None

    order_id = response_data.get("orderId")
    submission_state.update(
        {
            "pending": True,
            "submissionUncertain": not bool(order_id),
            "status": "PENDING" if order_id else "ACCEPTED_WITHOUT_ORDER_ID",
            "orderId": order_id,
            "httpStatus": response.status_code,
            "brokerResponse": response_data,
        }
    )
    atomic_write_json(ORDER_STATE_FILE, submission_state)
    if not order_id:
        print("ORDER ACCEPTED WITHOUT ID: safety lock remains active")
        return None
    print(f"{ENVIRONMENT.mode} ORDER ACCEPTED:", order_id)
    return order_id


def _main_locked() -> int:
    print("\n" + "=" * 60)
    print(f"GOLD {ENVIRONMENT.mode} EXECUTOR")
    print("=" * 60)

    if not (DEMO_EXECUTION_ENABLED or REAL_TRADING_ENABLED):
        print(f"{ENVIRONMENT.mode} EXECUTION OFF: no order sent")
        return 0
    if REAL_TRADING_ENABLED:
        real_authorization = authorization_status()
        if not real_authorization["armed"]:
            print("REAL ENTRY BLOCKED:", real_authorization["reason"])
            return 0
    if not API_KEY or not USER_KEY:
        print(f"ORDER BLOCKED: {ENVIRONMENT.mode} API credentials missing")
        return 1

    snapshot = load_json(DECISION_FILE, {})
    valid, reason = validate_decision_snapshot(snapshot)
    print("DECISION GUARD:", reason)
    if not valid:
        return 0

    decision_data = snapshot.get("decisions", {}).get("GOLD", {})
    if not isinstance(decision_data, dict):
        print("NO GOLD DECISION")
        return 0
    decision = normalize_decision(decision_data.get("decision"))
    confidence = confidence_from_decision(decision_data)
    if decision not in {"BUY", "SELL"} or not decision_data.get("entry_eligible"):
        print("NO ENTRY:", decision_data.get("block_reason") or "decision is WAIT")
        return 0
    if confidence < MIN_SIGNAL_STRENGTH:
        print(f"NO ENTRY: confidence below {MIN_SIGNAL_STRENGTH:.0f}%")
        return 0

    veto_ok, veto_reason = technical_veto_allows_entry(
        decision, confidence, decision_data.get("technical_signal")
    )
    print("TECHNICAL VETO:", veto_reason)
    if not veto_ok:
        return 0

    amount = trade_amount_from_confidence(confidence)
    if TRADING_MODE == "REAL":
        amount = min(amount, float(REAL_MAX_TRADE_USD))
    attempts = min(entry_limit_for_confidence(confidence), MAX_DEMO_ORDERS_PER_CYCLE)
    original_decision_id = snapshot.get("decision_id")
    orders_sent = 0

    for slot in range(attempts):
        # Reload immediately before each order: stale or replaced decisions stop
        # the cycle instead of being reused silently.
        current_snapshot = load_json(DECISION_FILE, {})
        fresh, fresh_reason = validate_decision_snapshot(current_snapshot)
        print(f"ENTRY SLOT {slot + 1}/{attempts}:", fresh_reason)
        if not fresh or current_snapshot.get("decision_id") != original_decision_id:
            print("ENTRY STOPPED: decision changed or became stale")
            break

        allowed, guard_reason = can_open_new_trade(
            "GOLD", amount, decision, confidence
        )
        print("TRADE GUARD:", guard_reason)
        if not allowed:
            break

        order_id = send_demo_order(
            asset="GOLD",
            direction=decision,
            snapshot=current_snapshot,
            decision_data=decision_data,
            amount=amount,
            confidence=confidence,
        )
        if not order_id:
            break

        try:
            import check_demo_status

            check_demo_status.main()
        except Exception as exc:
            print("IMMEDIATE ORDER STATUS CHECK FAILED:", exc)
            break

        order_state = load_json(ORDER_STATE_FILE, {})
        if not isinstance(order_state, dict) or order_state.get("pending"):
            print("NEXT ORDER BLOCKED: first order is unresolved")
            break
        if order_state.get("safetyBlock"):
            print("NEXT ORDER BLOCKED: broker stop verification failed")
            break
        status = str(order_state.get("status", "")).upper()
        executions = order_state.get("positionExecutions") or []
        if status in TERMINAL_NO_FILL or not executions:
            print("ORDER DID NOT PRODUCE A REGISTERED POSITION")
            break
        orders_sent += 1

    print("ORDERS SENT AND REGISTERED:", orders_sent)
    return 0


def main() -> int:
    try:
        with exclusive_file_lock(ORDER_SUBMISSION_LOCK, blocking=False):
            return _main_locked()
    except BlockingIOError:
        print("ORDER EXECUTOR ALREADY RUNNING: no duplicate submission")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
