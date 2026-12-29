"""Environment-isolated eToro credential selection.

Legacy ETORO_API_KEY / ETORO_USER_KEY remain the Demo fallback so existing
installations keep working. Real mode deliberately requires its own user key.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from dotenv import load_dotenv

load_dotenv()


@dataclass(frozen=True)
class TradingCredentials:
    api_key: str | None
    user_key: str | None

    @property
    def complete(self) -> bool:
        return bool(self.api_key and self.user_key)


def credentials_for_mode(mode: str) -> TradingCredentials:
    selected = str(mode).strip().upper()
    if selected == "REAL":
        return TradingCredentials(
            api_key=os.getenv("ETORO_REAL_API_KEY") or os.getenv("ETORO_API_KEY"),
            user_key=os.getenv("ETORO_REAL_USER_KEY"),
        )
    if selected == "DEMO":
        return TradingCredentials(
            api_key=os.getenv("ETORO_DEMO_API_KEY") or os.getenv("ETORO_API_KEY"),
            user_key=os.getenv("ETORO_DEMO_USER_KEY") or os.getenv("ETORO_USER_KEY"),
        )
    raise ValueError(f"Unsupported trading mode: {selected}")
