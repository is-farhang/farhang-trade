"""Manage only agent-owned GOLD positions in the selected environment."""
from __future__ import annotations
import uuid
from contextvars import ContextVar
import hashlib
import json
import math
import os
import tempfile
import time
from email.utils import parsedate_to_datetime
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR, localcontext
from pathlib import Path
from typing import Any
import requests
from agent_position_registry import load_registry, mark_position_closed
from broker_stop_manager import update_demo_stop_loss
from config import API_TIMEOUT_SECONDS, BROKER_HARD_STOP_ENABLED, DEMO_AUTO_CLOSE_ENABLED, GOLD_INSTRUMENT_ID, MISSING_POSITION_GRACE_SECONDS, MISSING_POSITION_MIN_OBSERVATIONS, TAKE_PROFIT_USD
from json_store import atomic_write_json, exclusive_file_lock, load_json
from event_risk_guard import event_risk_status
from trading_math import calculate_locked_profit_stop, calculate_profit_floor, is_better_stop, max_loss_usd_from_amount
from trading_environment import ENVIRONMENT
from trading_credentials import credentials_for_mode
CREDENTIALS = credentials_for_mode(ENVIRONMENT.mode)
API_KEY = CREDENTIALS.api_key
USER_KEY = CREDENTIALS.user_key
PORTFOLIO_URL = ENVIRONMENT.portfolio_url
PNL_URL = ENVIRONMENT.pnl_url
CLOSE_BASE_URL = ENVIRONMENT.close_base_url
STATE_FILE = ENVIRONMENT.trailing_state_file
POSITION_ACTION_LOCK = Path('.position_actions.lock')
STOP_UPDATE_RETRY_SECONDS = 90
STOP_COMPARISON_TOLERANCE = 0.02

# Profit protection: cache position metadata only; every P/L read is fresh.
PORTFOLIO_METADATA_CACHE_SECONDS = 6.0
PROFIT_STOP_CONFIRMATION_TIMEOUT_SECONDS = 12.0
_POSITION_READ_CONTEXT = ContextVar("position_read_context", default=None)


class _PositionReadCache:
    """Reuse bounded portfolio metadata across manager subprocesses.

    P/L is never cached. Portfolio and P/L share one broker read quota, so a
    Retry-After response pauses both reads without sleeping under the action
    lock. A changed agent position set or credential scope invalidates metadata.
    """

    def __init__(self, cache_file, scope, position_keys, *, fetch=None, clock=None):
        self.path = Path(cache_file)
        self.scope = scope
        self.position_keys = sorted(str(key) for key in position_keys)
        self.fetch = fetch if fetch is not None else requests.get
        self.clock = clock if clock is not None else time.time
        self.data = {}
        try:
            loaded = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and loaded.get("scope") == scope:
                self.data = loaded
        except (OSError, ValueError, TypeError):
            pass
        self.data["scope"] = scope

    @staticmethod
    def _number(value):
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        return number if math.isfinite(number) else None

    @staticmethod
    def _portfolio(payload):
        if not isinstance(payload, dict):
            return None
        result = payload.get("data") or payload.get("clientPortfolio") or payload
        if not isinstance(result, dict):
            return None
        positions = result.get("positions")
        if not isinstance(positions, list) or not all(isinstance(p, dict) for p in positions):
            return None
        return result

    def _save(self):
        temporary = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, temporary = tempfile.mkstemp(prefix=self.path.name + ".", dir=self.path.parent)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(self.data, handle, allow_nan=False)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
            temporary = None
        except (OSError, ValueError, TypeError) as exc:
            print("POSITION READ CACHE WARNING:", type(exc).__name__)
        finally:
            if temporary is not None:
                try:
                    os.unlink(temporary)
                except OSError:
                    pass

    def _retry_seconds(self, response, now):
        headers = {str(k).lower(): v for k, v in getattr(response, "headers", {}).items()}
        value = headers.get("retry-after")
        seconds = self._number(value)
        if seconds is None and value:
            try:
                parsed = parsedate_to_datetime(str(value))
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)
                seconds = parsed.timestamp() - now
            except (TypeError, ValueError, OverflowError):
                pass
        if seconds is None:
            reset = self._number(headers.get("x-ratelimit-reset"))
            if reset is not None and reset > now:
                seconds = reset - now
        if seconds is None:
            attempts = self._number(self.data.get("consecutive429")) or 0
            seconds = min(60.0, 2.0 ** min(max(attempts, 1), 6))
        return max(1.0, seconds)

    def get_json(self, url):
        if url not in {PORTFOLIO_URL, PNL_URL}:
            raise ValueError("Unexpected position read URL")
        if not API_KEY or not USER_KEY:
            return None, None, f"{ENVIRONMENT.mode} API credentials missing"
        now = self.clock()
        blocked_until = self._number(self.data.get("blockedUntil")) or 0
        if blocked_until > now:
            remaining = blocked_until - now
            message = f"broker read cooldown: {remaining:.1f}s remaining"
            print("POSITION READ PAUSED:", message)
            return 429, None, message

        if url == PORTFOLIO_URL:
            cached = self.data.get("portfolio")
            if isinstance(cached, dict):
                fetched_at = self._number(cached.get("fetchedAt"))
                age = now - fetched_at if fetched_at is not None else -1
                if (
                    0 <= age < PORTFOLIO_METADATA_CACHE_SECONDS
                    and cached.get("positionKeys") == self.position_keys
                    and self._portfolio(cached.get("payload")) is not None
                ):
                    print(f"PORTFOLIO METADATA: cached, age {age:.1f}s; P/L fetched separately")
                    return 200, cached["payload"], None

        requested_at = now
        try:
            response = self.fetch(url, headers=get_headers(), timeout=API_TIMEOUT_SECONDS)
        except requests.RequestException as exc:
            return None, None, str(exc)
        try:
            payload = response.json()
        except ValueError:
            payload = None
        now = self.clock()
        status = response.status_code
        print("PORTFOLIO HTTP:" if url == PORTFOLIO_URL else "PNL HTTP:", status)
        if status == 429:
            attempts = self._number(self.data.get("consecutive429")) or 0
            self.data["consecutive429"] = min(max(attempts, 0) + 1, 6)
            delay = self._retry_seconds(response, now)
            self.data["blockedUntil"] = now + delay
            self._save()
            print(f"BROKER READ RATE LIMIT: pause {delay:.1f}s; previous profit floors retained")
        elif status == 200:
            had_backoff = bool(self.data.get("blockedUntil") or self.data.get("consecutive429"))
            self.data["blockedUntil"] = 0
            self.data["consecutive429"] = 0
            if url == PORTFOLIO_URL and self._portfolio(payload) is not None:
                self.data["portfolio"] = {
                    "fetchedAt": requested_at,
                    "positionKeys": self.position_keys,
                    "payload": payload,
                }
                self._save()
            elif had_backoff:
                self._save()
        return status, payload, response.text


# Profit-lock-only cushion for eToro/API execution latency.
PROFIT_EXIT_GUARD_USD = 0.20


def _profit_lock_number(value):
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def utc_now() -> datetime:
    return datetime.now(timezone.utc)

def utc_now_iso() -> str:
    return utc_now().isoformat()

def parse_datetime(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        result = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    except (TypeError, ValueError):
        return None
    if result.tzinfo is None:
        result = result.replace(tzinfo=timezone.utc)
    return result.astimezone(timezone.utc)

def get_headers(request_id: str | None=None) -> dict[str, str | None]:
    return {'x-api-key': API_KEY, 'x-user-key': USER_KEY, 'x-request-id': request_id or str(uuid.uuid4()), 'Content-Type': 'application/json'}

def load_state() -> dict[str, Any]:
    data = load_json(STATE_FILE, {})
    return data if isinstance(data, dict) else {}

def save_state(state: dict[str, Any]) -> None:
    atomic_write_json(STATE_FILE, state)

def first_value(data: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if data.get(key) is not None:
            return data.get(key)
    return None

def position_id_from(data: dict[str, Any]) -> Any:
    return first_value(data, 'positionId', 'positionID')

def direction_from_position(position: dict[str, Any], registry_info: dict[str, Any]) -> str:
    if position.get('isBuy') is True:
        return 'BUY'
    if position.get('isBuy') is False:
        return 'SELL'
    return str(registry_info.get('direction') or 'UNKNOWN').upper()

def instrument_id_from(position: dict[str, Any]) -> int | None:
    try:
        return int(first_value(position, 'instrumentId', 'instrumentID'))
    except (TypeError, ValueError):
        return None

def find_position_pnl(data: Any, target_position_id: Any) -> float | None:
    """Find exact unrealized P/L for one position in nested broker data."""
    if isinstance(data, dict):
        found_id = first_value(data, 'positionId', 'positionID')
        if found_id is not None and str(found_id) == str(target_position_id):
            unrealized = first_value(data, 'unrealizedPnL', 'unrealizedPnl')
            if isinstance(unrealized, dict):
                value = first_value(unrealized, 'pnL', 'pnl', 'profit')
                try:
                    return float(value) if value is not None else None
                except (TypeError, ValueError):
                    return None
            value = first_value(data, 'pnl', 'pnL', 'profit', 'unrealizedProfit')
            try:
                return float(value) if value is not None else None
            except (TypeError, ValueError):
                return None
        for nested in data.values():
            result = find_position_pnl(nested, target_position_id)
            if result is not None:
                return result
    elif isinstance(data, list):
        for nested in data:
            result = find_position_pnl(nested, target_position_id)
            if result is not None:
                return result
    return None

def get_json(url: str) -> tuple[int | None, Any, str | None]:
    # Keep one replaceable read interface for both normal operation and callers.
    reader = _POSITION_READ_CONTEXT.get()
    if reader is not None:
        return reader.get_json(url)
    if not API_KEY or not USER_KEY:
        return (None, None, f'{ENVIRONMENT.mode} API credentials missing')
    try:
        response = requests.get(url, headers=get_headers(), timeout=API_TIMEOUT_SECONDS)
    except requests.RequestException as exc:
        return (None, None, str(exc))
    try:
        payload = response.json()
    except ValueError:
        payload = None
    return (response.status_code, payload, response.text)

def close_demo_position(position_id: Any, instrument_id: Any) -> tuple[bool, int | None, Any]:
    try:
        normalized_instrument_id = int(instrument_id)
    except (TypeError, ValueError):
        return (False, None, {'error': 'invalid InstrumentId'})
    if normalized_instrument_id != GOLD_INSTRUMENT_ID:
        return (False, None, {'error': 'non-GOLD close blocked'})
    request_id = str(uuid.uuid4())
    try:
        response = requests.post(f'{CLOSE_BASE_URL}/{position_id}', headers=get_headers(request_id), json={'InstrumentId': normalized_instrument_id, 'UnitsToDeduct': None}, timeout=API_TIMEOUT_SECONDS)
    except requests.RequestException as exc:
        print('CLOSE REQUEST ERROR:', exc)
        return (False, None, {'error': str(exc), 'requestId': request_id})
    try:
        payload: Any = response.json()
    except ValueError:
        payload = response.text
    print('CLOSE HTTP:', response.status_code)
    return (response.ok, response.status_code, payload)

def actual_stop_covers_requested(direction, actual_stop, requested_stop) -> bool:
    actual = _profit_lock_number(actual_stop)
    requested = _profit_lock_number(requested_stop)
    if actual is None or requested is None or actual <= 0 or requested <= 0:
        return False
    if direction == 'BUY':
        return actual >= requested - 1e-9
    if direction == 'SELL':
        return actual <= requested + 1e-9
    return False


def calculate_protective_profit_stop(direction, open_rate, units, profit_floor_usd):
    """Round the existing GOLD rate calculation toward stronger protection.

    This is price-difference P/L, not a guarantee of the broker's net fill.
    GOLD rates use the same two decimal places as the existing trade math.
    """
    try:
        entry, quantity, floor = (Decimal(str(value)) for value in
                                  (open_rate, units, profit_floor_usd))
        if not all(value.is_finite() for value in (entry, quantity, floor)):
            raise ValueError('Profit stop inputs must be finite')
        quantity = abs(quantity)
        if entry <= 0 or quantity <= 0 or floor < 0:
            raise ValueError('Profit stop needs positive entry/units and a nonnegative floor')
        if direction not in {'BUY', 'SELL'}:
            raise ValueError('Direction must be BUY or SELL')
        with localcontext() as context:
            context.prec = 40
            distance = floor / quantity
            rate = entry + distance if direction == 'BUY' else entry - distance
            rounded = rate.quantize(Decimal('0.01'), rounding=(
                ROUND_CEILING if direction == 'BUY' else ROUND_FLOOR))
        result = float(rounded)
        if not math.isfinite(result) or result <= 0:
            raise ValueError('Calculated profit stop must be positive and finite')
        return result
    except (InvalidOperation, TypeError, OverflowError) as exc:
        raise ValueError('Invalid profit stop inputs') from exc


def track_profit_stop_confirmation(current, *, confirmed):
    """Persist the first unprotected observation, never restart it on retries."""
    now = utc_now()
    if confirmed:
        current['brokerProfitStopConfirmed'] = True
        current.pop('profitStopUnconfirmedSinceUTC', None)
        return 0.0
    since = parse_datetime(current.get('profitStopUnconfirmedSinceUTC'))
    if since is None and current.get('brokerProfitStopConfirmed') is False:
        # Preserve time already spent waiting under V2. A previously confirmed
        # lower floor starts a new window when the ladder advances.
        since = parse_datetime(current.get('lastBrokerStopRequestedAtUTC'))
    if since is None or since > now:
        since = now
    current['brokerProfitStopConfirmed'] = False
    current['profitStopUnconfirmedSinceUTC'] = since.isoformat()
    return max(0.0, (now - since).total_seconds())

def should_request_stop_update(*, direction, desired_stop, actual_stop,
                               last_requested_stop, last_requested_at) -> tuple[bool, str]:
    desired = _profit_lock_number(desired_stop)
    actual = _profit_lock_number(actual_stop)
    last_requested = _profit_lock_number(last_requested_stop)
    if desired is None or desired <= 0 or direction not in {'BUY', 'SELL'}:
        return False, 'invalid requested stop'
    if actual is not None and actual <= 0:
        actual = None
    if last_requested is not None and last_requested <= 0:
        last_requested = None
    if actual_stop_covers_requested(direction, actual, desired):
        return False, 'broker stop already protected'
    if last_requested is None:
        return is_better_stop(direction, desired, actual), 'new safer stop'
    if is_better_stop(direction, last_requested, desired):
        return False, 'retaining higher protection from previous request'
    if actual_stop_covers_requested(direction, actual, last_requested):
        return is_better_stop(direction, desired, actual), 'profit floor advanced'
    requested_time = parse_datetime(last_requested_at)
    if requested_time is not None:
        age = (utc_now() - requested_time).total_seconds()
        if age < 12:
            return False, f'awaiting broker confirmation ({max(age, 0):.0f}s)'
    return is_better_stop(direction, desired, actual), 'retrying unconfirmed broker stop'

def missing_position_confirmed(observation_count: int, missing_seconds: float) -> bool:
    return int(observation_count) >= MISSING_POSITION_MIN_OBSERVATIONS and float(missing_seconds) >= MISSING_POSITION_GRACE_SECONDS

def should_soft_stop(current_pnl: float, max_loss_usd: float) -> bool:
    """Compare P/L with an already-negative loss limit; never negate twice."""
    loss_limit = float(max_loss_usd)
    if loss_limit >= 0.0:
        raise ValueError('max_loss_usd must be negative')
    return float(current_pnl) <= loss_limit

def should_take_profit(current_pnl: float) -> bool:
    """Fixed take-profit disabled; unlimited ladder controls profit."""
    return False

def _request_close(*, state: dict[str, Any], position_key: str, position_id: Any, instrument_id: int, reason: str, pnl: float) -> bool:
    if not DEMO_AUTO_CLOSE_ENABLED:
        print('DRY RUN: close not sent')
        return False
    success, http_status, response_payload = close_demo_position(position_id, instrument_id)
    current = state[position_key]
    current.update({'lastCloseRequestAtUTC': utc_now_iso(), 'lastCloseHttpStatus': http_status, 'lastCloseResponse': response_payload})
    if success:
        current.update({'state': 'CLOSE_REQUESTED', 'closeReason': reason, 'closeRequestedPnL': pnl})
        print('CLOSE REQUEST ACCEPTED:', reason)
    else:
        print('CLOSE REQUEST FAILED:', reason)
    save_state(state)
    return success

def _main_locked() -> int:
    print('\n' + '=' * 64)
    print('GOLD AGENT POSITION MANAGER')
    print('=' * 64)
    print('TRADING MODE:', ENVIRONMENT.mode)
    registry = load_registry()
    registered = registry.get('positions', {})
    open_registered = {str(key): value for key, value in registered.items() if isinstance(value, dict) and value.get('managedByAgent') and (str(value.get('status', '')).upper() == 'OPEN') and (str(value.get('asset', '')).upper() == 'GOLD')}
    if not open_registered:
        print('REGISTERED OPEN GOLD POSITIONS: 0; no position API reads needed')
        return 0
    scope = hashlib.sha256('\0'.join((ENVIRONMENT.mode, PORTFOLIO_URL, str(API_KEY or ''), str(USER_KEY or ''))).encode()).hexdigest()
    read_cache_file = Path(STATE_FILE).with_name(Path(STATE_FILE).stem + '_read_cache.json')
    reader = _PositionReadCache(read_cache_file, scope, open_registered)
    token = _POSITION_READ_CONTEXT.set(reader)
    try:
        portfolio_status, portfolio_payload, portfolio_text = get_json(PORTFOLIO_URL)
        if portfolio_status != 200 or not isinstance(portfolio_payload, dict):
            print('PORTFOLIO UNAVAILABLE:', portfolio_status, portfolio_text)
            return 1
        portfolio = portfolio_payload.get('data') or portfolio_payload.get('clientPortfolio') or portfolio_payload
        raw_positions = portfolio.get('positions') if isinstance(portfolio, dict) else None
        if not isinstance(raw_positions, list) or not all((isinstance(item, dict) for item in raw_positions)):
            print('INVALID PORTFOLIO POSITIONS')
            return 1
        actual_by_id = {str(position_id_from(position)): position for position in raw_positions if position_id_from(position) is not None}
        managed_ids = set(actual_by_id).intersection(open_registered)
        print('BROKER OPEN POSITIONS:', len(raw_positions))
        print('REGISTERED OPEN GOLD POSITIONS:', len(open_registered))
        print('MANAGED POSITIONS FOUND:', len(managed_ids))
        print('IGNORED MANUAL/NON-GOLD POSITIONS:', len(raw_positions) - len(managed_ids))
        pnl_status, pnl_payload, pnl_text = get_json(PNL_URL)
        pnl_available = pnl_status == 200 and isinstance(pnl_payload, (dict, list))
        if not pnl_available:
            print('PNL UNAVAILABLE: no exit or stop update will be sent', pnl_text)
        event_status = event_risk_status()
        print('EVENT RISK:', event_status['reason'])
        state = load_state()
        for position_key in sorted(managed_ids):
            position = actual_by_id[position_key]
            registry_info = open_registered[position_key]
            position_id = position_id_from(position)
            instrument_id = instrument_id_from(position)
            direction = direction_from_position(position, registry_info)
            if instrument_id != GOLD_INSTRUMENT_ID or direction not in {'BUY', 'SELL'}:
                print('SAFETY BLOCK FOR POSITION:', position_id)
                continue
            open_rate = first_value(position, 'openRate', 'avgOpenRate', 'avgPrice')
            units = first_value(position, 'units', 'initialUnits', 'lotCount')
            margin = registry_info.get('margin')
            if margin is None:
                margin = first_value(position, 'amount', 'initialAmountInDollars')
            try:
                margin_value = float(margin)
            except (TypeError, ValueError):
                margin_value = 50.0
            max_loss_usd = max_loss_usd_from_amount(margin_value)
            assert max_loss_usd < 0.0
            current_pnl = _profit_lock_number(find_position_pnl(pnl_payload, position_id)) if pnl_available else None
            old = state.get(position_key, {})
            if not isinstance(old, dict):
                old = {}
            current: dict[str, Any] = {**old, 'asset': 'GOLD', 'direction': direction, 'positionId': position_id, 'instrumentId': instrument_id, 'entryPrice': open_rate, 'units': units, 'margin': margin_value, 'currentBrokerStop': position.get('stopLossRate'), 'maxLossUsd': max_loss_usd, 'state': old.get('state', 'OPEN'), 'lastObservedAtUTC': utc_now_iso()}
            current.pop('missingSinceUTC', None)
            current.pop('missingObservationCount', None)
            state[position_key] = current
            print('\nPOSITION:', position_id, direction)
            print('P/L:', current_pnl, '| MAX LOSS:', max_loss_usd)
            if event_status['forceExit']:
                if str(current.get('state', '')).upper() == 'CLOSE_REQUESTED':
                    print('WAIT: high-impact event close already requested')
                    continue
                print('HIGH-IMPACT EVENT EXIT TRIGGERED')
                _request_close(state=state, position_key=position_key, position_id=position_id, instrument_id=instrument_id, reason='HIGH_IMPACT_EVENT_EXIT', pnl=float(current_pnl) if current_pnl is not None else 0.0)
                continue
            if current_pnl is None:
                print('HOLD: exact P/L unavailable')
                continue
            previous_peak = _profit_lock_number(old.get('peakProfit'))
            peak = max(previous_peak, current_pnl) if previous_peak is not None else current_pnl
            floor = calculate_profit_floor(peak)
            previous_floor = _profit_lock_number(old.get('profitFloor'))
            if previous_floor is not None and previous_floor >= 0:
                floor = previous_floor if floor is None else max(previous_floor, floor)
            current.update({'currentProfit': current_pnl, 'peakProfit': peak, 'profitFloor': floor})
            if peak != previous_peak or floor != previous_floor:
                # Persist a raised floor before any broker request can interrupt this cycle.
                save_state(state)
            print('PEAK / FLOOR:', peak, '/', floor)
            if str(current.get('state', '')).upper() == 'CLOSE_REQUESTED':
                print('WAIT: close already requested')
                continue
            if should_soft_stop(float(current_pnl), max_loss_usd):
                print('SOFT STOP TRIGGERED')
                _request_close(state=state, position_key=position_key, position_id=position_id, instrument_id=instrument_id, reason='SOFT_STOP_LOSS', pnl=float(current_pnl))
                continue
            if False and (should_take_profit(float(current_pnl))):
                print('TAKE PROFIT TRIGGERED')
                _request_close(state=state, position_key=position_key, position_id=position_id, instrument_id=instrument_id, reason='TAKE_PROFIT', pnl=float(current_pnl))
                continue
            if floor is None:
                print('HOLD: profit lock not armed')
                continue
            if float(current_pnl) <= (float(floor) + PROFIT_EXIT_GUARD_USD):
                print('TRAILING FLOOR TRIGGERED')
                _request_close(state=state, position_key=position_key, position_id=position_id, instrument_id=instrument_id, reason='TRAILING_PROFIT_EXIT', pnl=float(current_pnl))
                continue
            if BROKER_HARD_STOP_ENABLED:
                try:
                    desired_stop = calculate_protective_profit_stop(direction, open_rate, units, floor)
                except (TypeError, ValueError) as exc:
                    print('BROKER STOP CALCULATION FAILED:', exc)
                    desired_stop = None
                actual_stop = None if position.get('isNoStopLoss') is True else position.get('stopLossRate')
                confirmed = actual_stop_covers_requested(direction, actual_stop, desired_stop)
                previous_confirmation = (current.get('brokerProfitStopConfirmed'), current.get('profitStopUnconfirmedSinceUTC'))
                unconfirmed_seconds = track_profit_stop_confirmation(current, confirmed=confirmed)
                current['desiredProfitStop'] = desired_stop
                if previous_confirmation != (current.get('brokerProfitStopConfirmed'), current.get('profitStopUnconfirmedSinceUTC')):
                    # Commit the deadline before I/O, including an ambiguous
                    # timeout. A subprocess restart cannot reset this window.
                    save_state(state)
                print('BROKER PROFIT STOP:', 'CONFIRMED' if confirmed else 'NOT YET CONFIRMED', '| desired:', desired_stop, '| observed:', actual_stop)
                if not confirmed:
                    print(f'PROFIT STOP WAIT: {unconfirmed_seconds:.1f}s / {PROFIT_STOP_CONFIRMATION_TIMEOUT_SECONDS:.1f}s')
                    if unconfirmed_seconds >= PROFIT_STOP_CONFIRMATION_TIMEOUT_SECONDS:
                        print('PROFIT STOP CONFIRMATION TIMEOUT: requesting protective exit')
                        _request_close(state=state, position_key=position_key, position_id=position_id, instrument_id=instrument_id, reason='PROFIT_STOP_NOT_CONFIRMED', pnl=float(current_pnl))
                        continue
                if desired_stop is not None:
                    should_update, update_reason = should_request_stop_update(direction=direction, desired_stop=desired_stop, actual_stop=actual_stop, last_requested_stop=current.get('lastBrokerStopRequested'), last_requested_at=current.get('lastBrokerStopRequestedAtUTC'))
                    retry_at = _profit_lock_number(current.get('brokerStopRetryAt')) or 0
                    if should_update and retry_at > time.time():
                        should_update = False
                        update_reason = f'rejected stop retry cooldown: {retry_at - time.time():.1f}s' 
                    print('BROKER STOP:', update_reason)
                    if should_update:
                        success, response = update_demo_stop_loss(position_id, desired_stop)
                        if success:
                            current.update({'lastBrokerStopRequested': desired_stop, 'lastBrokerStopRequestedAtUTC': utc_now_iso(), 'lastBrokerStopResponse': response, 'brokerStopRetryAt': 0})
                        else:
                            retry_seconds = _profit_lock_number(response.get('_profitLockRetryAfterSeconds')) if isinstance(response, dict) else None
                            current['brokerStopRetryAt'] = time.time() + max(6.0, retry_seconds or 0)
                            print('BROKER PROFIT STOP NOT CONFIRMED: software floor remains active')
                        save_state(state)
            print('HOLD / LET PROFIT RUN')
        for position_key, registry_info in open_registered.items():
            if position_key in actual_by_id:
                continue
            previous = state.get(position_key, {})
            if not isinstance(previous, dict):
                previous = {}
            previous.update({'positionId': registry_info.get('positionId') or position_key, 'asset': 'GOLD', 'direction': registry_info.get('direction'), 'state': previous.get('state') or 'OPEN'})
            state[position_key] = previous
            if not pnl_available:
                print('MISSING BUT KEPT OPEN: PnL confirmation unavailable', position_key)
                continue
            if find_position_pnl(pnl_payload, previous['positionId']) is not None:
                previous.pop('missingSinceUTC', None)
                previous.pop('missingObservationCount', None)
                continue
            observed_at = utc_now()
            missing_since = parse_datetime(previous.get('missingSinceUTC')) or observed_at
            try:
                missing_count = int(previous.get('missingObservationCount', 0)) + 1
            except (TypeError, ValueError):
                missing_count = 1
            missing_seconds = max(0.0, (observed_at - missing_since).total_seconds())
            previous.update({'missingSinceUTC': missing_since.isoformat(), 'missingObservationCount': missing_count})
            print('MISSING POSITION:', position_key, 'observations', missing_count, 'seconds', round(missing_seconds, 1))
            if missing_position_confirmed(missing_count, missing_seconds):
                mark_position_closed(position_key)
                previous.update({'state': 'CLOSED_CONFIRMED', 'closedDetectedAtUTC': observed_at.isoformat()})
                print('CLOSED CONFIRMED AFTER GRACE PERIOD:', position_key)
        save_state(state)
        return 0 if pnl_available else 1
    finally:
        _POSITION_READ_CONTEXT.reset(token)

def main() -> int:
    with exclusive_file_lock(POSITION_ACTION_LOCK):
        return _main_locked()
if __name__ == '__main__':
    raise SystemExit(main())
