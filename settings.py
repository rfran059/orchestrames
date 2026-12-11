"""Configuration defaults and loader for the 7-alias orchestrate plugin."""

from __future__ import annotations

import time
import warnings
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

# Verified against this host's providers:
#  * `commandcode` is the named provider (base https://api.commandcode.ai/provider/v1,
#    COMMANDCODE_API_KEY). There is no `custom:command_code` entry, and the vendor-prefixed
#    `CommandCode/...` ids are rejected by the endpoint with 400 "not supported".
#  * Basalt is the named custom provider `custom:basalt` and takes BARE model ids
#    (`qwen4-35b-a3b-256k`); a `basalt/` prefix 404s.
#  * Recursive Flint 1.1 and Reflection Beam 1.0 Contributor are served by Command Code
#    (not OpenRouter) and are text-only — see `VISION_CAPABLE_ALIASES`.
DEFAULT_ALIASES: list[dict[str, Any]] = [
    {
        "name": "qwen4",
        "description": (
            "ULTRA-FAST WORKER. Local Basalt Qwen4-35B-A3B, vision, free. Fastest "
            "single-task worker, ONE task at a time. Mutually exclusive with swift — the rig holds "
            "one profile at a time."
        ),
        "provider": "custom:basalt",
        # MATCHES WHAT THE RIG ACTUALLY SERVES. `/v1/models` on this host reports
        # `qwen4-35b-a3b` (no context suffix) with a 262,144 window — not the `-512k`/524288 this
        # used to claim. The endpoint resolver absorbs a stale id, but a default that names a model
        # that does not exist is still a trap for anything reading config without the resolver, and
        # a 512k window beside a 262k engine is how half-size contexts slip through.
        "model": "qwen4-35b-a3b",
        "base_url": "http://127.0.0.1:8081/v1",
        "api_key": "no-key-required",
        "context_length": 262144,
        "health_url": "http://127.0.0.1:8081/v1/models",
        "billing": "unmetered",
        "supports_vision": True,
        # A CATEGORY, not a name: the entry itself says which rung of the ladder it occupies. Any
        # alias can be designated `local`; nothing below keys off the provider string.
        "category": "local",
        "fallback_providers": [],
    },
    {
        "name": "swift",
        "description": (
            "SMARTER WORKER. Local Basalt Swift-1.5 NVFP4: 1 slot x 256k, vision, free. Harder "
            "coding where quality matters more than speed. Beam is its fallback. Mutually exclusive "
            "with qwen4 — the rig holds one profile at a time."
        ),
        "provider": "custom:basalt",
        # `swift15-nvfp4-lamina`, per this rig's /v1/models — the `-256k` suffix was retired.
        "model": "swift15-nvfp4-lamina",
        "base_url": "http://127.0.0.1:8081/v1",
        "api_key": "no-key-required",
        "context_length": 262144,
        "health_url": "http://127.0.0.1:8081/v1/models",
        "billing": "unmetered",
        "supports_vision": True,
        "category": "local",
        "fallback_providers": [],
    },
    {
        "name": "flint",
        "description": (
            "Flint 1.1 free (262k ctx) on Command Code. The local model's OVERFLOW, not a "
            "specialist: same intelligence class as Qwen4, taken whenever Basalt is offline or "
            "full. TEXT ONLY: it cannot accept images."
        ),
        "provider": "commandcode",
        "model": "recursive/flint-v1.1:free",
        "context_length": 262144,
        "billing": "request_cap",
        "supports_vision": False,
        "category": "supplemental",
        "fallback_providers": [],
    },
    {
        "name": "solar",
        "description": (
            "Solar Mini 4.5 free (524k ctx) on Nous. A free alternative to flint with DOUBLE the "
            "context: preferred offline/parallel route for research and mapped edits, since a 524k "
            "window means far less compaction than flint's 262k. TEXT ONLY: it cannot accept images."
        ),
        "provider": "nous",
        "model": "upstage/solar-mini-4-5:free",
        "context_length": 524288,
        "billing": "usage_cap",
        "supports_vision": False,
        "category": "supplemental",
        "fallback_providers": [],
    },
    {
        "name": "beam",
        "description": (
            "Beam 1.0 Contributor free (1M ctx) on Command Code. Reserved for tasks the small models "
            "cannot hold: long-context synthesis, multi-file refactors, cross-module reasoning, and "
            "debugging that spans modules. Not a bigger box for cheap work. TEXT ONLY."
        ),
        "provider": "commandcode",
        "model": "reflection/beam-contributor:free",
        "context_length": 1000000,
        "billing": "request_cap",
        "supports_vision": False,
        "category": "supplemental",
        "fallback_providers": [],
    },
    {
        "name": "deepseek",
        "description": (
            "DeepSeek V4.1 Flash via Command Code (1M ctx, vision). Hard thinking, complex "
            "cross-file architecture, escalations, UI/image tasks, and adversarial review."
        ),
        "provider": "commandcode",
        "model": "deepseek/deepseek-v4.1-flash",
        "context_length": 1000000,
        "supports_vision": True,
        # Command Code is metered in MONEY against a $100/month API allowance, with weekly and
        # 5-hour windows on top. Not "free", and not the same as a plan entitlement.
        "billing": "metered",
        "allowance_unit": "usd",
        "monthly_allowance": 100,
        # The paid primary: the top rung, and the only category escalation never leaves.
        "category": "main",
        # Declared CAPABILITY, not a name: an approval may run here because this alias declares
        # itself qualified, so renaming or repointing the alias does not silently disarm approvals.
        "approval_capable": True,
        "approval_rank": 0,
    },
]


# ------------------------------------------------------------------------------------ judge alias
#: The judge is addressed by ALIAS, not by a pinned model id. That is what lets an operator point
#: the release gate at any alias they already run — a local Basalt model, another provider, or the
#: default Sol — without a code change.
#:
#: `sol` is a shipped ENTRY, not a special case: it is an ordinary spawnable alias like any other,
#: and it may also serve as judge, worker, escalation target or main orchestrator. Nothing in the
#: dispatch path refuses it by name or provider; only an entry that DECLARES `single_shot` is kept
#: out of spawning (see the `single_shot` note on DEFAULT_ALIAS_ENTRIES).
#: This entry is the one place the default model id lives; everything else reads `judge_route()`.
SOL_JUDGE_ALIAS: dict[str, Any] = {
    "name": "sol",
    "provider": "openai-codex",
    "model": "gpt-6.2-sol",
    "context_length": 1_050_000,
    "billing": "plan",
    "allowance_unit": "plan",
    "supports_vision": False,
    # The judge's ALIAS entry carries a category like any other row, but the judge itself is not a
    # rung: escalation never reaches it and its role is separate from the three categories.
    "category": "main",
    # The judge is approved-by-policy for approvals and, being an ordinary spawnable entry, it is a
    # dispatchable approver too. Both facts are declared here so the role rule reads the capability.
    "approval_capable": True,
    "approval_rank": 1,
    "description": (
        "GPT 6.2 Sol via Codex OAuth, 1.05M ctx. Any alias may serve as judge; this entry is the "
        "shipped default and is spawnable like any other unless an entry declares single_shot."
    ),
}

#: Default judge alias. `delegation.backends.orchestrate.judge_alias` overrides it.
DEFAULT_JUDGE_ALIAS = "sol"

#: THE shipped alias table: every dispatchable default plus the shipped judge entry.
#:
#: One source of truth for capability defaults (billing class, approval eligibility). A name is
#: never special-cased in two places, and a config that omits an entry — including `sol` — can be
#: seeded from here and then edited like any other alias.
#:
#: `single_shot` is a plain per-ENTRY capability, default FALSE: set it true to declare that an
#: alias may be used as judge but never spawned as a delegated subagent. It is never keyed to a
#: name or provider, so any alias can be judge, worker, escalation target or orchestrator.
DEFAULT_ALIAS_ENTRIES: dict[str, dict[str, Any]] = {
    **{str(t["name"]): dict(t) for t in DEFAULT_ALIASES if t.get("name")},
    DEFAULT_JUDGE_ALIAS: dict(SOL_JUDGE_ALIAS),
}


def judge_seed_applies(
    entries: Any, judge_alias: Any = "",
) -> bool:
    """Whether the shipped judge entry is the EFFECTIVE judge for this alias table.

    THE one seeding rule. `judge_alias_map()` (what a verdict resolves against), the dashboard
    payload (`_alias_table`) and the writer's validation all read it, so the three can never
    disagree about whether `sol` exists — which is how the page could offer a judge the runtime
    would not resolve, and how a deleted judge came back on the next read.

    A seed is offered ONLY while the config has no judge of its own:

    * a table with a `sol` entry already has it (the file entry wins);
    * a table that names a DIFFERENT `judge_alias`, or that already carries a single-shot (judge)
      entry, has decided for itself. Injecting `sol` there is the reported defect: deleting or
      replacing the judge left it in the runtime candidate set forever.

    A deletion therefore STICKS: removing the acting judge is refused (the writer will not leave
    the gate resolving a name that does not exist), so a real removal is always preceded by
    re-pointing `judge_alias`, and a reload of that config resolves without `sol`. No table at all
    seeds nothing — inventing an alias for an empty config made every role look dangling.
    """
    rows = [
        row for row in (entries or [])
        if isinstance(row, Mapping) and str(row.get("name") or "").strip()
    ]
    if not rows:
        return False
    seed = canonical_alias(DEFAULT_JUDGE_ALIAS)
    if seed in {canonical_alias(str(row.get("name"))) for row in rows}:
        return False
    wanted = canonical_alias(str(judge_alias or "").strip())
    if wanted and wanted != seed:
        return False
    return not any(bool(row.get("single_shot")) for row in rows)


def effective_alias_entries(
    entries: Any, *, judge_alias: Any = "",
) -> list[dict[str, Any]]:
    """The alias rows the JUDGE resolves against: the configured entries plus, at most once, the
    shipped judge seed — materialised HERE, in one migration, instead of injected at every read.

    Returns copies, so a caller (the dashboard payload, a writer) can edit a row without mutating
    the settings object it came from.
    """
    rows = [
        dict(row) for row in (entries or [])
        if isinstance(row, Mapping) and str(row.get("name") or "").strip()
    ]
    if judge_seed_applies(rows, judge_alias):
        rows.append(dict(SOL_JUDGE_ALIAS))
    return rows


# ---------------------------------------------------------------------------------- categories
#: The THREE routing categories. A category is a DESIGNATION on the alias entry, never a model name:
#: any alias may be put in any category, several aliases may share one, and a user can designate any
#: provider as `local`. Order is the escalation order — local, then supplemental, then main.
CATEGORIES: tuple[str, ...] = ("local", "supplemental", "main")

#: Default failure threshold PER CATEGORY. Each is independently configurable
#: (`failure_thresholds: {local: N, main: N, supplemental: N}`); these defaults preserve the shipped
#: behaviour, where the local rung tripped after 2 failures and the paid primary after 2.
DEFAULT_FAILURE_THRESHOLDS: dict[str, int] = {"local": 2, "supplemental": 2, "main": 2}

#: Position of each shipped alias in the default table, used ONLY as a tie-break inside a category
#: (`category_sort_key`). It never decides a rung — the entry's `category` does — and it never
#: outranks a declared `context_length`; it exists so an old config that declares no windows keeps
#: the shipped `flint -> beam` preference instead of falling to alphabetical order.
DEFAULT_ALIAS_ORDER: dict[str, int] = {
    name: i for i, name in enumerate(DEFAULT_ALIAS_ENTRIES)
}


def normalize_category(value: Any) -> str:
    """A declared category, or "" when it names none of the three.

    Unknown values are NOT coerced to a real category: a typo must be visible (and refused by the
    writer) rather than silently promoting an alias to `main` or dropping it to `supplemental`.
    """
    text = str(value or "").strip().lower()
    return text if text in CATEGORIES else ""


#: The shipped category of each shipped alias, read from the entry itself (not from a second map).
DEFAULT_ALIAS_CATEGORY: dict[str, str] = {
    name: normalize_category(entry.get("category"))
    for name, entry in DEFAULT_ALIAS_ENTRIES.items()
    if normalize_category(entry.get("category"))
}

#: The shipped provider of each shipped alias. Used ONLY by `shipped_category_for`: a config entry
#: that reuses a shipped NAME but points somewhere else is a different route and must not inherit the
#: shipped rung, or a hosted alias called `qwen4` would masquerade as the local rig.
DEFAULT_ALIAS_PROVIDER: dict[str, str] = {
    name: str(entry.get("provider") or "").strip().lower()
    for name, entry in DEFAULT_ALIAS_ENTRIES.items()
}


def shipped_category_for(name: Any, provider: Any = None) -> str:
    """The shipped category an entry inherits when it declares none, or "" if it differs.

    A pre-category config keeps routing exactly as before: its `qwen4` entry inherits `local`. The
    inheritance is limited to the SAME provider the shipped entry names, because the name alone says
    nothing about where the traffic goes — the provider is the part that makes it the local rig.
    """
    key = canonical_alias(str(name or "").strip().lower())
    category = DEFAULT_ALIAS_CATEGORY.get(key, "")
    if not category:
        return ""
    declared_provider = str(provider or "").strip().lower()
    shipped_provider = DEFAULT_ALIAS_PROVIDER.get(key, "")
    if declared_provider and shipped_provider and declared_provider != shipped_provider:
        return ""
    return category


def category_sort_key(name: str, entry: Mapping[str, Any] | None) -> tuple[int, int, str]:
    """Order inside a category: cheapest capability first — smaller declared context, then rung order.

    Deliberately NOT dict insertion order. The operator's YAML is edited by hand and by the UI, and
    routing that silently follows the order blocks happen to appear in changed which alias a task
    landed on when a block was moved.

    The middle element is the SHIPPED table's order, used only to break ties (aliases that declare no
    context at all, or the same window). It is not a routing rule and never survives a config that
    declares windows: it keeps the shipped `flint -> beam` preference for an old config that predates
    `context_length`, so behaviour does not change just because the artifact gained a field.
    """
    raw = (entry or {}).get("context_length")
    ctx = 0
    if raw is not None:
        try:
            ctx = int(raw)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            ctx = 0
    position = DEFAULT_ALIAS_ORDER.get(canonical_alias(str(name)), 1 << 30)
    return (ctx if ctx > 0 else 1 << 62, position, str(name))


def aliases_in_category(entries: Mapping[str, Mapping[str, Any]], category: str) -> list[str]:
    """Names whose declared category is *category*, cheapest capability first."""
    wanted = normalize_category(category)
    if not wanted:
        return []
    rows = [
        (str(name), entry)
        for name, entry in entries.items()
        if normalize_category((entry or {}).get("category")) == wanted
    ]
    rows.sort(key=lambda kv: category_sort_key(kv[0], kv[1]))
    return [name for name, _ in rows]



class JudgeAliasError(ValueError):
    """The configured judge alias is not present in the alias table.

    Raised instead of silently falling back to Sol: a typo in `judge_alias` must be obvious, not a
    gate that quietly reviews with a different model than the operator chose.
    """


# --------------------------------------------------------------------------------------- billing
# Five classes, because "free" was doing three different jobs and reporting all of them as costing
# nothing is how a spent allowance looks untouched:
#
#   "unmetered"  Local Basalt (qwen4, swift). Served by the box you already own. No provider
#                allowance of ANY kind is consumed — no request quota, no token quota. The only
#                limit is physical: one engine slot and a 20-25s cost to swap profiles.
#
#   "request_cap" Flint and Beam. No money and no meaningful token budget, but each is capped at a
#                fixed number of REQUESTS per window (1000/day), and the cap counts REQUESTS, not
#                tasks — a chatty child that greps and reads for 100 turns spends 100 of them. This
#                is the class that disciplines how much you fan out, and it is the reason a big
#                context is not a reason to pick Beam for ordinary work.
#
#   "usage_cap"  Solar Mini 4.5 on Nous. A token/usage allowance, not a request count: the provider
#                meters volume, so a few enormous prompts can exhaust it while a hundred small ones
#                would not. It is a DIFFERENT scarcity from request_cap and the two must not be
#                reported with the same number.
#
#   "metered"    DeepSeek V4.1 Flash on Command Code. Counted in MONEY against a monthly API
#                allowance, with weekly and 5-hour windows. Real spend.
#
#   "plan"       GPT 6.2 Sol on the Codex Plus plan. Consumes the plan's allowance with weekly and
#                5-hour caps, but has NO monetary value — it is an entitlement, not a purchase.
#
# A alias may declare `billing` explicitly. Kept as a mapping so the split, the alerts and the Config
# table all read one source. The old three-class model ("free"/"metered"/"plan") survives as a
# read-time alias because every persisted record and shipped doc used it.
BILLING_CLASSES: tuple[str, ...] = ("unmetered", "request_cap", "usage_cap", "metered", "plan")

# Retired spellings mapped forward on read. "free" was the worst offender: it meant both "costs
# nothing at all" and "costs nothing but is capped", so a report built on it could not tell a spent
# Flint allowance from an untouchable local box.
BILLING_ALIASES: dict[str, str] = {"free": "unmetered"}

# Classes that consume NO allowance at all. Only this set may be treated as truly unlimited.
UNMETERED_CLASSES: frozenset[str] = frozenset({"unmetered"})

# Classes that ARE capped but not in money, keyed to the unit each one's cap is expressed in.
NON_MONETARY_CAP_UNITS: dict[str, str] = {
    "request_cap": "requests",
    "usage_cap": "tokens",
}


def normalize_billing(value: Any) -> str:
    """Map any persisted or configured billing class onto a known one.

    Unknown values return "metered" rather than falling back to an unlimited class: an unrecognised
    billing declaration must never report itself as free, which is the exact error that made paid
    work look free in every report before the classes existed.
    """
    cls = str(value or "").strip().lower()
    if not cls:
        return "unmetered"
    cls = BILLING_ALIASES.get(cls, cls)
    return cls if cls in BILLING_CLASSES else "metered"

# ---------------------------------------------------------------------------- roles / chains
#: The dispatchable roles. Each gets a CHAIN (primary, secondary, tertiary) rather than the two
#: fixed hops the file used to hold. `judge` is deliberately absent: it is a single-shot aux route,
#: not a role a child is dispatched into.
ROLES: tuple[str, ...] = ("scout", "worker", "coder", "thinker", "specialist", "reviewer")

#: A chain is 1..4 hops. The routing box renders FOUR dropdowns per entry — primary, secondary,
#: tertiary, escalation — so the fourth hop IS the entry's escalation target. A longer list would
#: promise a depth nothing walks (and the write path REFUSES a fifth rather than truncating it).
CHAIN_MAX_HOPS: int = 4

#: The three CHAIN slots a per-ALIAS entry declares; its escalation target is a separate field.
#: Storage keeps plain lists so the YAML stays one line per route.
CHAIN_SLOTS: tuple[str, ...] = ("primary", "secondary", "tertiary")

#: The FOUR POSITIONS a role/aux chain holds, in order. Slot 3 is the escalation target the
#: routing box renders as its fourth dropdown. This is the same vocabulary the dashboard writes
#: (`CHAIN_SLOT_LABELS` there), so a slot-keyed mapping decodes identically on both sides.
CHAIN_SLOT_LABELS: tuple[str, ...] = (*CHAIN_SLOTS, "escalation")


def normalize_alias_chain(value: Any) -> list[str]:
    """1..CHAIN_MAX_HOPS alias names from a stored/posted chain.

    Accepts the payload shape (`{primary, secondary, tertiary}`), a list/tuple, or a single name.
    Blanks are dropped and a repeated hop is collapsed (a chain naming one alias twice has no
    second fallback), so the list the router walks is the list the file holds.
    """
    if isinstance(value, Mapping):
        raw: Any = [value.get(slot) for slot in CHAIN_SLOTS]
    elif isinstance(value, (list, tuple)):
        raw = list(value)
    else:
        raw = [] if value is None else [value]
    hops: list[str] = []
    for item in raw:
        name = str(item or "").strip()
        if name and name not in hops:
            hops.append(name)
    return hops[:len(CHAIN_SLOTS)]


def chain_payload(value: Any) -> dict[str, str | None]:
    """A stored entry chain as the four-slot payload shape (`null` where a hop is unused)."""
    hops = normalize_alias_chain(value)
    return {
        slot: (hops[i] if i < len(hops) else None)
        for i, slot in enumerate(CHAIN_SLOTS)
    }


def positional_chain(value: Any, max_hops: int = CHAIN_MAX_HOPS) -> list[str | None]:
    """A stored chain with its SLOT POSITIONS intact: slot 0 primary … slot 3 escalation.

    A blank slot is `None` — an empty POSITION, not a hop for the next name to slide into.
    Compacting (dropping every blank) turned escalation-only `[None, None, None, 'deepseek']`
    into `['deepseek']`, which every reader then treats as PRIMARY. Only TRAILING empties are
    dropped, so the value stays compact while a filled slot keeps its index.

    ONE decoder for every stored spelling: a sequence, a single name, or a MAPPING keyed by slot
    name (`{escalation: deepseek}` → slot 3). A mapping is positions too; `str(mapping)` used to
    put a Python dict literal in slot 0, so the page said escalation and the runtime dispatched
    `"{'escalation': 'deepseek'}"` as the primary alias. The dashboard's `_chain_slots` reads the
    same vocabulary, and a shared test keeps the two interpretations from drifting.

    No migration is needed: the old compactor's output was always hole-free, so a legacy
    compacted `['deepseek']` still reads as slot 0. Callers must SKIP `None`.
    """
    if value is None:
        return []
    if isinstance(value, Mapping):
        raw = [value.get(slot) for slot in CHAIN_SLOT_LABELS]
    elif isinstance(value, (list, tuple)):
        raw = list(value)
    else:
        raw = [value]
    slots: list[str | None] = [(h.strip() or None) if isinstance(h, str) else None for h in raw]
    while slots and slots[-1] is None:
        slots.pop()
    slots = slots[:max_hops]
    while slots and slots[-1] is None:
        slots.pop()
    return slots


# ------------------------------------------------------------------------------------ thinking
# Per-alias thinking effort. THE HOST HONOURS EXACTLY ONE SHAPE: a delegation route carries
# `reasoning_effort`, `agent.subagents.routes._check_backend_effort` validates it with
# `parse_reasoning_effort` (an unknown value REFUSES the task, it does not fall back), and
# `_child_reasoning` gives it precedence over `delegation.reasoning_effort` and over the parent's
# level. So the value lives ON THE ALIAS ENTRY — `delegation.backends.orchestrate.
# aliases[].reasoning_effort`, the same entry as model/provider — not in a plugin-private map that
# nothing reads.
#
# `agent.reasoning_overrides` (per MODEL) is NOT the right key here: the host only consults it for
# the main model and aux calls. A delegation child's route effort is `route.get("reasoning_effort")`
# and falls back to `delegation.reasoning_effort` (then the parent) when absent, so a per-model
# override would never be read for a child on an alias.
#
# The allowed values are per provider class, established against the endpoints themselves rather
# than assumed:
#
#   local Basalt (`custom:basalt`, chat endpoint at 127.0.0.1:8081) — HONOURED. Rendered through
#   Basalt 0.7.0's `/apply-template` (no generation, no slot) one level at a time:
#       qwen4 packs   none -> thinking closed; low/high/xhigh render their own instruction turn;
#                     `medium` renders as HIGH and `max` as XHIGH, so offering either would present
#                     a control that does nothing. (Encoder's own set: xhigh/high/low/off.)
#       Swift 1.5 packs (Qwen template)  none/low/medium/xhigh; `high` and `max` render as xhigh,
#                     and UNSET renders xhigh — so `medium` (no instruction turn at all) is the only
#                     neutral level.
#
#   Command Code relay (`commandcode`) — HONOURED, and STRICT: the relay answers
#   `reasoning_effort: "ultra"` with HTTP 400 naming `off|low|medium|high|xhigh|max`. It has no
#   "none", so no disable level is offered for that class (Hermes' disable form is a different body).
#
#   `openai-codex` (gpt-6.2-sol) — HONOURED. gpt-6.2 is on the Astra ladder
#   (`agent.reasoning_effort.CODEX_ASTRA_EFFORTS`): low/medium/high/xhigh/max; `none` and `minimal`
#   400 on that model.
#
#   anything else — [] on purpose. The host ignores the key for a provider with no declared set, so
#   a control there would be cosmetic. An empty list is the honest answer, not a default.
THINKING_OPTIONS_LOCAL_QWEN4: tuple[str, ...] = ("none", "low", "high", "xhigh")
THINKING_OPTIONS_LOCAL_QWEN: tuple[str, ...] = ("none", "low", "medium", "xhigh")
THINKING_OPTIONS_COMMANDCODE: tuple[str, ...] = ("low", "medium", "high", "xhigh", "max")
THINKING_OPTIONS_CODEX: tuple[str, ...] = ("low", "medium", "high", "xhigh", "max")

#: Words that mean "thinking off" on a route. Hermes' own parser accepts all three
#: (`hermes_constants.parse_reasoning_effort`), and Basalt's encoder calls the same state "off".
THINKING_DISABLED_WORDS: frozenset[str] = frozenset({"none", "off", "false", "disabled"})


def normalize_thinking(value: Any) -> str:
    """A thinking setting as the route vocabulary spells it: a lowercased level, or "none".

    Returns "" when nothing is set, so a caller can tell "provider default" from an explicit
    disable. Only the disable words are rewritten; an unknown level is passed through verbatim so a
    validator can refuse it rather than silently coercing it to something the operator did not pick.
    """
    text = str(value if value is not None else "").strip().lower()
    if not text:
        return ""
    if text in THINKING_DISABLED_WORDS:
        return "none"
    return text


def thinking_options(provider: Any, model: Any) -> list[str]:
    """The thinking levels THIS alias' route will actually honour, in the order to cycle them.

    Empty means the provider ignores the key for this model, so the control must not be shown —
    exposing a level the endpoint discards is the cosmetic-control failure this function exists to
    prevent. See the tables above for the evidence behind each class.
    """
    prov = str(provider or "").strip().lower()
    name = str(model or "").strip().lower()
    bare = name.rsplit("/", 1)[-1]
    if prov == BASALT_PROVIDER or prov.startswith("custom:basalt"):
        if bare.startswith("qwen4"):
            return list(THINKING_OPTIONS_LOCAL_QWEN4)
        if bare.startswith(("swift15", "swift-", "swift1")):
            return list(THINKING_OPTIONS_LOCAL_QWEN)
        return []
    if prov == "openai-codex":
        return list(THINKING_OPTIONS_CODEX)
    if prov in {"commandcode", "commandcode-anthropic"}:
        # Free/plan models on the relay share its request schema; the vocabulary is the relay's.
        return list(THINKING_OPTIONS_COMMANDCODE)
    return []


DEFAULT_BILLING: dict[str, str] = {
    name: normalize_billing(entry.get("billing") or "unmetered")
    for name, entry in DEFAULT_ALIAS_ENTRIES.items()
}

METERED_ALIASES: frozenset[str] = frozenset(
    name for name, cls in DEFAULT_BILLING.items() if cls == "metered"
)
PLAN_ALIASES: frozenset[str] = frozenset(
    name for name, cls in DEFAULT_BILLING.items() if cls == "plan"
)

# Provider prefix marking a alias as served by the local Basalt rig. Every Basalt alias shares ONE
# endpoint and ONE availability state: when it is down, all of them are unreachable together. That
# is why routing keys off this capability rather than a hardcoded alias name — a config rename used
# to silently disable both the offline reroute and vision promotion.
BASALT_PROVIDER = "custom:basalt"

# LOCAL aliases that are SIBLINGS: a designation, plus the provider that serves them. Two aliases
# the operator put in the `local` category AND that share one provider are the same physical box,
# differing only in the loaded model pack. Escalation never moves between them — a failure on one is
# a failure on the hardware, so the retry climbs a CATEGORY instead of the other local model.
#
# MORE IMPORTANTLY, THEY SHARE ONE RESIDENT SLOT. The rig holds exactly ONE profile at a time:
# issuing a request for the non-resident model DOES swap it in, at ~20-25s per switch. An earlier
# reading of HTTP 500 "KV pool has no room" came from a differently configured engine and does not
# apply here. So dispatch must not alternate them in one batch — the reload costs more than the work
# — and a retry must never bounce from one to the other for the same reason.
#
# Derived from the entries, never from a name: a user who designates two aliases `local` on the same
# provider gets the same exclusivity, and a rename moves the entry (and therefore the membership).
def _sibling_map(entries: Mapping[str, Mapping[str, Any]]) -> dict[str, frozenset[str]]:
    buckets: dict[tuple[str, str], set[str]] = {}
    for name, entry in entries.items():
        if normalize_category((entry or {}).get("category")) != "local":
            continue
        provider = str((entry or {}).get("provider") or "").strip().lower()
        buckets.setdefault((provider, "local"), set()).add(str(name))
    out: dict[str, frozenset[str]] = {}
    for members in buckets.values():
        for name in members:
            out[name] = frozenset(members - {name})
    return out


BASALT_SIBLING_ALIASES: dict[str, frozenset[str]] = _sibling_map(DEFAULT_ALIAS_ENTRIES)

#: The exclusive local aliases: `EXCLUSIVE_LOCAL_ALIASES[a]` are the aliases that must
#: NOT be dispatched concurrently with `a` because they share one resident slot.
EXCLUSIVE_LOCAL_ALIASES: dict[str, frozenset[str]] = BASALT_SIBLING_ALIASES

#: What to do with a Basalt-alias task when the rig is ONLINE but already serving a request.
#:
#:   "prefer_other"  reroute to the next free non-Basalt alias (default). The rig reports BUSY on
#:                   /slots while it generates; queueing behind that is how a two-task batch turned
#:                   into a 40s wait with one model doing all of it.
#:   "queue_local"   keep the local alias and wait for the slot. Explicit, never implicit: a task
#:                   that cares about staying local says so, and its label says it was queued.
BUSY_POLICIES: tuple[str, ...] = ("prefer_other", "queue_local")

#: Model aliases that must NOT be called. Matched as WHOLE alias names, never substrings: the
#: legitimate alias contains a `-np`-like segment, so a substring ban disabled the alias we
#: actually run. The retired experiment is the bare `swift15-iq3_xxs-np8-65k`, and the duplicate
#: `qwen4-35b-a3b` (single-slot copy of the same pack, which also collides on its conversation
#: folder). The user's rule is: one plain profile per family.
BANNED_MODEL_ALIASES: frozenset[str] = frozenset({
    "swift15-iq3_xxs-np8-65k",   # np8 multi-slot experiment
    "qwen3.8-fn-nvfp4-dq6_k",    # unused pack
})

#: Previous alias names, mapped to their current identity. A config written before the rename still
#: says `qwen4x4`/`swiftx1`; resolving through this keeps routing and escalation working instead of
#: treating those as unknown aliases (which silently sends a local failure to the most expensive rung).
LEGACY_ALIAS_ALIASES: dict[str, str] = {
    "qwen4x4": "qwen4",
    "swiftx1": "swift",
    # Even older names. The live ledger still carries `local` (6 dispatches) and `deep` (1) from
    # before these aliases were split; without an alias, canonical_alias returns them unchanged, they
    # are not rungs and not roles, and next_alias() returns None — so a FAILING task on those names
    # refuses to escalate and is never retried anywhere.
    "local": "qwen4",
    "deep": "deepseek",
}


#: Auxiliary task names that changed, old -> new. `orchestrate_sol`/`orchestrate_fallback` named the
#: plugin rather than the job; they are the release-gate judges, so they are now `judge_sol` and
#: `judge_fallback`. A config written against the old names keeps working.
AUX_TASK_RENAMES: dict[str, str] = {
    "orchestrate_sol": "judge_sol",
    "orchestrate_fallback": "judge_fallback",
}


def canonical_aux_task(name: str | None) -> str:
    """Resolve an auxiliary task name to its current identity."""
    key = str(name or "").strip()
    return AUX_TASK_RENAMES.get(key, key)


#: Config keys that NO LONGER EXIST. They are dropped on load (never carried forward as a dead
#: key): a local context override, a local->offline fallback (the chain's later hops cover it) and
#: a judge budget cap (never imposed) were all removed from the Config surface.
#: `escalation` is dropped too, after its two legacy numbers are folded into `failure_thresholds`.
RETIRED_CONFIG_KEYS: frozenset[str] = frozenset({
    "local_offline_tier",
    "local_offline_alias",
    "local_context_window",
    "sol_budget",
    "escalation",
})

#: Config keys renamed by the tier->alias rename, old -> new.
#: `service_tier` is a provider API field and is deliberately NOT in this table.
LEGACY_KEY_RENAMES: dict[str, str] = {
    "tiers": "aliases",
    "default_tier": "default_alias",
    "offline_role_tiers": "offline_role_aliases",
    "role_default_tiers": "role_default_aliases",
    "free_tier_monthly_cap": "free_alias_monthly_cap",
    "free_tier_cap_period": "free_alias_cap_period",
    "free_tier_cap_overflow": "free_alias_cap_overflow",
    "free_tier_request_cap": "free_alias_request_cap",
}


def normalize_legacy_keys(block: dict[str, Any]) -> dict[str, Any]:
    """Rewrite pre-rename key names onto the current ones.

    One normalization layer, applied to the config block BEFORE defaults are
    read, so a legacy config.yaml loads with the same behaviour as the
    equivalent block written with the new key names.

    Precedence: if BOTH spellings are present, the NEW key wins, because that
    is what the gateway writes and what the user last edited. The legacy key
    is dropped either way, so the block is keyed by the current names only.

    A legacy value is copied by KEY PRESENCE, not by truthiness: an
    explicitly empty or None value (for example a cap policy that says
    "refuse, never overflow", or a cap of 0) is a real value and must
    survive, not be treated as missing and replaced by the default.
    """
    out = dict(block)
    for old, new in LEGACY_KEY_RENAMES.items():
        if old not in out:
            continue
        if new not in out:
            out[new] = out[old]
        del out[old]
    # RETIRED keys: fold anything still meaningful, then remove the key entirely. Leaving them in
    # the block is how a dead control survives a reload and looks live again.
    legacy_escalation = out.get("escalation")
    if isinstance(legacy_escalation, Mapping):
        thresholds = dict(out.get("failure_thresholds") or {})
        for old_name, category in (("local_fail_threshold", "local"),
                                    ("deepseek_fail_threshold", "main")):
            try:
                n = int(legacy_escalation.get(old_name))
            except (TypeError, ValueError):
                n = 0
            if n > 0:
                thresholds.setdefault(category, n)
        if thresholds:
            out["failure_thresholds"] = thresholds
    for retired in RETIRED_CONFIG_KEYS:
        out.pop(retired, None)
    return out


def exclusive_conflicts(aliases: "list[str] | set[str] | tuple[str, ...]") -> list[tuple[str, str]]:
    """Pairs in *aliases* that share one resident slot.

    The rig holds ONE Basalt model pack at a time. Asking for the other one DOES swap it in —
    measured on this host: swift -> qwen4 -> swift all returned HTTP 200, at 24.8s / 19.9s / 24.5s.
    (An earlier reading of HTTP 500 "the KV pool has no room" came from a differently configured
    engine.) So a batch containing both is not impossible, it is expensive: every alternation pays a
    full ~20-25s model reload, and they still serialize behind one slot. Worth splitting so the
    cheap alias's work does not wait behind a reload it did not need.

    Returns the offending pairs so a caller can either drop one or run them sequentially.
    """
    seen = {canonical_alias(t) for t in aliases}
    out: list[tuple[str, str]] = []
    for alias in seen:
        for peer in EXCLUSIVE_LOCAL_ALIASES.get(alias, frozenset()):
            if peer in seen and (peer, alias) not in out:
                out.append((alias, peer))
    return out


def canonical_alias(name: str | None) -> str:
    """Resolve a alias name to its current identity."""
    key = str(name or "").strip()
    return LEGACY_ALIAS_ALIASES.get(key, key)


# Aliases that accept image inputs — a DERIVED VIEW of `aliases[].supports_vision`, never a name set.
# Text-only providers drop an image silently, so the capability is read from the entry that declares
# it. `delegation._alias_supports_vision` still re-checks the alias's own flag (and, for a probed
# local endpoint, what is actually resident); this tuple is the shipped default view.
VISION_CAPABLE_ALIASES: tuple[str, ...] = tuple(
    name for name, entry in DEFAULT_ALIAS_ENTRIES.items() if entry.get("supports_vision")
)


def _default_vision_fallback(name: str) -> str:
    """Shipped vision destination for an alias that cannot take an image.

    Derived, not authored: same-category peers first (the other pack on the same box may see images
    while this one does not), then LATER categories, then earlier ones. Within a category the order is
    cheapest capability first, so a reroute never picks a costlier destination on its own.
    """
    cat = DEFAULT_ALIAS_CATEGORY.get(name)
    if cat not in CATEGORIES:
        cat = "supplemental"
    idx = CATEGORIES.index(cat)
    order = [cat, *CATEGORIES[idx + 1:], *CATEGORIES[:idx]]
    for category in order:
        for candidate in aliases_in_category(DEFAULT_ALIAS_ENTRIES, category):
            if candidate == name:
                continue
            if DEFAULT_ALIAS_ENTRIES[candidate].get("supports_vision"):
                return candidate
    return ""


# Vision-capable alias a text-only alias falls back to when a task carries images.
VISION_FALLBACK_ALIAS: dict[str, str] = {
    name: _default_vision_fallback(name) for name in DEFAULT_ALIAS_ENTRIES
}

# Default alias for each team role when Basalt is ONLINE.
# ROLE DEFAULTS ARE LOCAL. `flint` is deliberately NOT a role default and NOT a ladder rung: it is
# an ALTERNATIVE to qwen4 of the same intelligence class, not a better alias to reach for.
#
# Why this matters: flint is capped at 1000 API REQUESTS a month, and that cap counts every tool
# call a child makes, not every task delegated. Routing work to flint because it has more context
# burned 243 of those 1000 on a single audit batch that Basalt would have done for free. So flint
# exists for exactly two reasons — Basalt is offline, or light PARALLELISM while Basalt holds its
# one resident slot — and never as the main routing.
ROLE_DEFAULT_ALIASES: dict[str, str] = {
    "scout": "qwen4",         # read-only codebase research & file:line mapping (flint when offline)
    "worker": "qwen4",        # explicitly mapped, disjoint-file mechanical edits (flint when offline)
    "coder": "qwen4",         # multi-turn coding, tests, lint/build fixes, simple bugs (swift for harder)
    "thinker": "beam",        # long-context synthesis, multi-file refactors, reasoning small models cannot hold
    "specialist": "deepseek", # hardest thinking before Sol, vision, escalations (1M)
    "reviewer": "deepseek",   # independent adversarial review in fresh context (1M)
}

# Automatic reroute map used when Basalt is OFFLINE.
#
# specialist/reviewer drop to BEAM, not flint. They are the strongest non-Sol roles; sending the
# hardest thinking in the system to the same 262k free alias as a grep sweep is a quality cliff, and
# it is the difference between "Basalt is down" costing a little time or costing the answer.
# thinker is already on beam, so it does not move.
#: Per-alias API-REQUEST caps the plugin enforces, as {alias: cap}. 0 means "no plugin-imposed cap".
#: solar-mini ships free on the Nous plan, whose quota is the real ceiling and is not exposed as a
#: request count, so inventing a number here would refuse work that is actually free.
#:
#: PERIOD MATTERS AND IS NOT THE SAME FOR EVERY ALIAS: flint and beam allow 1000 requests PER DAY.
#: Treating that as a month's allowance understated pressure by up to 30x — the same 1000 looked like
#: a month's budget on the one day it was actually exhausted.
DEFAULT_FREE_ALIAS_MONTHLY_CAP: dict[str, int] = {"flint": 1000, "beam": 1000, "solar": 0}

#: What each cap is measured over. A alias absent here defaults to "month".
DEFAULT_FREE_ALIAS_CAP_PERIOD: dict[str, str] = {"flint": "day", "beam": "day", "solar": "month"}

#: Roles whose work is a model APPROVAL / verdict. These are quality gates, not labour.
APPROVAL_ROLES: frozenset[str] = frozenset({"approver", "approval", "judge", "verifier"})

#: The aliases allowed to perform an approval, read from their DECLARED capability.
#:
#: The user's rule, verbatim: "I dont want flint doing approvals ever. its not smart enough and its a
#: waste of a request. have approvals done by deepseek or sol." The rule is expressed as
#: `approval_capable` on the alias entry, so renaming or repointing an alias keeps the capability with
#: it instead of depending on a literal name list. Enforced at the final alias as well, because an
#: escalation, an offline reroute, a cap overflow or a cooldown fallback can all move the alias after
#: the role map is read.
APPROVAL_ALLOWED_ALIASES: frozenset[str] = frozenset(
    name for name, entry in DEFAULT_ALIAS_ENTRIES.items() if entry.get("approval_capable")
)

#: Preference order used to CORRECT a misrouted approval, declared as a rank on the entry rather
#: than a second name list. DeepSeek first: it is the workhorse reviewer, while Sol is metered and
#: single-shot, so spending Sol on a routine verdict is the more expensive fix.
APPROVAL_FALLBACK_ORDER: tuple[str, ...] = tuple(sorted(
    APPROVAL_ALLOWED_ALIASES,
    key=lambda n: (DEFAULT_ALIAS_ENTRIES[n].get("approval_rank", 99), n),
))

#: Aliases from APPROVAL_ALLOWED_ALIASES that can actually EXECUTE an approval as a delegated subagent.
#:
#: Membership is the entry's own `single_shot` capability: an alias that declares it can judge but
#: cannot be spawned through `route_task`, so offering it as the fix for a misrouted approval would
#: die at dispatch. Selection must come from THIS set; the policy set above still governs whether
#: an alias is allowed at all. Never keyed to a name — set `single_shot` on any entry and it leaves
#: this set, clear it and it rejoins.
APPROVAL_DISPATCHABLE_ALIASES: frozenset[str] = frozenset(
    name for name in APPROVAL_ALLOWED_ALIASES
    if not DEFAULT_ALIAS_ENTRIES[name].get("single_shot")
)

#: Aliases in the SUPPLEMENTAL category: free but CAPPED, i.e. not an equal alternative to the local
#: rig. Work landing here while the local rig is healthy and idle is spent capacity, not free capacity.
#: Derived from the entries (any alias the operator designates supplemental belongs here).
FREE_HOSTED_ALIASES: frozenset[str] = frozenset(
    aliases_in_category(DEFAULT_ALIAS_ENTRIES, "supplemental")
)

#: Which LOCAL alias to prefer when substituting — the local category, cheapest capability first
#: (smallest declared window, then name), so the fastest free rung is chosen without naming it.
LOCAL_PREFERENCE_ORDER: tuple[str, ...] = tuple(
    aliases_in_category(DEFAULT_ALIAS_ENTRIES, "local")
)

OFFLINE_ROLE_ALIASES: dict[str, str] = {
    # SOLAR FIRST, FLINT SECOND. Both are free text-only alternatives to qwen4, but solar carries
    # 524k against flint's 262k — on a long research sweep that is the difference between one
    # compaction and three. Flint remains the configured second fallback (`_pick_offline_alias`).
    "scout": "solar",         # 524k: research sweeps are the case where the window actually binds
    "worker": "solar",        # mapped mechanical edits: same class, and less compaction mid-batch
    "coder": "solar",         # the local model's overflow, so coding follows Basalt down
    "thinker": "beam",        # already Beam; Basalt going offline does not change it
    # specialist/reviewer fall to BEAM, never flint: they are the strongest roles below Sol, and
    # dropping them to the weakest free alias is a quality cliff, not a fallback.
    "specialist": "beam",
    "reviewer": "beam",
}

DEFAULT_EDIT_TOOLS: list[str] = [
    "write_file",
    "patch",
    "edit_file",
    "apply_patch",
    "multi_edit",
    "create_file",
    "str_replace_editor",
]

DEFAULT_SHELL_TOOLS: list[str] = [
    "terminal",
    "bash",
    "shell",
    "execute_command",
]

DEFAULT_HIGH_RISK_PATTERNS: list[str] = [
    # Each pattern requires an ACTION context, not just the topic word. The old "auth" pattern
    # matched "rename auth.py" and "authorization header docs" and auto-raised the lane on prose
    # that carried no risk. These require the thing being changed to be the security surface.
    r"\b(migration|migrate)\b[^.\n]{0,40}\b(run|create|apply|revert|drop|alter|schema|table|db|database)\b",
    r"\b(run|create|apply|write|add|new)\b[^.\n]{0,40}\b(migration|schema\s+change|alter\s+table|drop\s+table)\b",
    r"\b(auth|authentication|authorization|oauth|jwt|rbac|acl)\b[^.\n]{0,40}\b(flow|scheme|login|logout|token|credential|password|permission|secret|bypass|policy|middleware)\b",
    r"\b(rotate|revoke|reset|change|store|hash|encrypt)\b[^.\n]{0,30}\b(password|credential|api[_ -]?key|secret|private\s+key|session\s+token)\b",
    r"\b(secret|api[_ -]?key|credential|private\s+key)\b[^.\n]{0,30}\b(rotate|revoke|commit|expose|leak|log|store|encrypt)\b",
    r"\b(billing|payment|stripe|invoice|refund|payout|wallet|charge)\b[^.\n]{0,40}\b(charge|refund|payout|money|amount|price|card|transaction|process|implement)\b",
    r"\b(deploy|deployment|release)\b[^.\n]{0,30}\b(to|into)\s+(prod|production|live)\b",
    r"\b(deploy|terraform|kubernetes|helm)\b[^.\n]{0,40}\b(apply|run|push|rollout|cluster|production)\b",
    r"\b(delete\s+user|purge|wipe|truncate\s+table|irreversible|rm\s+-rf\s+/)\b",
]

DEFAULT_TEST_COMMAND_PATTERN = (
    r"(?i)(?:^|[;&|]\s*)(?:"
    r"pytest|py\.test|python(?:3|\.exe)?\s+-m\s+(?:pytest|unittest)|"
    r"(?:npm|pnpm|yarn|bun)(?:\.cmd|\.exe)?\s+(?:run\s+)?(?:test|build|typecheck|lint|check)|"
    r"(?:npx|vitest|jest|mocha|playwright|cypress)\b|"
    r"cargo(?:\.exe)?\s+(?:test|check|build|clippy)|"
    r"go(?:\.exe)?\s+(?:test|vet|build)|"
    r"dotnet(?:\.exe)?\s+(?:test|build)|"
    r"mvn(?:\.cmd)?\s+test|gradle(?:w)?(?:\.bat)?\s+test|"
    r"(?:mypy|pyright|ruff\s+check|tsc)\b"
    r")"
)

DEFAULT_COMMIT_COMMAND_PATTERN = (
    r"(?i)(?:^|[;&|]\s*)\s*"
    r"(?:[A-Za-z_][A-Za-z0-9_]*=\S+\s+)*"          # leading VAR=value assignments
    r"(?:(?:\S*/)?git(?:\.exe)?)"                   # bare, /usr/bin/git, .\git.exe
    r'(?:\s+(?:-[Cc]\s+(?:"[^"]+"|\'[^\']+\'|\S+)|--git-dir(?:=| \S+)|--work-tree(?:=| \S+)|--no-pager))*'
    r"\s+(?:commit|push|ci)\b"
)

# Read-only command allowlist: REMOVED BY DESIGN.
#
# A `pre_tool_call` string check cannot enforce read-only shell execution. It cannot parse the
# shell it is inspecting (`2>file`, newlines, `&`, process substitution), cannot distinguish
# `git tag -l` from `git tag -a`, and cannot stop `python -m pytest` from running repository-
# controlled code with the terminal's full permissions. Shipping it as a "deny-by-default" policy
# was security theatre, and it also blocked the lane's own proof commands.
#
# NOTE ON SCOPE, because this matters: the release gate below inspects the COMMAND STRING of the
# `terminal` tool. A commit launched by a script, a Makefile, or `subprocess` from a file tool never
# passes through this hook at all. So the gate is ADVISORY against an uncooperative path and
# reliable only against a cooperative agent — it is not a security boundary, and the docs say so.
# Enforcement at the execution boundary (structured git plumbing, mediated refs) is host work, not
# plugin work.
SHELL_WRAPPER_PATTERN = r"(?i)^\s*(?:ba|z|fi|k|da)?sh(?:\.exe)?\s+-[a-z]*c\s+(.+)$"

# Tools whose arguments carry executable source rather than a path. They are blocked outright in the
# high lane (there is no edit gate to be "like" any more).
DEFAULT_CODE_TOOLS: list[str] = ["execute_code", "python_repl", "run_code", "code_interpreter"]

# Release-gate diff budget: how much of a change the Sol judge is shown in one prompt.
#
# This is a CAP, not a target, and its job is to force REVIEWABLE SLICES.
#
# History worth keeping, because each step looked like a fix and was not:
#   * 24,000 truncated 4 of 11 live reviews — the gate was asking for a verdict on a prefix.
#   * Raised to 750,000, then 1.6M, after real changes "could not be released at any smaller size".
#     That let a 1.03M-character diff pass as ONE review. The attempt to split it produced either an
#     unimportable package or a slice failing 15 tests — because the change had been BUILT as a
#     monolith and was only being cut up afterwards, so every cut crossed a layer the tests assert.
#   * 500,000 now, by operator decision. A large draft is unmanageable to review, so decomposability
#     is a design requirement rather than a post-hoc chore. A change that cannot be sliced along a
#     subsystem boundary was built wrong, and the gate says so instead of absorbing it.
#
# 500,000 chars is ~125k tokens at 4 chars/token: a substantial but tractable review. Changes over it
# are refused with a commit count and a subsystem grouping (see gates._split_guidance), so exceeding
# the cap costs a re-split, never an unreviewed commit.
DEFAULT_MAX_DIFF_CHARS = 500_000

# The smallest cap that will be honoured. The fail-closed check is what makes ANY cap safe; this floor
# only stops a stray value from shrinking a review below usefulness. Kept low enough that a genuine
# single-subsystem slice (a store change, a dashboard change) fits comfortably.
MIN_MAX_DIFF_CHARS = 40_000


@dataclass
class OrchestrateSettings:
    default_alias: str = "qwen4"
    max_parallel_subagents: int = 8
    qwen4_channels: int = 1
    qwen4_context: int = 131072
    swift1_channels: int = 1
    swift1_context: int = 262144
    #: Live context windows REPORTED BY THE ENDPOINT: {alias: tokens}.
    #:
    #: The endpoint owns this number, not config. A stored per-entry `context_length` goes stale the
    #: moment the engine is re-provisioned — measured here: config said 262,144 while /v1/models
    #: reported 524,288 for the same model. Empty when the catalogue is unreachable, in which case
    #: `effective_context_length` falls back to the configured value AND reports that it did.
    served_context: dict[str, int] = field(default_factory=dict)
    #: Live parallel capacity (total_slots) REPORTED BY THE ENDPOINT: {alias: slots}.
    #:
    #: The endpoint owns this number, not config. Every Basalt alias shares one endpoint and one
    #: slot count, so a discovered value applies to all of them. Empty when /props is unreachable,
    #: in which case `effective_channels` falls back to the configured value AND reports that it did.
    served_parallel: dict[str, int] = field(default_factory=dict)
    #: Model ids the local endpoint currently serves. Used to follow a re-provision instead of
    #: dispatching a stored id that now 404s.
    served_models: list[str] = field(default_factory=list)
    basalt_health_url: str = "http://127.0.0.1:8081/v1/models"
    basalt_probe_timeout_s: float = 0.75
    basalt_probe_ttl_s: float = 15.0
    offline_role_aliases: dict[str, str] = field(default_factory=lambda: dict(OFFLINE_ROLE_ALIASES))
    #: FILE-ONLY flag, not a Config control: when true the route advertises the ENDPOINT's live
    #: context window. Context is a model property, so the page has no knob for it; an operator can
    #: still set it in config.yaml. The removed surface was the per-route override, not this.
    pass_context_length_in_route: bool = False
    aliases: list[dict[str, Any]] = field(default_factory=lambda: [dict(t) for t in DEFAULT_ALIASES])
    role_default_aliases: dict[str, str] = field(default_factory=lambda: dict(ROLE_DEFAULT_ALIASES))
    #: role -> [alias, ...] (1..4). Stored as `role_chain`; when absent the role's chain IS the
    #: legacy pair (primary from role_default_aliases, then the Basalt-offline fallback), which is
    #: what the router walks today. `role_chain_for` is the one reader of that rule.
    role_chain: dict[str, list[str | None]] = field(default_factory=dict)
    #: aux task -> [alias, ...] (1..4), BY NAME. The host routes aux work from
    #: `auxiliary.<task>.{provider, model}`, so a chain is only an intent until the write path
    #: resolves its first enabled hop onto that pair. Kept here so the file has ONE spelling.
    aux_chain: dict[str, list[str | None]] = field(default_factory=dict)
    # Per-route disable toggles (model layer). A alias listed here is treated as unavailable by
    # routing: never dispatched, never charged, and the ladder falls through to the next candidate.
    # Stored as a list so the YAML stays human-editable; membership goes through disabled_alias_set().
    disabled_aliases: list[str] = field(default_factory=list)
    # Free aliases are metered by the provider per calendar month, independently per model.
    # {alias: cap}; 0 = unlimited. Enforced at dispatch by store.reserve_alias_slot().
    free_alias_monthly_cap: dict[str, int] = field(
        default_factory=lambda: dict(DEFAULT_FREE_ALIAS_MONTHLY_CAP)
    )
    # Where a capped free alias overflows: a alias name, or "" to refuse the task outright.
    free_alias_cap_overflow: str = "deepseek"
    # Per-alias window the cap is measured over: {"flint": "day", "beam": "day"}.
    free_alias_cap_period: dict[str, str] = field(
        default_factory=lambda: dict(DEFAULT_FREE_ALIAS_CAP_PERIOD))
    # What a Basalt-alias task does when the rig is ONLINE but already serving a request. See
    # BUSY_POLICIES: "prefer_other" reroutes to the next free non-Basalt alias, "queue_local" waits.
    busy_policy: str = "prefer_other"
    # Whether routing probes /slots for live occupancy. ON by default because reachability is not
    # availability: without it a batch is handed to a single-slot rig and serialises there, which is
    # the reported bug. OFF is for an engine that serves no /slots and would answer the bounded
    # liveness fallback with a spurious BUSY, and for embedding the router in a mock-only harness.
    basalt_load_probe: bool = True
    #: Consecutive test/build failures before a CATEGORY escalates. Keyed by category, never by a
    #: model name: `{"local": N, "supplemental": N, "main": N}`, each independently configurable.
    failure_thresholds: dict[str, int] = field(
        default_factory=lambda: dict(DEFAULT_FAILURE_THRESHOLDS))
    # Auxiliary task names. Named for the JOB, not the plugin: these are the release-gate judges, and
    # `orchestrate_fallback` said nothing about what it judged. Old names are still read (see
    # AUX_TASK_RENAMES) so an existing config.yaml keeps working without an edit.
    sol_task: str = "judge_sol"
    fallback_task: str = "judge_fallback"
    #: Which alias the single-shot judge runs on. Resolved THROUGH THE ALIAS TABLE at call time
    #: (`judge_route()`), so this may name a local Basalt alias, another provider, or the built-in
    #: Sol entry. An unknown name fails loudly instead of silently falling back to Sol.
    judge_alias: str = DEFAULT_JUDGE_ALIAS
    # Sol spend caps. 0 = no plugin-imposed limit: the provider quota is the real ceiling, and a
    # local counter only makes the gate refuse to try Sol. Set a positive number to restore gating.
    #
    # DEFAULT IS 0 BY DESIGN. Sol spend is USAGE-BASED: quality is the priority, and the provider
    # quota is the only ceiling that should apply. A local counter silently degrades reviews to
    # DeepSeek once spent, which trades away exactly the thing the gate exists to buy. Do not ship a
    # non-zero default here.
    #: Judge spend counters' call signature. BOTH ARE ALWAYS 0: the plugin never imposes a judge
    #: budget cap, and `store.budget_status(0, 0)` means "count only, never refuse". Config cannot
    #: raise them (a `sol_budget:` block is ignored with a warning), so the judge's own route/cost
    #: accounting survives without a second knob.
    sol_budget_per_day: int = 0
    sol_budget_per_week: int = 0
    # Auto-run the release review at the proof checkpoint (a green test/build). This spends Sol
    # WITHOUT being asked, and that is intended: the measured history is 17 of 17 judge_check calls
    # returning `stop` with substantive findings while 73 commits went through, because review only
    # happened when an agent was already blocked and the cheapest escape was `/orchestrate unlock`.
    # Reviewing when the evidence appears is what makes the judge useful.
    #
    # Because it is uncapped by default, the thing that bounds cost is MATERIALITY (the two thresholds
    # below) and one review per diff fingerprint — not a call counter.
    auto_review_enabled: bool = True
    auto_review_min_files: int = 3
    auto_review_min_lines: int = 40
    # Response-model patterns that prove the JUDGE answered rather than the auxiliary ladder's
    # silent fallback to the main provider. Empty = derive the pattern from the resolved judge
    # alias's model id (the default), so a judge pointed at any alias is verified against ITS model.
    # Matched against model-id segments, so `solar-mini` is NOT Sol.
    sol_model_patterns: list[str] = field(default_factory=list)
    edit_tools: list[str] = field(default_factory=lambda: list(DEFAULT_EDIT_TOOLS))
    code_tools: list[str] = field(default_factory=lambda: list(DEFAULT_CODE_TOOLS))
    shell_tools: list[str] = field(default_factory=lambda: list(DEFAULT_SHELL_TOOLS))
    # No read-only shell allowlist: it cannot be enforced soundly from a pre_tool_call hook, so it
    # is not claimed. The release gate over git commit/push is the high lane's control.
    high_risk_patterns: list[str] = field(default_factory=lambda: list(DEFAULT_HIGH_RISK_PATTERNS))
    test_command_pattern: str = DEFAULT_TEST_COMMAND_PATTERN
    commit_command_pattern: str = DEFAULT_COMMIT_COMMAND_PATTERN
    shell_wrapper_pattern: str = SHELL_WRAPPER_PATTERN
    max_diff_chars: int = DEFAULT_MAX_DIFF_CHARS
    max_output_chars: int = 8000
    # Plan-ledger gating. A judged, fingerprint-bound plan is a CONTROL, not a note: the failure mode
    # this plugin keeps producing is drift — a green suite while the requested behaviour is absent.
    #
    # `plan_gate_enabled` false is the escape hatch for a project that should not be plan-governed. It
    # is ON by default because a project with no ledger is reported as NOT plan-governed rather than
    # blocked, so enabling it costs nothing until a ledger exists.
    plan_gate_enabled: bool = True
    #: Explicit override for the plan file's location, relative to the repo root (or absolute).
    #: Empty = `<repo-root>/docs/REQUEST-LEDGER.md`.
    plan_file: str = ""
    enabled_by_default: bool = True

    def alias_map(self) -> dict[str, dict[str, Any]]:
        return {str(t["name"]): dict(t) for t in self.aliases if isinstance(t, dict) and t.get("name")}

    def judge_alias_map(self) -> dict[str, dict[str, Any]]:
        """The alias table as the JUDGE sees it: the configured aliases plus, under ONE rule
        (`judge_seed_applies`), the shipped `sol` entry.

        `sol` is a shipped ENTRY that the config may omit, so it is resolved through
        `effective_alias_entries` — the same helper the dashboard payload and its writer validate
        against — so removing or replacing the judge takes it out of this candidate set too,
        instead of a synthetic row resurrecting it. Any alias in this table may judge.
        """
        table: dict[str, dict[str, Any]] = {}
        for entry in effective_alias_entries(self.aliases, judge_alias=self.judge_alias):
            key = canonical_alias(str(entry.get("name")))
            table[key] = {**entry, "name": key}
        return table

    def judge_alias_names(self) -> list[str]:
        """Every alias name that may legally serve as the judge.

        The configured alias table plus the built-in single-shot judge entry (which is not a
        dispatchable alias and so does not live in `self.aliases`). The writer in
        `dashboard/_aggregate.py` validates against this same set through the alias table.
        """
        return sorted(self.judge_alias_map())

    def judge_route(self) -> dict[str, Any]:
        """Resolve the configured judge alias to its provider/model AT CALL TIME.

        This is the only reader of `judge_alias`. It goes through the alias table, so pointing the
        judge at a local Basalt alias or another provider is a config change, never a code change.
        An unknown alias raises `JudgeAliasError` naming the alias and every alias that exists —
        silently substituting Sol would make a typo look like a working gate.
        """
        wanted = str(self.judge_alias or "").strip() or DEFAULT_JUDGE_ALIAS
        table = self.judge_alias_map()
        key = canonical_alias(wanted)
        cfg = table.get(key)
        if cfg is None:
            raise JudgeAliasError(
                f"judge_alias={wanted!r} is not configured. Available aliases: "
                + ", ".join(self.judge_alias_names())
                + ". Set delegation.backends.orchestrate.judge_alias to one of them."
            )
        row = dict(cfg)
        row["name"] = key
        return row

    def judge_model_patterns(self, route: dict[str, Any] | None = None) -> list[str]:
        """Model-id patterns that prove the configured judge — not its fallback — answered.

        An explicit `sol_model_patterns` override wins. Otherwise the pattern is the resolved
        alias's own model id, which is what keeps this check meaningful when the judge is not Sol.
        """
        if self.sol_model_patterns:
            return list(self.sol_model_patterns)
        model = str((route or {}).get("model") or "").strip()
        return [model] if model else []

    def disabled_alias_set(self) -> set[str]:
        """Normalized (canonical + lowercased) set of disabled alias names.

        Store stays a list for human-editable YAML; callers ask membership here so
        casing, whitespace and legacy spellings are handled in one place.
        """
        return {
            canonical_alias(str(x)).strip().lower()
            for x in (self.disabled_aliases or [])
            if str(x).strip()
        }

    def role_chain_for(self, role: str) -> list[str | None]:
        """The role's chain POSITIONALLY: slot 0 primary … slot 3 escalation.

        Positions are the operator's intent, so an empty slot stays `None` here instead of being
        compacted: escalation-only `[None, None, None, 'deepseek']` must be walked as the
        escalation hop, not as a primary. Callers SKIP `None`.

        One reader for the back-compat rule: when `role_chain` is absent the chain is exactly
        [role_default_aliases[role], offline_role_aliases[role]] — the pair the router walks today.
        """
        chain = positional_chain(self.role_chain.get(str(role)) or [])
        if any(chain):
            return chain
        primary = str(self.role_default_aliases.get(str(role)) or "").strip()
        offline = str(self.offline_role_aliases.get(str(role)) or "").strip()
        # POSITIONAL fallback too: a maps-only config that names an offline fallback and NO primary
        # is `[None, offline]`, not `[offline]`. Compacting it would make the router treat the
        # fallback as the primary — the same promotion the stored-chain reader refuses.
        fallback: list[str | None] = [primary or None, offline or None]
        while fallback and fallback[-1] is None:
            fallback.pop()
        return fallback[:CHAIN_MAX_HOPS]

    def alias_chain_for(self, alias: str) -> list[str]:
        """The routing chain DECLARED on one alias ENTRY (primary/secondary/tertiary), else [].

        A chain is a per-entry route, not a role note: the Config routing box writes it on the
        entry, and the offline walk consults it after the role's own hops. Empty is a real answer
        (the entry declares no chain) — never a fabricated `[self]`.
        """
        entry = self.alias_map().get(canonical_alias(str(alias))) or {}
        return normalize_alias_chain(entry.get("chain"))

    def declared_escalation(self, alias: str) -> str:
        """The alias entry's declared escalation TARGET, or "" for category-order escalation.

        `escalation` is a field on the entry now; there is no separate top-level routing block.
        The value is returned verbatim so a caller can report a dangling target rather than
        silently falling back to the category ladder.
        """
        entry = self.alias_map().get(canonical_alias(str(alias))) or {}
        return str(entry.get("escalation") or "").strip()

    def basalt_alias_names(self) -> list[str]:
        """Every configured alias served by the local Basalt endpoint.

        Capability, not a hardcoded name: all Basalt aliases share one endpoint and one availability
        state, so routing asks this instead of comparing against the string "local". Renaming a Basalt
        alias in config used to silently disable the offline reroute and vision promotion.

        This answers a PROVIDER question (which aliases the one Basalt catalogue serves) and is used
        for the health probe and model-id resolution. It is NOT the definition of "local": category
        membership is a designation on the entry — see `local_alias_names`.
        """
        return [
            str(t["name"])
            for t in self.aliases
            if isinstance(t, dict)
            and t.get("name")
            and str(t.get("provider") or "") == BASALT_PROVIDER
        ]

    # ----------------------------------------------------------------------------- categories
    def alias_category_map(self) -> dict[str, str]:
        """{alias: category} for the configured table.

        The entry's own `category` wins. An entry written before categories existed inherits the
        shipped category of the alias it names (so a legacy config keeps routing as before), and
        anything still unclassified lands in `supplemental` — the middle rung, never silently the
        paid primary.
        """
        out: dict[str, str] = {}
        for entry in self.aliases:
            if not isinstance(entry, dict) or not entry.get("name"):
                continue
            name = str(entry["name"])
            declared = normalize_category(entry.get("category"))
            if not declared:
                declared = shipped_category_for(name, entry.get("provider"))
            out[name] = declared or "supplemental"
        return out

    def category_of(self, alias: Any) -> str:
        """The category *alias* belongs to, or "" for an alias this config does not define."""
        key = canonical_alias(str(alias or "").strip())
        return self.alias_category_map().get(key, "")

    def is_local_alias(self, name: Any) -> bool:
        """Whether *name* is designated `local`. A designation, not a provider check."""
        return self.category_of(name) == "local"

    def aliases_in_category(self, category: str) -> list[str]:
        """Configured aliases in *category*, cheapest capability first."""
        entries = self.alias_map()
        table = {
            name: {**entries.get(name, {}), "category": cat}
            for name, cat in self.alias_category_map().items()
        }
        return aliases_in_category(table, category)

    def local_alias_names(self) -> list[str]:
        """Every alias designated `local` — the single-slot, offline-checked rung."""
        return self.aliases_in_category("local")

    def exclusive_peers(self, name: str) -> frozenset[str]:
        """Local aliases that share *name*'s resident slot (same category AND same provider)."""
        category = self.category_of(name)
        if category != "local":
            return frozenset()
        entries = self.alias_map()
        mine = entries.get(canonical_alias(str(name))) or {}
        provider = str(mine.get("provider") or "").strip().lower()
        return frozenset(
            peer for peer in self.local_alias_names()
            if peer != canonical_alias(str(name))
            and str((entries.get(peer) or {}).get("provider") or "").strip().lower() == provider
        )

    def failure_threshold_for(self, alias_or_category: str) -> int:
        """The failure threshold for a CATEGORY (or for the category an alias belongs to).

        Never keyed off a model name: a tripped threshold is a property of the rung, so pointing the
        main category at a different paid model does not change when it trips.
        """
        key = str(alias_or_category or "").strip().lower()
        category = key if key in CATEGORIES else self.category_of(key)
        value = (self.failure_thresholds or {}).get(category)
        n = DEFAULT_FAILURE_THRESHOLDS.get(category, 2)
        if value is not None:
            try:
                n = int(value)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                pass
        return max(1, int(n))

    def deadlock_fail_threshold(self) -> int:
        """Failures at which the whole ladder is considered stuck (local + main rungs).

        The two ends of the ladder, not a sum over every category: `supplemental` sits between them
        and its threshold governs when to leave IT, not when the ladder has failed as a whole.

        ONE ORDERING GUARD: the ladder cannot be declared dead before the main rung was ever
        recommended, so an operator who raises `supplemental` past `local + main` gets the deadlock
        point one failure after that recommendation instead of a deadlock that swallows it. With the
        shipped thresholds (and any sane ordering) this is exactly `local + main`.
        """
        return max(
            self.failure_threshold_for("local") + self.failure_threshold_for("main"),
            self.main_escalation_threshold() + 1,
        )

    def main_escalation_threshold(self) -> int:
        """Consecutive failures at which the banner may recommend the MAIN rung.

        The `supplemental` threshold governs the step the middle rung is responsible for, so a
        main-rung recommendation needs BOTH rungs cleared: `max(local, supplemental)`.

        This is what keeps the supplemental control alive. With the shipped defaults (2/2) the two
        rungs trip together and escalation goes straight to `main`, exactly as before. Raise only
        `supplemental` and the recommendation moves to the new number, with a real intermediate step
        (move to the supplemental rung) in between — so changing that one control changes a
        decision instead of being saved and ignored.
        """
        return max(
            self.failure_threshold_for("local"),
            self.failure_threshold_for("supplemental"),
        )

    #: Back-compat readers for code that predates categories (the runtime's failure counter).
    #: They resolve THROUGH the categories, so there is one stored number per category and no
    #: vendor-keyed knob survives anywhere.
    @property
    def local_fail_threshold(self) -> int:
        return self.failure_threshold_for("local")

    @property
    def deepseek_fail_threshold(self) -> int:
        return self.failure_threshold_for("main")

    def escalation_candidates(
        self,
        current: Any,
        *,
        eligible: Callable[[str], bool] | None = None,
        include_same: bool = False,
    ) -> list[str]:
        """Aliases a task on `current` may climb INTO, in category order.

        Only LATER categories are offered (local -> supplemental -> main); `include_same` prepends
        the remaining aliases of the current category for callers that are choosing an ALTERNATIVE
        rather than an escalation. `eligible` is the role/capability filter — the successor is chosen
        by category order among the aliases that can actually take this task, never by a name.
        """
        key = canonical_alias(str(current or "").strip())
        category = self.category_of(key)
        if category not in CATEGORIES:
            return []
        idx = CATEGORIES.index(category)
        ordered: list[str] = []
        if include_same:
            ordered.extend(self.aliases_in_category(category))
        for later in CATEGORIES[idx + 1:]:
            ordered.extend(self.aliases_in_category(later))
        out: list[str] = []
        for name in ordered:
            if not name or name == key or name in out:
                continue
            if eligible is not None and not eligible(name):
                continue
            out.append(name)
        return out

    def escalation_successor(
        self, current: Any, *, eligible: Callable[[str], bool] | None = None
    ) -> str | None:
        """The next rung for an exhausted/tripped alias, or None when there is nowhere to go.

        A DECLARED `escalation` on the entry wins: it is the operator's explicit target, and the
        Config routing box writes it there. It must still name a real, different, eligible alias —
        a dangling or self-referential target falls back to category order instead of dead-ending.
        """
        key = canonical_alias(str(current or "").strip())
        declared = self.declared_escalation(key)
        if declared:
            target = canonical_alias(declared)
            if target and target != key and target in self.alias_map():
                if eligible is None or eligible(target):
                    return target
        candidates = self.escalation_candidates(current, eligible=eligible)
        return candidates[0] if candidates else None

    # ----------------------------------------------------------------------- declared capability
    def vision_capable_aliases(self) -> list[str]:
        """Aliases whose OWN entry declares image support (a view of `supports_vision`)."""
        table = self.alias_map()
        return [
            name for name, entry in table.items() if bool(entry.get("supports_vision"))
        ]

    def vision_alternatives(self, alias: Any) -> list[str]:
        """Vision-capable destinations for *alias*, same category first, then later, then earlier."""
        key = canonical_alias(str(alias or "").strip())
        category = self.category_of(key)
        idx = CATEGORIES.index(category) if category in CATEGORIES else 1
        order = [*CATEGORIES[idx:], *CATEGORIES[:idx]]
        out: list[str] = []
        for cat in order:
            for name in self.aliases_in_category(cat):
                if name == key or name in out:
                    continue
                entry = self.alias_map().get(name) or {}
                if entry.get("supports_vision"):
                    out.append(name)
        return out

    def approval_allowed_aliases(self) -> frozenset[str]:
        """Aliases that may perform an approval, from the DECLARED `approval_capable` field."""
        table = self.judge_alias_map()
        return frozenset(
            name for name, entry in table.items() if entry.get("approval_capable")
        )

    def approval_dispatchable_aliases(self) -> frozenset[str]:
        """Approval-capable aliases that can actually be spawned (not single-shot)."""
        table = self.judge_alias_map()
        return frozenset(
            name for name in self.approval_allowed_aliases()
            if not (table.get(name) or {}).get("single_shot")
        )

    def approval_fallback_order(self) -> tuple[str, ...]:
        """Approval-capable aliases ordered by their declared `approval_rank`."""
        table = self.judge_alias_map()
        return tuple(sorted(
            self.approval_allowed_aliases(),
            key=lambda n: (int((table.get(n) or {}).get("approval_rank", 99)), n),
        ))

    def live_context_length(self, alias: str) -> int | None:
        """The context window the endpoint REPORTS for this alias, or None if unknown.

        The endpoint is the source of truth for how much context a model has. A stored per-entry
        `context_length` goes stale the moment the operator re-provisions the engine — measured on
        this host: config said 262,144 while /v1/models reported 524,288 for the same model, so a
        route advertised half the context the model actually had.

        Returns None rather than a guess when the endpoint is unreachable or the model is not in its
        catalogue, so callers can fall back to the configured value and SAY they did. Silently
        substituting a number is how a wrong figure becomes indistinguishable from a right one.
        """
        return self.served_context.get(str(alias))

    def live_parallel_capacity(self, alias: str) -> int | None:
        """The parallel slot count the endpoint REPORTS for this alias, or None if unknown."""
        value = self.served_parallel.get(str(alias))
        try:
            n = int(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return None
        return n if n > 0 else None

    def effective_channels(self, alias: str) -> tuple[int, str]:
        """(channels, source) for *alias*, where source is "endpoint" or "config".

        An EXPLICIT per-alias value typed in config ALWAYS wins over a value discovered from the
        endpoint: the user wants to CONTROL this number (qwen4 may serve 1 or 8 agents), so a
        discovered `total_slots` must never silently override a number they typed. Discovery is
        used only when no explicit value is present; a safe default of 1 is used otherwise.

        Precedence:
          1. an explicit per-alias `channels` key in the alias entry (config) -- wins;
          2. the endpoint's discovered `total_slots` (endpoint);
          3. a legacy flat `qwen4_channels` default when present for a qwen4 alias (config);
          4. 1 (config).
        """
        cfg = self.alias_map().get(str(alias)) or {}
        # 1. explicit per-alias config value wins, even over a discovered endpoint value.
        if "channels" in cfg:
            try:
                stored = int(cfg.get("channels"))  # type: ignore[arg-type]
            except (TypeError, ValueError):
                stored = 0
            if stored > 0:
                return int(stored), "config"
        # 2. endpoint-discovered value.
        live = self.live_parallel_capacity(alias)
        if live is not None and live > 0:
            return int(live), "endpoint"
        # 3. legacy flat default (qwen4 only), when no alias-level value and no discovery.
        if str(alias).startswith("qwen4") and int(self.qwen4_channels or 0) > 0 and "channels" not in cfg:
            return int(self.qwen4_channels), "config"
        # 4. safe default.
        return 1, "config"

    def effective_context_length(self, alias: str) -> tuple[int | None, str]:
        """(context_length, source) for *alias*.

        Source is one of:
          * "endpoint"  -- the local engine reported it (preferred). The /props
                            `default_generation_settings.n_ctx` is authoritative over the
                            stale `meta.n_ctx` that /v1/models carries, so it is consulted
                            first; the /v1/models value is used only when /props is down.
          * "config"    -- a per-alias `context_length` typed in config (deprecated fallback).
          * "unknown"   -- neither the endpoint nor config states a window. NO number is
                            fabricated (in particular the global `local_context_window`
                            is NEVER returned as a per-alias answer).

        The /props reader is bounded and fail-soft: a short timeout, {} on ANY failure. It
        never raises into a dispatch path.
        """
        alias = str(alias)
        cfg = self.alias_map().get(alias) or {}
        configured_model = str(cfg.get("model") or "")
        # PURE LOOKUP — no network here.
        #
        # `/props` and `/v1/models` are read ONCE per settings load (`_with_live_catalogue`) and folded
        # into `served_context`; this accessor only reports what was already discovered. It used to
        # call `/props` directly, which made a property-style method perform HTTP: slow on every
        # caller, impossible to test deterministically, and it silently overrode an injected
        # `served_context` in tests with whatever the live rig happened to be serving.
        #
        # Precedence: the endpoint's discovered value for THIS alias, then a configured
        # `context_length` (deprecated fallback), then an explicit "unknown". The global
        # `local_context_window` is NEVER returned as a per-alias answer.
        live = self.live_context_length(alias)
        if isinstance(live, int) and live > 0:
            return int(live), "endpoint"
        raw_cfg = cfg.get("context_length")
        try:
            stored = int(raw_cfg) if raw_cfg is not None else 0
        except (TypeError, ValueError):
            stored = 0
        if stored > 0:
            return int(stored), "config"
        # 4. Nothing available: say so explicitly rather than fabricating a number.
        return None, "unknown"

    def resolve_model(self, alias: str) -> tuple[str, str]:
        """(model_id, source) for *alias*, where source is "endpoint" or "config".

        The configured id is a snapshot of which quant was resident when it was written. Re-provisioning
        changes the id — measured on this host: config held `qwen4-35b-a3b-256k`, the endpoint began
        serving `qwen4-35b-a3b-512k`, and the stale id answered HTTP 404 on /v1/completions. Every
        dispatch to that alias then failed while the dashboard still showed a healthy model.

        Resolution order:
          1. the configured id, if the endpoint actually serves it (exact — never guess when certain);
          2. the endpoint's own id when exactly ONE served id shares the alias's architecture stem
             after removing a context suffix, so a re-provision is followed instead of 404ing;
          3. the configured id, untouched, when the catalogue is unreachable or ambiguous. Staying with
             the configured value keeps the failure visible (a 404 names the wrong id) instead of
             silently dispatching to a model the operator did not choose.

        ONLY Basalt aliases resolve this way. A cloud provider's catalogue is a different namespace
        entirely — `deepseek/deepseek-v4.1-flash` has no HTTP 404 to catch, and a slash-check is no
        protection for a bare id — so every non-local alias is left exactly as configured.
        """
        cfg = (self.alias_map().get(str(alias)) or {})
        configured = str(cfg.get("model") or "").strip()
        if not self.is_basalt_alias(str(alias)):
            return configured, "config"
        served = [str(m) for m in (self.served_models or ()) if m]
        if not served or not configured:
            return configured, "config"
        if configured in served:
            return configured, "endpoint"
        candidate = _match_reprovisioned_model(configured, served)
        if candidate:
            return candidate, "endpoint"
        return configured, "config"

    def is_basalt_alias(self, name: str) -> bool:
        return name in self.basalt_alias_names()

    def resolved_alias_map(self) -> dict[str, dict[str, Any]]:
        """`alias_map()` with each local alias's model id RESOLVED against the endpoint.

        `alias_map()` returns the CONFIGURED rows verbatim, which is right for editing and wrong for
        anything that keys off a model id. Measured consequence: after a re-provision the vision
        probe cached on `alias_name|qwen4-35b-a3b-256k|url` while every dispatch used
        `qwen4-35b-a3b-512k`, so the probe answered for a model that would never receive the task —
        and it stored that answer under a key nothing would look up again once config was corrected.

        `route_task` already resolves before dispatch, so routing itself was correct; this closes the
        remaining readers that were handed the raw map. Use this anywhere the id is USED. Keep using
        `alias_map()` where the id is EDITED, because a resolved id must never be written back to
        config as if the operator had chosen it.
        """
        out: dict[str, dict[str, Any]] = {}
        for name, cfg in (self.alias_map() or {}).items():
            row = dict(cfg)
            if self.is_basalt_alias(name):
                resolved, source = self.resolve_model(name)
                configured = str(row.get("model") or "")
                if resolved and resolved != configured:
                    row["configured_model"] = configured
                    row["model"] = resolved
                row["model_source"] = source
            out[name] = row
        return out


def _match_reprovisioned_model(configured: str, served: list[str]) -> str | None:
    """The single served id that is *configured* with only its context suffix changed, else None.

    Deliberately exact. A Basalt quant id carries its context size as a trailing token
    (`...-256k` -> `...-512k`) and the architecture stem otherwise does not change, so the comparison
    strips that one token from both sides and requires COMPLETE equality of what remains.

    A prefix/startswith match is not used: `qwen4-35b-a3b2-512k` would then satisfy
    `qwen4-35b-a3b-256k`, which is a different architecture. Ambiguity (two survivors) also returns
    None, because guessing between them is how work lands on a model nobody chose.
    """
    target = _stem(configured)
    if not target:
        return None
    matches = [m for m in served if _stem(m) == target]
    if len(matches) == 1 and matches[0] != configured:
        return matches[0]
    return None


def _stem(model_id: str) -> str:
    """*model_id* with ONE trailing context/size token removed (`256k`, `512k`, `1m`, `65536`).

    Removing exactly one token keeps the rest of the id significant, which is what makes the
    comparison safe: `qwen4-35b-a3b-256k` and `qwen4-35b-a3b2-256k` must NOT collapse to one stem.
    """
    parts = str(model_id).strip().split("-")
    if len(parts) < 2:
        return ""
    tail = parts[-1].lower()
    digits = tail.rstrip("km")          # "256k" -> "256", "1m" -> "1", "a3b" -> "a3b"
    if digits.isdigit() and digits != tail:   # required a suffix, so a bare "256" is not a size token
        return "-".join(parts[:-1])
    return "-".join(parts)


def parse_served_catalogue(payload: Any) -> tuple[list[str], dict[str, int]]:
    """(all served ids, {model_id: context_tokens}) from a /v1/models payload.

    Also accepts a /props payload (single object with `default_generation_settings.n_ctx`,
    `model_alias`, `total_slots`): in that case the resident model's window is taken from
    `/props`, which is authoritative over the stale `meta.n_ctx` that `/v1/models` carries.

    The two are returned SEPARATELY on purpose. Deriving the id list from the context map silently
    dropped every model whose window was missing or unparseable, which could hide an exact match or
    make two same-stem ids look unique. A model can be served and simply not state a window.
    """
    # /props payload: prefer its n_ctx over the stale /v1/models meta.
    if isinstance(payload, Mapping) and "default_generation_settings" in payload:
        ids: list[str] = []
        windows: dict[str, int] = {}
        model_alias = payload.get("model_alias") or payload.get("model")
        dgs = payload.get("default_generation_settings")
        dgs = dgs if isinstance(dgs, Mapping) else {}
        try:
            n = int(dgs.get("n_ctx"))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            n = 0
        if model_alias and n > 0:
            mid = str(model_alias)
            ids.append(mid)
            windows[mid] = n
        return ids, windows
    ids = []  # reset
    windows = {}
    rows = payload.get("data") if isinstance(payload, Mapping) else None
    if not isinstance(rows, list):
        return ids, windows
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        model_id = row.get("id") or row.get("model")
        if not model_id:
            continue
        model_id = str(model_id)
        if model_id not in ids:
            ids.append(model_id)
        meta = row.get("meta")
        meta = meta if isinstance(meta, Mapping) else {}
        for value in (meta.get("n_ctx"), row.get("context_length"),
                      row.get("max_context"), meta.get("context_length")):
            try:
                n = int(value)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                continue
            if n > 0:
                windows[model_id] = n
                break
    return ids, windows


def parse_served_context(payload: Any) -> dict[str, int]:
    """{model_id: context_tokens} from a /v1/models payload.

    Anything unparseable is skipped rather than defaulted — a wrong context figure is worse than a
    missing one, because a missing one falls back to config and SAYS so.
    """
    return parse_served_catalogue(payload)[1]


def served_catalogue_from_url(url: str, timeout_s: float = 1.5) -> tuple[list[str], dict[str, int]]:
    """Fetch the catalogue and return (all ids, {id: context}). Never raises; ([], {}) on failure.

    Prefers /props' `default_generation_settings.n_ctx` over the stale `/v1/models` meta when /props
    is available; falls back to the models endpoint only if /props is unavailable.
    """
    try:
        import json as _json
        import urllib.request

        # First try /props for the authoritative context window.
        props_payload = None
        try:
            props_payload = served_props_from_url(url, timeout_s=timeout_s)
        except Exception:
            props_payload = None

        ids: list[str] = []
        windows: dict[str, int] = {}
        # Fetch models endpoint.
        try:
            req = urllib.request.Request(str(url), headers={"Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                body = resp.read()
            parsed = _json.loads(body.decode("utf-8", "replace"))
            ids, windows = parse_served_catalogue(parsed)
        except Exception:
            ids, windows = [], {}

        # Prefer /props context if available.
        try:
            props = served_props_from_url(url, timeout_s=timeout_s)
        except Exception:
            props = {}
        if isinstance(props, Mapping) and props.get("n_ctx"):
            mid = props.get("model_alias")
            if mid:
                mid = str(mid)
                windows[mid] = int(props["n_ctx"])
                if mid not in ids:
                    ids.append(mid)
        return ids, windows
    except Exception:
        return [], {}


def parse_props(payload: Any) -> dict[str, Any]:
    """Parse a /props payload into {model_alias, n_ctx, total_slots}. Empty values on failure."""
    out: dict[str, Any] = {}
    if not isinstance(payload, Mapping):
        return out
    model_alias = payload.get("model_alias") or payload.get("model")
    if model_alias:
        out["model_alias"] = str(model_alias)
    dgs = payload.get("default_generation_settings")
    dgs = dgs if isinstance(dgs, Mapping) else {}
    try:
        n = int(dgs.get("n_ctx"))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        n = 0
    if n > 0:
        out["n_ctx"] = n
    try:
        ts = int(payload.get("total_slots"))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        ts = 0
    if ts > 0:
        out["total_slots"] = ts
    return out


def parse_served_parallel(payload: Any) -> dict[str, int]:
    """{model_id: total_slots} from a /props payload. Empty on failure."""
    info = parse_props(payload)
    ts = info.get("total_slots")
    mid = info.get("model_alias")
    if isinstance(ts, int) and ts > 0 and mid:
        return {str(mid): int(ts)}
    if isinstance(ts, int) and ts > 0:
        return {"total_slots": int(ts)}
    return {}


def props_from_url(url: str, timeout_s: float = 0.75) -> dict[str, Any]:
    """Fetch /props. Never raises; {} on failure."""
    return served_props_from_url(url, timeout_s=timeout_s)


def served_props_from_url(url: str, timeout_s: float = 0.75) -> dict[str, Any]:
    """Fetch /props. Never raises; {} on failure."""
    try:
        import json as _json
        import urllib.request

        target = str(url).strip()
        if not target:
            return {}
        # derive /props url from a models/health url
        base = target
        for suffix in ("/v1/models", "/models", "/v1", "/health"):
            if base.endswith(suffix):
                base = base[: -len(suffix)]
                break
        props_url = base.rstrip("/") + "/props"
        req = urllib.request.Request(props_url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            body = resp.read()
        parsed = _json.loads(body.decode("utf-8", "replace"))
        return parse_props(parsed) if isinstance(parsed, Mapping) else {}
    except Exception:
        return {}


def served_parallel_from_url(url: str, timeout_s: float = 1.5) -> dict[str, int]:
    """Fetch parallel capacity. Never raises; {} on failure."""
    try:
        info = served_props_from_url(url, timeout_s=timeout_s)
    except Exception:
        info = {}
    ts = info.get("total_slots") if isinstance(info, Mapping) else None
    mid = info.get("model_alias") if isinstance(info, Mapping) else None
    if isinstance(ts, int) and ts > 0 and mid:
        return {str(mid): int(ts)}
    if isinstance(ts, int) and ts > 0:
        return {"total_slots": int(ts)}
    return {}


def served_context_from_url(url: str, timeout_s: float = 1.5) -> dict[str, int]:
    """Fetch the catalogue and return {model_id: context}. Never raises; {} on any failure."""
    return served_catalogue_from_url(url, timeout_s=timeout_s)[1]


def _as_bool(value: Any, default: bool = False) -> bool:
    """Coerce a config value to bool, treating the STRING 'false' as False.

    ``bool("false")`` is True, and the host passes config values through as literal strings when
    an env placeholder is unresolved, so a documented `enabled_by_default: false` could switch the
    plugin ON.
    """
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off", ""):
        return False
    return default


def extract_backend_block(raw_config: Any) -> dict[str, Any]:
    """Extract delegation.backends.orchestrate from full config, delegation section, or backend block."""
    if not isinstance(raw_config, dict):
        return {}
    delegation = raw_config.get("delegation")
    if isinstance(delegation, dict):
        backends = delegation.get("backends")
        if isinstance(backends, dict) and isinstance(backends.get("orchestrate"), dict):
            return dict(backends["orchestrate"])
    backends = raw_config.get("backends")
    if isinstance(backends, dict) and isinstance(backends.get("orchestrate"), dict):
        return dict(backends["orchestrate"])
    # Treat any non-empty dict as the block. The old sentinel-name check silently returned {}
    # for a backend block that customised only other keys (a caps-only or escalation-only config),
    # so every override was replaced by defaults. `load_settings(block)` passes exactly this shape.
    if isinstance(raw_config, dict) and raw_config:
        return dict(raw_config)
    return {}


_CATALOGUE_CACHE: dict[str, tuple[float, list[str], dict[str, int]]] = {}
#: When a read FAILED, remember when. A failure is not reusable data, but forgetting it immediately
#: made the router SLOWEST EXACTLY WHEN DEGRADED: with the engine down every `load_settings()` paid
#: the full probe timeout (measured 3035 ms) because nothing was cached, and `load_settings` runs per
#: route — so each subagent and each test paid it again. A short negative window collapses a burst of
#: calls into one probe while still noticing recovery within seconds.
_CATALOGUE_MISS: dict[str, float] = {}
_CATALOGUE_MISS_TTL_S = 8.0
#: How long a catalogue read is reused. `load_settings` is called per request, and probing the engine
#: on every call made the plugin slow and non-deterministic (a momentarily busy engine made the local
#: aliases look offline). This is the same reason the health monitor has a TTL.
_CATALOGUE_TTL_S = 15.0


def _catalogue(url: str) -> tuple[list[str], dict[str, int]]:
    """(all served ids, {id: context}) for *url*, cached briefly. Never raises."""
    if not url:
        return [], {}
    now = time.monotonic()
    cached = _CATALOGUE_CACHE.get(url)
    if cached and (now - cached[0]) < _CATALOGUE_TTL_S:
        return list(cached[1]), dict(cached[2])
    missed_at = _CATALOGUE_MISS.get(url)
    if missed_at is not None and (now - missed_at) < _CATALOGUE_MISS_TTL_S:
        # Recently confirmed unreachable: report "nothing served" WITHOUT paying the probe again.
        # Callers already treat an empty result as "no endpoint truth" and fall back to config, so
        # this changes only latency, never correctness — and it is what keeps a downed engine from
        # stalling every route in the plugin.
        return [], {}
    ids, windows = served_catalogue_from_url(url, timeout_s=0.75)
    if ids:
        _CATALOGUE_CACHE[url] = (now, list(ids), dict(windows))
        _CATALOGUE_MISS.pop(url, None)
    else:
        _CATALOGUE_MISS[url] = now
    return ids, windows


_PROPS_CACHE: dict[str, tuple[float, dict]] = {}
#: SEPARATE from `_CATALOGUE_MISS` on purpose. Sharing one dict couples two independent endpoints: if
#: `/v1/models` answered but `/props` 404'd, the props miss would suppress a HEALTHY catalogue read and
#: make the plugin report "nothing served" for an engine that was serving fine.
_PROPS_MISS: dict[str, float] = {}


def _props_cached(url: str) -> dict:
    """`served_props_from_url` behind the same short caches as the catalogue.

    `/props` is the authoritative source for context and parallel capacity, but it is a NETWORK call
    and `_with_live_catalogue` runs on every `load_settings()`. Called directly it added a second
    full-timeout probe to every settings load — measured 761 ms per load with the engine down, ON TOP
    of the catalogue miss, i.e. the same class of bug as the uncached failure above. Cache the hit and
    remember the miss so a downed engine costs one probe, not one per route.
    """
    if not url:
        return {}
    now = time.monotonic()
    cached = _PROPS_CACHE.get(url)
    if cached and (now - cached[0]) < _CATALOGUE_TTL_S:
        return dict(cached[1])
    missed_at = _PROPS_MISS.get(url)
    if missed_at is not None and (now - missed_at) < _CATALOGUE_MISS_TTL_S:
        return {}
    try:
        props = served_props_from_url(url, timeout_s=0.75)
    except Exception:
        props = {}
    if isinstance(props, dict) and props:
        _PROPS_CACHE[url] = (now, dict(props))
        _PROPS_MISS.pop(url, None)
    else:
        _PROPS_MISS[url] = now
        props = {}
    return props


def _with_live_catalogue(s: "OrchestrateSettings") -> "OrchestrateSettings":
    """Attach what the local endpoint REPORTS (model ids + context windows) to *s*.

    Called on every load path, including the default one: the early `return` for an empty block used
    to skip this, so an unconfigured install — and any test passing `None` — silently lost endpoint
    truth and fell back to built-in defaults.

    The id list is the catalogue's OWN list, not the context map's keys: a served model that states no
    window is still served, and dropping it could hide an exact match or make two same-stem ids look
    unique.

    Bounded and fail-soft: a short timeout, and a failure simply leaves both maps empty. Every
    consumer then uses the configured value AND reports that it did, so a stale number is never
    passed off as a live one. A slow catalogue must never stall a route.
    """
    ids, served = _catalogue(str(s.basalt_health_url or ""))
    if ids:
        s.served_models = list(ids)
        by_name: dict[str, int] = {}
        for alias in s.aliases:
            if not isinstance(alias, dict):
                continue
            name = str(alias.get("name"))
            tokens = served.get(str(alias.get("model") or ""))
            # The configured id can be STALE after a re-provision (`...-256k` -> `...-512k`), so fall back
            # to the id the resolver actually chose. Keying only on the configured id is why a re-provision
            # left the context at the old window while dispatch moved to the new model.
            if not (isinstance(tokens, int) and tokens > 0):
                resolved, source = s.resolve_model(name)
                if source == "endpoint":
                    tokens = served.get(resolved)
            if isinstance(tokens, int) and tokens > 0:
                by_name[name] = tokens
        s.served_context = by_name
    # Parallel capacity from /props (total_slots), applied to every Basalt alias sharing the endpoint.
    # Through the cache: this runs on EVERY load_settings, so a direct call costs a probe per route.
    props = _props_cached(str(s.basalt_health_url or ""))
    if isinstance(props, Mapping):
        ts = props.get("total_slots")
        try:
            ts_int = int(ts)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            ts_int = 0
        if ts_int > 0:
            s.served_parallel = {name: ts_int for name in s.basalt_alias_names()}
        # Prefer /props n_ctx for the resident model alias.
        if props.get("n_ctx") and props.get("model_alias"):
            mid = str(props["model_alias"])
            nctx = int(props["n_ctx"])
            for alias in s.aliases:
                if not isinstance(alias, dict):
                    continue
                name = str(alias.get("name"))
                resolved, _src = s.resolve_model(name)
                if resolved == mid or str(alias.get("model") or "") == mid:
                    s.served_context[name] = nctx
    return s


def load_settings(raw_config: Any = None) -> OrchestrateSettings:
    block = extract_backend_block(raw_config)
    # Retired surfaces are MIGRATED OUT below, so capture what the operator actually wrote before
    # that happens: the warning for an ignored key has to see the key it is warning about.
    retired_present = {k: block.get(k) for k in RETIRED_CONFIG_KEYS if k in block}
    # Say so BEFORE the empty-block early return: a config that carried ONLY a retired key must
    # still hear that the key is gone rather than load silently with built-in defaults.
    if retired_present.get("sol_budget"):
        warnings.warn(
            "orchestrate: `sol_budget` was removed and is ignored — the plugin never imposes a "
            "judge budget cap. Judge spend is still counted; the provider quota is the only limit.",
            stacklevel=2,
        )
    # A legacy block is rewritten onto the current key names before defaults are
    # applied, so the rest of the loader sees one spelling only.
    block = normalize_legacy_keys(block)
    s = OrchestrateSettings()
    if not block:
        # Default path still gets endpoint truth: an install with no orchestrate block must know what
        # the local engine actually serves rather than advertising the built-in defaults.
        return _with_live_catalogue(s)

    if block.get("default_alias"):
        s.default_alias = str(block["default_alias"])
    if "max_parallel_subagents" in block:
        s.max_parallel_subagents = max(1, min(16, int(block["max_parallel_subagents"])))
    elif "local_max_parallel" in block:
        s.max_parallel_subagents = max(1, min(16, int(block["local_max_parallel"])))
    if "qwen4_channels" in block:
        s.qwen4_channels = max(1, int(block["qwen4_channels"]))
    if block.get("basalt_health_url"):
        s.basalt_health_url = str(block["basalt_health_url"])
    if "basalt_probe_timeout_s" in block:
        s.basalt_probe_timeout_s = max(0.1, float(block["basalt_probe_timeout_s"]))
    if "basalt_probe_ttl_s" in block:
        s.basalt_probe_ttl_s = max(0.0, float(block["basalt_probe_ttl_s"]))
        # This ONE knob controls TWO things: how long a `/slots` probe is cached, and whether the
        # local-seat lease exists at all (`delegation._claim_local_slot` returns early at `ttl <= 0`).
        # An operator setting it to 0 to mean "always probe fresh" therefore also turns the one-slot
        # guarantee ADVISORY — qwen4/swift exclusivity then rests entirely on what a live probe happens
        # to report. The behaviour is a legitimate opt-out (tests rely on it), so warn rather than
        # override: a silent capacity downgrade is the failure mode worth preventing.
        if s.basalt_probe_ttl_s <= 0:
            warnings.warn(
                "basalt_probe_ttl_s is 0: local-seat leases are DISABLED, so qwen4/swift exclusivity "
                "is advisory only (a concurrent burst may over-admit the single local pack). Set a "
                "positive value (default 15.0) to keep admission enforced.",
                RuntimeWarning,
                stacklevel=2,
            )
    if isinstance(block.get("offline_role_aliases"), dict):
        merged_off = dict(OFFLINE_ROLE_ALIASES)
        for k, v in block["offline_role_aliases"].items():
            merged_off[str(k)] = v.strip() if isinstance(v, str) else ""
        s.offline_role_aliases = merged_off
        # The previously shipped example mapped `scout` to `beam`. An installation still carrying
        # that value keeps spending the 1M model on cheap research, which is exactly what the
        # re-aliasing removed. Warn rather than silently override: an intentional override is
        # legitimate, but the operator should know the default changed.
        legacy = block["offline_role_aliases"]
        if str(legacy.get("scout", "")).strip().lower() == "beam":
            warnings.warn(
                "orchestrate: offline_role_aliases.scout is 'beam' (the previous default). Scout work "
                "is Basalt-class and now defaults to 'flint' — same intelligence class, 4x the "
                "context, and it keeps Beam free for long-context work. This override is still "
                "honoured; remove it or set it to 'flint' to adopt the new ladder.",
                stacklevel=2,
            )
    if "pass_context_length_in_route" in block:
        s.pass_context_length_in_route = _as_bool(block["pass_context_length_in_route"])

    # The alias list key is `aliases`. A legacy block has already been rewritten onto it
    # by normalize_legacy_keys, which also dropped the pre-rename spelling, so there
    # is no second read to fall back on.
    raw_aliases = block.get("aliases")
    if isinstance(raw_aliases, list) and raw_aliases:
        s.aliases = [dict(t) for t in raw_aliases if isinstance(t, dict) and t.get("name")]
        # CAPABILITY DEFAULTS TRAVEL WITH THE ALIAS, NOT ITS NAME. A config written before
        # `approval_capable` existed still gets it for the shipped aliases, and an entry that already
        # declares the field (including a renamed or repointed one) keeps its own value.
        for _entry in s.aliases:
            # RETIRED per-entry keys are read for nothing. `paid` duplicates the billing class and a
            # per-route context cap duplicates the MODEL property, so neither may survive as a live
            # field; `chain` is normalized once, here, so every reader sees the same list shape.
            for _dead in ("paid", "ctx_len"):
                _entry.pop(_dead, None)
            _chain = normalize_alias_chain(_entry.get("chain"))
            if _chain:
                _entry["chain"] = _chain
            else:
                _entry.pop("chain", None)
            _shipped = DEFAULT_ALIAS_ENTRIES.get(canonical_alias(str(_entry.get("name"))))
            if not _shipped:
                continue
            for _cap in ("approval_capable", "approval_rank", "single_shot"):
                if _cap not in _entry and _cap in _shipped:
                    _entry[_cap] = _shipped[_cap]
            # A CATEGORY is a field on the entry. An entry written before categories existed inherits
            # the shipped one it used to behave as, but ONLY while it still points at the shipped
            # provider: a hosted alias that reuses a shipped NAME (a `qwen4` on a relay) is a
            # different route and must not inherit the local rung, or it is probed at the local rig,
            # judged offline, and promoted to the paid primary before its own cap/vision logic runs.
            # An unclassified entry is defaulted by `alias_category_map` to `supplemental`, never
            # `main` — the decision is delegated to `shipped_category_for` so the provider check
            # lives in ONE place.
            if "category" not in _entry:
                _inherited = shipped_category_for(
                    _entry.get("name"), _entry.get("provider")
                )
                if _inherited:
                    _entry["category"] = _inherited
        # Derive the Basalt probe URL and window from whichever aliases are Basalt-served, not from a
        # alias literally named "local". The old name check meant a renamed alias lost both.
        basalt = [t for t in s.aliases if str(t.get("provider") or "") == BASALT_PROVIDER]
        primary = basalt[0] if basalt else None
        if primary and "basalt_health_url" not in block:
            if primary.get("health_url"):
                s.basalt_health_url = str(primary["health_url"])
            elif primary.get("base_url"):
                s.basalt_health_url = str(primary["base_url"]).rstrip("/") + "/models"
    elif block.get("basalt_health_url"):
        for t in s.aliases:
            if str(t.get("provider") or "") == BASALT_PROVIDER:
                t["health_url"] = s.basalt_health_url

    if isinstance(block.get("disabled_aliases"), list):
        s.disabled_aliases = [str(x) for x in block["disabled_aliases"]]

    raw_online = block.get("role_default_aliases")
    raw_offline = block.get("offline_role_aliases")
    if isinstance(raw_online, Mapping):
        for role, alias in raw_online.items():
            s.role_default_aliases[str(role)] = alias.strip() if isinstance(alias, str) else ""
            if not isinstance(raw_offline, Mapping) or role not in raw_offline:
                s.offline_role_aliases[str(role)] = ""
    if isinstance(raw_offline, Mapping):
        for role in raw_offline:
            if not isinstance(raw_online, Mapping) or role not in raw_online:
                s.role_default_aliases[str(role)] = ""

    # Chains are stored BY NAME, so they need no alias resolution here — the dispatcher and the
    # write-through resolver both read the alias table themselves. A malformed chain is dropped
    # rather than guessed at: an empty role falls back to the legacy pair, which is a real answer.
    #
    # AND CHAINS ARE POSITIONAL. Slot 0 is primary, slot 3 is escalation; a hole in slot 0 means
    # "the operator left primary empty", not "shift the next hop up". `positional_chain` keeps
    # every filled slot at its index and trims only TRAILING empties.
    for _chain_key in ("role_chain", "aux_chain"):
        _raw_chains = block.get(_chain_key)
        if isinstance(_raw_chains, dict):
            _clean: dict[str, list[str | None]] = {}
            for _name, _chain in _raw_chains.items():
                _items = positional_chain(_chain)
                if _items:
                    _clean[str(_name)] = _items
            setattr(s, _chain_key, _clean)

    if isinstance(block.get("free_alias_monthly_cap"), dict):
        # START from the defaults and MERGE. Replacing the whole map dropped every alias the
        # override did not mention (`{"flint": 250}` deleted beam's cap), and `continue` on an
        # unparseable value REMOVED the alias — and a alias absent from the map is UNMETERED, so
        # `flint: "1000 req"` turned a capped alias into unlimited free usage.
        caps: dict[str, int] = dict(DEFAULT_FREE_ALIAS_MONTHLY_CAP)
        for k, v in block["free_alias_monthly_cap"].items():
            try:
                caps[str(k)] = max(0, int(v))
            except (TypeError, ValueError):
                # Keep the default entry for this alias rather than deleting the cap.
                continue
        s.free_alias_monthly_cap = caps
    if "free_alias_cap_overflow" in block:
        s.free_alias_cap_overflow = str(block.get("free_alias_cap_overflow") or "")
    if "busy_policy" in block:
        # Validated here, not at dispatch, so a bad value is visible in the config view rather than
        # silently behaving as the default while the file says something else.
        policy = str(block.get("busy_policy") or "").strip().lower()
        if policy in BUSY_POLICIES:
            s.busy_policy = policy
        elif policy:
            warnings.warn(
                f"orchestrate: busy_policy={policy!r} is not one of {', '.join(BUSY_POLICIES)}; "
                f"using 'prefer_other', which reroutes a second task off a busy local rig.",
                stacklevel=2,
            )
    if "basalt_load_probe" in block:
        s.basalt_load_probe = _as_bool(block["basalt_load_probe"], default=True)
    # `free_alias_request_cap` was display-only and is superseded by free_alias_monthly_cap.
    # Accepted and ignored so an existing config does not fail to load.

    # A judge BUDGET CAP is never imposed. The provider quota is the only ceiling; a local counter
    # only makes the gate refuse to try the judge at all, silently reviewing with a weaker model.
    # The counters themselves stay (the judge's own route/cost accounting is intact) — only the
    # brake is gone, so an old `sol_budget:` block is read for nothing and does not cap a call.
    if "auto_review_enabled" in block:
        s.auto_review_enabled = _as_bool(block["auto_review_enabled"], default=True)
    if "auto_review_min_files" in block:
        s.auto_review_min_files = max(1, int(block["auto_review_min_files"]))
    if "auto_review_min_lines" in block:
        s.auto_review_min_lines = max(1, int(block["auto_review_min_lines"]))
    # Also allow a nested auto_review block for style parity with sol_budget.
    auto_review = block.get("auto_review")
    if isinstance(auto_review, dict):
        if "enabled" in auto_review:
            s.auto_review_enabled = _as_bool(auto_review["enabled"], default=True)
        if "min_files" in auto_review:
            s.auto_review_min_files = max(1, int(auto_review["min_files"]))
        if "min_lines" in auto_review:
            s.auto_review_min_lines = max(1, int(auto_review["min_lines"]))

    if "free_alias_request_cap" in block:
        # Superseded by free_alias_monthly_cap; accepted and ignored for backwards compatibility.
        pass
    if "readonly_commands" in block:
        # The read-only shell allowlist was removed because it cannot be enforced soundly. Warn
        # rather than fail: an existing config must still load, but the operator needs to know the
        # restriction is no longer applied.
        warnings.warn(
            "orchestrate: `readonly_commands` is ignored — the read-only shell allowlist was "
            "removed because a pre_tool_call hook cannot enforce it. Shell writes are no longer "
            "restricted by that list; the release gate over git commit/push is unaffected.",
            stacklevel=2,
        )

    # The old `escalation:` block is GONE: one threshold per category lives in
    # `failure_thresholds`, and a stale block must not become a second knob.
    raw_thresholds = block.get("failure_thresholds")
    if isinstance(raw_thresholds, Mapping):
        # The current shape: {local: N, supplemental: N, main: N}. An unknown category is DROPPED
        # rather than coerced — the writer refuses it, and a load must not invent a rung.
        for _cat, _count in raw_thresholds.items():
            _category = normalize_category(_cat)
            if not _category:
                continue
            try:
                s.failure_thresholds[_category] = max(1, int(_count))
            except (TypeError, ValueError):
                continue

    # Accept either the current or the pre-rename key, and canonicalise the VALUE too: a config that
    # still says `sol_task: orchestrate_sol` must resolve to the task the plugin actually registers.
    if block.get("sol_task"):
        s.sol_task = canonical_aux_task(str(block["sol_task"]))
    if block.get("fallback_task"):
        s.fallback_task = canonical_aux_task(str(block["fallback_task"]))
    # The judge alias is resolved against the alias table at call time; here we only store the NAME.
    if block.get("judge_alias"):
        s.judge_alias = str(block["judge_alias"]).strip()
    if isinstance(block.get("free_alias_cap_period"), dict):
        merged = dict(DEFAULT_FREE_ALIAS_CAP_PERIOD)
        for k, v in block["free_alias_cap_period"].items():
            period = str(v or "").strip().lower()
            if period in ("day", "daily", "month", "monthly"):
                merged[str(k)] = "day" if period.startswith("day") else "month"
        s.free_alias_cap_period = merged

    if isinstance(block.get("sol_model_patterns"), list) and block["sol_model_patterns"]:
        s.sol_model_patterns = [str(x) for x in block["sol_model_patterns"]]
    if isinstance(block.get("edit_tools"), list):
        s.edit_tools = [str(x) for x in block["edit_tools"]]
    if isinstance(block.get("shell_tools"), list):
        s.shell_tools = [str(x) for x in block["shell_tools"]]
    if isinstance(block.get("high_risk_patterns"), list):
        s.high_risk_patterns = [str(x) for x in block["high_risk_patterns"]]
    if block.get("test_command_pattern"):
        s.test_command_pattern = str(block["test_command_pattern"])
    if block.get("commit_command_pattern"):
        s.commit_command_pattern = str(block["commit_command_pattern"])
    if "max_diff_chars" in block:
        s.max_diff_chars = max(MIN_MAX_DIFF_CHARS, int(block["max_diff_chars"]))
    if "max_output_chars" in block:
        s.max_output_chars = max(1000, int(block["max_output_chars"]))
    if "plan_gate_enabled" in block:
        s.plan_gate_enabled = _as_bool(block["plan_gate_enabled"], default=True)
    if block.get("plan_file"):
        s.plan_file = str(block["plan_file"])
    if "enabled_by_default" in block:
        s.enabled_by_default = _as_bool(block["enabled_by_default"], default=True)

    return _with_live_catalogue(s)
