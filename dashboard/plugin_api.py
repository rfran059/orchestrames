"""orchestrate dashboard API — the chip's REST backend under /api/plugins/orchestrate/.

The host mounts this router only for a plugin that ships ``dashboard/manifest.json`` with an
``api`` entry; ``PluginContext`` has no ``register_routes``/``register_api_route`` method, so the
in-process ``DesktopTelemetryBridge.register_routes`` path is a no-op on this host. The router
reads the SAME live ledger the hooks write to, reached through the loaded agent module's
``get_telemetry_handle()`` so both halves share one in-process object.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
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


# -------------------------------------------------------------------------------------- tab API
# The Orchestration tab reads these. They are file-backed (see dashboard/_aggregate.py) so they work
# even when this dashboard process has not loaded the plugin, which is the common cold-start case.

def _aggregate():  # imported lazily so a dashboard that never opens the tab pays nothing
    try:
        from . import _aggregate as agg  # imported as part of the package
    except ImportError:  # Hermes loads plugin_api.py directly
        import importlib.util as _ilu
        import sys as _sys

        name = "orchestrate_dashboard_aggregate"
        agg = _sys.modules.get(name)
        if agg is None:
            here = Path(__file__).resolve().parent
            spec = _ilu.spec_from_file_location(name, here / "_aggregate.py")
            if spec is None or spec.loader is None:
                raise ImportError("cannot load _aggregate.py")
            agg = _ilu.module_from_spec(spec)
            _sys.modules[name] = agg
            spec.loader.exec_module(agg)
    return agg


@router.post("/setting")
def set_setting(body: dict[str, Any]) -> dict[str, Any]:
    """Apply ONE orchestrate setting to config.yaml through the audited writer.

    The single mutation endpoint for this plugin. Validation lives in
    `_aggregate.apply_setting` so an editing UI cannot bypass it, and every successful write leaves
    a timestamped backup beside config.yaml.
    """
    key = str(body.get("key") or "").strip()
    if not key:
        return {"ok": False, "error": "body must include 'key'"}
    if "value" not in body:
        return {"ok": False, "error": "body must include 'value'"}
    try:
        # `served_models` rides along so a model swap can be validated against the live catalogue
        # rather than trusting the string the browser sent.
        return _aggregate().apply_setting(key, body["value"],
                                          {"served_models": body.get("served_models") or []})
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


@router.post("/remedy")
def remedy(body: dict[str, Any]) -> dict[str, Any]:
    """Run a remediation offered by a failing health check.

    Kept separate from /setting: a remedy acknowledges a recorded gap, it does not change config.
    Validation lives in `_aggregate.apply_remedy`, which accepts only declared kinds.
    """
    kind = str(body.get("kind") or "").strip()
    if not kind:
        return {"ok": False, "error": "body must include 'kind'"}
    try:
        return _aggregate().apply_remedy(kind, body.get("payload") or {})
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


@router.get("/overview")
def overview() -> dict[str, Any]:
    """Everything the Orchestration tab renders, in one payload.

    The Basalt probe is done HERE, through the plugin's cached health monitor, so the role-intent
    comparison knows whether Basalt is up. The aggregate itself never makes a network call, and the
    monitor's TTL means this does not probe once per poll.
    """
    # ONE probe, read twice. `url` is bound up front so it cannot be referenced before assignment
    # when the probe path raises -- that UnboundLocalError collapsed the whole payload to an error.
    online: bool | None = None
    served: list[str] = []
    loaded: list[str] = []
    # Bound up front for the same reason as `url`: referencing it after a failed probe would raise
    # UnboundLocalError and collapse the whole payload to an error page.
    served_context: dict[str, int] = {}
    url = ""
    agg = None
    try:
        from ..health import BasaltHealthMonitor

        agg = _aggregate()
        url = str(agg.read_settings().get("basalt_health_url") or "")
        if url:
            probe = BasaltHealthMonitor().check(url, timeout_s=0.75, ttl_s=15.0)
            online = bool(probe.online)
            # Reachability alone is not enough: a server serving different model ids answers 200
            # and then 404s every dispatch, which is worse than being down.
            served = list(getattr(probe, "models", None) or ())
            # A registered alias is not a resident profile. The health check needs to know which
            # profile is actually LOADED, because a retired one reconfigures the engine.
            loaded = list(getattr(probe, "loaded_models", None) or ())
            # Fetch the catalogue's OWN context figures. The endpoint is the source of truth, so the
            # Config table can show what each model really has instead of a stored value that goes
            # stale whenever the engine is re-provisioned.
            try:
                from ..settings import served_context_from_url  # type: ignore
                served_context = served_context_from_url(url, timeout_s=1.5)
            except Exception:
                served_context = {}
    except Exception:
        # An unreachable or unparseable probe must not fail the whole page; `None` makes the
        # role cards state that intent is unknown rather than assert a wrong one.
        online = None
    if agg is None:
        try:
            agg = _aggregate()
        except Exception as exc:
            return {
                "error": f"{type(exc).__name__}: {exc}",
                "generated_at": None,
                "overview": {}, "routes": [], "timeline": [],
                "budget": {}, "gates": {}, "config": {}, "capacity": {},
                "health": {"checks": [], "passed": 0, "failed": 0, "ok": False,
                           "status": "fail"},
                "write_intent": {"supported": False, "reason": "aggregate failed"},
            }
    try:
        return agg.overview(basalt_online=online, served_models=served, loaded_models=loaded,
                            served_context=served_context)
    except Exception as exc:
        return {
            "error": f"{type(exc).__name__}: {exc}",
            "generated_at": None,
            "overview": {}, "routes": [], "timeline": [],
            "budget": {}, "gates": {}, "config": {},
            "health": {"checks": [], "passed": 0, "failed": 0, "ok": False,
                       "status": "fail"},
            "write_intent": {"supported": False, "reason": "aggregate failed"},
        }


@router.get("/timeline")
def timeline(limit: int = Query(200, ge=1, le=2000)) -> dict[str, Any]:
    """Ledger events, newest first."""
    try:
        agg = _aggregate()
        ledger = agg.read_ledger()
        rows = agg._timeline(ledger, limit=limit)
        return {"count": len(rows), "events": rows}
    except Exception as exc:
        return {"count": 0, "events": [], "error": f"{type(exc).__name__}: {exc}"}


@router.get("/health")
def health() -> dict[str, Any]:
    """Invariant checks only — the machine-checkable 'is orchestration working' view."""
    try:
        return _aggregate().overview()["health"]
    except Exception as exc:
        return {"checks": [], "ok": False, "status": "fail",
                "error": f"{type(exc).__name__}: {exc}"}


@router.get("/probe")
def probe() -> dict[str, Any]:
    """Live Basalt reachability. The ONLY route here that touches the network."""
    try:
        agg = _aggregate()
        url = agg.read_settings().get("basalt_health_url")
        import urllib.request

        started = time.monotonic()
        if not url:
            return {"url": None, "online": False, "status_code": None,
                    "latency_ms": 0, "error": "no basalt_health_url configured"}
        try:
            req = urllib.request.Request(str(url), headers={"Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=1.5) as resp:
                raw_code = getattr(resp, "status", None) or resp.getcode() or 0
                code_int = int(raw_code)
                # Read the model LIST, not just 256 bytes of it. A reachable server offering the
                # wrong model id is worse than an offline one: every dispatch 404s instantly and the
                # health panel would otherwise report the alias as fine.
                body = resp.read()
            online = 200 <= code_int < 300
            served: list[str] = []
            served_context: dict[str, int] = {}
            if online:
                try:
                    payload = json.loads(body.decode("utf-8", "replace"))
                    served = [str(m.get("id")) for m in (payload.get("data") or [])
                              if isinstance(m, dict) and m.get("id")]
                    # The endpoint OWNS the context window: read it here rather than trusting a
                    # per-entry value in config, which goes stale on every re-provision.
                    from ..settings import parse_served_context  # type: ignore
                    served_context = parse_served_context(payload)
                except Exception:
                    served = []
                    served_context = {}
            return {"url": str(url), "online": online, "status_code": code_int,
                    "latency_ms": int((time.monotonic() - started) * 1000),
                    "served_models": served,
                    "served_context": served_context}
        except Exception as exc:
            return {"url": str(url), "online": False, "status_code": None,
                    "latency_ms": int((time.monotonic() - started) * 1000),
                    "error": type(exc).__name__}
    except Exception as exc:
        return {"url": None, "online": False,
                "error": f"{type(exc).__name__}: {exc}"}
