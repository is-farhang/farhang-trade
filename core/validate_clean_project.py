"""Static and offline validation for the clean deliverable."""

from __future__ import annotations

import ast
import importlib.util
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
REQUIRED = {
    ".env.example",
    ".gitignore",
    "CHANGELOG_CLEAN.md",
    "CHECKLIST_FA.md",
    "DASHBOARD_GUIDE_FA.md",
    "README.md",
    "agent_position_registry.py",
    "agent_runner.py",
    "ai_news_agent.py",
    "broker_stop_manager.py",
    "check_demo_status.py",
    "check_order_status.py",
    "closed_trade_reconciler.py",
    "config.py",
    "decision_engine.py",
    "dashboard_control.py",
    "dashboard_data.py",
    "dashboard_server.py",
    "demo_executor.py",
    "event_risk_guard.py",
    "high_impact_events.json",
    "INSTALL_FA.txt",
    "json_store.py",
    "market_gap_guard.py",
    "macro_agent.py",
    "news_agent.py",
    "operator_settings.py",
    "order_executor.py",
    "position_manager.py",
    "real_trading_guard.py",
    "requirements.txt",
    "reversal_exit_manager.py",
    "risk_circuit_breaker.py",
    "runtime_control.py",
    "start_dashboard.command",
    "reset_risk_circuit.py",
    "technical_agent.py",
    "test_clean_agent.py",
    "test_dashboard.py",
    "trade_guard.py",
    "trading_math.py",
    "trading_environment.py",
    "trading_credentials.py",
}
FORBIDDEN_ACTIVE_TERMS = (
    "DJ30",
    "economic_calendar_agent",
    "market_context",
    "trading_schedule",
    "entry_guard",
)


def main() -> int:
    failures: list[str] = []
    warnings: list[str] = []
    names = {path.name for path in ROOT.iterdir() if path.is_file()}
    missing = sorted(REQUIRED - names)
    if missing:
        failures.append("missing required files: " + ", ".join(missing))

    for relative in ("dashboard/index.html", "dashboard/styles.css", "dashboard/app.js"):
        if not (ROOT / relative).is_file():
            failures.append(f"missing dashboard asset: {relative}")

    for path in sorted(ROOT.glob("*.py")):
        try:
            source = path.read_text(encoding="utf-8")
            ast.parse(source, filename=str(path))
        except (OSError, SyntaxError) as exc:
            failures.append(f"{path.name}: {exc}")
            continue
        if path.name not in {"validate_clean_project.py"}:
            for term in FORBIDDEN_ACTIVE_TERMS:
                if term in source:
                    failures.append(f"{path.name}: forbidden active term {term}")

    env_text = (ROOT / ".env.example").read_text(encoding="utf-8")
    for line in env_text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        if key != "ETORO_ENVIRONMENT" and value.strip():
            failures.append(f".env.example contains a value for {key}")

    try:
        import json

        schedule = json.loads((ROOT / "high_impact_events.json").read_text(encoding="utf-8"))
        if not isinstance(schedule.get("events"), list) or not schedule.get("events"):
            failures.append("high-impact event schedule is empty")
        if not schedule.get("coverageThroughUTC"):
            failures.append("high-impact event schedule has no coverage limit")
    except (OSError, ValueError, AttributeError) as exc:
        failures.append(f"high_impact_events.json: {exc}")

    for dependency in ("requests", "dotenv", "openai"):
        if importlib.util.find_spec(dependency) is None:
            warnings.append(f"dependency not installed in this environment: {dependency}")

    try:
        from operator_settings import load_operator_settings

        load_operator_settings(strict=True)
    except Exception as exc:
        failures.append(f"operator settings invalid: {exc}")

    test_environment = dict(os.environ)
    test_environment["AGENT_IGNORE_OPERATOR_SETTINGS"] = "1"
    result = subprocess.run(
        [sys.executable, "-m", "unittest", "-v", "test_clean_agent", "test_dashboard"],
        cwd=ROOT,
        env=test_environment,
        check=False,
    )
    if result.returncode != 0:
        failures.append("offline unit tests failed")

    print("\n" + "=" * 64)
    print("CLEAN PROJECT VALIDATION")
    print("=" * 64)
    for warning in warnings:
        print("WARNING:", warning)
    if failures:
        for failure in failures:
            print("FAIL:", failure)
        return 1
    print("PASS: structure, syntax, secrets, strategy, risk, freshness, and JSON tests")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
