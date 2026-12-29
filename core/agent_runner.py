"""Single-instance scheduler for the clean dual-mode GOLD agent.

Position management has its own 10-second lane so slow news/AI calls cannot
silently stretch the risk-monitoring interval. Analysis, decision, reversal,
and entry run sequentially in a separate 60-second lane.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable

from config import (
    ACTIVE_ASSETS,
    ANALYSIS_INTERVAL_SECONDS,
    DEMO_EXECUTION_ENABLED,
    POSITION_CHECK_INTERVAL_SECONDS,
    REAL_TRADING_ENABLED,
    TRADING_MODE,
)
from json_store import exclusive_file_lock, load_json
from trading_environment import ENVIRONMENT

PROJECT_DIR = Path(__file__).resolve().parent
ORDER_STATE_FILE = PROJECT_DIR / ENVIRONMENT.order_state_file
REGISTRY_FILE = PROJECT_DIR / ENVIRONMENT.registry_file
RUNNER_LOCK_FILE = PROJECT_DIR / ".agent_runner.lock"


def run_script(script_name: str) -> bool:
    print("\n" + "=" * 60)
    print("RUNNING:", script_name)
    print("=" * 60)
    try:
        result = subprocess.run(
            [sys.executable, str(PROJECT_DIR / script_name)],
            cwd=PROJECT_DIR,
            check=False,
        )
    except OSError as exc:
        print("SCRIPT ERROR:", script_name, exc)
        return False
    if result.returncode == 0:
        print("DONE:", script_name)
        return True
    print("FAILED:", script_name, "RETURN CODE:", result.returncode)
    return False


def has_pending_order() -> bool:
    state = load_json(ORDER_STATE_FILE, {})
    return bool(
        isinstance(state, dict)
        and any(
            state.get(key)
            for key in ("pending", "submissionUncertain", "safetyBlock")
        )
    )


def needs_reconciliation() -> bool:
    registry = load_json(REGISTRY_FILE, {"positions": {}})
    positions = registry.get("positions", {}) if isinstance(registry, dict) else {}
    if not isinstance(positions, dict):
        return False
    return any(
        isinstance(position, dict)
        and position.get("managedByAgent")
        and str(position.get("asset", "")).upper() == "GOLD"
        and str(position.get("status", "")).upper() == "CLOSED"
        and position.get("finalPnL") is None
        for position in positions.values()
    )


def run_position_cycle() -> None:
    print("\n" + "#" * 60)
    print("10-SECOND POSITION CYCLE")
    print("#" * 60)
    if has_pending_order():
        run_script("check_order_status.py")
    run_script("position_manager.py")
    if needs_reconciliation():
        run_script("closed_trade_reconciler.py")


def run_analysis_cycle() -> None:
    print("\n" + "#" * 60)
    print("60-SECOND FRESH ANALYSIS + DECISION CYCLE")
    print("#" * 60)
    if not run_script("closed_trade_reconciler.py"):
        print("ENTRY BLOCKED: broker history/risk reconciliation failed")
        return
    technical_ok = run_script("technical_agent.py")
    news_ok = run_script("news_agent.py")
    if news_ok:
        run_script("ai_news_agent.py")
    run_script("macro_agent.py")
    if not technical_ok:
        print("DECISION/ENTRY BLOCKED: fresh technical analysis failed")
        return
    if not run_script("decision_engine.py"):
        print("REVERSAL/ENTRY BLOCKED: decision engine failed")
        return
    run_script("reversal_exit_manager.py")
    run_script("order_executor.py")


def periodic_loop(
    name: str,
    interval_seconds: int,
    action: Callable[[], None],
    stop_event: threading.Event,
    *,
    run_immediately: bool,
) -> None:
    next_run = time.monotonic() if run_immediately else time.monotonic() + interval_seconds
    while not stop_event.is_set():
        delay = max(0.0, next_run - time.monotonic())
        if stop_event.wait(delay):
            return
        started = time.monotonic()
        try:
            action()
        except Exception as exc:
            print(f"{name} LOOP ERROR:", exc)
        elapsed = time.monotonic() - started
        if elapsed > interval_seconds:
            print(f"{name} CYCLE OVERRUN: {elapsed:.1f}s > {interval_seconds}s")
            next_run = time.monotonic()
        else:
            next_run += interval_seconds


def main() -> int:
    os.chdir(PROJECT_DIR)
    try:
        lock_context = exclusive_file_lock(RUNNER_LOCK_FILE, blocking=False)
        lock_handle = lock_context.__enter__()
    except BlockingIOError:
        print("Another agent_runner.py is already running. Only one is allowed.")
        return 1

    try:
        lock_handle.seek(0)
        lock_handle.truncate()
        lock_handle.write(str(os.getpid()))
        lock_handle.flush()

        print("\n" + "=" * 70)
        print(f"CLEAN GOLD {TRADING_MODE} AGENT")
        print("=" * 70)
        print("ACTIVE ASSETS:", ACTIVE_ASSETS)
        print("TRADING MODE:", TRADING_MODE)
        print("REAL TRADING:", REAL_TRADING_ENABLED)
        print("DEMO EXECUTION:", DEMO_EXECUTION_ENABLED)
        print("POSITION CHECK:", POSITION_CHECK_INTERVAL_SECONDS, "seconds")
        print("FRESH ANALYSIS/DECISION:", ANALYSIS_INTERVAL_SECONDS, "seconds")
        print("Press CTRL+C to stop.")

        stop_event = threading.Event()

        def request_stop(signum: int, _frame: object) -> None:
            print(f"\nSTOPPING RUNNER: signal {signum}...")
            stop_event.set()

        previous_sigterm = signal.signal(signal.SIGTERM, request_stop)
        # Do one risk cycle before any new entry is considered.
        run_position_cycle()
        analysis_thread = threading.Thread(
            target=periodic_loop,
            args=(
                "ANALYSIS",
                ANALYSIS_INTERVAL_SECONDS,
                run_analysis_cycle,
                stop_event,
            ),
            kwargs={"run_immediately": True},
            name="gold-analysis-loop",
        )
        analysis_thread.start()
        try:
            periodic_loop(
                "POSITION",
                POSITION_CHECK_INTERVAL_SECONDS,
                run_position_cycle,
                stop_event,
                run_immediately=False,
            )
        except KeyboardInterrupt:
            print("\nSTOPPING RUNNER...")
            stop_event.set()
        analysis_thread.join()
        signal.signal(signal.SIGTERM, previous_sigterm)
        return 0
    finally:
        lock_context.__exit__(None, None, None)


if __name__ == "__main__":
    raise SystemExit(main())
