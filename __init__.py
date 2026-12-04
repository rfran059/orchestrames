"""Hermes Agent entry point for the v3 5-tier orchestrate routing, gating & telemetry plugin."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .commands import OrchestrateCommand
from .delegation import OrchestrateDelegationProvider
from .gates import GateHandlers
from .health import BasaltHealthMonitor
from .runtime import OrchestrateRuntime
from .schemas import (
    ORCHESTRATE_LANE_TOOL_SCHEMA,
    ORCHESTRATE_STATUS_TOOL_SCHEMA,
    SOL_CHECK_TOOL_SCHEMA,
    SOL_PLAN_TOOL_SCHEMA,
)
from .settings import OrchestrateSettings, load_settings
from .store import OrchestrateStore
from .telemetry import attach_orchestration_telemetry

_PLUGIN_DIR = Path(__file__).resolve().parent

#: The live telemetry handle for this process, read by ``dashboard/plugin_api.py`` (which the host
#: imports as its own module and so cannot import this one's globals).
_TELEMETRY: Any = None


def get_telemetry_handle() -> Any:
    """The OrchestrationTelemetryHandle attached at register() time, or None before load."""
    return _TELEMETRY


def _read_ctx_config(ctx: Any) -> dict[str, Any]:
    """The active profile's config.yaml (read-only).

    ``PluginContext`` exposes no ``config`` attribute and its ``get_config(key, default)`` reads
    plugin-relative settings, not the whole config — so the delegation block this plugin routes
    from must come from ``load_config_readonly()``, exactly as ``agent/subagents/config.py`` and
    the built-in auxiliary-task reader do.
    """
    for attr in ("config", "profile_config"):
        val = getattr(ctx, attr, None)
        if isinstance(val, dict) and val:
            return val
    try:
        from hermes_cli.config import load_config_readonly

        cfg = load_config_readonly()
        if isinstance(cfg, dict):
            return cfg
    except Exception:
        pass
    getter = getattr(ctx, "get_config", None)
    if callable(getter):
        try:
            cfg = getter()
            if isinstance(cfg, dict):
                return cfg
        except Exception:
            pass
    return {}


def register(ctx: Any) -> None:
    """Wire delegation provider, health monitor, telemetry, compaction, gates, tools, hooks, commands, and skill."""
    raw_cfg = _read_ctx_config(ctx)
    initial_settings = load_settings(raw_cfg)
    store = OrchestrateStore(
        ctx_state=getattr(ctx, "state", None),
        enabled_by_default=initial_settings.enabled_by_default,
    )
    health = BasaltHealthMonitor()

    def get_settings() -> OrchestrateSettings:
        return load_settings(_read_ctx_config(ctx))

    # Attach v3 telemetry, loop guard, cache-aware compaction, task escalation, REST bridge & /tokens.
    # The engine only alters compaction timing while orchestrate mode is ON; with it OFF it passes
    # through to Hermes's built-in policy, so a plain single-model session compacts normally.
    telemetry = attach_orchestration_telemetry(
        ctx,
        plugin_id="orchestrate",
        raw_config=raw_cfg,
        active_check=store.is_enabled,
    )
    try:
        setattr(ctx, "_orchestrate_telemetry", telemetry)
    except Exception:
        pass
    # The dashboard router (dashboard/plugin_api.py) runs in this same gateway process and needs the
    # live ledger; expose it at module scope so both halves share one object.
    global _TELEMETRY
    _TELEMETRY = telemetry

    def on_route(info: dict[str, Any]) -> None:
        tier = str(info.get("tier") or "")
        if tier:
            store.record_tier_dispatch(tier, 1)
        store.append_ledger("route", **info)

    provider = OrchestrateDelegationProvider(
        health=health,
        on_route=on_route,
        escalation=telemetry.escalation,
        quota=store,
    )
    ctx.register_delegation_provider(provider)

    if hasattr(ctx, "register_auxiliary_task"):
        ctx.register_auxiliary_task(
            initial_settings.sol_task,
            display_name="Orchestrate Sol Judge",
            description="Single-shot plan, deadlock, and release gate calls to OpenAI/gpt-6.2-sol.",
            defaults={},
        )
        ctx.register_auxiliary_task(
            initial_settings.fallback_task,
            display_name="Orchestrate Fallback Judge",
            description="Fallback single-shot judge (DeepSeek V4.1 Flash) when Sol budget is spent or unavailable.",
            defaults={},
        )

    runtime = OrchestrateRuntime(
        store=store,
        get_settings=get_settings,
        health=health,
        telemetry=telemetry,
    )
    gates = GateHandlers(ctx=ctx, store=store, get_settings=get_settings)

    ctx.register_tool(
        name="sol_plan",
        toolset="orchestrate",
        schema=SOL_PLAN_TOOL_SCHEMA,
        handler=gates.sol_plan,
    )
    ctx.register_tool(
        name="sol_check",
        toolset="orchestrate",
        schema=SOL_CHECK_TOOL_SCHEMA,
        handler=gates.sol_check,
    )
    ctx.register_tool(
        name="orchestrate_lane",
        toolset="orchestrate",
        schema=ORCHESTRATE_LANE_TOOL_SCHEMA,
        handler=runtime.tool_orchestrate_lane,
    )
    ctx.register_tool(
        name="orchestrate_status",
        toolset="orchestrate",
        schema=ORCHESTRATE_STATUS_TOOL_SCHEMA,
        handler=runtime.tool_orchestrate_status,
    )

    ctx.register_hook("pre_llm_call", runtime.on_pre_llm_call)
    ctx.register_hook("pre_tool_call", runtime.on_pre_tool_call)
    ctx.register_hook("post_tool_call", runtime.on_post_tool_call)
    ctx.register_hook("subagent_stop", runtime.on_subagent_stop)

    cmd = OrchestrateCommand(
        store=store,
        get_settings=get_settings,
        health=health,
        telemetry=telemetry,
    )
    if hasattr(ctx, "register_command"):
        try:
            ctx.register_command(
                "orchestrate",
                cmd.handle,
                description="Control 5-tier orchestration mode, Basalt probe, lanes, gates, budget, telemetry, and ledger.",
                args_hint="[status|tokens|probe|on|off|lane|unlock|lock|budget|ledger|reset|help]",
            )
        except TypeError:
            ctx.register_command(
                "orchestrate",
                cmd.handle,
                description="Control 5-tier orchestration mode, Basalt probe, lanes, gates, budget, telemetry, and ledger.",
            )

    skill_path = _PLUGIN_DIR / "skills" / "orchestrate" / "SKILL.md"
    if hasattr(ctx, "register_skill") and skill_path.exists():
        ctx.register_skill("orchestrate", str(skill_path))
