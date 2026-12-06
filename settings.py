"""Configuration defaults and loader for the 7-tier orchestrate plugin."""

from __future__ import annotations

import warnings
from dataclasses import dataclass, field
from typing import Any

# Verified against this host's providers:
#  * `commandcode` is the named provider (base https://api.commandcode.ai/provider/v1,
#    COMMANDCODE_API_KEY). There is no `custom:command_code` entry, and the vendor-prefixed
#    `CommandCode/...` ids are rejected by the endpoint with 400 "not supported".
#  * Basalt is the named custom provider `custom:basalt` and takes BARE model ids
#    (`qwen4-35b-a3b-256k`); a `basalt/` prefix 404s.
#  * Recursive Flint 1.1 and Reflection Beam 1.0 Contributor are served by Command Code
#    (not OpenRouter) and are text-only — see `VISION_CAPABLE_TIERS`.
DEFAULT_TIERS: list[dict[str, Any]] = [
    {
        "name": "qwen4",
        "description": (
            "ULTRA-FAST WORKER. Local Basalt Qwen4-35B-A3B at 256k, vision, free. Fastest "
            "single-task worker, ONE task at a time. Mutually exclusive with swift — the rig holds "
            "one profile at a time."
        ),
        "provider": "custom:basalt",
        "model": "qwen4-35b-a3b-256k",
        "base_url": "http://127.0.0.1:8081/v1",
        "api_key": "no-key-required",
        "context_length": 262144,
        "health_url": "http://127.0.0.1:8081/v1/models",
        "billing": "unmetered",
        "supports_vision": True,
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
        "model": "swift15-nvfp4-lamina-256k",
        "base_url": "http://127.0.0.1:8081/v1",
        "api_key": "no-key-required",
        "context_length": 262144,
        "health_url": "http://127.0.0.1:8081/v1/models",
        "billing": "unmetered",
        "supports_vision": True,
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
    },
]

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
# A tier may declare `billing` explicitly. Kept as a mapping so the split, the alerts and the Config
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

DEFAULT_BILLING: dict[str, str] = {
    str(t["name"]): normalize_billing(t.get("billing") or "unmetered") for t in DEFAULT_TIERS
}
# Sol is the single-shot judge on the Codex Plus plan, and is not a dispatchable tier.
DEFAULT_BILLING["sol"] = "plan"

METERED_TIERS: frozenset[str] = frozenset(
    name for name, cls in DEFAULT_BILLING.items() if cls == "metered"
)
PLAN_TIERS: frozenset[str] = frozenset(
    name for name, cls in DEFAULT_BILLING.items() if cls == "plan"
)

# Provider prefix marking a tier as served by the local Basalt rig. Every Basalt tier shares ONE
# endpoint and ONE availability state: when it is down, all of them are unreachable together. That
# is why routing keys off this capability rather than a hardcoded tier name — a config rename used
# to silently disable both the offline reroute and vision promotion.
BASALT_PROVIDER = "custom:basalt"

# Basalt tiers that are SIBLINGS: the same physical box, differing only in the loaded model pack.
# Escalation never moves between them — a failure on one is a failure on the hardware, so the retry
# climbs to a different provider instead of the other local model.
#
# MORE IMPORTANTLY, THEY SHARE ONE RESIDENT SLOT. The rig holds exactly ONE profile at a time:
# issuing a request for the non-resident model DOES swap it in, at ~20-25s per switch. An earlier
# reading of HTTP 500 "KV pool has no room" came from a differently configured engine and does not
# apply here. So dispatch must not alternate them in one batch — the reload costs more than the work
# — and a retry must never bounce from one to the other for the same reason.
BASALT_SIBLING_TIERS: dict[str, frozenset[str]] = {
    "qwen4": frozenset({"swift"}),
    "swift": frozenset({"qwen4"}),
}

#: The exclusive local pair, in preference order. `EXCLUSIVE_LOCAL_TIERS[a]` are the tiers that must
#: NOT be dispatched concurrently with `a`.
EXCLUSIVE_LOCAL_TIERS: dict[str, frozenset[str]] = BASALT_SIBLING_TIERS

#: What to do with a Basalt-tier task when the rig is ONLINE but already serving a request.
#:
#:   "prefer_other"  reroute to the next free non-Basalt tier (default). The rig reports BUSY on
#:                   /slots while it generates; queueing behind that is how a two-task batch turned
#:                   into a 40s wait with one model doing all of it.
#:   "queue_local"   keep the local tier and wait for the slot. Explicit, never implicit: a task
#:                   that cares about staying local says so, and its label says it was queued.
BUSY_POLICIES: tuple[str, ...] = ("prefer_other", "queue_local")

#: Model aliases that must NOT be called. Matched as WHOLE alias names, never substrings: the
#: legitimate alias contains a `-np`-like segment, so a substring ban disabled the tier we
#: actually run. The retired experiment is the bare `swift15-iq3_xxs-np8-65k`, and the duplicate
#: `qwen4-35b-a3b` (single-slot copy of the same pack, which also collides on its conversation
#: folder). The user's rule is: one plain profile per family.
BANNED_MODEL_ALIASES: frozenset[str] = frozenset({
    "swift15-iq3_xxs-np8-65k",   # np8 multi-slot experiment
    "qwen3.8-fn-nvfp4-dq6_k",    # unused pack
})

#: Previous tier names, mapped to their current identity. A config written before the rename still
#: says `qwen4x4`/`swiftx1`; resolving through this keeps routing and escalation working instead of
#: treating those as unknown tiers (which silently sends a local failure to the most expensive rung).
LEGACY_TIER_ALIASES: dict[str, str] = {
    "qwen4x4": "qwen4",
    "swiftx1": "swift",
    # Even older names. The live ledger still carries `local` (6 dispatches) and `deep` (1) from
    # before these tiers were split; without an alias, canonical_tier returns them unchanged, they
    # are not rungs and not roles, and next_tier() returns None — so a FAILING task on those names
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


def exclusive_conflicts(tiers: "list[str] | set[str] | tuple[str, ...]") -> list[tuple[str, str]]:
    """Pairs in *tiers* that share one resident slot.

    The rig holds ONE Basalt model pack at a time. Asking for the other one DOES swap it in —
    measured on this host: swift -> qwen4 -> swift all returned HTTP 200, at 24.8s / 19.9s / 24.5s.
    (An earlier reading of HTTP 500 "the KV pool has no room" came from a differently configured
    engine.) So a batch containing both is not impossible, it is expensive: every alternation pays a
    full ~20-25s model reload, and they still serialize behind one slot. Worth splitting so the
    cheap tier's work does not wait behind a reload it did not need.

    Returns the offending pairs so a caller can either drop one or run them sequentially.
    """
    seen = {canonical_tier(t) for t in tiers}
    out: list[tuple[str, str]] = []
    for tier in seen:
        for peer in EXCLUSIVE_LOCAL_TIERS.get(tier, frozenset()):
            if peer in seen and (peer, tier) not in out:
                out.append((tier, peer))
    return out


def canonical_tier(name: str | None) -> str:
    """Resolve a tier name to its current identity."""
    key = str(name or "").strip()
    return LEGACY_TIER_ALIASES.get(key, key)


# Tiers that accept image inputs. Flint and Beam are text-only APIs: an image sent to either is
# dropped. Membership here is a CLAIM only; `delegation._tier_supports_vision` re-checks the tier's
# own `supports_vision` flag and, for Basalt, what the endpoint reports as actually resident.
VISION_CAPABLE_TIERS: tuple[str, ...] = ("qwen4", "swift", "deepseek")

# Vision-capable tier a text-only tier falls back to when a task carries images. DeepSeek is
# preferred (1M ctx, so a Beam-sized task keeps its window). Basalt tiers may map to each other so a
# 256k image task is not down-scoped to a smaller window when Swift is online.
VISION_FALLBACK_TIER: dict[str, str] = {
    # Cheapest vision-capable destination first. deepseek (Flash) is the paid fallback and the only
    # vision-capable paid tier — a reroute must never pick a costlier model on its own.
    "flint": "deepseek",
    "beam": "deepseek",
    "qwen4": "swift",
    "swift": "qwen4",
}

# Default tier for each team role when Basalt is ONLINE.
# ROLE DEFAULTS ARE LOCAL. `flint` is deliberately NOT a role default and NOT a ladder rung: it is
# an ALTERNATIVE to qwen4 of the same intelligence class, not a better tier to reach for.
#
# Why this matters: flint is capped at 1000 API REQUESTS a month, and that cap counts every tool
# call a child makes, not every task delegated. Routing work to flint because it has more context
# burned 243 of those 1000 on a single audit batch that Basalt would have done for free. So flint
# exists for exactly two reasons — Basalt is offline, or light PARALLELISM while Basalt holds its
# one resident slot — and never as the main routing.
ROLE_DEFAULT_TIERS: dict[str, str] = {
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
# hardest thinking in the system to the same 262k free tier as a grep sweep is a quality cliff, and
# it is the difference between "Basalt is down" costing a little time or costing the answer.
# thinker is already on beam, so it does not move.
#: Per-tier API-REQUEST caps the plugin enforces, as {tier: cap}. 0 means "no plugin-imposed cap".
#: solar-mini ships free on the Nous plan, whose quota is the real ceiling and is not exposed as a
#: request count, so inventing a number here would refuse work that is actually free.
#:
#: PERIOD MATTERS AND IS NOT THE SAME FOR EVERY TIER: flint and beam allow 1000 requests PER DAY.
#: Treating that as a month's allowance understated pressure by up to 30x — the same 1000 looked like
#: a month's budget on the one day it was actually exhausted.
DEFAULT_FREE_TIER_MONTHLY_CAP: dict[str, int] = {"flint": 1000, "beam": 1000, "solar": 0}

#: What each cap is measured over. A tier absent here defaults to "month".
DEFAULT_FREE_TIER_CAP_PERIOD: dict[str, str] = {"flint": "day", "beam": "day", "solar": "month"}

OFFLINE_ROLE_TIERS: dict[str, str] = {
    # SOLAR FIRST, FLINT SECOND. Both are free text-only alternatives to qwen4, but solar carries
    # 524k against flint's 262k — on a long research sweep that is the difference between one
    # compaction and three. Flint remains the configured second fallback (`_pick_offline_tier`).
    "scout": "solar",         # 524k: research sweeps are the case where the window actually binds
    "worker": "solar",        # mapped mechanical edits: same class, and less compaction mid-batch
    "coder": "solar",         # the local model's overflow, so coding follows Basalt down
    "thinker": "beam",        # already Beam; Basalt going offline does not change it
    # specialist/reviewer fall to BEAM, never flint: they are the strongest roles below Sol, and
    # dropping them to the weakest free tier is a quality cliff, not a fallback.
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


@dataclass
class OrchestrateSettings:
    default_tier: str = "qwen4"
    max_parallel_subagents: int = 8
    qwen4_channels: int = 1
    qwen4_context: int = 131072
    swift1_channels: int = 1
    swift1_context: int = 262144
    local_context_window: int = 262144
    basalt_health_url: str = "http://127.0.0.1:8081/v1/models"
    basalt_probe_timeout_s: float = 0.75
    basalt_probe_ttl_s: float = 15.0
    local_offline_tier: str = "solar"
    offline_role_tiers: dict[str, str] = field(default_factory=lambda: dict(OFFLINE_ROLE_TIERS))
    pass_context_length_in_route: bool = False
    tiers: list[dict[str, Any]] = field(default_factory=lambda: [dict(t) for t in DEFAULT_TIERS])
    role_default_tiers: dict[str, str] = field(default_factory=lambda: dict(ROLE_DEFAULT_TIERS))
    # Free tiers are metered by the provider per calendar month, independently per model.
    # {tier: cap}; 0 = unlimited. Enforced at dispatch by store.reserve_tier_slot().
    free_tier_monthly_cap: dict[str, int] = field(
        default_factory=lambda: dict(DEFAULT_FREE_TIER_MONTHLY_CAP)
    )
    # Where a capped free tier overflows: a tier name, or "" to refuse the task outright.
    free_tier_cap_overflow: str = "deepseek"
    # Per-tier window the cap is measured over: {"flint": "day", "beam": "day"}.
    free_tier_cap_period: dict[str, str] = field(
        default_factory=lambda: dict(DEFAULT_FREE_TIER_CAP_PERIOD))
    # What a Basalt-tier task does when the rig is ONLINE but already serving a request. See
    # BUSY_POLICIES: "prefer_other" reroutes to the next free non-Basalt tier, "queue_local" waits.
    busy_policy: str = "prefer_other"
    # Whether routing probes /slots for live occupancy. ON by default because reachability is not
    # availability: without it a batch is handed to a single-slot rig and serialises there, which is
    # the reported bug. OFF is for an engine that serves no /slots and would answer the bounded
    # liveness fallback with a spurious BUSY, and for embedding the router in a mock-only harness.
    basalt_load_probe: bool = True
    local_fail_threshold: int = 2
    deepseek_fail_threshold: int = 2
    # Auxiliary task names. Named for the JOB, not the plugin: these are the release-gate judges, and
    # `orchestrate_fallback` said nothing about what it judged. Old names are still read (see
    # AUX_TASK_RENAMES) so an existing config.yaml keeps working without an edit.
    sol_task: str = "judge_sol"
    fallback_task: str = "judge_fallback"
    # Sol spend caps. 0 = no plugin-imposed limit: the provider quota is the real ceiling, and a
    # local counter only makes the gate refuse to try Sol. Set a positive number to restore gating.
    sol_budget_per_day: int = 0
    sol_budget_per_week: int = 0
    # Response-model substrings that prove a call was answered by the Sol gate rather than by the
    # auxiliary ladder's silent fallback to the main provider (Sol 429s on an exhausted plan).
    # Matched against model-id segments, so `solar-mini` is NOT Sol.
    sol_model_patterns: list[str] = field(default_factory=lambda: ["gpt-6.2-sol"])
    edit_tools: list[str] = field(default_factory=lambda: list(DEFAULT_EDIT_TOOLS))
    code_tools: list[str] = field(default_factory=lambda: list(DEFAULT_CODE_TOOLS))
    shell_tools: list[str] = field(default_factory=lambda: list(DEFAULT_SHELL_TOOLS))
    # No read-only shell allowlist: it cannot be enforced soundly from a pre_tool_call hook, so it
    # is not claimed. The release gate over git commit/push is the high lane's control.
    high_risk_patterns: list[str] = field(default_factory=lambda: list(DEFAULT_HIGH_RISK_PATTERNS))
    test_command_pattern: str = DEFAULT_TEST_COMMAND_PATTERN
    commit_command_pattern: str = DEFAULT_COMMIT_COMMAND_PATTERN
    shell_wrapper_pattern: str = SHELL_WRAPPER_PATTERN
    max_diff_chars: int = 24000
    max_output_chars: int = 8000
    enabled_by_default: bool = True

    def tier_map(self) -> dict[str, dict[str, Any]]:
        return {str(t["name"]): dict(t) for t in self.tiers if isinstance(t, dict) and t.get("name")}

    def basalt_tier_names(self) -> list[str]:
        """Every configured tier served by the local Basalt endpoint.

        Capability, not a hardcoded name: all Basalt tiers share one endpoint and one availability
        state, so routing asks this instead of comparing against the string "local". Renaming a Basalt
        tier in config used to silently disable the offline reroute and vision promotion.
        """
        return [
            str(t["name"])
            for t in self.tiers
            if isinstance(t, dict)
            and t.get("name")
            and str(t.get("provider") or "") == BASALT_PROVIDER
        ]

    def is_basalt_tier(self, name: str) -> bool:
        return name in self.basalt_tier_names()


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


def load_settings(raw_config: Any = None) -> OrchestrateSettings:
    block = extract_backend_block(raw_config)
    s = OrchestrateSettings()
    if not block:
        return s

    if block.get("default_tier"):
        s.default_tier = str(block["default_tier"])
    if "max_parallel_subagents" in block:
        s.max_parallel_subagents = max(1, min(16, int(block["max_parallel_subagents"])))
    elif "local_max_parallel" in block:
        s.max_parallel_subagents = max(1, min(16, int(block["local_max_parallel"])))
    if "qwen4_channels" in block:
        s.qwen4_channels = max(1, int(block["qwen4_channels"]))
    if "local_context_window" in block:
        s.local_context_window = max(4096, int(block["local_context_window"]))
    if block.get("basalt_health_url"):
        s.basalt_health_url = str(block["basalt_health_url"])
    if "basalt_probe_timeout_s" in block:
        s.basalt_probe_timeout_s = max(0.1, float(block["basalt_probe_timeout_s"]))
    if "basalt_probe_ttl_s" in block:
        s.basalt_probe_ttl_s = max(0.0, float(block["basalt_probe_ttl_s"]))
    if block.get("local_offline_tier"):
        s.local_offline_tier = str(block["local_offline_tier"])
    if isinstance(block.get("offline_role_tiers"), dict):
        merged_off = dict(OFFLINE_ROLE_TIERS)
        for k, v in block["offline_role_tiers"].items():
            merged_off[str(k)] = str(v)
        s.offline_role_tiers = merged_off
        # The previously shipped example mapped `scout` to `beam`. An installation still carrying
        # that value keeps spending the 1M model on cheap research, which is exactly what the
        # re-tiering removed. Warn rather than silently override: an intentional override is
        # legitimate, but the operator should know the default changed.
        legacy = block["offline_role_tiers"]
        if str(legacy.get("scout", "")).strip().lower() == "beam":
            warnings.warn(
                "orchestrate: offline_role_tiers.scout is 'beam' (the previous default). Scout work "
                "is Basalt-class and now defaults to 'flint' — same intelligence class, 4x the "
                "context, and it keeps Beam free for long-context work. This override is still "
                "honoured; remove it or set it to 'flint' to adopt the new ladder.",
                stacklevel=2,
            )
    if "pass_context_length_in_route" in block:
        s.pass_context_length_in_route = _as_bool(block["pass_context_length_in_route"])

    if isinstance(block.get("tiers"), list) and block["tiers"]:
        s.tiers = [dict(t) for t in block["tiers"] if isinstance(t, dict) and t.get("name")]
        # Derive the Basalt probe URL and window from whichever tiers are Basalt-served, not from a
        # tier literally named "local". The old name check meant a renamed tier lost both.
        basalt = [t for t in s.tiers if str(t.get("provider") or "") == BASALT_PROVIDER]
        primary = basalt[0] if basalt else None
        if primary and "basalt_health_url" not in block:
            if primary.get("health_url"):
                s.basalt_health_url = str(primary["health_url"])
            elif primary.get("base_url"):
                s.basalt_health_url = str(primary["base_url"]).rstrip("/") + "/models"
        # Respect an explicit top-level `local_context_window`. This used to run unconditionally
        # and silently overwrite it, so the documented key was dead for any config that also
        # listed `tiers` — and the wrong window was reported to the user and the turn context.
        if primary and primary.get("context_length") and "local_context_window" not in block:
            s.local_context_window = int(primary["context_length"])
    elif block.get("basalt_health_url"):
        for t in s.tiers:
            if str(t.get("provider") or "") == BASALT_PROVIDER:
                t["health_url"] = s.basalt_health_url

    if isinstance(block.get("role_default_tiers"), dict):
        merged = dict(ROLE_DEFAULT_TIERS)
        for k, v in block["role_default_tiers"].items():
            merged[str(k)] = str(v)
        s.role_default_tiers = merged

    if isinstance(block.get("free_tier_monthly_cap"), dict):
        # START from the defaults and MERGE. Replacing the whole map dropped every tier the
        # override did not mention (`{"flint": 250}` deleted beam's cap), and `continue` on an
        # unparseable value REMOVED the tier — and a tier absent from the map is UNMETERED, so
        # `flint: "1000 req"` turned a capped tier into unlimited free usage.
        caps: dict[str, int] = dict(DEFAULT_FREE_TIER_MONTHLY_CAP)
        for k, v in block["free_tier_monthly_cap"].items():
            try:
                caps[str(k)] = max(0, int(v))
            except (TypeError, ValueError):
                # Keep the default entry for this tier rather than deleting the cap.
                continue
        s.free_tier_monthly_cap = caps
    if "free_tier_cap_overflow" in block:
        s.free_tier_cap_overflow = str(block.get("free_tier_cap_overflow") or "")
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
    # `free_tier_request_cap` was display-only and is superseded by free_tier_monthly_cap.
    # Accepted and ignored so an existing config does not fail to load.

    sol_budget = block.get("sol_budget")
    if isinstance(sol_budget, dict):
        if "per_day" in sol_budget:
            s.sol_budget_per_day = max(0, int(sol_budget["per_day"]))
        if "per_week" in sol_budget:
            s.sol_budget_per_week = max(0, int(sol_budget["per_week"]))

    if "free_tier_request_cap" in block:
        # Superseded by free_tier_monthly_cap; accepted and ignored for backwards compatibility.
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

    esc = block.get("escalation")
    if isinstance(esc, dict):
        if "local_fail_threshold" in esc:
            s.local_fail_threshold = max(1, int(esc["local_fail_threshold"]))
        if "deepseek_fail_threshold" in esc:
            s.deepseek_fail_threshold = max(1, int(esc["deepseek_fail_threshold"]))

    # Accept either the current or the pre-rename key, and canonicalise the VALUE too: a config that
    # still says `sol_task: orchestrate_sol` must resolve to the task the plugin actually registers.
    if block.get("sol_task"):
        s.sol_task = canonical_aux_task(str(block["sol_task"]))
    if block.get("fallback_task"):
        s.fallback_task = canonical_aux_task(str(block["fallback_task"]))
    if isinstance(block.get("free_tier_cap_period"), dict):
        merged = dict(DEFAULT_FREE_TIER_CAP_PERIOD)
        for k, v in block["free_tier_cap_period"].items():
            period = str(v or "").strip().lower()
            if period in ("day", "daily", "month", "monthly"):
                merged[str(k)] = "day" if period.startswith("day") else "month"
        s.free_tier_cap_period = merged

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
        s.max_diff_chars = max(2000, int(block["max_diff_chars"]))
    if "max_output_chars" in block:
        s.max_output_chars = max(1000, int(block["max_output_chars"]))
    if "enabled_by_default" in block:
        s.enabled_by_default = _as_bool(block["enabled_by_default"], default=True)

    return s
