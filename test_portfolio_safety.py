"""Offline safety and integration tests for the portfolio demonstration."""
from __future__ import annotations

import unittest
from unittest.mock import patch

import farhang_trade_sync as sync
from demo_offline import make_demo_payload


class PortfolioSafetyTests(unittest.TestCase):
    def test_offline_demo_never_requests_network(self) -> None:
        with patch.object(sync.urllib.request, "urlopen", side_effect=AssertionError("Network forbidden")):
            result = make_demo_payload()
        self.assertEqual(result["mode"], "OFFLINE_DEMO")
        assets = result["dashboard"]["assets"]
        self.assertEqual(set(assets), {"GOLD", "BTC", "ETH"})
        for asset in assets.values():
            self.assertEqual(set(asset["timeframes"]), {"1m", "2m", "3m", "5m", "15m", "1h", "4h"})
            self.assertEqual(set(asset["breakdown"]), {"technical", "macro", "aiNews"})
            self.assertEqual(asset["plan"]["direction"], "WAIT")

    def test_external_sync_requires_configuration(self) -> None:
        with patch.object(sync, "SITE_URL", ""), patch.object(sync, "SYNC_TOKEN", ""), patch.object(sync, "SITES_AUTHORIZATION", ""), patch.object(sync.urllib.request, "urlopen") as request:
            with self.assertRaises(RuntimeError):
                sync.send_payload({"mode": "OFFLINE_DEMO"})
            request.assert_not_called()

    def test_external_sync_rejects_non_https(self) -> None:
        with patch.object(sync, "SITE_URL", "http://example.invalid"), patch.object(sync, "SYNC_TOKEN", "test-only"), patch.object(sync, "SITES_AUTHORIZATION", "test-only"), patch.object(sync.urllib.request, "urlopen") as request:
            with self.assertRaises(RuntimeError):
                sync.send_payload({})
            request.assert_not_called()


if __name__ == "__main__":
    unittest.main()
