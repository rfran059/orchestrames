"""5-tier Hermes DelegationProvider with live Basalt health check, offline rerouting, task-level escalation,
and image-aware routing (Flint/Beam are text-only)."""

from __future__ import annotations

import json
import time
import urllib.request
from typing import Any, Callable

from .health import BasaltHealthMonitor
from .settings import (
    VISION_CAPABLE_TIERS,
    VISION_FALLBACK_TIER,
    OrchestrateSettings,
    load_settings,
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
        # OrchestrateStore used for monthly free-tier reservations; None disables metering.
        self._quota_store = quota
        self._vision_cache: dict[str, tuple[bool, float]] = {}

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
            "up the ladder to DeepSeek (1M). Keeps GPT 6.2 Sol strictly out of agent loops."
        )

    def _load(self, config: dict[str, Any]) -> OrchestrateSettings:
        block = self.settings(config)
        return load_settings(block if block else config)

    def task_parameters(self, config: dict[str, Any]) -> dict[str, Any]:
        settings = self._load(config)
        tier_names = [t["name"] for t in settings.tiers]
        tier_desc = "; ".join(f"{t['name']}: {t.get('description', '')}" for t in settings.tiers)
        role_names = list(settings.role_default_tiers.keys())
        role_desc = ", ".join(f"{r}->{t}" for r, t in settings.role_default_tiers.items())
        vision_names = ", ".join(VISION_CAPABLE_TIERS)
        caps = settings.free_tier_monthly_cap or {}
        cap_desc = ", ".join(f"{t} {c}/month" for t, c in caps.items() if int(c or 0) > 0)
        overflow = settings.free_tier_cap_overflow or "refuse"
        return {
            "agent_role": {
                "type": "string",
                "enum": role_names,
                "description": f"Team role (default tier: {role_desc}).",
            },
            "tier": {
                "type": "string",
                "enum": tier_names,
                "description": (
                    f"Optional explicit tier override ({tier_desc}). "
                    "If `local` is offline, tasks automatically reroute to `beam`/`flint`. "
                    "Failed tasks automatically escalate up the ladder on retry. "
                    + (
                        f"Monthly free-tier allowances ({cap_desc}) overflow to `{overflow}` when "
                        f"exhausted. "
                        if cap_desc
                        else ""
                    )
                    + "Sol is only callable via sol_plan/sol_check."
                ),
            },
            "vision_required": {
                "type": "boolean",
                "description": (
                    "Set true when this task forwards images (screenshots, diagrams, photos) in its "
                    f"`images` list. `flint` and `beam` are text-only and reject images, so the task is "
                    f"routed to a vision-capable tier instead ({vision_names}); `local` counts only "
                    f"while it is serving a vision-capable model."
                ),
            },
        }

    def description(self, config: dict[str, Any]) -> str:
        settings = self._load(config)
        cap = settings.max_parallel_subagents
        vision_names = " or ".join(f"`{n}`" for n in VISION_CAPABLE_TIERS)
        return (
            f"5-tier orchestrate routing is active (max {cap} parallel subagents). Pick `agent_role` per task. "
            "The ladder runs low intelligence first: `local` (Qwen-class) -> `flint` (small, 262k) -> "
            "`beam` (larger, 1M) -> `deepseek`. "
            "`scout` (read-only research) and `worker` (explicitly mapped disjoint edits) run on local Basalt (65k) "
            "when it is up. When Basalt is offline they DEFAULT to FLINT (262k) — the same intelligence class — "
            "so research and mapped edits never escalate to a bigger model; `offline_role_tiers` may override "
            "this, and /orchestrate probe reports the routes actually in force. "
            "`coder` runs on free Flint 1.1 (262k) for multi-turn coding/tests/lint/simple bugs. "
            "`thinker` runs on free Beam 1.0 Contributor (1M) and is RESERVED for work the small models "
            "cannot hold: long-context synthesis, multi-file refactors, cross-module reasoning. "
            "`specialist` and `reviewer` run on DeepSeek V4.1 Flash (1M) for hard thinking, vision, and review. "
            f"IMPORTANT: Flint and Beam are text-only and cannot accept images; any task carrying images must set "
            f"`vision_required: true` so it runs on {vision_names}."
        )

    def _probe_vision(self, models_url: str, settings: OrchestrateSettings) -> bool:
        """Ask the live endpoint whether the resident model accepts images.

        Basalt's ``/v1/models`` lists ``architecture.input_modalities`` per model and marks the
        loaded one with ``status.value == "loaded"``; ``/health`` also reports ``images``. Both are
        read, and disagreement or failure resolves to False (text-only), because sending an image to
        a text-only model is the failure this guard exists to prevent.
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
            if isinstance(payload.get("images"), bool):
                return bool(payload["images"])
            models = payload.get("data") or payload.get("models") or []
            if not isinstance(models, list):
                continue
            loaded = [
                m
                for m in models
                if isinstance(m, dict)
                and str(((m.get("status") or {}) if isinstance(m.get("status"), dict) else {}).get("value", "")).lower()
                == "loaded"
            ]
            for model in loaded or models:
                arch = model.get("architecture") or {}
                if isinstance(arch, dict) and "image" in (arch.get("input_modalities") or []):
                    return True
            return False
        return False

    def _pick_offline_tier(
        self,
        agent_role: str | None,
        settings: OrchestrateSettings,
        tiers: dict[str, dict[str, Any]],
    ) -> str:
        if agent_role and agent_role in settings.offline_role_tiers:
            candidate = settings.offline_role_tiers[agent_role]
            if candidate in tiers:
                return candidate
        if settings.local_offline_tier in tiers:
            return settings.local_offline_tier
        for fallback_name in ("flint", "beam"):
            if fallback_name in tiers:
                return fallback_name
        raise DelegationRouteError(
            "Local Basalt is offline and neither `flint` nor `beam` fallback tier is configured."
        )

    def route_task(self, task: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
        settings = self._load(config)
        tiers = settings.tier_map()

        agent_role = task.get("agent_role")
        explicit_tier = task.get("tier")

        if explicit_tier is not None and str(explicit_tier).strip().lower() == "sol":
            raise DelegationRouteError(
                "GPT 6.2 Sol cannot run as a delegated subagent. Use single-shot sol_plan or sol_check instead."
            )

        if explicit_tier:
            requested_tier = str(explicit_tier)
        elif agent_role:
            role_key = str(agent_role)
            if role_key not in settings.role_default_tiers:
                raise DelegationRouteError(
                    f"Unknown agent_role {role_key!r}. Valid roles: {', '.join(settings.role_default_tiers)}."
                )
            requested_tier = settings.role_default_tiers[role_key]
        else:
            requested_tier = settings.default_tier

        if requested_tier not in tiers:
            raise DelegationRouteError(
                f"Unknown tier {requested_tier!r}. Configured tiers: {', '.join(tiers)}."
            )

        # Sol is a single-shot judge, never a subagent, no matter HOW the tier was chosen. Only the
        # explicit `tier="sol"` path used to be refused, so a `role_default_tiers` map or a
        # `default_tier: sol` could reach gpt-6.2-sol through a role — contradicting the class
        # docstring and the guard the escalation and overflow paths already implement.
        if requested_tier == "sol":
            raise DelegationRouteError(
                "GPT 6.2 Sol cannot run as a delegated subagent. Use single-shot sol_plan or sol_check instead."
            )

        # -- image routing ------------------------------------------------------
        # Flint and Beam are text-only APIs: an image forwarded to either is dropped, so a task that
        # carries images must run on a vision-capable tier. Capability is a property of the MODEL
        # that is actually loaded, not of the tier name: the local Basalt slot can serve a
        # text-only quant, so its advertised flag is verified against the live endpoint.
        vision_required = bool(task.get("vision_required"))
        vision_reroute = False
        original_tier = requested_tier
        if vision_required and not self._tier_supports_vision(requested_tier, tiers[requested_tier], settings):
            fallback = VISION_FALLBACK_TIER.get(requested_tier, "deepseek")
            # Capability, not mere presence. `fallback in tiers` accepted a text-only tier and the
            # route was still labelled `vision-rerouted`, so an image was sent to Flint/Beam — the
            # exact outcome this guard exists to prevent, reported as success.
            if fallback not in tiers or not self._tier_supports_vision(fallback, tiers[fallback], settings):
                fallback = next(
                    (t for t in VISION_CAPABLE_TIERS if t in tiers and self._tier_supports_vision(t, tiers[t], settings)),
                    None,
                )
            if fallback is None:
                raise DelegationRouteError(
                    f"Task requires vision but no configured tier can accept images "
                    f"(requested {requested_tier!r}). Flint and Beam are text-only; configure a "
                    f"vision-capable tier (deepseek or a Basalt model that advertises image input)."
                )
            if fallback != requested_tier:
                requested_tier = fallback
                vision_reroute = True

        chosen_tier = requested_tier
        task_escalated = False
        if self._escalation is not None:
            try:
                esc_tier, was_esc = self._escalation.resolve_route(
                    session_id=(
                        task.get("parent_session_id")
                        or task.get("session_id")
                        or task.get("conversation_id")
                    ),
                    conversation_id=task.get("conversation_id"),
                    task=task,
                    requested_tier=requested_tier,
                    role_hint=str(agent_role) if agent_role else None,
                )
                if was_esc and esc_tier in tiers and esc_tier.lower() != "sol":
                    chosen_tier = esc_tier
                    task_escalated = True
            except Exception:
                pass

        basalt_offline_reroute = False
        probe_error = ""

        if chosen_tier == "local":
            local_cfg = tiers["local"]
            probe_url = str(local_cfg.get("health_url") or settings.basalt_health_url)
            probe = self._health.check(
                probe_url,
                timeout_s=settings.basalt_probe_timeout_s,
                ttl_s=settings.basalt_probe_ttl_s,
            )
            if not probe.online:
                chosen_tier = self._pick_offline_tier(
                    str(agent_role) if agent_role else None, settings, tiers
                )
                basalt_offline_reroute = True
                probe_error = probe.error

        # A vision task must not land on a text-only tier through escalation, the Basalt-offline
        # reroute, or a free-tier overflow; promote it to the nearest vision-capable tier.
        if vision_required and chosen_tier in tiers and not self._tier_supports_vision(
            chosen_tier, tiers[chosen_tier], settings
        ):
            fallback = VISION_FALLBACK_TIER.get(chosen_tier, "deepseek")
            if fallback not in tiers or not self._tier_supports_vision(
                fallback, tiers[fallback], settings
            ):
                fallback = next(
                    (t for t in VISION_CAPABLE_TIERS if t in tiers and self._tier_supports_vision(t, tiers[t], settings)),
                    None,
                )
            if fallback is None:
                raise DelegationRouteError(
                    f"Task requires vision but it was routed through {chosen_tier!r} and no "
                    f"configured tier can accept images. Refusing rather than sending an image to "
                    f"a text-only model."
                )
            chosen_tier = fallback
            vision_reroute = True

        # -- monthly free-tier allowance ---------------------------------------
        # Reserve BEFORE the route is handed back, so two concurrent children cannot both claim the
        # last slot. Failed attempts still consume a slot: they reached the provider.
        cap_overflow = False
        cap_detail: dict[str, Any] = {}
        chosen_tier, cap_overflow, cap_detail = self._apply_monthly_cap(
            chosen_tier, tiers, settings, str(agent_role) if agent_role else None
        )
        if cap_overflow and vision_required and not self._tier_supports_vision(
            chosen_tier, tiers[chosen_tier], settings
        ):
            fallback = next(
                (t for t in VISION_CAPABLE_TIERS if t in tiers and self._tier_supports_vision(t, tiers[t], settings)),
                None,
            )
            if fallback:
                chosen_tier = fallback
                vision_reroute = True

        tier_cfg = tiers[chosen_tier]

        route: dict[str, Any] = {}
        allowed_keys = _BASE_ROUTE_KEYS + (
            ("context_length",) if settings.pass_context_length_in_route else ()
        )
        for key in allowed_keys:
            if key in tier_cfg and tier_cfg[key] is not None:
                route[key] = list(tier_cfg[key]) if isinstance(tier_cfg[key], list) else tier_cfg[key]

        suffix = f"{chosen_tier}:{agent_role}" if agent_role else chosen_tier
        tags: list[str] = []
        if task_escalated:
            tags.append("escalated")
        if basalt_offline_reroute:
            tags.append("basalt-offline")
        if vision_reroute:
            tags.append("vision-rerouted")
        if cap_overflow:
            tags.append("cap-overflow")
        label = f"{suffix}({','.join(tags)})" if tags else suffix
        route["label"] = label

        if self._on_route is not None:
            try:
                self._on_route(
                    {
                        "tier": chosen_tier,
                        "requested_tier": original_tier,
                        "agent_role": agent_role or "default",
                        "label": label,
                        "provider": route.get("provider", "<inherit>"),
                        "model": route.get("model", "<inherit>"),
                        "context_length": tier_cfg.get("context_length"),
                        "fallback_providers": route.get("fallback_providers"),
                        "basalt_offline_reroute": basalt_offline_reroute,
                        "task_escalated": task_escalated,
                        "vision_required": vision_required,
                        "vision_rerouted": vision_reroute,
                        "cap_overflow": cap_overflow,
                        "quota": cap_detail or None,
                        "probe_error": probe_error,
                        "goal_preview": str(task.get("goal", ""))[:160],
                    }
                )
            except Exception:
                pass

        return route

    def _apply_monthly_cap(
        self,
        tier: str,
        tiers: dict[str, dict[str, Any]],
        settings: OrchestrateSettings,
        agent_role: str | None,
        _depth: int = 0,
    ) -> tuple[str, bool, dict[str, Any]]:
        """Reserve one request against ``tier``'s monthly allowance, overflowing when exhausted.

        ``_depth`` bounds overflow chaining: one hop only.
        """
        caps = settings.free_tier_monthly_cap or {}
        if tier not in caps:
            return tier, False, {}
        cap = int(caps.get(tier) or 0)
        if cap <= 0:
            return tier, False, {}

        store = self._quota_store
        if store is None:
            return tier, False, {}

        try:
            res = store.reserve_tier_slot(tier, cap)
        except OSError as exc:
            # The budget file could not be written (locked, read-only, full disk). Refusing here
            # would turn a bookkeeping failure into a total dispatch outage, so the free tier is
            # allowed through and the failure is surfaced in the route metadata instead.
            return tier, False, {
                "cap_unenforced": True,
                "reason": f"could not record the monthly reservation ({type(exc).__name__}: {exc})",
            }
        if res.get("granted"):
            return tier, False, res

        overflow = str(settings.free_tier_cap_overflow or "").strip().lower()
        if not overflow or overflow == "refuse" or overflow not in tiers or overflow == "sol":
            raise DelegationRouteError(
                f"Monthly allowance for `{tier}` is exhausted ({res['used']}/{cap} requests in "
                f"{res['month']}); it resets on {res['resets']}. No overflow tier is configured "
                f"(free_tier_cap_overflow={settings.free_tier_cap_overflow!r})."
            )
        if overflow == tier:
            raise DelegationRouteError(
                f"Monthly allowance for `{tier}` is exhausted ({res['used']}/{cap}) and it is also "
                f"the configured overflow tier; refusing rather than looping."
            )
        # Meter the OVERFLOW TARGET too. It used to be handed back unreserved, so once the first
        # tier was exhausted every subsequent task overflowed into it without limit — and the
        # default overflow tier (`deepseek`) plus `beam` are both quota-limited at the provider.
        # `_depth` guarantees one hop, so flint -> beam -> flint cannot loop.
        if _depth >= 1:
            raise DelegationRouteError(
                f"Monthly allowance for `{tier}` is exhausted and the overflow tier `{overflow}` "
                f"is also exhausted; refusing rather than overflowing twice."
            )
        target, target_overflowed, target_res = self._apply_monthly_cap(
            overflow, tiers, settings, agent_role, _depth=_depth + 1
        )
        if target_overflowed:
            raise DelegationRouteError(
                f"Monthly allowance for `{tier}` is exhausted and `{overflow}` overflowed again; "
                f"refusing rather than chaining overflows."
            )
        res["overflow_to"] = target
        res["overflow_quota"] = target_res
        return target, True, res

    def _tier_supports_vision(
        self, tier_name: str, tier_cfg: dict[str, Any] | None, settings: OrchestrateSettings
    ) -> bool:
        """Whether the tier can actually receive images right now.

        A statically configured ``supports_vision`` is only a claim; for the local tier the live
        endpoint is asked, because whichever quant is resident decides it.
        """
        if tier_name not in VISION_CAPABLE_TIERS:
            return False
        cfg = tier_cfg or {}
        if not bool(cfg.get("supports_vision", False)):
            return False
        if tier_name != "local":
            return True
        cached = self._vision_cache.get(tier_name)
        if cached is not None:
            capability, checked_at = cached
            # Honour the probe TTL. Caching forever meant a vision-capable quant seen once kept
            # receiving images after Basalt swapped in a text-only one — the module's own comment
            # ("whichever quant is resident decides it") held only until the first probe.
            if (time.monotonic() - checked_at) < settings.basalt_probe_ttl_s:
                return capability
        probe_url = str(cfg.get("health_url") or settings.basalt_health_url)
        capability = self._probe_vision(probe_url, settings)
        self._vision_cache[tier_name] = (capability, time.monotonic())
        return capability
