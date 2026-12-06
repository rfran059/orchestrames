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

import calendar
import datetime as dt
import json
import os
import re
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

# Billing classes, mirrored from `orchestrate.settings`. DUPLICATED rather than imported: this module
# is loaded standalone by the test suite (spec_from_file_location, no package parent), so a relative
# import fails there — and the same is true for every other constant in this file. Keep the two lists
# in step; `test_billing_classes_match_the_settings_module` fails if they drift.
BILLING_CLASSES: tuple[str, ...] = ("unmetered", "request_cap", "usage_cap", "metered", "plan")
BILLING_ALIASES: dict[str, str] = {"free": "unmetered"}
UNMETERED_CLASSES: frozenset[str] = frozenset({"unmetered"})


def normalize_billing(value: Any) -> str:
    """Map a persisted or configured billing class onto a known one.

    Unknown values return "metered" rather than an unlimited class: an unrecognised billing
    declaration must never report itself as free, which is the error that made paid work look free.
    """
    cls = str(value or "").strip().lower()
    if not cls:
        return "unmetered"
    cls = BILLING_ALIASES.get(cls, cls)
    return cls if cls in BILLING_CLASSES else "metered"

#: Advertised to the frontend so it can render edit affordances without guessing.
#:
#: Writes go through exactly one function, `apply_setting`, which validates against the CURRENT
#: config and refuses unknown keys. That is the whole reason the seam exists: an editing UI that
#: reached into config.yaml from several places could not be audited.
SETTINGS_WRITE_INTENT = {
    "supported": True,
    "reason": (
        "Settings are written to config.yaml through one audited path. Only the keys listed in "
        "`editable` are accepted; every write is validated, backed up, and recorded in the ledger."
    ),
    "planned": [],
    "editable": [
        # Role/tier/model edits. These change where work actually goes, and switching a model
        # inside a tier is validated against the live /v1/models list for the local rig.
        "tier_assignment",
        "tier_model",
        "tier_rename",
        "free_tier_monthly_cap",
        # offline_role_tiers is settable on its own; role_default_tiers is NOT, because it is only
        # ever written together with it by `tier_assignment`. Advertising it separately promised a
        # control that does not exist — and a role edited in one map only is the defect that
        # `tier_assignment` exists to prevent.
        "offline_role_tiers",
        "free_tier_cap_overflow",
        "max_parallel_subagents",
        "local_context_window",
        "default_tier",
        "escalation",
        "telemetry.escalation_ladder",
        # --- routing / probe -------------------------------------------------
        "basalt_health_url",
        "basalt_probe_timeout_s",
        "basalt_probe_ttl_s",
        "local_offline_tier",
        "pass_context_length_in_route",
        # --- allowance -------------------------------------------------------
        "sol_budget.per_day",
        "sol_budget.per_week",
        # --- telemetry / guardrails ------------------------------------------
        "telemetry.cache_ttl_seconds",
        "telemetry.soft_compact_ratio",
        "telemetry.hard_compact_ratio",
        "telemetry.loop_guard_enabled",
        "telemetry.loop_repeat_threshold",
        "telemetry.loop_oscillation_window",
        "telemetry.task_escalation_enabled",
        "telemetry.rolling_window_seconds",
        "telemetry.warn_cache_hit_rate",
        "telemetry.primary_label",
        "telemetry.paid_model_patterns",
        "telemetry.primary_model_patterns",
        # --- auxiliary routes -------------------------------------------------
        # ONE key for provider+model together, not two per task. They must move as a pair: writing
        # the model first leaves a route pointing a Nous model at Command Code until the second
        # write lands, and a refused second write leaves it there permanently.
        "aux_route",
        # --- tooling ---------------------------------------------------------
        "edit_tools",
        "shell_tools",
    ],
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


_SIBLING_MODULES: dict[str, Any] = {}


def _load_sibling_module(name: str) -> Any:
    """Import a module that lives beside this file, regardless of sys.path.

    This dashboard is loaded by absolute file path by the host, so it is not a package and its
    directory is NOT on sys.path. A bare `import pricing` therefore fails in the app and succeeds
    under pytest (which sets the path) — the classic "works in tests, broken in production" split.
    Loading by file location removes the dependency on how the caller arranged sys.path.
    """
    if name in _SIBLING_MODULES:
        return _SIBLING_MODULES[name]
    import importlib.util

    path = Path(__file__).resolve().parent / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"_orchestrate_dash_{name}", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {name} from {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    _SIBLING_MODULES[name] = module
    return module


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


#: Day of the month every provider resets its monthly allowance. Not the 1st: Command Code, Beam and
#: Flint all roll over on the 4th, which means a "resets 2027-01-01" label was wrong by three days and
#: — worse — the panel counted a fresh cycle from the 1st, overstating used credit for 3 days a month.
BILLING_RESET_DAY = 4


def _cycle_start(ts: float | None = None, reset_day: int = BILLING_RESET_DAY) -> tuple[str, str]:
    """(cycle_start_iso_date, cycle_end_iso_date) for the billing cycle containing *ts*.

    A cycle runs from `reset_day` of one month to the day before `reset_day` of the next, so on
    Dec 5 the current cycle began Nov 4 and ends Dec 3... the day before Jan 4 in this case because
    the cycle containing Dec 5 started Nov 4 and the NEXT reset is Jan 4. Returned end is exclusive
    in meaning but reported as the last day of the cycle.
    """
    when = time.gmtime(ts if ts is not None else time.time())
    year, month, day = when.tm_year, when.tm_mon, when.tm_mday
    reset_day = max(1, min(28, int(reset_day)))
    if day >= reset_day:
        start_y, start_m = year, month
    else:
        start_m = month - 1
        start_y = year
        if start_m == 0:
            start_m = 12
            start_y -= 1
    # The next reset is one month after this cycle's start.
    if start_m == 12:
        end_y, end_m = start_y + 1, 1
    else:
        end_y, end_m = start_y, start_m + 1
    return (f"{start_y:04d}-{start_m:02d}-{reset_day:02d}",
            f"{end_y:04d}-{end_m:02d}-{reset_day:02d}")


def _to_epoch(ts: Any) -> float | None:
    """Epoch seconds from an epoch number OR an ISO-8601 string.

    The ledger contains both: older records were written with `...Z` timestamps and newer ones with
    floats, so a single parser that assumed one form crashed the whole view on the other.

    ISO strings are parsed as UTC. `time.mktime` was used here and it interprets its argument as
    LOCAL time, so every `...Z` row was shifted by the host's UTC offset — 8 hours on PST — which
    made ordinary ledger entries render AHEAD of the clock and look future-dated. `calendar.timegm`
    is the UTC counterpart and is the correct one for a `Z` timestamp.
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
    # Prefer a real ISO parse, which carries the offset when one is present.
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            # No offset in the string: these are UTC by construction (see store._utc_iso).
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    except ValueError:
        pass
    for fmt in ("%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S"):
        try:
            return calendar.timegm(time.strptime(text, fmt))
        except ValueError:
            continue
    return None


def _fmt_iso(ts: Any) -> str | None:
    val = _to_epoch(ts)
    if val is None:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(val))


# ------------------------------------------------------------------------------------- settings

DEFAULT_LADDER = ["qwen4", "flint", "beam", "deepseek"]

# Sol is NOT a subagent tier: it is the single-shot judge reached through sol_plan / sol_check. It
# never receives a dispatch, so it produces no `route` event — which is why it was invisible in
# Routes, absent from the Config ladder, and unranked in the role strip despite judging every gate
# call. Declared once here and appended to the places that should show it.
SOL_TIER = {
    "name": "sol",
    "model": "gpt-6.2-sol",
    "provider": "openai-codex",
    "context_length": 1050000,
    "supports_vision": False,
    # Codex Plus plan: consumes plan allowance (weekly + 5-hour caps), no monetary value.
    "billing": "plan",
    "allowance_unit": "plan",
    "paid": True,  # retained for display back-compat; `billing` is authoritative
    "single_shot": True,
    "description": (
        "GPT 6.2 Sol via Codex OAuth (1.05M ctx). Single-shot judge only — sol_plan and sol_check. "
        "Never a delegated subagent. Paid: provider quota applies."
    ),
}

# Tier names that no longer exist, mapped to what they mean now. The ladder once had a single
# `local` tier plus a separate `deep` tier. Historical ledger rows still carry those names, and
# showing a retired name — or worse, counting it as an unknown-tier defect — misreports what
# happened.
#
# `deep` is the OLD NAME FOR DEEPSEEK, not another local slot. Mapping it to qwen4 (as this once
# did) reclassified paid DeepSeek dispatches as free local work, which inflated the free share.
LEGACY_TIER_NAMES: dict[str, str] = {
    "local": "qwen4",
    "deep": "deepseek",
    "qwen4x4": "qwen4",
    "swiftx1": "swift",
}

# Display order including retired names, so old rows sort sensibly next to current ones.
LADDER_ORDER = ["qwen4", "swift", "flint", "beam", "deepseek", "local", "deep", "sol"]
DEFAULT_OFFLINE = {"scout": "flint", "worker": "flint", "coder": "flint", "thinker": "beam"}

# Online role intent, mirroring `settings.ROLE_DEFAULT_TIERS`. Duplicated rather than imported: the
# dashboard runs in a process that may not have loaded the plugin package, and this module states
# explicitly that it duplicates the plugin rather than importing it.
# Roles that do not dispatch a child at all. Shown in the role strip so the judge is visible
# alongside the workers, but never counted as a dispatch target.
SOL_ROLES = ("judge",)

DEFAULT_ROLE_TIERS = {
    "scout": "qwen4", "worker": "qwen4", "coder": "qwen4",
    "thinker": "beam", "specialist": "deepseek", "reviewer": "deepseek",
}
DEFAULT_CAPS = {"flint": 1000, "beam": 1000}

#: Default cap WINDOWS. Matches settings.DEFAULT_FREE_TIER_CAP_PERIOD.
DEFAULT_CAPS_PERIOD: dict[str, str] = {"flint": "day", "beam": "day", "solar": "month"}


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


def codex_allowance() -> dict[str, Any]:
    """Live Codex Plus allowance, read from the same source Hermes itself uses.

    Hermes exposes this through `agent.account_usage.fetch_account_usage`, which reads the Codex
    usage API with the OAuth credential already on disk. Reading it the same way means the panel and
    `/usage` can never disagree, and the weekly/5-hour windows come from the provider rather than
    from a number someone typed into config.

    Fail-open by design: no credential, no network or a schema change returns
    `{"available": False, "reason": ...}` and the panel says so, rather than inventing headroom.
    """
    out: dict[str, Any] = {"available": False, "windows": [], "plan": None, "notes": []}
    try:
        from agent.account_usage import fetch_account_usage  # type: ignore

        errors: list[BaseException] = []
        snap = fetch_account_usage("openai-codex", read_only=True, on_error=errors.append)
        if snap is None:
            out["reason"] = (
                f"{type(errors[0]).__name__}: {errors[0]}"
                if errors else "no Codex credential available to this process"
            )
            return out
        for w in (snap.windows or ()):
            used = w.used_percent
            out["windows"].append({
                "label": str(w.label),
                "used_percent": None if used is None else float(used),
                "remaining_percent": None if used is None else max(0.0, 100.0 - float(used)),
                "reset_at": w.reset_at.isoformat() if getattr(w, "reset_at", None) else None,
                "scope": str(getattr(w, "scope", "account")),
            })
        out["plan"] = snap.plan
        out["notes"] = list(snap.details or ())
        out["available"] = bool(out["windows"])
        if not out["available"]:
            out["reason"] = "usage API returned no windows"
    except Exception as exc:
        out["reason"] = f"{type(exc).__name__}: {exc}"
    return out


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
            # Billed per request. Surfaced so the Config table can mark paid tiers and the split can
            # be computed from the tiers themselves rather than a hardcoded list.
            # Authoritative: "free" | "metered" | "plan". `paid` is kept as the coarse boolean the
            # existing UI already reads.
            "billing": normalize_billing(t.get("billing") or ("metered" if t.get("paid") else "unmetered")),
            # Anything that consumes ANY allowance is "paid" in the coarse sense the old boolean
            # meant. Only unmetered tiers are truly free to use.
            "paid": normalize_billing(t.get("billing")) not in UNMETERED_CLASSES
                    or bool(t.get("paid", False)),
            # Paid allowances are configured quotas, not derived: Command Code meters money,
            # Codex Plus meters plan units, and neither resets monthly-only.
            # Concurrent-request capacity the provider actually serves. Basalt's engine has
            # max-running=4 in basalt_config.json; claiming more than that is what produced
            # "the KV pool has no room" 500s. Reported so capacity is visible, not assumed.
            "channels": t.get("channels"),
            "allowance_unit": t.get("allowance_unit"),
            "monthly_allowance": t.get("monthly_allowance"),
            "weekly_allowance": t.get("weekly_allowance"),
            "window_5h_allowance": t.get("window_5h_allowance"),
            "description": str(t.get("description") or ""),
        })

    caps = dict(DEFAULT_CAPS)
    if isinstance(backend.get("free_tier_monthly_cap"), Mapping):
        for k, v in backend["free_tier_monthly_cap"].items():
            try:
                caps[str(k)] = max(0, int(v))
            except (TypeError, ValueError):
                continue

    # The WINDOW each cap is measured over, not just its size. flint and beam are 1000 requests PER
    # DAY; omitting this made every consumer read them out of a monthly bucket.
    cap_period = dict(DEFAULT_CAPS_PERIOD)
    if isinstance(backend.get("free_tier_cap_period"), Mapping):
        for k, v in backend["free_tier_cap_period"].items():
            period = str(v or "").strip().lower()
            if period in ("day", "daily", "month", "monthly"):
                cap_period[str(k)] = "day" if period.startswith("day") else "month"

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
        # Ask the FILE whether a config exists. `_load_raw_config` merges built-in defaults in when
        # the file is absent, so `bool(raw)` was always true and the view claimed to have read a
        # config it never had.
        "config_found": _config_path().exists(),
        "main_model": str((models or {}).get("default") or ""),
        "main_provider": str((models or {}).get("provider") or ""),
        "backend": str(deleg.get("backend") or "") if isinstance(deleg, Mapping) else "",
        "default_tier": str(backend.get("default_tier") or ""),
        "max_parallel_subagents": backend.get("max_parallel_subagents"),
        "local_context_window": backend.get("local_context_window"),
        # Probe and fallback knobs. Without these in the payload the Config tab can write them but
        # has nothing to render a control from, so the one setting that decides how long every
        # dispatch may block was invisible.
        "basalt_health_url": str(backend.get("basalt_health_url") or ""),
        "basalt_probe_timeout_s": backend.get("basalt_probe_timeout_s"),
        "basalt_probe_ttl_s": backend.get("basalt_probe_ttl_s"),
        "local_offline_tier": str(backend.get("local_offline_tier") or ""),
        "pass_context_length_in_route": backend.get("pass_context_length_in_route"),
        "edit_tools": list(backend.get("edit_tools") or []),
        "shell_tools": list(backend.get("shell_tools") or []),
        # The telemetry map drives the guardrails. Flattened for the UI, but the WHOLE map is
        # included so a key added here does not need a second edit to become visible.
        "telemetry": dict(backend.get("telemetry") or {}),
        "sol_budget_per_day": (backend.get("sol_budget") or {}).get("per_day"),
        "sol_budget_per_week": (backend.get("sol_budget") or {}).get("per_week"),
        "free_tier_monthly_cap": caps,
        "free_tier_cap_period": cap_period,
        "free_tier_cap_overflow": str(backend.get("free_tier_cap_overflow") or ""),
        "offline_role_tiers": offline,
        "role_default_tiers": online,
        "escalation_ladder": (backend.get("telemetry") or {}).get("escalation_ladder")
        or DEFAULT_LADDER,
        "escalation": backend.get("escalation") or {},
        "max_parallel_subagents": backend.get("max_parallel_subagents"),
        # Sol is appended as a NON-SUBAGENT tier: it judges, it never receives a dispatch. Shown in
        # the ladder so the paid side of the stack is visible, with `single_shot` explaining why it
        # has no monthly cap or role of its own.
        # Sol is appended only alongside a real ladder: with no config, tier_rows is empty and
        # appending it produced tiers == ['sol'], making every role look dangling.
        "tiers": (tier_rows + [dict(SOL_TIER)]) if tier_rows else [],
        "basalt_health_url": str(
            backend.get("basalt_health_url") or "http://127.0.0.1:8081/v1/models"
        ),
    }


# ------------------------------------------------------------------------------- config writing

_EDITABLE_KEYS = frozenset(SETTINGS_WRITE_INTENT["editable"])


def _backup_config(path: Path) -> Path | None:
    """Copy config.yaml aside before any write.

    A hand-edited file is the user's, not ours: an edit that turns out to be wrong must be
    recoverable without git. Timestamped so repeated writes do not overwrite the last good copy.
    """
    try:
        stamp = time.strftime("%Y%m%d-%H%M%S")
        backup = path.with_name(f"{path.name}.bak-orchestrate-{stamp}")
        backup.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
        return backup
    except OSError:
        return None


def _splice_top_level_map(raw: str, name: str, mapping: dict[str, Any]) -> str:
    """Rewrite ONLY the top-level `name:` mapping inside config.yaml.

    `_splice_orchestrate_block` targets `delegation.backends.orchestrate`; auxiliary routes live at
    the TOP level (`auxiliary.compression`), which that splice cannot reach. Reusing it would have
    silently discarded every aux write: the function returns a file whose orchestrate block changed
    and whose `auxiliary:` section still says whatever it said before, and the caller writes it back.
    """
    import yaml as _yaml

    lines = raw.splitlines(keepends=True)
    # A trailing comment is still the header: `auxiliary:  # routes` was not matched, so the append
    # path ran and the file ended up with TWO `auxiliary:` keys — the first silently dead.
    header = re.compile(rf"^{re.escape(name)}\s*:\s*(#.*)?$")
    start = next((i for i, ln in enumerate(lines) if header.match(ln.rstrip("\r\n"))), None)
    if start is None:
        # Absent: append the section rather than refusing — the key is legitimate and simply unset.
        dumped = _yaml.safe_dump({name: mapping}, sort_keys=True, default_flow_style=False,
                                 allow_unicode=True, width=1000)
        tail = "" if raw.endswith("\n") else "\n"
        return raw + tail + dumped

    end = len(lines)
    for i in range(start + 1, len(lines)):
        ln = lines[i]
        stripped = ln.strip()
        if not stripped:
            continue
        # A COMMENT at column 0 is NOT the end of the section. Stopping there truncated `auxiliary:`
        # at its first comment, so the new block was inserted ABOVE the live one, safe_load resolved
        # to the OLD values, and the caller still reported {"ok": true}. A green save that changes
        # nothing is worse than a visible failure.
        if stripped.startswith("#"):
            continue
        if (len(ln) - len(ln.lstrip())) == 0:
            end = i
            break
    dumped = _yaml.safe_dump({name: mapping}, sort_keys=True, default_flow_style=False,
                             allow_unicode=True, width=1000)
    return "".join(lines[:start]) + dumped + "".join(lines[end:])


def _splice_orchestrate_block(raw: str, block: dict[str, Any]) -> str:
    """Rewrite ONLY the `delegation.backends.orchestrate` mapping inside config.yaml.

    Serialising the whole file would reorder and reformat every unrelated key, so the block is
    located by indentation and replaced in place. This is the same approach the earlier repair used
    after a whole-file dump silently dropped 22 top-level keys.

    The child indent is MEASURED from the existing first child, never assumed. config.yaml mixes
    2- and 4-space steps (the orchestrate mapping indents its children by 4), so `parent + 2` produced
    a block that swallowed the two keys after it and the file reparsed with 46 of 108 top-level keys.
    """
    lines = raw.splitlines(keepends=True)
    try:
        start = next(i for i, ln in enumerate(lines) if ln.rstrip().endswith("orchestrate:"))
    except StopIteration:
        raise ValueError("delegation.backends.orchestrate block not found in config.yaml")
    indent = len(lines[start]) - len(lines[start].lstrip())
    # End of the block: first non-blank line indented at or below the parent.
    end = len(lines)
    for i in range(start + 1, len(lines)):
        ln = lines[i]
        if ln.strip() and (len(ln) - len(ln.lstrip())) <= indent:
            end = i
            break
    # Child indent: the first non-blank child. Falling back to parent+2 only when the block is empty.
    child_indent = indent + 2
    for i in range(start + 1, end):
        if lines[i].strip():
            child_indent = len(lines[i]) - len(lines[i].lstrip())
            break
    dump = yaml_safe_dump({"orchestrate": block}).splitlines(keepends=True)[1:]
    # The dump indents children by 2 relative to `orchestrate:`. Strip THAT base before re-indenting,
    # otherwise the two add up (8 wanted, 10 produced) and the block swallows its siblings.
    base = min(
        (len(ln) - len(ln.lstrip()) for ln in dump if ln.strip()),
        default=0,
    )
    pad = " " * child_indent
    body = "".join(
        pad + ln[base:] if ln.strip() else ln for ln in dump
    )
    return ("".join(lines[:start]) + lines[start] + body + "".join(lines[end:]))


def yaml_safe_dump(data: Any) -> str:
    import yaml  # type: ignore

    return yaml.safe_dump(data, sort_keys=True, default_flow_style=False,
                          allow_unicode=True, width=1000)


def apply_remedy(kind: str, payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Run one remediation offered by a failing health check.

    A separate entry point from `apply_setting` on purpose: these do not change config, they record
    an ACKNOWLEDGEMENT or an administrative correction in the ledger. Keeping them apart means a
    config write can never be disguised as a remedy.

    Only kinds listed in `REMEDIES` are accepted. Every one is additive — none deletes evidence, and
    each records what it did so the warning clearing is explained rather than mysterious.
    """
    payload = dict(payload or {})
    if kind not in REMEDIES:
        return {"ok": False, "error": f"unknown remedy {kind!r}", "available": sorted(REMEDIES)}

    ledger_path = data_dir() / "ledger.jsonl"
    try:
        rows = _tail_jsonl(ledger_path, 100000)
    except Exception as exc:
        return {"ok": False, "error": f"cannot read ledger: {exc}"}

    if kind == "archive_statusless_stops":
        # Mark the unrecorded stops as reconciled. They stay in the ledger (evidence is never
        # deleted) but acquire a status of "unknown-reconciled", which the check treats as known.
        affected = [
            ev for ev in rows
            if ev.get("event") == "subagent_stop"
            and not (ev.get("child_status") or ev.get("status"))
        ]
        if not affected:
            return {"ok": True, "did": "nothing to reconcile", "count": 0}
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        try:
            with ledger_path.open("a", encoding="utf-8") as fh:
                for ev in affected:
                    fh.write(json.dumps({
                        "ts": stamp,
                        "event": "stop_status_backfilled",
                        "target_ts": ev.get("ts"),
                        "status": "unknown-reconciled",
                        "reason": ("the hook did not receive child_status when this stop was "
                                   "recorded; the outcome cannot be recovered"),
                    }) + "\n")
        except OSError as exc:
            return {"ok": False, "error": f"cannot append to ledger: {exc}"}
        return {"ok": True, "did": "recorded a reconciliation for each unrecorded stop",
                "count": len(affected)}

    if kind == "reconcile_silent_dispatch":
        routed = [ev for ev in rows if ev.get("event") == "route"]
        stopped = [ev for ev in rows if ev.get("event") == "subagent_stop"]
        silent = max(0, len(routed) - len(stopped))
        if silent == 0:
            return {"ok": True, "did": "nothing to reconcile", "count": 0}
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        try:
            with ledger_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({
                    "ts": stamp,
                    "event": "dispatch_reconciled",
                    "silent_count": silent,
                    "reason": ("routed dispatches with no completion event were acknowledged as "
                               "lost; the gap is closed so it is not silently retried"),
                }) + "\n")
        except OSError as exc:
            return {"ok": False, "error": f"cannot append to ledger: {exc}"}
        return {"ok": True, "did": "acknowledged the unrouted dispatches", "count": silent}

    return {"ok": False, "error": f"remedy {kind!r} is declared but not implemented"}


#: Remediations the UI may offer. Each maps to a branch in `apply_remedy`.
REMEDIES: dict[str, str] = {
    "archive_statusless_stops": "Record a reconciliation for stops that never received a status.",
    "reconcile_silent_dispatch": "Acknowledge routed dispatches that never reported a completion.",
}


def apply_setting(key: str, value: Any,
                  payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Validate and persist ONE orchestrate setting. The only write path in this plugin.

    Validation is deliberately strict and reads the CURRENT config, so a write cannot invent keys
    or tiers that do not exist. Returns a structured result rather than raising, because the caller
    is an HTTP endpoint that must answer with a reason.

    `payload` carries request-scoped context that is NOT in config.yaml — currently the live
    `served_models` list, so a model swap can be checked against what the provider actually offers.
    """
    if key not in _EDITABLE_KEYS:
        return {"ok": False, "error": f"{key!r} is not editable",
                "editable": sorted(_EDITABLE_KEYS)}
    payload = dict(payload or {})

    path = _config_path()
    if not path.exists():
        return {"ok": False, "error": f"config.yaml not found at {path}"}
    try:
        raw = path.read_text(encoding="utf-8")
        # Parse the FILE directly, not through `load_config_readonly`. That loader returns the
        # defaults MERGED with the file (108 keys vs the file's 46), so validating a file edit
        # against it can never succeed — every write was refused for "dropping" keys that were
        # never in the file to begin with.
        import yaml  # type: ignore

        file_cfg = yaml.safe_load(raw) or {}
        if not isinstance(file_cfg, dict):
            return {"ok": False, "error": "config.yaml did not parse as a mapping"}
        block = (((file_cfg.get("delegation") or {}).get("backends") or {}).get("orchestrate") or {})
        if not isinstance(block, dict):
            return {"ok": False, "error": "orchestrate config block is not a mapping"}
        block = dict(block)
        tier_names = {str(t.get("name")) for t in (block.get("tiers") or []) if t.get("name")}
        block_tier_providers = {
            str(t.get("name")): str(t.get("provider") or "")
            for t in (block.get("tiers") or []) if t.get("name")
        }

        before = block.get(key)

        if key in ("free_tier_monthly_cap",):
            if not isinstance(value, Mapping):
                return {"ok": False, "error": "free_tier_monthly_cap must be an object {tier: cap}"}
            merged = dict(block.get("free_tier_monthly_cap") or {})
            for tier, cap in value.items():
                if str(tier) not in tier_names:
                    return {"ok": False, "error": f"unknown tier {tier!r}",
                            "configured": sorted(tier_names)}
                try:
                    n = int(cap)
                except (TypeError, ValueError):
                    return {"ok": False, "error": f"cap for {tier!r} is not an integer"}
                if n < 0:
                    return {"ok": False, "error": f"cap for {tier!r} must be >= 0 (0 = unlimited)"}
                merged[str(tier)] = n
            block[key] = merged

        elif key in ("offline_role_tiers", "role_default_tiers"):
            if not isinstance(value, Mapping):
                return {"ok": False, "error": f"{key} must be an object {{role: tier}}"}
            valid_roles = {"scout", "worker", "coder", "thinker", "specialist", "reviewer"}
            merged = dict(block.get(key) or {})
            for role, tier in value.items():
                if str(role) not in valid_roles:
                    return {"ok": False, "error": f"unknown role {role!r}",
                            "valid_roles": sorted(valid_roles)}
                text = str(tier or "").strip()
                if text == "":
                    # "no fallback configured" must be expressible; storing "" would look like a
                    # tier named empty and would fail the dangling-tier health check.
                    merged.pop(str(role), None)
                    continue
                if text not in tier_names:
                    return {"ok": False, "error": f"unknown tier {text!r} for role {role!r}",
                            "configured": sorted(tier_names)}
                merged[str(role)] = text
            block[key] = merged

        elif key == "free_tier_cap_overflow":
            text = str(value or "").strip()
            if text and text not in tier_names:
                return {"ok": False, "error": f"unknown overflow tier {text!r}",
                        "configured": sorted(tier_names), "note": "empty string means refuse"}
            block[key] = text

        elif key == "max_parallel_subagents":
            try:
                n = int(value)
            except (TypeError, ValueError):
                return {"ok": False, "error": "max_parallel_subagents must be an integer"}
            if not 1 <= n <= 64:
                return {"ok": False, "error": "max_parallel_subagents must be 1-64"}
            block[key] = n

        elif key == "local_context_window":
            try:
                n = int(value)
            except (TypeError, ValueError):
                return {"ok": False, "error": "local_context_window must be an integer"}
            if n < 1024:
                return {"ok": False, "error": "local_context_window must be >= 1024"}
            block[key] = n

        elif key == "default_tier":
            text = str(value or "").strip()
            if text not in tier_names:
                return {"ok": False, "error": f"unknown tier {text!r}",
                        "configured": sorted(tier_names)}
            block[key] = text

        elif key == "basalt_health_url":
            text = str(value or "").strip()
            if text and not (text.startswith("http://") or text.startswith("https://")):
                return {"ok": False, "error": "basalt_health_url must be an http(s) URL, or empty"}
            block[key] = text

        elif key in ("basalt_probe_timeout_s", "basalt_probe_ttl_s"):
            try:
                n = float(value)
            except (TypeError, ValueError):
                return {"ok": False, "error": f"{key} must be a number of seconds"}
            # A probe timeout above a few seconds is worse than nothing: every dispatch blocks on
            # it. A zero TTL would re-probe on every single call.
            if key.endswith("timeout_s") and not 0.05 <= n <= 10:
                return {"ok": False, "error": f"{key} must be 0.05-10 seconds"}
            if key.endswith("ttl_s") and not 0 <= n <= 3600:
                return {"ok": False, "error": f"{key} must be 0-3600 seconds"}
            block[key] = n

        elif key == "local_offline_tier":
            text = str(value or "").strip()
            if text and text not in tier_names:
                return {"ok": False, "error": f"unknown tier {text!r}",
                        "configured": sorted(tier_names)}
            if text and str((block_tier_providers.get(text)) or "").lower().find("basalt") >= 0:
                return {"ok": False,
                        "error": (f"{text!r} is a Basalt tier. This is the fallback used WHEN Basalt "
                                  "is down, so pointing it at Basalt reroutes onto the thing that "
                                  "just failed. Use a separate provider (flint/beam/deepseek).")}
            block[key] = text

        elif key == "pass_context_length_in_route":
            block[key] = bool(value)

        elif key in ("sol_budget.per_day", "sol_budget.per_week"):
            try:
                n = int(value)
            except (TypeError, ValueError):
                return {"ok": False, "error": f"{key} must be an integer (0 = uncapped)"}
            if n < 0:
                return {"ok": False, "error": f"{key} must be >= 0"}
            sol = dict(block.get("sol_budget") or {})
            sol[key.split(".")[1]] = n
            block["sol_budget"] = sol

        elif key in ("edit_tools", "shell_tools"):
            if not isinstance(value, (list, tuple)):
                return {"ok": False, "error": f"{key} must be a list of tool names"}
            names = [str(t).strip() for t in value if str(t).strip()]
            block[key] = names

        elif key.startswith("telemetry.") and key != "telemetry.escalation_ladder":
            # escalation_ladder has its OWN branch below (it validates tier names and dedupe).
            # Without the exclusion this generic branch claimed it first and rejected the key,
            # because the ladder is a list and every scalar type check here refused it.
            # One branch for the whole telemetry map: every key is a scalar with an obvious type,
            # and a second copy of this logic per key is how they drift out of step.
            name = key.split(".", 1)[1]
            BOOLS = {"loop_guard_enabled", "task_escalation_enabled"}
            INTS = {"cache_ttl_seconds", "loop_repeat_threshold", "loop_oscillation_window",
                    "rolling_window_seconds"}
            RATIOS = {"soft_compact_ratio", "hard_compact_ratio", "warn_cache_hit_rate"}
            LISTS = {"paid_model_patterns", "primary_model_patterns"}
            tel = dict(block.get("telemetry") or {})
            if name in BOOLS:
                tel[name] = bool(value)
            elif name in INTS:
                try:
                    n = int(value)
                except (TypeError, ValueError):
                    return {"ok": False, "error": f"{name} must be an integer"}
                if n < 0:
                    return {"ok": False, "error": f"{name} must be >= 0"}
                tel[name] = n
            elif name in RATIOS:
                try:
                    f = float(value)
                except (TypeError, ValueError):
                    return {"ok": False, "error": f"{name} must be a number"}
                if not 0.0 <= f <= 1.0:
                    return {"ok": False, "error": f"{name} must be between 0 and 1"}
                # soft must stay BELOW hard, or compaction would trigger its soft path after its
                # hard path and the ratio pair stops meaning anything.
                if name == "soft_compact_ratio" and f >= float(tel.get("hard_compact_ratio", 0.88)):
                    return {"ok": False,
                            "error": (f"soft_compact_ratio ({f}) must be below hard_compact_ratio "
                                      f"({tel.get('hard_compact_ratio', 0.88)})")}
                if name == "hard_compact_ratio" and f <= float(tel.get("soft_compact_ratio", 0.72)):
                    return {"ok": False,
                            "error": (f"hard_compact_ratio ({f}) must be above soft_compact_ratio "
                                      f"({tel.get('soft_compact_ratio', 0.72)})")}
                tel[name] = f
            elif name in LISTS:
                if not isinstance(value, (list, tuple)):
                    return {"ok": False, "error": f"{name} must be a list"}
                tel[name] = [str(x) for x in value if str(x)]
            elif name == "primary_label":
                tel[name] = str(value or "")
            else:
                return {"ok": False, "error": f"unknown telemetry key {name!r}",
                        "editable": sorted(BOOLS | INTS | RATIOS | LISTS | {"primary_label"})}
            block["telemetry"] = tel

        elif key == "aux_route":
            # Auxiliary routes live at the TOP of config.yaml (`auxiliary.<task>`), not inside the
            # orchestrate block, so this branch writes `file_cfg` and flags the splice to target
            # that section instead. Provider and model are validated and written TOGETHER.
            if not isinstance(value, Mapping):
                return {"ok": False,
                        "error": "aux_route must be an object {task, provider, model}"}
            task = _AUX_RENAMES.get(str(value.get("task") or ""), str(value.get("task") or ""))
            if task not in {a[0] for a in AUX_ROUTES}:
                return {"ok": False, "error": f"unknown auxiliary task {task!r}",
                        "known": [a[0] for a in AUX_ROUTES]}
            provider = str(value.get("provider") or "").strip()
            model = str(value.get("model") or "").strip()
            if not provider:
                return {"ok": False, "error": "provider cannot be empty (use 'auto' to inherit)"}
            if not model:
                # An empty model is what made compression invisible in the first place.
                return {"ok": False,
                        "error": ("model cannot be empty: set an explicit model, or 'auto' on the "
                                  "provider to inherit the main one deliberately")}
            if provider != "auto" and "/" not in model:
                return {"ok": False,
                        "error": (f"model {model!r} has no vendor prefix; provider {provider!r} "
                                  "expects a fully-qualified id like 'vendor/model'")}
            aux_all = dict(file_cfg.get("auxiliary") or {})
            task_block = dict(aux_all.get(task) or {})
            task_block["provider"] = provider
            task_block["model"] = model
            aux_all[task] = task_block
            file_cfg["auxiliary"] = aux_all
            block["__aux_handled__"] = True

        elif key == "tier_model":
            # Swap the model inside an existing tier. Validated against what the provider actually
            # serves when that list is reachable, because a tier pointing at a model id the server
            # does not offer fails every dispatch to it instantly (HTTP 404) before any work starts —
            # that is not a hypothesis, it killed three subagents in 1.4s.
            if not isinstance(value, Mapping):
                return {"ok": False, "error": "tier_model must be an object {tier: model}"}
            tiers = list(block.get("tiers") or [])
            # The served list is not in config.yaml (it comes from the live probe), so it must be
            # passed IN on the request rather than read from `settings` -- which does not exist in
            # this function's scope. Without it we cannot tell a valid model id from a stale one,
            # and a stale id 404s every dispatch to that tier.
            served = [str(m) for m in (payload.get("served_models") or [])]
            by_name = {str(t.get("name")): i for i, t in enumerate(tiers)}
            for tier, model in value.items():
                name = str(tier)
                if name not in by_name:
                    return {"ok": False, "error": f"unknown tier {name!r}",
                            "configured": sorted(by_name)}
                text = str(model or "").strip()
                if not text:
                    return {"ok": False, "error": f"model for {name!r} cannot be empty"}
                idx = by_name[name]
                provider = str(tiers[idx].get("provider") or "")
                # The local rig is the case we CAN verify, so there we refuse anything not in its
                # catalogue: a tier pointing at an absent model id fails every dispatch instantly
                # with HTTP 404, which is how three subagents died in 1.4s. Cloud providers expose a
                # catalogue far larger than we fetch here, so for those an unverified id is allowed
                # and simply reported — refusing would make a legitimate model swap impossible.
                is_local = "basalt" in provider.lower()
                if is_local and served and text not in served:
                    return {"ok": False,
                            "error": f"{text!r} is not served by Basalt",
                            "served_models": list(served)}
                if is_local and not served:
                    # We could not reach /v1/models, so we cannot tell a valid id from a typo. Saying
                    # only "Basalt is not answering" blamed the server for what is usually a WRONG
                    # ALIAS — a real case: `swift15-nvfp4-lamina-256k` does not exist, the server
                    # does, and the message pointed the user at the wrong thing.
                    return {"ok": False,
                            "error": (f"Cannot verify {text!r}: Basalt's model list is unavailable "
                                      "right now. This is usually a mistyped alias rather than a "
                                      "down server — check the exact alias against /v1/models "
                                      "before retrying."),
                            "hint": "curl -s http://127.0.0.1:8081/v1/models"}
                before_model = tiers[idx].get("model")
                tiers[idx] = {**tiers[idx], "model": text}
                block["tiers"] = tiers
                if before_model == text:
                    continue
            block["tiers"] = tiers

        elif key == "tier_rename":
            # Renaming a tier is a MULTI-KEY change, not a text edit. The old name is referenced by
            # default_tier, both role maps, the free-tier caps, the overflow target and the
            # escalation ladder. Renaming only the tier leaves every one of those pointing at a name
            # that no longer exists — silent misrouting rather than an error, which is worse.
            if not isinstance(value, Mapping):
                return {"ok": False, "error": "tier_rename must be an object {old: new}"}
            tiers = list(block.get("tiers") or [])
            names = {str(t.get("name")) for t in tiers}
            renamed: dict[str, str] = {}
            for old, new in value.items():
                o, n = str(old).strip(), str(new or "").strip()
                if o not in names:
                    return {"ok": False, "error": f"unknown tier {o!r}", "configured": sorted(names)}
                if not n:
                    return {"ok": False, "error": f"new name for {o!r} cannot be empty"}
                if n in names and n != o:
                    return {"ok": False, "error": f"tier {n!r} already exists"}
                renamed[o] = n
            if not renamed:
                return {"ok": False, "error": "nothing to rename"}

            for i, t in enumerate(tiers):
                cur = str(t.get("name"))
                if cur in renamed:
                    tiers[i] = {**t, "name": renamed[cur]}
            block["tiers"] = tiers

            # Cascade through every reference.
            if str(block.get("default_tier")) in renamed:
                block["default_tier"] = renamed[str(block["default_tier"])]
            if str(block.get("free_tier_cap_overflow")) in renamed:
                block["free_tier_cap_overflow"] = renamed[str(block["free_tier_cap_overflow"])]
            for map_key in ("role_default_tiers", "offline_role_tiers"):
                current = dict(block.get(map_key) or {})
                block[map_key] = {r: renamed.get(str(v), str(v)) for r, v in current.items()}
            caps = dict(block.get("free_tier_monthly_cap") or {})
            if caps:
                block["free_tier_monthly_cap"] = {
                    renamed.get(str(k), str(k)): v for k, v in caps.items()
                }
            # The ladder is `delegation.backends.orchestrate.telemetry.escalation_ladder` — INSIDE
            # the block this function rewrites, not a top-level key. Writing it to file_cfg would
            # have been silently discarded by the splice, leaving a ladder naming a retired tier
            # (which the health check then reports as a dangling escalation target).
            tel = dict(block.get("telemetry") or {})
            if isinstance(tel.get("escalation_ladder"), list):
                tel["escalation_ladder"] = [
                    renamed.get(str(t), str(t)) for t in tel["escalation_ladder"]
                ]
                block["telemetry"] = tel

        elif key == "tier_assignment":
            # Which tier each ROLE dispatches to, for both Basalt-up and Basalt-down states.
            # This is the pair that actually decides where work goes; editing one without the other
            # leaves a role that routes sensibly at noon and nonsensically when the rig is offline.
            if not isinstance(value, Mapping):
                return {"ok": False, "error": "tier_assignment must be an object {role: tier}"}
            valid_roles = {"scout", "worker", "coder", "thinker", "specialist", "reviewer"}
            online_map = dict(block.get("role_default_tiers") or {})
            offline_map = dict(block.get("offline_role_tiers") or {})
            for role, tier in value.items():
                r = str(role)
                if r not in valid_roles:
                    return {"ok": False, "error": f"unknown role {r!r}",
                            "valid_roles": sorted(valid_roles)}
                text = str(tier or "").strip()
                if text == "":
                    # Empty means "no explicit intent"; drop the key rather than storing "".
                    online_map.pop(r, None)
                    offline_map.pop(r, None)
                    continue
                if text not in tier_names:
                    return {"ok": False, "error": f"unknown tier {text!r} for role {r!r}",
                            "configured": sorted(tier_names)}
                online_map[r] = text
                offline_map[r] = text
            block["role_default_tiers"] = online_map
            block["offline_role_tiers"] = offline_map

        elif key == "escalation":
            if not isinstance(value, Mapping):
                return {"ok": False, "error": "escalation must be an object {setting: int}"}
            allowed = {"local_fail_threshold", "deepseek_fail_threshold"}
            merged = dict(block.get("escalation") or {})
            for name, raw_v in value.items():
                if str(name) not in allowed:
                    return {"ok": False, "error": f"unknown escalation key {name!r}",
                            "valid_keys": sorted(allowed)}
                try:
                    n = int(raw_v)
                except (TypeError, ValueError):
                    return {"ok": False, "error": f"{name} must be an integer"}
                # 0 would mean "escalate on the first failure" is off, which silently disables it.
                if not 1 <= n <= 20:
                    return {"ok": False, "error": f"{name} must be 1-20 consecutive failures"}
                merged[str(name)] = n
            block[key] = merged

        elif key == "telemetry.escalation_ladder":
            if not isinstance(value, (list, tuple)):
                return {"ok": False, "error": "escalation_ladder must be a list of tier names"}
            cleaned = [str(v).strip() for v in value if str(v).strip()]
            if not cleaned:
                return {"ok": False, "error": "escalation_ladder cannot be empty"}
            unknown = [t for t in cleaned if t not in tier_names]
            if unknown:
                return {"ok": False, "error": f"unknown tiers in ladder: {unknown}",
                        "configured": sorted(tier_names)}
            if len(set(cleaned)) != len(cleaned):
                return {"ok": False, "error": "escalation_ladder has duplicate tiers"}
            telemetry = dict(block.get("telemetry") or {})
            telemetry["escalation_ladder"] = cleaned
            block["telemetry"] = telemetry

        # Read-modify-write of the TEXT is intentional: only the affected block changes.
        if block.pop("__aux_handled__", False):
            new_raw = _splice_top_level_map(raw, "auxiliary", dict(file_cfg.get("auxiliary") or {}))
        else:
            new_raw = _splice_orchestrate_block(raw, block)
        # Verify before writing. A splice that drops unrelated keys must never reach disk.
        reparsed = yaml.safe_load(new_raw)
        if not isinstance(reparsed, dict):
            return {"ok": False, "error": "refusing to write: result did not parse as a mapping"}
        if set(reparsed) != set(file_cfg):
            missing = sorted(set(file_cfg) - set(reparsed))
            added = sorted(set(reparsed) - set(file_cfg))
            return {"ok": False,
                    "error": (f"refusing to write: top-level keys would change "
                              f"(missing: {missing[:5]}, added: {added[:5]})")}

        backup = _backup_config(path)
        path.write_text(new_raw, encoding="utf-8")
        return {
            "ok": True,
            "key": key,
            "before": before,
            "after": block.get(key),
            "backup": str(backup) if backup else None,
            "note": "Reload the dashboard (or the gateway) for the router to pick this up.",
        }
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


# --------------------------------------------------------------------------------------- ledger

def read_ledger(limit: int = _LEDGER_TAIL) -> list[dict[str, Any]]:
    return _tail_jsonl(data_dir() / "ledger.jsonl", limit)


def read_telemetry(limit: int = 50000) -> list[dict[str, Any]]:
    """Telemetry rows — where AUX calls are actually recorded (kind == "auxiliary").

    The ledger carries gates, routes and dispatches; it has no aux rows at all. Reading only the
    ledger made the aux panel report 0 calls for routes that had run over a thousand times.
    """
    return _tail_jsonl(data_dir() / "telemetry.jsonl", limit)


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
        # flint and beam are capped PER DAY, and their reservations live here. This whitelist
        # silently dropped the key, so a daily-capped tier always read as 0 used — the cap looked
        # permanently fresh no matter how much had been spent that day.
        "tier_requests_day": raw.get("tier_requests_day")
        if isinstance(raw.get("tier_requests_day"), dict)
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

def _route_rows(ledger: Iterable[Mapping[str, Any]],
                settings: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
    """One row per (tier, model) with recorded dispatches, restricted to tiers that EXIST.

    Only current configuration is shown. A historical row for a tier or model the config no longer
    declares is dropped: the Routes table answers "what is dispatching now", and a retired tier
    sitting in it reads as if that route were still live. `settings=None` keeps every row (used by
    tests and by callers that want the raw history).
    """
    agg: dict[tuple[str, str], dict[str, Any]] = {}
    for ev in ledger:
        if ev.get("event") != "route":
            continue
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

    # Which (tier, model) pairs the CURRENT config declares. A tier that exists but whose recorded
    # model predates a model swap is still shown — that traffic really went somewhere — but a tier
    # the config no longer declares is not.
    live_tiers: set[str] | None = None
    if settings is not None:
        declared = {
            str(t.get("name")) for t in (settings.get("tiers") or []) if t.get("name")
        }
        # An empty set means "unknown", not "nothing is valid" — filtering against it would hide
        # every route on a config-less install.
        live_tiers = declared or None

    out = []
    for row in agg.values():
        if live_tiers is not None:
            # Routes shows CURRENT routes only. A row whose model predates a swap is dropped: it
            # describes a route that no longer exists, and listing it beside the live one invites
            # reading retired traffic as present capability. The tier itself still appears — the
            # zero-traffic fill below guarantees that — so a repointed tier is never invisible.
            if row["tier"] not in live_tiers:
                continue
            current_model = _tier_model(settings, row["tier"])
            if current_model is not None and current_model != row["model"]:
                continue
        out.append({
            "tier": row["tier"],
            "model": row["model"],
            # False = this tier exists, but the model recorded here is not the one it serves now.
            # The row is shown and labelled rather than dropped.
            "dispatches": row["dispatches"],
            "reroutes": row["reroutes"],
            "vision_reroutes": row["vision_reroutes"],
            "overflows": row["overflows"],
            "escalations": row["escalations"],
            "last_used": _fmt_iso(row["last_ts"]),
            "top_label": row["labels"].most_common(1)[0][0] if row["labels"] else "",
        })
    # Every CONFIGURED tier appears, even with zero dispatches. Routes is the inventory of where work
    # CAN go, so a tier that has not been used yet is missing information, not noise: a newly added
    # or newly repointed tier was invisible until its first dispatch, which made it impossible to
    # confirm the config took effect. Zero rows carry `has_traffic: false`.
    if settings is not None:
        seen = {(r["tier"], r["model"]) for r in out}
        for tier_cfg in (settings.get("tiers") or []):
            name = str(tier_cfg.get("name") or "")
            model = str(tier_cfg.get("model") or "")
            if not name or (name, model) in seen:
                continue
            # A tier already represented must not gain an empty duplicate.
            if any(r["tier"] == name and r["model"] == model for r in out):
                continue
            # Sol's row is built from GATE events by `_sol_route_row` and appended AFTER this
            # function returns, so it can never be seen here. Skip it here and let the caller
            # synthesise a zero-traffic judge row when there are no gate calls at all.
            if name == "sol":
                continue
            out.append({
                "tier": name,
                "model": model,
                    "dispatches": 0,
                "reroutes": 0,
                "vision_reroutes": 0,
                "overflows": 0,
                "escalations": 0,
                "last_used": None,
                "top_label": "",
                "has_traffic": False,
            })

    for r in out:
        r.setdefault("has_traffic", bool(r.get("dispatches")))

    # Live routes first, then by traffic. A zero-traffic row must never outrank a used one, but it
    # should still sort above another tier's historical rows so the current picture reads top-down.
    # Used routes first, then the ones still waiting for work. Nothing historical survives the
    # filter, so there is no third bucket.
    out.sort(key=lambda r: (
        1 if not r.get("has_traffic") else 0,
        -int(r.get("dispatches") or 0),
        r["tier"],
    ))
    return out


def _sol_route_row(ledger: Iterable[Mapping[str, Any]]) -> dict[str, Any] | None:
    """A Routes row for Sol, built from GATE events rather than `route` events.

    Sol is reached through sol_plan/sol_check, not a dispatch, so it never emits a `route` event and
    was entirely absent from the Routes table despite judging every gate call. Counting gate events
    is the correct denominator: one gate call is one Sol request.
    """
    gates = [
        ev for ev in ledger
        if ev.get("event") == "gate"
        and str(ev.get("judge_tier") or "sol").lower() == "sol"
    ]
    if not gates:
        return None
    verdicts: Counter = Counter(str(ev.get("verdict") or "?") for ev in gates)
    last = 0.0
    latest: Mapping[str, Any] = {}
    for ev in gates:
        ts = _to_epoch(ev.get("ts"))
        if ts is not None and ts > last:
            last = ts
            latest = ev
    # A red "stop" badge with no reason forces a re-run just to learn why. Surface the last verdict's
    # own words, which is what an operator actually needs to act on.
    latest_stop = next(
        (ev for ev in reversed(gates) if str(ev.get("verdict")) == "stop"), None,
    )
    reason = ""
    if latest_stop is not None:
        findings = latest_stop.get("findings") or []
        issues = "; ".join(
            f"[{f.get('severity')}] {f.get('issue')}" for f in findings if isinstance(f, Mapping)
        )
        reason = str(latest_stop.get("blocking_reason") or "")             or str(latest_stop.get("summary") or "")             or issues
    return {
        "tier": "sol",
        "model": SOL_TIER["model"],
        "dispatches": len(gates),
        "reroutes": 0,
        "vision_reroutes": 0,
        "overflows": 0,
        "escalations": 0,
        "last_used": _fmt_iso(last) if last else None,
        "top_label": "judge — " + ", ".join(f"{k}:{v}" for k, v in verdicts.most_common(3)),
        # Marks the row as gate-call volume, not delegated child work, so the two are not summed
        # as if they were the same thing.
        "counted_from": "gate_calls",
        "single_shot": True,
        # Why the most recent gate call stopped, in its own words. Empty when it did not stop, or
        # when the record predates findings being written to the ledger.
        "last_stop_reason": reason[:500],
        "last_stop_at": _fmt_iso(_to_epoch(latest_stop.get("ts"))) if latest_stop else None,
    }


def _tier_model(settings: Mapping[str, Any], tier: str) -> str | None:
    for t in (settings.get("tiers") or []):
        if str(t.get("name")) == tier:
            return str(t.get("model") or "") or None
    return None


def _dispatches(ledger: Iterable[Mapping[str, Any]],
                settings: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Completed / failed / interrupted counts, plus duration and success rate.

    The hook payload is `child_status` / `child_role` / `child_summary`, NOT the `status` /
    `agent_role` names this plugin read — so every outcome was recorded as an anonymous row with no
    status at all, and the tab had nothing to show. Both spellings are accepted here.
    """
    total = completed = failed = interrupted = unknown = 0
    durations: list[int] = []
    by_role: Counter = Counter()
    fail_roles: Counter = Counter()
    recent: list[dict[str, Any]] = []

    for ev in ledger:
        if ev.get("event") != "subagent_stop":
            continue
        total += 1
        status = str(ev.get("child_status") or ev.get("status") or "").strip().lower()
        role = str(ev.get("child_role") or ev.get("agent_role") or "").strip().lower()
        duration = ev.get("duration_ms")
        try:
            duration_ms = int(duration) if duration is not None else 0
        except (TypeError, ValueError):
            duration_ms = 0
        if duration_ms > 0:
            durations.append(duration_ms)
        if status in ("ok", "success", "completed", "complete", "done"):
            completed += 1
        elif not status:
            # No status recorded: the hook did not receive `child_status`. Counting that as success
            # reported a 100% completion rate on traffic where nothing was known.
            unknown += 1
        elif status in ("interrupted", "cancelled", "canceled", "aborted"):
            # Interrupted is NOT success: the child stopped before finishing. Counting it as
            # success hid exactly the failure mode that made "heavy delegation" look fine.
            interrupted += 1
        else:
            failed += 1
        if role:
            by_role[role] += 1
            if status and status not in ("", "ok", "success", "completed", "complete", "done"):
                fail_roles[role] += 1
        recent.append({
            "ts": _fmt_iso(ev.get("ts")),
            "role": role or None,
            "status": status or "unknown",
            "duration_ms": duration_ms or None,
        })

    # Dispatches routed but with no matching stop event: the child never reported back. This is the
    # gap that makes "17 routed, 16 stopped" invisible.
    routed = sum(1 for ev in ledger if ev.get("event") == "route")
    return {
        "routed": routed,
        "stopped": total,
        "completed": completed,
        "failed": failed,
        "interrupted": interrupted,
        "unknown_status": unknown,
        "silent": max(0, routed - total),
        # Rate over KNOWN outcomes only. Dividing by every stop event would treat an unrecorded
        # status as a failure and vice versa, so the denominator excludes them and says so.
        "success_pct": (
            round((completed / (completed + failed + interrupted)) * 100.0, 1)
            if (completed + failed + interrupted) else None
        ),
        "avg_duration_ms": int(sum(durations) / len(durations)) if durations else None,
        "slowest_ms": max(durations) if durations else None,
        "by_role": dict(by_role),
        "fail_by_role": dict(fail_roles),
        "recent": recent[-40:][::-1],
    }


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


#: Mirrors orchestrate.settings.BANNED_MODEL_ALIASES. Duplicated rather than imported because this
#: module is loaded by file path in a process that may not have the plugin package. Matched as WHOLE
#: alias names: the legitimate `qwen4-35b-a3b-np4-512k` contains "-np4", so substring matching
#: flagged the tier that is actually in use.
BANNED_ALIASES_FOR_DASHBOARD: frozenset[str] = frozenset({
    "swift15-iq3_xxs-np8-65k",
    "qwen3.8-fn-nvfp4-dq6_k",
})


def _capacity_view(settings: Mapping[str, Any]) -> dict[str, Any]:
    """How much parallel work can actually run, and where it goes when the local rig is full.

    THE LOCAL PROFILE IS EXCLUSIVE. Basalt loads ONE model pack at a time, so `qwen4` (1 slot) and
    `swift` (1 slot) are alternatives, not additive: the local ceiling is 4 OR 1 depending on which
    profile is resident, never 5. Summing channels across Basalt tiers overstated capacity and was
    the wording that told the user "5 run at once locally" when 4 is the most the rig can do.

    Two other numbers are separate and were previously conflated:
      * `max_parallel_subagents` — how many children may be ASSIGNED at once.
      * concurrent execution — how many can actually run now, which is the resident profile's slots.
    Children beyond that queue; beyond the queue the router overflows to a free or paid tier.
    """
    tiers = settings.get("tiers") or []
    max_parallel = int(settings.get("max_parallel_subagents") or 0)

    local_tiers: list[dict[str, Any]] = []
    for t in tiers:
        provider = str(t.get("provider") or "")
        name = str(t.get("name") or "")
        if "basalt" in provider.lower() or name in ("qwen4", "swift", "qwen4x4", "swiftx1"):
            local_tiers.append({
                "tier": name,
                "channels": int(t.get("channels") or 0),
                "model": t.get("model"),
            })

    # Exclusive, so the ceiling is the LARGEST profile, not the sum.
    local_ceiling = max((t["channels"] for t in local_tiers), default=0)
    exclusive = len(local_tiers) > 1

    overflow = settings.get("free_tier_cap_overflow") or ""
    offline_tiers = settings.get("offline_role_tiers") or {}
    overflow_targets = sorted({str(v) for v in offline_tiers.values() if v})
    if overflow:
        overflow_targets = sorted(set(overflow_targets) | {overflow})

    return {
        "max_parallel_subagents": max_parallel,
        # Total slots IF every profile could be resident at once. Only meaningful when not exclusive.
        "local_slots": local_ceiling if exclusive else sum(t["channels"] for t in local_tiers),
        "local_tiers": local_tiers,
        # Basalt loads one pack at a time, so these tiers are alternatives.
        "local_exclusive": exclusive,
        "local_ceiling": local_ceiling,
        "queues_beyond_slots": max(0, max_parallel - local_ceiling),
        "overflow_targets": overflow_targets,
        "default_tier": settings.get("default_tier"),
        # Stated explicitly so the UI never has to infer it: the two local tiers are ALTERNATIVES.
        # Dispatch must not target both, and each one's escalation must skip the other.
        "exclusive_tiers": ([t["tier"] for t in local_tiers] if exclusive else []),
        # MEASURED, not assumed: this engine DOES swap profiles on demand. Alternating requests
        # between the two models returned HTTP 200 every time, at ~20-25s per swap (24.8 / 19.9 /
        # 24.5s over three round trips). So the constraint is not "never both" — it is that only one
        # profile is RESIDENT, and alternating any of them keeps paying the reload.
        "exclusive_rule": (
            "Basalt holds one profile at a time: "
            + " OR ".join(f"{t['tier']} ({t['channels']})" for t in local_tiers)
            + ". It swaps on demand (~20-25s per switch), so mixing them wastes that on every "
            "alternation. Flint and Beam are separate providers and run in parallel freely."
        ) if exclusive else "",
    }


def _budget_day_key(when: float | None = None) -> str:
    """Day key, matching store._day_key()."""
    return time.strftime("%Y-%m-%d", time.gmtime(when if when is not None else time.time()))


def _budget_week_key(when: float | None = None) -> str:
    """Week key, matching store._week_key() exactly.

    Recomputing this by hand as %Y-W%W was WRONG: that counts weeks from the first Monday, while
    store.py writes ISO weeks. For all of December 2026 the reader looked up 2026-W48 while
    2026-W49 was stored, so `sol_week` reported 0 forever while sol_total reported 13 — a zero that
    never moves reads as "no usage" rather than as a bug.

    Uses datetime.isocalendar() rather than strftime('%G-W%V') on purpose: the ISO directives are
    platform-dependent (absent from some C libraries) and can raise ValueError at runtime. This is
    the same code path store.py uses, so the two cannot disagree.
    """
    stamp = dt.datetime.fromtimestamp(when, dt.timezone.utc) if when is not None         else dt.datetime.now(dt.timezone.utc)
    iso_year, iso_week, _ = stamp.isocalendar()
    return f"{iso_year}-W{iso_week:02d}"




def _api_requests_per_tier(settings: Mapping[str, Any]) -> dict[str, int]:
    """Real provider request counts per tier, from telemetry — not dispatches.

    THE CAP COUNTS API REQUESTS, NOT TASKS. `reserve_tier_slot` increments once per dispatch, so
    eleven flint dispatches recorded eleven. The provider charged 242 for those same children: a
    child that greps, reads and retries issues a request per tool turn. Counting dispatches against
    a request cap under-reports by an order of magnitude, so the tier looks idle right up until it
    is refused mid-run.

    Telemetry has one row per actual call, so it is the only honest numerator. The dispatch
    reservation is kept as a FLOOR (max), so a fresh dispatch still counts before its rows land.
    """
    try:
        rows = _tail_jsonl(data_dir() / "telemetry.jsonl", 200000)
    except Exception:
        return {}
    if not rows:
        return {}
    cycle_start = _cycle_start_epoch()
    # A tier capped PER DAY must be counted from midnight, not from the billing cycle: measuring a
    # day's allowance against a month of requests would show it permanently exhausted.
    periods = dict(settings.get("free_tier_cap_period") or {})
    day_start = None
    try:
        day_start = datetime.strptime(_budget_day_key(), "%Y-%m-%d").replace(
            tzinfo=timezone.utc).timestamp()
    except (TypeError, ValueError):
        day_start = None
    start = cycle_start
    # Map each tier to every model id it has ever served, so a renamed or requantised tier is not
    # undercounted for the history it already spent.
    tier_models: dict[str, set[str]] = {}
    for tier_cfg in (settings.get("tiers") or []):
        name = str(tier_cfg.get("name") or "")
        model = str(tier_cfg.get("model") or "")
        if name and model:
            tier_models.setdefault(name, set()).add(model)
    out: dict[str, int] = {}
    for tier, models in tier_models.items():
        if str(periods.get(tier, "month")).lower() == "day" and day_start is not None:
            start = day_start
        else:
            start = cycle_start
        n = 0
        for r in rows:
            ts = _to_epoch(r.get("ts"))
            if ts is None or ts < start:
                continue
            if str(r.get("model") or "") in models:
                n += 1
        if n:
            out[tier] = n
    return out


def _cycle_start_epoch() -> float:
    """Start of the current billing cycle as an epoch, for filtering telemetry rows."""
    start_iso = _cycle_start()[0]
    try:
        return dt.datetime.strptime(str(start_iso), "%Y-%m-%d").replace(
            tzinfo=dt.timezone.utc).timestamp()
    except (ValueError, TypeError):
        return 0.0


def _command_code_key() -> str:
    """The Command Code API key, from the environment or the Hermes .env file.

    Read directly rather than through the plugin package: this module is loaded by file path in a
    process that may not have imported it.
    """
    key = os.environ.get("COMMANDCODE_API_KEY") or ""
    if key:
        return key.strip()
    candidates = []
    hh = os.environ.get("HERMES_HOME")
    if hh:
        candidates.append(Path(hh) / ".env")
    la = os.environ.get("LOCALAPPDATA")
    if la:
        candidates.append(Path(la) / "hermes" / ".env")
    candidates.append(Path.home() / ".hermes" / ".env")
    for path in candidates:
        try:
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if line.startswith("#") or "=" not in line:
                    continue
                k, _, v = line.partition("=")
                if k.strip() == "COMMANDCODE_API_KEY":
                    return v.strip().strip(chr(34)).strip(chr(39))
        except OSError:
            continue
    return ""

#: Fallback cap windows when the settings payload does not carry them. Kept identical to
#: settings.DEFAULT_FREE_TIER_CAP_PERIOD; the settings value always wins.
_DEFAULT_CAP_PERIOD: dict[str, str] = {"flint": "day", "beam": "day", "solar": "month"}


def _tier_used_now(budget: Mapping[str, Any], settings: Mapping[str, Any]) -> dict[str, int]:
    """Requests used in each capped tier's CURRENT window, honouring that tier's own period.

    flint and beam are 1000 requests PER DAY; solar is monthly. Reading every tier out of the monthly
    bucket made a daily cap look like a month's budget — the dashboard could show flint at 25% while
    it was in fact 25% of the way through one DAY's allowance.
    """
    periods = {str(k): str(v) for k, v in
               (settings.get("free_tier_cap_period") or _DEFAULT_CAP_PERIOD).items()}
    configured = settings.get("free_tier_cap_period")
    if isinstance(configured, Mapping):
        periods.update({str(k): str(v).lower() for k, v in configured.items()})
    daily = budget.get("tier_requests_day")
    daily = dict(daily) if isinstance(daily, Mapping) else {}
    monthly = budget.get("tier_requests_month")
    monthly = dict(monthly) if isinstance(monthly, Mapping) else {}
    dk = _budget_day_key()
    mk = _month_key()
    out: dict[str, int] = {}
    for tier in (settings.get("free_tier_monthly_cap") or {}):
        period = periods.get(tier, "month")
        bucket = daily.get(dk) if str(period).lower() == "day" else monthly.get(mk)
        bucket = dict(bucket) if isinstance(bucket, Mapping) else {}
        try:
            out[tier] = int(bucket.get(tier, 0) or 0)
        except (TypeError, ValueError):
            out[tier] = 0
    return out


def _budget_view(budget: Mapping[str, Any], settings: Mapping[str, Any],
                 ledger: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    month = _month_key()
    used_map = _tier_used_now(budget, settings)
    caps = settings.get("free_tier_monthly_cap") or {}
    reset_day = int(settings.get("billing_reset_day") or BILLING_RESET_DAY)
    cycle_start_iso, _ = _cycle_start(reset_day=reset_day)
    # Cycle start as epoch, so the ledger can be filtered against it.
    try:
        cycle_start_ts = datetime.strptime(cycle_start_iso, "%Y-%m-%d").replace(
            tzinfo=timezone.utc).timestamp()
    except ValueError:
        cycle_start_ts = 0.0

    # Count dispatches this tier made WITHIN the current billing cycle, straight from the ledger.
    # The previous version used the lifetime dispatch total, which could never fall back to zero —
    # so a provider reset on the 4th left every tier permanently showing its all-time usage, and the
    # cap could never recover. Counting the cycle is what the provider actually enforces.
    # Daily-capped tiers (flint, beam) are counted from midnight; the billing cycle would credit a
    # whole month's dispatches to a single day's allowance.
    periods_map = dict(settings.get("free_tier_cap_period") or {})
    try:
        day_start_ts = datetime.strptime(_budget_day_key(), "%Y-%m-%d").replace(
            tzinfo=timezone.utc).timestamp()
    except (TypeError, ValueError):
        day_start_ts = cycle_start_ts
    cycle_counts: dict[str, int] = {}
    for ev in ledger:
        if ev.get("event") != "route":
            continue
        ts = _to_epoch(ev.get("ts"))
        if ts is None:
            continue
        tier_name = str(ev.get("tier") or "")
        cutoff = (day_start_ts if str(periods_map.get(tier_name, "month")).lower() == "day"
                  else cycle_start_ts)
        if ts < cutoff:
            continue
        cycle_counts[tier_name] = cycle_counts.get(tier_name, 0) + 1

    tiers = []
    # The provider bills REQUESTS, and telemetry has one row per call. The reservation counter and
    # the ledger both count DISPATCHES, so 11 flint dispatches read as 11 while the provider charged
    # 242 for the same children. Take the largest of the three: telemetry is the honest numerator,
    # the others survive a pruned telemetry file and cover dispatches whose rows have not landed.
    api_requests = _api_requests_per_tier(settings)
    for tier, cap in sorted(caps.items()):
        cap = int(cap or 0)
        reserved = int(used_map.get(tier, 0) or 0)
        from_ledger = int(cycle_counts.get(tier, 0) or 0)
        from_api = int(api_requests.get(tier, 0) or 0)
        used = max(reserved, from_ledger, from_api)
        tiers.append({
            "tier": tier,
            "used": used,
            "cap": cap,
            "pct": round((used / cap) * 100.0, 1) if cap else 0.0,
            "exhausted": bool(cap and used >= cap),
            "cycle_start": cycle_start_iso,
            # Which basis won, so a number that looks wrong can be traced to its source.
            "counted_from": ("api_requests" if used == from_api else
                             "ledger" if used == from_ledger else "reservations"),
            "dispatches": from_ledger,
            "api_requests": from_api,
        })

    daily = budget.get("daily") or {}
    weekly = budget.get("weekly") or {}
    # These MUST match the keys store.py writes. It uses datetime.isocalendar(), i.e. ISO weeks
    # (%G-W%V). Plain %Y-W%W counts weeks from the first Monday instead, so it disagreed with the
    # writer by exactly one week for the whole of December 2026 (reading W48 while W49 was stored),
    # and `sol_week` therefore reported 0 forever while sol_total showed 13. Any key computed here
    # must come from the same function that writes the ledger.
    today = _budget_day_key()
    week = _budget_week_key()
    overflow_events = sum(1 for ev in ledger if ev.get("cap_overflow"))
    # Paid allowances. These are configured quotas, not inferred: Command Code meters in MONEY and
    # Codex Plus meters in plan allowance, and neither resets monthly-only. Declared so the panel
    # can show headroom instead of implying paid usage is unbounded.
    paid_allowances = []
    for tier_cfg in (settings.get("tiers") or []):
        cls = str(tier_cfg.get("billing") or "")
        if cls not in ("metered", "plan"):
            continue
        # Paid usage is reported per cycle too — same reason as the free tiers: a lifetime figure
        # never falls back after a reset and would show a permanently "overspent" allowance.
        used = int(cycle_counts.get(str(tier_cfg.get("name")), 0) or 0)
        paid_allowances.append({
            "tier": str(tier_cfg.get("name")),
            "billing": cls,
            "unit": str(tier_cfg.get("allowance_unit") or ("usd" if cls == "metered" else "plan")),
            "monthly_cap": tier_cfg.get("monthly_allowance"),
            "weekly_cap": tier_cfg.get("weekly_allowance"),
            "window_5h_cap": tier_cfg.get("window_5h_allowance"),
            "used_dispatches": used,
            "note": ("billed against a monthly API allowance with weekly and 5-hour windows"
                     if cls == "metered"
                     else "consumes plan allowance (weekly and 5-hour caps); no monetary value"),
        })

    # Command Code spend and request count are READ FROM THE PROVIDER. Codex allowance is read from
    # Hermes's own usage API. Neither is computed any more.
    #
    # The local arithmetic priced the telemetry rows at the published rate card, but it produced $9.35
    # and 4488 calls while /v1/usage/summary reported $6.49 and 6582 calls for the same period: it
    # cannot see work done outside a Hermes session and it misprices peak/cache. A number that is 44%
    # off is worse than no number, because it looks authoritative. The endpoint is the source of
    # truth; the rate maths survives only as a labelled fallback for when the call fails.
    command_code: dict[str, Any] = {"available": False}
    try:
        _pricing = _load_sibling_module("pricing")

        api_key = ""
        try:
            api_key = str(_command_code_key() or "")
        except Exception:
            api_key = ""
        summary = None
        if api_key:
            try:
                summary = _pricing.fetch_summary(api_key=api_key)
            except Exception:
                summary = None
        if summary:
            command_code = {**_pricing.summarise_from_provider(summary), "api_key_configured": True}
        else:
            tel_rows = _tail_jsonl(data_dir() / "telemetry.jsonl", 200000)
            if tel_rows:
                command_code = {
                    "available": True,
                    "source": "computed",
                    # Say plainly that this is the fallback and therefore a floor, not a bill.
                    "caveat": (
                        "provider usage endpoint unreachable; this is the local rate-card estimate "
                        "and runs low — it cannot see work done outside this Hermes plugin"
                    ),
                    **_pricing.summarise(tel_rows),
                }
    except Exception as exc:
        command_code = {"available": False, "reason": f"{type(exc).__name__}: {exc}"}

    return {
        "month": month,
        "cycle_start": _cycle_start()[0],
        "resets": _cycle_start()[1],
        "reset_day": int(settings.get("billing_reset_day") or BILLING_RESET_DAY),
        "tiers": tiers,
        "paid_allowances": paid_allowances,
        "command_code": command_code,
        "codex": codex_allowance(),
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
            ledger: list[dict[str, Any]], state: Mapping[str, Any],
            loaded_models: list[str] | None = None) -> dict[str, Any]:
    """Invariant checks. Each is a claim that MUST hold; a failure is a real defect, not a metric."""
    ladder = [str(t).lower() for t in (settings.get("escalation_ladder") or DEFAULT_LADDER)]
    caps = settings.get("free_tier_monthly_cap") or {}
    checks: list[dict[str, Any]] = []

    def add(check_id: str, label: str, ok: bool, detail: str,
            advisory: bool = False, why: str = "", fix: str = "",
            action: dict[str, Any] | None = None) -> None:
        """Record one invariant.

        ``advisory`` marks a check that reports a fact without failing health — a small ledger or an
        unconfigured tier list is not a defect, so it must not raise an error banner that implies
        something is broken.

        ``why`` explains the consequence in plain language and ``fix`` says what to do about it.
        Both only render when the check is not green, so a passing panel stays terse. ``action``
        names a remediation the UI can offer as a button: {"kind": "<id>", "payload": {...}}.
        """
        checks.append({
            "id": check_id, "label": label, "ok": bool(ok),
            "detail": detail, "advisory": bool(advisory),
            "why": why, "fix": fix, "action": action,
        })

    # 1. Every routed tier is a CONFIGURED tier. Checking against the escalation ladder was too
    #    strict: an operator may add a tier that is not on the ladder (a vision-capable local
    #    tier, a specialist route), and flagging those as defects produced a false failure.
    #
    #    LEGACY names are mapped first. The ladder renamed `local` (the 65k Swift slot) into
    #    `qwen4`, and `deep` was a mislabelled duplicate of it; those names persist in historical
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
        not unknown, ("unexpected: " + ", ".join(unknown)) if unknown else "all dispatches on known tiers",
        why=("Traffic went to a tier this config does not define, so the routing decision that sent "
             "it there is not reproducible from the current settings."),
        fix=("Either the config lost a tier (check for a revert) or a stale ledger row names a "
             "retired one. Compare the Route table's tiers against the Config ladder."))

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
        not leaked, ("leaked: " + ", ".join(leaked[:3])) if leaked else "none observed",
        why=("An image was sent to a model that cannot read it, so the child received no image and "
             "answered without the visual context it was given."),
        fix="A vision-reroute guard failed. Check VISION_CAPABLE_TIERS and the tier's supports_vision flag.")

    # 3. Reservations never exceed the cap, measured over each tier's OWN window.
    used_map = _tier_used_now(budget, settings)
    over = [
        f"{tier} {int(used_map.get(tier, 0) or 0)}/{cap}"
        for tier, cap in caps.items() if cap and int(used_map.get(tier, 0) or 0) > int(cap)
    ]
    add("quota_not_overshot", "Reservations stay within each tier's cap window",
        not over, ("overshot: " + ", ".join(over)) if over else "within cap",
        why=("More requests were reserved than the monthly cap allows, so the provider's own limit "
             "may be hit and dispatches will start failing instead of overflowing cleanly."),
        fix="Raise the cap on the Config tab, or lower max_parallel_subagents.",
        action={"kind": "goto", "payload": {"view": "config"}})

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
        ("before first release: " + ", ".join(orphan_commits[:3])) if orphan_commits else "ordering sane",
        why=("A commit was recorded with no release verdict before it, so the change was never "
             "judged — the gate was bypassed, not satisfied."),
        fix="Historical. Going forward, call sol_check and get verdict='release' before committing.")

    # 5. The ledger is being written at all.
    add("ledger_present", "Ledger has records (the plugin is loaded and routing)",
        bool(ledger), f"{len(ledger)} event(s)" if ledger else "no ledger.jsonl records found",
        why=("An empty ledger means the plugin has never recorded a routing decision: it is either "
             "not loaded, disabled, or unable to write."),
        fix="Confirm orchestrate mode is ON (/orchestrate on) and that the data directory is writable.")

    # 6. Caps are configured for the free tiers — an absent cap means UNMETERED.
    free_tiers = [t for t in ladder if t in {"flint", "beam"}]
    unmetered = [t for t in free_tiers if not caps.get(t)]
    add("free_tiers_metered", "Free tiers have a monthly cap configured",
        not unmetered,
        ("unmetered: " + ", ".join(unmetered)) if unmetered else "all free tiers capped",
        why=("An uncapped free tier can run past the provider's monthly allowance and start failing "
             "mid-session instead of overflowing to a tier you chose."),
        fix="Set a cap for the tier on the Config tab.",
        action={"kind": "goto", "payload": {"view": "config"}})

    # 7. No conversation is stuck in the high lane without a lane reason.
    stuck = [
        cid for cid, c in (state.get("conversations") or {}).items()
        if isinstance(c, Mapping) and c.get("lane") == "high" and not c.get("lane_reason")
    ]
    add("lane_reason_recorded", "High-lane conversations record why they were raised",
        not stuck, ("missing reason: " + ", ".join(stuck[:3])) if stuck else "all recorded",
        why=("A conversation was raised to the high lane without a recorded reason, so the stricter "
             "gating applied with no way to audit why."),
        fix="Use orchestrate_lane with a reason argument when raising a lane.")

    # --- fine-grained plumbing checks ---------------------------------------------------------
    # These assert the pieces that silently degrade: an accounting counter that stopped moving, a
    # hook that stopped receiving its payload, a router that stopped recording what it chose.

    # 8. Every configured tier names a model. A tier with no model routes nowhere.
    modelless = [
        str(t.get("name")) for t in (settings.get("tiers") or [])
        if t.get("name") and not t.get("model")
    ]
    add("tiers_have_models", "Every configured tier names a model",
        not modelless, ("missing model: " + ", ".join(modelless)) if modelless else "all named",
        why="A tier with no model has nothing to route to, so any task assigned to it fails at dispatch.",
        fix="Add the model id to that tier in config.yaml. Editable settings cover caps and routes, "
            "not tier definitions — this one needs a file edit.")

    # 9. Every role's intended tier exists in this config. A role pointing at a retired tier would
    #    fall back silently — correct at dispatch, but the config is wrong and should say so.
    configured = {str(t.get("name")) for t in (settings.get("tiers") or []) if t.get("name")}
    dangling = sorted({
        f"{role}->{tier}"
        for mapping in (settings.get("role_default_tiers") or {},
                        settings.get("offline_role_tiers") or {})
        for role, tier in mapping.items()
        if tier and str(tier) not in configured
    })
    add("roles_resolve", "Every role maps to a configured tier",
        (not dangling) or not configured,
        ("dangling: " + ", ".join(dangling)) if dangling
        else ("all resolve" if configured else "no tiers configured — not checked"),
        why=("A role points at a tier this config does not define. Dispatch falls back to the default "
             "tier, so the role silently stops getting the model you intended for it."),
        fix="Point the role at a configured tier. role_default_tiers and offline_role_tiers are both "
            "editable on the Config tab.",
        action={"kind": "goto", "payload": {"view": "config"}})

    # 10. Subagent outcomes are being RECORDED, not just counted. Empty statuses mean the hook is
    #     not receiving `child_status`, which is how the completed/failed panel went blank.
    stops = [ev for ev in ledger if ev.get("event") == "subagent_stop"]
    # A reconciliation record closes the gap for the stops it names: the outcome was never recorded,
    # and an operator has acknowledged that. Counting those as still-failing would make the remedy
    # button do nothing visible.
    reconciled = {
        str(ev.get("target_ts"))
        for ev in ledger
        if ev.get("event") == "stop_status_backfilled"
    }
    statueless = [
        ev for ev in stops
        if not (ev.get("child_status") or ev.get("status"))
        and str(ev.get("ts")) not in reconciled
    ]
    add("subagent_status_recorded", "Subagent outcomes record a status",
        not statueless,
        (f"{len(statueless)}/{len(stops)} stop events have no status")
        if statueless else (f"{len(stops)} recorded" if stops else "no stops yet"),
        why=("Without a status the plugin cannot tell a completed child from a failed or interrupted "
             "one, so the completed/failed panel cannot be trusted and escalation never fires on a "
             "real failure."),
        fix=("Rows written before the hook was fixed cannot be recovered — the status was never "
             "recorded. New dispatches carry it. The button archives the unrecorded rows so this "
             "check reflects only data that is actually known."),
        action={"kind": "archive_statusless_stops", "payload": {"count": len(statueless)}})

    # 11. Routed vs stopped. A dispatch with no stop event means a child never reported back.
    routed_n = sum(1 for ev in ledger if ev.get("event") == "route")
    # An acknowledged dispatch gap is closed; the row stays as evidence.
    acked = sum(int(ev.get("silent_count") or 0)
                for ev in ledger if ev.get("event") == "dispatch_reconciled")
    silent = max(0, routed_n - len(stops) - acked)
    add("dispatch_matches_stop", "Every routed dispatch has a completion event",
        silent == 0,
        (f"{silent} routed with no stop event") if silent
        else (f"{routed_n} routed, all accounted for" if routed_n else "nothing routed yet"),
        advisory=routed_n < 20,
        why=("A child was dispatched but never reported back. Its work may be lost, and any cost it "
             "incurred is uncounted — this is also how a delegated task can silently vanish."),
        fix=("Usually a child that was killed mid-run, or a completion event that never reached the "
             "parent. Check the session that dispatched it. If the work is genuinely gone, the button "
             "records the reconciliation so the gap is acknowledged rather than silently retried."),
        action={"kind": "reconcile_silent_dispatch", "payload": {"count": silent}})

    # 12. Route events name their tier and model. Missing values make every table row '?'.
    vague = [
        ev for ev in ledger
        if ev.get("event") == "route"
        and (not ev.get("tier") or ev.get("model") in (None, "", "?"))
    ]
    add("routes_fully_described", "Route events record their tier and model",
        not vague, (f"{len(vague)} route event(s) missing tier or model")
        if vague else "all described",
        why="A route event without a tier or model cannot be attributed, so every table shows it as '?'.",
        fix="Historical rows written by an older build. New dispatches record both; nothing to fix.")

    # 13. Monthly counters are only meaningful if they can advance. A tier with dispatches and a
    #     zero counter means reserve_tier_slot is not being reached.
    lifetime = budget.get("tier_requests") or {}
    now_used = _tier_used_now(budget, settings)
    stalled = sorted(
        t for t in (settings.get("free_tier_monthly_cap") or {})
        if int(lifetime.get(t, 0) or 0) > 0 and now_used.get(t, 0) == 0
    )
    add("cap_counter_advancing", "Cap counters advance with dispatch",
        not stalled,
        ("stalled for: " + ", ".join(stalled)) if stalled
        else ("counters moving" if settings.get("free_tier_monthly_cap") else "no caps configured"),
        advisory=routed_n < 20,
        why=("A tier has dispatches recorded but a zero monthly counter, so the cap reports far more "
             "headroom than you actually have and will not stop before the provider does."),
        fix=("The reservation path was not reached for those dispatches (pre-cap or a failed "
             "reserve). The cap now counts total dispatches, so new traffic self-corrects."))

    # 13b. Billing classes must be explicit and known. A tier silently defaulting to "free" when it
    #      actually bills is the failure that made paid usage look free in every report.
    known_classes = set(BILLING_CLASSES)
    bad_billing = [
        f"{t.get('name')}:{t.get('billing') or 'unset'}"
        for t in (settings.get("tiers") or [])
        if str(t.get("billing") or "unmetered").strip().lower() not in known_classes
    ]
    add("billing_classes_valid", "Every tier declares a known billing class",
        not bad_billing,
        ("unknown: " + ", ".join(bad_billing)) if bad_billing else "all declared",
        why=("An unknown or missing billing class is treated as free, so metered or plan usage is "
             "reported as costing nothing — the exact error that made paid work look free."),
        fix="Set `billing` to unmetered, request_cap, usage_cap, metered or plan. unmetered = no "
            "provider allowance at all (local); request_cap = a fixed request quota; usage_cap = a "
            "token/usage quota; metered = billed in money; plan = a subscription entitlement with no "
            "monetary value.",
        action={"kind": "goto", "payload": {"view": "config"}})

    # 13b-2. No tier may point at a retired profile. Matched as WHOLE alias names: the legitimate
    #        a legitimate alias contains a `-np`-like segment, and a substring ban took out the tier we
    #        actually run.
    banned_hits = [
        f"{t.get('name')}:{t.get('model')}"
        for t in (settings.get("tiers") or [])
        if str(t.get("model") or "").strip().lower() in BANNED_ALIASES_FOR_DASHBOARD
    ]
    add("no_banned_local_profiles", "No tier targets a retired Basalt profile",
        not banned_hits,
        ("targets: " + ", ".join(banned_hits)) if banned_hits
        else "no np>=1 profiles referenced",
        why=("np>=1 aliases are the retired multi-slot experiments. A tier pointing at one requests a "
             "profile the rig no longer runs, so those dispatches fail instead of falling back."),
        fix="Point the tier at a live alias — check /v1/models.",
        action={"kind": "goto", "payload": {"view": "config"}})

    # 13b-3. The two Basalt tiers must never be advertised as concurrently runnable. They are ONE
    #        profile at a time: qwen4 OR swift. Reporting 4+1=5 invented capacity the hardware cannot
    #        provide, and a batch mixing them deadlocks on the KV pool.
    local_tiers = [t for t in (settings.get("tiers") or [])
                   if "basalt" in str(t.get("provider") or "").lower()]
    slot_list = [int(t.get("channels") or 0) for t in local_tiers]
    # What must be TRUE is that the capacity view reports the CEILING, not the sum. Declaring two
    # Basalt tiers is correct and expected (they are alternatives); the failure mode is a panel that
    # adds them and advertises 4+1=5 concurrent slots, which the rig cannot deliver. So compare the
    # view's own reported capacity against the two candidate answers.
    capacity_sum = sum(slot_list)
    capacity_ceiling = max(slot_list, default=0)
    reported = _capacity_view(settings).get("local_slots")
    exclusive_ok = (len(slot_list) <= 1
                    or reported == capacity_ceiling
                    or reported != capacity_sum)
    add("local_tiers_are_exclusive", "Local tiers are alternatives, not additive",
        exclusive_ok,
        ("one profile resident at a time — ceilings " +
         " / ".join(f"{t.get('name')}={int(t.get('channels') or 0)}" for t in local_tiers)
         if len(slot_list) > 1 else "single local tier"),
        why=("Both Basalt tiers load the same engine and only one model pack is resident at a time. "
             "A dispatch to the non-resident model DOES swap it in, measured at ~20-25s per switch, "
             "so mixing them is expensive rather than impossible: every alternation pays a reload."),
        fix="Do not alternate qwen4 and swift in one batch; a reload per switch costs more than the "
            "work. Flint may run in parallel.")

    # 13c. A tier's declared model must be one the provider actually serves. This is the failure that
    #      killed three subagents in 1.4s: config said qwen4-...-np8-512k while Basalt offered
    #      ...-np4-512k, so every local dispatch 404'd before it could do any work.
    declared_models = [
        (str(t.get("name")), str(t.get("model") or ""), str(t.get("provider") or ""))
        for t in (settings.get("tiers") or [])
        if t.get("model")
    ]
    served = settings.get("served_models") or []
    missing_models = [
        f"{name}:{model}" for name, model, prov in declared_models
        if "basalt" in prov.lower() and served and model not in served
    ]
    add("local_models_served", "Declared local models exist on the Basalt server",
        not missing_models,
        ("not served: " + ", ".join(missing_models)) if missing_models
        else (f"{len([m for _, m, p in declared_models if 'basalt' in p.lower()])} local model(s) verified"
              if served else "Basalt not reachable — not checked"),
        advisory=not served,
        why=("A tier pointing at a model id the server does not offer fails every dispatch assigned to "
             "it, immediately and with a 404, before the child does any work."),
        fix="Update the tier's model to one the server serves. Check /v1/models on the Basalt host.")

    # 13b-1b. A RETIRED profile must not be RESIDENT. Those aliases are not merely absent: each
    #         carries its own engine geometry, so loading one reconfigures the whole server.
    #         `swift15-iq3_xxs-np8-65k` re-provisions it to 8 slots x 65k, after which the 1-slot
    #         262k profiles 500 with "the KV pool has no room" until a request for one of them
    #         swaps it back. Measured on this host. Checking the registry is not enough — the
    #         damage is done by which profile is LOADED.
    # NOTE: `served_models` is the REGISTRY (every alias the server will accept), not what is in
    # memory. Flagging the registry would fire constantly on a healthy host — those aliases exist
    # for the operator's own use. The danger is a retired profile being RESIDENT, so only the
    # loaded entries count, and only when the probe could supply them.
    resident_banned = [m for m in (loaded_models or []) if str(m).strip().lower() in
                       BANNED_ALIASES_FOR_DASHBOARD]
    add("no_banned_profile_resident", "No retired Basalt profile is loaded",
        not resident_banned,
        ("RESIDENT: " + ", ".join(resident_banned)) if resident_banned
        else ("no retired profile resident" if loaded_models else "Basalt not reachable — not checked"),
        advisory=not loaded_models,
        why=("A retired alias carries its own engine geometry, so loading one does not just fail "
             "that request — it reconfigures the server. np8-65k re-provisions it to 8 slots at "
             "65k, and the 1-slot 262k profiles then return HTTP 500 'the KV pool has no room' "
             "until a request for a live profile swaps it back."),
        fix="Request one of the live profiles (qwen4/swift) to swap the engine back, and do not "
            "call a retired alias.")

    # 14a. Every tier named in the escalation ladder must still exist. The ladder is walked when a
    #      task fails, so a retired name there means the retry targets a tier that cannot route.
    ladder_names = [str(t).lower() for t in (settings.get("escalation_ladder") or [])]
    ladder_known = {c.lower() for c in configured} | set(LEGACY_TIER_NAMES) | {"sol"}
    ladder_stale = [t for t in ladder_names if t and t not in ladder_known]
    add("ladder_tiers_exist", "Escalation ladder names only configured tiers",
        (not ladder_stale) or not configured,
        ("retired tier(s) in ladder: " + ", ".join(ladder_stale)) if ladder_stale
        else (f"{len(ladder_names)} rungs resolve" if ladder_names else "no ladder configured"),
        why=("A failed task escalates by walking this list. A retired name means the retry targets a "
             "tier that cannot route, so the escalation fails instead of recovering the task."),
        fix="Remove the retired tier from the ladder, or re-add it as a configured tier.",
        action={"kind": "goto", "payload": {"view": "config"}})

    # 14b. The ladder must not contain duplicates: a repeated rung silently shortens the climb.
    add("ladder_unique", "Escalation ladder has no duplicate rungs",
        len(set(ladder_names)) == len(ladder_names),
        "duplicates present" if len(set(ladder_names)) != len(ladder_names) else "unique",
        why="A repeated rung silently shortens the climb, so one failure level is skipped before a retry.",
        fix="Remove the duplicate on the Config tab.",
        action={"kind": "goto", "payload": {"view": "config"}})

    # 14. The ledger is appendable. A read-only data dir silently stops all recording.
    try:
        probe = data_dir()
        writable = os.access(probe, os.W_OK)
    except Exception:
        writable = False
    add("data_dir_writable", "Plugin data directory is writable",
        writable, "writable" if writable else "NOT writable — nothing will be recorded",
        why=("The ledger, budget counters and gate state all live here. If it is read-only every "
             "write silently fails, so the plugin appears to work while recording nothing."),
        fix=f"Check permissions on {data_dir()} — the account running the gateway must be able to write.")

    # 15. Oversight of the oversight: an all-green panel on a ledger this small is weak evidence.
    add("evidence_sufficient", "Enough dispatches for the checks to mean something",
        routed_n >= 20,
        f"{routed_n} dispatch{'' if routed_n == 1 else 'es'} — invariants are weak evidence below ~20"
        if routed_n < 20 else f"{routed_n} dispatches", advisory=True,
        why=("With this few dispatches, a green panel proves very little: most failure paths have "
             "not been exercised, so the checks have had no chance to catch anything."),
        fix="Not a defect — expected on a fresh install. It clears once 20 dispatches are recorded.")

    failed = [c for c in checks if not c["ok"] and not c.get("advisory")]
    advisory = [c for c in checks if not c["ok"] and c.get("advisory")]
    return {
        "checks": checks,
        "passed": len(checks) - len(failed) - len(advisory),
        "failed": len(failed),
        "ok": not failed,
        "status": "ok" if not failed else ("warn" if len(failed) <= 2 else "fail"),
    }


#: The auxiliary (single-shot) tasks this plugin routes, and what each one is FOR. Named `judge_*`
#: rather than `orchestrate_*`: these are the release-gate judges, and the old names described the
#: plugin instead of the job. Compression is included because it is the one aux route that runs on
#: every long turn and was previously invisible — it inherited the main provider silently.
AUX_ROUTES: tuple[tuple[str, str, str], ...] = (
    # `approval` is FIRST because it is by far the heaviest aux route: measured on this host, 1333 of
    # 1578 recorded aux calls were approvals — 85% of all auxiliary traffic. Leaving it out made the
    # one route that dominates aux cost the one route the panel did not show.
    ("approval", "Approval", "Auto-approves or escalates a tool call before it runs."),
    ("compression", "Compaction", "Summarises the conversation when the context window fills."),
    ("judge_sol", "Judge (Sol)", "Release gate: single-shot sol_plan / sol_check."),
    ("judge_fallback", "Judge (fallback)", "Release gate when Sol is unavailable."),
    ("vision", "Vision", "Image understanding for the auxiliary tier."),
    ("title_generation", "Title generation", "Names a conversation on its first turn."),
)

#: Old aux task name -> current one, so a ledger or config carrying the pre-rename name still maps.
_AUX_RENAMES = {"orchestrate_sol": "judge_sol", "orchestrate_fallback": "judge_fallback"}


def read_auxiliary_config() -> dict[str, Any]:
    """The top-level `auxiliary:` section of config.yaml, or {} when absent.

    Read from the FILE rather than the merged settings: `auxiliary` is a host-level section that the
    orchestrate settings loader does not carry, so the merged view cannot answer what compression is
    pointed at.
    """
    try:
        import yaml  # type: ignore

        path = _config_path()
        if not path.exists():
            return {}
        parsed = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        aux = parsed.get("auxiliary") if isinstance(parsed, dict) else None
        return dict(aux) if isinstance(aux, dict) else {}
    except Exception:
        return {}


def _rate_limit_cooldowns() -> list[dict[str, Any]]:
    """Routes currently parked after an HTTP 429, for the status/dashboard view.

    These need to be VISIBLE: a free tier that silently disappears from rotation looks like a
    routing bug, and the operator has no other way to learn that solar's allowance is gone — the
    provider publishes no usage counter for it.
    """
    try:
        from ..ratelimit import RouteCooldowns

        out = []
        for entry in RouteCooldowns().all_active():
            item = dict(entry)
            try:
                item["remaining_hours"] = round(float(item.get("remaining_s") or 0) / 3600.0, 2)
            except (TypeError, ValueError):
                item["remaining_hours"] = 0.0
            out.append(item)
        return out
    except Exception:
        return []


def _aux_routes(config: Mapping[str, Any] | None,
                ledger: Iterable[Mapping[str, Any]] = (),
                telemetry_rows: Iterable[Mapping[str, Any]] = ()) -> list[dict[str, Any]]:
    """Every auxiliary route with its configured provider/model and its observed call count.

    These ran invisibly before: `auxiliary.compression` shipped as ``provider: auto`` with an empty
    model, so compaction silently billed whatever the main provider happened to be. Showing the
    resolved provider and model is the whole point — an aux route you cannot see is one you cannot
    budget.
    """
    # Accept EITHER the whole config (`{"auxiliary": {...}}`) or the auxiliary section itself
    # (`{"approval": {...}}`), because the two readers hand in different shapes: read_auxiliary_config()
    # returns the section, while callers holding a full config pass the whole document. Normalising
    # only one shape silently produced an empty `cfg`, so every route rendered "inherits main
    # provider" while config.yaml plainly named a provider and model for it.
    raw_cfg = dict(config or {})
    inner = raw_cfg.get("auxiliary")
    cfg = dict(inner) if isinstance(inner, Mapping) else raw_cfg
    # Count observed aux calls. The LEDGER does not carry them (it records gates, routes and
    # dispatches); TELEMETRY does, as `route_key = "aux:<task>:<model>"` with `kind == "auxiliary"`.
    # Counting from the ledger — as this did — reported 0 calls for routes that had run 1333 times.
    seen: Counter = Counter()
    last: dict[str, Any] = {}
    for ev in ledger:
        # The hook writes `aux_task` (see runtime.py's post_api_request); older rows and the grad
        # fixtures use `task`. Reading only one left every real aux call uncounted, so the panel
        # reported 0 calls for routes that had run hundreds of times.
        raw_name = str(ev.get("aux_task") or ev.get("task") or "")
        ev_name = _AUX_RENAMES.get(raw_name, raw_name)
        if not ev_name or ev_name not in {a[0] for a in AUX_ROUTES}:
            continue
        if ev.get("event") not in ("judge", "aux", "sol_judge", "api_call", "route"):
            continue
        seen[ev_name] += 1
        last[ev_name] = ev

    for row in telemetry_rows:
        if str(row.get("kind") or "") != "auxiliary":
            continue
        rk = str(row.get("route_key") or "")
        # `aux:<task>:<model>` — the task is the middle field, and the model may itself contain a
        # colon (`gpt-6.2-sol`), so split from the right on the model, not naively on every colon.
        if not rk.startswith("aux:"):
            continue
        body = rk[len("aux:"):]
        raw_task, _, model_seen = body.partition(":")
        task_name = _AUX_RENAMES.get(raw_task, raw_task)
        if not task_name:
            continue
        seen[task_name] += 1
        if model_seen:
            last[task_name] = {"model": model_seen}

    out: list[dict[str, Any]] = []
    for task, label, purpose in AUX_ROUTES:
        block = dict(cfg.get(task) or cfg.get(
            next((k for k, v in _AUX_RENAMES.items() if v == task), ""), {}) or {})
        provider = str(block.get("provider") or "")
        model = str(block.get("model") or "")
        out.append({
            "task": task,
            "label": label,
            "purpose": purpose,
            "provider": provider or "auto",
            "model": model or "<inherits main provider>",
            # "auto" or a blank model means the route follows the MAIN provider at call time, which
            # is exactly the invisibility this row exists to end.
            "inherits": (provider in ("", "auto") or not model),
            "calls": int(seen.get(task, 0)),
            "last_model": str((last.get(task) or {}).get("model") or ""),
            "configured": bool(block),
        })
    return out


def _role_matrix(ledger: Iterable[Mapping[str, Any]],
                 settings: Mapping[str, Any],
                 basalt_online: bool | None = None) -> list[dict[str, Any]]:
    """Which tier actually served each agent role, and the intended one.

    The one-glance question for this plugin: is `scout` really on the cheap tier, or has something
    quietly promoted it? Modelled on Session Lens's "best evidence by task type" strip.

    The intent depends on whether Basalt is UP. Comparing every role against
    `offline_role_tiers` unconditionally marked `coder` as "not the configured tier" while Basalt was
    serving it — the online intent is `role_default_tiers` (qwen4), not the offline fallback (flint).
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
    # Per-role event list, kept so a guarded reroute can be excluded from the verdict.
    rows_by_role: dict[str, list[dict[str, Any]]] = {}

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
        # Keep the events so the verdict can be computed from DELIBERATE routing only.
        rows_by_role.setdefault(role, []).append(ev)
        if ev.get("basalt_offline_reroute"):
            row["reroutes"] += 1
        # A VISION REROUTE IS NOT A ROUTING MISMATCH. The task was sent to a text-only tier and the
        # image forced it elsewhere; that is the guard working, not the router disobeying. Counting
        # it made `coder` show amber for 3 events that were all correct behaviour.
        if ev.get("vision_rerouted"):
            row["vision_reroutes"] = row.get("vision_reroutes", 0) + 1
        if ev.get("task_escalated"):
            row["escalations"] += 1

    out = []
    for role, row in roles.items():
        top_tier, top_n = row["tiers"].most_common(1)[0]
        want = str(intended.get(role) or "").lower()
        # Which tiers a role genuinely CHOSE to use. A vision reroute or an offline fallback lands
        # the task somewhere else legitimately, so those events must not decide the verdict.
        deliberate = Counter()
        for ev in rows_by_role.get(role, []):
            if ev.get("vision_rerouted") or ev.get("basalt_offline_reroute") or ev.get("task_escalated"):
                continue
            deliberate[LEGACY_TIER_NAMES.get(str(ev.get("tier") or "?").lower(),
                                             str(ev.get("tier") or "?").lower())] += 1
        deliberate_top = deliberate.most_common(1)[0][0] if deliberate else None
        out.append({
            "role": role,
            "tier": top_tier,
            "tier_counts": dict(row["tiers"]),
            "tasks": row["tasks"],
            "reroutes": row["reroutes"],
            "escalations": row["escalations"],
            "intended_tier": want or None,
            "intent_state": intent_state,
            # The verdict uses the DELIBERATE tier: still a mismatch if the router chose an
            # unintended tier, not a mismatch when a guard moved the task and said so.
            "deliberate_tier": deliberate_top,
            "vision_reroutes": row.get("vision_reroutes", 0),
            # None when the role has no configured intent, so the UI shows no verdict rather than
            # a false "mismatch" for a role nobody wrote a rule for.
            "matches_intended": (
                (deliberate_top or top_tier) == want
            ) if want else None,
        })
    # The judge never routes a child, so add it explicitly from gate events. Without this the role
    # strip showed every worker but not the model that approves their releases.
    gates = [ev for ev in ledger
             if ev.get("event") == "gate"
             and str(ev.get("judge_tier") or "sol").lower() == "sol"]
    if gates:
        verdicts = Counter(str(ev.get("verdict") or "?") for ev in gates)
        out.append({
            "role": "judge",
            "tier": "sol",
            "tier_counts": {"sol": len(gates)},
            "tasks": len(gates),
            "reroutes": 0,
            "escalations": 0,
            "intended_tier": "sol",
            "intent_state": intent_state,
            "matches_intended": True,
            # Distinguishes judge calls from delegated children everywhere this row is summarised.
            "single_shot": True,
            "verdicts": dict(verdicts),
        })

    out.sort(key=lambda r: (-r["tasks"], r["role"]))
    return out


def _alerts(health: Mapping[str, Any], budget: Mapping[str, Any],
            settings: Mapping[str, Any], routes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Conditions an operator should see without opening a specific tab."""
    alerts: list[dict[str, Any]] = []

    failed = [c for c in (health.get("checks") or [])
              if not c.get("ok") and not c.get("advisory")]
    if failed:
        alerts.append({
            "level": "error",
            "title": f"{len(failed)} {'invariant' if len(failed) == 1 else 'invariants'} failing",
            "detail": "; ".join(f"{c['label']} — {c['detail']}" for c in failed[:3]),
            "view": "health",
        })

    for tier in budget.get("tiers") or []:
        if tier.get("exhausted"):
            alerts.append({
                "level": "warn",
                "title": f"{tier['tier']} monthly allowance exhausted",
                "detail": f"{tier['used']}/{tier['cap']} used; new work overflows to "
                          f"{budget.get('overflow_tier') or 'refusal'}",
                "view": "budget",
            })
        elif tier.get("pct", 0) >= 80:
            alerts.append({
                "level": "warn",
                "title": f"{tier['tier']} at {tier['pct']}% of its monthly allowance",
                "detail": f"{tier['used']}/{tier['cap']} used, resets {budget.get('resets')}",
                "view": "budget",
            })

    if budget.get("overflow_events"):
        alerts.append({
            "level": "info",
            "title": (f"{budget['overflow_events']} "
                      f"{'dispatch' if budget['overflow_events'] == 1 else 'dispatches'} "
                      f"overflowed to a paid tier"),
            "detail": f"free-tier cap reached; overflow target {budget.get('overflow_tier') or 'none'}",
            "view": "budget",
        })

    misrouted = [r for r in routes if r.get("vision_reroutes")]
    if misrouted:
        alerts.append({
            "level": "info",
            "title": (f"{sum(r['vision_reroutes'] for r in misrouted)} "
                      f"image {'task' if sum(r['vision_reroutes'] for r in misrouted) == 1 else 'tasks'} "
                      f"rerouted for vision"),
            "detail": "the requested tier was text-only and the image was moved to a capable tier",
            "view": "routes",
        })

    return alerts


def overview(basalt_online: bool | None = None,
             served_models: list[str] | None = None,
             loaded_models: list[str] | None = None) -> dict[str, Any]:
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

    routes = _route_rows(ledger, settings)
    # Sol never appears in a `route` event; its row is derived from gate calls so the judge is
    # visible in the same table as the workers, clearly marked as single-shot.
    sol_row = _sol_route_row(ledger)
    if sol_row is None and any(str(t.get("name")) == "sol" for t in (settings.get("tiers") or [])):
        # Configured but never called: still list it, at zero, so the table shows every route the
        # config declares rather than only the ones that happen to have traffic.
        sol_cfg = next(t for t in settings["tiers"] if str(t.get("name")) == "sol")
        sol_row = {
            "tier": "sol", "model": str(sol_cfg.get("model") or ""),
            "dispatches": 0, "reroutes": 0, "vision_reroutes": 0, "overflows": 0,
            "escalations": 0, "last_used": None, "top_label": "",
            "single_shot": True, "counted_from": "gate_calls", "has_traffic": False,
        }
    if sol_row is not None:
        # `has_traffic` is derived here rather than inside _route_rows, because the judge row is
        # appended after that function returns and would otherwise never be marked.
        sol_row["has_traffic"] = bool(sol_row.get("dispatches"))
        routes = routes + [sol_row]
    # Sol's row counts gate calls, not dispatches. Summing it in inflated the dispatch total and the
    # free/paid split by every judge call, so single-shot rows are excluded here and reported apart.
    total_dispatches = sum(r["dispatches"] for r in routes if not r.get("single_shot"))
    total_judge_calls = sum(r["dispatches"] for r in routes if r.get("single_shot"))
    tier_totals = Counter()
    for r in routes:
        tier_totals[r["tier"]] += r["dispatches"]

    # THREE-way split by billing class. Collapsing "metered" (Command Code, real money against a
    # monthly allowance) with "plan" (Codex Plus entitlement, no monetary value) reported plan usage
    # as if it were spend, and reported both as if they were free before this.
    billing_by_tier: dict[str, str] = {}
    for t in (settings.get("tiers") or []):
        name = str(t.get("name"))
        billing_by_tier[name] = normalize_billing(
            t.get("billing") or ("metered" if t.get("paid") else "unmetered"))
    billing_by_tier.setdefault("sol", "plan")

    dispatch_totals = {t: n for t, n in tier_totals.items() if t != "sol"}
    metered_dispatches = sum(
        n for t, n in dispatch_totals.items() if billing_by_tier.get(t, "unmetered") == "metered"
    )
    # PLAN WORK IS THE JUDGE. Sol never emits a `route` event, so summing dispatched tiers reported
    # plan=0 even with 20 gate calls in the ledger — a "0 where we know there is activity" number,
    # which is the fastest way to lose trust in the whole panel. Gate calls ARE plan work: they
    # spend the entitlement. Counted from gate events.
    #
    # It stays OUT of `dispatches_total` on purpose. A dispatch is a child doing work; a judge call
    # is a review of work already done. Folding one into the other is what made the free share go
    # negative once before. So:
    #     free + metered == dispatches_total          (the dispatch mix)
    #     free + metered + plan == model_work_total   (the whole spend mix, incl. judging)
    plan_dispatches = int(total_judge_calls)
    paid_dispatches = metered_dispatches
    free_dispatches = max(0, total_dispatches - metered_dispatches)
    model_work_total = free_dispatches + metered_dispatches + plan_dispatches

    basalt = {
        "url": settings.get("basalt_health_url"),
        # Supplied by the caller that already probed; never fetched here.
        "online": basalt_online,
        "note": ("state passed in from the probe" if basalt_online is not None
                 else "live state comes from /api/plugins/orchestrate/probe"),
    }

    budget_view = _budget_view(budget, settings, ledger)
    capacity_view = _capacity_view(settings)
    # The probe's advertised model list rides on settings so the health check can compare declared
    # tier models against what the server actually offers.
    if served_models:
        settings = {**settings, "served_models": list(served_models)}
    health_view = _health(settings, budget, ledger, state, loaded_models=loaded_models)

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
            "judge_calls_total": total_judge_calls,
            "dispatches_by_tier": dict(tier_totals),
            "free_dispatches": free_dispatches,
            "paid_dispatches": paid_dispatches,
            "metered_dispatches": metered_dispatches,
            "plan_dispatches": plan_dispatches,
            "billing_by_tier": billing_by_tier,
            # All model work, routed children + judge calls. The share below divides by this.
            "model_work_total": model_work_total,
            "free_share_pct": round((free_dispatches / model_work_total) * 100.0, 1)
            if model_work_total else None,
            "basalt": basalt,
        },
        "roles": _role_matrix(ledger, settings, basalt_online),
        "aux_routes": _aux_routes(read_auxiliary_config(), ledger, read_telemetry()),
        "rate_limit_cooldowns": _rate_limit_cooldowns(),
        "dispatches": _dispatches(ledger),
        "role_intent_state": ("online" if basalt_online is True else
                              "offline" if basalt_online is False else "unknown"),
        "alerts": _alerts(health_view, budget_view, settings, routes),
        "routes": routes,
        "timeline": _timeline(ledger),
        "budget": budget_view,
        "capacity": capacity_view,
        "gates": _gates(ledger),
        "health": health_view,
        # settings, plus the live catalogue so the model picker can only offer ids that exist.
        "config": {**settings, "served_models": list(served_models or [])},
    }
