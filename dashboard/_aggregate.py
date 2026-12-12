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
import contextlib
import datetime as dt
import json
import os
import re
import stat
import sys
import threading
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, NoReturn, Any, Iterable, Mapping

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


# ------------------------------------------------------------------------- chains and thinking
#: The order the Config UI cycles billing classes through. The tuple is the source; this is only
#: the list-shaped view the payload carries.
BILLING_CLASS_ORDER: tuple[str, ...] = BILLING_CLASSES

#: Roles, mirrored from `settings.ROLES` (duplicated for the same standalone-load reason as
#: BILLING_CLASSES; `test_chain_vocabulary_matches_the_settings_module` guards the drift).
ROLE_NAMES: tuple[str, ...] = ("scout", "worker", "coder", "thinker", "specialist", "reviewer")

#: Hops a chain may hold: primary, secondary, tertiary, ESCALATION. The routing box renders exactly
#: four dropdowns per entry, and the fourth hop is the entry's escalation target. Mirrors
#: `settings.CHAIN_MAX_HOPS` (drift-guarded by `test_chain_and_thinking_vocabulary_matches...`).
CHAIN_SLOTS: int = 4
#: The three CHAIN slot names a per-ALIAS entry declares. Its escalation target is `escalation`.
CHAIN_SLOT_NAMES: tuple[str, ...] = ("primary", "secondary", "tertiary")
#: The FOUR slots the routing box submits, in order; slot 3 is the escalation target.
CHAIN_SLOT_LABELS: tuple[str, ...] = (*CHAIN_SLOT_NAMES, "escalation")

# ------------------------------------------------------------------------- routing categories
#: The three routing categories, in ASCENT order: work starts at `local` and escalates upward.
#: Mirrored from `settings.CATEGORIES` (duplicated for the same standalone-load reason as the
#: constants above). A category is a designation on the alias ENTRY — never a model or provider
#: name — so a vendor rename cannot change a rung or its threshold.
ALIAS_CATEGORIES: tuple[str, ...] = ("local", "supplemental", "main")

#: Per-category failure thresholds that apply when the config does not state one. Mirrors
#: `settings.DEFAULT_FAILURE_THRESHOLDS`; the escalation banner and the runtime counters share these.
DEFAULT_FAILURE_THRESHOLDS: dict[str, int] = {"local": 2, "supplemental": 2, "main": 2}

#: The category the SHIPPED alias table assigns, keyed by the alias NAME only so a config that has
#: not yet been rewritten still renders the rung its entry would get by default. This is a migration
#: view of the default table, not a routing rule: every resolver prefers `category` on the entry.
DEFAULT_ALIAS_CATEGORIES: dict[str, str] = {
    "qwen4": "local",
    "swift": "local",
    "flint": "supplemental",
    "solar": "supplemental",
    "beam": "supplemental",
    "deepseek": "main",
    "sol": "main",
}

#: The shipped PROVIDER of each of those aliases. An entry that reuses a shipped name but points at a
#: different provider is a different route and must not inherit the shipped rung (a hosted alias
#: called `qwen4` would otherwise masquerade as the local rig).
DEFAULT_ALIAS_PROVIDERS: dict[str, str] = {
    "qwen4": "custom:basalt",
    "swift": "custom:basalt",
    "flint": "commandcode",
    "solar": "nous",
    "beam": "commandcode",
    "deepseek": "commandcode",
    "sol": "openai-codex",
}


def normalize_category(value: Any, default: str = "") -> str:
    """Map a configured category onto a known one, or "" when it is not one.

    An unknown value is NOT coerced: a typo in `category: mian` must stay visible (the entry renders
    unclassified and the validator refuses it) rather than silently promoting work to `main`.
    """
    cat = str(value or "").strip().lower()
    if cat in ALIAS_CATEGORIES:
        return cat
    return default


def alias_category(entry: Any) -> str:
    """The category an alias ENTRY declares, falling back to the shipped table for an old config."""
    if not isinstance(entry, dict):
        return ""
    declared = normalize_category(entry.get("category"))
    if declared:
        return declared
    name = str(entry.get("name") or "").strip().lower()
    shipped = DEFAULT_ALIAS_CATEGORIES.get(name, "")
    provider = str(entry.get("provider") or "").strip().lower()
    shipped_provider = DEFAULT_ALIAS_PROVIDERS.get(name, "")
    if shipped and provider and shipped_provider and provider != shipped_provider:
        # Same name, different endpoint: a different route. Inheriting the shipped rung here would let
        # a hosted alias called `qwen4` claim the local category.
        return ""
    return normalize_category(shipped)


def coerce_threshold(value: Any) -> int:
    """One failure threshold: a positive int, or 0 when the value is unusable."""
    try:
        return max(1, int(value))
    except (TypeError, ValueError):
        return 0


#: The old `escalation.*_fail_threshold` pair, folded into the category each one governed. Used
#: ONLY by the one-way migration in `_migrate_retired`; nothing reads it as a live setting.
_LEGACY_ESCALATION_KEYS: dict[str, str] = {
    "local_fail_threshold": "local",
    "deepseek_fail_threshold": "main",
}


def _failure_thresholds(block: Any) -> dict[str, int]:
    """The per-category failure thresholds in force, resolved to all three categories.

    ONE knob per category: `failure_thresholds: {local, supplemental, main}`. There is no second
    escalate-failure surface — a category with no value renders the shipped default so the UI never
    shows a blank where routing has a real answer.
    """
    backend = block if isinstance(block, Mapping) else {}
    out = dict(DEFAULT_FAILURE_THRESHOLDS)
    explicit = backend.get("failure_thresholds")
    if isinstance(explicit, Mapping):
        for category in ALIAS_CATEGORIES:
            n = coerce_threshold(explicit.get(category))
            if n:
                out[category] = n
    return out

# --- thinking vocabulary (mirrored from `settings`; drift-guarded by the same test) -----------
# The HOST honours ONE shape for this: a delegation route's `reasoning_effort`, validated with
# `parse_reasoning_effort` and preferred over `delegation.reasoning_effort` and the parent's level.
# The allowed values are per provider class and were established against the endpoints themselves
# (see the long note in settings.py): local Basalt renders each level through /apply-template,
# Command Code's relay validates its own enum, Codex uses the Astra ladder.
THINKING_OPTIONS_LOCAL_QWEN4: tuple[str, ...] = ("none", "low", "high", "xhigh")
THINKING_OPTIONS_LOCAL_QWEN: tuple[str, ...] = ("none", "low", "medium", "xhigh")
THINKING_OPTIONS_COMMANDCODE: tuple[str, ...] = ("low", "medium", "high", "xhigh", "max")
THINKING_OPTIONS_CODEX: tuple[str, ...] = ("low", "medium", "high", "xhigh", "max")
THINKING_DISABLED_WORDS: frozenset[str] = frozenset({"none", "off", "false", "disabled"})


def normalize_thinking(value: Any) -> str:
    """A thinking setting in the route vocabulary: a lowercased level, or "none", or "".

    Only the disable words are rewritten; an unknown level passes through verbatim so a validator
    can refuse it rather than silently coercing it into a level the operator did not choose.
    """
    text = str(value if value is not None else "").strip().lower()
    if not text:
        return ""
    return "none" if text in THINKING_DISABLED_WORDS else text


def thinking_options(provider: Any, model: Any) -> list[str]:
    """The thinking levels this alias' route actually honours, in cycle order.

    EMPTY is a real answer: the host ignores the key for a provider with no declared set, so a
    control there would be cosmetic. The UI must hide the control when this is empty.
    """
    prov = str(provider or "").strip().lower()
    bare = str(model or "").strip().lower().rsplit("/", 1)[-1]
    if prov == "custom:basalt" or prov.startswith("basalt"):
        if bare.startswith("qwen4"):
            return list(THINKING_OPTIONS_LOCAL_QWEN4)
        if bare.startswith(("swift15", "swift-", "swift1")):
            return list(THINKING_OPTIONS_LOCAL_QWEN)
        return []
    if prov == "openai-codex":
        return list(THINKING_OPTIONS_CODEX)
    if prov in {"commandcode", "commandcode-anthropic"}:
        return list(THINKING_OPTIONS_COMMANDCODE)
    return []


def _chain_slots(value: Any) -> list[str | None]:
    """A stored or posted chain as POSITIONS: index i is slot i, an unused slot is `None`.

    Positions are DATA, not whitespace. The routing box submits four slots per entry, so
    escalation-only arrives as `['', '', '', 'deepseek']`: the three leading blanks are the
    operator saying "nothing here" three times, and compacting them moves `deepseek` into primary.
    Accepts a list/tuple, a single string (slot 0), or a mapping keyed by slot name. Returned at
    FULL width so a caller can index a slot without guessing whether the list is padded.
    """
    if isinstance(value, Mapping):
        raw: list[Any] = [value.get(slot) for slot in CHAIN_SLOT_LABELS]
    elif isinstance(value, (list, tuple)):
        raw = list(value)
    else:
        raw = [] if value is None else [value]
    slots: list[str | None] = []
    for item in raw[:CHAIN_SLOTS]:
        text = item.strip() if isinstance(item, str) else ""
        slots.append(text or None)
    return slots + [None] * (CHAIN_SLOTS - len(slots))


def _stored_chain(value: Any) -> list[str | None]:
    """The list to PERSIST for a chain: positions preserved, TRAILING empties dropped.

    `[None, None, None, 'deepseek']` is stored exactly like that, so escalation-only reloads into
    escalation. Trailing holes carry no information, so trimming them keeps the file readable and
    keeps every chain the OLD writer produced byte-identical to its positional reading — that
    writer stripped blanks, so its output never had a hole at all.
    """
    slots = _chain_slots(value)
    while slots and slots[-1] is None:
        slots.pop()
    return slots


def _chain_hops(value: Any) -> list[str]:
    """The hops a chain actually NAMES, in slot order — empty positions skipped, never shifted.

    This is the walker. Skipping an empty slot is not compaction: a secondary hop stays secondary,
    it is only not a hop of its own. Callers that need positions use `_chain_slots`.
    """
    return [h for h in _chain_slots(value) if h]


def _padded_chain(hops: Iterable[str | None]) -> list[str | None]:
    """A chain at its FULL width, unused slots explicit `null` so the UI can render them."""
    out: list[str | None] = [str(h) if h else None for h in hops][:CHAIN_SLOTS]
    return out + [None] * (CHAIN_SLOTS - len(out))


def chain_payload(value: Any) -> dict[str, str | None]:
    """A per-ALIAS chain as `{primary, secondary, tertiary}`, unused hops `null`.

    The alias entry's escalation TARGET is its own field (`escalation`), not a fourth hop — the
    four-dropdown escalation belongs to the role/aux routing entries.
    """
    hops = _chain_hops(value)[:len(CHAIN_SLOT_NAMES)]
    return {slot: (hops[i] if i < len(hops) else None)
            for i, slot in enumerate(CHAIN_SLOT_NAMES)}


def _chain_refusal(value: Any, label: str) -> dict[str, Any] | None:
    """Reject shapes that would be lost or misinterpreted by slot decoding."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return {"ok": False,
                "error": (f"{label} must be a nonblank alias, slot list or slot mapping; "
                          "use an empty list or mapping to clear. Nothing was written.")}
    if isinstance(value, Mapping):
        # UNKNOWN SLOT KEYS REFUSE THE WHOLE WRITE. `_chain_slots` reads only
        # the known labels, so a misspelled key ({"escalaton": ...}) would
        # decode to an all-empty chain — and the writers treat empty as an
        # explicit clear, turning a typo into a DELETION of routing config.
        # A mixed mapping is refused too: applying the recognised part while
        # dropping the rest is the same silent loss. The accepted clear form
        # is an empty list / empty mapping / all-blank slots.
        _unknown_keys = [str(k) for k in value.keys() if str(k) not in CHAIN_SLOT_LABELS]
        if _unknown_keys:
            return {"ok": False,
                    "error": (f"{label} names unknown slot key(s) "
                              f"{', '.join(repr(k) for k in _unknown_keys)}; valid keys are "
                              f"{', '.join(CHAIN_SLOT_LABELS)}. Nothing was written."),
                    "unknown_slot_keys": _unknown_keys,
                    "valid_slot_keys": list(CHAIN_SLOT_LABELS)}
        raw = [value.get(slot) for slot in CHAIN_SLOT_LABELS]
    elif isinstance(value, (list, tuple)):
        raw = list(value)
    else:
        raw = [] if value is None else [value]
    for position, slot in enumerate(raw, 1):
        if slot is not None and not isinstance(slot, str):
            return {"ok": False,
                    "error": (f"{label} slot {position} must be a string or null, "
                              f"got {type(slot).__name__}. Nothing was written.")}
    if any(slot and slot.strip() for slot in raw[CHAIN_SLOTS:]):
        return {"ok": False,
                "error": (f"{label} has a populated slot beyond position {CHAIN_SLOTS}; "
                          f"a chain is at most {CHAIN_SLOTS} slots "
                          "(primary, secondary, tertiary, escalation)"),
                "max_hops": CHAIN_SLOTS}
    return None


def _first_enabled(hops: Iterable[str | None], disabled: set[str]) -> str | None:
    """The first hop that is present and NOT disabled — the one a chain would actually use.

    Disabled routes are SKIPPED here, not greyed: a disabled primary must not be chosen and then
    fail at dispatch, which is what "greyed" amounts to for a fallback chain.
    """
    for name in hops:
        text = str(name or "").strip()
        if text and text not in disabled:
            return text
    return None


def _read_chain_map(block: Mapping[str, Any], key: str) -> dict[str, list[str | None]]:
    """{role|task: [slot, ...]} from a config block, malformed entries dropped.

    Each chain is read POSITIONALLY (`_stored_chain`): a hole in the middle or at the front is the
    operator's choice of slot and survives the read, so `[null, null, null, 'deepseek']` stays an
    escalation-only chain instead of reloading as primary.
    """
    raw = block.get(key)
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, list[str | None]] = {}
    for name, chain in raw.items():
        slots = _stored_chain(chain)
        if slots:
            out[str(name)] = slots
    return out


def _chain_map_for_write(block: Mapping[str, Any], key: str) -> dict[str, list[str | None]]:
    """Decode the validated map without losing a stored empty entry."""
    raw = block.get(key)
    return {name: _stored_chain(spec) for name, spec in raw.items()} if isinstance(raw, Mapping) else {}


def _sync_aux_pairs(
    block: Mapping[str, Any],
    file_cfg: dict[str, Any],
    aliases: Iterable[Mapping[str, Any]],
) -> dict[str, Any]:
    """Rewire every aux task's persisted `auxiliary.<task>.{provider, model}` to its effective hop.

    The PAGE derives an aux route's destination from `aux_chain` + `disabled_aliases` (first enabled
    hop), but the HOST routes from the persisted provider/model pair. A change that alters the
    selected hop — disabling the head, re-enabling it, or repointing the alias it names — must move
    the pair in the SAME write, or the page reports a fallback the host is not using and the host
    keeps calling a route the operator switched off.

    The pair is written atomically (provider+model in one mapping, never one then the other).
    A chain whose every hop is unavailable is returned in ``blocked`` so the caller can REFUSE the
    whole change: silently keeping the old pair is exactly the desync this exists to prevent, and
    writing a pair for a disabled alias would route work onto a route the operator turned off.

    Mutates *file_cfg* in place and returns
    ``{"updated": {task: {alias, provider, model}}, "blocked": [{task, chain}], "missing": [...]}``.
    The caller still owns the `__aux_handled__` / `__block_dirty__` write flags.
    """
    out: dict[str, Any] = {"updated": {}, "blocked": [], "missing": []}
    chains = _read_chain_map(block, "aux_chain")
    if not chains:
        return out
    disabled = {str(x).strip() for x in (block.get("disabled_aliases") or []) if str(x).strip()}
    by_alias = {str(t.get("name")): dict(t) for t in aliases if isinstance(t, Mapping)}
    aux_all = dict(file_cfg.get("auxiliary") or {})
    changed = False
    for task, hops in chains.items():
        chosen = _first_enabled(hops, disabled)
        if not chosen:
            out["blocked"].append({"task": task, "chain": list(hops)})
            continue
        row = by_alias.get(chosen) or {}
        provider = str(row.get("provider") or "").strip()
        model = str(row.get("model") or "").strip()
        if not provider or not model:
            out["missing"].append({"task": task, "alias": chosen})
            continue
        current = dict(aux_all.get(task) or {})
        if (str(current.get("provider") or "").strip(),
                str(current.get("model") or "").strip()) == (provider, model):
            continue
        aux_all[task] = {**current, "provider": provider, "model": model}
        out["updated"][task] = {"alias": chosen, "provider": provider, "model": model}
        changed = True
    if changed:
        file_cfg["auxiliary"] = aux_all  # type: ignore[index]
    return out


def _event_alias(ev: Mapping[str, Any]) -> Any:
    """Read a ledger event's alias, accepting the pre-rename `tier` field.

    Every route event written before the tier->alias rename carries `tier`, not `alias`. Reading only
    the new name made all 60 historical rows report as unattributed ('?') and raised a health warning
    that looked like a bug in the ledger rather than a rename that had not been applied to old data.
    """
    val = ev.get("alias")
    if val:
        return val
    return ev.get("tier")


def _event_judge(ev: Mapping[str, Any]) -> str:
    """The alias that judged a gate event: prefer `judge_alias`, fall back to `judge_tier`.

    Historical gate events carry `judge_tier`; new ones `judge_alias`. Reading only
    `judge_alias` and defaulting a missing value to "sol" counted historical events as
    Sol calls even when they were judged by another alias.
    """
    val = ev.get("judge_alias")
    if val:
        return str(val)
    val = ev.get("judge_tier")
    if val:
        return str(val)
    return "sol"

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
        # Role/alias/model edits. These change where work actually goes, and switching a model
        # inside a alias is validated against the live /v1/models list for the local rig.
        "alias_add",
        "alias_remove",
        "alias_assignment",
        # The three-hop role chain. One write intent for {role: [alias, alias, alias]}; the legacy
        # `alias_assignment` pair keeps working because this path writes THOSE keys too.
        "role_chain",
        "alias_model",
        "alias_vision",
        # Where a route's thinking effort is set, and its billing class. Both are per-alias and both
        # are validated against what the host/endpoint actually honours for that alias.
        "alias_billing",
        "alias_thinking",
        # How many parallel tasks an alias can serve. The local rig is not uniform any more —
        # qwen4 is configured for 4, swift for 1 — and the operator must be able to change that
        # without hand-editing config.yaml.
        "alias_channels",
        "alias_rename",
        # REORDER the persisted alias table, one position at a time. The order of the `aliases`
        # list in config.yaml IS the order the payload emits, so moving an entry here moves the
        # table row and every dropdown that reads that list. No second ordering key to keep in
        # sync, and no derived sort that a reload could reshuffle.
        "alias_move",
        "route_disable",
        "free_alias_monthly_cap",
        # offline_role_aliases is settable on its own; role_default_aliases is NOT, because it is only
        # ever written together with it by `alias_assignment`. Advertising it separately promised a
        # control that does not exist — and a role edited in one map only is the defect that
        # `alias_assignment` exists to prevent.
        "offline_role_aliases",
        "free_alias_cap_overflow",
        "max_parallel_subagents",
        # How much of a diff the release gate may review. Without it a large change cannot be
        # released at all: the gate sees a truncated diff and refuses, naming this as the remedy.
        "max_diff_chars",
        "default_alias",
        # Which alias the single-shot release/plan judge runs on. The judge is resolved through the
        # alias table at call time, so swapping it is a config change; without this intent the
        # control would exist in the UI and the write would be refused as "not editable".
        "judge_alias",
        # The three routing CATEGORIES. A category is a designation on the alias ENTRY, never a model
        # or provider name: any alias may be put in any category, and several may share one. The
        # threshold that governs a rung is per-category, so a vendor rename never moves a threshold.
        "alias_category",
        # A plain per-ENTRY capability, default false. TRUE means the alias may judge but is never
        # spawned as a subagent; the ENTRY declares it, it is never keyed to a name or provider.
        # The UI must render a per-alias "single-shot / judge-only" toggle bound to this field.
        "alias_single_shot",
        "category_threshold",
        # The routing box's four dropdowns write `role_chain` / `aux_chain`. Each alias ENTRY still
        # CARRIES `chain` + `escalation` in the payload (the contract's entry shape), but those are
        # read-only: the grid edits the role/aux entry, not the alias row, so there is no alias-level
        # intent to advertise.
        # --- routing / probe -------------------------------------------------
        "basalt_health_url",
        "basalt_probe_timeout_s",
        "basalt_probe_ttl_s",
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
        # `telemetry.paid_model_patterns` is NOT here: it classifies spend in the ledger, not a
        # Config control. The "paid model" BOX was removed (the billing class says it), so the page
        # must not offer a pattern list either.
        "telemetry.primary_model_patterns",
        # --- auxiliary routes -------------------------------------------------
        # ONE key for provider+model together, not two per task. They must move as a pair: writing
        # the model first leaves a route pointing a Nous model at Command Code until the second
        # write lands, and a refused second write leaves it there permanently.
        "aux_route",
        # The aux chain: {task: [alias, ...]} BY NAME. Writing it also resolves the first enabled
        # hop onto `auxiliary.<task>.{provider, model}` — the pair the HOST actually routes from —
        # so the chain is live, not a note the UI stores.
        "aux_chain",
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
_PLUGIN_MODULES: dict[str, Any] = {}


def _plugin_module(relative: str) -> Any:
    """A module from the PLUGIN ROOT, however this file was loaded.

    ``relative`` is a path from the plugin directory — ``"settings"``,
    ``"telemetry/dispatch_pairing"``. Three attempts, in order:

      1. the package-relative import (this file loaded as ``orchestrate.dashboard._aggregate``);
      2. the absolute import (the suite runs with the plugins dir on ``sys.path``, so
         ``orchestrate`` is importable even though this file may not be in the package);
      3. loading ``<plugin>/<relative>.py`` by FILE PATH — the host's standalone load, where
         neither package context exists.

    Branch 3 is not a nicety. Without it a bare ``from orchestrate.settings import ...`` inside a
    REQUEST handler works under the test suite and raises ``ModuleNotFoundError`` in the running
    plugin, so every Config-page call 500s and the page looks like it vanished. Imports of plugin
    modules must never depend on how the host arranged ``sys.path``.
    """
    cached = _PLUGIN_MODULES.get(relative)
    if cached is not None:
        return cached

    import importlib

    if __package__:
        # `__package__` is the DASHBOARD package when the host imports this as
        # `orchestrate.dashboard._aggregate`, so try the parent package too: the modules we want
        # live at the plugin root, not beside this file.
        for pkg in dict.fromkeys((__package__, __package__.rpartition(".")[0])):
            if not pkg:
                continue
            try:
                module = importlib.import_module("." + relative.replace("/", "."), pkg)
                _PLUGIN_MODULES[relative] = module
                return module
            except Exception:
                continue
    try:
        module = importlib.import_module("orchestrate." + relative.replace("/", "."))
        _PLUGIN_MODULES[relative] = module
        return module
    except Exception:
        pass

    import hashlib
    from importlib.machinery import ModuleSpec
    from types import ModuleType

    root = Path(__file__).resolve().parent.parent
    # Anchor a private package to this checkout without executing the plugin entry point or
    # modifying sys.path. Nested modules retain their package context (e.g. `..store`).
    package_name = "_orchestrate_dashboard_plugin_" + hashlib.sha256(
        str(root).encode("utf-8")
    ).hexdigest()[:16]
    package = ModuleType(package_name)
    package.__package__ = package_name
    package.__spec__ = ModuleSpec(package_name, loader=None, is_package=True)
    package.__path__ = package.__spec__.submodule_search_locations = [str(root)]
    sys.modules.setdefault(package_name, package)
    module = importlib.import_module("." + relative.replace("/", "."), package_name)
    _PLUGIN_MODULES[relative] = module
    return module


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


def _pairing_module() -> Any:
    """The exact-id dispatch pairing module (`telemetry/dispatch_pairing.py`).

    The health check and its remedy must BOTH read their numbers from this one implementation: the
    old `routed - stops - acknowledged` subtraction was the phantom-gap the operator kept seeing.
    Resolved through `_plugin_module`, which falls back to loading the file by path because the
    dashboard is also imported standalone by the host, where no package context exists.
    """
    return _plugin_module("telemetry/dispatch_pairing")


def _usage_store() -> Any:
    """The plugin's store, so the dashboard mutates usage THROUGH the one owner of that file.

    The dashboard reads telemetry from disk (it runs out of process), but a WRITE like renaming an
    alias' usage must go through `store.OrchestrateStore` — it owns the cross-process lock and the
    legacy-mirror discipline. Returns None when the store cannot be imported, and the caller reports
    that rather than pretending the counters moved.
    """
    try:
        import importlib.util

        parent = Path(__file__).resolve().parent.parent
        for path in (parent / "store.py", Path(__file__).resolve().parent.parent / "orchestrate" / "store.py"):
            if path.exists():
                name = "_orchestrate_dash_store"
                if name in _SIBLING_MODULES:
                    mod = _SIBLING_MODULES[name]
                    return getattr(mod, "OrchestrateStore")(data_dir=data_dir())
                spec = importlib.util.spec_from_file_location(name, path)
                if spec is None or spec.loader is None:
                    continue
                mod = importlib.util.module_from_spec(spec)
                sys.modules.setdefault(name, mod)
                spec.loader.exec_module(mod)
                _SIBLING_MODULES[name] = mod
                return getattr(mod, "OrchestrateStore")(data_dir=data_dir())
    except Exception:
        return None
    return None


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

# Sol is NOT a subagent alias: it is the single-shot judge reached through judge_plan / judge_check.
# It never receives a dispatch, so it produces no `route` event. Its entry is sourced from the ONE
# default table in `settings` — never a second hardcoded constant — so the shipped judge, a seed for
# a missing entry, and the judge route all describe the same alias.
def _alias_table(block: Mapping[str, Any]) -> tuple[str, list[dict[str, Any]]]:
    """THE definition of which aliases exist, shared by the payload and every validator.

    The configured entries plus, under ONE rule, the shipped judge seed. That rule lives in
    `settings.judge_seed_applies` and is the SAME one `judge_route()` resolves against, so the page
    can never offer a judge the runtime will not resolve, nor hide one it will. It is a SEED: it is
    offered here, materialised into the file by the first write that targets it, and from then on
    the file entry is the only truth. Once the config names a judge of its own (or carries a
    single-shot entry), no seed is offered at all — that is what makes deleting `sol` stick.

    Returns the config key to write back (`aliases`, or legacy `tiers`) and the entries.
    """
    key = ("aliases" if isinstance(block.get("aliases"), list) and block.get("aliases")
           else ("tiers" if isinstance(block.get("tiers"), list) and block.get("tiers")
                 else "aliases"))
    entries = [dict(t) for t in (block.get(key) or []) if isinstance(t, Mapping)]
    module = _settings_module()
    if module is not None:
        try:
            entries = module.effective_alias_entries(
                entries, judge_alias=block.get("judge_alias")
            )
        except Exception:
            # The rule is not optional in the app (settings always imports); if it somehow cannot be
            # applied, fall back to the file's own entries rather than inventing a judge.
            pass
    return key, entries


def _write_alias_targets(key: str, value: Any) -> set[str]:
    """Alias names a write payload names, for materialising a seeded default on first edit."""
    if not isinstance(value, Mapping):
        return ({str(value).strip()}
                if key == "default_alias" and value
                else set())
    names: set[str] = set()
    if key == "alias_rename":
        names.update(str(k).strip() for k in value)
    elif key in ("free_alias_monthly_cap", "free_alias_uses"):
        names.update(str(k).strip() for k in value)
    elif key in ("alias_channels", "alias_vision", "alias_single_shot", "route_disable") and "alias" not in value:
        names.update(str(k).strip() for k in value)
    elif key == "alias_model" and "model" not in value and "alias" not in value:
        # Legacy {aliasName: modelId} map.
        names.update(str(k).strip() for k in value)
    else:
        name = str(value.get("alias") or value.get("name") or "").strip()
        if name:
            names.add(name)
    names.discard("")
    names.discard("served_models")  # request context, not an alias
    return names


def _default_judge_entry() -> dict[str, Any]:
    """The shipped judge alias entry, plus the display fields older payloads read."""
    module = _settings_module()
    if module is None or not hasattr(module, "SOL_JUDGE_ALIAS"):
        # The file-path branch of `_settings_module` makes this unreachable for a shipped plugin;
        # if it ever happens the config table is unreadable, and silently inventing a judge would
        # hide that from the operator. Say so instead.
        raise ImportError("orchestrate.settings is unavailable: cannot resolve the shipped judge")

    row = dict(module.SOL_JUDGE_ALIAS)
    row.setdefault("trust_supports_vision", bool(row.get("supports_vision")))
    row.setdefault("allowance_unit", "plan")
    return row

# Alias names that no longer exist, mapped to what they mean now. The ladder once had a single
# `local` alias plus a separate `deep` alias. Historical ledger rows still carry those names, and
# showing a retired name — or worse, counting it as an unknown-alias defect — misreports what
# happened.
#
# `deep` is the OLD NAME FOR DEEPSEEK, not another local slot. Mapping it to qwen4 (as this once
# did) reclassified paid DeepSeek dispatches as free local work, which inflated the free share.
LEGACY_ALIAS_NAMES: dict[str, str] = {
    "local": "qwen4",
    "deep": "deepseek",
    "qwen4x4": "qwen4",
    "swiftx1": "swift",
}

# Display order including retired names, so old rows sort sensibly next to current ones.
LADDER_ORDER = ["qwen4", "swift", "flint", "beam", "deepseek", "local", "deep", "sol"]
DEFAULT_OFFLINE = {"scout": "flint", "worker": "flint", "coder": "flint", "thinker": "beam"}

# Online role intent, mirroring `settings.ROLE_DEFAULT_ALIASES`. Duplicated rather than imported: the
# dashboard runs in a process that may not have loaded the plugin package, and this module states
# explicitly that it duplicates the plugin rather than importing it.
# Roles that do not dispatch a child at all. Shown in the role strip so the judge is visible
# alongside the workers, but never counted as a dispatch target.
SOL_ROLES = ("judge",)

DEFAULT_ROLE_ALIASES = {
    "scout": "qwen4", "worker": "qwen4", "coder": "qwen4",
    "thinker": "beam", "specialist": "deepseek", "reviewer": "deepseek",
}
DEFAULT_CAPS = {"flint": 1000, "beam": 1000}

#: Default cap WINDOWS. Matches settings.DEFAULT_FREE_ALIAS_CAP_PERIOD.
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
    config (that directory holds no config.yaml), which made every configured alias look unknown.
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


def _explicit_basalt_url(backend: Mapping[str, Any], aliases: list[Any]) -> str:
    """The Basalt `/models` URL the CONFIG names, or "" when none is configured.

    Deliberately separate from the reported `basalt_health_url`: that one falls back to the
    documented default so the tab can show where a probe WOULD go. Probing that default would make
    an unconfigured install — and every fixture in the suite — depend on whatever happens to be
    listening on 8081, which is both a test-fragility and a licence to invent truth.
    """
    raw = str(backend.get("basalt_health_url") or "").strip()
    if raw:
        return raw
    for row in aliases:
        if not isinstance(row, Mapping):
            continue
        if "basalt" not in str(row.get("provider") or "").lower():
            continue
        health = str(row.get("health_url") or "").strip()
        if health:
            return health
        base = str(row.get("base_url") or "").strip()
        if base:
            return base.rstrip("/") + "/models"
    return ""


def _basalt_url(backend: Mapping[str, Any], aliases: list[Any]) -> str:
    """The URL to REPORT (configured, else the documented default)."""
    return _explicit_basalt_url(backend, aliases) or "http://127.0.0.1:8081/v1/models"


def _settings_module() -> Any:
    """The plugin's `settings` module, however this file was loaded.

    This module is imported both as `orchestrate.dashboard._aggregate` and standalone by absolute
    path (no package parent). `_plugin_module` covers the third case — neither package context —
    by loading `settings.py` from disk, which is what the host's load mode needs and what a bare
    `orchestrate.settings` import could not do.
    """
    try:
        return _plugin_module("settings")
    except Exception:
        return None


def _served_models_from_endpoint(url: str) -> list[str]:
    """Live model ids from the rig, through the plugin's ALREADY-CACHED catalogue.

    Reuses `settings._catalogue` — the 15s hit cache and 8s negative-miss window that
    `load_settings()` itself uses — rather than opening a second HTTP client with its own cache.
    A second client would double the probe cost on the hot path and, worse, let the dashboard and
    the router disagree about what the engine serves.

    Never raises: an unreachable or unparseable endpoint returns `[]`, which callers report as
    "could not verify" rather than inventing a list.
    """
    if not url:
        return []
    module = _settings_module()
    if module is None:
        return []
    try:
        ids, _windows = module._catalogue(str(url))
    except Exception:
        return []
    return [str(m) for m in (ids or []) if m]


_CONTEXT_SUFFIX = re.compile(r"-\d+[kKmM]$")


def _served_stem(model_id: str) -> str:
    """*model_id* with ONE trailing context token removed (`-512k`, `-1m`, `-65536`).

    A Basalt quant id carries its context size as a trailing token, so that one token is the part
    that changes on a re-provision. Removing exactly one keeps the architecture significant:
    `qwen4-35b-a3b-512k` -> `qwen4-35b-a3b`, while `swift15-iq3_xxs-np8-65k` -> `swift15-iq3_xxs-np8`.
    """
    return _CONTEXT_SUFFIX.sub("", str(model_id or "").strip())


def _nearest_served_model(model: str, served: list[str]) -> str | None:
    """The served id *model* most likely MEANT, or None when nothing is close or it is ambiguous.

    Two passes, in order of confidence:
      1. the same architecture stem once a trailing context suffix is stripped — this is the
         operator's own case, `qwen4-35b-a3b-512k` typed against a rig serving `qwen4-35b-a3b`;
      2. `difflib` near-miss, for a typo that is not merely a suffix.

    An ambiguous stem (two served ids sharing it) suggests NOTHING: guessing between them is how
    work lands on a model nobody chose.
    """
    text = str(model or "").strip()
    if not text or not served:
        return None
    stem = _served_stem(text)
    same_stem = [m for m in served if _served_stem(m) == stem]
    if len(same_stem) == 1:
        return same_stem[0]
    if len(same_stem) > 1:
        return None
    try:
        import difflib

        close = difflib.get_close_matches(text, list(served), n=1, cutoff=0.6)
    except Exception:
        close = []
    return close[0] if close else None


def _model_refusal(model: str, served: list[str], alias: str,
                   served_from: str = "endpoint") -> dict[str, Any]:
    """The refusal for an id the rig genuinely does not serve — with what to use instead.

    The old text ("is not served by Basalt") told the operator nothing they did not already know,
    which is useless in the one case it fires: they are CORRECTING a stale id and need to see the
    list. So it carries the served ids, the nearest match, and says which one is wrong.
    """
    suggestion = _nearest_served_model(model, served)
    message = (f"{model!r} is not served by Basalt, so every dispatch to alias {alias!r} would fail "
               f"with HTTP 404. Served ids: {', '.join(served)}.")
    if suggestion:
        message += (f" Did you mean {suggestion!r}? The value being replaced is usually the stale "
                    f"one: a trailing context token (like '-512k') that the endpoint does not use.")
    else:
        message += " No close match was found; copy an id exactly as listed above."
    out: dict[str, Any] = {"ok": False, "error": message, "served_models": list(served),
                           "served_from": served_from}
    if suggestion:
        out["suggestion"] = suggestion
    return out


def _thinking_refusal(alias: str, thinking: str, options: list[str],
                      provider: Any = "", model: Any = "") -> dict[str, Any]:
    """The refusal for a thinking level this alias' route will not honour — with the real set.

    A refused level must never be silently coerced: `high` on a qwen4 pack is a different control
    from `high` on the Codex ladder, and quietly rewriting it would report a setting the operator
    did not make. When the set is empty the message says the provider ignores the key, which is the
    one case where there is nothing to choose.
    """
    if not options:
        return {"ok": False,
                "error": (f"alias {alias!r} takes no thinking setting: provider {provider!r} / model "
                          f"{model!r} ignores reasoning effort, so a control here would be cosmetic"),
                "thinking_options": []}
    return {"ok": False,
            "error": (f"thinking {thinking!r} is not honoured by alias {alias!r} "
                      f"({provider}/{model}). Allowed, in order: {', '.join(options)}."),
            "thinking_options": list(options)}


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

    # THE alias table: configured entries plus any missing shipped default (the judge). One
    # definition shared with `apply_setting`, so an alias shown here is never refused as unknown.
    # `aliases` is the current key; `tiers` is the pre-rename spelling, read through the same helper.
    _alias_key, aliases = _alias_table(backend)
    # Per-route enable/disable. A legacy config without the key reads as "every alias
    # enabled": an empty list, never a phantom disable. De-duplicated, stable-ordered.
    raw_disabled = backend.get("disabled_aliases")
    disabled_aliases: list[str] = []
    if isinstance(raw_disabled, (list, tuple)):
        seen_disabled: set[str] = set()
        for item in raw_disabled:
            name = str(item).strip()
            if name and name not in seen_disabled:
                seen_disabled.add(name)
                disabled_aliases.append(name)
    disabled_set = set(disabled_aliases)
    alias_rows = []
    for t in aliases:
        if not isinstance(t, Mapping):
            continue
        name = str(t.get("name") or "")
        alias_rows.append({
            "name": name,
            "model": str(t.get("model") or ""),
            "provider": str(t.get("provider") or ""),
            # The rung this entry belongs to. Designation, not identity: the Config UI moves an alias
            # between categories by writing this field, and every threshold/escalation decision reads
            # it (never the model or provider string). It is ASSIGNABLE but not a displayed column.
            "category": alias_category(t),
            # THE ROUTING ROW. `chain` is this entry's three routing hops and `escalation` its
            # escalation target — the four dropdowns the Config routing box renders. There is no
            # separate top-level escalation-routing structure.
            "chain": chain_payload(t.get("chain")),
            "escalation": str(t.get("escalation") or ""),
            # R23: vision is NOT a headline per-alias column. The capability claim survives as
            # underlying data (`trust_supports_vision`) so the override + health checks keep
            # working, but `supports_vision` is deliberately NOT emitted here.
            "trust_supports_vision": bool(t.get("trust_supports_vision",
                                                t.get("supports_vision", False))),
            # The billing CLASS is the only billing fact: unmetered / request_cap / usage_cap /
            # metered / plan. It already says whether a route spends an allowance, so there is no
            # separate derived `paid` flag to drift out of step with it.
            "billing": normalize_billing(t.get("billing")),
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
            # The ROLE capability the entry carries. The judge is not special by name; any entry
            # with this flag is single-shot and is kept out of the route ladder.
            "single_shot": bool(t.get("single_shot")),
            # The host's own key for the route's thinking effort. Carried raw and also surfaced as
            # `thinking` (normalized) + `thinking_options` by `_thinking_row` below.
            "reasoning_effort": str(t.get("reasoning_effort") or ""),
            # `disabled` is the stored toggle; `enabled` is the same fact in the contract's positive
            # spelling, so a control can bind to one key without inverting it in the renderer.
            "disabled": name in disabled_set,
            "enabled": name not in disabled_set,
        })

    caps = dict(DEFAULT_CAPS)
    if isinstance(backend.get("free_alias_monthly_cap"), Mapping):
        for k, v in backend["free_alias_monthly_cap"].items():
            try:
                caps[str(k)] = max(0, int(v))
            except (TypeError, ValueError):
                continue

    # The WINDOW each cap is measured over, not just its size. flint and beam are 1000 requests PER
    # DAY; omitting this made every consumer read them out of a monthly bucket.
    cap_period = dict(DEFAULT_CAPS_PERIOD)
    if isinstance(backend.get("free_alias_cap_period"), Mapping):
        for k, v in backend["free_alias_cap_period"].items():
            period = str(v or "").strip().lower()
            if period in ("day", "daily", "month", "monthly"):
                cap_period[str(k)] = "day" if period.startswith("day") else "month"

    raw_online = backend.get("role_default_aliases")
    if not isinstance(raw_online, Mapping):
        raw_online = backend.get(_legacy_key_for("role_default_aliases") or "")
    raw_offline = backend.get("offline_role_aliases")
    if not isinstance(raw_offline, Mapping):
        raw_offline = backend.get(_legacy_key_for("offline_role_aliases") or "")
    role_settings = _settings_module()
    online = dict(getattr(role_settings, "ROLE_DEFAULT_ALIASES", DEFAULT_ROLE_ALIASES))
    offline = dict(getattr(role_settings, "OFFLINE_ROLE_ALIASES", DEFAULT_OFFLINE))
    if isinstance(raw_online, Mapping):
        for role, value in raw_online.items():
            online[str(role)] = value.strip() if isinstance(value, str) else ""
            if not isinstance(raw_offline, Mapping) or role not in raw_offline:
                offline[str(role)] = ""
    if isinstance(raw_offline, Mapping):
        for role, value in raw_offline.items():
            offline[str(role)] = value.strip() if isinstance(value, str) else ""
            if not isinstance(raw_online, Mapping) or role not in raw_online:
                online[str(role)] = ""

    models = raw.get("model") if isinstance(raw.get("model"), Mapping) else {}
    # ROLE CHAINS: primary, secondary, tertiary. `role_chain` is the stored shape; when it is
    # absent (every config written before this key existed) the chain is DERIVED from the two maps
    # that config does have — the online intent, then the Basalt-offline fallback — so a legacy file
    # reports the same two hops the runtime walks instead of an empty chain.
    stored_role_chain = _read_chain_map(backend, "role_chain")
    role_chain: dict[str, list[str | None]] = {}
    for _role in ROLE_NAMES:
        _chain = stored_role_chain.get(_role) or [online.get(_role), offline.get(_role)]
        # POSITIONAL: a hole in the middle or at the front is the operator's chosen slot.
        role_chain[_role] = _padded_chain(_chain)
    # What each role would ACTUALLY use right now: a disabled hop is skipped, not offered. Reported
    # beside the stored intent so the UI can show both without having to re-implement the rule.
    role_chain_effective = {
        _role: _first_enabled([h for h in _chain if h], disabled_set)
        for _role, _chain in role_chain.items()
    }
    # AUX CHAINS: same shape, keyed by task. Only tasks with a chain appear: an aux route with no
    # chain is still configured through `auxiliary.<task>` and must not be shown as a broken one.
    stored_aux_chain = _read_chain_map(backend, "aux_chain")
    aux_chain: dict[str, list[str | None]] = {
        _task: _padded_chain(_hops) for _task, _hops in stored_aux_chain.items()
    }
    aux_chain_effective = {
        _task: _first_enabled([h for h in _hops if h], disabled_set)
        for _task, _hops in aux_chain.items()
    }
    # AUXILIARY ROUTES PRESENTED NEXT TO ROUTING. The data is identical to what the page derived
    # from the old top-level `aux_chain` pair; only its PLACEMENT changes, so the routing box owns
    # its aux tasks and no separate top-level section exists. `.chain` is the stored intent and
    # `.effective` the hop that would actually dispatch right now (a disabled hop is skipped).
    routing_auxiliary = {
        _task: {
            "task": _task,
            "chain": list(_hops),
            "effective": aux_chain_effective.get(_task),
        }
        for _task, _hops in aux_chain.items()
    }
    # PROBE the rig for what it serves, through the plugin's cached catalogue. Narrow on purpose:
    # only when the config NAMES a Basalt endpoint (see `_explicit_basalt_url`), so a fixture with
    # no endpoint does not silently acquire a dependency on whatever listens on 8081.
    basalt_url = _explicit_basalt_url(backend, aliases)
    served_models = _served_models_from_endpoint(basalt_url)
    served_source = "endpoint" if served_models else ("unavailable" if basalt_url else "unconfigured")
    # THINKING per alias. The value is the host's own route vocabulary (`reasoning_effort`), read
    # from the same alias entry the router copies onto the route; `thinking_options` is what that
    # endpoint will actually honour, and is EMPTY where it ignores the setting.
    def _thinking_row(row: Mapping[str, Any]) -> dict[str, Any]:
        opts = thinking_options(row.get("provider"), row.get("model"))
        current = normalize_thinking(row.get("reasoning_effort"))
        # `thinking_effort` is the contract's name for the value; `thinking`/`thinking_options`
        # survive for the older reader and the option set the control cycles.
        honoured = current if current in opts else ""
        return {"thinking": honoured, "thinking_effort": honoured, "thinking_options": opts}

    alias_rows = [{**row, **_thinking_row(row)} for row in alias_rows]
    return {
        "config_path": str(_config_path()),

        # Ask the FILE whether a config exists. `_load_raw_config` merges built-in defaults in when
        # the file is absent, so `bool(raw)` was always true and the view claimed to have read a
        # config it never had.
        "config_found": _config_path().exists(),
        "main_model": str((models or {}).get("default") or ""),
        "main_provider": str((models or {}).get("provider") or ""),
        "backend": str(deleg.get("backend") or "") if isinstance(deleg, Mapping) else "",
        "default_alias": str(backend.get("default_alias") or ""),
        # The judicial alias. Empty means the shipped default; report the effective name so the
        # Config dropdown has a real current value instead of a blank select.
        "judge_alias": str(backend.get("judge_alias") or _default_judge_entry()["name"]),
        "max_parallel_subagents": backend.get("max_parallel_subagents"),
        # Probe knobs. Without these in the payload the Config tab can write them but
        # has nothing to render a control from, so the one setting that decides how long every
        # dispatch may block was invisible.
        "basalt_health_url": str(backend.get("basalt_health_url") or ""),
        "basalt_probe_timeout_s": backend.get("basalt_probe_timeout_s"),
        "basalt_probe_ttl_s": backend.get("basalt_probe_ttl_s"),
        "edit_tools": list(backend.get("edit_tools") or []),
        "shell_tools": list(backend.get("shell_tools") or []),
        # The telemetry map drives the guardrails. Flattened for the UI, but the WHOLE map is
        # included so a key added here does not need a second edit to become visible.
        "telemetry": dict(backend.get("telemetry") or {}),
        "free_alias_monthly_cap": caps,
        "free_alias_cap_period": cap_period,
        "free_alias_cap_overflow": str(backend.get("free_alias_cap_overflow") or ""),
        "offline_role_aliases": offline,
        "role_default_aliases": online,
        # CHAINS, in the shape the UI edits: every role and every aux task present, all three slots
        # explicit (`null` where unused) so a slot is an empty control rather than a missing one.
        # `*_effective` is the hop that would be used RIGHT NOW — a disabled alias is skipped there,
        # not merely greyed — and is `null` when every hop is disabled.
        "role_chain": role_chain,
        "role_chain_effective": role_chain_effective,
        # Aux routes live INSIDE the routing presentation now; the storage
        # (`auxiliary.<task>.{provider, model}` + `aux_chain`) is unchanged. `aux_chain` is kept as
        # the flat view the routing grid reads, so both placements carry IDENTICAL data.
        "routing": {"auxiliary": routing_auxiliary},
        "aux_chain": aux_chain,
        "aux_chain_effective": aux_chain_effective,
        # The ordered set the billing control cycles. Exactly the classes the writer validates.
        "billing_classes": list(BILLING_CLASS_ORDER),
        "escalation_ladder": (backend.get("telemetry") or {}).get("escalation_ladder")
        or DEFAULT_LADDER,
        # The three routing categories, in ASCENT order, and the ONE threshold that governs each.
        # The UI builds its rung editor and threshold inputs from THESE keys rather than from names.
        "categories": list(ALIAS_CATEGORIES),
        # The UI's own name for the same ordered set. Both are the ONE list above, never a copy.
        "category_classes": list(ALIAS_CATEGORIES),
        "failure_thresholds": _failure_thresholds(backend),
        "max_diff_chars": backend.get("max_diff_chars"),
        "max_parallel_subagents": backend.get("max_parallel_subagents"),
        # The alias list already carries the judge: a real file entry when one exists, otherwise the
        # shipped default seeded above for display.
        "aliases": alias_rows,
        "disabled_aliases": list(disabled_aliases),
        "basalt_health_url": _basalt_url(backend, aliases) or "http://127.0.0.1:8081/v1/models",
        # What the rig ACTUALLY serves. The Config view posts this list with every write, and
        # omitting it made every local model edit blind: the browser sent `[]`, and the writer
        # refused with "Cannot verify ... Basalt's model list is unavailable". The list comes from
        # the plugin's own cached catalogue (settings._catalogue: 15s TTL, 8s negative window), not
        # from a second HTTP client. An endpoint that is NOT explicitly configured yields `[]`
        # rather than a probe of the built-in default, so a fixture or an unconfigured install
        # cannot acquire a dependency on whatever happens to listen on 8081.
        "served_models": served_models,
        "served_models_source": served_source,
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


def _orchestrate_block_bounds(raw: str) -> tuple[int, int, int]:
    """Locate the exact editable backend block in the YAML source."""
    import yaml  # type: ignore

    # Resolve the YAML path, not the first line named `orchestrate:`. The
    # plugin registry can have an identically named entry earlier in the file.
    node = yaml.compose(raw, Loader=yaml.SafeLoader)
    for part in ("delegation", "backends", "orchestrate"):
        pairs = [(k, v) for k, v in node.value if k.value == part] if isinstance(node, yaml.MappingNode) else []
        if len(pairs) != 1:
            raise ValueError("expected one delegation.backends.orchestrate block in config.yaml")
        key_node, node = pairs[0]
    lines = raw.splitlines(keepends=True)
    start = key_node.start_mark.line
    if (not isinstance(node, yaml.MappingNode) or node.flow_style
            or node.start_mark.line <= start or lines[start][:key_node.start_mark.column].strip()):
        raise ValueError("delegation.backends.orchestrate must be a block mapping")
    indent = key_node.start_mark.column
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
    return start, end, child_indent


def _splice_orchestrate_block(raw: str, block: dict[str, Any]) -> str:
    start, end, child_indent = _orchestrate_block_bounds(raw)
    lines = raw.splitlines(keepends=True)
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


def _typed_yaml_key(key: Any) -> tuple[type, Any]:
    # SafeLoader keys are hashable scalars. Normalize NaN, which is unequal to itself.
    return type(key), None if isinstance(key, float) and key != key else key


def _same_yaml_values(left: Any, right: Any) -> bool:
    """Compare parsed config, including shared YAML nodes and exact scalar types."""
    pending = [(left, right)]
    seen = set()
    while pending:
        a, b = pending.pop()
        if type(a) is not type(b):
            return False
        if isinstance(a, (dict, list, tuple)):
            pair = (id(a), id(b))
            if pair in seen:
                continue
            seen.add(pair)
            if len(a) != len(b):
                return False
            if isinstance(a, dict):
                aa = {_typed_yaml_key(k): v for k, v in a.items()}
                bb = {_typed_yaml_key(k): v for k, v in b.items()}
                if aa.keys() != bb.keys():
                    return False
                pending.extend((value, bb[key]) for key, value in aa.items())
            else:
                pending.extend(zip(a, b))
        elif isinstance(a, set):
            if {_typed_yaml_key(k) for k in a} != {_typed_yaml_key(k) for k in b}:
                return False
        elif _typed_yaml_key(a) != _typed_yaml_key(b):
            return False
    return True


def yaml_safe_dump(data: Any) -> str:
    import yaml  # type: ignore

    return yaml.safe_dump(data, sort_keys=True, default_flow_style=False,
                          allow_unicode=True, width=1000)


def _payload_dispatch_ids(payload: Mapping[str, Any]) -> list[str]:
    """The exact dispatch ids an acknowledgement names, normalized and de-duplicated.

    A COUNT is deliberately not accepted as an identifier: it cannot say WHICH dispatch the
    operator approved, so it could close a loss they never saw. Ids are treated as opaque strings
    (the child's own session id) and compared verbatim.
    """
    raw = payload.get("dispatch_ids")
    if raw is None:
        raw = payload.get("dispatch_id")
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple)):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        text = str(item or "").strip()
        if not text or text.lower() in ("none", "null", "nan") or text in seen:
            continue
        seen.add(text)
        out.append(text)
    return out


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
        # The SAME join the check uses: a child that started its first turn and never reported
        # back, by exact dispatch id.
        #
        # The acknowledgement is BOUND TO THE DISPATCHES THE OPERATOR SAW. The action names the
        # exact ids; this write revalidates EACH one against the pairing recomputed RIGHT NOW, so
        # a stale action (its dispatch has since completed while a different one became overdue)
        # closes nothing new and reports what changed. Persisting a count could not express that:
        # a count of one would retire whichever loss happened to be open at write time.
        pairing = _pairing_module().pair_dispatches(rows)
        open_ids = [str(x) for x in (pairing.get("open_lost_ids") or []) if str(x).strip()]
        requested = _payload_dispatch_ids(payload)
        if not open_ids:
            return {"ok": True, "did": "nothing to reconcile", "count": 0,
                    "dispatch_ids": [], "refused": [], "still_overdue": []}
        if not requested:
            return {
                "ok": False,
                "error": ("reconcile_silent_dispatch needs the exact `dispatch_ids` the health "
                          "check reported. A count cannot identify which dispatch is being "
                          "acknowledged, so it could retire a loss the operator never saw."),
                "open_dispatch_ids": open_ids,
                "count": 0,
            }
        module = _pairing_module()
        stop_ids = {module.dispatch_id(ev) for ev in rows
                    if ev.get("event") == module.STOP_EVENT}
        start_ids = {module.dispatch_id(ev) for ev in rows
                     if ev.get("event") == module.START_EVENT}
        overdue = set(open_ids)
        ack = sorted(ident for ident in requested if ident in overdue)
        refused: list[dict[str, str]] = []
        for ident in requested:
            if ident in overdue:
                continue
            if ident in stop_ids:
                reason = "reported back since the gap was displayed"
            elif ident in start_ids:
                reason = "is not overdue (still in flight or already acknowledged)"
            else:
                reason = "was never a dispatched child in this ledger"
            refused.append({"dispatch_id": ident, "reason": reason})
        if not ack:
            return {
                "ok": False,
                "error": ("none of the acknowledged dispatch ids is still overdue; the ledger "
                          "changed since the gap was displayed, so nothing was acknowledged"),
                "count": 0,
                "dispatch_ids": [],
                "refused": refused,
                "still_overdue": sorted(overdue),
            }
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        try:
            with ledger_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({
                    "ts": stamp,
                    "event": "dispatch_reconciled",
                    # The exact ids, so this record identifies the dispatches it approved. No
                    # `silent_count`: a count is what let an old acknowledgement close a new loss.
                    "dispatch_ids": ack,
                    "count": len(ack),
                    "reason": ("dispatches whose child started a turn and never reported back "
                               "(paired by exact dispatch id) were acknowledged as lost; the gap "
                               "is closed for these ids only"),
                }) + "\n")
        except OSError as exc:
            return {"ok": False, "error": f"cannot append to ledger: {exc}"}
        return {
            "ok": True,
            "did": "acknowledged the dispatches that never reported back",
            "count": len(ack),
            "dispatch_ids": ack,
            "refused": refused,
            "still_overdue": sorted(overdue - set(ack)),
        }

    return {"ok": False, "error": f"remedy {kind!r} is declared but not implemented"}


#: Remediations the UI may offer. Each maps to a branch in `apply_remedy`.
REMEDIES: dict[str, str] = {
    "archive_statusless_stops": "Record a reconciliation for stops that never received a status.",
    "reconcile_silent_dispatch": "Acknowledge routed dispatches that never reported a completion.",
}


def _strict_bool(raw: Any) -> tuple[bool | None, str]:
    """Coerce a payload value to a strict boolean.

    Only real booleans and the obvious 0/1 and true/false words are coercible; anything else
    returns (None, reason) so the caller can reject it. A string 'false' MUST coerce to False:
    treating it as truthy is how a text-only alias ends up receiving images and failing every
    dispatch.
    """
    if isinstance(raw, bool):
        return raw, ""
    if isinstance(raw, int) and raw in (0, 1):
        return bool(raw), ""
    if isinstance(raw, str):
        text = raw.strip().lower()
        if text in ("true", "yes", "on", "1"):
            return True, ""
        if text in ("false", "no", "off", "0"):
            return False, ""
    return None, f"{raw!r} is not a boolean"


def _legacy_key_for(new_key: str) -> str:
    """The pre-rename config key that *new_key* replaced, or "" — read from settings' own table.

    Imported through `_settings_module`, which resolves the module by file path when this file is
    loaded standalone (the host's load mode) and no package context exists. A migration that
    guesses its own key names is a migration that silently does nothing.
    """
    module = _settings_module()
    if module is None:
        return ""
    try:
        for old, new in dict(getattr(module, "LEGACY_KEY_RENAMES", {}) or {}).items():
            if new == new_key:
                return str(old)
    except Exception:
        pass
    return ""


def _migrate_retired(block: dict[str, Any]) -> None:
    """Drop settings that no longer exist, folding anything still meaningful before the drop.

    Every write through `apply_setting` runs this, so a config carrying a removed surface is
    MIGRATED rather than left with a key no reader honours:

    * `escalation.*_fail_threshold` -> `failure_thresholds.<category>` (the one knob per category),
      then the old block is removed. This is the ONE place the retired pair is read.
    * `local_context_window` — context comes from the endpoint / model entry; never overridden.
    * `local_offline_alias` — the secondary/tertiary hops already carry the fallback.
    * `sol_budget` — a judge budget cap is never imposed.
    * per-entry `paid` (derived from the billing class) and `ctx_len` (per-route context).
    """
    esc = block.get("escalation")
    if isinstance(esc, Mapping):
        thresholds = dict(block.get("failure_thresholds") or {})
        for old, category in _LEGACY_ESCALATION_KEYS.items():
            n = coerce_threshold(esc.get(old))
            if n:
                thresholds.setdefault(category, n)
        if thresholds:
            block["failure_thresholds"] = thresholds
        block.pop("escalation", None)
    for dead in ("local_context_window", "local_offline_alias", "sol_budget"):
        block.pop(dead, None)
    for list_key in ("aliases", "tiers"):
        rows = block.get(list_key)
        if isinstance(rows, list):
            for row in rows:
                if isinstance(row, dict):
                    row.pop("paid", None)
                    row.pop("ctx_len", None)


def apply_setting(key: str, value: Any,
                  payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Validate and persist ONE orchestrate setting. The only write path in this plugin.

    Validation is deliberately strict and reads the CURRENT config, so a write cannot invent keys
    or aliases that do not exist. Returns a structured result rather than raising, because the caller
    is an HTTP endpoint that must answer with a reason.

    `payload` carries request-scoped context that is NOT in config.yaml — currently the live
    `served_models` list, so a model swap can be checked against what the provider actually offers.
    """
    if key not in _EDITABLE_KEYS:
        return {"ok": False, "error": f"{key!r} is not editable",
                "editable": sorted(_EDITABLE_KEYS)}
    payload = dict(payload or {})
    # Filled in only by the `alias_model` branch: how the model id was verified, so the response can
    # distinguish a live-verified save from an accepted-unverified one instead of leaving the caller
    # to infer it from the absence of an error.
    alias_model_meta: dict[str, Any] = {}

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
        # One-way migration of every removed setting, BEFORE anything reads the block, so a write
        # can never re-persist a dead key or validate against a stale second knob.
        _migrate_retired(block)
        if key in ("role_chain", "alias_assignment"):
            for field in ("role_default_aliases", "offline_role_aliases"):
                legacy = block.get(field, {})
                if not isinstance(legacy, Mapping):
                    return {"ok": False,
                            "error": (f"stored {field} must be a mapping. Correct it in config.yaml "
                                      "before retrying. Nothing was written.")}
                for role, slot in legacy.items():
                    if not isinstance(role, str) or (slot is not None and not isinstance(slot, str)):
                        return {"ok": False,
                                "error": (f"stored {field} entry for role {role!r} requires a string "
                                          "role key and a string or null alias. Nothing was written.")}
        # Chain writers rebuild whole maps. Validate before decoding so an edit
        # cannot discard an unknown slot in an unrelated stored entry.
        rebuilds = {
            "role_chain": ("role_chain",), "alias_assignment": ("role_chain",),
            "aux_chain": ("aux_chain",), "aux_route": ("aux_chain",),
            "alias_rename": ("role_chain", "aux_chain"),
        }
        for field in rebuilds.get(key, ()):
            if field not in block:
                continue
            stored = block[field]
            if not isinstance(stored, Mapping):
                return {"ok": False,
                        "error": (f"stored {field} must be a mapping, got {type(stored).__name__}. "
                                  "Correct it in config.yaml before retrying. Nothing was written.")}
            for entry, spec in stored.items():
                if not isinstance(entry, str):
                    return {"ok": False,
                            "error": (f"stored {field} entry key {entry!r} must be a string "
                                      f"(got {type(entry).__name__}). Correct it in config.yaml "
                                      "before retrying. Nothing was written.")}
                refusal = _chain_refusal(spec, f"stored {field}.{entry}")
                if refusal:
                    refusal["error"] += " Correct the stored chain in config.yaml before retrying."
                    return refusal
        # THE alias table (the SAME helper `read_settings` uses). A write that TARGETS a seeded
        # default first materialises it into the file, so every branch below edits a real entry and
        # the next payload reads config alone. Validation and payload therefore cannot disagree
        # about which aliases exist — the bug that made the page offer `sol` and the writer refuse it.
        block_alias_key, table_entries = _alias_table(block)
        _file_entries = [dict(t) for t in (block.get(block_alias_key) or [])
                         if isinstance(t, Mapping)]
        _file_names = {str(t.get("name")) for t in _file_entries if t.get("name")}
        _seed_names = {str(t.get("name")) for t in table_entries if t.get("name")} - _file_names
        _targets = _write_alias_targets(key, value)
        _seed_entry = _default_judge_entry()
        _seed_name = str(_seed_entry.get("name") or "")
        if _targets & _seed_names:
            block[block_alias_key] = _file_entries + [
                dict(t) for t in table_entries if str(t.get("name")) in _seed_names
            ]
        file_aliases = table_entries
        alias_names = {str(t.get("name")) for t in file_aliases if t.get("name")}
        block_alias_providers = {
            str(t.get("name")): str(t.get("provider") or "")
            for t in file_aliases if t.get("name")
        }

        before = block.get(key)
        # Per-operation transition values, for keys that do not name a config key of their own
        # (`alias_vision`, `route_disable`). Without this the response's generic before/after are
        # both None and the UI can only say that something was saved, not what changed.
        _alias_ops: dict[str, dict[str, Any]] = {}

        if key in ("free_alias_monthly_cap",):
            if not isinstance(value, Mapping):
                return {"ok": False, "error": "free_alias_monthly_cap must be an object {alias: cap}"}
            # Migrate the legacy key IN, then merge. Without this, a one-alias edit created a fresh
            # `free_alias_monthly_cap` containing only that alias, and because the runtime prefers the
            # new key WHOLESALE, every untouched `free_tier_monthly_cap` override was silently
            # discarded (an operator's Beam cap of 25 quietly became the default). Partial edits must
            # preserve the sibling values they did not mention.
            legacy = block.get("free_tier_monthly_cap")
            merged = dict(block.get("free_alias_monthly_cap") or {})
            if isinstance(legacy, Mapping):
                for la, lc in legacy.items():
                    merged.setdefault(str(la), lc)
            for alias, cap in value.items():
                if str(alias) not in alias_names:
                    return {"ok": False, "error": f"unknown alias {alias!r}",
                            "configured": sorted(alias_names)}
                try:
                    n = int(cap)
                except (TypeError, ValueError):
                    return {"ok": False, "error": f"cap for {alias!r} is not an integer"}
                if n < 0:
                    return {"ok": False, "error": f"cap for {alias!r} must be >= 0 (0 = unlimited)"}
                merged[str(alias)] = n
            block[key] = merged

        elif key in ("offline_role_aliases", "role_default_aliases"):
            if not isinstance(value, Mapping):
                return {"ok": False, "error": f"{key} must be an object {{role: alias}}"}
            valid_roles = {"scout", "worker", "coder", "thinker", "specialist", "reviewer"}
            merged = dict(block.get(key) or {})
            # Use the plugin's OWN rename table. Guessing key names here is how a migration silently
            # does nothing: a hand-written pair that does not match a real legacy key passes review and
            # migrates nothing.
            _legacy_key = _legacy_key_for(key)
            if _legacy_key:
                _legacy_map = block.get(_legacy_key)
                if isinstance(_legacy_map, Mapping):
                    for _lr, _la in _legacy_map.items():
                        merged.setdefault(str(_lr), _la)
            for role, alias in value.items():
                if str(role) not in valid_roles:
                    return {"ok": False, "error": f"unknown role {role!r}",
                            "valid_roles": sorted(valid_roles)}
                text = str(alias or "").strip()
                if text == "":
                    # "no fallback configured" must be expressible; storing "" would look like a
                    # alias named empty and would fail the dangling-alias health check.
                    merged.pop(str(role), None)
                    continue
                if text not in alias_names:
                    return {"ok": False, "error": f"unknown alias {text!r} for role {role!r}",
                            "configured": sorted(alias_names)}
                merged[str(role)] = text
            block[key] = merged

        elif key == "free_alias_cap_overflow":
            text = str(value or "").strip()
            if text and text not in alias_names:
                return {"ok": False, "error": f"unknown overflow alias {text!r}",
                        "configured": sorted(alias_names), "note": "empty string means refuse"}
            block[key] = text

        elif key == "max_diff_chars":
            # How much of a diff the release gate may REVIEW. When a change is larger, the gate sees a
            # truncated diff and (correctly) refuses to release; the remedy it names is to raise this or
            # split the change. It belongs here so the operator can unblock a large audit without
            # hand-editing config.yaml.
            try:
                n = int(value)
            except (TypeError, ValueError):
                return {"ok": False, "error": "max_diff_chars must be an integer"}
            from ..settings import MIN_MAX_DIFF_CHARS

            if n < MIN_MAX_DIFF_CHARS:
                return {"ok": False,
                        "error": (f"max_diff_chars must be at least {MIN_MAX_DIFF_CHARS:,}; a lower "
                                  f"cap guarantees the gate reviews a truncated change")}
            block[key] = n

        elif key == "max_parallel_subagents":
            try:
                n = int(value)
            except (TypeError, ValueError):
                return {"ok": False, "error": "max_parallel_subagents must be an integer"}
            if not 1 <= n <= 64:
                return {"ok": False, "error": "max_parallel_subagents must be 1-64"}
            block[key] = n

        elif key == "default_alias":
            text = str(value or "").strip()
            if text not in alias_names:
                return {"ok": False, "error": f"unknown alias {text!r}",
                        "configured": sorted(alias_names)}
            block[key] = text

        elif key == "judge_alias":
            # ONE control for the judge. Validate against the EFFECTIVE alias table — the SAME rule
            # `judge_route()` resolves through (`settings.judge_seed_applies`) — never a blind
            # `| {"sol"}`: accepting a name the runtime would not resolve turned a typo into a gate
            # that fails at review time, and re-accepting a DELETED judge made removal impossible.
            # Resolved via `_settings_module` so this validation also works when the dashboard was
            # loaded standalone by the host (where a bare `orchestrate.*` import raises).
            _settings_mod = _settings_module()
            if _settings_mod is None:
                return {"ok": False,
                        "error": ("cannot validate judge_alias: the plugin's settings module is "
                                  "unavailable in this process")}
            canonical_alias = _settings_mod.canonical_alias

            text = str(value or "").strip()
            available = {str(n) for n in alias_names}
            # NAMING THE SHIPPED JUDGE IS AN EXPLICIT CREATE, never a phantom membership. If a config
            # no longer carries `sol` (it was replaced and deleted), appointing it back writes the
            # entry into the file in this same call; the runtime then resolves a REAL row. Without a
            # table to write into, the plugin defaults (which the seed rule covers) are what the
            # runtime resolves, so the name is accepted without inventing a table.
            if text and _seed_name and canonical_alias(text) == canonical_alias(_seed_name):
                if _file_entries and _seed_name not in _file_names:
                    block[block_alias_key] = _file_entries + [dict(_seed_entry)]
                    available.add(_seed_name)
                elif not _file_entries:
                    available.add(_seed_name)
            if not text or canonical_alias(text) not in {canonical_alias(a) for a in available}:
                return {"ok": False,
                        "error": (f"unknown judge alias {text!r}; choose one of the effective "
                                  "aliases: " + ", ".join(sorted(available))),
                        "configured": sorted(available)}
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

        elif key in ("edit_tools", "shell_tools"):
            if not isinstance(value, (list, tuple)):
                return {"ok": False, "error": f"{key} must be a list of tool names"}
            names = [str(t).strip() for t in value if str(t).strip()]
            block[key] = names

        elif key.startswith("telemetry."):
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
            # The persisted key is `model`. Writing "ml" here reported a successful save while the
            # auxiliary model silently kept its old value, paired with the NEWLY saved provider — a
            # corrupt pair the operator cannot see and the UI reports as saved.
            task_block["model"] = model
            aux_all[task] = task_block
            file_cfg["auxiliary"] = aux_all
            block["__aux_handled__"] = True
            # A chain that names this task describes WHERE it routes, so a direct
            # provider/model write has to move the chain's head with it or the two disagree.
            # No alias matches the pair -> the chain can no longer describe this route, so the
            # task's chain is dropped (and the response says so).
            if isinstance(block.get("aux_chain"), Mapping):
                chains = _chain_map_for_write(block, "aux_chain")
                if chains.get(task):
                    match = next((str(t.get("name")) for t in file_aliases
                                  if str(t.get("provider") or "") == provider
                                  and str(t.get("model") or "") == model), "")
                    if match:
                        chains[task] = _stored_chain([match, *chains[task][1:]])
                    else:
                        chains.pop(task, None)
                        _alias_ops.setdefault("aux_route", {})["chain_cleared"] = task
                    block["aux_chain"] = {t: list(h) for t, h in sorted(chains.items())}
                    block["__block_dirty__"] = True

        elif key == "alias_model":
            # Swap the model inside an existing alias, and optionally its provider. The Config UI
            # sends {alias: name, provider: provider, model: model}; the legacy {aliasName: modelId}
            # is still accepted so an old client keeps working.
            if not isinstance(value, Mapping):
                return {"ok": False,
                        "error": "alias_model must be an object {alias: model} or {alias: provider?, model}"}
            # Read the list the file ACTUALLY has (`tiers` before the rename), and write it back under
            # the same key so an edit to a legacy config does not silently create a second block.
            block_alias_key = "aliases" if isinstance(block.get("aliases"), list) and block.get("aliases") \
                else ("tiers" if isinstance(block.get("tiers"), list) and block.get("tiers") else "aliases")
            aliases = list(block.get(block_alias_key) or [])
            # THE SERVER PROBES; THE BROWSER DOES NOT DECIDE. The posted list is request context
            # and can be empty (it always was, before `read_settings()` exposed `served_models`),
            # stale, or simply wrong. So the live catalogue is preferred and the payload is only a
            # fallback when the probe cannot answer.
            #
            # DELIBERATE DECISION — an unverifiable id is ACCEPTED with a warning rather than
            # refused. Refusing made the Config UI unusable exactly when an operator was correcting
            # a stale id (the reported bug: "it says it cant do it and throws an error"), and an id
            # we cannot check is no worse than the stale id already in the file. It is never
            # silent: the response carries `warning` and `served_from: "none"`.
            posted = [str(m) for m in (payload.get("served_models") or []) if str(m).strip()]
            probed = _served_models_from_endpoint(
                _explicit_basalt_url(block, aliases))
            served = probed or posted
            served_from = "endpoint" if probed else ("posted" if posted else "none")
            by_name = {str(t.get("name")): i for i, t in enumerate(aliases)}

            # One entry per alias name: {"model": text, "provider": text-or-None}. `provider` is only
            # set for the new payload, so an omitted provider keeps the alias's current one.
            edits: dict[str, dict[str, Any]] = {}
            if "alias" in value or "model" in value or "provider" in value:
                # New shape: a single {alias: name, provider?: str, model: model} entry.
                if not ("alias" in value and "model" in value):
                    return {"ok": False,
                            "error": "alias_model must be an object {alias: name, model: model} "
                                      "(provider is optional)"}
                name = str(value.get("alias") or "").strip()
                if not name:
                    return {"ok": False, "error": "alias_model needs an alias name"}
                if name not in by_name:
                    return {"ok": False, "error": f"unknown alias {name!r}",
                            "configured": sorted(by_name)}
                model = str(value.get("model") or "").strip()
                if not model:
                    return {"ok": False, "error": f"model for {name!r} cannot be empty"}
                provider_value = value.get("provider")
                if provider_value is None or str(provider_value).strip() == "":
                    # provider omitted: keep the alias's current provider.
                    edits[name] = {"model": model, "provider": None}
                else:
                    provider = str(provider_value).strip()
                    if not provider:
                        return {"ok": False,
                                "error": "provider cannot be empty (use 'auto' to inherit)"}
                    edits[name] = {"model": model, "provider": provider}
            else:
                # Legacy shape: {aliasName: modelId}.
                for alias, model in value.items():
                    name = str(alias)
                    if name not in by_name:
                        return {"ok": False, "error": f"unknown alias {name!r}",
                                "configured": sorted(by_name)}
                    text = str(model or "").strip()
                    if not text:
                        return {"ok": False, "error": f"model for {name!r} cannot be empty"}
                    edits.setdefault(name, {})["model"] = text
            # Validate every edit BEFORE writing any: the file is spliced and written only after
            # the whole payload is accepted, so a refused second alias leaves the file untouched.
            warnings_out: list[str] = []
            for name, edit in edits.items():
                if name not in by_name:
                    return {"ok": False, "error": f"unknown alias {name!r}",
                            "configured": sorted(by_name)}
                idx = by_name[name]
                model = str(edit.get("model") or "").strip()
                if not model:
                    return {"ok": False, "error": f"model for {name!r} cannot be empty"}
                provider = str(edit.get("provider") or (aliases[idx].get("provider") or "")).strip()
                # Only a Basalt alias can be checked against Basalt's catalogue. A cloud provider's
                # namespace is different entirely, so `deepseek/deepseek-v4-pro` is not "unserved"
                # just because this rig does not list it.
                is_local = "basalt" in provider.lower()
                if not is_local:
                    continue
                if served:
                    if model in served:
                        edit["served_from"] = "endpoint" if served_from == "endpoint" else "posted"
                        continue
                    return _model_refusal(model, served, name, served_from)
                # No list from either source: accept, and SAY it is unverified.
                #
                # This is NOT a weakening of the stale-id guard. That guard lives entirely in the
                # branch above: whenever the catalogue is reachable, an id it does not serve is
                # refused — which is exactly what caught the stale `np8` id. This branch only runs
                # when there is NO catalogue to check against, so refusing here buys no knowledge
                # and costs the operator their only way to correct a known-bad id during a rig
                # restart (the reported "it says it can't do it and throws an error" dead end).
                edit["served_from"] = "none"
                warnings_out.append("could not verify model id against Basalt (its model list is "
                                    "unavailable right now); saved unverified")
            # Apply: each alias entry gets its model and provider in ONE dict update, so the pair can
            # never be half-applied (the atomicity pattern `aux_route` exists for).
            for name, edit in edits.items():
                idx = by_name[name]
                entry = dict(aliases[idx])
                entry["model"] = str(edit.get("model") or "").strip()
                if edit.get("provider") is not None:
                    entry["provider"] = str(edit["provider"]).strip()
                aliases[idx] = entry
            block[block_alias_key] = aliases
            # RETARGETING an alias that an aux chain selects must move the host's persisted pair with
            # it, in the same write: `auxiliary.<task>.{provider,model}` is what the host calls, so a
            # model swap that only edited the entry would leave aux work on the old model.
            _aux_sync = _sync_aux_pairs(block, file_cfg, aliases)
            if _aux_sync["blocked"] or _aux_sync["missing"]:
                return {"ok": False,
                        "error": ("cannot rewire auxiliary route(s) after this model change: "
                                  + ", ".join(f"{m['task']!r} -> {m['alias']!r} has no "
                                              "provider/model" for m in _aux_sync["missing"])
                                  + ("; chain(s) with no enabled hop: "
                                     + ", ".join(str(b["task"]) for b in _aux_sync["blocked"])
                                     if _aux_sync["blocked"] else ""))}
            if _aux_sync["updated"]:
                block["__aux_handled__"] = True
                block["__block_dirty__"] = True
                alias_model_meta["aux_pairs"] = _aux_sync["updated"]
            # Provenance for the response. `served_from` says HOW the id was checked: "endpoint"
            # (live catalogue), "posted" (browser list, probe unavailable) or "none" (nothing to
            # check against — accepted with a warning by design, or a non-local alias which is out
            # of scope for this rig's catalogue).
            checked_local = any(edit.get("served_from") for edit in edits.values())
            alias_model_meta["served_from"] = served_from if checked_local else "none"

            alias_model_meta["models"] = {
                n: str(e.get("model") or "") for n, e in edits.items()
            }
            if warnings_out:
                alias_model_meta["warning"] = "; ".join(warnings_out)

        elif key == "alias_vision":
            # Toggle an alias's vision claim. Two payload shapes are accepted:
            #   {alias: bool} — the Config UI's current shape (one alias, the new state)
            #   {alias: name, vision: bool} — explicit
            # The value is coerced STRICTLY: a string 'false' must not become True, or a
            # text-only alias ends up receiving images and failing every dispatch.
            if not isinstance(value, Mapping):
                return {"ok": False,
                        "error": "alias_vision must be an object {alias: bool} or {alias: name, vision: bool}"}
            if "alias" in value or "vision" in value or "supports_vision" in value or "value" in value:
                name = str(value.get("alias") or "").strip()
                if not name:
                    return {"ok": False, "error": "alias_vision needs an alias name"}
                if "vision" in value:
                    # NOT `raw`: that name holds the config.yaml TEXT in this function's scope, and
                    # rebinding it here made the splice below call `.splitlines()` on a bool —
                    # every vision toggle failed with a misleading AttributeError while reporting
                    # "not editable" to the user.
                    raw_vision: Any = value["vision"]
                elif "supports_vision" in value:
                    raw_vision = value["supports_vision"]
                elif "value" in value:
                    raw_vision = value["value"]
                else:
                    return {"ok": False, "error": "alias_vision needs a vision value"}
            else:
                if len(value) != 1:
                    return {"ok": False, "error": "alias_vision must name exactly one alias"}
                name, raw_vision = next(iter(value.items()))
                name = str(name).strip()
            vision, bad = _strict_bool(raw_vision)
            if vision is None:
                return {"ok": False,
                        "error": f"vision for alias {name!r} is not a boolean: {bad}"}
            block_alias_key = "aliases" if isinstance(block.get("aliases"), list) and block.get("aliases") \
                else ("tiers" if isinstance(block.get("tiers"), list) and block.get("tiers") else "aliases")
            aliases = list(block.get(block_alias_key) or [])
            by_name = {str(t.get("name")): i for i, t in enumerate(aliases)}
            if name not in by_name:
                return {"ok": False, "error": f"unknown alias {name!r}",
                        "configured": sorted(by_name)}
            idx = by_name[name]
            # Capture the PREVIOUS state before overwriting it: the response below reports the
            # transition, and reading it afterwards would only ever say `new -> new`.
            _prev_vision = bool(aliases[idx].get("trust_supports_vision",
                                                aliases[idx].get("supports_vision", False)))
            # Update BOTH supports_vision and trust_supports_vision together, in ONE dict
            # update: the codebase learned that writing only one of the pair left the
            # two drifting (a claim that says vision while trust says text-only, or the
            # reverse).
            aliases[idx] = {**aliases[idx], "supports_vision": vision, "trust_supports_vision": vision}
            block[block_alias_key] = aliases
            # Report the change as the ALIAS state, not as the raw config block. The generic
            # `before`/`after` below carry `block.get(key)` — for `alias_vision` that key is not a
            # config key at all, so the response omitted the fields entirely and the UI printed a
            # bare "Saved qwen4 vision" with no indication of what changed.
            if _prev_vision == vision:
                transition = {"before": _prev_vision, "after": vision,
                              "unchanged": True}
            else:
                transition = {"before": _prev_vision, "after": vision}
            _alias_ops.setdefault("alias_vision", {}).update(
                {"alias": name, **transition})

        elif key == "alias_rename":
            # Renaming a alias is a MULTI-KEY change, not a text edit. The old name is referenced by
            # default_alias, both role maps, the free-alias caps, the overflow target and the
            # escalation ladder. Renaming only the alias leaves every one of those pointing at a name
            # that no longer exists — silent misrouting rather than an error, which is worse.
            if not isinstance(value, Mapping):
                return {"ok": False, "error": "alias_rename must be an object {old: new}"}
            block_alias_key = "aliases" if isinstance(block.get("aliases"), list) and block.get("aliases")                 else ("tiers" if isinstance(block.get("tiers"), list) and block.get("tiers") else "aliases")
            aliases = list(block.get(block_alias_key) or [])
            names = {str(t.get("name")) for t in aliases}
            renamed: dict[str, str] = {}
            for old, new in value.items():
                o, n = str(old).strip(), str(new or "").strip()
                if o not in names:
                    return {"ok": False, "error": f"unknown alias {o!r}", "configured": sorted(names)}
                if not n:
                    return {"ok": False, "error": f"new name for {o!r} cannot be empty"}
                if n in names and n != o:
                    return {"ok": False, "error": f"alias {n!r} already exists"}
                renamed[o] = n
            if not renamed:
                return {"ok": False, "error": "nothing to rename"}

            for i, t in enumerate(aliases):
                cur = str(t.get("name"))
                if cur in renamed:
                    aliases[i] = {**t, "name": renamed[cur]}
            block[block_alias_key] = aliases

            # Cascade through every reference.
            if str(block.get("default_alias")) in renamed:
                block["default_alias"] = renamed[str(block["default_alias"])]
            # The judge points at an alias by name too. Renaming that alias without moving
            # `judge_alias` leaves the gate resolving a name that no longer exists. An UNSET
            # judge_alias resolves to the shipped default, so renaming that entry must pin the new
            # name explicitly rather than leaving the default pointing at the old one.
            _judge_ref = str(block.get("judge_alias") or _default_judge_entry()["name"])
            if _judge_ref in renamed:
                block["judge_alias"] = renamed[_judge_ref]
            if str(block.get("free_alias_cap_overflow")) in renamed:
                block["free_alias_cap_overflow"] = renamed[str(block["free_alias_cap_overflow"])]
            for map_key in ("role_default_aliases", "offline_role_aliases"):
                current = dict(block.get(map_key) or {})
                block[map_key] = {r: renamed.get(str(v), str(v)) for r, v in current.items()}
            # The CHAINS name aliases too. Not cascading them left a chain pointing at a name that
            # no longer exists — the alias is unknown, so the hop is dead and the fallback silently
            # shrinks. Both chains are renamed, and the aux pairs they resolve onto are rewritten
            # below (the host reads those, not the chain).
            if isinstance(block.get("role_chain"), Mapping):
                _rc = _chain_map_for_write(block, "role_chain")
                block["role_chain"] = {
                    r: [renamed.get(a, a) for a in hops] for r, hops in sorted(_rc.items())
                }
            if isinstance(block.get("aux_chain"), Mapping):
                _ac = _chain_map_for_write(block, "aux_chain")
                block["aux_chain"] = {
                    t: [renamed.get(a, a) for a in hops] for t, hops in sorted(_ac.items())
                }
            caps = dict(block.get("free_alias_monthly_cap") or {})
            if caps:
                block["free_alias_monthly_cap"] = {
                    renamed.get(str(k), str(k)): v for k, v in caps.items()
                }
            # `disabled_aliases` names aliases too. It was NOT cascaded, so renaming a DISABLED route
            # left the old name disabled — which no longer exists, so the toggle did nothing — while
            # the new name was absent from the list and therefore ENABLED. A route the operator had
            # deliberately switched off silently came back into rotation under its new name.
            if isinstance(block.get("disabled_aliases"), list):
                block["disabled_aliases"] = sorted({
                    renamed.get(str(x), str(x)) for x in block["disabled_aliases"]
                })
            # The CAP PERIOD is part of the alias' quota identity, exactly like the cap amount. It was
            # not cascaded, so renaming a DAY-capped alias left its period behind: routing then fell
            # back to the default (month) for the new name, read the monthly counter (which the rename
            # had correctly moved as 0) and saw a FRESH allowance for a model that had spent its day.
            # Moving the counters without the window re-opened the same cap by a different door.
            period_cfg = dict(block.get("free_alias_cap_period") or {})
            if period_cfg:
                block["free_alias_cap_period"] = {
                    renamed.get(str(k), str(k)): v for k, v in period_cfg.items()
                }
            for _legacy_period_key in ("free_tier_cap_period",):
                _legacy_periods = dict(block.get(_legacy_period_key) or {})
                if _legacy_periods:
                    block[_legacy_period_key] = {
                        renamed.get(str(k), str(k)): v for k, v in _legacy_periods.items()
                    }
            # The ladder is `delegation.backends.orchestrate.telemetry.escalation_ladder` — INSIDE
            # the block this function rewrites, not a top-level key. Writing it to file_cfg would
            # have been silently discarded by the splice, leaving a ladder naming a retired alias
            # (which the health check then reports as a dangling escalation target).
            tel = dict(block.get("telemetry") or {})
            if isinstance(tel.get("escalation_ladder"), list):
                tel["escalation_ladder"] = [
                    renamed.get(str(t), str(t)) for t in tel["escalation_ladder"]
                ]
                block["telemetry"] = tel

            # Re-resolve each aux pair from its (renamed) chain. The host routes from the PAIR, so a
            # rename that only fixed the chain would leave the aux route on the OLD alias' model —
            # a rename that quietly kept sending approvals to a model nobody chose. One shared
            # resolver (`_sync_aux_pairs`), so a rename and a disable cannot disagree.
            _aux_sync = _sync_aux_pairs(block, file_cfg, aliases)
            # A rename that cannot rewire an affected chain is REFUSED, exactly like a disable and a
            # model edit. Ignoring `blocked`/`missing` (as this did) let the rename succeed while
            # the persisted host pair described a route the page no longer selects — or one with no
            # provider/model at all. Nothing is committed: `file_cfg`/`block` are in-memory copies
            # until the splice below, and the usage migration has not run yet, so the file and the
            # counters are left exactly as they were.
            if _aux_sync["blocked"] or _aux_sync["missing"]:
                return {
                    "ok": False,
                    "error": (
                        "refusing to rename: auxiliary task(s) "
                        + ", ".join(f"{b['task']!r} ({' -> '.join(b['chain'])}) has no enabled hop"
                                    for b in _aux_sync["blocked"])
                        + ("; " if _aux_sync["blocked"] and _aux_sync["missing"] else "")
                        + ", ".join(f"{m['task']!r} -> {m['alias']!r} has no provider/model"
                                    for m in _aux_sync["missing"])
                        + " could not be rewired to the renamed alias(es). Re-point the chain or "
                          "fill in the alias' provider/model first; the config was not changed."
                    ),
                    "blocked_aux_tasks": _aux_sync["blocked"],
                    "missing_aux_tasks": _aux_sync["missing"],
                }
            if _aux_sync["updated"]:
                block["__aux_handled__"] = True
                block["__block_dirty__"] = True

            # Carry the QUOTA USAGE across with the name, or a rename launders an exhausted cap.
            #
            # Every reference above is config-shaped; none of them is the record of what has already
            # been spent. The provider meters by MODEL, so renaming an alias that had used its whole
            # day did not refresh anything upstream — it just orphaned the local counter and started
            # the new name at 0, letting the same model be dispatched again past a cap it had met.
            #
            # ORDER MATTERS, and it was wrong: this ran AFTER the config write and treated any
            # failure as a note on a successful save. So a rename whose usage migration failed
            # reported success while the config already pointed at a name with no accrued usage —
            # the cap silently reopened, which is the exact outcome the migration exists to prevent.
            # Moving usage first is the only order that fails closed: if the migration cannot run,
            # nothing is written and the operator is told, leaving config and counters consistent.
            usage_note: dict[str, Any] = {}
            if renamed:
                try:
                    store = _usage_store()
                except Exception as exc:
                    return {"ok": False,
                            "error": (f"refusing to rename: usage store unavailable ({exc}); "
                                      "renaming now would orphan the accrued quota and reopen a "
                                      "spent cap")}
                if store is None:
                    return {"ok": False,
                            "error": ("refusing to rename: no usage store, so accrued quota could "
                                      "not be carried across and a spent cap would reopen")}
                try:
                    for _o, _n in renamed.items():
                        moved = store.rename_alias_usage(_o, _n)
                        if moved:
                            usage_note.update({f"{_o}->{_n}": moved})
                except Exception as exc:
                    return {"ok": False,
                            "error": (f"refusing to rename: usage migration failed ({exc}); the "
                                      "config was not changed")}

        elif key == "alias_move":
            # REORDER the alias table by one position. `{alias, direction}` is the page's shape —
            # the row's up arrow sends direction "up". The ORDER IS THE LIST: `read_settings()`
            # emits `aliases` in the same order the file holds it, so swapping two list entries
            # moves the table row and every dropdown with no extra work and nothing to recompute
            # on reload.
            #
            # Refusals write NOTHING. A boundary press (the first row's up arrow) must say so and
            # leave the file byte-identical; reporting success for a no-op would leave the operator
            # pressing a control that does not move, unable to tell it apart from a broken one.
            if not isinstance(value, Mapping):
                return {"ok": False, "error": "alias_move must be an object {alias, direction}"}
            name = str(value.get("alias") or value.get("name") or "").strip()
            if not name:
                return {"ok": False, "error": "alias_move needs an alias name"}
            direction = str(value.get("direction") or "").strip().lower()
            if direction not in ("up", "down"):
                return {"ok": False,
                        "error": (f"alias_move direction must be 'up' or 'down', got "
                                  f"{value.get('direction')!r}")}
            # Resolve against the SAME list the payload RENDERS (`table_entries`), not the raw file
            # list. They differ whenever the shipped judge is a SEED rather than a file entry: the
            # table shows that row, so its arrow must move it, and an `after` built from the file
            # list would silently omit it and could never match what the table draws.
            block_alias_key, table_entries = _alias_table(block)
            _file_entries = [dict(t) for t in (block.get(block_alias_key) or [])
                             if isinstance(t, Mapping)]
            _file_names = {str(t.get("name")) for t in _file_entries}
            _table = [dict(t) for t in table_entries if isinstance(t, Mapping)]
            # A REORDER REBUILDS THE STORED LIST, so any stored row the table cannot represent is
            # about to be DROPPED — including an operator's unrelated scalar/list row and a mapping
            # with no name. That is silent data loss, so REFUSE before the swap and leave the file
            # untouched; the operator can repair the row and try again.
            _stored_rows = block.get(block_alias_key) or []
            _unrepresentable = [
                row for row in _stored_rows
                if not (isinstance(row, Mapping) and str(row.get("name") or "").strip())
            ]
            if _unrepresentable:
                return {
                    "ok": False,
                    "error": (
                        f"refusing to move {name!r}: the stored {block_alias_key!r} list holds "
                        f"{len(_unrepresentable)} row(s) that are not named mapping entries "
                        f"(first: {repr(_unrepresentable[0])[:80]}). Reordering rebuilds that list "
                        "from the table, so persisting it would DISCARD those rows. Repair them in "
                        "config.yaml first; nothing was written."
                    ),
                    "unrepresentable_rows": len(_unrepresentable),
                }
            by_name = {str(t.get("name")): i for i, t in enumerate(_table)}
            if name not in by_name:
                return {"ok": False, "error": f"unknown alias {name!r}",
                        "configured": sorted(by_name)}
            # AMBIGUOUS NAMES ARE REFUSED, never guessed. The rendered table
            # is deduplicated by name, so duplicates live only in the STORED
            # rows — and a reorder rebuilds the stored list from the table,
            # which would silently DROP one duplicate's distinct payload and
            # move whichever row `by_name` happened to keep. Refuse whenever
            # stored names repeat; nothing is written.
            _stored_names = [str(_t.get("name")) for _t in _file_entries]
            _dupes = sorted({n for n in _stored_names if _stored_names.count(n) > 1})
            if _dupes:
                return {"ok": False,
                        "error": (f"refusing to move {name!r}: the stored alias list holds "
                                  f"duplicate name(s) {', '.join(repr(d) for d in _dupes)}. "
                                  "A move must identify exactly one row, and reordering "
                                  "would discard a duplicate's payload; repair the "
                                  "duplicates in config.yaml first. Nothing was written."),
                        "duplicate_aliases": _dupes}
            idx = by_name[name]
            target = idx - 1 if direction == "up" else idx + 1
            order_now = [str(t.get("name")) for t in _table]
            if target < 0:
                return {"ok": False,
                        "error": (f"alias {name!r} is already first in the alias order; "
                                  "it cannot move up"),
                        "order": order_now}
            if target >= len(_table):
                return {"ok": False,
                        "error": (f"alias {name!r} is already last in the alias order; "
                                  "it cannot move down"),
                        "order": order_now}
            # A DISABLED NEIGHBOUR IS STILL A POSITION. `disabled_aliases` decides whether a route
            # is dispatched, never whether it holds a row, so the swap never consults it.
            _moving_seed = name not in _file_names
            # A STORED ROW CANNOT CROSS AN UNSTORED ONE. The table appends the seeded rows the file
            # does not hold, so swapping a stored row with a seed has no persisted form: the file
            # keeps its own order, the next payload appends the seed again, and the table snaps back
            # although the response said the move succeeded. Refuse and write NOTHING — the only
            # honest answer while the seed stays out of the file.
            _target_seed = str(_table[target].get("name")) not in _file_names
            if _target_seed and not _moving_seed:
                return {"ok": False,
                        "error": (f"alias {name!r} cannot move {direction} across "
                                  f"{_table[target].get('name')!r}: that row is a seeded default "
                                  f"the config does not store, so the file cannot hold the new "
                                  f"order. Save a change to that row first (which stores it), "
                                  f"then move it."),
                        "order": order_now,
                        "seeded": str(_table[target].get("name"))}
            _table[idx], _table[target] = _table[target], _table[idx]
            # Persist the FILE's rows in the new order. A seeded row is materialised only when the
            # move TARGETS it — the same "materialise on first write that targets it" rule every
            # other per-alias write follows — so moving an ordinary alias never grows the file.
            _persisted = [_t for _t in _table
                          if _moving_seed or str(_t.get("name")) in _file_names]
            block[block_alias_key] = _persisted
            # Report the ORDER the TABLE will draw, seeds included, not a silent success.
            _alias_ops.setdefault("alias_move", {}).update(
                {"alias": name, "direction": direction,
                 "before": order_now,
                 "after": [str(t.get("name")) for t in _table],
                 "written": [str(t.get("name")) for t in _persisted]})

        elif key == "route_disable":
            # Flip membership of `disabled_aliases`. Cascades NOTHING else: it is not a
            # rename, so role maps, caps, models and the ladder stay exactly as they were.
            # Accepted payloads:
            #   {"alias": "swift", "disabled": true}            (single)
            #   {"swift": true, "solar": false}                 (bulk map)
            # `value` is the operation payload (the UI sends it under `value`).
            op = dict(value) if isinstance(value, Mapping) else {}
            # Allow the request context to carry the operation when `value` is empty.
            if "alias" not in op and "disabled" not in op and isinstance(payload, Mapping):
                if "alias" in payload or "disabled" in payload:
                    op = dict(payload)
            # Normalize into a list of (alias, disabled) pairs.
            toggles: list[tuple[str, bool]] = []
            if "alias" in op:
                alias_name = str(op.get("alias") or "").strip()
                if "disabled" not in op:
                    return {"ok": False, "error": "route_disable needs a 'disabled' boolean"}
                db, bad = _strict_bool(op.get("disabled"))
                if db is None:
                    return {"ok": False, "error": f"disabled for alias {alias_name!r} is not a boolean: {bad}"}
                toggles.append((alias_name, bool(db)))
            else:
                # Bulk form {alias: bool}. Ignore request-context keys that are not aliases.
                for a, raw_d in op.items():
                    if str(a) in ("served_models",):
                        continue
                    db, bad = _strict_bool(raw_d)
                    if db is None:
                        return {"ok": False,
                                "error": f"disabled for alias {a!r} is not a boolean: {bad}"}
                    toggles.append((str(a).strip(), bool(db)))
            if not toggles:
                return {"ok": False, "error": "route_disable needs at least one alias"}
            # The judge is a real alias in the table, but it is SINGLE-SHOT: it never appears in the
            # route ladder, so it can neither be a disabled route nor keep the last route alive.
            # Validate names against the full table the page shows; count only dispatchable routes.
            _route_names = alias_names - {
                str(t.get("name")) for t in file_aliases if t.get("single_shot")
            }
            # Validate aliases first (all-or-nothing), like alias_rename.
            for alias_name, _ in toggles:
                if alias_name not in alias_names:
                    return {"ok": False, "error": f"unknown alias {alias_name!r}",
                            "configured": sorted(_route_names)}
            # Read current disabled list (stable-ordered, de-duplicated).
            current_raw = block.get("disabled_aliases")
            current: list[str] = []
            seen_cur: set[str] = set()
            if isinstance(current_raw, (list, tuple)):
                for item in current_raw:
                    n = str(item).strip()
                    if n and n not in seen_cur:
                        seen_cur.add(n)
                        current.append(n)
            # Apply toggles.
            disabled_set_new = set(current)
            for alias_name, db in toggles:
                if db:
                    disabled_set_new.add(alias_name)
                else:
                    disabled_set_new.discard(alias_name)
            # Safety rail: never leave the ladder with zero enabled candidates.
            enabled_after = [a for a in _route_names if a not in disabled_set_new]
            if not enabled_after:
                return {"ok": False,
                        "error": ("refusing to disable: that would leave zero enabled routes. "
                                  "At least one alias must stay enabled."),
                        "configured": sorted(_route_names),
                        "disabled_aliases": sorted(disabled_set_new)}
            # Rebuild stable-ordered list: keep existing order for survivors, then append
            # newly-disabled in configured-alias order.
            new_list: list[str] = [a for a in current if a in disabled_set_new]
            for a in _route_names:
                if a in disabled_set_new and a not in new_list:
                    new_list.append(a)
            # Also preserve any toggled alias order not in alias_names (already validated, so none).
            block["disabled_aliases"] = new_list
            # THE HOST READS THE PAIR, NOT THE CHAIN. `auxiliary.<task>.{provider, model}` must move
            # with the selected hop in this same write, or disabling a head leaves the page reporting
            # a fallback the host is not using (and the host calling a route that was switched off).
            # A chain with no enabled hop left is refused outright: there is no pair to persist.
            _aux_sync = _sync_aux_pairs(block, file_cfg, file_aliases)
            if _aux_sync["blocked"]:
                return {"ok": False,
                        "error": ("refusing to disable: auxiliary task(s) "
                                  + ", ".join(f"{b['task']!r} ({' -> '.join(b['chain'])})"
                                              for b in _aux_sync["blocked"])
                                  + " would have no enabled hop. Re-enable one or retarget the "
                                    "chain first."),
                        "blocked_aux_tasks": _aux_sync["blocked"],
                        "disabled_aliases": sorted(disabled_set_new)}
            if _aux_sync["missing"]:
                return {"ok": False,
                        "error": ("cannot rewire auxiliary route(s) "
                                  + ", ".join(f"{m['task']!r} -> {m['alias']!r}"
                                              for m in _aux_sync["missing"])
                                  + ": the selected alias has no provider/model")}
            if _aux_sync["updated"]:
                block["__aux_handled__"] = True
                block["__block_dirty__"] = True
                _alias_ops.setdefault("route_disable", {})["aux_pairs"] = _aux_sync["updated"]
            # Report the transition per alias, same reason as alias_vision: `disabled_aliases` is a
            # list, so the generic before/after block diff is unreadable in a status line.
            _alias_ops.setdefault("route_disable", {})
            for alias_name, db in toggles:
                was = alias_name in seen_cur
                _alias_ops["route_disable"].setdefault("toggles", []).append(
                    {"alias": alias_name, "before": was, "after": db, "changed": was != db})
            if len(toggles) == 1:
                _one = _alias_ops["route_disable"]["toggles"][0]
                _alias_ops["route_disable"].update(
                    {"alias": _one["alias"], "before": _one["before"], "after": _one["after"]})

        elif key == "alias_add":
            # CREATE a route. It lands in the SAME list `alias_model` edits (`aliases`, or the legacy
            # `tiers` this file already uses), so the next payload's `data.config.aliases` carries it
            # and every dropdown that reads that one list shows it. Validation is `alias_model`'s:
            # a local id is checked against the live catalogue, and an unverifiable one is accepted
            # WITH a warning rather than refused (see the alias_model note above).
            if not isinstance(value, Mapping):
                return {"ok": False,
                        "error": "alias_add must be an object {alias, provider, model, billing?, vision?, thinking?}"}
            name = str(value.get("alias") or value.get("name") or "").strip()
            if not name:
                return {"ok": False, "error": "alias_add needs an alias name"}
            # A new alias must not collide with an existing one, INCLUDING under a retired spelling
            # (`local` is qwen4): two entries would be the same route with two identities.
            _existing = {n.lower() for n in alias_names}
            _canonical_name = LEGACY_ALIAS_NAMES.get(name.lower(), name.lower())
            if name.lower() in _existing or _canonical_name in _existing:
                return {"ok": False, "error": f"alias {name!r} already exists",
                        "configured": sorted(alias_names)}
            provider = str(value.get("provider") or "").strip()
            model = str(value.get("model") or "").strip()
            if not provider:
                return {"ok": False, "error": "provider cannot be empty (use 'auto' to inherit)"}
            if not model:
                return {"ok": False, "error": "model cannot be empty"}
            add_billing = ""
            if value.get("billing") not in (None, ""):
                add_billing = BILLING_ALIASES.get(str(value["billing"]).strip().lower(),
                                                  str(value["billing"]).strip().lower())
                if add_billing not in BILLING_CLASSES:
                    return {"ok": False,
                            "error": (f"unknown billing class {value.get('billing')!r}; "
                                      f"use one of: {', '.join(BILLING_CLASSES)}"),
                            "billing_classes": list(BILLING_CLASSES)}
            add_vision: bool | None = None
            if value.get("vision") not in (None, ""):
                add_vision, bad = _strict_bool(value.get("vision"))
                if add_vision is None:
                    return {"ok": False, "error": f"vision for alias {name!r} is not a boolean: {bad}"}
            add_thinking = ""
            if value.get("thinking") not in (None, ""):
                add_thinking = normalize_thinking(value.get("thinking"))
                _opts = thinking_options(provider, model)
                if add_thinking not in _opts:
                    return _thinking_refusal(name, add_thinking, _opts, provider, model)
            # The rung this alias joins. Optional here because the Config UI sends it separately via
            # `alias_category`; an entry created WITHOUT one stays unclassified rather than being
            # silently promoted into a rung that then routes work to it.
            add_category = ""
            if value.get("category") not in (None, ""):
                add_category = normalize_category(value.get("category"))
                if not add_category:
                    return {"ok": False,
                            "error": (f"unknown category {value.get('category')!r}; "
                                      f"use one of: {', '.join(ALIAS_CATEGORIES)}"),
                            "categories": list(ALIAS_CATEGORIES)}
            block_alias_key = "aliases" if isinstance(block.get("aliases"), list) and block.get("aliases") \
                else ("tiers" if isinstance(block.get("tiers"), list) and block.get("tiers") else "aliases")
            aliases = list(block.get(block_alias_key) or [])
            # Same probe as alias_model: server first, posted list only as a fallback.
            posted = [str(m) for m in (payload.get("served_models") or []) if str(m).strip()]
            probed = _served_models_from_endpoint(_explicit_basalt_url(block, aliases))
            served = probed or posted
            served_from = "endpoint" if probed else ("posted" if posted else "none")
            warning = ""
            if "basalt" in provider.lower():
                if served:
                    if model not in served:
                        return _model_refusal(model, served, name, served_from)
                else:
                    warning = ("could not verify model id against Basalt (its model list is "
                               "unavailable right now); saved unverified")
            entry: dict[str, Any] = {"name": name, "provider": provider, "model": model}
            if add_billing:
                # The CLASS is the only billing fact; there is no derived `paid` flag any more.
                entry["billing"] = add_billing
            if add_vision is not None:
                entry["supports_vision"] = add_vision
                entry["trust_supports_vision"] = add_vision
            if add_thinking:
                entry["reasoning_effort"] = add_thinking
            if add_category:
                entry["category"] = add_category
            aliases.append(entry)
            block[block_alias_key] = aliases
            alias_model_meta["served_from"] = served_from if "basalt" in provider.lower() else "none"
            if warning:
                alias_model_meta["warning"] = warning
            alias_model_meta["added"] = entry
            _alias_ops.setdefault("alias_add", {}).update({"alias": name, "before": None, "after": entry})

        elif key == "alias_remove":
            # DELETE a route, but only when nothing points at it. Removing one that a role chain or
            # an aux chain names would leave that chain naming a route that cannot dispatch — silent
            # misrouting, which is exactly the class of defect this plugin exists to stop. So the
            # refusal names every referrer and the operator clears them first (or renames).
            if isinstance(value, Mapping):
                name = str(value.get("alias") or value.get("name") or "").strip()
            else:
                name = str(value or "").strip()
            if not name:
                return {"ok": False, "error": "alias_remove needs {alias: name}"}
            if name not in alias_names:
                return {"ok": False, "error": f"unknown alias {name!r}",
                        "configured": sorted(alias_names)}
            block_alias_key = "aliases" if isinstance(block.get("aliases"), list) and block.get("aliases") \
                else ("tiers" if isinstance(block.get("tiers"), list) and block.get("tiers") else "aliases")
            aliases = list(block.get(block_alias_key) or [])
            online_refs = {r: str(a) for r, a in (block.get("role_default_aliases") or {}).items()}
            offline_refs = {r: str(a) for r, a in (block.get("offline_role_aliases") or {}).items()}
            refs: list[str] = []
            for role, chain in _read_chain_map(block, "role_chain").items():
                if name in chain:
                    refs.append(f"role_chain[{role}]")
            for role, alias_name in online_refs.items():
                if alias_name == name:
                    refs.append(f"role_default_aliases[{role}]")
            for role, alias_name in offline_refs.items():
                if alias_name == name:
                    refs.append(f"offline_role_aliases[{role}]")
            for task, chain in _read_chain_map(block, "aux_chain").items():
                if name in chain:
                    refs.append(f"aux_chain[{task}]")
            # An aux ROUTE also names a provider/model pair, not an alias, so it only references the
            # alias through the pair the chain resolves onto. Compare the pair to the entry.
            target = next((dict(t) for t in aliases if str(t.get("name")) == name), {})
            for task, cfg in (file_cfg.get("auxiliary") or {}).items():
                if not isinstance(cfg, Mapping):
                    continue
                if (str(cfg.get("provider") or "") == str(target.get("provider") or "")
                        and str(cfg.get("model") or "") == str(target.get("model") or "")):
                    refs.append(f"auxiliary.{task}")
            if str(block.get("default_alias") or "") == name:
                refs.append("default_alias")
            # The judge is a real alias now, so removing it must be refused while it serves that
            # role — otherwise the gate resolves a name that no longer exists. An UNSET judge_alias
            # still resolves to the shipped default, so that counts as a reference too.
            _judge_ref = str(block.get("judge_alias") or _default_judge_entry()["name"])
            if _judge_ref == name:
                refs.append("judge_alias")
            if str(block.get("free_alias_cap_overflow") or "") == name:
                refs.append("free_alias_cap_overflow")
            ladder = ((block.get("telemetry") or {}).get("escalation_ladder") or [])
            if isinstance(ladder, list) and name in [str(x) for x in ladder]:
                refs.append("telemetry.escalation_ladder")
            if refs:
                return {"ok": False,
                        "error": (f"refusing to remove {name!r}: it is still referenced by "
                                  f"{', '.join(sorted(set(refs)))}"),
                        "referenced_by": sorted(set(refs))}
            removed = next((dict(t) for t in aliases if str(t.get("name")) == name), {})
            # Removing the LAST member of a category would leave a rung with nothing to route to, and
            # escalation walks the rungs in order: the climb would have a hole in it. The judge is
            # exempt — it holds a nominal category but is single-shot, never a rung member.
            _removed_category = alias_category(removed)
            _single_shot = bool(removed.get("single_shot")) or (
                str(block.get("judge_alias") or _default_judge_entry()["name"]) == name)
            if _removed_category and not _single_shot:
                _peers = [t for t in aliases
                          if str(t.get("name")) != name and alias_category(t) == _removed_category]
                if not _peers:
                    return {"ok": False,
                            "error": (f"refusing to remove {name!r}: it is the last alias in the "
                                      f"{_removed_category!r} category, and every rung must keep at "
                                      "least one alias. Add or re-designate another alias first."),
                            "category": _removed_category,
                            "categories": list(ALIAS_CATEGORIES)}
            block[block_alias_key] = [t for t in aliases if str(t.get("name")) != name]
            # The disable list and the free-alias quota KEY off the alias name. Left behind, a stale
            # disable would resurrect on a re-add (the name comes back switched off) and a stale cap
            # would come back already spent. Drop them with the alias.
            if isinstance(block.get("disabled_aliases"), list):
                block["disabled_aliases"] = [x for x in block["disabled_aliases"] if str(x) != name]
            for _map_key in ("free_alias_monthly_cap", "free_alias_cap_period"):
                if isinstance(block.get(_map_key), Mapping) and name in block[_map_key]:
                    _m = dict(block[_map_key])
                    _m.pop(name, None)
                    block[_map_key] = _m
            _alias_ops.setdefault("alias_remove", {}).update(
                {"alias": name, "before": removed, "after": None})

        elif key == "alias_billing":
            # The billing CLASS of one alias: the ordered set the UI cycles is `billing_classes`.
            # Validated STRICTLY against BILLING_CLASSES (plus the one retired spelling "free"),
            # never normalized: `normalize_billing` maps an unknown value to "metered" so a report
            # cannot call paid work free, but a WRITE must not silently turn a typo into a class the
            # operator did not choose.
            if not isinstance(value, Mapping):
                return {"ok": False, "error": "alias_billing must be an object {alias, billing}"}
            name = str(value.get("alias") or "").strip()
            if not name:
                return {"ok": False, "error": "alias_billing needs an alias name"}
            requested = BILLING_ALIASES.get(str(value.get("billing") or "").strip().lower(),
                                            str(value.get("billing") or "").strip().lower())
            if requested not in BILLING_CLASSES:
                return {"ok": False,
                        "error": (f"unknown billing class {value.get('billing')!r}; "
                                  f"use one of: {', '.join(BILLING_CLASSES)}"),
                        "billing_classes": list(BILLING_CLASSES)}
            block_alias_key = "aliases" if isinstance(block.get("aliases"), list) and block.get("aliases") \
                else ("tiers" if isinstance(block.get("tiers"), list) and block.get("tiers") else "aliases")
            aliases = list(block.get(block_alias_key) or [])
            by_name = {str(t.get("name")): i for i, t in enumerate(aliases)}
            if name not in by_name:
                return {"ok": False, "error": f"unknown alias {name!r}",
                        "configured": sorted(by_name)}
            idx = by_name[name]
            _before_entry = dict(aliases[idx])
            before_billing = normalize_billing(_before_entry.get("billing"))
            # The CLASS is the only billing fact. A stale derived `paid` flag is dropped, not
            # rewritten, so a report can never disagree with the class it is derived from.
            _before_entry.pop("paid", None)
            _before_entry["billing"] = requested
            aliases[idx] = _before_entry
            block[block_alias_key] = aliases
            _alias_ops.setdefault("alias_billing", {}).update(
                {"alias": name, "before": before_billing, "after": requested})

        elif key == "alias_thinking":
            # Per-alias thinking effort, stored on the alias ENTRY as `reasoning_effort` — the key
            # the host copies onto the delegation route and validates. An empty value CLEARS it back
            # to the provider's default; anything else must be in this alias' `thinking_options`,
            # because a level the endpoint ignores (or 400s) is not a setting.
            if not isinstance(value, Mapping):
                return {"ok": False, "error": "alias_thinking must be an object {alias, thinking}"}
            name = str(value.get("alias") or "").strip()
            if not name:
                return {"ok": False, "error": "alias_thinking needs an alias name"}
            block_alias_key = "aliases" if isinstance(block.get("aliases"), list) and block.get("aliases") \
                else ("tiers" if isinstance(block.get("tiers"), list) and block.get("tiers") else "aliases")
            aliases = list(block.get(block_alias_key) or [])
            by_name = {str(t.get("name")): i for i, t in enumerate(aliases)}
            if name not in by_name:
                return {"ok": False, "error": f"unknown alias {name!r}",
                        "configured": sorted(by_name)}
            idx = by_name[name]
            entry = dict(aliases[idx])
            opts = thinking_options(entry.get("provider"), entry.get("model"))
            if not opts:
                return {"ok": False,
                        "error": (f"alias {name!r} does not take a thinking setting: provider "
                                  f"{entry.get('provider')!r} model {entry.get('model')!r} ignores "
                                  f"it, so the control would be cosmetic"),
                        "thinking_options": []}
            wanted = normalize_thinking(value.get("thinking"))
            # `n/a` is a DISPLAY value the page derives from an empty `thinking_options`, never a
            # stored level: delegation forwards `reasoning_effort` verbatim and a strict relay
            # rejects an unknown effort, so writing the literal would park a 400 on the route.
            # Accepting it here is deferred until the host has a vocabulary for "no control".
            if wanted and wanted not in opts:
                return _thinking_refusal(name, wanted, opts, entry.get("provider"), entry.get("model"))
            before_thinking = normalize_thinking(entry.get("reasoning_effort"))
            if wanted:
                entry["reasoning_effort"] = wanted
            else:
                entry.pop("reasoning_effort", None)
            aliases[idx] = entry
            block[block_alias_key] = aliases
            _alias_ops.setdefault("alias_thinking", {}).update(
                {"alias": name, "before": before_thinking, "after": wanted})

        elif key == "role_chain":
            # {role: [alias, ...]} with 1..3 hops. BACK-COMPAT IS THE POINT OF THIS BRANCH: the two
            # legacy keys are rewritten from the chain on every save, so an older reader (and the
            # dispatcher, which only reads those two) keeps working. The chain itself is stored as
            # intent — unused slots are simply absent, never `null`.
            if not isinstance(value, Mapping):
                return {"ok": False, "error": "role_chain must be an object {role: [alias, ...]}"}
            # Start from the CURRENT chain so a one-role save cannot wipe the others (the same
            # partial-save defect the caps and role maps were fixed for).
            current_chains = _chain_map_for_write(block, "role_chain")
            updates: dict[str, list[str | None]] = {}
            for role, spec in value.items():
                r = str(role).strip()
                if r not in ROLE_NAMES:
                    return {"ok": False, "error": f"unknown role {r!r}",
                            "valid_roles": list(ROLE_NAMES)}
                _refused = _chain_refusal(spec, f"role {r!r} chain")
                if _refused:
                    return _refused
                # POSITIONS, not a compacted hop list. A mapping keyed by slot name is accepted
                # too, so `{primary: …, escalation: …}` lands in the same storage.
                slots = _stored_chain(spec)
                if not slots:
                    # An empty chain is "no explicit intent": drop the role rather than store [].
                    updates[r] = []
                    continue
                unknown = [a for a in slots if a and a not in alias_names]
                if unknown:
                    return {"ok": False,
                            "error": f"unknown alias(es) {unknown} for role {r!r}",
                            "configured": sorted(alias_names)}
                updates[r] = slots
            # A populated edit may migrate the legacy pair; a clear-only edit
            # must not create unrelated stored chains from legacy fallbacks.
            if any(updates.values()) and not any(current_chains.values()):
                for existing_role in ROLE_NAMES:
                    derived = _stored_chain([
                        block.get("role_default_aliases", {}).get(existing_role),
                        block.get("offline_role_aliases", {}).get(existing_role),
                    ])
                    if derived:
                        current_chains.setdefault(existing_role, derived)
            for role, slots in updates.items():
                if slots:
                    current_chains[role] = slots
                else:
                    current_chains.pop(role, None)
            block["role_chain"] = {r: list(h) for r, h in sorted(current_chains.items())}
            # Legacy keys, resolved through the DISABLE list: a disabled primary must not be the
            # alias written as the route, or an older reader would keep choosing it.
            disabled_now = {str(x).strip() for x in (block.get("disabled_aliases") or []) if str(x).strip()}
            online_map = dict(block.get("role_default_aliases") or {})
            offline_map = dict(block.get("offline_role_aliases") or {})
            for role in updates:
                # A HOLE IS NOT A HOP, and the ESCALATION SLOT IS NOT A PRIMARY. The two legacy
                # keys can only express a primary and an offline fallback, so they are filled from
                # slots 0-2 and never from slot 3: promoting an escalation target to primary is how
                # `deepseek` became the primary of a role that only ever named it as where to
                # escalate. A chain that names nothing in 0-2 leaves both maps unset.
                _slots = _chain_slots(current_chains.get(role) or [])
                expressible = [a for a in _slots[:len(CHAIN_SLOT_NAMES)] if a]
                live = [a for a in expressible if a not in disabled_now] or expressible
                if _slots and _slots[0] is None:
                    # NO PRIMARY IS A POSITION, not permission to promote the next hop. The legacy
                    # pair can still carry that, as maps-only `[None, offline]`.
                    tail = [a for a in _slots[1:len(CHAIN_SLOT_NAMES)] if a]
                    tail_live = [a for a in tail if a not in disabled_now] or tail
                    online_map.pop(role, None)
                    if tail_live:
                        offline_map[role] = tail_live[0]
                    else:
                        offline_map.pop(role, None)
                elif live:
                    online_map[role] = live[0]
                    if len(live) > 1:
                        offline_map[role] = live[1]
                    else:
                        offline_map.pop(role, None)
                else:
                    online_map.pop(role, None)
                    offline_map.pop(role, None)
            block["role_default_aliases"] = online_map
            block["offline_role_aliases"] = offline_map
            _alias_ops.setdefault("role_chain", {}).update(
                {"before": None, "after": {r: list(h) for r, h in sorted(current_chains.items())},
                 "roles": sorted(updates)})

        elif key == "aux_chain":
            # {task: [alias, ...]} BY NAME, 1..4 hops. The HOST routes aux work from
            # `auxiliary.<task>.{provider, model}`, so this branch RESOLVES the first enabled hop
            # through the alias table and writes that pair top-level — the chain is live, and a
            # disabled alias is skipped rather than stored as a route that cannot run.
            if not isinstance(value, Mapping):
                return {"ok": False, "error": "aux_chain must be an object {task: [alias, ...]}"}
            known_tasks = [a[0] for a in AUX_ROUTES]
            merged = _chain_map_for_write(block, "aux_chain")
            updates: dict[str, list[str | None]] = {}
            for task, spec in value.items():
                name = _AUX_RENAMES.get(str(task), str(task))
                if name not in known_tasks:
                    return {"ok": False, "error": f"unknown auxiliary task {name!r}",
                            "known": known_tasks}
                _refused = _chain_refusal(spec, f"aux task {name!r} chain")
                if _refused:
                    return _refused
                slots = _stored_chain(spec)
                if not slots:
                    updates[name] = []
                    continue
                named = [a for a in slots if a]
                unknown = [a for a in named if a not in alias_names]
                if unknown:
                    return {"ok": False,
                            "error": f"unknown alias(es) {unknown} for aux task {name!r}",
                            "configured": sorted(alias_names)}
                # Every hop disabled means the route would be dead on arrival. Refuse and say which
                # aliases are disabled, rather than writing a pair the router cannot use.
                disabled_now = {str(x).strip() for x in (block.get("disabled_aliases") or [])
                                if str(x).strip()}
                if not [a for a in named if a not in disabled_now]:
                    return {"ok": False,
                            "error": (f"every alias in the {name!r} chain is disabled "
                                      f"({', '.join(named)}); re-enable one or name another"),
                            "disabled_aliases": sorted(disabled_now)}
                updates[name] = slots
            for task, slots in updates.items():
                if slots:
                    merged[task] = slots
                else:
                    merged.pop(task, None)
            block["aux_chain"] = {t: list(h) for t, h in sorted(merged.items())}
            # WRITE-THROUGH to the pair the host reads. Built from the alias table, atomically per
            # task (provider+model in one mapping) for the same reason `aux_route` does it.
            aux_all = dict(file_cfg.get("auxiliary") or {})
            disabled_now = {str(x).strip() for x in (block.get("disabled_aliases") or [])
                            if str(x).strip()}
            by_alias = {str(t.get("name")): dict(t) for t in file_aliases}
            resolved_out: dict[str, dict[str, str]] = {}
            for task, hops in updates.items():
                if not hops:
                    continue
                chosen = _first_enabled(hops, disabled_now)
                row = by_alias.get(str(chosen or "")) or {}
                provider = str(row.get("provider") or "").strip()
                model = str(row.get("model") or "").strip()
                if not provider or not model:
                    return {"ok": False,
                            "error": (f"cannot resolve aux task {task!r}: alias {chosen!r} has no "
                                      f"provider/model")}
                aux_all[task] = {**dict(aux_all.get(task) or {}),
                                 "provider": provider, "model": model}
                resolved_out[task] = {"alias": str(chosen), "provider": provider, "model": model}
            file_cfg["auxiliary"] = aux_all
            block["__aux_handled__"] = True
            block["__block_dirty__"] = True
            _alias_ops.setdefault("aux_chain", {}).update(
                {"before": None, "after": {t: list(h) for t, h in sorted(merged.items())},
                 "resolved": resolved_out})

        elif key == "alias_assignment":
            # Which alias each ROLE dispatches to. Two payload shapes are accepted:
            #   {"role": alias} — the displayed pair is (alias, alias): the legacy shape.
            #   {"role": {"primary": alias, "offline": alias}} — the full displayed pair.
            # CHOICE (documented): the Config UI's chain box shows a primary and a basalt-offline
            # fallback side by side, so the UI sends the full pair when it saves a primary.
            # That keeps a primary-only save from silently destroying the offline fallback the
            # user set separately; the legacy shape still moves both maps to the same alias for
            # old clients.
            if not isinstance(value, Mapping):
                return {"ok": False,
                        "error": "alias_assignment must be an object {role: alias} or "
                                  "{role: {primary: alias, offline: alias}}"}
            valid_roles = {"scout", "worker", "coder", "thinker", "specialist", "reviewer"}
            online_map = dict(block.get("role_default_aliases") or {})
            offline_map = dict(block.get("offline_role_aliases") or {})
            # Same legacy hazard as the caps, using the plugin's rename table rather than a guess:
            # a pre-rename config keeps role overrides under `role_default_tiers`, and the runtime
            # prefers the new key wholesale, so editing ONE role dropped every other override.
            _legacy_online = block.get(_legacy_key_for("role_default_aliases") or "")
            if isinstance(_legacy_online, Mapping):
                for _lr, _la in _legacy_online.items():
                    online_map.setdefault(str(_lr), _la)
            # The OFFLINE map has the same hazard. Saving one role creates `offline_role_aliases`,
            # which shadows the whole legacy `offline_role_tiers` map, silently changing every role the
            # operator did not touch. Migrate it in first.
            _legacy_offline = block.get(_legacy_key_for("offline_role_aliases") or "")
            if isinstance(_legacy_offline, Mapping):
                for _lr, _la in _legacy_offline.items():
                    offline_map.setdefault(str(_lr), _la)
            for role, spec in value.items():
                r = str(role)
                if r not in valid_roles:
                    return {"ok": False, "error": f"unknown role {r!r}",
                            "valid_roles": sorted(valid_roles)}
                if isinstance(spec, Mapping):
                    if not ("primary" in spec and "offline" in spec):
                        return {"ok": False,
                                "error": f"alias_assignment for role {r!r} needs 'primary' and 'offline'"}
                    primary, offline = spec["primary"], spec["offline"]
                else:
                    # Legacy shape: the same alias is the primary and the offline fallback.
                    primary = offline = spec
                p = str(primary or "").strip()
                o = str(offline or "").strip()
                if p and p not in alias_names:
                    return {"ok": False,
                            "error": f"unknown alias {p!r} for role {r!r}",
                            "configured": sorted(alias_names)}
                if o and o not in alias_names:
                    return {"ok": False,
                            "error": f"unknown alias {o!r} for role {r!r}",
                            "configured": sorted(alias_names)}
                # Empty means "no explicit intent"; drop the key rather than storing "".
                if p:
                    online_map[r] = p
                else:
                    online_map.pop(r, None)
                if o:
                    offline_map[r] = o
                else:
                    offline_map.pop(r, None)
            block["role_default_aliases"] = online_map
            block["offline_role_aliases"] = offline_map
            # KEEP THE CHAIN IN STEP. A legacy caller writes the two maps; if a `role_chain` also
            # exists the dispatcher/UI reads THAT, so a legacy save would appear to do nothing. The
            # pair IS slots 0-1, so it is written POSITIONALLY: slots 2-3 (tertiary, escalation)
            # are left exactly where they are, and an empty side is an EMPTY SLOT, not permission
            # to compact the rest of the chain forward. The old sync compacted the pair and
            # re-appended the tail, which turned an escalation target into a primary. Only an
            # EXISTING chain is touched — a legacy config stays legacy-shaped.
            if isinstance(block.get("role_chain"), Mapping):
                chains = _chain_map_for_write(block, "role_chain")
                for role in value:
                    r = str(role)
                    slots = _chain_slots(chains.get(r) or [])
                    slots[0] = online_map.get(r) or None
                    slots[1] = offline_map.get(r) or None
                    chains[r] = _stored_chain(slots)
                    if not chains[r]:
                        chains.pop(r, None)
                block["role_chain"] = {r: list(h) for r, h in sorted(chains.items())}

        elif key == "alias_channels":
            # How many PARALLEL tasks this alias can serve. The user asked to be able to change it
            # (qwen4 now runs 4, swift 1) without hand-editing config.yaml, which the agent is
            # forbidden from touching — so it belongs in the audited settings path.
            #
            # This is a CAPACITY claim, not a limit the router invents: `delegation._probe_load` still
            # reads the live /slots count and saturates on that. Channels describe what the engine is
            # configured for (and what the dashboard reports as local capacity); the probe is what
            # decides whether a dispatch can go now. Keeping both is deliberate — a lazy-loaded engine
            # reports no slots until the first prompt, so the configured number is the only signal
            # available before any traffic.
            if not isinstance(value, Mapping):
                return {"ok": False, "error": "alias_channels must be an object {alias: int}"}
            block_alias_key = "aliases" if isinstance(block.get("aliases"), list) and block.get("aliases") \
                else ("tiers" if isinstance(block.get("tiers"), list) and block.get("tiers") else "aliases")
            aliases_list = list(block.get(block_alias_key) or [])
            by_alias = {str(t.get("name")): i for i, t in enumerate(aliases_list)}
            changed: dict[str, int] = {}
            for name, raw_n in value.items():
                alias_name = str(name).strip()
                if alias_name not in by_alias:
                    return {"ok": False, "error": f"unknown alias {alias_name!r}",
                            "configured": sorted(by_alias)}
                try:
                    count = int(raw_n)
                except (TypeError, ValueError):
                    return {"ok": False,
                            "error": f"channels for {alias_name!r} must be an integer, got {raw_n!r}"}
                # Bounded deliberately: 0 would mean "cannot serve anything" and an unbounded value
                # would promise capacity no engine here has. 64 is far beyond any local profile and
                # stops a typo (e.g. 1000) from being recorded as truth.
                if not 1 <= count <= 64:
                    return {"ok": False,
                            "error": (f"channels for {alias_name!r} must be between 1 and 64, "
                                      f"got {count}")}
                idx = by_alias[alias_name]
                aliases_list[idx] = {**aliases_list[idx], "channels": count}
                changed[alias_name] = count
            block[block_alias_key] = aliases_list

        elif key == "alias_category":
            # DESIGNATE an alias into a rung. One intent for {alias, category} (the UI shape) and for
            # {alias: category} maps. The category is a field on the ENTRY, so it moves with a rename;
            # the only refusal here is a value that is not one of the three categories.
            if not isinstance(value, Mapping):
                return {"ok": False, "error": "alias_category must be {alias, category}"}
            if "alias" in value or "name" in value or "category" in value:
                pairs = {str(value.get("alias") or value.get("name") or "").strip(): value.get("category")}
            else:
                pairs = {str(k).strip(): v for k, v in value.items()}
            block_alias_key = "aliases" if isinstance(block.get("aliases"), list) and block.get("aliases") \
                else ("tiers" if isinstance(block.get("tiers"), list) and block.get("tiers") else "aliases")
            aliases = list(block.get(block_alias_key) or [])
            by_alias = {str(t.get("name")): i for i, t in enumerate(aliases)}
            moved: dict[str, Any] = {}
            # All-or-nothing, like every other multi-alias write: validate FIRST, then apply.
            for alias_name, raw_cat in pairs.items():
                if alias_name not in by_alias:
                    return {"ok": False, "error": f"unknown alias {alias_name!r}",
                            "configured": sorted(by_alias)}
                category = normalize_category(raw_cat)
                if not category:
                    return {"ok": False,
                            "error": (f"unknown category {raw_cat!r} for alias {alias_name!r}; "
                                      f"use one of: {', '.join(ALIAS_CATEGORIES)}"),
                            "categories": list(ALIAS_CATEGORIES)}
                moved[alias_name] = (by_alias[alias_name], category)
            for alias_name, (idx, category) in moved.items():
                aliases[idx] = {**aliases[idx], "category": category}
            block[block_alias_key] = aliases
            for alias_name, (_idx, category) in moved.items():
                _alias_ops.setdefault("alias_category", {}).setdefault("moves", []).append(
                    {"alias": alias_name, "category": category})
            if len(moved) == 1:
                _only, (_i, _cat) = next(iter(moved.items()))
                _alias_ops.setdefault("alias_category", {}).update({"alias": _only, "category": _cat})

        elif key == "alias_single_shot":
            # DESIGNATE an alias as single-shot (judge-only) or spawnable. The field lives on the
            # ENTRY, so it moves with a rename and is never keyed to a provider: any alias may be
            # marked, and clearing it makes that alias a worker/escalation target again. Accepted
            # shapes: {alias, single_shot} (the UI form) or {alias: bool}.
            if not isinstance(value, Mapping):
                return {"ok": False, "error": "alias_single_shot must be {alias, single_shot}"}
            if "alias" in value or "name" in value or "single_shot" in value:
                pairs = {str(value.get("alias") or value.get("name") or "").strip():
                         value.get("single_shot")}
            else:
                pairs = {str(k).strip(): v for k, v in value.items()}
            block_alias_key = "aliases" if isinstance(block.get("aliases"), list) and block.get("aliases") \
                else ("tiers" if isinstance(block.get("tiers"), list) and block.get("tiers") else "aliases")
            aliases = list(block.get(block_alias_key) or [])
            by_alias = {str(t.get("name")): i for i, t in enumerate(aliases)}
            changed: dict[str, tuple[int, bool]] = {}
            # All-or-nothing: validate every pair before touching the table.
            for alias_name, raw_flag in pairs.items():
                if alias_name not in by_alias:
                    return {"ok": False, "error": f"unknown alias {alias_name!r}",
                            "configured": sorted(by_alias)}
                flag, bad = _strict_bool(raw_flag)
                if flag is None:
                    return {"ok": False,
                            "error": (f"single_shot for alias {alias_name!r} is not a boolean: {bad}")}
                changed[alias_name] = (by_alias[alias_name], bool(flag))
            for alias_name, (idx, flag) in changed.items():
                aliases[idx] = {**aliases[idx], "single_shot": flag}
            block[block_alias_key] = aliases
            for alias_name, (_idx, flag) in changed.items():
                _alias_ops.setdefault("alias_single_shot", {}).setdefault("moves", []).append(
                    {"alias": alias_name, "single_shot": flag})
            if len(changed) == 1:
                _only, (_i, _flag) = next(iter(changed.items()))
                _alias_ops.setdefault("alias_single_shot", {}).update(
                    {"alias": _only, "single_shot": _flag})

        elif key == "category_threshold":
            # The failure threshold that governs ONE rung. {category, count} is the shape the Config UI
            # sends; a {category: count} map is accepted too. Replaces the two legacy vendor-named
            # keys (`local_fail_threshold`, `deepseek_fail_threshold`) as the write path.
            if not isinstance(value, Mapping):
                return {"ok": False, "error": "category_threshold must be {category, count}"}
            if "category" in value or "count" in value:
                pairs = {str(value.get("category") or "").strip(): value.get("count")}
            else:
                pairs = {str(k).strip(): v for k, v in value.items()}
            if not pairs:
                return {"ok": False, "error": "category_threshold needs a category and a count"}
            thresholds = _failure_thresholds(block)
            for raw_cat, raw_n in pairs.items():
                category = normalize_category(raw_cat)
                if not category:
                    return {"ok": False,
                            "error": (f"unknown category {raw_cat!r}; "
                                      f"use one of: {', '.join(ALIAS_CATEGORIES)}"),
                            "categories": list(ALIAS_CATEGORIES)}
                try:
                    n = int(raw_n)
                except (TypeError, ValueError):
                    return {"ok": False, "error": f"threshold for {category!r} must be an integer"}
                # 0 would mean "escalate on the first failure" is off, which silently disables it.
                if not 1 <= n <= 20:
                    return {"ok": False,
                            "error": f"threshold for {category!r} must be 1-20 consecutive failures"}
                thresholds[category] = n
            block["failure_thresholds"] = thresholds
            _alias_ops.setdefault("category_threshold", {}).update(
                {"thresholds": dict(thresholds)})

        # Read-modify-write of the TEXT is intentional: only the affected block changes.
        # An aux write touches the TOP-LEVEL `auxiliary:` section, which the orchestrate splice
        # cannot reach — and a chain write (or a rename) ALSO changes the orchestrate block. Doing
        # only one of the two dropped the other on the floor, which is how an `aux_chain` write
        # reported success while the file kept no chain at all. So both are applied, in order, to
        # the same text.
        block_dirty = bool(block.pop("__block_dirty__", False))
        aux_handled = bool(block.pop("__aux_handled__", False))
        rewrite_backend = not aux_handled or block_dirty
        new_raw = (_splice_top_level_map(raw, "auxiliary", dict(file_cfg.get("auxiliary") or {}))
                   if aux_handled else raw)
        expected = yaml.safe_load(raw)
        if aux_handled:
            expected["auxiliary"] = dict(file_cfg.get("auxiliary") or {})
        if rewrite_backend:
            prior_lines = new_raw.splitlines(keepends=True)
            start, end, _ = _orchestrate_block_bounds(new_raw)
            prefix, suffix = "".join(prior_lines[:start + 1]), "".join(prior_lines[end:])
            new_raw = _splice_orchestrate_block(new_raw, block)
            if (len(new_raw) < len(prefix) + len(suffix)
                    or not new_raw.startswith(prefix) or not new_raw.endswith(suffix)):
                return {"ok": False, "error": "refusing to write: config splice did not match the intended changes"}
            delegation = dict(expected["delegation"])
            delegation["backends"] = {**delegation["backends"], "orchestrate": block}
            expected["delegation"] = delegation
        if not _same_yaml_values(yaml.safe_load(new_raw), expected):
            return {"ok": False, "error": "refusing to write: config splice did not match the intended changes"}

        backup = _backup_config(path)
        path.write_text(new_raw, encoding="utf-8")
        out: dict[str, Any] = {
            "ok": True,
            "key": key,
            "before": before,
            "after": block.get(key),
            "backup": str(backup) if backup else None,
            "note": "Reload the dashboard (or the gateway) for the router to pick this up.",
        }
        # Alias-model provenance rides on the response so a caller can distinguish a live-verified
        # save from one accepted unverified, instead of inferring it from the absence of an error.
        if key in ("alias_model", "alias_add") and alias_model_meta:
            out.update(alias_model_meta)
        # A transition for a key that is an OPERATION rather than a config key. `before`/`after`
        # above come from `block.get(key)`, which is None for these, so without this the UI can
        # report only that a save happened — the operator's complaint was exactly that.
        if key in _alias_ops:
            out.update(_alias_ops[key])
            out["before"] = _alias_ops[key].get("before")
            out["after"] = _alias_ops[key].get("after")
        return out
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


def _normalize_budget_raw(raw: dict[str, Any]) -> dict[str, Any]:
    """Mirror the store's read-side budget migration (store._load_budget).

    The counters were called `tier_requests` / `tier_requests_day` / `tier_requests_month`
    before the tier->alias rename. An untouched legacy budget.json must read the same
    counters the store reads, so fold the legacy keys into the new ones (new data wins
    if both exist) instead of showing zero usage.
    """
    for old_key, new_key in (("tier_requests", "alias_requests"),
                             ("tier_requests_day", "alias_requests_day"),
                             ("tier_requests_month", "alias_requests_month")):
        if old_key in raw:
            old_value = raw.pop(old_key)
            if isinstance(old_value, Mapping):
                merged = dict(old_value)
                merged.update(raw.get(new_key) or {})  # new data wins if both exist
                raw[new_key] = merged
    return raw


def read_budget() -> dict[str, Any]:
    raw = _read_json(data_dir() / "budget.json", {})
    if not isinstance(raw, dict):
        raw = {}
    raw = _normalize_budget_raw(raw)
    return {
        "daily": raw.get("daily") if isinstance(raw.get("daily"), dict) else {},
        "weekly": raw.get("weekly") if isinstance(raw.get("weekly"), dict) else {},
        "total": int(raw.get("total") or 0),
        "alias_requests": raw.get("alias_requests")
        if isinstance(raw.get("alias_requests"), dict)
        else {},
        "alias_requests_month": raw.get("alias_requests_month")
        if isinstance(raw.get("alias_requests_month"), dict)
        else {},
        # flint and beam are capped PER DAY, and their reservations live here. This whitelist
        # silently dropped the key, so a daily-capped alias always read as 0 used — the cap looked
        # permanently fresh no matter how much had been spent that day.
        "alias_requests_day": raw.get("alias_requests_day")
        if isinstance(raw.get("alias_requests_day"), dict)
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
    """One row per CONFIGURED route, with ledger counts LEFT JOINed onto it.

    The route table is keyed on the CONFIG, not on ledger history (R10 + R29): every alias the
    config declares appears -- uncalled ones with zeros -- and a (alias, model) pair the config
    no longer declares is absent, even if the ledger still carries traffic for it. settings=None
    keeps the raw ledger-derived behaviour (used by tests and callers that want the history).
    """
    # Aggregate ledger route events by (alias, model). Legacy alias names are normalised so
    # historical rows attribute to their current alias where the model still matches.
    agg: dict[tuple[str, str], dict[str, Any]] = {}
    for ev in ledger:
        if ev.get("event") != "route":
            continue
        alias = LEGACY_ALIAS_NAMES.get(
            str(_event_alias(ev) or "?").lower(), str(_event_alias(ev) or "?")
        )
        model = str(ev.get("model") or "?")
        row = agg.setdefault(
            (alias, model),
            {"alias": alias, "model": model, "dispatches": 0, "reroutes": 0,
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

    # Raw-history mode: no config to key on, so return every recorded (alias, model).
    if settings is None:
        out = []
        for row in agg.values():
            out.append({
                "alias": row["alias"],
                "model": row["model"],
                "dispatches": row["dispatches"],
                "reroutes": row["reroutes"],
                "vision_reroutes": row["vision_reroutes"],
                "overflows": row["overflows"],
                "escalations": row["escalations"],
                "last_used": _fmt_iso(row["last_ts"]),
                "top_label": row["labels"].most_common(1)[0][0] if row["labels"] else "",
            })
        for r in out:
            r.setdefault("has_traffic", bool(r.get("dispatches")))
        return out

    # Configured alias list. The `"tiers"` fallback below reads a pre-rename config that used the
    # old key; it is a migration read, not a second concept.
    raw_aliases = settings.get("aliases")
    if not isinstance(raw_aliases, list):
        raw_aliases = settings.get("tiers")
    configured = []
    seen_cfg = set()
    for t in (raw_aliases or []):
        if not isinstance(t, Mapping):
            continue
        name = str(t.get("name") or "").strip()
        model = str(t.get("model") or "").strip()
        if not name:
            continue
        # A SINGLE-SHOT alias (the judge) has no `route` events: its row is built from gate calls by
        # the caller. Keyed to the declared capability, not the name, so renaming the judge keeps
        # the rule.
        if bool(t.get("single_shot")):
            continue
        pair = (name, model)
        if pair in seen_cfg:
            continue
        seen_cfg.add(pair)
        configured.append(pair)

    # LEFT JOIN: one row per configured (alias, model), counts from the ledger where the
    # (alias, model) matches. Retired pairs never enter configured, so they vanish.
    #
    # If the config declares NO aliases, keying on config would blank the whole table and silently
    # discard real dispatch history — worse than showing a retired row. Fall back to the recorded
    # pairs so history is never hidden by a missing or unparsable config.
    if not configured:
        configured = list(agg.keys())
        if not configured:
            return []

    out = []
    for name, model in configured:
        row = agg.get((name, model))
        if row is None:
            out.append({
                "alias": name,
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
        else:
            out.append({
                "alias": name,
                "model": model,
                "dispatches": row["dispatches"],
                "reroutes": row["reroutes"],
                "vision_reroutes": row["vision_reroutes"],
                "overflows": row["overflows"],
                "escalations": row["escalations"],
                "last_used": _fmt_iso(row["last_ts"]),
                "top_label": row["labels"].most_common(1)[0][0] if row["labels"] else "",
                "has_traffic": bool(row["dispatches"]),
            })

    for r in out:
        r.setdefault("has_traffic", bool(r.get("dispatches")))
    # Config order is deterministic (the order aliases are declared). No re-sorting, so a
    # newly added alias keeps its declared position.
    return out


def _sol_route_row(ledger: Iterable[Mapping[str, Any]], judge_alias: str = "sol",
                   settings: Mapping[str, Any] | None = None) -> dict[str, Any] | None:
    """A Routes row for the judge, built from GATE events rather than `route` events.

    The judge is reached through judge_plan/judge_check, not a dispatch, so it never emits a `route`
    event and was absent from the Routes table despite judging every gate call. Counting gate events
    is the correct denominator: one gate call is one judge request. The alias is whatever
    `judge_alias` resolves to, never a fixed name.
    """
    judge_alias = str(judge_alias or "sol").strip()
    gates = [
        ev for ev in ledger
        if ev.get("event") == "gate"
        and _event_judge(ev).lower() == judge_alias.lower()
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
        "alias": judge_alias,
        "model": (_alias_model(settings, judge_alias) if settings else None)
                 or _default_judge_entry()["model"],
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


def _alias_model(settings: Mapping[str, Any], alias: str) -> str | None:
    for t in (settings.get("aliases") or []):
        if str(t.get("name")) == alias:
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
            "alias": _event_alias(ev),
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
                "judge": _event_judge(ev),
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
#: flagged the alias that is actually in use.
BANNED_ALIASES_FOR_DASHBOARD: frozenset[str] = frozenset({
    "swift15-iq3_xxs-np8-65k",
    "qwen3.8-fn-nvfp4-dq6_k",
})


def _capacity_view(settings: Mapping[str, Any]) -> dict[str, Any]:
    """How much parallel work can actually run, and where it goes when the local rig is full.

    THE LOCAL PROFILE IS EXCLUSIVE. Basalt loads ONE model pack at a time, so `qwen4` (1 slot) and
    `swift` (1 slot) are alternatives, not additive: the local ceiling is 4 OR 1 depending on which
    profile is resident, never 5. Summing channels across Basalt aliases overstated capacity and was
    the wording that told the user "5 run at once locally" when 4 is the most the rig can do.

    Two other numbers are separate and were previously conflated:
      * `max_parallel_subagents` — how many children may be ASSIGNED at once.
      * concurrent execution — how many can actually run now, which is the resident profile's slots.
    Children beyond that queue; beyond the queue the router overflows to a free or paid alias.
    """
    aliases = settings.get("aliases") or []
    max_parallel = int(settings.get("max_parallel_subagents") or 0)

    local_aliases: list[dict[str, Any]] = []
    for t in aliases:
        provider = str(t.get("provider") or "")
        name = str(t.get("name") or "")
        if "basalt" in provider.lower() or name in ("qwen4", "swift", "qwen4x4", "swiftx1"):
            local_aliases.append({
                "alias": name,
                "channels": int(t.get("channels") or 0),
                "model": t.get("model"),
            })

    # Exclusive, so the ceiling is the LARGEST profile, not the sum.
    local_ceiling = max((t["channels"] for t in local_aliases), default=0)
    exclusive = len(local_aliases) > 1

    overflow = settings.get("free_alias_cap_overflow") or ""
    offline_aliases = settings.get("offline_role_aliases") or {}
    overflow_targets = sorted({str(v) for v in offline_aliases.values() if v})
    if overflow:
        overflow_targets = sorted(set(overflow_targets) | {overflow})

    return {
        "max_parallel_subagents": max_parallel,
        # Total slots IF every profile could be resident at once. Only meaningful when not exclusive.
        "local_slots": local_ceiling if exclusive else sum(t["channels"] for t in local_aliases),
        "local_aliases": local_aliases,
        # Basalt loads one pack at a time, so these aliases are alternatives.
        "local_exclusive": exclusive,
        "local_ceiling": local_ceiling,
        "queues_beyond_slots": max(0, max_parallel - local_ceiling),
        "overflow_targets": overflow_targets,
        "default_alias": settings.get("default_alias"),
        # Stated explicitly so the UI never has to infer it: the two local aliases are ALTERNATIVES.
        # Dispatch must not target both, and each one's escalation must skip the other.
        "exclusive_aliases": ([t["alias"] for t in local_aliases] if exclusive else []),
        # MEASURED, not assumed: this engine DOES swap profiles on demand. Alternating requests
        # between the two models returned HTTP 200 every time, at ~20-25s per swap (24.8 / 19.9 /
        # 24.5s over three round trips). So the constraint is not "never both" — it is that only one
        # profile is RESIDENT, and alternating any of them keeps paying the reload.
        "exclusive_rule": (
            "Basalt holds one profile at a time: "
            + " OR ".join(f"{t['alias']} ({t['channels']})" for t in local_aliases)
            + ". It swaps on demand (~20-25s per switch), so mixing them wastes that on every "
            "alternation. Flint and Beam are separate providers and run in parallel freely."
        ) if exclusive else "",
    }


def _budget_day_key(when: float | None = None) -> str:
    """Day key, matching store._day_key() exactly — the LOCAL calendar day.

    This used to compute a UTC day (`time.gmtime`), which stopped matching the moment store.py moved
    the per-day counter to local midnight. A second implementation is a second chance to disagree,
    and these two disagreed silently: the store booked usage into the user's today while the view
    looked it up under a different date and reported 0 used / full allowance.
    """
    stamp = (dt.datetime.fromtimestamp(when, dt.timezone.utc) if when is not None
             else dt.datetime.now(dt.timezone.utc))
    # astimezone() with no argument converts to the host's local zone, same rule store._local_tz uses.
    return stamp.astimezone().strftime("%Y-%m-%d")


def _budget_day_start_ts(when: float | None = None) -> float | None:
    """Epoch seconds of LOCAL midnight for the day key `_budget_day_key()` names.

    `_budget_day_key()` returns a LOCAL calendar date. Re-tagging that string as UTC
    (`.replace(tzinfo=timezone.utc)`) sets the cutoff 7h off in PST: the window then ends at 07:00
    local, so the view can count yesterday's requests and miss today's. The cutoff must be the real
    local-midnight instant, which is what the operator's "reset every night at midnight" means and
    what the store books usage against.

    Returns None when the key cannot be parsed, so callers fall back to their previous window.
    """
    try:
        key = _budget_day_key(when)
        naive = datetime.strptime(key, "%Y-%m-%d")
    except (TypeError, ValueError):
        return None
    # Attach local tz on a NAIVE value: that is midnight in the operator's zone, correctly resolved
    # through DST, rather than midnight UTC relabelled.
    return naive.astimezone().timestamp()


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




def _api_requests_per_alias(settings: Mapping[str, Any]) -> dict[str, int]:
    """Real provider request counts per alias, from telemetry — not dispatches.

    THE CAP COUNTS API REQUESTS, NOT TASKS. `reserve_alias_slot` increments once per dispatch, so
    eleven flint dispatches recorded eleven. The provider charged 242 for those same children: a
    child that greps, reads and retries issues a request per tool turn. Counting dispatches against
    a request cap under-reports by an order of magnitude, so the alias looks idle right up until it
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
    # A alias capped PER DAY must be counted from midnight, not from the billing cycle: measuring a
    # day's allowance against a month of requests would show it permanently exhausted.
    periods = dict(settings.get("free_alias_cap_period") or {})
    day_start = _budget_day_start_ts()
    start = cycle_start
    # Map each alias to every model id it has ever served, so a renamed or requantised alias is not
    # undercounted for the history it already spent.
    alias_models: dict[str, set[str]] = {}
    for alias_cfg in (settings.get("aliases") or []):
        name = str(alias_cfg.get("name") or "")
        model = str(alias_cfg.get("model") or "")
        if name and model:
            alias_models.setdefault(name, set()).add(model)
    out: dict[str, int] = {}
    for alias, models in alias_models.items():
        if str(periods.get(alias, "month")).lower() == "day" and day_start is not None:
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
            out[alias] = n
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
#: settings.DEFAULT_FREE_ALIAS_CAP_PERIOD; the settings value always wins.
_DEFAULT_CAP_PERIOD: dict[str, str] = {"flint": "day", "beam": "day", "solar": "month"}


def _alias_used_now(budget: Mapping[str, Any], settings: Mapping[str, Any]) -> dict[str, int]:
    """Requests used in each capped alias's CURRENT window, honouring that alias's own period.

    flint and beam are 1000 requests PER DAY; solar is monthly. Reading every alias out of the monthly
    bucket made a daily cap look like a month's budget — the dashboard could show flint at 25% while
    it was in fact 25% of the way through one DAY's allowance.
    """
    periods = {str(k): str(v) for k, v in
               (settings.get("free_alias_cap_period") or _DEFAULT_CAP_PERIOD).items()}
    configured = settings.get("free_alias_cap_period")
    if isinstance(configured, Mapping):
        periods.update({str(k): str(v).lower() for k, v in configured.items()})
    daily = budget.get("alias_requests_day")
    daily = dict(daily) if isinstance(daily, Mapping) else {}
    monthly = budget.get("alias_requests_month")
    monthly = dict(monthly) if isinstance(monthly, Mapping) else {}
    dk = _budget_day_key()
    mk = _month_key()
    out: dict[str, int] = {}
    for alias in (settings.get("free_alias_monthly_cap") or {}):
        period = periods.get(alias, "month")
        bucket = daily.get(dk) if str(period).lower() == "day" else monthly.get(mk)
        bucket = dict(bucket) if isinstance(bucket, Mapping) else {}
        try:
            out[alias] = int(bucket.get(alias, 0) or 0)
        except (TypeError, ValueError):
            out[alias] = 0
    return out


def _budget_view(budget: Mapping[str, Any], settings: Mapping[str, Any],
                 ledger: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    month = _month_key()
    used_map = _alias_used_now(budget, settings)
    caps = settings.get("free_alias_monthly_cap") or {}
    reset_day = int(settings.get("billing_reset_day") or BILLING_RESET_DAY)
    cycle_start_iso, _ = _cycle_start(reset_day=reset_day)
    # Cycle start as epoch, so the ledger can be filtered against it.
    try:
        cycle_start_ts = datetime.strptime(cycle_start_iso, "%Y-%m-%d").replace(
            tzinfo=timezone.utc).timestamp()
    except ValueError:
        cycle_start_ts = 0.0

    # Count dispatches this alias made WITHIN the current billing cycle, straight from the ledger.
    # The previous version used the lifetime dispatch total, which could never fall back to zero —
    # so a provider reset on the 4th left every alias permanently showing its all-time usage, and the
    # cap could never recover. Counting the cycle is what the provider actually enforces.
    # Daily-capped aliases (flint, beam) are counted from midnight; the billing cycle would credit a
    # whole month's dispatches to a single day's allowance.
    periods_map = dict(settings.get("free_alias_cap_period") or {})
    _ds = _budget_day_start_ts()
    day_start_ts = _ds if _ds is not None else cycle_start_ts
    cycle_counts: dict[str, int] = {}
    for ev in ledger:
        if ev.get("event") != "route":
            continue
        ts = _to_epoch(ev.get("ts"))
        if ts is None:
            continue
        alias_name = str(_event_alias(ev) or "")
        cutoff = (day_start_ts if str(periods_map.get(alias_name, "month")).lower() == "day"
                  else cycle_start_ts)
        if ts < cutoff:
            continue
        cycle_counts[alias_name] = cycle_counts.get(alias_name, 0) + 1

    aliases = []
    # The provider bills REQUESTS, and telemetry has one row per call. The reservation counter and
    # the ledger both count DISPATCHES, so 11 flint dispatches read as 11 while the provider charged
    # 242 for the same children. Take the largest of the three: telemetry is the honest numerator,
    # the others survive a pruned telemetry file and cover dispatches whose rows have not landed.
    api_requests = _api_requests_per_alias(settings)
    for alias, cap in sorted(caps.items()):
        cap = int(cap or 0)
        reserved = int(used_map.get(alias, 0) or 0)
        from_ledger = int(cycle_counts.get(alias, 0) or 0)
        from_api = int(api_requests.get(alias, 0) or 0)
        used = max(reserved, from_ledger, from_api)
        # R18: a denominator of 0 must NEVER render as a ratio. An uncapped alias carries
        # `cap: None` + `capped: False` + a human `display` string, so no renderer can produce N/0.
        cap_value = cap if cap else None
        aliases.append({
            "alias": alias,
            "used": used,
            "cap": cap_value,
            "capped": bool(cap_value),
            "display": (f"{used}/{cap_value}" if cap_value else f"{used} used · no cap"),
            "pct": round((used / cap_value) * 100.0, 1) if cap_value else 0.0,
            "exhausted": bool(cap_value and used >= cap_value),
            "cycle_start": cycle_start_iso,
            # R25: the real dispatch total is always carried, even pre-cap.
            "dispatched": from_ledger,
            "dispatches": from_ledger,
            "api_requests": from_api,
            # Which basis won, so a number that looks wrong can be traced to its source.
            "counted_from": ("api_requests" if used == from_api else
                             "ledger" if used == from_ledger else "reservations"),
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
    for alias_cfg in (settings.get("aliases") or []):
        cls = str(alias_cfg.get("billing") or "")
        if cls not in ("metered", "plan"):
            continue
        # Paid usage is reported per cycle too — same reason as the free aliases: a lifetime figure
        # never falls back after a reset and would show a permanently "overspent" allowance.
        used = int(cycle_counts.get(str(alias_cfg.get("name")), 0) or 0)
        paid_allowances.append({
            "alias": str(alias_cfg.get("name")),
            "billing": cls,
            "unit": str(alias_cfg.get("allowance_unit") or ("usd" if cls == "metered" else "plan")),
            "monthly_cap": alias_cfg.get("monthly_allowance"),
            "weekly_cap": alias_cfg.get("weekly_allowance"),
            "window_5h_cap": alias_cfg.get("window_5h_allowance"),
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
        "aliases": aliases,
        "paid_allowances": paid_allowances,
        "command_code": command_code,
        "codex": codex_allowance(),
        "overflow_alias": settings.get("free_alias_cap_overflow"),
        "overflow_events": overflow_events,
        # Counts only. There is NO budget cap key any more (a plugin-side cap silently downgraded
        # the judge), so the payload does not offer the page a knob it cannot honour.
        "sol_today": int(daily.get(today, 0) or 0),
        "sol_week": int(weekly.get(week, 0) or 0),
        "sol_total": int(budget.get("total") or 0),
        "dispatches_by_alias": budget.get("alias_requests") or {},
    }


def _health(settings: Mapping[str, Any], budget: Mapping[str, Any],
            ledger: list[dict[str, Any]], state: Mapping[str, Any],
            loaded_models: list[str] | None = None) -> dict[str, Any]:
    """Invariant checks. Each is a claim that MUST hold; a failure is a real defect, not a metric."""
    ladder = [str(t).lower() for t in (settings.get("escalation_ladder") or DEFAULT_LADDER)]
    caps = settings.get("free_alias_monthly_cap") or {}
    checks: list[dict[str, Any]] = []

    def add(check_id: str, label: str, ok: bool, detail: str,
            advisory: bool = False, why: str = "", fix: str = "",
            action: dict[str, Any] | None = None, unverified: bool = False) -> None:
        """Record one invariant under ONE outcome vocabulary: demonstrated / contradicted / unverified.

        The verdict is an explicit field so no consumer has to infer it from a pair of booleans:

        * ``ok: true``        -> ``verdict: "demonstrated"`` (the claim was examined and held)
        * ``ok: false``       -> ``verdict: "contradicted"`` (examined and failed)
        * ``unverified: true`` -> ``verdict: "unverified"`` with ``ok: null`` — the data needed to
          judge the claim was absent (legacy rows with no ids, an unreachable catalogue), so the
          check neither passed nor was contradicted.

        ``advisory`` is a SEPARATE boolean describing the CHECK, not a fourth outcome: an advisory
        check still gets demonstrated/contradicted/unverified, and the flag only decides whether a
        contradiction BLOCKS health. Folding "advisory" into the verdict (as the old code did) lost
        the contradiction from the totals entirely — an advisory failure simply vanished.

        ``why`` explains the consequence in plain language and ``fix`` says what to do about it.
        Both only render when the check is not green, so a passing panel stays terse. ``action``
        names a remediation the UI can offer as a button: {"kind": "<id>", "payload": {...}}.
        """
        if unverified:
            verdict = "unverified"
            ok_value: bool | None = None
        elif ok:
            verdict = "demonstrated"
            ok_value = True
        else:
            verdict = "contradicted"
            ok_value = False
        blocking = verdict == "contradicted" and not advisory
        checks.append({
            "id": check_id, "label": label, "ok": ok_value,
            "verdict": verdict,
            "detail": detail,
            # Advisory is independent of the outcome and never softens a DEMONSTRATION; it only
            # says this contradiction is reported, not blocking.
            "advisory": bool(advisory),
            "blocking": blocking,
            "why": why, "fix": fix, "action": action,
        })

    # 1. Every routed alias is a CONFIGURED alias. Checking against the escalation ladder was too
    #    strict: an operator may add a alias that is not on the ladder (a vision-capable local
    #    alias, a specialist route), and flagging those as defects produced a false failure.
    #
    #    LEGACY names are mapped first. The ladder renamed `local` (the 65k Swift slot) into
    #    `qwen4`, and `deep` was a mislabelled duplicate of it; those names persist in historical
    #    ledger rows and are a vocabulary change, not an invariant failure.
    known = {str(t.get("name")).lower() for t in (settings.get("aliases") or []) if t.get("name")}
    known |= set(ladder)
    known |= {""}

    def _canonical_alias(raw: Any) -> str:
        name = str(raw or "").lower()
        return LEGACY_ALIAS_NAMES.get(name, name)

    unknown = sorted({
        str(_event_alias(ev)) for ev in ledger
        if ev.get("event") == "route" and _canonical_alias(_event_alias(ev)) not in known
    })
    add("alias_in_ladder", "Every routed alias is a configured alias",
        not unknown, ("unexpected: " + ", ".join(unknown)) if unknown else "all dispatches on known aliases",
        why=("Traffic went to a alias this config does not define, so the routing decision that sent "
             "it there is not reproducible from the current settings."),
        fix=("Either the config lost a alias (check for a revert) or a stale ledger row names a "
             "retired one. Compare the Route table's aliases against the Config ladder."))

    # 2. No image task on a text-only alias.
    text_only = {
        str(t.get("name")) for t in (settings.get("aliases") or [])
        if t.get("name") and not (
            t.get("trust_supports_vision")
            if t.get("trust_supports_vision") is not None
            else t.get("supports_vision", False)
        )
    }
    leaked = [
        f"{ev.get('alias')}/{ev.get('model')}" for ev in ledger
        if ev.get("event") == "route" and ev.get("vision_required")
        and str(_event_alias(ev)) in text_only
    ]
    add("vision_not_on_text_only", "No image task dispatched to a text-only alias",
        not leaked, ("leaked: " + ", ".join(leaked[:3])) if leaked else "none observed",
        why=("An image was sent to a model that cannot read it, so the child received no image and "
             "answered without the visual context it was given."),
        fix=("A vision-reroute guard failed. Check each alias entry's `supports_vision` claim and its "
             "`category`: a vision task moves toward a category whose alias declares the capability."))

    # 3. Reservations never exceed the cap, measured over each alias's OWN window.
    used_map = _alias_used_now(budget, settings)
    over = [
        f"{alias} {int(used_map.get(alias, 0) or 0)}/{cap}"
        for alias, cap in caps.items() if cap and int(used_map.get(alias, 0) or 0) > int(cap)
    ]
    add("quota_not_overshot", "Reservations stay within each alias's cap window",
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
        fix="Historical. Going forward, call judge_check and get verdict='release' before committing.")

    # 5. The ledger is being written at all.
    add("ledger_present", "Ledger has records (the plugin is loaded and routing)",
        bool(ledger), f"{len(ledger)} event(s)" if ledger else "no ledger.jsonl records found",
        why=("An empty ledger means the plugin has never recorded a routing decision: it is either "
             "not loaded, disabled, or unable to write."),
        fix="Confirm orchestrate mode is ON (/orchestrate on) and that the data directory is writable.")

    # 6. Caps are configured for the free aliases — an absent cap means UNMETERED.
    free_aliases = [t for t in ladder if t in {"flint", "beam"}]
    unmetered = [t for t in free_aliases if not caps.get(t)]
    add("free_aliases_metered", "Free aliases have a monthly cap configured",
        not unmetered,
        ("unmetered: " + ", ".join(unmetered)) if unmetered else "all free aliases capped",
        why=("An uncapped free alias can run past the provider's monthly allowance and start failing "
             "mid-session instead of overflowing to a alias you chose."),
        fix="Set a cap for the alias on the Config tab.",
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

    # 8. Every configured alias names a model. A alias with no model routes nowhere.
    modelless = [
        str(t.get("name")) for t in (settings.get("aliases") or [])
        if t.get("name") and not t.get("model")
    ]
    add("aliases_have_models", "Every configured alias names a model",
        not modelless, ("missing model: " + ", ".join(modelless)) if modelless else "all named",
        why="A alias with no model has nothing to route to, so any task assigned to it fails at dispatch.",
        fix="Add the model id to that alias in config.yaml. Editable settings cover caps and routes, "
            "not alias definitions — this one needs a file edit.")

    # 9. Every role's intended alias exists in this config. A role pointing at a retired alias would
    #    fall back silently — correct at dispatch, but the config is wrong and should say so.
    configured = {str(t.get("name")) for t in (settings.get("aliases") or []) if t.get("name")}
    dangling = sorted({
        f"{role}->{alias}"
        for mapping in (settings.get("role_default_aliases") or {},
                        settings.get("offline_role_aliases") or {})
        for role, alias in mapping.items()
        if alias and str(alias) not in configured
    })
    add("roles_resolve", "Every role maps to a configured alias",
        (not dangling) or not configured,
        ("dangling: " + ", ".join(dangling)) if dangling
        else ("all resolve" if configured else "no aliases configured — not checked"),
        why=("A role points at a alias this config does not define. Dispatch falls back to the default "
             "alias, so the role silently stops getting the model you intended for it."),
        fix="Point the role at a configured alias. role_default_aliases and offline_role_aliases are both "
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

    # 11. Dispatch <-> stop pairing BY EXACT ID. A child that started a turn and never reported
    #     back means work (and cost) may be lost. The old check subtracted two LIFETIME TOTALS
    #     (`route rows - stop rows - acknowledged`), which reported phantom gaps: acts on both
    #     sides that never shared an id, children still in flight, and stops belonging to nothing.
    #     The join now lives in `telemetry/dispatch_pairing.py` and is shared with the remedy, so
    #     the number on screen and the number the button closes are the same number.
    routed_n = sum(1 for ev in ledger if ev.get("event") == "route")
    pairing = _pairing_module().pair_dispatches(ledger)
    pairing_row = _pairing_module().health_row(pairing)
    open_lost = int(pairing.get("open_lost") or 0)
    open_lost_ids = [str(x) for x in (pairing.get("open_lost_ids") or []) if str(x).strip()]
    add("dispatch_matches_stop", pairing_row["label"], pairing_row["ok"], pairing_row["detail"],
        advisory=pairing_row["advisory"],
        # Legacy rows carry no ids, so the pairing could not judge anything. That is an UNVERIFIED
        # outcome, not a contradiction: the check neither passed nor found a defect, and it offers
        # no remedy because there is no dispatch it could name.
        unverified=not bool(pairing.get("judged")),
        why=("A child was dispatched but never reported back. Its work may be lost, and any cost it "
             "incurred is uncounted — this is also how a delegated task can silently vanish. A stop "
             "with no dispatch is reported too: it belongs to nothing, so counting it as a "
             "completion would hide the loss."),
        fix=("Usually a child that was killed mid-run, or a completion event that never reached the "
             "parent. Check the session that dispatched it. If the work is genuinely gone, the button "
             "records the reconciliation so the gap is acknowledged rather than silently retried. "
             "Rows written before ids existed cannot be paired at all, so they are reported as not "
             "judged rather than as failures."),
        # The button acknowledges the EXACT dispatches shown, by id. Offering it on an orphan stop
        # (or on legacy rows with no ids) produced a button that reported "nothing to do" — a
        # control that cannot close the row it is attached to. A count alone is not enough: the
        # write revalidates each id, so a stale action cannot retire a newer loss.
        action=({"kind": "reconcile_silent_dispatch",
                 "payload": {"dispatch_ids": open_lost_ids, "count": open_lost}}
                if open_lost else None))

    # 12. Route events name their alias and model. Missing values make every table row '?'.
    vague = [
        ev for ev in ledger
        if ev.get("event") == "route"
        and (not _event_alias(ev) or ev.get("model") in (None, "", "?"))
    ]
    add("routes_fully_described", "Route events record their alias and model",
        not vague, (f"{len(vague)} route event(s) missing alias or model")
        if vague else "all described",
        why="A route event without a alias or model cannot be attributed, so every table shows it as '?'.",
        fix="Historical rows written by an older build. New dispatches record both; nothing to fix.")

    # 13. Monthly counters are only meaningful if they can advance. A alias with dispatches and a
    #     zero counter means reserve_alias_slot is not being reached.
    #
    #     The comparison must be LIFETIME vs LIFETIME. It used to compare a lifetime count against
    #     today's bucket, so on every new day (before any dispatch) an alias that had ever been used
    #     reported "stalled" — a warning that fired on a perfectly healthy counter and taught the
    #     operator to ignore the check. Today's window is the one that legitimately starts at zero.
    lifetime = budget.get("alias_requests") or {}
    now_used = _alias_used_now(budget, settings)
    # Each capped alias is judged in its own active window: flint/beam are per day and solar
    # per month, and `_alias_used_now` already reads each alias from the bucket of ITS OWN
    # period. The previous code disabled the check for EVERY alias when any period was
    # daily, which is how a healthy daily-capped alias got skipped.
    stalled = sorted(
        t for t in (settings.get("free_alias_monthly_cap") or {})
        if int(lifetime.get(t, 0) or 0) > 0 and now_used.get(t, 0) == 0
    )
    add("cap_counter_advancing", "Cap counters advance with dispatch",
        not stalled,
        ("stalled for: " + ", ".join(stalled)) if stalled
        else ("counters moving" if settings.get("free_alias_monthly_cap") else "no caps configured"),
        advisory=routed_n < 20,
        why=("A alias has dispatches recorded but a zero monthly counter, so the cap reports far more "
             "headroom than you actually have and will not stop before the provider does."),
        fix=("The reservation path was not reached for those dispatches (pre-cap or a failed "
             "reserve). The cap now counts total dispatches, so new traffic self-corrects."))

    # 13b. Billing classes must be explicit and known. A alias silently defaulting to "free" when it
    #      actually bills is the failure that made paid usage look free in every report.
    known_classes = set(BILLING_CLASSES)
    bad_billing = [
        f"{t.get('name')}:{t.get('billing') or 'unset'}"
        for t in (settings.get("aliases") or [])
        if str(t.get("billing") or "unmetered").strip().lower() not in known_classes
    ]
    add("billing_classes_valid", "Every alias declares a known billing class",
        not bad_billing,
        ("unknown: " + ", ".join(bad_billing)) if bad_billing else "all declared",
        why=("An unknown or missing billing class is treated as free, so metered or plan usage is "
             "reported as costing nothing — the exact error that made paid work look free."),
        fix="Set `billing` to unmetered, request_cap, usage_cap, metered or plan. unmetered = no "
            "provider allowance at all (local); request_cap = a fixed request quota; usage_cap = a "
            "token/usage quota; metered = billed in money; plan = a subscription entitlement with no "
            "monetary value.",
        action={"kind": "goto", "payload": {"view": "config"}})

    # 13b-2. No alias may point at a retired profile. Matched as WHOLE alias names: the legitimate
    #        a legitimate alias contains a `-np`-like segment, and a substring ban took out the alias we
    #        actually run.
    banned_hits = [
        f"{t.get('name')}:{t.get('model')}"
        for t in (settings.get("aliases") or [])
        if str(t.get("model") or "").strip().lower() in BANNED_ALIASES_FOR_DASHBOARD
    ]
    add("no_banned_local_profiles", "No alias targets a retired Basalt profile",
        not banned_hits,
        ("targets: " + ", ".join(banned_hits)) if banned_hits
        else "no np>=1 profiles referenced",
        why=("np>=1 profiles are the retired multi-slot experiments. A model alias pointing at one "
             "requests a profile the rig no longer runs, so those dispatches fail instead of "
             "falling back."),
        fix="Point the model alias at a live profile — check /v1/models.",
        action={"kind": "goto", "payload": {"view": "config"}})

    # 13b-3. The two Basalt aliases must never be advertised as concurrently runnable. They are ONE
    #        profile at a time: qwen4 OR swift. Reporting 4+1=5 invented capacity the hardware cannot
    #        provide, and a batch mixing them deadlocks on the KV pool.
    local_aliases = [t for t in (settings.get("aliases") or [])
                   if "basalt" in str(t.get("provider") or "").lower()]
    slot_list = [int(t.get("channels") or 0) for t in local_aliases]
    # What must be TRUE is that the capacity view reports the CEILING, not the sum. Declaring two
    # Basalt aliases is correct and expected (they are alternatives); the failure mode is a panel that
    # adds them and advertises 4+1=5 concurrent slots, which the rig cannot deliver. So compare the
    # view's own reported capacity against the two candidate answers.
    capacity_sum = sum(slot_list)
    capacity_ceiling = max(slot_list, default=0)
    reported = _capacity_view(settings).get("local_slots")
    exclusive_ok = (len(slot_list) <= 1
                    or reported == capacity_ceiling
                    or reported != capacity_sum)
    add("local_aliases_are_exclusive", "Local aliases are alternatives, not additive",
        exclusive_ok,
        ("one profile resident at a time — ceilings " +
         " / ".join(f"{t.get('name')}={int(t.get('channels') or 0)}" for t in local_aliases)
         if len(slot_list) > 1 else "single local alias"),
        why=("Both Basalt aliases load the same engine and only one model pack is resident at a time. "
             "A dispatch to the non-resident model DOES swap it in, measured at ~20-25s per switch, "
             "so mixing them is expensive rather than impossible: every alternation pays a reload."),
        fix="Do not alternate qwen4 and swift in one batch; a reload per switch costs more than the "
            "work. Flint may run in parallel.")

    # 13c. A alias's declared model must be one the provider actually serves. This is the failure that
    #      killed three subagents in 1.4s: config said qwen4-...-np8-512k while Basalt offered
    #      ...-np4-512k, so every local dispatch 404'd before it could do any work.
    #
    #      Compare the RESOLVED id, not the configured one. Routing resolves a Basalt alias against
    #      the live catalogue (`_resolve_for_display` shares `resolve_model`), so a re-provision
    #      (`...-256k` -> `...-512k`) dispatches fine. Judging the raw configured value made this
    #      check fire on a host where every route worked — measured: configured `qwen4-35b-a3b-256k`
    #      reported "not served" while the router was correctly dispatching `qwen4-35b-a3b-512k`.
    #      A health check that cries wolf on a healthy host trains the operator to ignore it.
    declared_models = []
    for row in (settings.get("aliases") or []):
        if not row.get("model"):
            continue
        name = str(row.get("name"))
        resolved, source = _resolve_for_display(settings, name)
        declared_models.append((name, resolved, str(row.get("provider") or ""),
                                 str(row.get("model") or ""), source))
    served = settings.get("served_models") or []
    missing_models = [
        f"{name}:{model}" for name, model, prov, _cfg, _src in declared_models
        if "basalt" in prov.lower() and served and model not in served
    ]
    # Report re-provisioned aliases separately: they are HEALTHY (the router self-corrects) but the
    # stored config is behind the endpoint, which is worth saying rather than hiding.
    reprovisioned = [
        f"{name}: {cfg} -> {model}" for name, model, prov, cfg, src in declared_models
        if "basalt" in prov.lower() and src == "endpoint" and cfg and cfg != model
    ]
    add("local_models_served", "Declared local models exist on the Basalt server",
        not missing_models,
        ("not served: " + ", ".join(missing_models)) if missing_models
        else ((f"{len([m for _, m, p, _c, _s in declared_models if 'basalt' in p.lower()])} "
               "local model(s) verified")
              + (f"; endpoint superseded stored ids ({'; '.join(reprovisioned)})"
                 if reprovisioned else "")
              if served else "Basalt not reachable — not checked"),
        advisory=not served,
        # No catalogue means the claim was never examined: unverified, not contradicted.
        unverified=not served,
        why=("A alias pointing at a model id the server does not offer fails every dispatch assigned to "
             "it, immediately and with a 404, before the child does any work."),
        fix="Update the alias's model to one the server serves. Check /v1/models on the Basalt host.")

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
        # The loaded list was unavailable, so residency was never examined.
        unverified=not loaded_models,
        why=("A retired alias carries its own engine geometry, so loading one does not just fail "
             "that request — it reconfigures the server. np8-65k re-provisions it to 8 slots at "
             "65k, and the 1-slot 262k profiles then return HTTP 500 'the KV pool has no room' "
             "until a request for a live profile swaps it back."),
        fix="Request one of the live profiles (qwen4/swift) to swap the engine back, and do not "
            "call a retired alias.")

    # 14a. Every alias named in the escalation ladder must still exist. The ladder is walked when a
    #      task fails, so a retired name there means the retry targets a alias that cannot route.
    ladder_names = [str(t).lower() for t in (settings.get("escalation_ladder") or [])]
    ladder_known = {c.lower() for c in configured} | set(LEGACY_ALIAS_NAMES)
    ladder_stale = [t for t in ladder_names if t and t not in ladder_known]
    add("ladder_aliases_exist", "Escalation ladder names only configured aliases",
        (not ladder_stale) or not configured,
        ("retired alias(s) in ladder: " + ", ".join(ladder_stale)) if ladder_stale
        else (f"{len(ladder_names)} rungs resolve" if ladder_names else "no ladder configured"),
        why=("A failed task escalates by walking this list. A retired name means the retry targets a "
             "alias that cannot route, so the escalation fails instead of recovering the task."),
        fix="Remove the retired alias from the ladder, or re-add it as a configured alias.",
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

    disabled = [str(x) for x in (settings.get("disabled_aliases") or []) if str(x).strip()]
    add("disabled_routes", "Disabled routes are declared, not defects",
        True,
        (f"disabled: {', '.join(disabled)}") if disabled else "none disabled",
        advisory=True,
        why=("These aliases are switched off on the Config page and are skipped by delegation, "
             "so effective capacity is lower than the model list."),
        fix="Re-enable a route on the Config page if you need the capacity back.")

    # TOTALS, per VERDICT. Every contradiction counts as a contradiction, advisory or not — an
    # advisory contradiction is still a claim that failed to hold, and dropping it from the summary
    # (the old `verdict: "advisory"` did exactly that) hid real failures. What `advisory` changes is
    # BLOCKING: only a non-advisory contradiction turns the board amber or red. `ok: null`
    # (unverified) is counted in neither `contradicted` nor `demonstrated`.
    verdict_totals = Counter(str(c.get("verdict") or "") for c in checks)
    demonstrated_n = verdict_totals.get("demonstrated", 0)
    contradicted_n = verdict_totals.get("contradicted", 0)
    unverified_n = verdict_totals.get("unverified", 0)
    blocking_n = sum(1 for c in checks if c.get("blocking"))
    advisory_contradicted_n = contradicted_n - blocking_n
    return {
        "checks": checks,
        # The three outcomes, counted. `passed` and `failed` are kept as the historical names
        # consumers already read: passed == demonstrated, failed == BLOCKING contradictions.
        "verdict_totals": {
            "demonstrated": demonstrated_n,
            "contradicted": contradicted_n,
            "unverified": unverified_n,
        },
        "demonstrated": demonstrated_n,
        "passed": demonstrated_n,
        "contradicted": contradicted_n,
        "advisory_contradictions": advisory_contradicted_n,
        "blocking_contradictions": blocking_n,
        "failed": blocking_n,
        "unverified": unverified_n,
        "ok": blocking_n == 0,
        "status": "ok" if not blocking_n else ("warn" if blocking_n <= 2 else "fail"),
    }


# R19 decision: the compaction model ("glyph"/stealth/glyph-cluster:free) is an AUXILIARY
#: (single-shot) route, NOT a routable alias. It is therefore intentionally absent from the alias
#: list and the Routes table; it lives in `auxiliary.compression` and is edited through the SAME
#: `aux_chain` entry the routing grid writes (the separate `compression_model` knob was removed).
#: The overview names it under `aux_routes`, never as a dispatch alias, so
#: every view agrees. Do not "restore" it to the alias ladder.
#:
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
    ("judge_sol", "Judge", "Release gate: single-shot judge_plan / judge_check."),
    ("judge_fallback", "Judge (fallback)", "Release gate when the configured judge is unavailable."),
    ("vision", "Vision", "Image understanding for the auxiliary alias."),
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

    These need to be VISIBLE: a free alias that silently disappears from rotation looks like a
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
                telemetry_rows: Iterable[Mapping[str, Any]] = (),
                settings: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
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
    # Chain resolution. The HOST routes from `auxiliary.<task>.{provider, model}`; when the config
    # also carries an `aux_chain` for the task, THAT is the intent and the first ENABLED hop is the
    # alias in force. Resolving here keeps the panel honest even if the pair was hand-edited, and a
    # disabled hop is skipped rather than shown as the route.
    _alias_rows = {str(a.get("name")): a for a in (settings.get("aliases") or [])
                   if isinstance(a, Mapping)} if settings else {}
    _chains = {t: _chain_hops(h) for t, h in ((settings.get("aux_chain") or {}).items())} if settings else {}
    _disabled = {str(x) for x in (settings.get("disabled_aliases") or [])} if settings else set()
    for task, label, purpose in AUX_ROUTES:
        block = dict(cfg.get(task) or cfg.get(
            next((k for k, v in _AUX_RENAMES.items() if v == task), ""), {}) or {})
        provider = str(block.get("provider") or "")
        model = str(block.get("model") or "")
        chain = _chains.get(task) or []
        resolved_alias = ""
        if chain:
            # Prefer the first ENABLED hop; fall back to the head so a wholly disabled chain still
            # names what was asked for instead of rendering the row blank.
            resolved_alias = _first_enabled(chain, _disabled) or chain[0]
            row = _alias_rows.get(resolved_alias) or {}
            if row.get("provider") and row.get("model"):
                provider = str(row["provider"])
                model = str(row["model"])
        if task == "judge_sol":
            # The judge is chosen by `judge_alias`, which the call path passes explicitly and which
            # overrides this task's stored pair. Report the alias actually in force so this row
            # cannot claim "Sol" on a judge pointed somewhere else.
            wanted = str((settings or {}).get("judge_alias") or "").strip()
            if wanted:
                judge_row = _alias_rows.get(wanted) or {}
                if judge_row.get("provider") and judge_row.get("model"):
                    provider = str(judge_row["provider"])
                    model = str(judge_row["model"])
                    resolved_alias = wanted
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
            # The chain AS STORED, and the alias that would actually serve it now.
            "chain": list(chain),
            "resolved_alias": resolved_alias or None,
            "effective_alias": _first_enabled(chain, _disabled) if chain else None,
        })
    return out


def _role_matrix(ledger: Iterable[Mapping[str, Any]],
                 settings: Mapping[str, Any],
                 basalt_online: bool | None = None) -> list[dict[str, Any]]:
    """Which alias actually served each agent role, and the intended one.

    The one-glance question for this plugin: is `scout` really on the cheap alias, or has something
    quietly promoted it? Modelled on Session Lens's "best evidence by task type" strip.

    The intent depends on whether Basalt is UP. Comparing every role against
    `offline_role_aliases` unconditionally marked `coder` as "not the configured alias" while Basalt was
    serving it — the online intent is `role_default_aliases` (qwen4), not the offline fallback (flint).
    `basalt_online=None` means the caller does not know, so one intent is picked and stated.
    """
    online_intent = settings.get("role_default_aliases") or {}
    offline_intent = settings.get("offline_role_aliases") or DEFAULT_OFFLINE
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
        alias = LEGACY_ALIAS_NAMES.get(str(_event_alias(ev) or "?").lower(),
                                     str(_event_alias(ev) or "?").lower())
        row = roles.setdefault(role, {
            "role": role, "aliases": Counter(), "tasks": 0, "reroutes": 0, "escalations": 0,
        })
        row["aliases"][alias] += 1
        row["tasks"] += 1
        # Keep the events so the verdict can be computed from DELIBERATE routing only.
        rows_by_role.setdefault(role, []).append(ev)
        if ev.get("basalt_offline_reroute"):
            row["reroutes"] += 1
        # A VISION REROUTE IS NOT A ROUTING MISMATCH. The task was sent to a text-only alias and the
        # image forced it elsewhere; that is the guard working, not the router disobeying. Counting
        # it made `coder` show amber for 3 events that were all correct behaviour.
        if ev.get("vision_rerouted"):
            row["vision_reroutes"] = row.get("vision_reroutes", 0) + 1
        if ev.get("task_escalated"):
            row["escalations"] += 1

    out = []
    for role, row in roles.items():
        top_alias, top_n = row["aliases"].most_common(1)[0]
        want = str(intended.get(role) or "").lower()
        # Which aliases a role genuinely CHOSE to use. A vision reroute or an offline fallback lands
        # the task somewhere else legitimately, so those events must not decide the verdict.
        deliberate = Counter()
        for ev in rows_by_role.get(role, []):
            if ev.get("vision_rerouted") or ev.get("basalt_offline_reroute") or ev.get("task_escalated"):
                continue
            deliberate[LEGACY_ALIAS_NAMES.get(str(_event_alias(ev) or "?").lower(),
                                             str(_event_alias(ev) or "?").lower())] += 1
        deliberate_top = deliberate.most_common(1)[0][0] if deliberate else None
        out.append({
            "role": role,
            "alias": top_alias,
            "alias_counts": dict(row["aliases"]),
            "tasks": row["tasks"],
            "reroutes": row["reroutes"],
            "escalations": row["escalations"],
            "intended_alias": want or None,
            "intent_state": intent_state,
            # The verdict uses the DELIBERATE alias: still a mismatch if the router chose an
            # unintended alias, not a mismatch when a guard moved the task and said so.
            "deliberate_alias": deliberate_top,
            "vision_reroutes": row.get("vision_reroutes", 0),
            # None when the role has no configured intent, so the UI shows no verdict rather than
            # a false "mismatch" for a role nobody wrote a rule for.
            "matches_intended": (
                (deliberate_top or top_alias) == want
            ) if want else None,
        })
    # The judge never routes a child, so add it explicitly from gate events. Without this the role
    # strip showed every worker but not the model that approves their releases. The name is the
    # configured `judge_alias`, so repointing the judge moves this row without a code change.
    _judge_alias = str(settings.get("judge_alias") or _default_judge_entry()["name"])
    gates = [ev for ev in ledger
             if ev.get("event") == "gate"
             and _event_judge(ev).lower() == _judge_alias.lower()]
    if gates:
        verdicts = Counter(str(ev.get("verdict") or "?") for ev in gates)
        out.append({
            "role": "judge",
            "alias": _judge_alias,
            "alias_counts": {_judge_alias: len(gates)},
            "tasks": len(gates),
            "reroutes": 0,
            "escalations": 0,
            "intended_alias": _judge_alias,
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

    # Explicitly the BLOCKING rows: `ok` is null for an unverified check, and `not ok` would have
    # drawn an error banner for a claim that was never examined.
    failed = [c for c in (health.get("checks") or []) if c.get("blocking")]
    if failed:
        alerts.append({
            "level": "error",
            "title": f"{len(failed)} {'invariant' if len(failed) == 1 else 'invariants'} failing",
            "detail": "; ".join(f"{c['label']} — {c['detail']}" for c in failed[:3]),
            "view": "health",
        })

    for alias in budget.get("aliases") or []:
        if alias.get("exhausted"):
            alerts.append({
                "level": "warn",
                "title": f"{alias['alias']} monthly allowance exhausted",
                "detail": f"{alias['used']}/{alias['cap']} used; new work overflows to "
                          f"{budget.get('overflow_alias') or 'refusal'}",
                "view": "budget",
            })
        elif alias.get("pct", 0) >= 80:
            alerts.append({
                "level": "warn",
                "title": f"{alias['alias']} at {alias['pct']}% of its monthly allowance",
                "detail": f"{alias['used']}/{alias['cap']} used, resets {budget.get('resets')}",
                "view": "budget",
            })

    if budget.get("overflow_events"):
        alerts.append({
            "level": "info",
            "title": (f"{budget['overflow_events']} "
                      f"{'dispatch' if budget['overflow_events'] == 1 else 'dispatches'} "
                      f"overflowed to a paid alias"),
            "detail": f"free-alias cap reached; overflow target {budget.get('overflow_alias') or 'none'}",
            "view": "budget",
        })

    misrouted = [r for r in routes if r.get("vision_reroutes")]
    if misrouted:
        alerts.append({
            "level": "info",
            "title": (f"{sum(r['vision_reroutes'] for r in misrouted)} "
                      f"image {'task' if sum(r['vision_reroutes'] for r in misrouted) == 1 else 'tasks'} "
                      f"rerouted for vision"),
            "detail": "the requested alias was text-only and the image was moved to a capable alias",
            "view": "routes",
        })

    disabled = [str(x) for x in (settings.get("disabled_aliases") or []) if str(x).strip()]
    if disabled:
        alerts.append({
            "level": "info",
            "title": f"{len(disabled)} route{'s' if len(disabled) != 1 else ''} disabled",
            "detail": ("disabled: " + ", ".join(disabled)
                       + " — excluded from delegation, so capacity is lower than the model list"),
            "view": "config",
        })

    return alerts


def _with_live_context(settings: Mapping[str, Any],
                       served_models: list[str] | None,
                       served_context: dict[str, int] | None,
                       served_parallel: dict[str, int] | None = None) -> dict[str, Any]:
    """Config payload where each alias carries the CONTEXT ITS ENDPOINT REPORTS.

    A stored per-alias `context_length` is a snapshot of a decision that changes whenever the engine
    is re-provisioned — measured here: config said 262,144 while the endpoint reported 524,288 for the
    same model, so every view was reporting half the real window. The endpoint is authoritative, so
    the live value wins and the stored one is kept only as the fallback.

    `context_source` says which one a reader is looking at. Without it a stale configured number and a
    live one are indistinguishable, which is the failure this replaces.
    """
    out = dict(settings)
    # The caller's probe result wins, but `read_settings()` now carries the live catalogue itself.
    # Falling straight to `[]` discarded it, so the Config view showed an empty picker — and posted
    # an empty list with every write — even though the endpoint had answered.
    effective_served = list(served_models) if served_models else list(settings.get("served_models") or [])
    out["served_models"] = effective_served
    live = dict(served_context or {})
    # Give the resolver the catalogue it needs. `read_settings()` carries the aliases but not the live
    # catalogue, so resolving against a bare copy silently fell back to config — the dashboard would
    # then show the stale id while dispatch used the fresh one.
    resolvable = {**dict(settings),
                  "served_models": effective_served,
                  "served_context": live}
    rows: list[dict[str, Any]] = []
    for alias in (settings.get("aliases") or []):
        if not isinstance(alias, Mapping):
            continue
        row = dict(alias)
        name = str(row.get("name") or "")
        configured = str(row.get("model") or "")
        # RESOLVE THE ID FIRST, then look up its window. Joining on the configured id means a
        # re-provision (256k -> 512k) leaves the dashboard showing the old id AND the old window while
        # dispatch already uses the new one — the exact drift this replaces.
        model, model_source = _resolve_for_display(resolvable, name)
        row["model"] = model
        if model != configured:
            row["configured_model"] = configured
        row["model_source"] = model_source
        tokens = live.get(model) or (live.get(configured) if model_source == "config" else None)
        if isinstance(tokens, int) and tokens > 0:
            row["context_live"] = tokens
            row["context_length"] = tokens
            row["context_source"] = "endpoint"
        else:
            row["context_live"] = None
            try:
                cfg_ctx = int(row.get("context_length") or 0)
            except (TypeError, ValueError):
                cfg_ctx = 0
            if cfg_ctx > 0:
                row["context_source"] = "config"
            else:
                row["context_length"] = None
                row["context_source"] = "unknown"
        # Parallel capacity: effective channels + provenance, mirroring context.
        try:
            from ..settings import OrchestrateSettings, load_settings

            ls = load_settings({"aliases": list(settings.get("aliases") or [])})
            if isinstance(settings.get("aliases"), list):
                ls.aliases = [dict(r) for r in settings["aliases"] if isinstance(r, Mapping)]
            ls.served_models = list(effective_served)
            ls.served_context = dict(live)
            sp = served_parallel if served_parallel is not None else settings.get("served_parallel")
            if isinstance(sp, Mapping):
                ls.served_parallel = dict(sp)
            eff_ch, ch_src = ls.effective_channels(name)
            row["channels"] = eff_ch
            row["channels_source"] = ch_src
            row["channels_live"] = ls.live_parallel_capacity(name)
        except Exception:
            row["channels_source"] = "config"
        rows.append(row)
    out["aliases"] = rows
    out["served_context"] = live
    return out


def _resolve_for_display(settings: Mapping[str, Any], alias: str) -> tuple[str, str]:
    """(model_id, source) using the SAME resolver the router uses.

    Shares `OrchestrateSettings.resolve_model` rather than re-implementing the rule, so the dashboard
    cannot drift from dispatch — the failure mode being that one says 512k and the other sends 256k.
    Falls back to the configured id if settings cannot be rebuilt (a partial payload must not crash).
    """
    for row in (settings.get("aliases") or []):
        if isinstance(row, Mapping) and str(row.get("name")) == alias:
            configured = str(row.get("model") or "")
            break
    else:
        configured = ""
    try:
        from ..settings import OrchestrateSettings, load_settings

        live_settings = load_settings({"aliases": list(settings.get("aliases") or [])})
        if isinstance(settings.get("aliases"), list):
            live_settings.aliases = [dict(r) for r in settings["aliases"] if isinstance(r, Mapping)]
        live_settings.served_models = list(settings.get("served_models") or [])
        live_settings.served_context = dict(settings.get("served_context") or {})
        if isinstance(live_settings, OrchestrateSettings):
            return live_settings.resolve_model(alias)
    except Exception:
        pass
    return configured, "config"


def overview(basalt_online: bool | None = None,
             served_models: list[str] | None = None,
             loaded_models: list[str] | None = None,
             served_context: dict[str, int] | None = None) -> dict[str, Any]:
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
    # The judge never emits a `route` event; its row is derived from gate calls so it is visible in
    # the same table as the workers, clearly marked as single-shot. The NAME comes from
    # `judge_alias`, so repointing or renaming the judge changes the row without a code change.
    _judge_alias = str(settings.get("judge_alias") or _default_judge_entry()["name"])
    judge_row = _sol_route_row(ledger, _judge_alias, settings)
    if judge_row is None and any(str(t.get("name")) == _judge_alias
                                 for t in (settings.get("aliases") or [])):
        # Configured but never called: still list it, at zero, so the table shows every route the
        # config declares rather than only the ones that happen to have traffic.
        judge_cfg = next(t for t in settings["aliases"] if str(t.get("name")) == _judge_alias)
        judge_row = {
            "alias": _judge_alias, "model": str(judge_cfg.get("model") or ""),
            "dispatches": 0, "reroutes": 0, "vision_reroutes": 0, "overflows": 0,
            "escalations": 0, "last_used": None, "top_label": "",
            "single_shot": True, "counted_from": "gate_calls", "has_traffic": False,
        }
    if judge_row is not None:
        # `has_traffic` is derived here rather than inside _route_rows, because the judge row is
        # appended after that function returns and would otherwise never be marked.
        judge_row["has_traffic"] = bool(judge_row.get("dispatches"))
        routes = routes + [judge_row]
    # Sol's row counts gate calls, not dispatches. Summing it in inflated the dispatch total and the
    # free/paid split by every judge call, so single-shot rows are excluded here and reported apart.
    total_dispatches = sum(r["dispatches"] for r in routes if not r.get("single_shot"))
    total_judge_calls = sum(r["dispatches"] for r in routes if r.get("single_shot"))
    alias_totals = Counter()
    for r in routes:
        alias_totals[r["alias"]] += r["dispatches"]

    # THREE-way split by billing class. Collapsing "metered" (Command Code, real money against a
    # monthly allowance) with "plan" (Codex Plus entitlement, no monetary value) reported plan usage
    # as if it were spend, and reported both as if they were free before this.
    billing_by_alias: dict[str, str] = {}
    for t in (settings.get("aliases") or []):
        name = str(t.get("name"))
        billing_by_alias[name] = normalize_billing(
            t.get("billing"))
    billing_by_alias.setdefault(_judge_alias, "plan")

    _single_shot_names = {
        str(t.get("name")) for t in (settings.get("aliases") or []) if t.get("single_shot")
    }
    dispatch_totals = {
        t: n for t, n in alias_totals.items()
        if t not in _single_shot_names and t != _judge_alias
    }
    metered_dispatches = sum(
        n for t, n in dispatch_totals.items() if billing_by_alias.get(t, "unmetered") == "metered"
    )
    # PLAN WORK IS THE JUDGE. Sol never emits a `route` event, so summing dispatched aliases reported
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
    # alias models against what the server actually offers.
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
            "dispatches_by_alias": dict(alias_totals),
            "free_dispatches": free_dispatches,
            "paid_dispatches": paid_dispatches,
            "metered_dispatches": metered_dispatches,
            "plan_dispatches": plan_dispatches,
            "billing_by_alias": billing_by_alias,
            # All model work, routed children + judge calls. The share below divides by this.
            "model_work_total": model_work_total,
            "free_share_pct": round((free_dispatches / model_work_total) * 100.0, 1)
            if model_work_total else None,
            "basalt": basalt,
        },
        "roles": _role_matrix(ledger, settings, basalt_online),
        "aux_routes": _aux_routes(read_auxiliary_config(), ledger, read_telemetry(), settings),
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
        # settings, plus the live catalogue so the model picker can only offer ids that exist and the
        # Config table can show the CONTEXT THE ENDPOINT REPORTS rather than a stored value. Each
        # alias carries `context_live` (from the endpoint) and `context_source` so the UI can say
        # which number it is showing instead of passing one off as the other.
        "config": _with_live_context(settings, served_models, served_context),
    }
