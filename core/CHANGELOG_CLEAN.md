# Clean rebuild change log

- Restricted every active path to GOLD; removed DJ30/OIL configuration and
  asset-specific overrides.
- Removed economic-calendar, market-context, session, regime, volatility,
  schedule-pause, strong-reserve, cooldown, and duplicate/dead-code paths.
- Replaced the broken candle-key entry guard with a rolling 60-second count of
  broker-confirmed agent positions.
- Implemented one entry below 80% and up to two entries at 80% or higher.
- Implemented technical conflict veto and the 60% rule for technical `WAIT`.
- Set the reversal threshold to 80% and made P/L irrelevant to reversal close.
- Corrected the soft-stop comparison to `current_pnl <= negative_loss_limit`.
- Retained dynamic $50-$100 margin and -$1.25 to -$1.75 loss mapping.
- Retained the early $0.25-step profit-lock ladder.
- Added fresh decision (70s) and just-in-time fresh price (30s) guards.
- Retained the 5-minute/3-observation missing-position grace period.
- Added a single runner lock, order-submission lock, position-action lock, and
  a crash-safe atomic JSON writer with file and directory fsync.
- Split 10-second position monitoring from the 60-second analysis lane so slow
  news/AI requests do not normally block risk polling.
- Sanitized `.env.example`; no credential or historical runtime data is
  included in this clean package.
- Raised the entry threshold from 50% to 60%.
- Moved the first profit-lock step from peak $0.50/floor $0.25 to
  peak $0.75/floor $0.50; later $0.25 steps are unchanged.
- Set the entry threshold back to 50%; the technical-WAIT safety requirement
  remains 60%.
- Changed dynamic max loss to -$0.99 at $50 through -$1.20 at $100.
- Set profit management to lock +$0.25 at a +$0.50 peak, lock +$0.50 at a
  +$0.75 peak, and fully close at current P/L +$0.99 or higher.
- Added a credential-free high-impact event schedule for NFP, CPI, PPI, and
  FOMC decisions through 2026-12-31. Entries are blocked 30 minutes before and
  after; agent positions are closed from five minutes before the event.
- Added a persistent 15-minute price-gap cooldown for a 0.25% move within 120
  seconds.
- Added a persistent manual-reset circuit breaker for realized losses at least
  twice the configured per-position loss budget.
- Added post-fill verification of the broker-reported Stop Loss; missing or
  worse protection causes an emergency close and circuit trip.
- Added broker-history reconciliation before every analysis/entry cycle so an
  abnormal realized loss blocks the next entry cycle quickly.
- Added explicit Demo/Real routing for order submission, order lookup,
  portfolio, P/L, history, position close, and Stop Loss modification.
- Isolated all account-sensitive runtime state between Demo and Real.
- Added read-only Real-account preflight, expiring typed Real authorization,
  immediate execution disable, and separate Real margin/position/daily-loss caps.
- Ships in Demo mode with all execution OFF; selecting Real alone never enables
  real-money orders.
- Added a loopback-only operator dashboard with live positions, signals,
  performance-after-reset, risk/event state, and reconciled trade history.
- Added CSRF-token and local-origin protected controls for entry pause/resume,
  validated runner start, safe stop/restart, and reviewed circuit reset.
- Added schema-bounded operator settings and protected UTC event-calendar
  editing. Changes require a stopped runner, zero managed positions, no
  unresolved order, typed confirmation, and a persistent audit record.
