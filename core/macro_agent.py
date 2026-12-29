"""Fetch the macro inputs used by the GOLD decision engine from FRED."""

from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests
from dotenv import load_dotenv

from config import API_TIMEOUT_SECONDS
from json_store import atomic_write_json

load_dotenv()

FRED_API_KEY = os.getenv("FRED_API_KEY")
FRED_URL = "https://api.stlouisfed.org/fred/series/observations"
MACRO_FILE = Path("macro_snapshot.json")
SERIES = {
    "US_10Y_YIELD": "DGS10",
    "FED_FUNDS_RATE": "DFF",
    "USD_BROAD_INDEX": "DTWEXBGS",
    "BREAKEVEN_INFLATION_10Y": "T10YIE",
}


def get_latest(series_id: str) -> dict[str, Any] | None:
    response = requests.get(
        FRED_URL,
        params={
            "series_id": series_id,
            "api_key": FRED_API_KEY,
            "file_type": "json",
            "sort_order": "desc",
            "limit": 10,
        },
        timeout=API_TIMEOUT_SECONDS,
    )
    response.raise_for_status()

    valid: list[dict[str, Any]] = []
    for observation in response.json().get("observations", []):
        value = observation.get("value")
        if value and value != ".":
            valid.append(
                {
                    "date": observation.get("date"),
                    "value": float(value),
                }
            )
        if len(valid) == 2:
            break

    if not valid:
        return None
    latest = valid[0]
    previous = valid[1] if len(valid) > 1 else None
    return {
        "latest": latest,
        "previous": previous,
        "change": latest["value"] - previous["value"] if previous else None,
    }


def main() -> None:
    print("\n" + "=" * 60)
    print("GOLD MACRO AGENT")
    print("=" * 60)

    snapshot: dict[str, Any] = {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "macro": {},
    }

    if not FRED_API_KEY:
        print("FRED_API_KEY is missing; macro values are neutralized.")
        snapshot["error"] = "FRED_API_KEY missing"
        for name in SERIES:
            snapshot["macro"][name] = None
        atomic_write_json(MACRO_FILE, snapshot)
        return

    for name, series_id in SERIES.items():
        try:
            data = get_latest(series_id)
        except requests.RequestException as exc:
            # Requests exceptions may include the full URL.  FRED authenticates
            # with an api_key query parameter, so printing the raw exception
            # would leak that secret into the runner log.
            status = getattr(getattr(exc, "response", None), "status_code", None)
            detail = type(exc).__name__
            if status is not None:
                detail += f" (HTTP {status})"
            print(name, "ERROR:", detail)
            data = None
        snapshot["macro"][name] = data
        print("\n", name)
        print("Latest:", data.get("latest") if data else None)
        print("Change:", data.get("change") if data else None)

    atomic_write_json(MACRO_FILE, snapshot)
    print("\nSaved:", MACRO_FILE)


if __name__ == "__main__":
    main()
