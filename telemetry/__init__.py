"""Integrated orchestration telemetry, cache-aware compaction, loop guard, and task escalation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from .bridge import DesktopTelemetryBridge
from .commands import format_tokens_markdown, handle_tokens_command, register_token_command
from .compaction import CacheAwareContextEngine
from .config import TelemetryConfig
from .escalation import TaskEscalationTracker
from .ledger import TelemetryLedger, TokenUsage, normalize_usage
from .loop_guard import ToolLoopGuard


@dataclass
class OrchestrationTelemetryHandle:
    config: TelemetryConfig
    ledger: TelemetryLedger
    loop_guard: ToolLoopGuard
    escalation: TaskEscalationTracker
    context_engine: CacheAwareContextEngine
    bridge: DesktopTelemetryBridge


def _fail_open(fn: Callable[..., Any]) -> Callable[..., Any]:
    def _wrapped(**kwargs: Any) -> Any:
        try:
            return fn(**kwargs)
        except Exception:
            return None

    return _wrapped


def attach_orchestration_telemetry(
    ctx: Any,
    *,
    plugin_id: str = "orchestrate",
    raw_config: dict[str, Any] | None = None,
    config_overrides: dict[str, Any] | None = None,
    register_context_engine: bool = True,
    active_check: Any | None = None,
) -> OrchestrationTelemetryHandle:
    """Attach token telemetry, loop guard, cache-aware compaction, escalation, and desktop bridge.

    ``active_check`` answers "is orchestrate mode on?" for the context engine; with a false answer
    the engine passes compaction straight through to Hermes's own policy, so single-model work
    compacts exactly as it would without the plugin.
    """
    merged_cfg: dict[str, Any] = {}
    if isinstance(raw_config, dict):
        merged_cfg.update(raw_config)
    elif isinstance(getattr(ctx, "config", None), dict):
        merged_cfg.update(ctx.config)
    if config_overrides:
        merged_cfg.update(config_overrides)

    config = TelemetryConfig.from_mapping(merged_cfg, plugin_id=plugin_id)
    ledger = TelemetryLedger(config)
    bridge = DesktopTelemetryBridge(config, ledger)
    ledger.set_change_callback(bridge.schedule_push)

    loop_guard = ToolLoopGuard(config, ledger)
    escalation = TaskEscalationTracker(config, ledger)
    context_engine = CacheAwareContextEngine(config, ledger, active_check=active_check)

    @_fail_open
    def on_post_api_request(**kwargs: Any) -> None:
        ledger.record_api_call(
            session_id=kwargs.get("session_id"),
            conversation_id=kwargs.get("conversation_id"),
            parent_session_id=kwargs.get("parent_session_id"),
            subagent_id=kwargs.get("subagent_id") or kwargs.get("child_subagent_id"),
            model=kwargs.get("response_model") or kwargs.get("model"),
            usage_raw=kwargs.get("usage"),
            route_label=kwargs.get("label") or kwargs.get("route_label") or kwargs.get("child_role"),
        )

    @_fail_open
    def on_api_request_error(**kwargs: Any) -> None:
        ledger.record_api_call(
            session_id=kwargs.get("session_id"),
            conversation_id=kwargs.get("conversation_id"),
            parent_session_id=kwargs.get("parent_session_id"),
            subagent_id=kwargs.get("subagent_id") or kwargs.get("child_subagent_id"),
            model=kwargs.get("model") or kwargs.get("response_model"),
            usage_raw=None,
            is_error=True,
        )

    @_fail_open
    def on_post_auxiliary_call(**kwargs: Any) -> None:
        ledger.record_api_call(
            session_id=kwargs.get("session_id"),
            conversation_id=kwargs.get("conversation_id"),
            model=kwargs.get("response_model") or kwargs.get("model"),
            usage_raw=kwargs.get("usage"),
            kind="auxiliary",
            aux_task=str(kwargs.get("aux_task") or kwargs.get("task") or "aux"),
            is_error=bool(kwargs.get("error")),
        )

    @_fail_open
    def on_subagent_start(**kwargs: Any) -> None:
        ledger.register_subagent_start(
            parent_session_id=kwargs.get("parent_session_id"),
            conversation_id=kwargs.get("conversation_id"),
            child_session_id=kwargs.get("child_session_id"),
            child_subagent_id=kwargs.get("child_subagent_id") or kwargs.get("task_id"),
            route_label=kwargs.get("label") or kwargs.get("child_role") or kwargs.get("route_label"),
        )
        escalation.on_subagent_start(**kwargs)

    @_fail_open
    def on_subagent_stop(**kwargs: Any) -> None:
        escalation.on_subagent_stop(**kwargs)

    @_fail_open
    def on_session_start(**kwargs: Any) -> None:
        ledger.on_session_start(
            kwargs.get("session_id"), conversation_id=kwargs.get("conversation_id")
        )

    @_fail_open
    def on_session_reset(**kwargs: Any) -> None:
        sid = kwargs.get("session_id") or kwargs.get("old_session_id")
        cid = kwargs.get("conversation_id")
        ledger.on_session_reset(sid, conversation_id=cid)
        loop_guard.clear_session(cid or sid)

    @_fail_open
    def on_session_finalize(**kwargs: Any) -> None:
        sid = kwargs.get("conversation_id") or kwargs.get("session_id")
        loop_guard.clear_session(sid)

    ctx.register_hook("post_api_request", on_post_api_request)
    ctx.register_hook("api_request_error", on_api_request_error)
    ctx.register_hook("post_auxiliary_call", on_post_auxiliary_call)
    ctx.register_hook("pre_tool_call", _fail_open(loop_guard.on_pre_tool_call))
    ctx.register_hook("post_tool_call", _fail_open(loop_guard.on_post_tool_call))
    ctx.register_hook("subagent_start", on_subagent_start)
    ctx.register_hook("subagent_stop", on_subagent_stop)
    ctx.register_hook("on_session_start", on_session_start)
    ctx.register_hook("on_session_reset", on_session_reset)
    ctx.register_hook("on_session_finalize", on_session_finalize)

    if register_context_engine and hasattr(ctx, "register_context_engine"):
        ctx.register_context_engine(context_engine)

    bridge.register_routes(ctx)
    register_token_command(ctx, ledger)

    return OrchestrationTelemetryHandle(
        config=config,
        ledger=ledger,
        loop_guard=loop_guard,
        escalation=escalation,
        context_engine=context_engine,
        bridge=bridge,
    )


__all__ = [
    "CacheAwareContextEngine",
    "DesktopTelemetryBridge",
    "OrchestrationTelemetryHandle",
    "TaskEscalationTracker",
    "TelemetryConfig",
    "TelemetryLedger",
    "TokenUsage",
    "ToolLoopGuard",
    "attach_orchestration_telemetry",
    "format_tokens_markdown",
    "handle_tokens_command",
    "normalize_usage",
    "register_token_command",
]
