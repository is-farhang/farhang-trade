# FARHANG Trade — AI Trading & Market Intelligence Agent

Portfolio snapshot by **Amir Mohammad Farhangian**. Farhang Trade combines a Python trading engine, AI-assisted market analysis, risk and position management, and a browser dashboard. This repository preserves the supplied project source while separating credentials, private account data and runtime state from the portfolio.

## What this snapshot implements

| Component | Capabilities |
|---|---|
| Trading core | GOLD execution through eToro's Demo/Real integration, with explicit authorization and execution off by default |
| Market intelligence | GOLD, BTC and ETH analysis; technical indicators, AI news via OpenAI, and FRED macroeconomic data |
| Timeframes | Mobile sync: 1m, 2m, 3m, 5m, 15m, 1h, 4h; core long-term observer: 15m, 1h, 4h and daily |
| Risk controls | Position ownership, dynamic stop-loss and profit protection, reversal exits, spread/freshness checks, event blackout, circuit breaker, duplicate-order prevention |
| Dashboard | Local HTML/CSS/JavaScript dashboard with separate read-only mobile synchronization bridge |

The supplied core configuration permits automated trading of GOLD only. BTC and ETH are analytical/observational in this snapshot. The mobile bridge is read-only and cannot trade. TradingAgents V5 is a separate project and is not included here.

## Architecture

```mermaid
flowchart LR
  A[Market candles] --> T[Technical analysis]
  B[FRED] --> M[Macro analysis]
  C[OpenAI news] --> N[AI news analysis]
  T --> D[Decision engine]
  M --> D
  N --> D
  D --> R[Risk and order guards]
  R --> E[GOLD execution adapter]
  E --> P[Position management]
  D --> H[Local dashboard]
  P --> H
  T --> H
  H --> S[Read-only mobile sync]
```

## Code layout

- `core/`: the supplied current-version agent, dashboard assets, original documentation and tests.
- `farhang_trade_sync.py`: original dashboard-sync module with secrets moved to environment variables and external sending made opt-in.
- `demo_offline.py`: synthetic market dashboard payload, with no external connection.
- `run_core_tests.py`: temporary-copy runner for the core regression suite; non-loopback socket connections and DNS are disabled.
- `.github/workflows/tests.yml`: automated offline verification.

## Run the portfolio checks

Python 3.11 or 3.12; Linux/macOS. The offline checks can use the original core test suite's dependency stubs when external libraries are unavailable.

```sh
python run_core_tests.py
python -m unittest discover -v
python demo_offline.py
```

Verified locally: **71 core regression tests + 8 bridge tests = 79 passing tests**. The demo generates synthetic data and makes no network request. The tests include mocked order and risk-management flows; no broker order is submitted. They do not establish profitability or readiness for live trading. The GitHub workflow repeats these checks.

## Safety and reproducibility

This is a portfolio and offline verification package, not a live trading deployment. The historical core's documentation is retained under `core/` for context; some older documentation/settings descriptions may not match the latest code. The included event calendar is historical and must not be treated as current live market protection.

In the mobile sync module, configuration is optional for preview; sending to an authorized HTTPS endpoint requires explicit `--send` and credentials supplied securely through environment variables. Never enter credentials into the repository or CI logs.

## Portfolio preparation notes

- Original project files on the user's Mac and uploaded ZIP archives remain unchanged.
- Omitted private `.env`, broker/account history, runtime JSON, logs, local virtual environment, caches, local locks and historical backup/patch installers; these are not needed for the offline portfolio. The public-event calendar and empty credential template are retained.
- Removed the sync module's embedded endpoint and two hardcoded credentials. Added offline demo, safety tests, test workflow and preview-only default.
- Updated one ETH test's synthetic candle fixture to include high/low/open values required by the existing ATR and swing-level calculations. The original trading strategy remains unchanged. Real-entry authorization and risk validation now fail closed on malformed inputs, including unknown realized PnL; new offline regression tests verify these cases.
- No live broker, OpenAI, FRED, or dashboard deployment connection was validated.
