"""Reconcile closed agent positions with the selected eToro history."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests

from agent_position_registry import load_registry, update_registry
from config import API_TIMEOUT_SECONDS
from json_store import atomic_write_json, load_json
from risk_circuit_breaker import evaluate_history_and_trip
from trading_environment import ENVIRONMENT
from trading_credentials import credentials_for_mode

CREDENTIALS = credentials_for_mode(ENVIRONMENT.mode)
API_KEY = CREDENTIALS.api_key
USER_KEY = CREDENTIALS.user_key

HISTORY_URL = ENVIRONMENT.history_url
AGENT_HISTORY_FILE = ENVIRONMENT.history_file
TRAILING_STATE_FILE = ENVIRONMENT.trailing_state_file


def get_headers() -> dict[str, str | None]:
    return {
        "x-api-key": API_KEY,
        "x-user-key": USER_KEY,
        "x-request-id": str(uuid.uuid4()),
    }


def get_broker_history(days: int = 30, page_size: int = 200) -> list[dict[str, Any]] | None:
    min_date = (datetime.now(timezone.utc) - timedelta(days=days)).date().isoformat()
    all_trades: list[dict[str, Any]] = []

    for page in range(1, 11):
        try:
            response = requests.get(
                HISTORY_URL,
                headers=get_headers(),
                params={"minDate": min_date, "page": page, "pageSize": page_size},
                timeout=API_TIMEOUT_SECONDS,
            )
        except requests.RequestException as exc:
            print("HISTORY REQUEST ERROR:", exc)
            return None

        print(f"HISTORY HTTP (page {page}):", response.status_code)
        if response.status_code != 200:
            print(response.text)
            return None

        try:
            payload = response.json()
        except ValueError:
            return None

        if isinstance(payload, list):
            batch = payload
        elif isinstance(payload, dict):
            batch = next(
                (
                    payload.get(key)
                    for key in ("data", "history", "trades", "items")
                    if isinstance(payload.get(key), list)
                ),
                [],
            )
        else:
            batch = []

        all_trades.extend(item for item in batch if isinstance(item, dict))
        if len(batch) < page_size:
            break

    return all_trades


def first_value(data: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if data.get(key) is not None:
            return data.get(key)
    return None


def main() -> int:
    print("\n" + "=" * 60)
    print("AGENT-ONLY CLOSED TRADE RECONCILER")
    print("=" * 60)
    print("TRADING MODE:", ENVIRONMENT.mode)

    broker_trades = get_broker_history()
    if broker_trades is None:
        print("BROKER HISTORY UNAVAILABLE")
        return 1

    broker_by_position = {
        str(first_value(trade, "positionId", "positionID")): trade
        for trade in broker_trades
        if first_value(trade, "positionId", "positionID") is not None
    }

    registry = load_registry()
    registry_positions = registry.get("positions", {})
    agent_history = load_json(AGENT_HISTORY_FILE, [])
    if not isinstance(agent_history, list):
        agent_history = []
    history_by_position = {
        str(item.get("positionId")): item
        for item in agent_history
        if isinstance(item, dict) and item.get("positionId") is not None
    }
    trailing_state = load_json(TRAILING_STATE_FILE, {})
    if not isinstance(trailing_state, dict):
        trailing_state = {}

    newly_recorded = 0
    updated = 0

    for position_key, registry_info in registry_positions.items():
        if not isinstance(registry_info, dict) or not registry_info.get("managedByAgent"):
            continue
        if str(registry_info.get("asset", "")).upper() != "GOLD":
            continue

        position_id = registry_info.get("positionId") or position_key
        broker_trade = broker_by_position.get(str(position_id))
        if broker_trade is None:
            continue

        trailing = trailing_state.get(str(position_id), {})
        if not isinstance(trailing, dict):
            trailing = {}

        record = history_by_position.get(str(position_id))
        is_new = record is None
        if record is None:
            record = {"positionId": position_id}
            agent_history.append(record)
            history_by_position[str(position_id)] = record
            newly_recorded += 1

        is_buy = broker_trade.get("isBuy")
        direction = (
            "BUY"
            if is_buy is True
            else "SELL"
            if is_buy is False
            else registry_info.get("direction")
        )
        entry_context = registry_info.get("entryContext")
        if not isinstance(entry_context, dict):
            entry_context = {}

        record.update(
            {
                "positionId": position_id,
                "orderId": registry_info.get("orderId"),
                "asset": registry_info.get("asset") or "UNKNOWN",
                "instrumentId": first_value(broker_trade, "instrumentId", "instrumentID"),
                "direction": direction,
                "margin": registry_info.get("margin"),
                "brokerInvestment": first_value(
                    broker_trade, "initialInvestment", "investment"
                ),
                "leverage": broker_trade.get("leverage") or registry_info.get("leverage"),
                "units": broker_trade.get("units"),
                "entryPrice": broker_trade.get("openRate"),
                "exitPrice": broker_trade.get("closeRate"),
                "finalPnL": broker_trade.get("netProfit"),
                "openTimestamp": first_value(
                    broker_trade,
                    "openTimestamp",
                    "openDateTime",
                    "openTime",
                )
                or registry_info.get("openedAtUTC"),
                "closeTimestamp": first_value(
                    broker_trade,
                    "closeTimestamp",
                    "closeDateTime",
                    "closeTime",
                ),
                "initialStopLossRate": registry_info.get("initialStopLossRate"),
                "peakProfit": trailing.get("peakProfit"),
                "profitFloor": trailing.get("profitFloor"),
                "lastBrokerStopRequested": trailing.get("lastBrokerStopRequested"),
                "closeReason": trailing.get("closeReason") or "BROKER_OR_EXTERNAL_CLOSE",
                "entryDecision": entry_context,
                "entrySignalStrength": entry_context.get("signal_strength"),
                "entryFinalScore": entry_context.get("final_score"),
                "entryTechnicalSignal": entry_context.get("technical_signal"),
                "entryTechnicalScore": entry_context.get("technical_score"),
                "entryRSI": entry_context.get("technical_rsi"),
                "entryMacroScore": entry_context.get("macro_score"),
                "entryNewsScore": entry_context.get("news_score"),
                "status": "CLOSED_RECONCILED",
                "reconciledAtUTC": datetime.now(timezone.utc).isoformat(),
            }
        )

        registry_info.update(
            {
                "status": "CLOSED",
                "finalPnL": broker_trade.get("netProfit"),
                "closeRate": broker_trade.get("closeRate"),
                "closeTimestamp": first_value(
                    broker_trade, "closeTimestamp", "closeDateTime", "closeTime"
                ),
            }
        )
        updated += 1

        if is_new or registry_info.get("lastReconciledPrinted") is not True:
            print("\n" + "-" * 50)
            print("AGENT POSITION:", position_id)
            print("ASSET:", record.get("asset"))
            print("DIRECTION:", direction)
            print("FINAL P/L:", record.get("finalPnL"))
            print("ENTRY:", record.get("entryPrice"))
            print("EXIT:", record.get("exitPrice"))
            print("AGENT TRADE RECONCILED")
            registry_info["lastReconciledPrinted"] = True

    atomic_write_json(AGENT_HISTORY_FILE, agent_history)
    circuit_state = evaluate_history_and_trip(agent_history)
    if circuit_state.get("tripped"):
        print("RISK CIRCUIT: TRIPPED - NEW ENTRIES REQUIRE MANUAL RESET")
    else:
        print("RISK CIRCUIT: CLEAR")

    # Merge only the positions observed by this reconciler, preserving any
    # position concurrently registered by the order-status worker.
    changed_positions = {
        str(key): dict(value)
        for key, value in registry_positions.items()
        if isinstance(value, dict) and value.get("lastReconciledPrinted") is True
    }

    def merge_updates(current: dict[str, Any]) -> None:
        for key, value in changed_positions.items():
            existing = current["positions"].get(key, {})
            if not isinstance(existing, dict):
                existing = {}
            existing.update(value)
            current["positions"][key] = existing

    if changed_positions:
        update_registry(merge_updates)

    print("\n" + "=" * 60)
    print("BROKER TRADES:", len(broker_trades))
    print("REGISTERED AGENT POSITIONS:", len(registry_positions))
    print("MATCHED / UPDATED:", updated)
    print("NEW AGENT RECORDS:", newly_recorded)
    print("AGENT HISTORY FILE:", AGENT_HISTORY_FILE)
    print("=" * 60)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
