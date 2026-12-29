"""Offline safety tests for the read-only ETH dashboard observer."""

from __future__ import annotations

import ast
import os
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ["AGENT_IGNORE_OPERATOR_SETTINGS"] = "1"

import config
import eth_observer


class EthObserverSafetyTests(unittest.TestCase):
    def tearDown(self) -> None:
        eth_observer._instrument_cache = None

    def test_eth_is_not_a_trading_asset(self) -> None:
        self.assertEqual(config.ACTIVE_ASSETS, ["GOLD"])
        self.assertNotIn("ETH", config.ACTIVE_ASSETS)

    def test_observer_has_no_execution_layer_imports(self) -> None:
        source = Path(eth_observer.__file__).read_text(encoding="utf-8")
        tree = ast.parse(source)
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        forbidden = {
            "decision_engine",
            "order_executor",
            "position_manager",
            "reversal_exit_manager",
            "real_trading_guard",
            "trade_guard",
        }
        self.assertTrue(forbidden.isdisjoint(imported))

    def test_observer_uses_separate_state_files(self) -> None:
        self.assertEqual(eth_observer.OUTPUT_FILE.name, "eth_observer_snapshot.json")
        self.assertEqual(eth_observer.HISTORY_FILE.name, "eth_technical_history.json")

    def test_technical_result_is_bounded(self) -> None:
        prices = [2000 + index * 2 + (-1 if index % 3 == 0 else 1) for index in range(30)]
        result = eth_observer.analyze_prices(prices)
        self.assertIn(result["signal"], {"BUY", "SELL", "WAIT"})
        self.assertGreaterEqual(result["score"], -1.0)
        self.assertLessEqual(result["score"], 1.0)
        self.assertEqual(result["samples"], 30)

    def test_macro_direction_is_bounded(self) -> None:
        bullish = {
            "USD_BROAD_INDEX": {"change": -0.5},
            "US_10Y_YIELD": {"change": -0.1},
            "FED_FUNDS_RATE": {"change": -0.1},
        }
        bearish = {
            "USD_BROAD_INDEX": {"change": 0.5},
            "US_10Y_YIELD": {"change": 0.1},
            "FED_FUNDS_RATE": {"change": 0.1},
        }
        self.assertEqual(eth_observer.score_macro(bullish)["bias"], "BULLISH")
        self.assertEqual(eth_observer.score_macro(bearish)["bias"], "BEARISH")

    def test_eth_id_is_verified_immutable_id_without_search(self) -> None:
        with patch.object(eth_observer.requests, "get") as request:
            result = eth_observer.resolve_eth_instrument()
        self.assertEqual(result["instrumentId"], 100001)
        self.assertEqual(result["symbol"], "ETH")
        request.assert_not_called()

    def test_alignment_is_read_only_weighted_outlook(self) -> None:
        snapshot = {
            "technical": {"status": "ok", "score": -0.75},
            "macro": {"status": "ok", "score": -0.22},
            "news": {"status": "ok", "score": -0.43},
        }
        result = eth_observer.build_alignment(snapshot)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["direction"], "BEARISH")
        self.assertAlmostEqual(result["score"], -0.596)
        self.assertAlmostEqual(result["confidence"], 59.6)
        self.assertIn("Read-only", result["reason"])

    def test_alignment_waits_until_all_inputs_are_live(self) -> None:
        snapshot = {
            "technical": {"status": "error", "score": 0.0},
            "macro": {"status": "ok", "score": -0.22},
            "news": {"status": "ok", "score": 0.43},
        }
        result = eth_observer.build_alignment(snapshot)
        self.assertEqual(result["status"], "waiting")
        self.assertEqual(result["confidence"], 0.0)

    def test_long_term_uses_requested_official_intervals(self) -> None:
        self.assertEqual(
            [item[0] for item in eth_observer.LONG_TERM_TIMEFRAMES.values()],
            ["FifteenMinutes", "OneHour", "FourHours", "OneDay"],
        )
        self.assertEqual(eth_observer.LONG_TERM_ASSETS, {"GOLD": 18, "ETH": 100001, "BTC": 100000})

    def test_long_term_analysis_is_bounded_and_informational(self) -> None:
        # Synthetic OHLC fixture: ATR and swing levels require highs and lows.
        candles = [
            {"open": 1999.0 + index * 3.0, "high": 2001.0 + index * 3.0,
             "low": 1998.0 + index * 3.0, "close": 2000.0 + index * 3.0}
            for index in range(80)
        ]
        result = eth_observer.analyze_long_term_candles(candles)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["bias"], "BULLISH")
        self.assertGreaterEqual(result["score"], -1.0)
        self.assertLessEqual(result["score"], 1.0)

    def test_long_term_combiner_keeps_trade_language_out(self) -> None:
        timeframes = {
            "15m": {"status": "ok", "score": 0.4},
            "1h": {"status": "ok", "score": 0.5},
            "4h": {"status": "ok", "score": 0.6},
            "1d": {"status": "ok", "score": 0.7},
        }
        result = eth_observer.combine_long_term_timeframes(timeframes)
        self.assertEqual(result["bias"], "BULLISH")
        self.assertEqual(result["status"], "ok")
        self.assertIn("not a trade command", result["reason"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
