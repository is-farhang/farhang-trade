"""Fail-closed protection around scheduled high-impact USD events."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from json_store import JsonReadError, load_json
from operator_settings import load_operator_settings

PROJECT_DIR = Path(__file__).resolve().parent
EVENT_SCHEDULE_FILE = PROJECT_DIR / "high_impact_events.json"


def parse_datetime(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _blocked(reason: str) -> dict[str, Any]:
    return {
        "entryBlocked": True,
        "forceExit": False,
        "reason": reason,
        "event": None,
        "secondsToEvent": None,
    }


def event_risk_status(
    *,
    now: datetime | None = None,
    schedule_file: str | Path = EVENT_SCHEDULE_FILE,
) -> dict[str, Any]:
    """Return entry/exit protection status for the current UTC time.

    A missing, corrupt, malformed, or expired schedule blocks new entries. It
    never forces existing positions closed unless a valid active event exists.
    """

    observed_at = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    settings = load_operator_settings()
    entry_before = float(settings["HIGH_IMPACT_ENTRY_BLOCK_BEFORE_SECONDS"])
    entry_after = float(settings["HIGH_IMPACT_ENTRY_BLOCK_AFTER_SECONDS"])
    force_exit_before = float(settings["HIGH_IMPACT_FORCE_EXIT_BEFORE_SECONDS"])
    try:
        schedule = load_json(schedule_file, None)
    except JsonReadError as exc:
        return _blocked(f"EVENT CALENDAR UNREADABLE: {exc}")
    if not isinstance(schedule, dict):
        return _blocked("EVENT CALENDAR MISSING OR INVALID")

    coverage = parse_datetime(schedule.get("coverageThroughUTC"))
    events = schedule.get("events")
    if coverage is None or not isinstance(events, list):
        return _blocked("EVENT CALENDAR SCHEMA INVALID")
    if observed_at > coverage:
        return _blocked(
            "EVENT CALENDAR EXPIRED: update high_impact_events.json before entry"
        )

    active: list[tuple[float, dict[str, Any], datetime]] = []
    for event in events:
        if not isinstance(event, dict):
            return _blocked("EVENT CALENDAR CONTAINS AN INVALID EVENT")
        event_time = parse_datetime(event.get("timestampUTC"))
        if event_time is None or not str(event.get("name") or "").strip():
            return _blocked("EVENT CALENDAR CONTAINS AN INVALID EVENT")
        seconds_to_event = (event_time - observed_at).total_seconds()
        if (
            -entry_after
            <= seconds_to_event
            <= entry_before
        ):
            active.append((abs(seconds_to_event), event, event_time))

    if not active:
        return {
            "entryBlocked": False,
            "forceExit": False,
            "reason": "No scheduled high-impact USD event window",
            "event": None,
            "secondsToEvent": None,
        }

    _, event, event_time = min(active, key=lambda item: item[0])
    seconds_to_event = (event_time - observed_at).total_seconds()
    force_exit = (
        -entry_after
        <= seconds_to_event
        <= force_exit_before
    )
    name = str(event["name"])
    when = "in" if seconds_to_event >= 0 else "ago"
    minutes = abs(seconds_to_event) / 60.0
    return {
        "entryBlocked": True,
        "forceExit": force_exit,
        "reason": f"HIGH-IMPACT EVENT: {name} {when} {minutes:.1f}m",
        "event": event,
        "secondsToEvent": seconds_to_event,
    }


def entry_allowed_for_event(
    *, now: datetime | None = None, schedule_file: str | Path = EVENT_SCHEDULE_FILE
) -> tuple[bool, str]:
    status = event_risk_status(now=now, schedule_file=schedule_file)
    return not bool(status["entryBlocked"]), str(status["reason"])
