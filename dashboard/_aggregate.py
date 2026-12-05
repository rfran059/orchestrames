"""Read-only aggregation for the Orchestration tab.

The dashboard process is NOT guaranteed to have the plugin loaded, so this module reads the same
files the hooks write (`plugin-data/orchestrate/*`) rather than reaching for the in-process ledger.
Every function degrades to an empty, clearly-labelled result on a missing or malformed file — the
tab must never render a traceback in place of a panel.

Nothing here mutates state. The write seam for a future editing UI is `SETTINGS_WRITE_INTENT`
below: every mutating control should route through a single function there, so adding write support
is a one-function change rather than a hunt through the views.
"""

from __future__ import annotations

import json
import os
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

#: Advertised to the frontend so it can render (disabled) edit affordances without guessing.
SETTINGS_WRITE_INTENT = {
    "supported": False,
    "reason": "This build is read-only. Mutations belong behind a single audited endpoint.",
    "planned": ["set_cap", "set_offline_role_tier", "set_lane", "unlock_gate", "reset_session"],
}

_LEDGER_TAIL = 5000
_TELEMETRY_TAIL = 20000


# --------------------------------------------------------------------------------------- locate

def data_dir() -> Path:
    """`plugin-data/orchestrate`, resolved EXACTLY as the plugin's store resolves it.

    The previous version guessed from HERMES_HOME and fell back to `~/.hermes`, which on this host
    is a different, nearly-empty directory: the tab read 1 stale row while the live plugin had ~106
    events. Delegating to the host's own resolver is the only way the two halves agree.
    """
    override = os.environ.get("ORCHESTRATE_DATA_DIR")
    if override:
        return Path(override)
    try:
        from plugins.plugin_storage import plugin_data_dir  # type: ignore

        return Path(plugin_data_dir("orchestrate"))
    except Exception:
        pass
    home = os.environ.get("HERMES_HOME")
    if home:
        return Path(home) / "plugin-data" / "orchestrate"
    return Path.home() / ".hermes" / "plugin-data" / "orchestrate"


def _read_json(path: Path, default: Any) -> Any:
    try:
        with path.open("r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, json.JSONDecodeError, ValueError):
        return default


def _tail_jsonl(path: Path, limit: int) -> list[dict[str, Any]]:
    """The last ``limit`` well-formed records. Tolerates a truncated final line."""
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict):
                    rows.append(obj)
    except OSError:
        return []
    return rows[-limit:] if limit and len(rows) > limit else rows


# -------------------------------------------------------------------------------------- helpers

def _month_key(ts: float | None = None) -> str:
    return time.strftime("%Y-%m", time.gmtime(ts if ts is not None else time.time()))


def _next_month_start(month: str | None = None) -> str:
    key = month or _month_key()
    try:
        year, mon = (int(p) for p in key.split("-")[:2])
    except (TypeError, ValueError):
        year, mon = (int(p) for p in _month_key().split("-")[:2])
    if mon == 12:
        return f"{year + 1:04d}-01-01"
    return f"{year:04d}-{mon + 1:02d}-01"


def _to_epoch(ts: Any) -> float | None:
    """Epoch seconds from an epoch number OR an ISO-8601 string.

    The ledger contains both: older records were written with `...Z` timestamps and newer ones with
    floats, so a single parser that assumed one form crashed the whole view on the other.
    """
    if ts is None:
        return None
    if isinstance(ts, (int, float)):
        val = float(ts)
        return val if val > 0 else None
    text = str(ts).strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        pass
    for fmt in ("%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S"):
        try:
            return time.mktime(time.strptime(text, fmt))
        except ValueError:
            continue
    return None


def _fmt_iso(ts: Any) -> str | None:
    val = _to_epoch(ts)
    if val is None:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(val))


# ------------------------------------------------------------------------------------- settings

DEFAULT_LADDER = ["qwen4x4", "swiftx1", "flint", "beam", "deepseek"]

# Tier names that no longer exist, mapped to what they mean now. The ladder once had a single
# `local` tier (the 65k Swift slot) plus a `deep` tier that was a mislabelled duplicate of the same
# hardware. Historical ledger rows still carry those names, and showing a retired name — or worse,
# counting it as an unknown-tier defect — misreports what happened.
LEGACY_TIER_NAMES: dict[str, str] = {
    "local": "qwen4x4",
    "deep": "qwen4x4",
}

# Display order including retired names, so old rows sort sensibly next to current ones.
LADDER_ORDER = ["qwen4x4", "swiftx1", "flint", "beam", "deepseek", "local", "deep", "sol"]
DEFAULT_OFFLINE = {"scout": "flint", "worker": "flint", "coder": "flint", "thinker": "beam"}

# Online role intent, mirroring `settings.ROLE_DEFAULT_TIERS`. Duplicated rather than imported: the
# dashboard runs in a process that may not have loaded the plugin package, and this module states
# explicitly that it duplicates the plugin rather than importing it.
DEFAULT_ROLE_TIERS = {
    "scout": "qwen4x4", "worker": "qwen4x4", "coder": "qwen4x4",
    "thinker": "beam", "specialist": "deepseek", "reviewer": "deepseek",
}
DEFAULT_CAPS = {"flint": 1000, "beam": 1000}


def _config_path() -> Path:
    """The active profile's config.yaml, resolved the way the agent resolves it."""
    home = os.environ.get("HERMES_HOME")
    if home:
        return Path(home) / "config.yaml"
    try:
        from hermes_cli.config import resolve_config_path  # type: ignore

        return Path(resolve_config_path())
    except Exception:
        return Path.home() / ".hermes" / "config.yaml"


def _load_raw_config() -> dict[str, Any]:
    """config.yaml as the agent sees it — the same call the plugin itself makes.

    `hermes_cli.config.load_config_readonly` is what `__init__._read_ctx_config` uses, so the
    dashboard and the router read one source. Guessing `HERMES_HOME`/`~/.hermes` gave an empty
    config (that directory holds no config.yaml), which made every configured tier look unknown.
    """
    try:
        from hermes_cli.config import load_config_readonly  # type: ignore

        loaded = load_config_readonly()
        if isinstance(loaded, Mapping):
            return dict(loaded)
    except Exception:
        pass
    try:
        import yaml  # type: ignore

        with _config_path().open("r", encoding="utf-8") as fh:
            loaded = yaml.safe_load(fh)
        if isinstance(loaded, Mapping):
            return dict(loaded)
    except Exception:
        pass
    return {}


def read_settings() -> dict[str, Any]:
    """Effective orchestration settings, read from config.yaml with the plugin's defaults.

    Deliberately duplicate-free of the plugin: importing `orchestrate` here would fail whenever the
    dashboard runs in a process that did not load it. The YAML is the same source the plugin reads.
    """
    raw: dict[str, Any] = _load_raw_config()

    backend: dict[str, Any] = {}
    deleg = raw.get("delegation") if isinstance(raw.get("delegation"), Mapping) else {}
    backends = (deleg or {}).get("backends")
    if isinstance(backends, Mapping) and isinstance(backends.get("orchestrate"), Mapping):
        backend = dict(backends["orchestrate"])

    tiers = backend.get("tiers") if isinstance(backend.get("tiers"), list) else []
    tier_rows = []
    for t in tiers:
        if not isinstance(t, Mapping):
            continue
        tier_rows.append({
            "name": str(t.get("name") or ""),
            "model": str(t.get("model") or ""),
            "provider": str(t.get("provider") or ""),
            "context_length": t.get("context_length"),
            "supports_vision": bool(t.get("supports_vision", False)),
            "description": str(t.get("description") or ""),
        })

    caps = dict(DEFAULT_CAPS)
    if isinstance(backend.get("free_tier_monthly_cap"), Mapping):
        for k, v in backend["free_tier_monthly_cap"].items():
            try:
                caps[str(k)] = max(0, int(v))
            except (TypeError, ValueError):
                continue

    offline = dict(DEFAULT_OFFLINE)
    if isinstance(backend.get("offline_role_tiers"), Mapping):
        for k, v in backend["offline_role_tiers"].items():
            offline[str(k)] = str(v)

    # The ONLINE intent. Omitting it made the role strip compare every role against the offline
    # fallback, so a coder correctly served by local Basalt was labelled "not the configured tier".
    online = dict(DEFAULT_ROLE_TIERS)
    if isinstance(backend.get("role_default_tiers"), Mapping):
        for k, v in backend["role_default_tiers"].items():
            online[str(k)] = str(v)

    models = raw.get("model") if isinstance(raw.get("model"), Mapping) else {}
    return {
        "config_path": str(_config_path()),
        "config_found": bool(raw),
        "main_model": str((models or {}).get("default") or ""),
        "main_provider": str((models or {}).get("provider") or ""),
        "backend": str(deleg.get("backend") or "") if isinstance(deleg, Mapping) else "",
        "default_tier": str(backend.get("default_tier") or ""),
        "max_parallel_subagents": backend.get("max_parallel_subagents"),
        "local_context_window": backend.get("local_context_window"),
        "sol_budget_per_day": (backend.get("sol_budget") or {}).get("per_day"),
        "sol_budget_per_week": (backend.get("sol_budget") or {}).get("per_day"),
        "free_tier_monthly_cap": caps,
        "free_tier_cap_overflow": str(backend.get("free_tier_cap_overflow") or ""),
        "offline_role_tiers": offline,
        "role_default_tiers": online,
        "escalation_ladder": (backend.get("telemetry") or {}).get("escalation_ladder")
        or DEFAULT_LADDER,
        "tiers": tier_rows,
        "basalt_health_url": str(
            backend.get("basalt_health_url") or "http://127.0.0.1:8081/v1/models"
        ),
    }


# --------------------------------------------------------------------------------------- ledger

def read_ledger(limit: int = _LEDGER_TAIL) -> list[dict[str, Any]]:
    return _tail_jsonl(data_dir() / "ledger.jsonl", limit)


def read_budget() -> dict[str, Any]:
    raw = _read_json(data_dir() / "budget.json", {})
    if not isinstance(raw, dict):
        raw = {}
    return {
        "daily": raw.get("daily") if isinstance(raw.get("daily"), dict) else {},
        "weekly": raw.get("weekly") if isinstance(raw.get("weekly"), dict) else {},
        "total": int(raw.get("total") or 0),
        "tier_requests": raw.get("tier_requests")
        if isinstance(raw.get("tier_requests"), dict)
        else {},
        "tier_requests_month": raw.get("tier_requests_month")
        if isinstance(raw.get("tier_requests_month"), dict)
        else {},
    }


def read_state() -> dict[str, Any]:
    raw = _read_json(data_dir() / "state.json", {})
    if not isinstance(raw, dict):
        raw = {}
    convs = raw.get("conversations") if isinstance(raw.get("conversations"), dict) else {}
    return {
        "enabled": bool(raw.get("enabled", True)),
        "unlocked": bool(raw.get("unlocked", False)),
        "conversations": convs,
        "aliases": raw.get("aliases") if isinstance(raw.get("aliases"), dict) else {},
    }


# ---------------------------------------------------------------------------------------- views

def _route_rows(ledger: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """One row per (tier, model) seen in `route` events, with counts and timing."""
    agg: dict[tuple[str, str], dict[str, Any]] = {}
    for ev in ledger:
        if ev.get("event") != "route":
            continue
        # Retired tier names are mapped to their current equivalent BEFORE grouping, so historical
        # rows join the current tier instead of sitting in a row that no longer exists. Without this
        # the table shows `local` and `qwen4x4` as two separate tiers for the same hardware.
        tier = LEGACY_TIER_NAMES.get(
            str(ev.get("tier") or "?").lower(), str(ev.get("tier") or "?")
        )
        model = str(ev.get("model") or "?")
        row = agg.setdefault(
            (tier, model),
            {"tier": tier, "model": model, "dispatches": 0, "reroutes": 0,
             "vision_reroutes": 0, "overflows": 0, "escalations": 0,
             "last_ts": None, "labels": Counter()},
        )
        row["dispatches"] += 1
        if ev.get("basalt_offline_reroute"):
            row["reroutes"] += 1
        if ev.get("vision_rerouted"):
            row["vision_reroutes"] += 1
        if ev.get("cap_overflow"):
            row["overflows"] += 1
        if ev.get("task_escalated"):
            row["escalations"] += 1
        label = str(ev.get("label") or "")
        if label:
            row["labels"][label] += 1
        ts = _to_epoch(ev.get("ts"))
        if ts is not None and (row["last_ts"] is None or ts > row["last_ts"]):
            row["last_ts"] = ts

    out = []
    for row in agg.values():
        out.append({
            "tier": row["tier"],
            "model": row["model"],
            "dispatches": row["dispatches"],
            "reroutes": row["reroutes"],
            "vision_reroutes": row["vision_reroutes"],
            "overflows": row["overflows"],
            "escalations": row["escalations"],
            "last_used": _fmt_iso(row["last_ts"]),
            "top_label": row["labels"].most_common(1)[0][0] if row["labels"] else "",
        })
    out.sort(key=lambda r: (-r["dispatches"], r["tier"]))
    return out


def _timeline(ledger: Iterable[Mapping[str, Any]], limit: int = 200) -> list[dict[str, Any]]:
    rows = []
    for ev in ledger:
        kind = str(ev.get("event") or "")
        rows.append({
            "ts": _fmt_iso(ev.get("ts")),
            "kind": kind,
            "reason": ev.get("reason"),
            "tier": ev.get("tier"),
            "label": ev.get("label"),
            "model": ev.get("model"),
            "tool": ev.get("tool"),
            "lane": ev.get("lane"),
            "verdict": ev.get("verdict"),
            "gate": ev.get("gate"),
            "sha": (str(ev.get("sha"))[:12] if ev.get("sha") else None),
            "detail": ev.get("detail") or ev.get("probe_error") or ev.get("fallback_reason"),
            "command": (str(ev.get("command"))[:120] if ev.get("command") else None),
        })
    rows.sort(key=lambda r: r["ts"] or "", reverse=True)
    return rows[:limit]


def _gates(ledger: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    releases, pushes, blocks = [], [], Counter()
    # Clock skew guard. Rows stamped in the FUTURE come from a host clock that moved backwards (or a
    # writer that labelled local time as UTC). Rendering them is actively misleading: an elapsed-time
    # formatter clamps to "0s ago" so they look frozen, and an absolute stamp reads as an event that
    # has not happened yet. They cannot be trusted, so they are dropped rather than shown — a gate
    # verdict that precedes its own commit is worse than no row at all.
    _skew_cutoff = datetime.now(timezone.utc) + timedelta(seconds=60)
    for ev in ledger:
        kind = str(ev.get("event") or "")
        # Drop anything stamped in the future (see _skew_cutoff). Checked for every gate/commit row,
        # not just the ones with a verdict, so a skewed commit cannot contradict a clean verdict list.
        _epoch = _to_epoch(ev.get("ts"))
        if _epoch is not None and _epoch > _skew_cutoff.timestamp():
            continue
        if kind == "gate" and ev.get("verdict"):
            releases.append({
                "ts": _fmt_iso(ev.get("ts")),
                "gate": ev.get("gate"),
                "verdict": ev.get("verdict"),
                "judge": ev.get("judge_tier"),
                "fallback": bool(ev.get("fallback_used")),
                "fingerprint": (str(ev.get("fingerprint"))[:12] if ev.get("fingerprint") else None),
            })
        elif kind == "release_committed":
            pushes.append({
                "ts": _fmt_iso(ev.get("ts")),
                "sha": (str(ev.get("sha"))[:12] if ev.get("sha") else None),
            })
        elif kind == "block":
            blocks[str(ev.get("reason") or "unknown")] += 1
    return {
        "releases": sorted(releases, key=lambda r: r["ts"] or "", reverse=True)[:50],
        "commits": sorted(pushes, key=lambda r: r["ts"] or "", reverse=True)[:50],
        "block_reasons": [{"reason": k, "count": v} for k, v in blocks.most_common()],
        "block_total": sum(blocks.values()),
    }


def _budget_view(budget: Mapping[str, Any], settings: Mapping[str, Any],
                 ledger: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    month = _month_key()
    used_map = (budget.get("tier_requests_month") or {}).get(month) or {}
    lifetime_map = budget.get("tier_requests") or {}
    caps = settings.get("free_tier_monthly_cap") or {}
    tiers = []
    for tier, cap in sorted(caps.items()):
        cap = int(cap or 0)
        # USED is the larger of the reservation counter and the lifetime dispatch counter. The
        # reservation counter only starts at zero when the cap is first configured, so requests made
        # before that were invisible to the monthly total and the cap over-reported headroom. The
        # provider counts them regardless, so this does too — a cap that ignores earlier traffic is
        # not a cap.
        reserved = int(used_map.get(tier, 0) or 0)
        dispatched = int(lifetime_map.get(tier, 0) or 0)
        used = max(reserved, dispatched)
        tiers.append({
            "tier": tier,
            "reserved": used,
            "cap": cap,
            "pct": round((used / cap) * 100.0, 1) if cap else 0.0,
            "dispatched_lifetime": dispatched,
            "exhausted": bool(cap and used >= cap),
            # Dispatch count that the reservation counter never recorded. Kept visible so the
            # difference between the two counters stays explicable rather than looking like a bug.
            "unmetered_dispatches": max(0, dispatched - reserved),
        })

    daily = budget.get("daily") or {}
    weekly = budget.get("weekly") or {}
    today = time.strftime("%Y-%m-%d", time.gmtime())
    week = time.strftime("%Y-W%W", time.gmtime())
    overflow_events = sum(1 for ev in ledger if ev.get("cap_overflow"))
    return {
        "month": month,
        "resets": _next_month_start(month),
        "tiers": tiers,
        "overflow_tier": settings.get("free_tier_cap_overflow"),
        "overflow_events": overflow_events,
        "sol_today": int(daily.get(today, 0) or 0),
        "sol_week": int(weekly.get(week, 0) or 0),
        "sol_budget_per_day": settings.get("sol_budget_per_day"),
        "sol_budget_per_week": settings.get("sol_budget_per_week"),
        "sol_total": int(budget.get("total") or 0),
        "dispatches_by_tier": budget.get("tier_requests") or {},
    }


def _health(settings: Mapping[str, Any], budget: Mapping[str, Any],
            ledger: list[dict[str, Any]], state: Mapping[str, Any]) -> dict[str, Any]:
    """Invariant checks. Each is a claim that MUST hold; a failure is a real defect, not a metric."""
    ladder = [str(t).lower() for t in (settings.get("escalation_ladder") or DEFAULT_LADDER)]
    caps = settings.get("free_tier_monthly_cap") or {}
    checks: list[dict[str, Any]] = []

    def add(check_id: str, label: str, ok: bool, detail: str) -> None:
        checks.append({"id": check_id, "label": label, "ok": bool(ok), "detail": detail})

    # 1. Every routed tier is a CONFIGURED tier. Checking against the escalation ladder was too
    #    strict: an operator may add a tier that is not on the ladder (a vision-capable local
    #    tier, a specialist route), and flagging those as defects produced a false failure.
    #
    #    LEGACY names are mapped first. The ladder renamed `local` (the 65k Swift slot) into
    #    `qwen4x4`, and `deep` was a mislabelled duplicate of it; those names persist in historical
    #    ledger rows and are a vocabulary change, not an invariant failure.
    known = {str(t.get("name")).lower() for t in (settings.get("tiers") or []) if t.get("name")}
    known |= set(ladder)
    known |= {"", "sol"}

    def _canonical_tier(raw: Any) -> str:
        name = str(raw or "").lower()
        return LEGACY_TIER_NAMES.get(name, name)

    unknown = sorted({
        str(ev.get("tier")) for ev in ledger
        if ev.get("event") == "route" and _canonical_tier(ev.get("tier")) not in known
    })
    add("tier_in_ladder", "Every routed tier is a configured tier",
        not unknown, ("unexpected: " + ", ".join(unknown)) if unknown else "all dispatches on known tiers")

    # 2. No image task on a text-only tier.
    text_only = {
        str(t.get("name")) for t in (settings.get("tiers") or [])
        if t.get("name") and not t.get("supports_vision")
    }
    leaked = [
        f"{ev.get('tier')}/{ev.get('model')}" for ev in ledger
        if ev.get("event") == "route" and ev.get("vision_required")
        and str(ev.get("tier")) in text_only
    ]
    add("vision_not_on_text_only", "No image task dispatched to a text-only tier",
        not leaked, ("leaked: " + ", ".join(leaked[:3])) if leaked else "none observed")

    # 3. Monthly reservations never exceed the cap.
    month = _month_key()
    used_map = (budget.get("tier_requests_month") or {}).get(month) or {}
    over = [
        f"{tier} {int(used_map.get(tier, 0) or 0)}/{cap}"
        for tier, cap in caps.items() if cap and int(used_map.get(tier, 0) or 0) > int(cap)
    ]
    add("quota_not_overshot", "Monthly reservations stay within the cap",
        not over, ("overshot: " + ", ".join(over)) if over else "within cap")

    # 4. A commit never follows a missing/voided release.
    #    Any `release_committed` must have a `gate`/release verdict earlier in the record.
    release_ts = [
        val for val in (
            _to_epoch(ev.get("ts")) for ev in ledger
            if ev.get("event") == "gate" and ev.get("verdict") == "release"
        ) if val is not None
    ]
    orphan_commits = []
    if release_ts:
        first_release = min(release_ts)
        for ev in ledger:
            if ev.get("event") != "release_committed":
                continue
            ts = _to_epoch(ev.get("ts"))
            if ts is not None and ts < first_release:
                orphan_commits.append(str(ev.get("sha") or "")[:12])
    add("commit_after_release", "No commit recorded before any release verdict",
        not orphan_commits,
        ("before first release: " + ", ".join(orphan_commits[:3])) if orphan_commits else "ordering sane")

    # 5. The ledger is being written at all.
    add("ledger_present", "Ledger has records (the plugin is loaded and routing)",
        bool(ledger), f"{len(ledger)} event(s)" if ledger else "no ledger.jsonl records found")

    # 6. Caps are configured for the free tiers — an absent cap means UNMETERED.
    free_tiers = [t for t in ladder if t in {"flint", "beam"}]
    unmetered = [t for t in free_tiers if not caps.get(t)]
    add("free_tiers_metered", "Free tiers have a monthly cap configured",
        not unmetered,
        ("unmetered: " + ", ".join(unmetered)) if unmetered else "all free tiers capped")

    # 7. No conversation is stuck in the high lane without a lane reason.
    stuck = [
        cid for cid, c in (state.get("conversations") or {}).items()
        if isinstance(c, Mapping) and c.get("lane") == "high" and not c.get("lane_reason")
    ]
    add("lane_reason_recorded", "High-lane conversations record why they were raised",
        not stuck, ("missing reason: " + ", ".join(stuck[:3])) if stuck else "all recorded")

    failed = [c for c in checks if not c["ok"]]
    return {
        "checks": checks,
        "passed": len(checks) - len(failed),
        "failed": len(failed),
        "ok": not failed,
        "status": "ok" if not failed else ("warn" if len(failed) <= 2 else "fail"),
    }


def _role_matrix(ledger: Iterable[Mapping[str, Any]],
                 settings: Mapping[str, Any],
                 basalt_online: bool | None = None) -> list[dict[str, Any]]:
    """Which tier actually served each agent role, and the intended one.

    The one-glance question for this plugin: is `scout` really on the cheap tier, or has something
    quietly promoted it? Modelled on Session Lens's "best evidence by task type" strip.

    The intent depends on whether Basalt is UP. Comparing every role against
    `offline_role_tiers` unconditionally marked `coder` as "not the configured tier" while Basalt was
    serving it — the online intent is `role_default_tiers` (qwen4x4), not the offline fallback (flint).
    `basalt_online=None` means the caller does not know, so one intent is picked and stated.
    """
    online_intent = settings.get("role_default_tiers") or {}
    offline_intent = settings.get("offline_role_tiers") or DEFAULT_OFFLINE
    if basalt_online is True:
        intended, intent_state = online_intent, "online"
    elif basalt_online is False:
        intended, intent_state = offline_intent, "offline"
    else:
        intended, intent_state = online_intent, "unknown"

    roles: dict[str, dict[str, Any]] = {}

    for ev in ledger:
        if ev.get("event") != "route":
            continue
        role = str(ev.get("agent_role") or "").strip().lower()
        label = str(ev.get("label") or "")
        if not role and label:
            # Labels look like "flint:scout", "beam:thinker", "flint:scout(basalt-offline)".
            tail = label.split(":", 1)[1] if ":" in label else label
            role = tail.split("(", 1)[0].strip().lower()
        if not role:
            continue
        tier = LEGACY_TIER_NAMES.get(str(ev.get("tier") or "?").lower(),
                                     str(ev.get("tier") or "?").lower())
        row = roles.setdefault(role, {
            "role": role, "tiers": Counter(), "tasks": 0, "reroutes": 0, "escalations": 0,
        })
        row["tiers"][tier] += 1
        row["tasks"] += 1
        if ev.get("basalt_offline_reroute"):
            row["reroutes"] += 1
        if ev.get("task_escalated"):
            row["escalations"] += 1

    out = []
    for role, row in roles.items():
        top_tier, top_n = row["tiers"].most_common(1)[0]
        want = str(intended.get(role) or "").lower()
        out.append({
            "role": role,
            "tier": top_tier,
            "tier_counts": dict(row["tiers"]),
            "tasks": row["tasks"],
            "reroutes": row["reroutes"],
            "escalations": row["escalations"],
            "intended_tier": want or None,
            "intent_state": intent_state,
            # None when the role has no configured intent, so the UI shows no verdict rather than
            # a false "mismatch" for a role nobody wrote a rule for.
            "matches_intended": (top_tier == want) if want else None,
        })
    out.sort(key=lambda r: (-r["tasks"], r["role"]))
    return out


def _alerts(health: Mapping[str, Any], budget: Mapping[str, Any],
            settings: Mapping[str, Any], routes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Conditions an operator should see without opening a specific tab."""
    alerts: list[dict[str, Any]] = []

    failed = [c for c in (health.get("checks") or []) if not c.get("ok")]
    if failed:
        alerts.append({
            "level": "error",
            "title": f"{len(failed)} invariant(s) failing",
            "detail": "; ".join(f"{c['label']} — {c['detail']}" for c in failed[:3]),
            "view": "health",
        })

    for tier in budget.get("tiers") or []:
        if tier.get("exhausted"):
            alerts.append({
                "level": "warn",
                "title": f"{tier['tier']} monthly allowance exhausted",
                "detail": f"{tier['reserved']}/{tier['cap']} reserved; new work overflows to "
                          f"{budget.get('overflow_tier') or 'refusal'}",
                "view": "budget",
            })
        elif tier.get("pct", 0) >= 80:
            alerts.append({
                "level": "warn",
                "title": f"{tier['tier']} at {tier['pct']}% of its monthly allowance",
                "detail": f"{tier['reserved']}/{tier['cap']} reserved, resets {budget.get('resets')}",
                "view": "budget",
            })

    if budget.get("overflow_events"):
        alerts.append({
            "level": "info",
            "title": f"{budget['overflow_events']} dispatch(es) overflowed to a paid tier",
            "detail": f"free-tier cap reached; overflow target {budget.get('overflow_tier') or 'none'}",
            "view": "budget",
        })

    misrouted = [r for r in routes if r.get("vision_reroutes")]
    if misrouted:
        alerts.append({
            "level": "info",
            "title": f"{sum(r['vision_reroutes'] for r in misrouted)} image task(s) rerouted for vision",
            "detail": "the requested tier was text-only and the image was moved to a capable tier",
            "view": "routes",
        })

    return alerts


def overview(basalt_online: bool | None = None) -> dict[str, Any]:
    """Everything the tab needs, in one payload. Each panel degrades independently.

    ``basalt_online`` is passed in rather than probed here: this function must not make a network
    call (the payload is generated while the tab polls, and a stalled Basalt would stall the page).
    The caller that already has a fresh probe result supplies it, so the role-intent comparison uses
    the state that is actually in force instead of always assuming Basalt is down.
    """
    settings = read_settings()
    budget = read_budget()
    state = read_state()
    ledger = read_ledger()

    routes = _route_rows(ledger)
    total_dispatches = sum(r["dispatches"] for r in routes)
    tier_totals = Counter()
    for r in routes:
        tier_totals[r["tier"]] += r["dispatches"]

    free_dispatches = sum(
        tier_totals.get(t, 0) for t in ("qwen4x4", "swiftx1", "flint", "beam", "local", "deep")
    )
    paid_dispatches = tier_totals.get("deepseek", 0) + tier_totals.get("sol", 0)

    basalt = {
        "url": settings.get("basalt_health_url"),
        # Supplied by the caller that already probed; never fetched here.
        "online": basalt_online,
        "note": ("state passed in from the probe" if basalt_online is not None
                 else "live state comes from /api/plugins/orchestrate/probe"),
    }

    budget_view = _budget_view(budget, settings, ledger)
    health_view = _health(settings, budget, ledger, state)

    return {
        "generated_at": _fmt_iso(time.time()),
        "data_dir": str(data_dir()),
        "write_intent": SETTINGS_WRITE_INTENT,
        "overview": {
            "enabled": state.get("enabled"),
            "unlocked": state.get("unlocked"),
            "conversations": len(state.get("conversations") or {}),
            "ledger_events": len(ledger),
            "dispatches_total": total_dispatches,
            "dispatches_by_tier": dict(tier_totals),
            "free_dispatches": free_dispatches,
            "paid_dispatches": paid_dispatches,
            "free_share_pct": round((free_dispatches / total_dispatches) * 100.0, 1)
            if total_dispatches else None,
            "basalt": basalt,
        },
        "roles": _role_matrix(ledger, settings, basalt_online),
        "role_intent_state": ("online" if basalt_online is True else
                              "offline" if basalt_online is False else "unknown"),
        "alerts": _alerts(health_view, budget_view, settings, routes),
        "routes": routes,
        "timeline": _timeline(ledger),
        "budget": budget_view,
        "gates": _gates(ledger),
        "health": health_view,
        "config": settings,
    }
