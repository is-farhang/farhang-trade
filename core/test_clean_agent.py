"""Offline regression tests. No broker or OpenAI request is made."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

# Unit tests must never inherit the live operator mode from operator_settings.json.
os.environ["AGENT_IGNORE_OPERATOR_SETTINGS"] = "1"


def install_dependency_stubs() -> None:
    if importlib.util.find_spec("requests") is None:
        requests = types.ModuleType("requests")

        class RequestException(Exception):
            pass

        requests.RequestException = RequestException
        requests.get = lambda *args, **kwargs: None
        requests.post = lambda *args, **kwargs: None
        requests.patch = lambda *args, **kwargs: None
        sys.modules["requests"] = requests
    if importlib.util.find_spec("dotenv") is None:
        dotenv = types.ModuleType("dotenv")
        dotenv.load_dotenv = lambda *args, **kwargs: False
        sys.modules["dotenv"] = dotenv
    if importlib.util.find_spec("openai") is None:
        openai = types.ModuleType("openai")
        openai.OpenAI = object
        sys.modules["openai"] = openai


install_dependency_stubs()

import config
import ai_news_agent
import check_demo_status
import decision_engine
import demo_executor
import event_risk_guard
import market_gap_guard
import macro_agent
import news_agent
import position_manager
import reversal_exit_manager
import risk_circuit_breaker
import technical_agent
import trade_guard
from decision_engine import apply_technical_veto, direction_from_score
from demo_executor import validate_decision_snapshot, validate_entry_rate
from json_store import (
    JsonReadError,
    atomic_write_json,
    exclusive_file_lock,
    load_json,
)
from position_manager import (
    missing_position_confirmed,
    should_soft_stop,
    should_take_profit,
)
from reversal_exit_manager import should_close_for_reversal
from trade_guard import entry_limit_for_confidence
from trading_math import (
    calculate_hard_stop,
    calculate_profit_floor,
    max_loss_usd_from_amount,
    trade_amount_from_confidence,
)


class CleanAgentTests(unittest.TestCase):
    def test_macro_request_error_does_not_log_api_key(self) -> None:
        secret = "fred-secret-must-not-appear"
        error = macro_agent.requests.RequestException(
            f"500 Server Error for url: https://example.invalid?api_key={secret}"
        )
        output = io.StringIO()
        with patch.object(macro_agent, "FRED_API_KEY", secret), patch.object(
            macro_agent, "SERIES", {"TEST": "TEST"}
        ), patch.object(macro_agent, "get_latest", side_effect=error), redirect_stdout(output):
            macro_agent.main()
        self.assertNotIn(secret, output.getvalue())
        self.assertIn("RequestException", output.getvalue())

    def test_numeric_order_statuses_are_normalized(self) -> None:
        self.assertEqual(check_demo_status.normalize_status(3)[0], "FILLED")
        self.assertEqual(
            check_demo_status.normalize_status({"id": 4, "errorCode": 746})[:2],
            ("REJECTED", 746),
        )

    def test_stale_macro_observation_is_neutralized(self) -> None:
        now = datetime(2026, 9, 3, 12, 0, tzinfo=timezone.utc)

        def snapshot(usd_date: str) -> dict:
            return {
                "updated_at": now.isoformat(),
                "macro": {
                    "USD_BROAD_INDEX": {
                        "latest": {"date": usd_date, "value": 100.0},
                        "change": 1.0,
                    },
                    "US_10Y_YIELD": {
                        "latest": {"date": "2026-09-01", "value": 4.0},
                        "change": 0.1,
                    },
                    "BREAKEVEN_INFLATION_10Y": {
                        "latest": {"date": "2026-09-02", "value": 2.0},
                        "change": -0.1,
                    },
                    "FED_FUNDS_RATE": {
                        "latest": {"date": "2026-09-01", "value": 3.0},
                        "change": 0.0,
                    },
                },
            }

        with patch.object(decision_engine, "utc_now", return_value=now):
            fresh_score, fresh_note = decision_engine.macro_score(
                snapshot("2026-08-31")
            )
            stale_score, stale_note = decision_engine.macro_score(
                snapshot("2026-08-19")
            )

        self.assertEqual(fresh_score, -0.9)
        self.assertIsNone(fresh_note)
        self.assertEqual(stale_score, 0.0)
        self.assertIn("neutralized", stale_note or "")

    def test_news_article_freshness(self) -> None:
        now = datetime(2026, 9, 3, 12, 0, tzinfo=timezone.utc)
        self.assertTrue(
            news_agent.article_is_recent(
                "Tue, 01 Sep 2026 12:00:00 GMT", now=now
            )
        )
        self.assertFalse(
            news_agent.article_is_recent(
                "Tue, 01 Sep 2026 11:59:59 GMT", now=now
            )
        )
        self.assertFalse(news_agent.article_is_recent(None, now=now))

    def test_ai_news_errors_are_not_cached(self) -> None:
        digest = "same-headlines"
        failed = {
            "headline_hashes": {"GOLD": digest},
            "ai_news": {
                "GOLD": ai_news_agent.neutral_result(
                    "OpenAI request failed: AuthenticationError (status 401)."
                )
            },
        }
        self.assertIsNone(
            ai_news_agent.reusable_previous_result(failed, "GOLD", digest)
        )

        successful_result = ai_news_agent.normalize_result(
            {
                "bias": "NEUTRAL",
                "score": 0.08,
                "confidence": 35,
                "reason": "Mixed headlines.",
            }
        )
        successful = {
            "headline_hashes": {"GOLD": digest},
            "ai_news": {"GOLD": successful_result},
        }
        self.assertEqual(
            ai_news_agent.reusable_previous_result(
                successful, "GOLD", digest
            ),
            successful_result,
        )

    def test_approved_config(self) -> None:
        self.assertEqual(config.ACTIVE_ASSETS, ["GOLD"])
        self.assertEqual(config.GOLD_INSTRUMENT_ID, 18)
        self.assertFalse(config.REAL_TRADING_ENABLED)
        self.assertIsInstance(config.DEMO_EXECUTION_ENABLED, bool)
        self.assertEqual(config.POSITION_CHECK_INTERVAL_SECONDS, 2)
        self.assertEqual(config.ANALYSIS_INTERVAL_SECONDS, 60)
        self.assertEqual(config.MIN_SIGNAL_STRENGTH, 50.0)
        self.assertEqual(config.EARLY_PROFIT_ARM_USD, 0.50)
        self.assertEqual(config.EARLY_PROFIT_FLOOR_USD, 0.25)
        self.assertEqual(config.SECOND_PROFIT_ARM_USD, 0.75)
        self.assertEqual(config.SECOND_PROFIT_FLOOR_USD, 0.50)
        self.assertEqual(config.TAKE_PROFIT_USD, 0.99)
        self.assertEqual(
            (config.TECHNICAL_WEIGHT, config.MACRO_WEIGHT, config.NEWS_WEIGHT),
            (0.65, 0.20, 0.15),
        )
        self.assertEqual(config.MAX_OPEN_POSITIONS, 15)

    def test_real_order_eligibility_accepts_only_standard_gold_profile(self) -> None:
        payload = {
            "eligibilities": [
                {
                    "instrumentId": 18,
                    "symbol": "GOLD",
                    "allowOpenPosition": True,
                    "leverageConfigs": [
                        {
                            "settlementType": "cfd",
                            "direction": direction,
                            "leverageValues": [1, 2, 5, 10, 20],
                            "isPotential": False,
                            "minPositionAmount": 25.0,
                        }
                        for direction in ("long", "short")
                    ],
                }
            ]
        }
        for direction in ("BUY", "SELL"):
            allowed, reason = demo_executor.validate_real_order_eligibility(
                payload,
                instrument_id=18,
                direction=direction,
                leverage=20,
                amount=50.0,
            )
            self.assertTrue(allowed, reason)

        payload["eligibilities"][0]["allowOpenPosition"] = False
        allowed, _ = demo_executor.validate_real_order_eligibility(
            payload,
            instrument_id=18,
            direction="BUY",
            leverage=20,
            amount=50.0,
        )
        self.assertFalse(allowed)

    def test_real_order_rechecks_eligibility_before_creating_pending_lock(self) -> None:
        class IneligibleResponse:
            status_code = 200

            @staticmethod
            def json():
                return {
                    "eligibilities": [
                        {
                            "instrumentId": 18,
                            "symbol": "GOLD",
                            "allowOpenPosition": False,
                            "leverageConfigs": [],
                        }
                    ]
                }

        now = datetime.now(timezone.utc)
        rate = {
            "date": now.isoformat(),
            "bid": 4430.0,
            "ask": 4430.2,
        }
        with tempfile.TemporaryDirectory() as directory, patch.object(
            demo_executor, "ENVIRONMENT", types.SimpleNamespace(mode="REAL")
        ), patch.object(
            demo_executor, "ORDER_STATE_FILE", Path(directory) / "real_order_state.json"
        ) as state_path, patch.object(
            demo_executor, "get_live_rate", return_value=rate
        ), patch.object(
            demo_executor, "assess_market_gap", return_value=(True, "clear")
        ), patch.object(
            demo_executor.requests, "post", return_value=IneligibleResponse()
        ) as post_mock:
            result = demo_executor.send_demo_order(
                asset="GOLD",
                direction="BUY",
                snapshot={"decision_id": "test", "updated_at": now.isoformat()},
                decision_data={},
                amount=50.0,
                confidence=60.0,
            )
            self.assertIsNone(result)
            self.assertEqual(post_mock.call_count, 1)
            self.assertFalse(state_path.exists())

    def test_real_order_uses_gold_18_and_explicit_cfd(self) -> None:
        class FakeResponse:
            def __init__(self, payload: dict, *, ok: bool = True):
                self.status_code = 200
                self.ok = ok
                self._payload = payload
                self.text = json.dumps(payload)

            def json(self):
                return self._payload

        eligibility = FakeResponse(
            {
                "eligibilities": [
                    {
                        "instrumentId": 18,
                        "symbol": "GOLD",
                        "allowOpenPosition": True,
                        "leverageConfigs": [
                            {
                                "settlementType": "cfd",
                                "direction": "long",
                                "leverageValues": [20],
                                "isPotential": False,
                                "minPositionAmount": 25.0,
                            }
                        ],
                    }
                ]
            }
        )
        accepted = FakeResponse({"orderId": 12345})
        now = datetime.now(timezone.utc)
        rate = {
            "date": now.isoformat(),
            "bid": 4430.0,
            "ask": 4430.2,
        }
        with tempfile.TemporaryDirectory() as directory, patch.object(
            demo_executor, "ENVIRONMENT", types.SimpleNamespace(mode="REAL")
        ), patch.object(
            demo_executor, "ORDER_STATE_FILE", Path(directory) / "real_order_state.json"
        ), patch.object(
            demo_executor, "ORDER_URL", "https://orders.example.invalid"
        ), patch.object(
            demo_executor, "get_live_rate", return_value=rate
        ), patch.object(
            demo_executor, "assess_market_gap", return_value=(True, "clear")
        ), patch.object(
            demo_executor.requests, "post", side_effect=[eligibility, accepted]
        ) as post_mock:
            result = demo_executor.send_demo_order(
                asset="GOLD",
                direction="BUY",
                snapshot={"decision_id": "test", "updated_at": now.isoformat()},
                decision_data={},
                amount=50.0,
                confidence=60.0,
            )
            self.assertEqual(result, 12345)
            order_body = post_mock.call_args_list[1].kwargs["json"]
            self.assertEqual(order_body["instrumentId"], 18)
            self.assertEqual(order_body["settlementType"], "cfd")
            self.assertEqual(order_body["leverage"], 20)

    def test_instrument_change_resets_technical_history_and_blocks_old_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            history_path = Path(directory) / "technical_candle_history.json"
            history_path.write_text(
                json.dumps(
                    {
                        "version": 2,
                        "asset": "GOLD",
                        "instrument_id": 559,
                        "interval": "OneMinute",
                        "candles": [{"timestamp": "2026-09-07T00:00:00+00:00"}],
                    }
                ),
                encoding="utf-8",
            )
            with patch.object(technical_agent, "HISTORY_FILE", history_path):
                history = technical_agent.load_history()
            self.assertEqual(history["instrument_id"], 18)
            self.assertEqual(history["candles"], [])

        technical = decision_engine.technical_data(
            {
                "GOLD": {
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                    "instrument_id": 559,
                    "data_quality_ok": True,
                    "signal": "BUY",
                    "score": 4,
                }
            }
        )
        self.assertIn("different instrument", technical["data_block_reason"] or "")

    def test_dynamic_margin(self) -> None:
        for confidence, expected in (
            (40, 100), (50, 100), (60, 120),
            (73.4, 146.8), (100, 200), (120, 200)
        ):
            self.assertEqual(trade_amount_from_confidence(confidence), expected)

    def test_dynamic_loss_is_always_negative(self) -> None:
        expected = {
            100: -0.99, 120: -1.03, 140: -1.07,
            160: -1.12, 180: -1.16, 200: -1.20,
        }
        for amount, loss in expected.items():
            self.assertEqual(max_loss_usd_from_amount(amount), loss)

    def test_soft_stop_sign_regression(self) -> None:
        self.assertFalse(should_soft_stop(-0.12, -0.99))
        self.assertFalse(should_soft_stop(-0.98, -0.99))
        self.assertTrue(should_soft_stop(-0.99, -0.99))
        self.assertTrue(should_soft_stop(-1.21, -1.20))
        with self.assertRaises(ValueError):
            should_soft_stop(-0.12, 0.99)

    def test_fixed_take_profit(self) -> None:
        self.assertFalse(should_take_profit(0.99))
        self.assertFalse(should_take_profit(2.00))
        self.assertFalse(should_take_profit(1000.00))

    def test_position_manager_does_not_immediately_close_small_loss(self) -> None:
        portfolio = {
            "positions": [
                {
                    "positionId": 1,
                    "instrumentId": config.GOLD_INSTRUMENT_ID,
                    "isBuy": True,
                    "openRate": 2500.0,
                    "units": 0.4,
                    "amount": 50.0,
                    "leverage": 20,
                    "stopLossRate": 2496.88,
                }
            ]
        }

        for pnl, expected_close_count in ((-0.12, 0), (-0.99, 1)):
            with self.subTest(pnl=pnl), tempfile.TemporaryDirectory() as directory:
                previous_cwd = Path.cwd()
                os.chdir(directory)
                try:
                    atomic_write_json(
                        "agent_positions.json",
                        {
                            "positions": {
                                "1": {
                                    "positionId": 1,
                                    "asset": "GOLD",
                                    "direction": "BUY",
                                    "margin": 50.0,
                                    "managedByAgent": True,
                                    "status": "OPEN",
                                }
                            }
                        },
                    )

                    def fake_get_json(url: str):
                        if url == position_manager.PORTFOLIO_URL:
                            return 200, portfolio, ""
                        return 200, {
                            "positions": [
                                {"positionId": 1, "unrealizedPnL": {"pnL": pnl}}
                            ]
                        }, ""

                    with patch.object(position_manager, "get_json", side_effect=fake_get_json), patch.object(
                        position_manager,
                        "close_demo_position",
                        return_value=(True, 200, {"ok": True}),
                    ) as close_mock:
                        self.assertEqual(position_manager._main_locked(), 0)
                        self.assertEqual(close_mock.call_count, expected_close_count)
                finally:
                    os.chdir(previous_cwd)

    def test_profit_lock_ladder(self) -> None:
        cases = {
            0.49: None,
            0.50: 0.25,
            0.74: 0.25,
            0.75: 0.50,
            0.99: 0.50,
            1.00: 0.75,
            2.00: 1.75,
            10.00: 9.75,
            10.25: 10.00,
            25.00: 24.75,
        }
        for peak, floor in cases.items():
            self.assertEqual(calculate_profit_floor(peak), floor)

    def test_hard_stop_direction(self) -> None:
        buy_stop = calculate_hard_stop("BUY", 2500.0, 50.0, 20, -0.99)
        sell_stop = calculate_hard_stop("SELL", 2500.0, 50.0, 20, -0.99)
        self.assertLess(buy_stop, 2500.0)
        self.assertGreater(sell_stop, 2500.0)

    def test_technical_veto(self) -> None:
        self.assertEqual(apply_technical_veto("BUY", 50, "BUY")[0], "BUY")
        self.assertEqual(apply_technical_veto("BUY", 99, "SELL")[0], "WAIT")
        self.assertEqual(apply_technical_veto("SELL", 59.9, "WAIT")[0], "WAIT")
        self.assertEqual(apply_technical_veto("SELL", 60, "WAIT")[0], "SELL")

    def test_entry_counts(self) -> None:
        self.assertEqual(entry_limit_for_confidence(50), 1)
        self.assertEqual(entry_limit_for_confidence(79.99), 1)
        self.assertEqual(entry_limit_for_confidence(80), 2)
        self.assertEqual(entry_limit_for_confidence(100), 2)

    def test_rolling_minute_guard_one_or_two(self) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with tempfile.TemporaryDirectory() as directory:
            previous_cwd = Path.cwd()
            os.chdir(directory)
            try:
                atomic_write_json(
                    "agent_positions.json",
                    {
                        "positions": {
                            "1": {
                                "asset": "GOLD",
                                "direction": "BUY",
                                "managedByAgent": True,
                                "status": "OPEN",
                                "registeredAtUTC": now,
                            }
                        }
                    },
                )
                # This unit test verifies only the rolling-minute allowance.
                # Dashboard startup intentionally runs preflight while operator
                # entries are paused, so isolate that independent safety gate.
                with patch.object(
                    trade_guard,
                    "operator_entry_allowed",
                    return_value=(True, "test operator control clear"),
                ), patch.object(
                    trade_guard, "get_available_cash", return_value=10000.0
                ):
                    self.assertFalse(
                        trade_guard.can_open_new_trade("GOLD", 140, "BUY", 70)[0]
                    )
                    self.assertTrue(
                        trade_guard.can_open_new_trade("GOLD", 160, "BUY", 80)[0]
                    )
            finally:
                os.chdir(previous_cwd)

    def test_pre_post_pending_lock_survives_timeout(self) -> None:
        now = datetime.now(timezone.utc)
        rate = {"date": now.isoformat(), "bid": 2500.0, "ask": 2500.5}
        snapshot = {"updated_at": now.isoformat(), "decision_id": "d1"}
        decision = {"decision": "SELL", "final_score": -0.80}
        with tempfile.TemporaryDirectory() as directory:
            previous_cwd = Path.cwd()
            os.chdir(directory)
            try:
                with patch.object(demo_executor, "get_live_rate", return_value=rate), patch.object(
                    demo_executor.requests,
                    "post",
                    side_effect=demo_executor.requests.RequestException("timeout"),
                ):
                    order_id = demo_executor.send_demo_order(
                        asset="GOLD",
                        direction="SELL",
                        snapshot=snapshot,
                        decision_data=decision,
                        amount=160.0,
                        confidence=80.0,
                    )
                self.assertIsNone(order_id)
                state = load_json("demo_order_state.json", {})
                self.assertTrue(state["pending"])
                self.assertTrue(state["submissionUncertain"])
                self.assertEqual(state["maxLossUsd"], -1.12)
                self.assertGreater(state["stopLossRate"], rate["bid"])
            finally:
                os.chdir(previous_cwd)

    def test_http_server_error_keeps_pending_lock(self) -> None:
        class FakeResponse:
            status_code = 500
            ok = False
            text = "server error"

            @staticmethod
            def json():
                return {}

        now = datetime.now(timezone.utc)
        rate = {"date": now.isoformat(), "bid": 2500.0, "ask": 2500.5}
        with tempfile.TemporaryDirectory() as directory:
            previous_cwd = Path.cwd()
            os.chdir(directory)
            try:
                with patch.object(demo_executor, "get_live_rate", return_value=rate), patch.object(
                    demo_executor.requests, "post", return_value=FakeResponse()
                ):
                    self.assertIsNone(
                        demo_executor.send_demo_order(
                            asset="GOLD",
                            direction="BUY",
                            snapshot={"updated_at": now.isoformat(), "decision_id": "d2"},
                            decision_data={"decision": "BUY", "final_score": 0.8},
                            amount=80.0,
                            confidence=80.0,
                        )
                    )
                state = load_json("demo_order_state.json", {})
                self.assertTrue(state["pending"])
                self.assertTrue(state["submissionUncertain"])
                self.assertEqual(state["status"], "SUBMISSION_HTTP_UNCERTAIN")
                self.assertTrue(state["requestId"])
            finally:
                os.chdir(previous_cwd)

    def test_real_746_uses_reference_id_and_keeps_lock(self) -> None:
        class FakeResponse:
            status_code = 200
            text = "{}"

            @staticmethod
            def json():
                return {
                    "status": {
                        "id": 4,
                        "name": "Rejected",
                        "errorCode": 746,
                        "errorMessage": "opening position is disallowed",
                    },
                    "positionExecutions": [],
                }

        with tempfile.TemporaryDirectory() as directory:
            state_file = Path(directory) / "real_order_state.json"
            atomic_write_json(
                state_file,
                {
                    "pending": True,
                    "submissionUncertain": True,
                    "orderId": None,
                    "requestId": "reference-123",
                    "asset": "GOLD",
                },
            )
            with patch.object(check_demo_status, "STATE_FILE", state_file), patch.object(
                check_demo_status, "ENVIRONMENT", types.SimpleNamespace(mode="REAL")
            ), patch.object(
                check_demo_status.requests, "get", return_value=FakeResponse()
            ) as lookup:
                check_demo_status.main()
            self.assertEqual(
                lookup.call_args.kwargs["params"], {"referenceId": "reference-123"}
            )
            state = load_json(state_file, {})
            self.assertTrue(state["pending"])
            self.assertTrue(state["submissionUncertain"])
            self.assertTrue(state["safetyBlock"])
            self.assertEqual(state["status"], "BROKER_UI_CONFIRMATION_REQUIRED")

    def test_executor_sends_one_or_two_by_score(self) -> None:
        for confidence, expected in ((70.0, 1), (80.0, 2)):
            with self.subTest(confidence=confidence), tempfile.TemporaryDirectory() as directory:
                previous_cwd = Path.cwd()
                os.chdir(directory)
                try:
                    score = confidence / 100.0
                    snapshot = {
                        "updated_at": datetime.now(timezone.utc).isoformat(),
                        "decision_id": f"decision-{confidence}",
                        "decisions": {
                            "GOLD": {
                                "decision": "BUY",
                                "entry_eligible": True,
                                "final_score": score,
                                "technical_signal": "BUY",
                            }
                        },
                    }
                    atomic_write_json("decision_snapshot.json", snapshot)
                    serial = {"value": 0}

                    def register_fill() -> None:
                        serial["value"] += 1
                        atomic_write_json(
                            "demo_order_state.json",
                            {
                                "pending": False,
                                "status": "FILLED",
                                "positionExecutions": [
                                    {"positionId": serial["value"]}
                                ],
                            },
                        )

                    with patch.object(
                        demo_executor, "DEMO_EXECUTION_ENABLED", True
                    ), patch.object(
                        demo_executor, "API_KEY", "test"
                    ), patch.object(
                        demo_executor, "USER_KEY", "test"
                    ), patch.object(
                        demo_executor, "can_open_new_trade", return_value=(True, "ok")
                    ), patch.object(
                        demo_executor, "send_demo_order", return_value=123
                    ) as send_mock, patch(
                        "check_demo_status.main", side_effect=register_fill
                    ):
                        self.assertEqual(demo_executor._main_locked(), 0)
                        self.assertEqual(send_mock.call_count, expected)
                finally:
                    os.chdir(previous_cwd)

    def test_high_impact_event_blackout_and_forced_exit(self) -> None:
        event_time = datetime(2026, 9, 4, 12, 30, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            schedule_file = Path(directory) / "events.json"
            atomic_write_json(
                schedule_file,
                {
                    "coverageThroughUTC": "2026-12-31T23:59:59+00:00",
                    "events": [
                        {
                            "name": "US Employment Situation (NFP)",
                            "timestampUTC": event_time.isoformat(),
                        }
                    ],
                },
            )
            before_window = event_risk_guard.event_risk_status(
                now=event_time - timedelta(minutes=31), schedule_file=schedule_file
            )
            blocked = event_risk_guard.event_risk_status(
                now=event_time - timedelta(minutes=10), schedule_file=schedule_file
            )
            forced = event_risk_guard.event_risk_status(
                now=event_time - timedelta(minutes=4), schedule_file=schedule_file
            )
            incident = event_risk_guard.event_risk_status(
                now=datetime(2026, 9, 4, 12, 28, 54, tzinfo=timezone.utc),
                schedule_file=schedule_file,
            )
            after = event_risk_guard.event_risk_status(
                now=event_time + timedelta(minutes=20), schedule_file=schedule_file
            )
            self.assertFalse(before_window["entryBlocked"])
            self.assertTrue(blocked["entryBlocked"])
            self.assertFalse(blocked["forceExit"])
            self.assertTrue(forced["entryBlocked"])
            self.assertTrue(forced["forceExit"])
            self.assertTrue(incident["entryBlocked"])
            self.assertTrue(incident["forceExit"])
            self.assertTrue(after["forceExit"])

    def test_event_calendar_missing_or_expired_fails_closed(self) -> None:
        now = datetime(2027, 1, 1, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            missing = Path(directory) / "missing.json"
            self.assertTrue(
                event_risk_guard.event_risk_status(
                    now=now, schedule_file=missing
                )["entryBlocked"]
            )
            expired = Path(directory) / "expired.json"
            atomic_write_json(
                expired,
                {
                    "coverageThroughUTC": "2026-12-31T23:59:59+00:00",
                    "events": [],
                },
            )
            result = event_risk_guard.event_risk_status(
                now=now, schedule_file=expired
            )
            self.assertTrue(result["entryBlocked"])
            self.assertIn("EXPIRED", result["reason"])

    def test_market_gap_arms_fifteen_minute_cooldown(self) -> None:
        now = datetime(2026, 9, 4, 12, 29, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            state_file = Path(directory) / "market_state.json"
            first = {
                "date": now.isoformat(),
                "bid": 4472.0,
                "ask": 4472.2,
            }
            after_gap = {
                "date": (now + timedelta(seconds=60)).isoformat(),
                "bid": 4406.0,
                "ask": 4406.2,
            }
            self.assertTrue(
                market_gap_guard.assess_market_gap(
                    first, now=now, state_file=state_file
                )[0]
            )
            allowed, reason = market_gap_guard.assess_market_gap(
                after_gap, now=now + timedelta(seconds=60), state_file=state_file
            )
            self.assertFalse(allowed)
            self.assertIn("PRICE GAP DETECTED", reason)
            allowed, reason = market_gap_guard.assess_market_gap(
                after_gap, now=now + timedelta(seconds=61), state_file=state_file
            )
            self.assertFalse(allowed)
            self.assertIn("COOLDOWN", reason)

    def test_catastrophic_loss_trips_persistent_circuit(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state_file = Path(directory) / "risk_state.json"
            history = [
                {
                    "positionId": 3594691977,
                    "margin": 72.96,
                    "finalPnL": -21.54,
                    "closeTimestamp": "2026-09-04T12:33:39+00:00",
                }
            ]
            state = risk_circuit_breaker.evaluate_history_and_trip(
                history, state_file=state_file
            )
            self.assertTrue(state["tripped"])
            self.assertEqual(state["details"]["positionId"], 3594691977)
            self.assertTrue(
                risk_circuit_breaker.load_circuit_state(state_file)["tripped"]
            )

    def test_broker_stop_directional_verification(self) -> None:
        self.assertTrue(
            check_demo_status.broker_stop_is_verified("BUY", 2496.0, 2496.0)
        )
        self.assertTrue(
            check_demo_status.broker_stop_is_verified("BUY", 2496.0, 2496.1)
        )
        self.assertFalse(
            check_demo_status.broker_stop_is_verified("BUY", 2496.0, 2495.0)
        )
        self.assertTrue(
            check_demo_status.broker_stop_is_verified("SELL", 2504.0, 2504.0)
        )
        self.assertFalse(
            check_demo_status.broker_stop_is_verified("SELL", 2504.0, 2505.0)
        )

    def test_missing_broker_stop_trips_and_emergency_closes(self) -> None:
        class FakeResponse:
            status_code = 200
            text = "{}"

            @staticmethod
            def json():
                return {
                    "status": {"name": "Filled"},
                    "transaction": "buy",
                    "asset": {
                        "symbol": "GOLD",
                        "instrumentId": config.GOLD_INSTRUMENT_ID,
                        "leverage": 20,
                        "side": "long",
                    },
                    "positionExecutions": [
                        {
                            "positionId": 9,
                            "marginAccountCurrency": 50.0,
                            "stopLossRate": None,
                            "openingData": {
                                "executionTime": "2026-09-04T12:00:00Z"
                            },
                        }
                    ],
                }

        with tempfile.TemporaryDirectory() as directory:
            previous_cwd = Path.cwd()
            os.chdir(directory)
            try:
                atomic_write_json(
                    "demo_order_state.json",
                    {
                        "pending": True,
                        "orderId": 123,
                        "asset": "GOLD",
                        "direction": "BUY",
                        "amount": 50.0,
                        "leverage": 20,
                        "stopLossRate": 2496.0,
                    },
                )
                with patch.object(
                    check_demo_status.requests, "get", return_value=FakeResponse()
                ), patch.object(
                    check_demo_status,
                    "close_demo_position",
                    return_value=(True, 200, {"ok": True}),
                ) as close_mock:
                    check_demo_status.main()
                state = load_json("demo_order_state.json", {})
                self.assertTrue(state["safetyBlock"])
                self.assertFalse(state["stopVerified"])
                self.assertTrue(load_json("risk_circuit_state.json", {})["tripped"])
                self.assertEqual(close_mock.call_count, 1)
            finally:
                os.chdir(previous_cwd)

    def test_position_manager_force_exits_before_event(self) -> None:
        portfolio = {
            "positions": [
                {
                    "positionId": 1,
                    "instrumentId": config.GOLD_INSTRUMENT_ID,
                    "isBuy": True,
                    "openRate": 2500.0,
                    "units": 0.4,
                    "stopLossRate": 2496.88,
                }
            ]
        }
        pnl = {"positions": [{"positionId": 1, "pnl": -0.1}]}
        with tempfile.TemporaryDirectory() as directory:
            previous_cwd = Path.cwd()
            os.chdir(directory)
            try:
                atomic_write_json(
                    "agent_positions.json",
                    {
                        "positions": {
                            "1": {
                                "positionId": 1,
                                "asset": "GOLD",
                                "direction": "BUY",
                                "margin": 50.0,
                                "managedByAgent": True,
                                "status": "OPEN",
                            }
                        }
                    },
                )

                def fake_get_json(url: str):
                    if url == position_manager.PORTFOLIO_URL:
                        return 200, portfolio, ""
                    return 200, pnl, ""

                with patch.object(
                    position_manager, "get_json", side_effect=fake_get_json
                ), patch.object(
                    position_manager,
                    "event_risk_status",
                    return_value={
                        "entryBlocked": True,
                        "forceExit": True,
                        "reason": "HIGH-IMPACT EVENT",
                    },
                ), patch.object(
                    position_manager,
                    "close_demo_position",
                    return_value=(True, 200, {"ok": True}),
                ) as close_mock:
                    self.assertEqual(position_manager._main_locked(), 0)
                self.assertEqual(close_mock.call_count, 1)
                state = load_json("position_trailing_state.json", {})
                self.assertEqual(state["1"]["closeReason"], "HIGH_IMPACT_EVENT_EXIT")
            finally:
                os.chdir(previous_cwd)

    def test_reversal_closes_profit_and_loss(self) -> None:
        for pnl in (-20.0, -0.01, 0.0, 15.0):
            allowed, _ = should_close_for_reversal(
                position_direction="BUY",
                decision="SELL",
                final_score=-0.80,
                current_pnl=pnl,
            )
            self.assertTrue(allowed)
        self.assertFalse(
            should_close_for_reversal(
                position_direction="BUY", decision="SELL", final_score=-0.799
            )[0]
        )
        self.assertFalse(
            should_close_for_reversal(
                position_direction="BUY", decision="BUY", final_score=0.99
            )[0]
        )

    def test_reversal_runtime_closes_two_opposite_positions(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            previous_cwd = Path.cwd()
            os.chdir(directory)
            try:
                atomic_write_json(
                    "decision_snapshot.json",
                    {
                        "updated_at": datetime.now(timezone.utc).isoformat(),
                        "decisions": {
                            "GOLD": {"decision": "SELL", "final_score": -0.80}
                        },
                    },
                )
                atomic_write_json(
                    "agent_positions.json",
                    {
                        "positions": {
                            str(position_id): {
                                "positionId": position_id,
                                "asset": "GOLD",
                                "direction": "BUY",
                                "managedByAgent": True,
                                "status": "OPEN",
                            }
                            for position_id in (1, 2)
                        }
                    },
                )
                portfolio = {
                    "positions": [
                        {
                            "positionId": position_id,
                            "instrumentId": config.GOLD_INSTRUMENT_ID,
                            "isBuy": True,
                        }
                        for position_id in (1, 2)
                    ]
                }
                pnl = {
                    "positions": [
                        {"positionId": 1, "unrealizedPnL": {"pnL": 1.0}},
                        {"positionId": 2, "unrealizedPnL": {"pnL": -1.0}},
                    ]
                }

                def fake_get_json(url: str):
                    if url == reversal_exit_manager.PORTFOLIO_URL:
                        return 200, portfolio, ""
                    return 200, pnl, ""

                with patch.object(
                    reversal_exit_manager, "get_json", side_effect=fake_get_json
                ), patch.object(
                    reversal_exit_manager,
                    "close_demo_position",
                    return_value=(True, 200, {"ok": True}),
                ) as close_mock:
                    self.assertEqual(reversal_exit_manager._main_locked(), 0)
                    self.assertEqual(close_mock.call_count, 2)
            finally:
                os.chdir(previous_cwd)

    def test_fresh_price_and_decision(self) -> None:
        now = datetime.now(timezone.utc)
        rate = {"date": (now - timedelta(seconds=5)).isoformat(), "bid": 2500, "ask": 2501}
        self.assertTrue(validate_entry_rate(rate, now=now)[0])
        stale_rate = dict(rate, date=(now - timedelta(seconds=31)).isoformat())
        self.assertFalse(validate_entry_rate(stale_rate, now=now)[0])
        self.assertTrue(validate_decision_snapshot({"updated_at": now.isoformat()}, now=now)[0])
        self.assertFalse(
            validate_decision_snapshot(
                {"updated_at": (now - timedelta(seconds=71)).isoformat()}, now=now
            )[0]
        )

    def test_missing_position_grace(self) -> None:
        self.assertFalse(missing_position_confirmed(100, 299.9))
        self.assertFalse(missing_position_confirmed(2, 1000))
        self.assertTrue(missing_position_confirmed(3, 300))

    def test_atomic_json(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            payload = {"positions": {"1": {"pnl": -1.25}}, "valid": True}
            atomic_write_json(path, payload)
            self.assertEqual(load_json(path, {}), payload)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), payload)
            self.assertEqual(list(Path(directory).glob("*.tmp")), [])

    def test_corrupt_json_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            path.write_text("{broken", encoding="utf-8")
            with self.assertRaises(JsonReadError):
                load_json(path, {})

    def test_single_process_lock(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            lock_path = Path(directory) / "runner.lock"
            with exclusive_file_lock(lock_path, blocking=False):
                with self.assertRaises(BlockingIOError):
                    with exclusive_file_lock(lock_path, blocking=False):
                        pass

    def test_score_threshold(self) -> None:
        self.assertEqual(direction_from_score(0.50), "BUY")
        self.assertEqual(direction_from_score(-0.50), "SELL")
        self.assertEqual(direction_from_score(0.499), "WAIT")


if __name__ == "__main__":
    unittest.main(verbosity=2)
