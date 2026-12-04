"""orchestrate dashboard API — the chip's REST backend under /api/plugins/orchestrate/.

The host mounts this router only for a plugin that ships ``dashboard/manifest.json`` with an
``api`` entry; ``PluginContext`` has no ``register_routes``/``register_api_route`` method, so the
in-process ``DesktopTelemetryBridge.register_routes`` path is a no-op on this host. The router
reads the SAME live ledger the hooks write to, reached through the loaded agent module's
``get_telemetry_handle()`` so both halves share one in-process object.
"""

from __future__ import annotations

import sys
from typing import Any, Optional

from fastapi import APIRouter, Query

router = APIRouter()


def _handle() -> Optional[Any]:
    """The live OrchestrationTelemetryHandle of the loaded agent plugin, or None."""
    for name in list(sys.modules):
        if not (name.startswith("hermes_plugins.orchestrate") or name == "orchestrate"):
            continue
        mod = sys.modules.get(name)
        getter = getattr(mod, "get_telemetry_handle", None)
        if callable(getter):
            try:
                handle = getter()
            except Exception:
                handle = None
            if handle is not None:
                return handle
    return None


def _unavailable() -> dict[str, Any]:
    return {
        "window": "session",
        "session_id": None,
        "primary_label": "Sol",
        "non_primary_pct": 0.0,
        "non_primary_pct_int": 0,
        "non_paid_pct": 0.0,
        "non_paid_pct_int": 0,
        "health": "idle",
        "health_reason": "orchestrate plugin not loaded in this process",
        "totals": {
            "in_new": 0, "cache_read": 0, "cache_write": 0, "out": 0,
            "reasoning": 0, "total": 0, "cache_hit_rate": None,
        },
        "compactions": 0,
        "compactions_deferred": 0,
        "loop_blocks": 0,
        "escalations": 0,
        "last_cache_bust": None,
        "routes": [],
    }


@router.get("/telemetry")
def telemetry(
    window: str = Query("session"),
    session_id: Optional[str] = Query(None),
) -> dict[str, Any]:
    """Session or rolling-24h token spread, cache health, and per-route breakdown."""
    handle = _handle()
    if handle is None:
        return _unavailable()
    win = "24h" if str(window or "").lower() in {"24h", "day", "daily"} else "session"
    try:
        return handle.ledger.snapshot(session_id=session_id or None, window=win)
    except Exception as exc:  # never break the chip on a snapshot error
        payload = _unavailable()
        payload["health"] = "warn"
        payload["health_reason"] = f"snapshot failed: {type(exc).__name__}"
        return payload


@router.post("/reset")
def reset(session_id: Optional[str] = Query(None)) -> dict[str, Any]:
    """Zero the current session's telemetry counters."""
    handle = _handle()
    if handle is None:
        return _unavailable()
    try:
        handle.ledger.reset_session(session_id=session_id or None)
        return handle.ledger.snapshot(session_id=session_id or None, window="session")
    except Exception as exc:
        payload = _unavailable()
        payload["health"] = "warn"
        payload["health_reason"] = f"reset failed: {type(exc).__name__}"
        return payload
