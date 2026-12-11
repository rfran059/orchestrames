"""7-alias Hermes DelegationProvider with live Basalt health AND load probing, offline rerouting,
task-level escalation, single-slot local exclusivity, and image-aware routing (Flint/Beam are
text-only)."""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable

from .health import BasaltHealthMonitor
from .settings import (
    thinking_options,
    APPROVAL_ALLOWED_ALIASES,
    APPROVAL_DISPATCHABLE_ALIASES,
    APPROVAL_FALLBACK_ORDER,
    APPROVAL_ROLES,
    BUSY_POLICIES,
    CATEGORIES,
    DEFAULT_ALIAS_CATEGORY,
    DEFAULT_BILLING,
    DEFAULT_FREE_ALIAS_CAP_PERIOD,
    OrchestrateSettings,
    VISION_CAPABLE_ALIASES,
    canonical_alias,
    exclusive_conflicts,
    load_settings,
    normalize_billing,
)

try:
    from agent.delegation_provider import DelegationProvider, DelegationRouteError  # type: ignore
except Exception:

    class DelegationRouteError(RuntimeError):
        pass

    class DelegationProvider:  # type: ignore
        @property
        def name(self) -> str:
            raise NotImplementedError

        def settings(self, config: dict[str, Any]) -> dict[str, Any]:
            backends = (config or {}).get("backends") or {}
            block = backends.get(self.name)
            return dict(block) if isinstance(block, dict) else {}


#: Load states. `unknown` is a first-class outcome, not a synonym for idle or busy: an inconclusive
#: probe must not move work off the cheap local alias, and must not be reported as if it were sure.
LOAD_IDLE = "idle"
LOAD_BUSY = "busy"
LOAD_UNKNOWN = "unknown"


@dataclass(frozen=True)
class LoadProbe:
    """What the local rig is doing RIGHT NOW, not merely whether it answers.

    The health probe answers "can I reach it", which is why two simultaneous scout tasks both got a
    local route and then serialised behind one slot. `is_processing` on /slots is the occupancy
    signal that makes the second dispatch's decision correct.
    """

    #: LOAD_IDLE / LOAD_BUSY / LOAD_UNKNOWN.
    state: str
    #: Slots the engine advertises. This is the REAL local ceiling (1 on this rig, measured), so it is
    #: read rather than hardcoded — a 4-slot engine must not be treated as single-slot.
    slots: int = 0
    #: Slots currently generating.
    busy_slots: int = 0
    #: The profile in memory. A request for a different one pays a ~20-25s reload even when idle.
    loaded_model: str = ""
    #: Where the answer came from: "slots", "liveness" or "" (unknown).
    source: str = ""
    detail: str = ""

    @property
    def busy(self) -> bool:
        return self.state == LOAD_BUSY

    @property
    def idle(self) -> bool:
        return self.state == LOAD_IDLE



def _usable_id(task: "dict[str, Any]") -> str | None:
    """A genuine per-dispatch identifier, or None.

    Sol's finding: `(lambda _v: str(_v).strip() or None)(None)` yields the STRING "None", so a task with
    no id fields wrote a literal fake identity. That broke the legacy fallback for every route that did
    carry one (an identified stop could no longer pair with it) and made every id-less dispatch look
    like the SAME child.

    `session_id` is deliberately excluded: it names the parent conversation, shared by all sibling
    dispatches, so it is not an identity. The value is returned untruncated because the reader compares
    for equality.
    """
    for key in ("dispatch_id", "subagent_id", "task_id", "child_session_id"):
        raw = task.get(key)
        if raw is None or isinstance(raw, bool):
            continue
        text = str(raw).strip()
        if text and text.lower() not in ("none", "null"):
            return text
    return None


def _alias_category(name: Any, settings: Any = None) -> str:
    """The category *name* is designated into, resolved through *settings* when available.

    One reader for every routing decision: a category is a field on the alias entry, so nothing here
    compares a model or provider name. Falls back to the shipped designation table when a caller has
    no settings object (pure-function helpers used directly by tests).
    """
    key = canonical_alias(str(name or "").strip())
    if settings is not None:
        getter = getattr(settings, "category_of", None)
        if callable(getter):
            try:
                cat = str(getter(key) or "")
            except Exception:
                cat = ""
            if cat:
                return cat
    return DEFAULT_ALIAS_CATEGORY.get(key, "")


def _approval_allowed(settings: Any = None) -> frozenset[str]:
    """Aliases that may run an approval: the shipped capability table plus the config's declarations.

    Both sides are DERIVED from `approval_capable` on the alias entry — the module set from the shipped
    entries, the settings set from the operator's own table — so a user who declares the capability on
    a new alias is honoured without editing a name list. Read at CALL time (never cached) so a
    deliberate override of the module table is respected.
    """
    base = frozenset(APPROVAL_ALLOWED_ALIASES)
    if settings is None:
        return base
    try:
        return base | frozenset(settings.approval_allowed_aliases())
    except Exception:
        return base


def _approval_dispatchable(settings: Any = None) -> frozenset[str]:
    """Approval-capable aliases that can actually be spawned (never single-shot)."""
    base = frozenset(APPROVAL_DISPATCHABLE_ALIASES)
    if settings is None:
        return base
    try:
        return base | frozenset(settings.approval_dispatchable_aliases())
    except Exception:
        return base


def _approval_order(settings: Any = None) -> tuple[str, ...]:
    """Approval candidates in declared rank order, config first then the shipped table."""
    allowed = _approval_allowed(settings)
    order: list[str] = []
    if settings is not None:
        try:
            order.extend(n for n in settings.approval_fallback_order() if n in allowed)
        except Exception:
            pass
    order.extend(n for n in APPROVAL_FALLBACK_ORDER if n in allowed and n not in order)
    return tuple(order)


def _is_approval_task(agent_role: Any) -> bool:
    """True when *agent_role* names an APPROVAL / verdict role.

    The single predicate for "is this task an approval task": the routing table below uses it to
    accept the role, and the final-alias guard uses it to decide that the allowlist applies. One
    predicate, so the table and the guard can never disagree about which tasks are approvals.
    """
    return str(agent_role or "").strip().lower() in APPROVAL_ROLES


def _refuse_judge_alias_as_subagent(alias: str, settings: Any = None) -> None:
    """Refuse a SINGLE-SHOT alias on the SUBAGENT dispatch path.

    The ONE limiter is the ENTRY's own declared capability: `single_shot` read from the alias
    table. There is no name comparison and no provider comparison anywhere in this path — any alias
    (local Basalt, another provider, or Sol) may serve as judge, worker, escalation target or main
    orchestrator, and only an entry that DECLARES itself single-shot is never spawned.

    This must NOT be read as a restriction on judging: judge_plan/judge_check reach the configured
    judge directly through ctx.llm and never call route_task, so any alias in the table can serve as
    the judge regardless of this guard.
    """
    if settings is None:
        return
    key = canonical_alias(alias)
    try:
        cfg = (settings.alias_map() or {}).get(key) or {}
    except Exception:
        cfg = {}
    if not bool(cfg.get("single_shot")):
        return
    raise DelegationRouteError(
        f"Alias {alias!r} declares single_shot and cannot be spawned as a delegated subagent. "
        "Call judge_plan/judge_check (which run the configured judge directly), or clear "
        "`single_shot` on that alias entry to use it as a worker."
    )


_BASE_ROUTE_KEYS = (
    "provider",
    "model",
    "base_url",
    "api_key",
    "api_mode",
    "request_overrides",
    "fallback_providers",
    "service_tier",
    "profile",
    # Provenance for the model id: "endpoint" when it came from the local catalogue, "config"
    # otherwise. Without it a live id and a stale configured one look identical on the route.
    "model_source",
    "configured_model",
    # Per-alias thinking effort. The HOST reads this key off the route and validates it with
    # `parse_reasoning_effort` (an unknown level REFUSES the task), so it must travel with the alias
    # entry rather than living in a plugin-side map nothing consumes. Absent on an alias that never
    # set it, which keeps every existing fixture's route byte-identical.
    "reasoning_effort",
)


class OrchestrateDelegationProvider(DelegationProvider):
    """Routes delegate_task children across local (live-probed), flint, beam, and deepseek; never exposes Sol."""

    def __init__(
        self,
        health: BasaltHealthMonitor | None = None,
        on_route: Callable[[dict[str, Any]], None] | None = None,
        escalation: Any | None = None,
        quota: Any | None = None,
    ) -> None:
        self._health = health or BasaltHealthMonitor()
        self._on_route = on_route
        self._escalation = escalation
        # OrchestrateStore used for monthly free-alias reservations; None disables metering.
        self._quota_store = quota
        self._vision_cache: dict[str, tuple[bool, float]] = {}
        # /slots results, TTL-cached exactly like the health probe: this runs on the dispatch path,
        # so a batch of 8 tasks must not pay 8 round trips to answer one question.
        self._load_cache: dict[str, tuple[LoadProbe, float]] = {}
        # Basalt alias -> {claim_id: monotonic deadline} for every local dispatch handed out since the
        # last probe. The probe alone is racy: two route_task() calls in the same millisecond both see
        # "idle" from the same cached answer, which is precisely how two tasks were sent to qwen4 at
        # once. A COUNTABLE claim per alias (not a boolean) is what makes a 4-channel rig usable: with
        # one bit, a burst of four tasks only ever registered as one occupied slot, so a 4-slot engine
        # looked three-quarters empty and the fifth task was dispatched against real leased slots.
        self._local_lease: dict[str, dict[str, float]] = {}
        self._lease_lock = threading.Lock()

    @property
    def name(self) -> str:
        return "orchestrate"

    @property
    def display_name(self) -> str:
        return "Orchestrate (Basalt + Flint + Beam + DeepSeek)"

    @property
    def summary(self) -> str:
        return (
            "Probes local Basalt before dispatch; routes research/mapped edits locally when online "
            "and auto-skips to free Flint (262k) & Beam (1M) when offline, escalating failed tasks "
            "up the ladder. Any alias may be a worker; only an entry that declares single_shot is "
            "kept out of spawning."
        )

    def _load(self, config: dict[str, Any]) -> OrchestrateSettings:
        block = self.settings(config)
        return load_settings(block if block else config)

    def task_parameters(self, config: dict[str, Any]) -> dict[str, Any]:
        settings = self._load(config)
        alias_names = [t["name"] for t in settings.aliases]
        alias_desc = "; ".join(f"{t['name']}: {t.get('description', '')}" for t in settings.aliases)
        role_names = list(settings.role_default_aliases.keys())
        role_desc = ", ".join(f"{r}->{t}" for r, t in settings.role_default_aliases.items())
        vision_names = ", ".join(settings.vision_capable_aliases()) or "an alias declaring vision"
        caps = settings.free_alias_monthly_cap or {}
        periods = settings.free_alias_cap_period or {}
        # The cap's UNIT and WINDOW must come from settings, not from a hardcoded "/month".
        #
        # The windows are not uniform — flint and beam are per DAY — so a hardcoded "1000/month"
        # told every agent the wrong budget: it understated a daily cap by ~30x, which is the
        # difference between "plenty left" and "refused until tomorrow". The billing class also
        # decides the UNIT: a request cap is spent per tool call, a usage cap per token.
        def _cap_label(alias: str, count: Any) -> str:
            period = str(periods.get(alias) or DEFAULT_FREE_ALIAS_CAP_PERIOD.get(alias) or "month").lower()
            window = {"day": "day", "month": "month", "cycle": "billing cycle"}.get(period, period)
            # The billing class decides the UNIT, read from the alias declaration itself so a
            # per-alias override is honoured rather than the module default.
            declared = next(
                (a.get("billing") for a in (settings.aliases or [])
                 if str(a.get("name")) == alias),
                DEFAULT_BILLING.get(alias),
            )
            unit = "tokens" if normalize_billing(declared) == "usage_cap" else "requests"
            return f"{alias} {count} {unit}/{window}"

        cap_desc = ", ".join(
            _cap_label(t, c) for t, c in caps.items() if int(c or 0) > 0
        )
        overflow = settings.free_alias_cap_overflow or "refuse"
        return {
            "agent_role": {
                "type": "string",
                "enum": role_names,
                "description": f"Team role (default alias: {role_desc}).",
            },
            "alias": {
                "type": "string",
                "enum": alias_names,
                "description": (
                    f"Optional explicit alias override ({alias_desc}). "
                    "If `local` is offline, tasks automatically reroute to `beam`/`flint`. "
                    "Failed tasks automatically escalate up the ladder on retry. "
                    + (
                        f"Monthly free-alias allowances ({cap_desc}) overflow to `{overflow}` when "
                        f"exhausted. "
                        if cap_desc
                        else ""
                    )
                    + "Sol is only callable via judge_plan/judge_check."
                ),
            },
            "vision_required": {
                "type": "boolean",
                "description": (
                    "Set true when this task forwards images (screenshots, diagrams, photos) in its "
                    f"`images` list. `flint` and `beam` are text-only and reject images, so the task is "
                    f"routed to a vision-capable alias instead ({vision_names}); `local` counts only "
                    f"while it is serving a vision-capable model."
                ),
            },
        }

    def description(self, config: dict[str, Any]) -> str:
        settings = self._load(config)
        cap = settings.max_parallel_subagents
        local_names = ", ".join(f"`{n}`" for n in settings.local_alias_names()) or "`qwen4`"
        vision_names = " or ".join(
            f"`{n}`" for n in settings.vision_capable_aliases()
        ) or "an alias with `supports_vision: true`"
        return (
            f"Orchestrate routing is active (max {cap} parallel subagents). Pick `agent_role` per task. "
            f"The ladder runs low intelligence first: {local_names} (Qwen-class, local) -> "
            "`flint` (the local model's OVERFLOW, not a specialty: same intelligence class, 262k) -> "
            "`beam` (larger, 1M) -> `deepseek`. "
            "`scout` (read-only research), `worker` (explicitly mapped disjoint edits) and `coder` "
            "(multi-turn coding, tests, lint/build fixes) all run on local Basalt when it is up. "
            "When Basalt is offline they DEFAULT to FLINT (262k) — the same intelligence class — "
            "so local work never escalates to a bigger model; `offline_role_aliases` may override "
            "this, and /orchestrate probe reports the routes actually in force. "
            "`thinker` runs on free Beam 1.0 Contributor (1M) and is RESERVED for work the small models "
            "cannot hold: long-context synthesis, multi-file refactors, cross-module reasoning. "
            "`specialist` and `reviewer` run on DeepSeek V4.1 Flash (1M) for hard thinking, vision, and review. "
            f"IMPORTANT: Flint and Beam are text-only and cannot accept images; any task carrying images must set "
            f"`vision_required: true` so it runs on {vision_names} (or `deepseek` when Basalt is down)."
        )

    def _probe_vision(
        self, models_url: str, settings: OrchestrateSettings, model_id: str = ""
    ) -> bool:
        """Ask the live endpoint whether THIS ALIAS's model accepts images.

        Basalt's ``/v1/models`` lists ``architecture.input_modalities`` per model and marks the
        resident one with ``status.value == "loaded"``. The distinction matters: the loaded model and
        the alias's configured model are not necessarily the same. Probing "whichever model is loaded"
        reported text-only for every Basalt alias while Swift happened to be resident — even though the
        alias routes to Qwen4, which advertises image input — so image tasks were pushed to the paid
        alias while a free local model could have taken them.

        The alias's own ``model`` is therefore looked up by id first. Only when that id is absent from
        the listing does it fall back to the loaded-model heuristic. Any failure resolves to False
        (text-only): sending an image to a text-only model is the outcome this guard exists to stop.
        """
        base = models_url.rstrip("/")
        for url in (base, base.rsplit("/v1", 1)[0] + "/health" if "/v1" in base else base):
            try:
                req = urllib.request.Request(
                    url,
                    headers={"Accept": "application/json", "User-Agent": "hermes-orchestrate-probe/3.0"},
                )
                with urllib.request.urlopen(req, timeout=settings.basalt_probe_timeout_s) as resp:
                    payload = json.loads(resp.read(200_000).decode("utf-8", errors="replace"))
            except Exception:
                continue
            if not isinstance(payload, dict):
                continue
            models = payload.get("data") or payload.get("models") or []
            if isinstance(models, list) and models:

                def _sees_images(entry: Any) -> bool:
                    arch = (entry or {}).get("architecture") if isinstance(entry, dict) else None
                    return isinstance(arch, dict) and "image" in (arch.get("input_modalities") or [])

                if model_id:
                    for model in models:
                        if isinstance(model, dict) and str(model.get("id") or "") == model_id:
                            return _sees_images(model)
                loaded = [
                    m
                    for m in models
                    if isinstance(m, dict)
                    and str(
                        ((m.get("status") or {}) if isinstance(m.get("status"), dict) else {}).get(
                            "value", ""
                        )
                    ).lower()
                    == "loaded"
                ]
                for model in loaded or models:
                    if _sees_images(model):
                        return True
                return False
            # /health reports a single boolean and names no model; only trust it when the caller did
            # not name a model, since it describes whatever is resident.
            if not model_id and isinstance(payload.get("images"), bool):
                return bool(payload["images"])
            continue
        return False

    @staticmethod
    def _avoidable_free_spend(
        *,
        alias: str,
        requested_alias: str,
        basalt_offline: bool,
        basalt_busy: bool = False,
        settings: Any = None,
    ) -> bool:
        """True when a supplemental alias was chosen although the local rung was healthy.

        A supplemental alias is capped (requests or tokens), counted per tool call, so choosing one
        while a local alias could have taken the work is the failure mode that drained a month of
        allowance on a single audit batch. It is legitimate only for light parallelism, so this
        classifies rather than blocks: an offline reroute is never avoidable, and explicitly asking
        for the alias is a deliberate parallelism choice.

        Both sides are read from the alias CATEGORY, never from a name: "the local rung was healthy
        and this task asked for it" is the whole condition.

        A BUSY reroute is deliberately NOT flagged. The label already says the rung was busy, and a
        deliberate parallelism spill is this path's whole purpose — flagging it would make the signal
        fire on the one case it is designed for and drown out the accidental one.
        """
        if basalt_offline:
            return False
        if _alias_category(alias, settings) != "supplemental":
            return False
        return _alias_category(requested_alias, settings) == "local" and not basalt_busy

    def _guard_approval_alias(
        self,
        chosen_alias: str,
        aliases: dict[str, dict[str, Any]],
        settings: OrchestrateSettings,
        *,
        agent_role: str | None,
    ) -> str | None:
        """A correction when an APPROVAL was routed to a non-approved alias, else None.

        The user's rule, verbatim: "I dont want flint doing approvals ever. its not smart enough and
        its a waste of a request. have approvals done by deepseek or sol."

        Enforced here rather than only in config because config is a value, not a guarantee: an
        escalation, an offline reroute, a cap overflow or a cooldown fallback can all move the alias
        after the role map has been read. This runs on the FINAL alias, so there is no path around it.

        CORRECTS instead of raising. An approval is a step the caller cannot skip, and failing the
        dispatch would strand it on something that must complete; the safe correction is to move the
        approval to an alias that IS allowed. Preference order is deepseek then sol, matching the
        configured default (Sol is metered and single-shot, DeepSeek is the workhorse reviewer).
        """
        if not _is_approval_task(agent_role):
            return None
        allowed = _approval_allowed(settings)
        dispatchable = _approval_dispatchable(settings)
        if chosen_alias in allowed:
            return None
        for candidate in _approval_order(settings):
            # Dispatchable, not merely allowed: sol passes the policy check but `route_task` refuses it
            # unconditionally (single-shot only), so offering it as the correction turned a disabled
            # deepseek into "GPT 6.2 Sol cannot run as a delegated subagent" instead of a clear message.
            if (candidate in aliases and candidate != chosen_alias
                    and candidate in dispatchable):
                return candidate
        # No allowlisted alias is configured at all. Silently keeping the disallowed
        # choice is the violation this guard exists to prevent, so this is the one
        # case where failing loudly is correct: there is no legal alias to move to.
        disabled_approved = [
            a for a in (settings.disabled_alias_set() or set())
            if a in {x.lower() for x in allowed}
        ]
        _hint = ""
        if disabled_approved:
            _hint = (
                f" Disabled: {', '.join(sorted(disabled_approved))}."
                " Turn one back on in Config, or set a non-Sol alias for approvals: Sol is"
                " single-shot (judge_plan/judge_check) and cannot run as a delegated subagent."
            )
        raise DelegationRouteError(
            f"Task for approval role {agent_role!r} has no allowlisted alias that can run as a"
            f" subagent ({', '.join(sorted(dispatchable))})." + _hint
            + f" Configured aliases: {', '.join(aliases)}."
        )

    def _prefer_local_alias(
        self,
        chosen_alias: str,
        *,
        requested_alias: str,
        aliases: dict[str, dict[str, Any]],
        settings: OrchestrateSettings,
        basalt_offline: bool,
        basalt_busy: bool,
        require_vision: bool,
        task_escalated: bool = False,
    ) -> str | None:
        """A local alias to substitute when a free hosted one was chosen with the rig healthy.

        The user's instruction: prefer Basalt, and only leave it for a stated reason ("use basalt
        unless there is some outstanding reason"). The existing `_avoidable_free_spend` only LABELS
        that spill; labelling is not routing, and work still leaked to a capped alias on a healthy
        host. This decides.

        The substitution happens ONLY when all of these hold, so every exception is explicit:
          * a local alias exists and the caller did not explicitly ask for the hosted one;
          * Basalt is not known to be offline;
          * the single resident slot is not already leased (`basalt_busy`) — spilling to a hosted
            alias for genuine parallelism is the one legitimate use of that alias;
          * the local alias can accept the task (vision, when the task needs an image);
          * the task was NOT escalated. An escalation exists because the cheaper route already failed
            on this work, so dragging it back down to the same local model defeats the ladder and
            repeats a failure the system has already paid for. Caught by
            `test_task_level_only_escalation_ladder_never_hits_sol`.
          * this is not an approval (that guard has its own allowlist).
        Returns None to leave the route untouched.
        """
        if _alias_category(chosen_alias, settings) != "supplemental":
            return None
        if basalt_offline or basalt_busy or task_escalated:
            return None
        if chosen_alias == requested_alias:
            # An explicit request for the hosted alias is a deliberate choice, not a leak.
            return None
        local = self._pick_local_alias(aliases, settings, require_vision=require_vision)
        if local is None:
            return None
        return local

    def _pick_local_alias(
        self,
        aliases: dict[str, dict[str, Any]],
        settings: OrchestrateSettings,
        *,
        require_vision: bool,
    ) -> str | None:
        """The best LOCAL-category alias that can take this task, or None.

        Membership is the entry's `category`, not a provider string and not a preference name list:
        any alias the operator designates `local` is eligible, ordered cheapest capability first.
        """
        for candidate in settings.local_alias_names():
            cfg = aliases.get(candidate)
            if not cfg:
                continue
            if require_vision and not self._alias_supports_vision(candidate, cfg, settings):
                continue
            return candidate
        return None

    def _route_cooldown(self, provider: str, model: str) -> dict[str, Any] | None:
        """The active 429 cooldown for a route, or None. Never raises into the dispatch path."""
        try:
            from .ratelimit import RouteCooldowns

            return RouteCooldowns().active(provider, model)
        except Exception:
            # A cooldown is an optimisation; failing to read it must not fail the dispatch.
            return None

    @staticmethod
    def _is_single_shot_alias(
        name: str, aliases: dict[str, dict[str, Any]], settings: "OrchestrateSettings"
    ) -> bool:
        """True when *name* declares `single_shot` and so cannot be spawned as a subagent.

        Read from the ENTRY's own capability only — never from the alias name or the provider. Any
        candidate scan that walks "every configured alias" must exclude these, or a late fallback
        (cooldown, overflow, escalation) can pick an alias that cannot run and the route dies at
        dispatch instead of degrading.
        """
        key = canonical_alias(name)
        if key in _approval_allowed(settings) and key not in _approval_dispatchable(settings):
            return True
        cfg = aliases.get(name) or {}
        return bool(cfg.get("single_shot"))

    def _pick_cooldown_alternative(self, alias: str, aliases: dict[str, dict[str, Any]],
                                   settings: OrchestrateSettings,
                                   require_vision: bool = False) -> str:
        """Deterministic alias to use while *alias* is rate-limited, or "".

        Order: the configured overflow target, then the CATEGORY order — same rung first (a peer free
        alias), then upward to the paid rung. A cooldown is precisely the moment not to start paying,
        so nothing is bought while same-class free capacity exists. Local aliases are never chosen
        here: a local 429 means the rig, not the request, and swapping profiles to dodge it costs a
        20-25s reload. Vision tasks may only move to a vision-capable alias.
        """
        cands: list[str] = []
        overflow = str(settings.free_alias_cap_overflow or "").strip().lower()
        # The configured overflow leads only when it is not the paid `main` rung: a cooldown is
        # precisely the moment not to start paying.
        if (overflow and overflow != "refuse" and overflow in aliases
                and _alias_category(overflow, settings) != "main"):
            cands.append(overflow)
        category = _alias_category(alias, settings)
        if category in CATEGORIES:
            idx = CATEGORIES.index(category)
            cat_order = [category, *CATEGORIES[idx + 1:], *CATEGORIES[:idx]]
        else:
            cat_order = list(CATEGORIES)
        for cat in cat_order:
            if cat == "local":
                continue
            for name in settings.aliases_in_category(cat):
                if name in aliases and name not in cands:
                    cands.append(name)
        for name in aliases:
            if name not in cands:
                cands.append(name)

        # SINGLE-SHOT ALIASES ARE NEVER DELEGATION CANDIDATES.
        #
        # The fall-through above walks every configured alias, so a configured `sol` could be chosen
        # as a cooldown destination even though it cannot run as a subagent. The early checks only
        # guarded the REQUESTED alias, not a replacement chosen later, so the route would have been
        # built for something that cannot be dispatched. Filtering here — and again on the final
        # choice — keeps a fallback from becoming a dead end.
        cands = [c for c in cands if not self._is_single_shot_alias(c, aliases, settings)]

        for name in cands:
            if name == alias:
                continue
            cfg = aliases.get(name) or {}
            if require_vision and not self._alias_supports_vision(name, cfg, settings):
                continue
            if self._route_cooldown(str(cfg.get("provider") or ""), str(cfg.get("model") or "")):
                continue      # that route is cooling too
            return name
        return ""

    def _pick_offline_alias(
        self,
        agent_role: str | None,
        settings: OrchestrateSettings,
        aliases: dict[str, dict[str, Any]],
    ) -> str:
        """Alias to use when Basalt is offline. NEVER a non-dispatchable alias.

        This path returns an alias chosen from CONFIG that no earlier check inspected. A configured
        `local_offline_alias: sol`, or an `offline_role_aliases` entry naming the judge, produced a
        route for something `route_task` refuses to dispatch — the failure surfaced at dispatch time
        as a dead end rather than degrading to a real worker. The requested-alias guard at the top of
        `route_task` does not cover a replacement picked here.

        So each candidate is screened with the same predicate used for cooldown alternatives.
        """
        def _dispatchable(name: str) -> bool:
            if not name or name not in aliases:
                return False
            # "The local rung is down" must not reroute onto ANOTHER alias on that same rung: a local
            # alias shares the residency/availability fact, so the reroute would land on the thing
            # that just failed. Membership is the category, not a provider string.
            if _alias_category(name, settings) == "local":
                return False
            return not self._is_single_shot_alias(name, aliases, settings)

        if agent_role:
            # The role's FALLBACK HOPS, in order: the chain's second and third entries. The legacy
            # maps carry only two hops, so a chain can now name a third — and walking it here is what
            # makes "tertiary" a route rather than a stored note. For a config with no chain,
            # `role_chain_for` derives [primary, offline], so this is exactly the old single-candidate
            # behaviour.
            fallback_hops = settings.role_chain_for(agent_role)[1:]
            if not fallback_hops and agent_role in settings.offline_role_aliases:
                fallback_hops = [settings.offline_role_aliases[agent_role]]
            for candidate in fallback_hops:
                if _dispatchable(candidate):
                    return candidate
        # A role whose default alias is NOT Basalt does not need an offline fallback at all —
        # `specialist`/`reviewer` are already on deepseek.
        intended = settings.role_default_aliases.get(agent_role) if agent_role else None
        if agent_role:
            if intended and intended in aliases and _alias_category(intended, settings) != "local":
                return intended
        # THE ENTRY'S OWN CHAIN, when one is declared. The four-dropdown routing box stores
        # primary/secondary/tertiary ON the alias, and those hops are a route the operator chose —
        # walked after the role hops, before the category ladder invents one.
        if intended:
            for candidate in settings.alias_chain_for(intended):
                if candidate != intended and _dispatchable(candidate):
                    return candidate
        # Then the ladder ABOVE the local rung, cheapest capability first — supplemental, then main.
        # Never a name list: any alias the operator designated into those rungs is eligible.
        for category in CATEGORIES:
            if category == "local":
                continue
            for fallback_name in settings.aliases_in_category(category):
                if _dispatchable(fallback_name):
                    return fallback_name
        raise DelegationRouteError(
            "Local Basalt is offline and no dispatchable fallback alias is configured "
            "(a single-shot judge alias cannot be used to delegate work)."
        )

    # ----------------------------------------------------------------- local load probe
    def _slots_url(self, settings: OrchestrateSettings, alias_cfg: dict[str, Any] | None) -> str:
        """/slots for the endpoint this alias is served by.

        Derived from the alias's health_url so the SAME override that makes the health probe testable
        also makes the load probe testable — no second env var or config key to keep in sync. llama.cpp
        serves /slots beside /v1/models on the same origin.
        """
        probe_url = str((alias_cfg or {}).get("health_url") or settings.basalt_health_url)
        base = probe_url.rstrip("/")
        for suffix in ("/v1/models", "/models", "/v1", "/health"):
            if base.endswith(suffix):
                base = base[: -len(suffix)]
                break
        return base.rstrip("/") + "/slots"

    def _probe_load(
        self,
        settings: OrchestrateSettings,
        alias_cfg: dict[str, Any] | None = None,
        *,
        force: bool = False,
    ) -> LoadProbe:
        """Occupancy of the local rig, from /slots, then liveness, else UNKNOWN.

        The online probe answers "does it respond", and two concurrent dispatches both got a 200 and
        both went to qwen4 — then serialised behind one slot. This asks the question that actually
        decides the route: is the single slot already generating.

        Degradation order matters. /slots sees load from ANY client, so it is authoritative. An older
        server without it falls back to a bounded 1-token completion where "accepts but does not
        answer within the timeout" means BUSY. Anything inconclusive is UNKNOWN, and UNKNOWN never
        reroutes: an inconclusive probe must not silently move work off the cheap local alias.
        """
        url = self._slots_url(settings, alias_cfg)
        now = time.monotonic()
        cached = self._load_cache.get(url)
        if not force and cached is not None and settings.basalt_probe_ttl_s > 0:
            if (now - cached[1]) < settings.basalt_probe_ttl_s:
                return cached[0]

        probe = self._probe_slots(url, settings.basalt_probe_timeout_s)
        if probe.state == LOAD_UNKNOWN:
            liveness = self._probe_liveness(url, settings.basalt_probe_timeout_s)
            # Only replace UNKNOWN: /slots already gave a better answer when it worked.
            if liveness.state != LOAD_UNKNOWN:
                probe = liveness
        self._load_cache[url] = (probe, time.monotonic())
        return probe

    def _probe_slots(self, url: str, timeout_s: float) -> LoadProbe:
        """Parse /slots, treating ANY unexpected shape as UNKNOWN rather than guessing."""
        try:
            req = urllib.request.Request(
                url,
                headers={"Accept": "application/json", "User-Agent": "hermes-orchestrate-probe/3.0"},
            )
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                code = getattr(resp, "status", None) or resp.getcode()
                body = resp.read(200_000)
        except urllib.error.HTTPError as exc:
            # 404/405 = this engine has no /slots (older llama.cpp); that is UNKNOWN, not idle.
            return LoadProbe(LOAD_UNKNOWN, detail=f"/slots HTTP {exc.code}")
        except Exception as exc:
            return LoadProbe(LOAD_UNKNOWN, detail=f"{type(exc).__name__}: {exc}")
        try:
            code_int = int(code) if code is not None else 0
        except (TypeError, ValueError):
            code_int = 0
        if not 200 <= code_int < 300:
            return LoadProbe(LOAD_UNKNOWN, detail=f"/slots HTTP {code}")
        try:
            payload = json.loads(body.decode("utf-8", "replace"))
        except Exception:
            return LoadProbe(LOAD_UNKNOWN, detail="/slots was not JSON")
        # A LIST of slots is the llama.cpp shape. A dict is another engine's shape (or an error
        # object) and carries no slot occupancy we can read, so it is UNKNOWN.
        if not isinstance(payload, list):
            return LoadProbe(LOAD_UNKNOWN, detail=f"/slots returned {type(payload).__name__}")
        if not payload:
            # No slots advertised at all: not evidence of idleness on a rig we know has one.
            return LoadProbe(LOAD_UNKNOWN, detail="/slots listed no slots")

        slots = [s for s in payload if isinstance(s, dict)]
        if not slots:
            return LoadProbe(LOAD_UNKNOWN, detail="/slots entries were not objects")
        busy = 0
        loaded_model = ""
        for slot in slots:
            flag = slot.get("is_processing")
            state = str(slot.get("state") or "").strip().lower()
            # `state` is the finer read: an engine mid-prefill reports is_processing but a build that
            # only fills `state` must not be counted idle while it is actively decoding.
            if flag is True or (flag is None and state in ("decoding", "prefill")):
                busy += 1
            if not loaded_model:
                loaded_model = str(slot.get("model") or "")
        # BUSY means NO FREE SLOT, not "some slot is working". `any(is_processing)` would report a
        # 4-slot engine with one busy slot as saturated and reroute three tasks it could have served;
        # on this rig the two coincide (one slot), so the real hardware answer is unchanged. The
        # per-slot counts stay in the probe so occupancy is still visible either way.
        saturated = busy >= len(slots)
        return LoadProbe(
            LOAD_BUSY if saturated else LOAD_IDLE,
            slots=len(slots),
            busy_slots=busy,
            loaded_model=loaded_model,
            source="slots",
            detail=f"{busy}/{len(slots)} slot(s) processing",
        )

    def _probe_liveness(self, slots_url: str, timeout_s: float) -> LoadProbe:
        """Fallback for a server with no /slots: a tiny completion with a short timeout.

        "Accepted the connection but did not answer in time" is the only load signal available there,
        and it means BUSY: a free slot answers a 1-token request in milliseconds. A refusal or a
        connection error means the endpoint is not usable, which is the offline path's job, so it
        stays UNKNOWN here rather than double-reporting an outage as load. The whole probe is capped
        at one timeout: it runs on the dispatch path and must never stack a second wait.
        """
        base = slots_url[: -len("/slots")] if slots_url.endswith("/slots") else slots_url
        url = base + "/v1/completions"
        payload = json.dumps(
            {"model": "any", "prompt": "1", "max_tokens": 1, "stream": False}
        ).encode("utf-8")
        try:
            req = urllib.request.Request(
                url,
                data=payload,
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    "User-Agent": "hermes-orchestrate-probe/3.0",
                },
            )
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                resp.read(4096)
                return LoadProbe(LOAD_IDLE, source="liveness", detail="liveness answered")
        except urllib.error.HTTPError as exc:
            # The server SPOKE — it is not stuck on another request. A 4xx/5xx here is a request
            # problem (wrong model id, no such route), not occupancy, so it must not read as BUSY.
            if 500 <= int(getattr(exc, "code", 0) or 0) < 600:
                return LoadProbe(LOAD_UNKNOWN, detail=f"liveness HTTP {exc.code}")
            return LoadProbe(LOAD_IDLE, source="liveness", detail=f"liveness HTTP {exc.code}")
        except urllib.error.URLError as exc:
            # A timeout against a socket that CONNECTED means the rig took the request and did not
            # finish it: that is the busy signal. A refused connection did not connect at all.
            reason = getattr(exc, "reason", None)
            if isinstance(reason, TimeoutError) or "timed out" in str(reason).lower():
                return LoadProbe(LOAD_BUSY, source="liveness", detail="liveness timed out")
            return LoadProbe(LOAD_UNKNOWN, detail=f"liveness unreachable: {reason}")
        except TimeoutError:
            return LoadProbe(LOAD_BUSY, source="liveness", detail="liveness timed out")
        except Exception as exc:
            if "timed out" in str(exc).lower():
                return LoadProbe(LOAD_BUSY, source="liveness", detail="liveness timed out")
            return LoadProbe(LOAD_UNKNOWN, detail=f"{type(exc).__name__}: {exc}")

    # ----------------------------------------------------------------- local slot lease
    def _prune_leases_locked(self, now: float) -> None:
        """Drop expired claims and empty aliases. Caller must hold `_lease_lock`.

        Nothing tells this provider when a child finishes, so a claim MUST expire on its own after
        one probe TTL; pruning on read is what keeps that from becoming a permanent leak that
        reports a rig permanently full.
        """
        for alias in list(self._local_lease.keys()):
            claims = self._local_lease[alias]
            for claim_id in list(claims.keys()):
                if claims[claim_id] <= now:
                    claims.pop(claim_id, None)
            if not claims:
                self._local_lease.pop(alias, None)

    def _local_lease_active(self) -> bool:
        """Whether ANY local dispatch handed out moments ago is still presumed in flight.

        Kept as a boolean for its existing callers (the probe-refresh hint). Occupancy decisions
        below use `_local_occupancy()` instead, which counts claims rather than collapsing them.
        """
        now = time.monotonic()
        with self._lease_lock:
            self._prune_leases_locked(now)
            return bool(self._local_lease)

    def _local_occupancy(self, alias: str | None = None) -> int:
        """Unexpired claims held for *alias*, or across every Basalt alias when *alias* is None.

        This is the countable form of the old boolean lease. A burst of N tasks routed
        microseconds apart each gets its own claim id, so N is what the next caller sees — the
        single-bit version could only ever report 1.
        """
        now = time.monotonic()
        with self._lease_lock:
            self._prune_leases_locked(now)
            if alias is None:
                return sum(len(claims) for claims in self._local_lease.values())
            return len(self._local_lease.get(canonical_alias(alias), {}))

    def _claim_local_slot(
        self, alias: str, settings: OrchestrateSettings, claim_id: str | None = None
    ) -> str:
        """Record ONE claim against the local slot for one probe TTL. Returns the claim id.

        Never longer than one probe TTL: the host releases the slot when the child finishes, and
        nothing tells this provider, so the claim must expire on its own or the slot would be
        reported occupied forever. A zero TTL disables the lease (the probe alone drives the
        decision), which is what the tests set to exercise the pure /slots path.
        """
        ttl = float(settings.basalt_probe_ttl_s or 0.0)
        cid = str(claim_id or "")
        if not cid:
            cid = f"{time.monotonic_ns()}-{threading.get_ident()}"
        if ttl <= 0:
            return cid
        with self._lease_lock:
            # Canonicalise so a legacy name and its current identity share one slot. Keying on the
            # alias let `local` and `qwen4` each claim a lease on the same physical slot.
            key = canonical_alias(alias)
            self._local_lease.setdefault(key, {})[cid] = time.monotonic() + ttl
        return cid

    def _reserve_local_slot(
        self,
        alias: str,
        settings: OrchestrateSettings,
        ceiling: int,
    ) -> tuple[bool, str, int]:
        """Check capacity AND claim, atomically. Returns (granted, claim_id, occupancy_seen).

        The previous shape checked `_local_occupancy()` and claimed in two separate lock
        acquisitions, so two threads could both read the last lane as free and both claim it — the
        ceiling was advisory under exactly the concurrent burst it exists to bound. Exclusivity had
        the same hole: both callers could see no peer claim before either recorded one.

        Both checks and the write now happen under ONE lock, so the answer cannot go stale between
        deciding and recording.
        """
        ttl = float(settings.basalt_probe_ttl_s or 0.0)
        key = canonical_alias(alias)
        cid = f"{time.monotonic_ns()}-{threading.get_ident()}"
        now = time.monotonic()
        with self._lease_lock:
            self._prune_leases_locked(now)
            occupied = len(self._local_lease.get(key, {}))
            if ceiling > 0 and occupied >= ceiling:
                return False, "", occupied
            for peer in sorted(settings.exclusive_peers(key)):
                if self._local_lease.get(canonical_alias(peer)):
                    return False, "", occupied
            # A ZERO TTL IS AN EXPLICIT OPT-OUT FROM CLAIM TRACKING, not an accident.
            #
            # It was tempting to record a claim anyway with a small floor, so a concurrent burst could
            # count its own members. Tried, and it is wrong: `basalt_probe_ttl_s: 0` means "do not
            # model task lifetime", and three SEQUENTIAL routes to the same alias then start failing
            # each other, because the second sees the first's claim and the rig looks saturated when
            # nothing is running. That breaks ordinary dispatch, which is worse than the hole it
            # closes.
            #
            # The honest statement: with TTL 0 the ceiling and qwen4/swift exclusivity are ADVISORY,
            # enforced only by whatever a live `/slots` probe reports. The shipped default is 15s, so
            # this is reachable only by setting it deliberately, and the dashboard shows the value.
            if ttl > 0:
                self._local_lease.setdefault(key, {})[cid] = now + ttl
            return True, cid, occupied

    def _release_local_lease(self, alias: str | None = None, claim_id: str | None = None) -> None:
        """Drop claims — every claim, one alias's claims, or one specific claim.

        `_release_local_lease()` with no arguments clears everything (its historical behaviour, used
        after a route that did NOT end up on a Basalt alias). The narrower forms let a single
        dispatch release exactly the claim it took.
        """
        with self._lease_lock:
            if alias is None and claim_id is None:
                self._local_lease.clear()
                return
            if alias is not None:
                key = canonical_alias(alias)
                if claim_id is None:
                    self._local_lease.pop(key, None)
                else:
                    claims = self._local_lease.get(key)
                    if claims is not None:
                        claims.pop(str(claim_id), None)
                        if not claims:
                            self._local_lease.pop(key, None)
                return
            # claim_id alone: search every alias for it.
            for key in list(self._local_lease.keys()):
                self._local_lease[key].pop(str(claim_id), None)
                if not self._local_lease[key]:
                    self._local_lease.pop(key, None)

    def _local_ceiling(
        self,
        alias: str,
        settings: OrchestrateSettings,
        load: "LoadProbe | None",
    ) -> tuple[int, str]:
        """(lanes, source) for a Basalt alias.

        Three rules, in order, because the two Basalt packs are not the same kind of thing:

          1. An explicit per-alias `channels` in the alias entry. The operator typed it; it is the
             authority. Same doctrine as `effective_channels`.
          2. The legacy per-pack setting (`swift1_channels`, `qwen4_channels`). These exist precisely
             so the packs can be configured without hand-editing the alias list, and they MUST be
             read here — an enforced ceiling that ignores the configured one is decorative. Measured
             live failing: `swift1_channels=1` while the endpoint broadcast `total_slots=4` handed
             swift FOUR lanes on a one-lane pack, breaking "swift 1 task MAX".
          3. The endpoint's `total_slots`, when nothing is configured. This is the only case where
             the endpoint is authoritative, and it is the right default for qwen4, which the operator
             described as serving "1 or 8 agents dynamically".

        The endpoint is never allowed to LOWER a configured number: a /props probe that comes back
        inconclusive or a /slots read that momentarily lists fewer lanes must not throttle a pack the
        operator sized. It may only RAISE a ceiling that nobody configured.

        Caveat this does not solve: `basalt_load.slots` is a single number broadcast to every Basalt
        alias, so an unconfigured `swift` still inherits qwen4's lane count. That is why the
        per-pack settings must stay populated; the endpoint cannot tell the two packs apart.
        """
        cfg = settings.alias_map().get(str(alias)) or {}
        endpoint = int(getattr(load, "slots", 0) or 0)

        # 1. explicit per-alias value typed in the alias entry.
        if "channels" in cfg:
            try:
                explicit = int(cfg.get("channels"))  # type: ignore[arg-type]
            except (TypeError, ValueError):
                explicit = 0
            if explicit > 0:
                return explicit, "config"

        # 2. a HARD per-pack ceiling, for packs that cannot serve more than one task. Only swift
        #    qualifies: it is the smarter-but-slower profile the operator sized at one lane. qwen4 is
        #    deliberately NOT pinned here — it "serves 1 or 8 agents dynamically", so the endpoint
        #    (step 3) is the right authority for it, and `effective_channels` already raises it from
        #    the legacy default when the engine reports more slots. Pinning qwen4 to the legacy
        #    `qwen4_channels=1` default would throttle a 4-slot engine to a quarter of its capacity.
        if str(alias).startswith("swift"):
            swift_cap = int(getattr(settings, "swift1_channels", 0) or 0)
            if swift_cap > 0:
                # Hard ceiling: the endpoint may not raise it. `total_slots` describes the resident
                # qwen4 profile and is broadcast to every Basalt alias, so letting it through here is
                # exactly how "swift 1 task MAX" becomes four.
                return swift_cap, "config"

        # 3. nothing configured: the endpoint owns the number.
        configured, _src = settings.effective_channels(alias)
        ceiling = max(int(configured or 0), endpoint)
        if ceiling <= 0:
            # Neither a configured value nor a reported slot count: one lane is the only safe
            # assumption, matching the pre-existing single-slot default.
            return 1, "default"
        if endpoint >= ceiling and endpoint > 0:
            return endpoint, "endpoint"
        return ceiling, "config"

    def _exclusive_peer_with_claims(
        self, alias: str, settings: OrchestrateSettings | None = None
    ) -> str:
        """The exclusive local peer holding a live claim, or "".

        Two LOCAL aliases on the same provider share ONE resident profile. A claim on either means
        the other must wait: swapping the profile in costs ~20-25s and still serialises, so treating
        them as parallel lanes would trade a real reload for fake concurrency. Membership comes from
        the alias table (`settings.exclusive_peers`), never from a name. Only LIVE claims count; an
        expired one is pruned by `_local_occupancy`.
        """
        key = canonical_alias(alias)
        peers = settings.exclusive_peers(key) if settings is not None else frozenset()
        for peer in sorted(peers):
            if self._local_occupancy(peer) > 0:
                return peer
        return ""

    def _advisory_parallel_limit(
        self, alias: str, settings: OrchestrateSettings
    ) -> dict[str, Any] | None:
        """Advisory for a NON-LOCAL alias that is at or over its configured channel count.

        The operator's rule: only the local rung's lanes are HARD (they cost a 20-25s reload and
        share one profile); every hosted alias is ADVISORY — its provider queues extra requests and
        blocking would strand work on a pool that is actually fine. So this returns a note to attach
        to the route and NEVER changes the decision.
        """
        if settings.is_local_alias(alias):
            return None
        try:
            limit, _source = settings.effective_channels(alias)
        except Exception:
            return None
        limit = int(limit or 0)
        if limit <= 0:
            return None
        occupied = self._local_occupancy(alias)
        if occupied < limit:
            return None
        return {
            "limit": limit,
            "occupied": occupied,
            "note": "at capacity; provider queues further requests",
        }

    def _overflow_order(
        self,
        avoid: str | None,
        settings: OrchestrateSettings,
        aliases: dict[str, dict[str, Any]],
        *,
        require_vision: bool = False,
    ) -> list[str]:
        """The deterministic order overflow candidates are tried in, cheapest rung first.

        Derived from the CATEGORIES, never from a name list. The operator's configured
        `free_alias_cap_overflow` leads WHEN IT IS NOT the `main` rung: that is the stated preference
        for surplus work, and the `main` category is the paid primary — billing for work a cheaper
        rung could do is the spend this plugin exists to prevent, so `main` stays last regardless of
        config. Then the ladder is walked UPWARD from the alias being left behind (same-rung peers are
        genuine alternatives), so local -> supplemental -> main.

        Within a rung the order is cheapest capability first (smaller declared context, then the
        shipped table's order), which is stable under re-ordering the YAML — insertion order is never
        allowed to decide routing.

        A `local` candidate is excluded: this list exists for "the local rung is not available", and
        proposing a sibling asks the rig for a different profile — a 20-25s reload to reach a slot
        that is just as exclusive.
        """
        configured = canonical_alias(str(settings.free_alias_cap_overflow or "").strip().lower())
        start = _alias_category(avoid, settings) if avoid else ""
        out: list[str] = []
        seen: set[str] = set()

        def _push(name: str) -> None:
            key = canonical_alias(str(name or ""))
            if not key or key in seen or key not in aliases:
                return
            seen.add(key)
            if avoid and key == canonical_alias(avoid):
                return
            # A single-shot judge is never a delegation candidate, whatever a fallback proposes.
            if self._is_single_shot_alias(key, aliases, settings):
                return
            if _alias_category(key, settings) == "local":
                return
            if require_vision and not self._alias_supports_vision(key, aliases[key], settings):
                return
            out.append(key)

        if configured and configured in aliases and _alias_category(configured, settings) != "main":
            _push(configured)
        rungs = CATEGORIES[CATEGORIES.index(start) + 1:] if start in CATEGORIES else CATEGORIES
        for category in rungs:
            for name in settings.aliases_in_category(category):
                _push(name)
        return out

    @staticmethod
    def _is_paid_alias(name: str, aliases: dict[str, dict[str, Any]]) -> bool:
        """Whether `name` bills real money.

        Read from the alias's own declaration rather than a name list: a config that adds a paid alias,
        or makes deepseek a plan entitlement, must be respected without editing this module. Absent a
        declaration the alias is treated as free, matching `DEFAULT_BILLING`.
        """
        cfg = aliases.get(name) or {}
        # normalize_billing maps the retired "free" spelling AND treats an unknown class as metered,
        # so a typo in a alias's billing declaration cannot make paid work look free.
        return normalize_billing(cfg.get("billing")) == "metered"

    def _next_overflow_alias(
        self,
        candidates: list[str],
        settings: OrchestrateSettings,
        *,
        aliases: dict[str, dict[str, Any]] | None = None,
    ) -> str:
        """First candidate whose monthly allowance still has room.

        Taking `candidates[0]` blindly overflowed into an EXHAUSTED free alias on every busy task,
        which the provider then refuses — a reroute that fails is worse than one that queues. The
        allowance is only consulted when a quota store is wired, so a storeless provider (and the
        tests) route purely on the deterministic order.
        """
        store = self._quota_store
        caps = settings.free_alias_monthly_cap or {}
        if not candidates:
            return ""
        for name in candidates:
            cap = int(caps.get(name) or 0)
            if store is None or cap <= 0:
                return name
            try:
                # READ-ONLY: `reserve_alias_slot` would charge the alternative for a task that may
                # never run on it, and `_apply_monthly_cap` reserves the real one a moment later.
                res = store.quota_status(name, cap)
            except Exception:
                # An unreadable budget file must not make every alternative look exhausted; the
                # reservation that actually matters still runs in `_apply_monthly_cap`.
                return name
            if not res.get("exhausted"):
                return name
        # No candidate has quota left (and none could be read as available). Do NOT fall
        # through to candidates[0]: dispatching an unchecked alias would bypass the
        # eligibility decision. Callers turn an empty result into a clear routing error.
        return ""

    def route_task(self, task: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
        settings = self._load(config)
        # The RESOLVED map: every downstream reader (vision probe cache key, load/swap comparison,
        # cooldown key) keys off a model id, and the raw configured id is a stale snapshot after a
        # re-provision. Editing paths keep using `alias_map()` so a resolved id is never written back.
        aliases = settings.resolved_alias_map()

        # Per-route disable toggles: treat a disabled alias exactly like an unavailable one.
        # It is removed from the candidate map up front, so every downstream membership check
        # (`in aliases`, overflow order, offline reroute, cooldown, vision home, ...) skips it
        # without each path needing its own guard. Record which ones were skipped for metadata.
        disabled_set = settings.disabled_alias_set()
        disabled_skipped: list[str] = [
            name for name in list(aliases) if canonical_alias(name).strip().lower() in disabled_set
        ]
        for _disabled in disabled_skipped:
            aliases.pop(_disabled, None)
        if not aliases:
            _names = disabled_skipped or sorted(disabled_set)
            raise DelegationRouteError(
                "All configured aliases are disabled "
                f"({', '.join(_names)}). Re-enable at least one route in "
                "delegation.backends.orchestrate.disabled_aliases."
            )

        # THE ENDPOINT OWNS THE MODEL ID for a local alias, and it must be established HERE — the
        # moment the alias map exists — because EVERYTHING below is model-dependent: the vision
        # capability checks (783/790), the load/swap probe (863) and the cooldown key all inspect the
        # model that will receive the task. Measured failure: config held `qwen4-35b-a3b-256k` while the
        # engine served `...-512k`, so the vision probe judged a model that would never get the image,
        # the cooldown key never matched, and the dispatched id 404'd.
        #
        # Applied to EVERY Basalt alias, not just the requested one: reroutes below (vision promotion,
        # offline reroute, busy overflow, cooldown fallback) may select a different alias, and a
        # cloud-to-local fallback must not dispatch an unresolved id.
        # `alias_map()` returns fresh copies, so this cannot leak into settings.
        for _name in list(aliases):
            if not settings.is_basalt_alias(_name):
                continue
            _resolved, _src = settings.resolve_model(_name)
            _cfg_now = aliases[_name]
            _configured = str(_cfg_now.get("model") or "")
            if _resolved and _resolved != _configured:
                _ctx, _ctx_src = settings.effective_context_length(_name)
                aliases[_name] = {
                    **_cfg_now,
                    "model": _resolved,
                    "configured_model": _configured,
                    "model_source": _src,
                    # A re-provision changes BOTH; a stale window beside a fresh id is how half-size
                    # contexts slip through.
                    **({"context_length": int(_ctx)} if _ctx_src == "endpoint" and _ctx else {}),
                }
            else:
                aliases[_name] = {**_cfg_now, "model_source": _src}

        agent_role = task.get("agent_role")
        explicit_alias = task.get("alias")

        role_alias_missing = ""
        # Set when the routing table for approval roles refused a disallowed alias.
        approval_table_refused: str | None = None
        if explicit_alias:
            # CANONICALISE A CALLER-SUPPLIED NAME. `canonical_alias` maps the pre-rename spellings
            # (`qwen4x4`, `swiftx1`, `local`, `deep`) to their current identities, and every other
            # consumer on the routing path already applies it: the lease keys, the disabled set, and
            # the escalation tracker. Without it here, a caller, a persisted plan, or a ledger entry
            # that still says `local` was refused as an unknown alias — while the escalation tracker
            # meanwhile mapped the same name to qwen4 and declined to escalate, so the task was
            # neither dispatched nor retried. Measured: route_task({'alias':'qwen4x4'}) raised
            # "Unknown alias 'qwen4x4'" against a config that had qwen4.
            requested_alias = canonical_alias(str(explicit_alias))
        elif agent_role:
            role_key = str(agent_role)
            if role_key not in settings.role_default_aliases and not _is_approval_task(role_key):
                raise DelegationRouteError(
                    f"Unknown agent_role {role_key!r}. Valid roles: {', '.join(settings.role_default_aliases)}."
                )
            # An approval role is valid even when the role map has no entry for it: its
            # alias is fixed by the routing-table rule for approval roles below, not
            # by the role map (a config that points the role at a disallowed alias is
            # refused there).
            requested_alias = (
                settings.role_default_aliases[role_key]
                if role_key in settings.role_default_aliases
                else ""
            )
            if requested_alias and requested_alias not in aliases:
                # A role whose default alias is absent from THIS config used to raise and abort every
                # dispatch for that role — so a config listing only a subset of aliases silently produced
                # no delegation at all, which is the opposite of this plugin's purpose. Fall back to the
                # configured default alias, then walk the DETERMINISTIC overflow order, and record that
                # it happened so the mismatch is visible instead of silent.
                #
                # It used to fall through to `*aliases`, i.e. dict insertion order: which alias a role landed
                # on was decided by the order the operator happened to write the YAML in, so moving a
                # block up one screen changed routing. The order below is stated explicitly for that
                # reason, and `role_alias_missing` reaches the label and tags so the substitution is
                # never invisible.
                role_alias_missing = requested_alias
                if settings.default_alias in aliases:
                    requested_alias = settings.default_alias
                else:
                    fallback_order = self._overflow_order(
                        role_alias_missing, settings, aliases
                    )
                    # The substitute is the first alias ABOVE the missing one's rung, so a role that
                    # named a local alias falls to the supplemental rung rather than to a local peer
                    # (a different profile on the same rig is a 20-25s reload, not a stand-in).
                    if not fallback_order:
                        raise DelegationRouteError(
                            f"Role {role_key!r} wants alias {role_alias_missing!r}, which is not in this "
                            f"config, and no configured alias can stand in for it. Configured aliases: "
                            f"{', '.join(aliases)}."
                        )
                    requested_alias = fallback_order[0]
        else:
            requested_alias = settings.default_alias

        # THE SUBAGENT CAPABILITY GUARD, applied before any alias lookup so the message names the
        # real reason. ONLY an entry that declares `single_shot` is refused; there is no name or
        # provider test here, so any alias (including Sol) may be spawned unless its own entry says
        # otherwise. This does NOT restrict judging: judge_plan/judge_check call the configured
        # alias directly and never route through here, so any alias in the table can judge.
        _refuse_judge_alias_as_subagent(requested_alias, settings)

        # THE ROUTING TABLE FOR APPROVAL ROLES. An approval task may only be routed to an
        # allowlisted alias, whatever the config, the role map, or an explicit alias asked
        # for. This is the table layer: it refuses a disallowed choice up front; the
        # final-alias guard (see `_guard_approval_alias`) is the choke point for every
        # later reroute (escalation, offline reroute, cap overflow, cooldown), so no path
        # can slip a disallowed alias through.
        _approval_allowed_now = _approval_allowed(settings)
        _approval_dispatchable_now = _approval_dispatchable(settings)
        if _is_approval_task(agent_role) and requested_alias not in _approval_allowed_now:
            allowed = next((c for c in _approval_order(settings)
                            if c in aliases and c in _approval_dispatchable_now), None)
            if allowed is None:
                disabled_approved = [
                    a for a in disabled_skipped
                    if canonical_alias(a).strip().lower()
                    in {x.lower() for x in _approval_allowed_now}
                ] or list(disabled_skipped)
                raise DelegationRouteError(
                    f"Task for approval role {agent_role!r} has no allowlisted alias "
                    f"({', '.join(sorted(_approval_allowed_now))}) configured. "
                    f"Disabled aliases: {', '.join(disabled_approved)}. "
                    f"Configured aliases: {', '.join(aliases) or '(none)'}."
                )
            if requested_alias and allowed != requested_alias:
                # The table refused the disallowed choice. Remember it so the route
                # reports the correction instead of being silent about it.
                approval_table_refused = str(requested_alias)
            requested_alias = allowed

        if requested_alias not in aliases:
            # A disabled alias is not an error by itself: fall through to the next eligible
            # candidate instead of refusing, unless nothing is left to run on.
            if canonical_alias(requested_alias).strip().lower() in disabled_set:
                if _is_approval_task(agent_role):
                    allowed_candidates = [
                        c for c in _approval_order(settings)
                        if c in aliases and c in _approval_dispatchable_now
                    ]
                    if allowed_candidates:
                        requested_alias = allowed_candidates[0]
                    else:
                        disabled_approved = [
                            a for a in disabled_skipped
                            if canonical_alias(a).strip().lower()
                            in {x.lower() for x in _approval_allowed_now}
                        ] or list(disabled_skipped)
                        raise DelegationRouteError(
                            f"Task for approval role {agent_role!r} has no allowlisted alias that"
                            f" can run as a subagent"
                            f" ({', '.join(sorted(_approval_dispatchable_now))}): disabled"
                            f" {', '.join(disabled_approved)}. Turn one back on in Config — Sol is"
                            f" single-shot (judge_plan/judge_check) and cannot be dispatched as a"
                            f" subagent. Configured aliases: {', '.join(aliases) or '(none)'}."
                        )
                else:
                    fallback_order = self._overflow_order(
                        requested_alias, settings, aliases
                    )
                    if fallback_order:
                        requested_alias = fallback_order[0]
                    elif settings.default_alias in aliases:
                        requested_alias = settings.default_alias
                    else:
                        raise DelegationRouteError(
                            f"Alias {requested_alias!r} is disabled "
                            f"({', '.join(disabled_skipped) or requested_alias}) and no eligible "
                            f"alternative is configured. Re-enable a route in "
                            "delegation.backends.orchestrate.disabled_aliases."
                        )
            else:
                raise DelegationRouteError(
                    f"Unknown alias {requested_alias!r}. Configured aliases: {', '.join(aliases)}."
                )


        # -- image routing ------------------------------------------------------
        # Flint and Beam are text-only APIs: an image forwarded to either is dropped, so a task that
        # carries images must run on a vision-capable alias. Capability is a property of the MODEL
        # that is actually loaded, not of the alias name: a Basalt slot can serve a text-only quant,
        # so its advertised flag is verified against the live endpoint.
        vision_required = bool(task.get("vision_required"))
        vision_reroute = False
        original_alias = requested_alias

        def _vision_home(preferred: str, avoid: tuple[str, ...] = ()) -> str | None:
            """First alias that can accept an image AND is reachable right now.

            Order comes from the CATEGORIES: same category first (another pack on the same box may
            see images), then later rungs, then earlier ones. Local aliases are skipped when their
            endpoint is down — an unreachable local route would fail the task rather than reroute it
            — so an image task with the local rig offline lands on the first reachable alias whose
            entry declares vision instead of erroring out.

            `avoid` names aliases that are UNAVAILABLE for a reason this function cannot see (an
            exhausted allowance, learned the moment `_apply_monthly_cap` refused it). Without it a
            post-overflow repair bounces straight back to the alias that was just refused: its
            capability still says yes, so the walk returns it and the overflow charge is spent
            twice for a dispatch that cannot happen.
            """
            order = [preferred, *settings.vision_alternatives(preferred)]
            blocked = {canonical_alias(str(a)) for a in avoid if a}
            seen: set[str] = set()
            for name in order:
                if not name or name in seen or name not in aliases:
                    continue
                seen.add(name)
                if canonical_alias(str(name)) in blocked:
                    continue
                if not self._alias_supports_vision(name, aliases[name], settings):
                    continue
                if settings.is_local_alias(name) and not self._local_online(settings, aliases[name]):
                    continue
                return name
            return None

        if vision_required and not self._alias_supports_vision(requested_alias, aliases[requested_alias], settings):
            fallback = _vision_home(requested_alias)
            if fallback is None:
                raise DelegationRouteError(
                    f"Task requires vision but no reachable alias can accept images "
                    f"(requested {requested_alias!r}). Flint and Beam are text-only, and the local "
                    f"Basalt endpoint is currently "
                    f"{'online' if self._basalt_online(settings) else 'offline'}."
                )
            if fallback != requested_alias:
                requested_alias = fallback
                vision_reroute = True

        chosen_alias = requested_alias
        task_escalated = False
        if self._escalation is not None:
            try:
                esc_alias, was_esc = self._escalation.resolve_route(
                    session_id=(
                        task.get("parent_session_id")
                        or task.get("session_id")
                        or task.get("conversation_id")
                    ),
                    conversation_id=task.get("conversation_id"),
                    task=task,
                    requested_alias=requested_alias,
                    role_hint=str(agent_role) if agent_role else None,
                    # A candidate must be SPAWNABLE, not merely on the ladder: an entry that
                    # declares single_shot is skipped in selection instead of being chosen and
                    # then refused at dispatch. This reads the entry's capability only — no alias
                    # name or provider is compared anywhere on the path.
                    eligible=lambda n: not self._is_single_shot_alias(n, aliases, settings),
                    # The climb follows what each ENTRY declares: the category reader is the same
                    # one used by every other routing decision, so escalation never picks a target
                    # by name and never moves into the failing alias's own category.
                    category_of=lambda n: _alias_category(n, settings),
                )
                if was_esc and esc_alias in aliases:
                    chosen_alias = esc_alias
                    task_escalated = True
            except Exception:
                pass

        basalt_offline_reroute = False
        probe_error = ""

        if settings.is_local_alias(chosen_alias):
            basalt_cfg = aliases[chosen_alias]
            probe_url = str(basalt_cfg.get("health_url") or settings.basalt_health_url)
            probe = self._health.check(
                probe_url,
                timeout_s=settings.basalt_probe_timeout_s,
                ttl_s=settings.basalt_probe_ttl_s,
            )
            if not probe.online:
                chosen_alias = self._pick_offline_alias(
                    str(agent_role) if agent_role else None, settings, aliases
                )
                basalt_offline_reroute = True
                probe_error = probe.error

        # -- local slot occupancy (ONLINE but BUSY) -----------------------------
        # Being reachable is not being available. The number of usable lanes is decided HERE, in
        # code: the operator's configured `channels` is the authority, the endpoint's reported slot
        # count is only a LOWER bound on what the engine can do. Getting this wrong is what let a
        # '1' limit run three subagents — the ceiling used to be taken from the endpoint alone, so
        # the value the operator typed never entered the decision at all.
        basalt_busy = False
        busy_queued = False
        busy_no_alternative = False
        swap_required = False
        load_state = ""
        load_detail: dict[str, Any] = {}
        local_capacity: dict[str, Any] = {}
        exclusive_blocked = ""
        #: Claim id held from the ATOMIC admission above, for a Basalt dispatch. Empty for every
        #: other alias or when the reservation was released because the task left the rig.
        reserved_claim_id = ""
        # Bound before the branch so admission can use the /slots evidence when the probe DID run,
        # and falls back to config/endpoint discovery when it did not (probe disabled or a reroute).
        load = None
        busy_policy = str(settings.busy_policy or "prefer_other").strip().lower()
        if busy_policy not in BUSY_POLICIES:
            # An unrecognised policy must not silently disable the reroute: prefer_other is the
            # default, and a typo falling back to "queue" is how the bug comes back.
            busy_policy = "prefer_other"
        if settings.is_local_alias(chosen_alias):
            # NOTE: occupancy is read INSIDE the atomic reserve below, not here — a separate read
            # could go stale before the claim is written.
            if settings.basalt_load_probe:
                # A held claim forces a FRESH /slots read instead of trusting a cached idle.
                # Read occupancy WITHOUT the claim (non-atomic here is fine: this only decides
                # whether to bypass the probe cache; admission is settled under the lock below).
                load = self._probe_load(
                    settings, aliases[chosen_alias],
                    force=self._local_occupancy(chosen_alias) > 0,
                )
                load_state = load.state
                # A profile swap costs a 20-25s reload, so it is reported even when the slot is free:
                # routing to the non-resident local model is a cost decision the operator should see.
                requested_model = str(aliases[chosen_alias].get("model") or "")
                swap_required = bool(load.loaded_model and requested_model) and (
                    load.loaded_model != requested_model
                )
                load_detail = {
                    "state": load.state,
                    "slots": load.slots,
                    "busy_slots": load.busy_slots,
                    "loaded_model": load.loaded_model,
                    "source": load.source,
                    "detail": load.detail,
                    "swap_required": swap_required,
                    "lease_held": self._local_occupancy(chosen_alias) > 0,
                }
            # THE CEILING. `max(configured channels, endpoint slots)` — the operator's number is the
            # authority and the endpoint can only RAISE it (an engine that publishes 4 lanes is not
            # doing less than 4 because config says 1); a smaller endpoint report never lowers what
            # the operator allowed. Both sources are recorded so the decision is auditable.
            ceiling, ceiling_source = self._local_ceiling(chosen_alias, settings, load)
            endpoint_slots = int(getattr(load, "slots", 0) or 0)
            endpoint_busy = int(getattr(load, "busy_slots", 0) or 0)
            # OCCUPANCY READ ONLY — deliberately no claim here.
            #
            # Capacity at this point is a DECISION INPUT, not the decision: vision repair, cooldown
            # rerouting, the approval guard, Basalt preference and quota overflow can all change
            # `chosen_alias` after this line, so a claim taken here would be bound to a destination
            # that may never receive the task (the judge's B finding). Admission is therefore settled
            # ONCE, at the end, against the alias that will actually dispatch.
            own_claims = self._local_occupancy(chosen_alias)
            # A zero probe TTL disables claim recording by design (tests exercise the pure /slots
            # path); admission still refuses over capacity through the busy decision below.
            reserved_claim_id = ""
            # Occupancy is the larger of (a) what the endpoint sees working right now — which also
            # includes OTHER clients — and (b) the claims THIS process holds. Neither implies the
            # other: /slots cannot see a burst of routes resolved microseconds apart, before any
            # child has started, and the claim count cannot see a request from another host.
            occupied = max(endpoint_busy, own_claims)
            at_capacity = own_claims >= ceiling
            endpoint_saturated = endpoint_slots > 0 and occupied >= ceiling
            # EXCLUSIVITY: qwen4 and swift share ONE resident profile. A claim on either means the
            # other is at capacity no matter how many of its own lanes are free — asking for it costs
            # a 20-25s model reload and then serialises behind the same box. This is a HARD stop, and
            # it is reported as its own reason so the timeline says why rather than looking like load.
            exclusive_blocked = self._exclusive_peer_with_claims(chosen_alias, settings)
            probe_busy = bool(load is not None and load.busy)
            basalt_busy = at_capacity or endpoint_saturated or probe_busy or bool(exclusive_blocked)
            reasons: list[str] = []
            if at_capacity:
                reasons.append(f"claims {own_claims} at ceiling {ceiling} ({ceiling_source})")
            if endpoint_saturated and not at_capacity:
                reasons.append(f"endpoint reports {occupied}/{ceiling} lanes in use")
            if probe_busy and not (at_capacity or endpoint_saturated):
                reasons.append("liveness probe reports the rig busy")
            if exclusive_blocked:
                reasons.append(
                    f"exclusive local peer `{exclusive_blocked}` holds a claim "
                    "(profile swap, ~20-25s)"
                )
            local_capacity = {
                "ceiling": ceiling,
                "ceiling_source": ceiling_source,
                "occupied": occupied,
                "own_claims": own_claims,
                "at_capacity": at_capacity,
                "reason": "; ".join(reasons),
            }
            if exclusive_blocked:
                local_capacity["local_exclusive_blocked"] = exclusive_blocked
            if load_detail:
                load_detail.update(
                    {
                        "ceiling": ceiling,
                        "ceiling_source": ceiling_source,
                        "occupied": occupied,
                        "own_claims": own_claims,
                        "at_capacity": at_capacity,
                        "reason": local_capacity["reason"],
                    }
                )
                if exclusive_blocked:
                    load_detail["local_exclusive_blocked"] = exclusive_blocked
            if basalt_busy:
                if busy_policy == "queue_local":
                    busy_queued = True
                else:
                    alternatives = self._overflow_order(
                        chosen_alias, settings, aliases, require_vision=vision_required
                    )
                    # VISION IS A HARD FILTER, and it must be re-checked HERE rather than inherited:
                    # a text-only alias that receives an image drops it, so the child answers without
                    # the visual context and nothing in its output says so. `require_vision` above
                    # asks `_alias_supports_vision` per candidate (which also probes a Basalt alias),
                    # and this second gate makes the rule unconditional — the busy path may never be
                    # the one place an image silently disappears.
                    if vision_required:
                        alternatives = [
                            n
                            for n in alternatives
                            if self._alias_supports_vision(n, aliases[n], settings)
                        ]
                    # Never spend money to dodge a WAIT. If the only aliases left are metered
                    # (deepseek), the free local slot is still the cheapest place for this task, so it
                    # queues instead of being billed. This is what keeps the busy path from turning
                    # "the rig is generating" into "charge the API allowance", and it is why an image
                    # task queues locally rather than buying vision.
                    free_alternatives = [
                        n for n in alternatives if not self._is_paid_alias(n, aliases)
                    ]
                    # A replacement candidate must satisfy EVERY eligibility rule the original path
                    # enforces, not just quota. `_next_overflow_alias` consults only the allowance, so
                    # a reroute could land on an alias that is in cooldown (the provider will 429 it)
                    # or, before the vision filter above grew this second gate, on one that cannot
                    # accept the image. Filtering here keeps the busy path from editing the rules by
                    # omission — the single most common way a fallback path rots.
                    def _eligible(name: str) -> bool:
                        if vision_required and not self._alias_supports_vision(
                            name, aliases[name], settings
                        ):
                            return False
                        _cfg = aliases.get(name) or {}
                        if self._route_cooldown(
                            str(_cfg.get("provider") or ""), str(_cfg.get("model") or "")
                        ):
                            return False
                        return True

                    free_alternatives = [n for n in free_alternatives if _eligible(n)]
                    if not free_alternatives:
                        # No free hosted alias can take it (for an image task that is guaranteed: the
                        # free hosted aliases are text-only). Refusing would fail the task outright,
                        # which is worse than waiting on the free local slot: queue it and say so.
                        busy_no_alternative = True
                    else:
                        _alt = self._next_overflow_alias(free_alternatives, settings)
                        if _alt:
                            chosen_alias = _alt
                            load_detail["rerouted_from"] = canonical_alias(requested_alias)
                        else:
                            # No eligible (quota-bearing) alternative: queue locally
                            # rather than dispatching an unchecked alias.
                            busy_no_alternative = True
        # NOTE: the reservation taken for this route on a Basalt alias is RELEASED above when the
        # dispatch leaves the rig, and KEPT when it stays (including `queue_local`). That distinction
        # is load-bearing in both directions: releasing on a reroute prevents a phantom occupant,
        # keeping it under queue_local prevents the next task from double-booking the same lane.
        # It also expires on its own after one probe TTL, so a crash cannot wedge the slot.
        # (An earlier design deliberately never released it, which made the third task of a burst see
        # an idle rig after the second had cleared it — the defect the atomic reserve now closes.)


        # A vision task must not land on a text-only alias through escalation, the Basalt-offline
        # reroute, or a free-alias overflow; promote it to the nearest REACHABLE vision-capable alias.
        if vision_required and chosen_alias in aliases and not self._alias_supports_vision(
            chosen_alias, aliases[chosen_alias], settings
        ):
            fallback = _vision_home(chosen_alias)
            if fallback is None:
                raise DelegationRouteError(
                    f"Task requires vision but it was routed through {chosen_alias!r} and no "
                    f"reachable alias can accept images. Refusing rather than sending an image to "
                    f"a text-only model."
                )
            chosen_alias = fallback
            vision_reroute = True

        # RATE-LIMIT COOLDOWN, checked on the chosen alias BEFORE reservation: a cooled alias must not
        # be charged. Some free aliases publish no usage counter at all (Solar Mini on the Nous plan),
        # so an HTTP 429 is the ONLY evidence the allowance is gone. Without this the router keeps
        # picking the free alias, burns a request rediscovering the same 429, and repeats on every
        # dispatch. A cooled route is skipped deterministically, like a busy or offline alias.
        cooldown_detail: dict[str, Any] = {}
        if chosen_alias in aliases:
            _cfg = aliases[chosen_alias]
            _cool = self._route_cooldown(str(_cfg.get("provider") or ""), str(_cfg.get("model") or ""))
            if _cool:
                cooldown_detail = dict(_cool)
                _alt = self._pick_cooldown_alternative(
                    chosen_alias, aliases, settings,
                    require_vision=vision_required,
                )
                if _alt:
                    cooldown_detail["rerouted_to"] = _alt
                    chosen_alias = _alt
                else:
                    cooldown_detail["no_alternative"] = True


        alias_cfg = aliases[chosen_alias]

        # TWO HARD GUARDS on the FINAL alias. Everything above (escalation, offline reroute, cap
        # overflow, cooldown) can move `chosen_alias`, so this is the only place where the decision is
        # actually settled — guarding earlier would leave a path around it.
        #
        # 1. APPROVALS NEVER GO TO A WEAK-FREE ALIAS. The user's rule: flint must never do an
        #    approval, because it is not intelligent enough and it wastes a metered request. That was
        #    previously enforced only by a config value, which any fallback chain could overwrite.
        #    A guard that CORRECTS rather than raises is right here: the approval still has to happen,
        #    and failing the dispatch outright would strand the caller on a step that must complete.
        approval_guard = self._guard_approval_alias(
            chosen_alias, aliases, settings, agent_role=agent_role
        )
        approval_corrected = None
        if approval_guard is not None:
            approval_corrected = chosen_alias
            chosen_alias = approval_guard
            alias_cfg = aliases[chosen_alias]
        elif approval_table_refused is not None:
            # The ROUTING TABLE for approval roles already refused a disallowed alias
            # (an explicit `alias="flint"` on an approval task, or a role map that
            # points the role at one) and moved the request to an allowlisted alias.
            # The dispatch is already on an allowed alias, so only the record of the
            # refusal is missing.
            approval_corrected = approval_table_refused
            alias_cfg = aliases[chosen_alias]

        # 2. BASALT FIRST, ALWAYS, with one stated exception. A free hosted alias is NOT an equal
        #    alternative to the local rig — it is the overflow for a local reason: Basalt offline, the
        #    single slot already leased, an image the local model cannot take, or an explicit request
        #    for that alias. Without this, a healthy host still leaked work to a capped alias, which
        #    is the pattern the user reported and asked to be made true in code rather than in prose.
        basalt_pref = self._prefer_local_alias(
            chosen_alias, requested_alias=requested_alias, aliases=aliases, settings=settings,
            basalt_offline=basalt_offline_reroute, basalt_busy=basalt_busy,
            require_vision=vision_required, task_escalated=task_escalated,
        )
        basalt_corrected = None
        if basalt_pref is not None:
            basalt_corrected = chosen_alias
            chosen_alias = basalt_pref
            alias_cfg = aliases[chosen_alias]
            # NO claim here: with a COUNTABLE lease an early claim plus the final one below would
            # register two occupied lanes for a single dispatch. The claim belongs at the one place
            # the route is settled, which is after the cap/vision paths.

        # -- monthly free-alias allowance ---------------------------------------
        # Reserved only AFTER eligibility (approval, vision, health, cooldown, basalt-prefer)
        # is settled, so the alias that is actually dispatched is the one charged. An abandoned
        # candidate (replaced above) is never reserved.
        cap_overflow = False
        cap_detail: dict[str, Any] = {}
        cap_reserved_alias = chosen_alias
        chosen_alias, cap_overflow, cap_detail = self._apply_monthly_cap(
            chosen_alias, aliases, settings, str(agent_role) if agent_role else None
        )
        # A VISION TASK MUST NOT STILL BE ON A TEXT-ONLY ALIAS after the cap walk. Each overflow can
        # land on an alias that cannot take an image (the configured overflow target is typically the
        # text-only `beam`), and re-reserving THAT alias can overflow again — onto another text-only
        # route. One repair is not enough: loop until the settled alias accepts images or there is
        # nowhere left that does, in which case REFUSE. Silently dispatching is how a child answers an
        # image it never received, authoritatively and blind.
        #
        # `_vision_home` is walked with the refused aliases excluded. The alias whose allowance was
        # refused (`cap_reserved_alias`) is UNAVAILABLE for this route even though its capability still
        # reads as vision-capable; without the exclusion `vision_alternatives` lists the
        # same-category origin first and the task bounces back to the reservation that just failed.
        _refused: list[str] = []
        while (
            cap_overflow
            and vision_required
            and chosen_alias in aliases
            and not self._alias_supports_vision(chosen_alias, aliases[chosen_alias], settings)
        ):
            fallback = _vision_home(chosen_alias, avoid=(cap_reserved_alias, *_refused))
            if not fallback:
                # The pre-cap path RAISES here. Silently continuing sent a vision task to a text-only
                # alias with no image, so the child answered blind and its output looked authoritative.
                # RELEASE FIRST: refusing is not a dispatch, so no alias may keep a charge for it —
                # a refused month must not also be a billed one.
                self._release_cap_reservation(cap_reserved_alias, cap_detail, aliases, settings)
                raise DelegationRouteError(
                    f"Task requires vision but the overflow alias `{chosen_alias}` cannot accept "
                    "images and no vision-capable fallback is configured."
                )
            # RETURN THE RESERVATION WE JUST SPENT ON THE ALIAS WE ARE ABANDONING, then charge the
            # alias that will actually run. Without this the cap was paid twice: `beam` was charged a
            # request it never received (the overflow alias, abandoned because it cannot take an
            # image) while the vision alias that really ran was never counted.
            self._release_cap_reservation(cap_reserved_alias, cap_detail, aliases, settings)
            if cap_reserved_alias:
                _refused.append(cap_reserved_alias)
            chosen_alias = fallback
            vision_reroute = True
            # Re-reserve against the destination so the dispatch is metered. A destination outside
            # the capped set returns unchanged, which is correct — only aliases with a configured
            # allowance are counted here.
            cap_detail = {}
            cap_overflow = False
            cap_reserved_alias = chosen_alias
            chosen_alias, cap_overflow, cap_detail = self._apply_monthly_cap(
                chosen_alias, aliases, settings, str(agent_role) if agent_role else None
            )

        alias_cfg = aliases[chosen_alias]

        # ADVISORY for a NON-Basalt alias already at its configured channel count. Computed BEFORE
        # this dispatch claims, so it describes the OTHER tasks in flight: the first task at limit 1
        # is not "over", the second one is. Never blocks — the operator was explicit that only the
        # local rig's lanes are hard; a hosted provider queues anything beyond its own limit.
        advisory_limit = self._advisory_parallel_limit(chosen_alias, settings)

        # ============================ ADMISSION, ONCE, AT THE END ========================
        # The route is fully settled here: escalation, offline reroute, busy reroute, vision
        # repair, cooldown, the approval guard, Basalt preference and quota overflow have all
        # run, so `chosen_alias` is the alias that will actually dispatch. This is the ONLY place
        # a lane is claimed.
        #
        # Doing it earlier was wrong in both directions (found in review):
        #   * a claim taken before these steps is bound to a destination that may never receive the
        #     task — a phantom occupant that makes the next real local task queue;
        #   * checking capacity earlier and claiming later is a TOCTOU race: two concurrent tasks
        #     both read the last lane as free and both take it. Measured: 12 concurrent tasks against
        #     a 4-lane ceiling were all granted.
        # `_reserve_local_slot` decides AND records under one lock, so neither can happen.
        #
        # A denial is a real refusal, not a metadata change: dispatching anyway is precisely how the
        # ceiling became decorative. The task is refused with what was contended, so the caller can
        # retry rather than silently over-committing the rig.
        claim_id = ""
        if settings.is_local_alias(chosen_alias):
            # PASS THE /slots EVIDENCE INTO ADMISSION.
            #
            # This recomputed the ceiling with `load=None`, discarding the endpoint's slot count that
            # the block above had just read. On an install with no explicit `channels` and no /props
            # capacity, the probe reports 4 lanes for routing while admission decides against a
            # default of 1 — so the route advertises four lanes and then rejects the second task with
            # a one-lane ceiling. The same `load` object decides both, so the numbers cannot disagree.
            _ceiling, _src = self._local_ceiling(chosen_alias, settings, load)
            _granted, _cid, _seen = self._reserve_local_slot(chosen_alias, settings, _ceiling)
            if not _granted:
                raise DelegationRouteError(
                    f"The local rig is at capacity for {chosen_alias!r} "
                    f"({_seen} of {_ceiling} lane(s) already claimed, each claim valid for one probe "
                    f"TTL). Refusing to dispatch past the hard ceiling — retry when a lane frees."
                )
            claim_id = _cid
            local_capacity["admitted"] = True
            local_capacity["occupied_at_admission"] = _seen
        else:
            # A hosted alias: the operator was explicit that only the local rig's lanes are hard, so
            # this records an in-process count for the advisory above rather than gating dispatch.
            claim_id = self._claim_local_slot(chosen_alias, settings)

        # LOCAL FIRST, as a signal rather than a reminder. A free alias chosen while Basalt is up is
        # only ever justified by light parallelism; anything else means work that could have been
        # free is being charged to a 1000-request monthly cap. Surfacing it on the route is how a
        # pattern of that becomes visible instead of quietly draining the month.
        avoidable_free_spend = self._avoidable_free_spend(
            alias=chosen_alias,
            requested_alias=requested_alias,
            basalt_offline=basalt_offline_reroute,
            basalt_busy=basalt_busy,
            settings=settings,
        )

        route: dict[str, Any] = {}
        allowed_keys = _BASE_ROUTE_KEYS + (
            ("context_length",) if settings.pass_context_length_in_route else ()
        )
        for key in allowed_keys:
            if key in alias_cfg and alias_cfg[key] is not None:
                route[key] = list(alias_cfg[key]) if isinstance(alias_cfg[key], list) else alias_cfg[key]
        # An effort the route's provider/model does not honour must never
        # travel: the host REFUSES unknown levels, so a hand-edited literal
        # (e.g. the display value "n/a") would park a request-time failure on
        # the route. Omit it here — the host then falls back to the
        # delegation/parent level — and never rewrite the config to do so.
        _effort = route.get("reasoning_effort")
        if _effort is not None and str(_effort) not in thinking_options(
                alias_cfg.get("provider"), alias_cfg.get("model")):
            route.pop("reasoning_effort", None)
        # Provenance always travels, even when the configured id was already correct: a reader must be
        # able to tell "the endpoint confirmed this id" from "we fell back to config".
        if settings.is_basalt_alias(chosen_alias):
            route["model_source"] = str(alias_cfg.get("model_source") or "config")
        # The context window comes from the ENDPOINT, not the stored entry: a config snapshot goes
        # stale the moment the engine is re-provisioned, and a route advertising half the real window
        # makes the caller plan for context it actually has. The source travels with it so nobody has
        # to guess whether the number is live.
        if settings.pass_context_length_in_route:
            live_ctx, ctx_source = settings.effective_context_length(chosen_alias)
            if live_ctx:
                route["context_length"] = int(live_ctx)
                route["context_source"] = ctx_source

        if cooldown_detail:
            route["rate_limited"] = cooldown_detail

        if role_alias_missing:
            # The substitution is reported on the ROUTE, not just logged: a role silently routed to a
            # alias its config never named is the kind of drift that hides a broken config for weeks.
            route["role_alias_missing"] = role_alias_missing

        if disabled_skipped:
            route["disabled_skipped"] = list(disabled_skipped)

        # A guard that CORRECTS must say so. Silently rewriting the alias would make the route claim a
        # dispatch that never happened, and hide the very drift the guard exists to catch.
        if approval_corrected is not None:
            route["approval_alias_corrected"] = {
                "from": approval_corrected,
                "to": chosen_alias,
                "reason": "approvals run only on an approved alias (deepseek, sol)",
            }
        if basalt_corrected is not None:
            route["local_preferred"] = {
                "from": basalt_corrected,
                "to": chosen_alias,
                "reason": "local Basalt was healthy and idle, so the capped hosted alias was not spent",
            }

        suffix = f"{chosen_alias}:{agent_role}" if agent_role else chosen_alias
        tags: list[str] = []
        if approval_corrected is not None:
            tags.append("approval-alias-corrected")
        if basalt_corrected is not None:
            tags.append("basalt-preferred")
        if cooldown_detail:
            tags.append("rate-limited-cooldown")
        if task_escalated:
            tags.append("escalated")
        if basalt_offline_reroute:
            tags.append("basalt-offline")
        if vision_reroute:
            tags.append("vision-rerouted")
        if basalt_busy and settings.is_local_alias(chosen_alias):
            # The task STAYED local: labelled with the queue tags below, not this one.
            pass
        elif basalt_busy:
            # TWO label families, because they mean opposite things and must be distinguishable in
            # the ledger: `basalt-busy-rerouted` is work that LEFT the rig, `basalt-busy-queued` /
            # `basalt-busy-no-alternative` is work that stayed and will wait for the slot.
            tags.append("basalt-busy-rerouted")
        if avoidable_free_spend:
            tags.append("free-alias-despite-basalt")
            route["avoidable_free_spend"] = True
        if cap_overflow:
            tags.append("cap-overflow")
        if role_alias_missing:
            tags.append("role-alias-missing")
        if swap_required:
            tags.append("local-swap-required")
        if busy_queued:
            # Distinguishes "the operator asked to wait" from "there was nowhere else to go", which
            # are the same route but a different decision to review.
            tags.append("basalt-busy-queued")
        if busy_no_alternative:
            tags.append("basalt-busy-no-alternative")
        if exclusive_blocked:
            # Distinct from load: the rig may be half-empty and still refuse the OTHER local profile.
            # The timeline must say "profile swap" rather than look like ordinary saturation.
            tags.append("local-exclusive-blocked")
        if advisory_limit:
            tags.append("parallel-advisory")
        label = f"{suffix}({','.join(tags)})" if tags else suffix
        route["label"] = label

        # Occupancy metadata travels WITH the route so a caller can see why it was moved without
        # re-probing. Only present when a Basalt alias was considered, so a deepseek route does not
        # carry a misleading "idle local rig" note.
        if local_capacity:
            # Present whether or not the load probe ran (`basalt_load_probe: false` still records
            # the claim count and the ceiling), so the enforced decision is always auditable.
            route["local_capacity"] = local_capacity
        if load_state:
            route["basalt_load"] = load_detail
            route["busy_policy"] = busy_policy
            if basalt_busy:
                route["basalt_busy"] = True
            if busy_queued or busy_no_alternative:
                # Both mean "kept the local route and will wait"; the two keys below say WHICH.
                route["basalt_busy_queued"] = True
            if busy_no_alternative:
                # Queued because there was nowhere else to go, not because the operator asked.
                route["basalt_busy_no_alternative"] = True
        if exclusive_blocked:
            route["swap_required"] = True
            route["local_exclusive_blocked"] = {
                "alias": exclusive_blocked,
                "reason": (
                    f"`{exclusive_blocked}` shares this rig's single resident profile; "
                    "running both costs a 20-25s reload and still serialises"
                ),
            }
        if swap_required:
            route["swap_required"] = True
        if advisory_limit:
            # ADVISORY ONLY: the task still dispatches. Says the alias is at its configured lane
            # count and that the provider will queue anything further.
            route["parallel_limit"] = advisory_limit

        if self._on_route is not None:
            try:
                self._on_route(
                    {
                        "alias": chosen_alias,
                        "requested_alias": original_alias,
                        # A dispatch identity, so a completion can be paired with the route that
                        # caused it. Without one the dashboard can only match by arrival order, which
                        # credits a fresh child's stop to an older lost one and reads green while work
                        # is genuinely gone.
                        #
                        # Only a genuine PER-DISPATCH id is accepted. A bare `session_id` is the
                        # parent's conversation, shared by every sibling dispatch, so using it as an
                        # identity would pair a stop with an unrelated route. And the value is stored
                        # UNTRUNCATED: the reader compares ids for equality, so clipping one side to
                        # 64 chars silently broke the match for a long id.
                        "dispatch_id": _usable_id(task),
                        "agent_role": agent_role or "default",
                        "label": label,
                        "provider": route.get("provider", "<inherit>"),
                        "model": route.get("model", "<inherit>"),
                        "context_length": alias_cfg.get("context_length"),
                        "fallback_providers": route.get("fallback_providers"),
                        "basalt_offline_reroute": basalt_offline_reroute,
                        "task_escalated": task_escalated,
                        "vision_required": vision_required,
                        "vision_rerouted": vision_reroute,
                        "cap_overflow": cap_overflow,
                        "basalt_busy": basalt_busy,
                        "basalt_busy_queued": busy_queued or busy_no_alternative,
                        "basalt_load": load_detail or None,
                        "local_capacity": local_capacity or None,
                        "swap_required": swap_required,
                        "local_exclusive_blocked": exclusive_blocked or "",
                        "busy_policy": busy_policy if load_state else "",
                        "role_alias_missing": role_alias_missing,
                        "disabled_skipped": disabled_skipped or None,
                        "quota": cap_detail or None,
                        "probe_error": probe_error,
                        "goal_preview": str(task.get("goal", ""))[:160],
                    }
                )
            except Exception:
                pass

        return route

    def _release_cap_reservation(
        self,
        alias: str,
        cap_detail: dict[str, Any],
        aliases: dict[str, dict[str, Any]],
        settings: OrchestrateSettings,
    ) -> None:
        """Undo the reservation `_apply_monthly_cap` took, whichever alias it charged.

        `_apply_monthly_cap` has two ways to take a reservation: the original alias when it still has
        allowance, or the overflow alias when it does not. Its return dict describes the ORIGINAL
        alias, with the overflow's own result nested under `overflow_quota` — so reading only
        `cap_detail["granted"]` is wrong whenever the overflow is what got charged (it is False for
        the exhausted original). Measured on the reachable path: qwen4 exhausted, overflow beam, and
        both stayed charged while the dispatch went to deepseek.

        Best effort: a bookkeeping failure must not turn a routing decision into an exception, and an
        older store without the release path simply keeps the previous behaviour.
        """
        if not cap_detail:
            return
        store = self._quota_store
        release = getattr(store, "release_alias_slot", None) if store is not None else None
        if release is None:
            return

        overflow_quota = cap_detail.get("overflow_quota")
        if isinstance(overflow_quota, dict) and overflow_quota.get("granted"):
            charged = str(overflow_quota.get("alias") or cap_detail.get("overflow_to") or "")
            # TWO reservations exist when the route overflowed: the exhausted original was charged
            # on its failed attempt only if it still had room (checked below), and the overflow alias
            # was charged for the retry. The original is reserved too whenever the store granted it
            # before deciding it was over, so returning only the overflow would leave the original
            # billed for a dispatch that never happened.
            if alias and alias != charged:
                original_granted = bool(cap_detail.get("granted"))
                if original_granted:
                    self._release_one(alias, settings, release)
        elif cap_detail.get("granted"):
            charged = alias
        else:
            return
        if not charged:
            return
        self._release_one(charged, settings, release)

    @staticmethod
    def _release_one(charged: str, settings: OrchestrateSettings, release: Any) -> None:
        """Return ONE reservation for `charged`. Best effort; never raises."""
        period = str((settings.free_alias_cap_period or {}).get(charged, "month")).lower()
        try:
            release(charged, int((settings.free_alias_monthly_cap or {}).get(charged) or 0),
                    period=period)
        except (OSError, AttributeError, TypeError, ValueError):
            pass

    def _apply_monthly_cap(
        self,
        alias: str,
        aliases: dict[str, dict[str, Any]],
        settings: OrchestrateSettings,
        agent_role: str | None,
        _depth: int = 0,
    ) -> tuple[str, bool, dict[str, Any]]:
        """Reserve one request against ``alias``'s monthly allowance, overflowing when exhausted.

        ``_depth`` bounds overflow chaining: one hop only.
        """
        caps = settings.free_alias_monthly_cap or {}
        if alias not in caps:
            return alias, False, {}
        cap = int(caps.get(alias) or 0)
        if cap <= 0:
            return alias, False, {}

        store = self._quota_store
        if store is None:
            return alias, False, {}

        # The cap window differs per alias: flint and beam are 1000 requests PER DAY, not per month.
        period = str((settings.free_alias_cap_period or {}).get(alias, "month")).lower()
        # `reserve_alias_slot` is the alias-named form; a store older than the rename still exposes
        # the previous `reserve_*_slot` spelling. Falling back keeps the cap ENFORCED across the
        # split rather than exploding into the generic handler below, which would only log
        # "unavailable" and let the dispatch through — a fail-open on a quota guard is worse than
        # the naming bug it works around.
        _reserve = getattr(store, "reserve_alias_slot", None)
        if _reserve is None:
            _reserve = getattr(store, "reserve_tier_slot", None)
        try:
            if _reserve is None:
                raise AttributeError("store exposes neither the alias-named nor legacy reserve slot")
            res = _reserve(alias, cap, period=period)
        except (OSError, AttributeError) as exc:
            # The budget file could not be written (locked, read-only, full disk). Refusing here
            # would turn a bookkeeping failure into a total dispatch outage, so the free alias is
            # allowed through and the failure is surfaced in the route metadata instead.
            return alias, False, {
                "cap_unenforced": True,
                "reason": f"could not record the monthly reservation ({type(exc).__name__}: {exc})",
            }
        if res.get("granted"):
            return alias, False, res

        overflow = str(settings.free_alias_cap_overflow or "").strip().lower()
        if not overflow or overflow == "refuse" or overflow not in aliases:
            window = "Daily" if res.get("period") == "day" else "Monthly"
            raise DelegationRouteError(
                f"{window} allowance for `{alias}` is exhausted ({res['used']}/{cap} requests in "
                f"{res['bucket']}); it resets on {res['resets']}. No overflow alias is configured "
                f"(free_alias_cap_overflow={settings.free_alias_cap_overflow!r})."
            )
        if overflow == alias:
            raise DelegationRouteError(
                f"Monthly allowance for `{alias}` is exhausted ({res['used']}/{cap}) and it is also "
                f"the configured overflow alias; refusing rather than looping."
            )
        # An approval task may never overflow onto an alias that is not approval-capable, even if it
        # is the only one with quota left: approvals run only on entries that declare the capability.
        if _is_approval_task(agent_role) and overflow not in _approval_allowed(settings):
            raise DelegationRouteError(
                f"Monthly allowance for `{alias}` is exhausted and the configured overflow alias "
                f"`{overflow}` is not an approved alias for approval tasks; refusing rather than "
                f"routing an approval onto a non-approved alias."
            )
        # Meter the OVERFLOW TARGET too. It used to be handed back unreserved, so once the first
        # alias was exhausted every subsequent task overflowed into it without limit — and the
        # default overflow alias (`deepseek`) plus `beam` are both quota-limited at the provider.
        # `_depth` guarantees one hop, so flint -> beam -> flint cannot loop.
        if _depth >= 1:
            raise DelegationRouteError(
                f"Monthly allowance for `{alias}` is exhausted and the overflow alias `{overflow}` "
                f"is also exhausted; refusing rather than overflowing twice."
            )
        target, target_overflowed, target_res = self._apply_monthly_cap(
            overflow, aliases, settings, agent_role, _depth=_depth + 1
        )
        if target_overflowed:
            raise DelegationRouteError(
                f"Monthly allowance for `{alias}` is exhausted and `{overflow}` overflowed again; "
                f"refusing rather than chaining overflows."
            )
        res["overflow_to"] = target
        res["overflow_quota"] = target_res
        return target, True, res

    def _alias_supports_vision(
        self, alias_name: str, alias_cfg: dict[str, Any] | None, settings: OrchestrateSettings
    ) -> bool:
        """Whether the alias can actually receive images right now.

        A statically configured ``supports_vision`` is only a claim; for a Basalt alias the live
        endpoint is asked, because whichever quant is resident decides it. Basalt membership is
        decided by provider, not by the alias being named "local" — a renamed Basalt alias used to
        lose vision entirely and image tasks were refused.
        """
        if not self._declares_vision(alias_name, alias_cfg, settings):
            return False
        if not settings.is_basalt_alias(alias_name):
            return True
        # The endpoint's metadata is not always right: a quant can accept images while advertising
        # text-only. `trust_supports_vision` makes the alias's configured claim authoritative and skips
        # the probe. It must be set deliberately per alias — the default stays "verify", because
        # trusting a stale claim is how an image reaches a text-only model and is silently dropped.
        if bool((alias_cfg or {}).get("trust_supports_vision", False)):
            return True
        probe_url = str((alias_cfg or {}).get("health_url") or settings.basalt_health_url)
        model_id = str((alias_cfg or {}).get("model") or "")
        # Cache key includes WHAT was probed. Keying on the alias name alone meant a positive result
        # from one endpoint (or one model) survived a config change to another, so a alias pointing at a
        # text-only quant could keep receiving images because an earlier probe of a different model
        # said yes.
        cache_key = f"{alias_name}|{model_id}|{probe_url}"
        cached = self._vision_cache.get(cache_key)
        if cached is not None:
            capability, checked_at = cached
            # Honour the probe TTL. Caching forever meant a vision-capable quant seen once kept
            # receiving images after Basalt swapped in a text-only one — the module's own comment
            # ("whichever quant is resident decides it") held only until the first probe.
            if (time.monotonic() - checked_at) < settings.basalt_probe_ttl_s:
                return capability
        capability = self._probe_vision(probe_url, settings, model_id)
        self._vision_cache[cache_key] = (capability, time.monotonic())
        return capability

    def _basalt_online(self, settings: OrchestrateSettings) -> bool:
        """Whether the local Basalt endpoint is answering right now.

        Every Basalt alias shares one endpoint, so this is asked once per route and cached by the
        health monitor's own TTL. A routing decision that proposed a Basalt alias while the endpoint is
        down would simply fail at dispatch, which for a vision task means an image with nowhere to go.
        """
        return self._local_online(settings)

    def _local_online(
        self,
        settings: OrchestrateSettings,
        alias_cfg: dict[str, Any] | None = None,
    ) -> bool:
        """Whether the endpoint serving this LOCAL alias is answering right now.

        Reads the alias's own `health_url` when it declares one, so a provider the operator designated
        `local` is probed at ITS endpoint instead of at the built-in Basalt default. Falls back to the
        configured health URL. Never raises: a probe that cannot run is not evidence of health.
        """
        url = str((alias_cfg or {}).get("health_url") or settings.basalt_health_url or "")
        try:
            probe = self._health.check(
                url,
                timeout_s=settings.basalt_probe_timeout_s,
                ttl_s=settings.basalt_probe_ttl_s,
            )
            return bool(probe.online)
        except Exception:
            # A probe that cannot run is not evidence of health. Treat it as offline so a vision task
            # is routed to a alias that can actually take it rather than one that may not exist.
            return False

    def _declares_vision(
        self,
        alias_name: str,
        alias_cfg: dict[str, Any] | None,
        settings: "OrchestrateSettings | None" = None,
    ) -> bool:
        """Whether the alias claims image support, from its ENTRY rather than its name.

        An explicit ``supports_vision`` in the alias's own config WINS, including an explicit
        ``false`` — a config that says an alias is text-only must never be overridden by the module's
        default view. When the route's entry is silent, the alias TABLE is consulted (the same
        declaration, resolved through settings), and only then the shipped default view. This keeps a
        renamed or newly added alias working without editing a name list.
        """
        cfg = alias_cfg or {}
        if "supports_vision" in cfg:
            return bool(cfg["supports_vision"])
        if settings is not None:
            entry = (settings.alias_map().get(canonical_alias(alias_name)) or {})
            if "supports_vision" in entry:
                return bool(entry["supports_vision"])
        return canonical_alias(alias_name) in VISION_CAPABLE_ALIASES
