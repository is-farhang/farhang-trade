"""Offline regression tests for fail-closed Real entry validation."""
import json
import math
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from real_trading_guard import authorization_status, real_entry_allowed


class RealGuardValidationTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "auth.json"
        self.now = datetime(2026, 9, 4, 12, tzinfo=timezone.utc)
        self.write_auth(True)

    def write_auth(self, armed):
        self.path.write_text(json.dumps({
            "armed": armed,
            "expiresAtUTC": (self.now + timedelta(hours=1)).isoformat(),
        }))

    def entry(self, **overrides):
        values = dict(amount=1, open_positions=0, history=[],
                      now=self.now, authorization_file=self.path)
        values.update(overrides)
        return real_entry_allowed(**values)

    def test_valid_entry(self):
        self.assertTrue(self.entry()[0])

    def test_reject_non_boolean_authorization(self):
        for value in ("false", "true", 1, [], {}, None, False):
            with self.subTest(value=value):
                self.write_auth(value)
                self.assertFalse(authorization_status(
                    now=self.now, authorization_file=self.path)["armed"])
                self.assertFalse(self.entry()[0])

    def test_reject_invalid_amount(self):
        for value in (0, -1, True, False, None, "", "bad", math.nan, math.inf, -math.inf):
            with self.subTest(value=value):
                self.assertEqual(self.entry(amount=value), (False, "Invalid real order amount"))

    def test_reject_invalid_count(self):
        for value in (-1, 0.5, True, False, None, "bad", math.nan, math.inf, -math.inf):
            with self.subTest(value=value):
                self.assertEqual(self.entry(open_positions=value), (False, "Invalid open position count"))

    def test_reject_malformed_history(self):
        for value in (None, {}, [None], [{}], [{"closeTimestamp": "bad"}]):
            with self.subTest(value=value):
                self.assertFalse(self.entry(history=value)[0])

    def test_reject_invalid_realized_pnl(self):
        for value in (None, "bad", True, math.nan, math.inf, -math.inf):
            with self.subTest(value=value):
                self.assertEqual(self.entry(history=[
                    {"closeTimestamp": self.now.isoformat(), "finalPnL": value}
                ]), (False, "Invalid real trading history PnL"))

    def test_valid_history_respects_daily_loss_cap(self):
        self.assertTrue(self.entry(history=[
            {"closeTimestamp": self.now.isoformat(), "finalPnL": 1}
        ])[0])
        self.assertFalse(self.entry(history=[
            {"closeTimestamp": self.now.isoformat(), "finalPnL": -1000000}
        ])[0])
