"""Single source of truth for the clean GOLD-only dual-mode eToro agent."""

# Trading mode. Real execution additionally requires an expiring dashboard arm.
TRADING_MODE = "DEMO"
EXECUTION_ENABLED = False
REAL_TRADING_ENABLED = False
DEMO_EXECUTION_ENABLED = False
DEMO_AUTO_CLOSE_ENABLED = True
BROKER_HARD_STOP_ENABLED = True

# GOLD only. Instrument 18 is the standard GOLD market. Instrument 559 is
# GOLD.24-7 and is not eligible for opening positions on the Real account.
ACTIVE_ASSETS = ["GOLD"]
GOLD_INSTRUMENT_ID = 18
GOLD_LEVERAGE = 20
GOLD_MIN_EXPOSURE_USD = 1000.0
ASSET_SETTINGS = {
    "GOLD": {
        "instrument_id": GOLD_INSTRUMENT_ID,
        "leverage": GOLD_LEVERAGE,
        "min_exposure_usd": GOLD_MIN_EXPOSURE_USD,
    }
}

# Schedule.
POSITION_CHECK_INTERVAL_SECONDS = 2
ANALYSIS_INTERVAL_SECONDS = 60
DECISION_INTERVAL_SECONDS = 60
TECHNICAL_CANDLE_INTERVAL = "OneMinute"
TECHNICAL_CANDLE_DIRECTION = "desc"
TECHNICAL_CANDLE_COUNT = 120
TECHNICAL_CANDLE_CLOSE_GRACE_SECONDS = 5
TECHNICAL_SAMPLE_INTERVAL_SECONDS = 60
TECHNICAL_CANDLE_ENDPOINT_ENABLED = True

# Entry decision.
MIN_SIGNAL_STRENGTH = 50.0
TECHNICAL_WAIT_MIN_STRENGTH = 60.0
TECHNICAL_WEIGHT = 0.65
MACRO_WEIGHT = 0.20
NEWS_WEIGHT = 0.15

# Entry frequency. 50%-79.9% permits one order in a rolling minute; 80%+
# permits at most two. Both orders use the same fresh decision and fetch their
# own fresh broker price immediately before submission.
ENTRY_WINDOW_SECONDS = 60
STRONG_SIGNAL_THRESHOLD = 80.0
NORMAL_ENTRIES_PER_WINDOW = 1
STRONG_ENTRIES_PER_WINDOW = 2
MAX_DEMO_ORDERS_PER_CYCLE = 2

# Dynamic margin: final confidence maps directly to USD ($50-$100).
MIN_TRADE_USD = 50.0
MAX_TRADE_USD = 100.0
DEFAULT_TRADE_USD = MIN_TRADE_USD

# Position limits: GOLD is the only asset, so all three caps are 15.
MAX_OPEN_POSITIONS = 15
MAX_POSITIONS_PER_ASSET = 15
MAX_SAME_DIRECTION_POSITIONS = 15
MIN_CASH_BUFFER_USD = 100.0

# Dynamic loss budget: $50 -> -$0.99, ... $100 -> -$1.20.
DYNAMIC_STOP_MIN_USD = 0.99
MAX_POSITION_LOSS_USD = 1.20

# Profit management: peak +$0.50 locks +$0.25; peak +$0.75 locks +$0.50;
# current profit +$0.99 requests a full close.
EARLY_PROFIT_PROTECTION_ENABLED = True
EARLY_PROFIT_ARM_USD = 0.50
EARLY_PROFIT_FLOOR_USD = 0.25
SECOND_PROFIT_ARM_USD = 0.75
SECOND_PROFIT_FLOOR_USD = 0.50
TAKE_PROFIT_USD = 0.99
TRAILING_KEEP_PERCENT = 0.80

# Reversal exit: a fresh opposite final decision at 80%+ closes every
# opposite agent-owned GOLD position, whether currently profitable or losing.
OPPOSITE_REVERSAL_EXIT_ENABLED = True
OPPOSITE_REVERSAL_EXIT_THRESHOLD = 0.80

# Freshness and network safety.
MAX_RATE_AGE_SECONDS = 30
MAX_ENTRY_SPREAD_PERCENT = 0.10
MAX_ENTRY_PRICE_JUMP_PERCENT = 0.25
PRICE_JUMP_LOOKBACK_SECONDS = 120
PRICE_JUMP_COOLDOWN_SECONDS = 900
MAX_TECHNICAL_SNAPSHOT_AGE_SECONDS = 75
MAX_DECISION_SNAPSHOT_AGE_SECONDS = 70
MAX_NEWS_SNAPSHOT_AGE_SECONDS = 120
MAX_MACRO_SNAPSHOT_AGE_SECONDS = 120
MAX_MACRO_OBSERVATION_AGE_DAYS = 3
API_TIMEOUT_SECONDS = 20
OPENAI_TIMEOUT_SECONDS = 45

# Temporarily missing positions are not declared closed until both conditions
# are met. With a 10-second monitor this is deliberately conservative.
MISSING_POSITION_GRACE_SECONDS = 300
MISSING_POSITION_MIN_OBSERVATIONS = 3

# High-impact USD event protection. No new entry is allowed for 30 minutes
# before/after a scheduled event. Existing agent positions are closed starting
# five minutes before the event and retried throughout the protected window.
HIGH_IMPACT_ENTRY_BLOCK_BEFORE_SECONDS = 1800
HIGH_IMPACT_ENTRY_BLOCK_AFTER_SECONDS = 1800
HIGH_IMPACT_FORCE_EXIT_BEFORE_SECONDS = 300

# A realized loss at least twice the configured per-position loss budget trips
# a persistent manual-reset circuit breaker.
CATASTROPHIC_LOSS_MULTIPLIER = 2.0
STOP_VERIFICATION_TOLERANCE = 0.05

# AI/news and local retention.
OPENAI_NEWS_MODEL = "gpt-5.6-luna"
MAX_DECISION_HISTORY_RECORDS = 5000
MAX_TECHNICAL_HISTORY_SAMPLES = 2000

# Independent Real-entry caps. The initial profile is deliberately smaller
# than Demo and can be changed only while stopped, flat, and entry-paused.
REAL_MAX_TRADE_USD = 50.0
REAL_MAX_OPEN_POSITIONS = 1
REAL_DAILY_LOSS_LIMIT_USD = 3.0
REAL_AUTHORIZATION_HOURS = 12

# Apply only dashboard-approved, schema-validated overrides. The active asset
# list remains fixed to GOLD.
from operator_settings import load_operator_settings  # noqa: E402

_OPERATOR_SETTINGS = load_operator_settings()
for _SETTING_NAME, _SETTING_VALUE in _OPERATOR_SETTINGS.items():
    globals()[_SETTING_NAME] = _SETTING_VALUE
TRADING_MODE = str(TRADING_MODE).upper()
REAL_TRADING_ENABLED = bool(EXECUTION_ENABLED and TRADING_MODE == "REAL")
DEMO_EXECUTION_ENABLED = bool(EXECUTION_ENABLED and TRADING_MODE == "DEMO")
DECISION_INTERVAL_SECONDS = ANALYSIS_INTERVAL_SECONDS
DEFAULT_TRADE_USD = MIN_TRADE_USD

# Fail immediately if a future edit violates the approved strategy.
assert TRADING_MODE in {"DEMO", "REAL"}
assert not (REAL_TRADING_ENABLED and DEMO_EXECUTION_ENABLED)
assert ACTIVE_ASSETS == ["GOLD"]
assert abs(TECHNICAL_WEIGHT + MACRO_WEIGHT + NEWS_WEIGHT - 1.0) < 1e-9
assert DECISION_INTERVAL_SECONDS == ANALYSIS_INTERVAL_SECONDS
assert 2 <= POSITION_CHECK_INTERVAL_SECONDS <= 60
assert 50.0 <= MIN_SIGNAL_STRENGTH <= 90.0
assert 0 <= EARLY_PROFIT_FLOOR_USD < EARLY_PROFIT_ARM_USD
assert EARLY_PROFIT_ARM_USD < SECOND_PROFIT_ARM_USD < TAKE_PROFIT_USD
assert EARLY_PROFIT_FLOOR_USD <= SECOND_PROFIT_FLOOR_USD < SECOND_PROFIT_ARM_USD
assert TECHNICAL_WAIT_MIN_STRENGTH == 60.0
assert STRONG_SIGNAL_THRESHOLD == 80.0
assert (NORMAL_ENTRIES_PER_WINDOW, STRONG_ENTRIES_PER_WINDOW) == (1, 2)
assert 1 <= MAX_POSITIONS_PER_ASSET <= MAX_OPEN_POSITIONS <= 15
assert 1 <= MAX_SAME_DIRECTION_POSITIONS <= MAX_POSITIONS_PER_ASSET
assert 100.0 <= MIN_TRADE_USD <= MAX_TRADE_USD <= 200.0
assert 0.0 < DYNAMIC_STOP_MIN_USD <= MAX_POSITION_LOSS_USD
assert 0.50 <= OPPOSITE_REVERSAL_EXIT_THRESHOLD <= 1.00
assert MAX_RATE_AGE_SECONDS < MAX_DECISION_SNAPSHOT_AGE_SECONDS
assert MAX_MACRO_OBSERVATION_AGE_DAYS == 3
assert HIGH_IMPACT_ENTRY_BLOCK_BEFORE_SECONDS >= 60
assert HIGH_IMPACT_ENTRY_BLOCK_AFTER_SECONDS >= 60
assert 0 <= HIGH_IMPACT_FORCE_EXIT_BEFORE_SECONDS <= HIGH_IMPACT_ENTRY_BLOCK_BEFORE_SECONDS
assert PRICE_JUMP_COOLDOWN_SECONDS >= 60
assert CATASTROPHIC_LOSS_MULTIPLIER >= 1.0
assert 100.0 <= REAL_MAX_TRADE_USD <= 200.0
assert 1 <= REAL_MAX_OPEN_POSITIONS <= 3
assert REAL_DAILY_LOSS_LIMIT_USD >= DYNAMIC_STOP_MIN_USD
assert 1 <= REAL_AUTHORIZATION_HOURS <= 24
