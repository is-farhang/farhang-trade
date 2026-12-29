from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

import farhang_trade_sync as sync


def candles(count: int = 600, step: float = 0.2) -> list[dict[str, float | str]]:
    started = datetime(2026, 9, 15, 0, 0, tzinfo=timezone.utc)
    rows: list[dict[str, float | str]] = []
    for index in range(count):
        close = 100.0 + index * step
        rows.append(
            {
                "timestamp": (started + timedelta(minutes=index)).isoformat(),
                "open": close - step,
                "high": close + 0.3,
                "low": close - 0.3,
                "close": close,
            }
        )
    return rows


class FarhangTradeSyncTests(unittest.TestCase):
    def test_derived_timeframes_use_real_completed_candles(self) -> None:
        rows = candles()
        for minutes in (2, 3, 5):
            point = sync.derived_timeframe(rows, minutes)
            self.assertGreaterEqual(len(point["sparkline"]), 2)
            self.assertTrue(point["source"].startswith("completed_"))
            self.assertIsNotNone(sync.parse_date(point["candleClosedAt"]))

    def test_long_term_point_keeps_broker_signal_and_real_chart(self) -> None:
        point = sync.long_term_point(
            {
                "status": "ok",
                "bias": "BULLISH",
                "score": 0.8,
                "strength": 80,
                "updated_at": "2026-09-20T19:45:00+00:00",
                "interval": "OneHour",
            },
            candles(),
            60,
        )
        self.assertEqual(point["signal"], "BUY")
        self.assertEqual(point["confidence"], 80)
        self.assertGreaterEqual(len(point["sparkline"]), 2)
        self.assertEqual(point["source"], "OneHour")
        self.assertIn("candleClosedAt", point)

    def test_up_and_down_series_change_signal_direction(self) -> None:
        up = sync.derived_timeframe(candles(step=0.2), 5)
        down = sync.derived_timeframe(candles(step=-0.05), 5)
        self.assertIn("BUY", up["signal"])
        self.assertIn("SELL", down["signal"])

    def test_gold_weekend_schedule(self) -> None:
        self.assertTrue(sync.gold_market_closed(datetime(2026, 9, 19, 12, tzinfo=timezone.utc)))
        self.assertTrue(sync.gold_market_closed(datetime(2026, 9, 20, 21, 59, tzinfo=timezone.utc)))
        self.assertFalse(sync.gold_market_closed(datetime(2026, 9, 20, 22, 1, tzinfo=timezone.utc)))
        self.assertTrue(sync.gold_market_closed(datetime(2026, 9, 18, 22, 1, tzinfo=timezone.utc)))

    def test_crypto_freshness_detects_live_and_stale_data(self) -> None:
        now = datetime.now(timezone.utc)
        self.assertEqual(sync.market_freshness("BTC", now.isoformat())["marketStatus"], "LIVE")
        old = now - timedelta(minutes=5)
        self.assertEqual(sync.market_freshness("ETH", old.isoformat())["marketStatus"], "STALE")


if __name__ == "__main__":
    unittest.main()
