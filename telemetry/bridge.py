"""Desktop REST route registration and throttled live event push bridge."""

from __future__ import annotations

import threading
import time
from typing import Any

from .config import TelemetryConfig
from .ledger import TelemetryLedger


def _load_broadcaster():
    for mod_name in (
        "hermes_cli.plugin_events",   # the sanctioned door: broadcast_plugin_event(plugin_id, event, payload)
        "hermes_cli.desktop_bridge",
        "hermes_cli.plugins",
        "hermes_cli.web_server",
    ):
        try:
            mod = __import__(mod_name, fromlist=["broadcast_plugin_event"])
            fn = getattr(mod, "broadcast_plugin_event", None)
            if callable(fn):
                return fn
        except Exception:
            continue
    return None


class DesktopTelemetryBridge:
    """Connects TelemetryLedger to Desktop REST routes + throttled push events."""

    def __init__(self, config: TelemetryConfig, ledger: TelemetryLedger) -> None:
        self._config = config
        self._ledger = ledger
        self._broadcaster = _load_broadcaster()
        self._lock = threading.Lock()
        self._last_push_ts: float = 0.0
        self._pending_timer: threading.Timer | None = None

    def get_telemetry(
        self, window: str = "session", session_id: str | None = None
    ) -> dict[str, Any]:
        win = "24h" if window == "24h" else "session"
        return self._ledger.snapshot(session_id=session_id, window=win)

    def post_reset(self, session_id: str | None = None) -> dict[str, Any]:
        self._ledger.reset_session(session_id=session_id)
        return self._ledger.snapshot(session_id=session_id, window="session")

    def register_routes(self, ctx: Any) -> None:
        """Mount /api/plugins/orchestrate/telemetry and /reset if the host supports it."""
        for attr in ("register_dashboard_route", "register_api_route", "register_route"):
            registrar = getattr(ctx, attr, None)
            if callable(registrar):
                registrar("GET", "/telemetry", self.get_telemetry)
                registrar("POST", "/reset", self.post_reset)
                return

        router_registrar = getattr(ctx, "register_dashboard_router", None)
        if callable(router_registrar):
            try:
                from fastapi import APIRouter  # type: ignore

                router = APIRouter()
                router.add_api_route("/telemetry", self.get_telemetry, methods=["GET"])
                router.add_api_route("/reset", self.post_reset, methods=["POST"])
                router_registrar(router)
            except Exception:
                pass

    def schedule_push(self, session_id: str | None = None) -> None:
        if self._broadcaster is None:
            return

        min_gap = max(0.05, self._config.broadcast_min_interval_ms / 1000.0)
        now = time.monotonic()

        with self._lock:
            elapsed = now - self._last_push_ts
            if elapsed >= min_gap:
                self._last_push_ts = now
                self._emit(session_id)
                return
            if self._pending_timer is not None:
                return
            delay = min_gap - elapsed
            timer = threading.Timer(delay, self._flush_pending, args=(session_id,))
            timer.daemon = True
            self._pending_timer = timer
            timer.start()

    def _flush_pending(self, session_id: str | None) -> None:
        with self._lock:
            self._pending_timer = None
            self._last_push_ts = time.monotonic()
        self._emit(session_id)

    def _emit(self, session_id: str | None) -> None:
        if self._broadcaster is None:
            return
        try:
            payload = {
                "session": self._ledger.snapshot(session_id=session_id, window="session"),
                "24h": self._ledger.snapshot(session_id=session_id, window="24h"),
            }
            self._broadcaster(self._config.plugin_id, "telemetry.updated", payload)
        except Exception:
            pass
