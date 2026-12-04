"""5-tier Hermes DelegationProvider with live Basalt health check, offline rerouting, task-level escalation,
and image-aware routing (Flint/Beam are text-only)."""

from __future__ import annotations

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
    ) -> None:
        self._health = health or BasaltHealthMonitor()
        self._on_route = on_route
        self._escalation = escalation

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
                    "Sol is only callable via sol_plan/sol_check."
                ),
            },
            "vision_required": {
                "type": "boolean",
                "description": (
                    "Set true when this task forwards images (screenshots, diagrams, photos) in its "
                    f"`images` list. `flint` and `beam` are text-only and reject images, so the task is "
                    f"routed to a vision-capable tier instead ({vision_names})."
                ),
            },
        }

    def description(self, config: dict[str, Any]) -> str:
        settings = self._load(config)
        cap = settings.max_parallel_subagents
        vision_names = " or ".join(f"`{n}`" for n in VISION_CAPABLE_TIERS)
        return (
            f"5-tier orchestrate routing is active (max {cap} parallel subagents). Pick `agent_role` per task: "
            "`scout` (read-only research) and `worker` (explicitly mapped disjoint edits) run on local Basalt (65k) "
            "when running, or auto-skip to Beam (1M) / Flint (262k) when Basalt is offline; "
            "`coder` runs on free Flint 1.1 (262k) for multi-turn coding/tests/lint/simple bugs; "
            "`thinker` runs on free Beam 1.0 Contributor (1M) for moderate debugging/refactors/synthesis; "
            "`specialist` and `reviewer` run on DeepSeek V4.1 Flash (1M) for hard thinking, vision, and review. "
            f"IMPORTANT: Flint and Beam are text-only and cannot accept images; any task carrying images must set "
            f"`vision_required: true` so it runs on {vision_names}."
        )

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

        # -- image routing ------------------------------------------------------
        # Flint and Beam are text-only APIs: an image forwarded to either is dropped, so a task that
        # carries images must run on a vision-capable tier (local Basalt or DeepSeek).
        vision_required = bool(task.get("vision_required"))
        vision_reroute = False
        original_tier = requested_tier
        if vision_required and requested_tier not in VISION_CAPABLE_TIERS:
            fallback = VISION_FALLBACK_TIER.get(requested_tier, "deepseek")
            if fallback not in tiers:
                fallback = next((t for t in VISION_CAPABLE_TIERS if t in tiers), "deepseek")
            if fallback in tiers:
                requested_tier = fallback
                vision_reroute = True

        chosen_tier = requested_tier
        task_escalated = False
        if self._escalation is not None:
            try:
                esc_tier, was_esc = self._escalation.resolve_route(
                    session_id=task.get("parent_session_id") or task.get("session_id"),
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

        tier_cfg = tiers[chosen_tier]

        # A vision task must not land on a text-only tier through escalation or the Basalt-offline
        # reroute; promote it to the nearest vision-capable tier and say so in the label.
        if vision_required and chosen_tier not in VISION_CAPABLE_TIERS:
            fallback = VISION_FALLBACK_TIER.get(chosen_tier, "deepseek")
            if fallback not in tiers:
                fallback = next((t for t in VISION_CAPABLE_TIERS if t in tiers), chosen_tier)
            if fallback in tiers and fallback in VISION_CAPABLE_TIERS:
                chosen_tier = fallback
                tier_cfg = tiers[chosen_tier]
                vision_reroute = True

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
                        "probe_error": probe_error,
                        "goal_preview": str(task.get("goal", ""))[:160],
                    }
                )
            except Exception:
                pass

        return route
