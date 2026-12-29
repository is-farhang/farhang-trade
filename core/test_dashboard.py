"""Offline safety tests for the local full-control dashboard."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

# Unit tests must never inherit the live operator mode from operator_settings.json.
os.environ["AGENT_IGNORE_OPERATOR_SETTINGS"] = "1"

import dashboard_server
import dashboard_control
from dashboard_data import build_dashboard_snapshot
from operator_settings import (
    SAFE_DEFAULTS,
    SettingsValidationError,
    load_operator_settings,
    save_operator_settings,
    validate_settings,
)
from runtime_control import operator_entry_allowed, set_entries_paused
from real_trading_guard import (
    arm_real_authorization,
    authorization_status,
    real_entry_allowed,
    realized_loss_today,
)
from trading_environment import get_trading_environment
from trading_credentials import credentials_for_mode


class DashboardSafetyTests(unittest.TestCase):
    def test_real_gold_eligibility_requires_both_directions(self) -> None:
        payload = {
            "eligibilities": [
                {
                    "instrumentId": dashboard_control.GOLD_INSTRUMENT_ID,
                    "allowOpenPosition": True,
                    "leverageConfigs": [
                        {
                            "settlementType": "CFD",
                            "direction": direction,
                            "leverageValues": [1, 10, 20],
                            "minPositionAmount": 50,
                        }
                        for direction in ("LONG", "SHORT")
                    ],
                }
            ]
        }
        result = dashboard_control._validate_real_gold_eligibility(
            payload, max_trade_usd=50
        )
        self.assertEqual(set(result["directions"]), {"LONG", "SHORT"})
        payload["eligibilities"][0]["leverageConfigs"].pop()
        with self.assertRaises(dashboard_control.ControlError):
            dashboard_control._validate_real_gold_eligibility(
                payload, max_trade_usd=50
            )

    def test_snapshot_is_json_and_secret_free(self) -> None:
        encoded = json.dumps(build_dashboard_snapshot(), allow_nan=False)
        self.assertNotIn("ETORO_API_KEY", encoded)
        self.assertNotIn("ETORO_USER_KEY", encoded)
        self.assertNotIn("ETORO_REAL_USER_KEY", encoded)
        self.assertNotIn("ETORO_DEMO_USER_KEY", encoded)
        self.assertNotIn("OPENAI_API_KEY", encoded)
        self.assertFalse(json.loads(encoded)["mode"]["realTrading"])

    def test_operator_pause_round_trip_and_corruption_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "runtime.json"
            set_entries_paused(True, "test pause", path)
            self.assertEqual(operator_entry_allowed(path), (False, "OPERATOR PAUSE: test pause"))
            path.write_text("{broken", encoding="utf-8")
            allowed, reason = operator_entry_allowed(path)
            self.assertFalse(allowed)
            self.assertIn("unreadable", reason.lower())

    def test_settings_are_bounded_and_mode_is_explicit(self) -> None:
        values = dict(SAFE_DEFAULTS)
        values["MIN_SIGNAL_STRENGTH"] = 55
        self.assertEqual(validate_settings(values)["MIN_SIGNAL_STRENGTH"], 55.0)
        real = validate_settings({**values, "TRADING_MODE": "real"})
        self.assertEqual(real["TRADING_MODE"], "REAL")
        with self.assertRaises(SettingsValidationError):
            validate_settings({**values, "REAL_TRADING_ENABLED": True})
        with self.assertRaises(SettingsValidationError):
            validate_settings({**values, "TRADING_MODE": "LIVE"})
        with self.assertRaises(SettingsValidationError):
            validate_settings({**values, "TAKE_PROFIT_USD": 0.40})
        with self.assertRaises(SettingsValidationError):
            validate_settings({**values, "TECHNICAL_WEIGHT": 0.9})

    def test_settings_persist_atomically(self) -> None:
        with tempfile.TemporaryDirectory() as directory, patch.dict(
            os.environ, {"AGENT_IGNORE_OPERATOR_SETTINGS": "0"}
        ):
            path = Path(directory) / "settings.json"
            expected = {**SAFE_DEFAULTS, "MIN_SIGNAL_STRENGTH": 58.0}
            save_operator_settings(expected, path)
            self.assertEqual(load_operator_settings(path, strict=True), expected)

    def test_legacy_demo_setting_migrates_in_memory(self) -> None:
        with tempfile.TemporaryDirectory() as directory, patch.dict(
            os.environ, {"AGENT_IGNORE_OPERATOR_SETTINGS": "0"}
        ):
            path = Path(directory) / "settings.json"
            payload = dict(SAFE_DEFAULTS)
            payload.pop("TRADING_MODE")
            payload.pop("EXECUTION_ENABLED")
            payload["DEMO_EXECUTION_ENABLED"] = True
            path.write_text(json.dumps(payload), encoding="utf-8")
            loaded = load_operator_settings(path, strict=True)
            self.assertEqual(loaded["TRADING_MODE"], "DEMO")
            self.assertTrue(loaded["EXECUTION_ENABLED"])

    def test_demo_and_real_endpoints_and_state_are_isolated(self) -> None:
        demo = get_trading_environment("DEMO")
        real = get_trading_environment("REAL")
        self.assertEqual(demo.order_url.rsplit("/", 2)[-2:], ["demo", "orders"])
        self.assertTrue(real.order_url.endswith("/trading/execution/orders"))
        self.assertTrue(real.lookup_url.endswith("/trading/info/orders:lookup"))
        self.assertTrue(real.portfolio_url.endswith("/trading/info/portfolio"))
        self.assertTrue(real.pnl_url.endswith("/trading/info/real/pnl"))
        self.assertNotEqual(demo.registry_file, real.registry_file)
        self.assertNotEqual(demo.order_state_file, real.order_state_file)
        self.assertNotEqual(demo.history_file, real.history_file)
        self.assertNotEqual(demo.risk_state_file, real.risk_state_file)

    def test_demo_and_real_credentials_are_isolated(self) -> None:
        values = {
            "ETORO_API_KEY": "shared-public",
            "ETORO_USER_KEY": "legacy-demo-user",
            "ETORO_REAL_USER_KEY": "real-user",
        }
        with patch.dict(os.environ, values, clear=True):
            demo = credentials_for_mode("DEMO")
            real = credentials_for_mode("REAL")
            self.assertEqual(demo.user_key, "legacy-demo-user")
            self.assertEqual(real.user_key, "real-user")
            self.assertEqual(real.api_key, "shared-public")
        with patch.dict(
            os.environ,
            {"ETORO_API_KEY": "shared-public", "ETORO_USER_KEY": "legacy-demo-user"},
            clear=True,
        ):
            self.assertIsNone(credentials_for_mode("REAL").user_key)

    def test_real_authorization_expires_and_enforces_caps(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "auth.json"
            status = arm_real_authorization(preflight={"credentialsVerified": True}, authorization_file=path)
            self.assertTrue(status["armed"])
            after_expiry = datetime.now(timezone.utc) + timedelta(hours=25)
            self.assertFalse(authorization_status(now=after_expiry, authorization_file=path)["armed"])
            allowed, _ = real_entry_allowed(
                amount=float(SAFE_DEFAULTS["REAL_MAX_TRADE_USD"]),
                open_positions=0,
                history=[],
                authorization_file=path,
            )
            self.assertTrue(allowed)
            allowed, reason = real_entry_allowed(
                amount=float(SAFE_DEFAULTS["REAL_MAX_TRADE_USD"]) + 1.0,
                open_positions=0,
                history=[],
                authorization_file=path,
            )
            self.assertFalse(allowed)
            self.assertIn("exceeds", reason)

    def test_real_daily_loss_is_gross_and_utc_bounded(self) -> None:
        now = datetime(2026, 9, 4, 12, 0, tzinfo=timezone.utc)
        history = [
            {"finalPnL": -1.25, "closeTimestamp": "2026-09-04T09:00:00+00:00"},
            {"finalPnL": 2.00, "closeTimestamp": "2026-09-04T10:00:00+00:00"},
            {"finalPnL": -9.00, "closeTimestamp": "2026-09-03T10:00:00+00:00"},
        ]
        self.assertEqual(realized_loss_today(history, now=now), 1.25)

    def test_general_settings_cannot_switch_mode(self) -> None:
        with patch.object(dashboard_control, "_safe_state", return_value={}):
            with self.assertRaises(dashboard_control.ControlError):
                dashboard_control.apply_settings({"TRADING_MODE": "REAL"})

    def test_http_controls_require_token_and_confirmation(self) -> None:
        server = dashboard_server.build_server(0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            with urllib.request.urlopen(f"{base}/api/session", timeout=2) as response:
                token = json.load(response)["controlToken"]
            with patch.object(dashboard_server, "record_refusal"):
                request = urllib.request.Request(
                    f"{base}/api/control/start",
                    data=json.dumps({"confirmation": "wrong"}).encode(),
                    headers={"Content-Type": "application/json", "X-Dashboard-Token": token},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as caught:
                    urllib.request.urlopen(request, timeout=2)
                self.assertEqual(caught.exception.code, 409)

                no_token = urllib.request.Request(
                    f"{base}/api/control/pause",
                    data=b"{}",
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as caught:
                    urllib.request.urlopen(no_token, timeout=2)
                self.assertEqual(caught.exception.code, 409)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_http_pause_dispatches_only_after_local_checks(self) -> None:
        server = dashboard_server.build_server(0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            with urllib.request.urlopen(f"{base}/api/session", timeout=2) as response:
                token = json.load(response)["controlToken"]
            with patch.object(
                dashboard_server,
                "pause_entries",
                return_value={"entriesPaused": True, "reason": "test"},
            ) as mocked:
                request = urllib.request.Request(
                    f"{base}/api/control/pause",
                    data=json.dumps({"reason": "test"}).encode(),
                    headers={"Content-Type": "application/json", "X-Dashboard-Token": token},
                    method="POST",
                )
                with urllib.request.urlopen(request, timeout=2) as response:
                    payload = json.load(response)
                self.assertTrue(payload["ok"])
                mocked.assert_called_once_with("test")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_http_real_arm_requires_phrase_and_acknowledgement(self) -> None:
        server = dashboard_server.build_server(0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            with urllib.request.urlopen(f"{base}/api/session", timeout=2) as response:
                token = json.load(response)["controlToken"]
            headers = {"Content-Type": "application/json", "X-Dashboard-Token": token}
            with patch.object(dashboard_server, "arm_real_mode", return_value={"armed": True}) as mocked:
                request = urllib.request.Request(
                    f"{base}/api/mode/arm-real",
                    data=json.dumps({"confirmation": "ENABLE REAL GOLD", "acknowledgeRealMoneyRisk": False}).encode(),
                    headers=headers,
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as caught:
                    urllib.request.urlopen(request, timeout=2)
                self.assertEqual(caught.exception.code, 409)
                mocked.assert_not_called()

                request = urllib.request.Request(
                    f"{base}/api/mode/arm-real",
                    data=json.dumps({"confirmation": "ENABLE REAL GOLD", "acknowledgeRealMoneyRisk": True}).encode(),
                    headers=headers,
                    method="POST",
                )
                with urllib.request.urlopen(request, timeout=2) as response:
                    payload = json.load(response)
                self.assertTrue(payload["ok"])
                mocked.assert_called_once()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
