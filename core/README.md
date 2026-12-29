# Clean GOLD Demo/Real Trading Agent

This build contains the approved GOLD strategy with isolated Demo and Real
execution environments. It ships in safe Demo mode with execution OFF. Real
orders require a stopped and flat runner, a read-only Real-account preflight,
a risk acknowledgement, the exact phrase `ENABLE REAL GOLD`, and an expiring
authorization.

## Approved behavior

- GOLD only, eToro standard GOLD instrument 18, leverage x20.
- Fresh technical/news/macro analysis and final decision every 60 seconds.
- Agent-owned position monitoring every 10 seconds.
- Entry threshold 50% with weights 65% technical, 20% macro, 15% news.
- Technical conflict veto. A technical `WAIT` requires final confidence >=60%.
- Dynamic margin: 50%=$50 through 100%=$100.
- One entry per rolling minute below 80%; at 80%+ at most two entries.
- Maximum 15 open GOLD positions in Demo, including same-direction positions.
- Dynamic loss: -$0.99 at $50 through -$1.20 at $100.
- Profit management: +$0.50 peak locks +$0.25; +$0.75 peak locks +$0.50;
  current profit +$0.99 or higher requests a full close.
- A fresh opposite 80%+ decision closes all opposite agent positions,
  whether profitable or losing.
- Single-runner lock, pre-POST pending-order lock, fresh price/decision guards,
  missing-position grace period, agent/manual separation, and atomic JSON.
- High-impact USD event blackout from 30 minutes before through 30 minutes
  after NFP, CPI, PPI, and FOMC decisions. Agent positions are closed starting
  five minutes before each event.
- A 0.25% price jump inside 120 seconds blocks entries for 15 minutes.
- A realized loss at least twice its configured budget trips a persistent
  manual-reset circuit breaker.
- Every filled order's broker-reported Stop Loss is checked. A missing or worse
  Stop triggers an emergency close and trips the circuit breaker.
- The bundled event schedule is fail-closed and covers through 2026-12-31.
- Demo and Real use separate registries, order state, trailing state, trade
  history, price-gap state, and risk-circuit state.
- Initial Real limits are $50 maximum margin, one open position, $3 gross
  realized-loss cap per UTC day, and a 12-hour authorization. Changing a Real
  limit disables execution and requires a new explicit arm.
- The loopback-only dashboard can select Demo or Real, pause/resume entries,
  start the runner, safely stop/restart it, edit validated settings and the
  protected-event calendar, disable execution, and show an audit trail.

## Safe setup on macOS

1. Stop the old runner with `CTRL+C` or `pkill -TERM -f "agent_runner.py"` and
   verify `pgrep -fl "agent_runner.py"` has no output.
2. Do not install while a broker or agent position is open.
3. Keep the old project and ZIP backups unchanged.
4. Copy this update into the existing clean project. The package contains no
   `.env` and no runtime/account JSON.
5. Activate the virtual environment and validate:

   ```bash
   cd ~/Documents/etoro-trading-agent-clean
   source .venv/bin/activate
   python3 validate_clean_project.py
   ```

6. Start the local dashboard:

   ```bash
   python3 -u dashboard_server.py
   ```

   Open `http://127.0.0.1:8765`, or run `start_dashboard.command`.

## Selecting Demo or Real

- **Demo:** Pause entries, stop the runner, confirm both mode registries are
  flat, choose Demo, type `SELECT DEMO`, then start and resume. Demo selection
  enables Demo execution.
- **Real:** Pause entries, stop the runner, confirm both mode registries are
  flat, choose Real and type `SELECT REAL`. The dashboard performs read-only
  Real portfolio and P/L checks but leaves execution OFF. Review the Real-only
  limits, acknowledge the risk, click Arm Real, and type `ENABLE REAL GOLD`.
  Only then can Real execution start.
- **Disable Execution:** Immediately pauses new entries and invalidates Real
  authorization. It does not stop management of a position already open.

Real authorization expires after the configured period. Expiry blocks new
entries but does not stop position management. Changing any Real-only risk
setting also disables execution and requires a new authorization.

The dashboard and trading runner are separate processes. Closing the browser
does not stop either process. Safe Stop and Restart are refused while a managed
position or unresolved order exists. Do not edit runtime JSON by hand.

## Runtime files

Demo retains the established filenames. Real uses `real_*.json` files for its
position registry, order state, trailing state, history, gap state, and risk
circuit. Shared operator state includes `runtime_control.json`,
`operator_settings.json`, `real_mode_authorization.json`, and the audit log.
