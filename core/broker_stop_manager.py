"""Update a managed position's stop in the selected eToro environment."""
from __future__ import annotations
import json
import uuid
import math
import time
from datetime import timezone
from email.utils import parsedate_to_datetime
from typing import Any
import requests
from config import API_TIMEOUT_SECONDS
from trading_math import calculate_locked_profit_stop
from trading_environment import ENVIRONMENT
from trading_credentials import credentials_for_mode
CREDENTIALS = credentials_for_mode(ENVIRONMENT.mode)
API_KEY = CREDENTIALS.api_key
USER_KEY = CREDENTIALS.user_key
POSITION_URL = ENVIRONMENT.position_base_url

def get_headers(request_id: str | None=None) -> dict[str, str | None]:
    return {'x-api-key': API_KEY, 'x-user-key': USER_KEY, 'x-request-id': request_id or str(uuid.uuid4()), 'Content-Type': 'application/json'}

def _stop_retry_delay(headers) -> float:
    values = {str(k).lower(): v for k, v in headers.items()}
    raw = values.get('retry-after')
    try:
        seconds = float(raw)
        if math.isfinite(seconds):
            return max(6.0, seconds)
    except (TypeError, ValueError, OverflowError):
        pass
    if raw:
        try:
            parsed = parsedate_to_datetime(str(raw))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return max(6.0, parsed.timestamp() - time.time())
        except (TypeError, ValueError, OverflowError):
            pass
    return 6.0


def update_demo_stop_loss(position_id: int | str, stop_loss_rate: float) -> tuple[bool, dict[str, Any] | None]:
    """Request a safer stop-loss rate for an existing managed position.

    eToro accepts this update asynchronously. A 202 response is treated as an

    accepted request. A 200 response is also accepted defensively in case the

    API returns a synchronous success variant.

    """
    url = f'{POSITION_URL}/{position_id}'
    request_id = str(uuid.uuid4())
    payload = {'stopLossRate': float(stop_loss_rate), 'stopLossType': "trailing", 'clearTakeProfit': True}
    print('\n' + '=' * 50)
    print('BROKER STOP UPDATE')
    print('=' * 50)
    print('POSITION ID:', position_id)
    print('TRADING MODE:', ENVIRONMENT.mode)
    print('NEW STOP LOSS:', stop_loss_rate)
    print('REQUEST ID:', request_id)
    try:
        response = requests.patch(url, headers=get_headers(request_id), json=payload, timeout=API_TIMEOUT_SECONDS)
    except requests.RequestException as exc:
        print('PATCH REQUEST ERROR:', exc)
        return (False, None)
    print('PATCH HTTP:', response.status_code)
    try:
        data = response.json()
    except ValueError:
        data = None
    if data is not None:
        print('RESPONSE:', json.dumps(data, indent=2, ensure_ascii=False))
    elif response.text:
        print('RESPONSE:', response.text)
    if response.status_code in {200, 202}:
        print('BROKER STOP UPDATE ACCEPTED')
        return (True, data)
    print('BROKER STOP UPDATE REJECTED')
    details = dict(data) if isinstance(data, dict) else {'response': data}
    details['_profitLockRetryAfterSeconds'] = _stop_retry_delay(getattr(response, 'headers', {}))
    return (False, details)
if __name__ == '__main__':
    print('\n' + '=' * 55)
    print('BROKER PROFIT STOP MATH TEST')
    print('=' * 55)
    for direction in ('BUY', 'SELL'):
        print('\nDIRECTION:', direction)
        for floor in (1.0, 2.0, 4.0, 8.0, 16.0):
            stop = calculate_locked_profit_stop(direction=direction, open_rate=4600.0, units=0.21739, profit_floor_usd=floor)
            print(f'FLOOR ${floor:.2f} -> STOP {stop}')
    print('\nNO API REQUEST SENT.')
    print('=' * 55)
