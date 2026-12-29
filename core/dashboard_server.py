"""Loopback-only GOLD control dashboard with read-only ETH/BTC observation."""

from __future__ import annotations

import argparse
import json
import mimetypes
import secrets
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from dashboard_data import build_dashboard_snapshot
from eth_observer import run_forever as run_eth_observer
from dashboard_control import (
    ControlError,
    apply_event_schedule,
    apply_settings,
    arm_real_mode,
    disable_execution,
    pause_entries,
    recent_audit,
    record_refusal,
    reset_risk_circuit,
    restart_runner,
    resume_entries,
    start_runner,
    stop_runner,
    select_trading_mode,
)

PROJECT_DIR = Path(__file__).resolve().parent
ASSET_DIR = PROJECT_DIR / "dashboard"
LOOPBACK_HOST = "127.0.0.1"
DEFAULT_PORT = 8765


class DashboardHandler(BaseHTTPRequestHandler):
    server_version = "GoldDashboard/1.0"

    def log_message(self, format: str, *args: Any) -> None:
        print("DASHBOARD:", format % args)

    def _send_headers(self, status: int, content_type: str, length: int) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self'; "
            "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'",
        )
        self.end_headers()

    def _send_bytes(self, payload: bytes, content_type: str, status: int = 200) -> None:
        self._send_headers(status, content_type, len(payload))
        self.wfile.write(payload)

    def _send_json(self, payload: Any, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
        self._send_bytes(body, "application/json; charset=utf-8", status)

    def _send_asset(self, relative_path: str) -> None:
        target = (ASSET_DIR / relative_path).resolve()
        try:
            target.relative_to(ASSET_DIR.resolve())
        except ValueError:
            self._send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)
            return
        if not target.is_file():
            self._send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)
            return
        content_type = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        if content_type.startswith("text/") or content_type in {
            "application/javascript",
            "application/json",
        }:
            content_type += "; charset=utf-8"
        self._send_bytes(target.read_bytes(), content_type)

    def _control_token(self) -> str:
        return str(getattr(self.server, "control_token", ""))

    def _request_is_local(self) -> bool:
        host = str(self.headers.get("Host") or "").split(":", 1)[0].lower()
        if host not in {"127.0.0.1", "localhost"}:
            return False
        origin = str(self.headers.get("Origin") or "")
        if not origin:
            return True
        return origin.startswith("http://127.0.0.1:") or origin.startswith("http://localhost:")

    def _read_json_body(self) -> dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError as exc:
            raise ControlError("Invalid request length") from exc
        if length <= 0 or length > 131072:
            raise ControlError("Request body must be between 1 byte and 128 KB")
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ControlError("Request body must be valid JSON") from exc
        if not isinstance(payload, dict):
            raise ControlError("Request body must be a JSON object")
        return payload

    @staticmethod
    def _require_confirmation(payload: dict[str, Any], phrase: str) -> None:
        if payload.get("confirmation") != phrase:
            raise ControlError(f"Type {phrase} to confirm this action")

    def do_GET(self) -> None:  # noqa: N802 - stdlib handler API
        route = urlparse(self.path).path
        if route == "/api/health":
            self._send_json({"ok": True, "mode": "local-full-control"})
            return
        if route == "/api/session":
            self._send_json({"controlToken": self._control_token()})
            return
        if route == "/api/snapshot":
            try:
                snapshot = build_dashboard_snapshot()
                snapshot["audit"] = recent_audit()
                self._send_json(snapshot)
            except Exception as exc:
                self._send_json(
                    {"error": "snapshot unavailable", "detail": str(exc)},
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                )
            return
        if route in {"/", "/index.html"}:
            self._send_asset("index.html")
            return
        if route.startswith("/assets/"):
            self._send_asset(route.removeprefix("/assets/"))
            return
        self._send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:  # noqa: N802 - stdlib handler API
        route = urlparse(self.path).path
        action = route.rsplit("/", 1)[-1]
        try:
            if not self._request_is_local():
                raise ControlError("Local-origin check failed")
            supplied = self.headers.get("X-Dashboard-Token") or ""
            if not secrets.compare_digest(supplied, self._control_token()):
                raise ControlError("Dashboard control token is missing or invalid")
            payload = self._read_json_body()
            if route == "/api/control/pause":
                result = pause_entries(str(payload.get("reason") or "Paused from local dashboard"))
            elif route == "/api/control/resume":
                result = resume_entries()
            elif route == "/api/control/start":
                self._require_confirmation(payload, "START")
                result = start_runner()
            elif route == "/api/control/stop":
                self._require_confirmation(payload, "STOP")
                result = stop_runner()
            elif route == "/api/control/restart":
                self._require_confirmation(payload, "RESTART")
                result = restart_runner()
            elif route == "/api/control/reset-circuit":
                self._require_confirmation(payload, "RESET CIRCUIT")
                result = reset_risk_circuit()
            elif route == "/api/mode/select":
                requested_mode = str(payload.get("mode") or "").upper()
                self._require_confirmation(payload, f"SELECT {requested_mode}")
                result = select_trading_mode(requested_mode)
            elif route == "/api/mode/arm-real":
                self._require_confirmation(payload, "ENABLE REAL GOLD")
                if payload.get("acknowledgeRealMoneyRisk") is not True:
                    raise ControlError("Real-money risk acknowledgement is required")
                result = arm_real_mode()
            elif route == "/api/mode/disable":
                self._require_confirmation(payload, "DISABLE EXECUTION")
                result = disable_execution()
            elif route == "/api/settings/apply":
                self._require_confirmation(payload, "APPLY SETTINGS")
                result = apply_settings(payload.get("settings"))
            elif route == "/api/events/apply":
                self._require_confirmation(payload, "APPLY EVENTS")
                result = apply_event_schedule(payload.get("schedule"))
            else:
                self._send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)
                return
            self._send_json({"ok": True, "result": result})
        except ControlError as exc:
            record_refusal(action, str(exc))
            self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.CONFLICT)
        except Exception:
            record_refusal(action, "Unexpected internal error")
            self._send_json(
                {"ok": False, "error": "Unexpected internal control error"},
                HTTPStatus.INTERNAL_SERVER_ERROR,
            )


def build_server(port: int = DEFAULT_PORT) -> ThreadingHTTPServer:
    if int(port) != 0 and not 1024 <= int(port) <= 65535:
        raise ValueError("Dashboard port must be between 1024 and 65535")
    server = ThreadingHTTPServer((LOOPBACK_HOST, int(port)), DashboardHandler)
    server.control_token = secrets.token_urlsafe(32)  # type: ignore[attr-defined]
    return server


def main() -> int:
    parser = argparse.ArgumentParser(description="Local GOLD Demo/Real dashboard")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    args = parser.parse_args()
    server = build_server(args.port)
    eth_stop_event = threading.Event()
    eth_thread = threading.Thread(
        target=run_eth_observer,
        args=(eth_stop_event,),
        name="eth-read-only-observer",
        daemon=True,
    )
    eth_thread.start()
    print("GOLD CONTROL DASHBOARD")
    print(f"LOCAL ONLY: http://{LOOPBACK_HOST}:{args.port}")
    print("CONTROL MODE: FULL DEMO/REAL CONTROL · REAL REQUIRES EXPLICIT ARM")
    print("ETH DISPLAY: READ ONLY · TECHNICAL / MACRO / NEWS · NO TRADE ACCESS")
    print("BTC DISPLAY: READ ONLY · TECH 65% / MACRO 20% / AI NEWS 15% · NO TRADE ACCESS")
    print("BTC TIMEFRAMES: LIVE 1M + 15M / 1H / 4H / 1D")
    print("Press CTRL+C to stop the dashboard. The trading runner is separate.")
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        print("\nSTOPPING DASHBOARD...")
    finally:
        eth_stop_event.set()
        eth_thread.join(timeout=2)
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
