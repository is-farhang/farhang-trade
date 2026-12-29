"""Central Demo/Real endpoint and runtime-state routing.

Demo keeps the historic filenames for backwards compatibility. Real mode uses
an isolated namespace so a position or pending order can never cross account
boundaries.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from config import TRADING_MODE

API_ROOT = "https://public-api.etoro.com"
VALID_TRADING_MODES = {"DEMO", "REAL"}


@dataclass(frozen=True)
class TradingEnvironment:
    mode: str
    order_url: str
    lookup_url: str
    portfolio_url: str
    pnl_url: str
    history_url: str
    close_base_url: str
    position_base_url: str
    order_state_file: Path
    registry_file: Path
    registry_lock_file: Path
    trailing_state_file: Path
    risk_state_file: Path
    history_file: Path
    market_safety_file: Path

    @property
    def is_real(self) -> bool:
        return self.mode == "REAL"


def normalize_mode(mode: str | None = None) -> str:
    normalized = str(mode or TRADING_MODE).strip().upper()
    if normalized not in VALID_TRADING_MODES:
        raise ValueError(f"Unsupported trading mode: {normalized}")
    return normalized


def get_trading_environment(mode: str | None = None) -> TradingEnvironment:
    selected = normalize_mode(mode)
    if selected == "REAL":
        return TradingEnvironment(
            mode=selected,
            order_url=f"{API_ROOT}/api/v2/trading/execution/orders",
            lookup_url=f"{API_ROOT}/api/v2/trading/info/orders:lookup",
            portfolio_url=f"{API_ROOT}/api/v1/trading/info/portfolio",
            pnl_url=f"{API_ROOT}/api/v1/trading/info/real/pnl",
            history_url=f"{API_ROOT}/api/v1/trading/info/trade/history",
            close_base_url=(
                f"{API_ROOT}/api/v1/trading/execution/market-close-orders/positions"
            ),
            position_base_url=f"{API_ROOT}/api/v2/trading/positions",
            order_state_file=Path("real_order_state.json"),
            registry_file=Path("real_agent_positions.json"),
            registry_lock_file=Path(".real_agent_positions.lock"),
            trailing_state_file=Path("real_position_trailing_state.json"),
            risk_state_file=Path("real_risk_circuit_state.json"),
            history_file=Path("real_agent_trade_history.json"),
            market_safety_file=Path("real_market_safety_state.json"),
        )
    return TradingEnvironment(
        mode=selected,
        order_url=f"{API_ROOT}/api/v2/trading/execution/demo/orders",
        lookup_url=f"{API_ROOT}/api/v2/trading/info/demo/orders:lookup",
        portfolio_url=f"{API_ROOT}/api/v1/trading/info/demo/portfolio",
        pnl_url=f"{API_ROOT}/api/v1/trading/info/demo/pnl",
        history_url=f"{API_ROOT}/api/v1/trading/info/trade/demo/history",
        close_base_url=(
            f"{API_ROOT}/api/v1/trading/execution/demo/market-close-orders/positions"
        ),
        position_base_url=f"{API_ROOT}/api/v2/trading/demo/positions",
        order_state_file=Path("demo_order_state.json"),
        registry_file=Path("agent_positions.json"),
        registry_lock_file=Path(".agent_positions.lock"),
        trailing_state_file=Path("position_trailing_state.json"),
        risk_state_file=Path("risk_circuit_state.json"),
        history_file=Path("agent_trade_history.json"),
        market_safety_file=Path("market_safety_state.json"),
    )


ENVIRONMENT = get_trading_environment()
