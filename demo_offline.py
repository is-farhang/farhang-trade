"""Run an offline, synthetic-data demonstration of the read-only sync bridge."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

import farhang_trade_sync as sync


def make_demo_payload() -> dict:
    """Build the original sync payload without any local or remote HTTP request."""
    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    stamp = now.isoformat()
    names = {
        "GOLD": "technical_candle_history.json",
        "BTC": "btc_technical_history.json",
        "ETH": "eth_technical_history.json",
    }
    with TemporaryDirectory() as directory:
        folder = Path(directory)
        for idx, asset in enumerate(sync.ASSETS, start=1):
            candles = []
            base = 100 * idx
            for minute in range(600):
                close = round(base + minute * 0.01, 6)
                candles.append({
                    "timestamp": (now - timedelta(minutes=600-minute)).isoformat(),
                    "open": close - 0.01,
                    "high": close + 0.02,
                    "low": close - 0.02,
                    "close": close,
                })
            (folder / names[asset]).write_text(json.dumps({"candles": candles}))
        dashboard = {
            "generatedAtUTC": stamp,
            "technical": {"bid": 105.98, "ask": 106.00, "updated_at": stamp, "signal": "WAIT"},
            "decision": {"decision": "WAIT", "final_score": 0.0, "signal_strength": 0.0},
            "news": {"bias": "WAIT", "confidence": 0.0},
            "ethObserver": {
                "technical": {"mid": 305.99, "updated_at": stamp, "signal": "WAIT"},
                "btcTechnical": {"mid": 205.99, "updated_at": stamp, "signal": "WAIT"},
                "alignment": {"direction": "WAIT", "confidence": 0.0},
                "btcAlignment": {"direction": "WAIT", "confidence": 0.0},
            },
        }
        payload = sync.build_payload(folder, dashboard=dashboard)
        return {
            "mode": "OFFLINE_DEMO",
            "note": "Synthetic demonstration data; not a live feed or trading result.",
            "dashboard": payload,
        }


if __name__ == "__main__":
    print(json.dumps(make_demo_payload(), indent=2, ensure_ascii=False))
