"""Slash command handler for /orchestrate (CLI and gateway safe: returns strings, never prints)."""

from __future__ import annotations

import json
from typing import Any, Callable

from .health import BasaltHealthMonitor
from .settings import OrchestrateSettings
from .store import OrchestrateStore
from .telemetry.commands import handle_tokens_command

_HELP = """/orchestrate commands:
  /orchestrate status                      Show mode, lane, Basalt status, gates, Sol budget, tier counts, and telemetry
  /orchestrate tokens [session|24h|reset]  Show token spread, cache hit rate, compactions, loop blocks, and escalations
  /orchestrate probe                       Force an immediate live health check against local Basalt
  /orchestrate on | off                    Enable or disable orchestration mode
  /orchestrate lane <quick|standard|high>  Manually set the active lane
  /orchestrate unlock | lock               Temporarily bypass or re-enforce high-lane edit/commit gates
  /orchestrate budget [reset|reset-all]    Inspect or reset Sol budget (reset-all also clears tier counts)
  /orchestrate ledger [N]                  Show the last N route/gate/block events (default 15)
  /orchestrate reset                       Reset lane, gates, failure counter, and session token counters
  /orchestrate help                        Show this message"""


class OrchestrateCommand:
    def __init__(
        self,
        store: OrchestrateStore,
        get_settings: Callable[[], OrchestrateSettings],
        health: BasaltHealthMonitor | None = None,
        telemetry: Any | None = None,
    ) -> None:
        self.store = store
        self.get_settings = get_settings
        self.health = health or BasaltHealthMonitor()
        self.telemetry = telemetry

    def handle(self, raw_args: str = "", **kwargs: Any) -> str:
        parts = (raw_args or "").strip().split()
        sub = parts[0].lower() if parts else "status"
        rest = parts[1:]
        settings = self.get_settings()
        session_id = kwargs.get("session_id") or kwargs.get("session_key")
        conv_id = self.store.resolve_conv_id(
            conversation_id=kwargs.get("conversation_id"),
            session_id=session_id,
        )

        if sub in ("help", "-h", "--help"):
            return _HELP

        if sub == "tokens":
            if self.telemetry is None:
                return "Token telemetry is not attached."
            return handle_tokens_command(
                self.telemetry.ledger,
                " ".join(rest),
                session_id=session_id,
                conversation_id=conv_id,
            )

        if sub == "probe":
            p = self.health.check(
                settings.basalt_health_url,
                timeout_s=settings.basalt_probe_timeout_s,
                ttl_s=settings.basalt_probe_ttl_s,
                force=True,
            )
            if p.online:
                return (
                    f"Basalt ONLINE at {p.url} (HTTP {p.status_code}, {p.latency_ms}ms). "
                    f"Scouts & mapped workers will use local ({settings.max_parallel_subagents} x {settings.local_context_window} ctx)."
                )
            return (
                f"Basalt OFFLINE at {p.url} ({p.error}, {p.latency_ms}ms). "
                "Scouts will auto-reroute to Beam (1M) and mapped workers to Flint (262k)."
            )

        if sub == "on":
            self.store.set_enabled(True)
            return "Orchestrate mode is now ON. Active lanes, Basalt probing, and gates apply on the next turn."

        if sub == "off":
            self.store.set_enabled(False)
            return "Orchestrate mode is now OFF. Turn context injection and high-lane blocks are paused."

        if sub == "unlock":
            self.store.set_unlocked(True)
            self.store.append_ledger("gates_unlocked", conv_id=conv_id)
            return "High-lane edit and commit gates are UNLOCKED. Run /orchestrate lock to re-enable."

        if sub == "lock":
            self.store.set_unlocked(False)
            self.store.append_ledger("gates_locked", conv_id=conv_id)
            return "High-lane edit and commit gates are ENFORCED."

        if sub == "lane":
            if not rest or rest[0].lower() not in ("quick", "standard", "high"):
                return "Usage: /orchestrate lane <quick|standard|high>"
            target = rest[0].lower()
            updates: dict[str, Any] = {"lane": target, "lane_reason": "user_command"}
            if target == "high":
                updates.update({"plan_approved": False, "release_verdict": None, "release_fingerprint": None})
            self.store.update_conv(conv_id, **updates)
            self.store.append_ledger("lane_change", conv_id=conv_id, to_lane=target, reason="user_command")
            return f"Lane set to '{target}' for session {conv_id}."

        if sub == "reset":
            self.store.reset_conv(conv_id)
            if self.telemetry is not None:
                self.telemetry.ledger.reset_session(session_id=session_id, conversation_id=conv_id)
                self.telemetry.loop_guard.clear_session(conv_id)
            return f"Reset lane, gates, failure counter, and token telemetry for session {conv_id}."

        if sub == "budget":
            if rest and rest[0].lower() in ("reset", "reset-all"):
                include_tiers = rest[0].lower() == "reset-all"
                self.store.reset_budget(include_tiers=include_tiers)
                return (
                    "Sol budget and tier dispatch counters reset to 0."
                    if include_tiers
                    else "Sol budget counters reset to 0."
                )
            b = self.store.budget_status(settings.sol_budget_per_day, settings.sol_budget_per_week)
            tc = self.store.tier_request_counts()
            cap = settings.free_tier_request_cap
            cap_str = f"/{cap}" if cap > 0 else ""
            if b.get("unlimited"):
                budget_block = (
                    f"GPT 6.2 Sol spend (no plugin cap — the provider quota is the only limit):\n"
                    f"  Today ({b['day']}): {b['used_today']} calls\n"
                    f"  Week  ({b['week']}): {b['used_week']} calls\n"
                    f"  All-time Sol calls: {b['total_all_time']}\n"
                    f"  Every sol_plan/sol_check call tries Sol directly. If the plan is rate\n"
                    f"  limited, the result is marked fallback_quota / sol_unavailable."
                )
            else:
                budget_block = (
                    f"GPT 6.2 Sol budget (plugin cap active):\n"
                    f"  Today ({b['day']}): {b['used_today']}/{b['limit_day']} used "
                    f"({b['remaining_today']} remaining)\n"
                    f"  Week  ({b['week']}): {b['used_week']}/{b['limit_week']} used "
                    f"({b['remaining_week']} remaining)\n"
                    f"  All-time Sol calls: {b['total_all_time']} | "
                    f"{'AVAILABLE' if b['allowed'] else 'EXHAUSTED (DeepSeek fallback)'}\n"
                    f"  Set sol_budget.per_day / .per_week to 0 to remove the cap."
                )
            return (
                f"{budget_block}\n"
                f"Subagent dispatches (cumulative):\n"
                f"  local: {tc.get('local', 0)} | flint: {tc.get('flint', 0)}{cap_str} | "
                f"beam: {tc.get('beam', 0)}{cap_str} | deepseek: {tc.get('deepseek', 0)}"
            )

        if sub == "ledger":
            limit = 15
            if rest:
                try:
                    limit = max(1, min(100, int(rest[0])))
                except ValueError:
                    return "Usage: /orchestrate ledger [N]"
            entries = self.store.read_ledger(limit=limit)
            if not entries:
                return "Ledger is empty."
            return "\n".join(json.dumps(e, ensure_ascii=False) for e in entries)

        if sub == "status":
            conv = self.store.get_conv(conv_id)
            b = self.store.budget_status(settings.sol_budget_per_day, settings.sol_budget_per_week)
            p = self.health.check(
                settings.basalt_health_url,
                timeout_s=settings.basalt_probe_timeout_s,
                ttl_s=settings.basalt_probe_ttl_s,
            )
            tc = self.store.tier_request_counts()
            fp = (conv.get("release_fingerprint") or "")[:12] or "none"
            basalt_str = (
                f"ONLINE ({p.latency_ms}ms)" if p.online else f"OFFLINE -> Beam/Flint ({p.error})"
            )
            lines = [
                f"Orchestrate: {'ON' if self.store.is_enabled() else 'OFF'} | "
                f"Gates: {'UNLOCKED' if self.store.is_unlocked() else 'ENFORCED'}",
                f"Basalt ({p.url}): {basalt_str} | Max parallel subagents: {settings.max_parallel_subagents}",
                f"Session ({conv_id}): lane={conv['lane']} ({conv['lane_reason']})",
                f"  plan_approved={conv['plan_approved']} | release_verdict={conv['release_verdict']} (fp={fp})",
                f"  consecutive_failures={conv['consecutive_failures']} | stop_count={conv['stop_count']}",
                f"Sol: {b.get('summary') or 'uncapped'} | "
                f"Dispatches: local={tc.get('local', 0)}, flint={tc.get('flint', 0)}, beam={tc.get('beam', 0)}, deepseek={tc.get('deepseek', 0)}",
            ]
            if self.telemetry is not None:
                snap = self.telemetry.ledger.snapshot(
                    session_id=session_id, conversation_id=conv_id, window="session"
                )
                hit = snap["totals"]["cache_hit_rate"]
                hit_str = f"{round(hit * 100)}%" if hit is not None else "—"
                lines.append(
                    f"Telemetry: {snap['non_primary_pct_int']}% non-{snap['primary_label']} "
                    f"({snap['non_paid_pct_int']}% local/free) | Cache hit: {hit_str} | "
                    f"Compactions: {snap['compactions']} (deferred: {snap['compactions_deferred']}) | "
                    f"Loop blocks: {snap['loop_blocks']} | Escalations: {snap['escalations']}"
                )
            return "\n".join(lines)

        return f"Unknown subcommand {sub!r}.\n\n{_HELP}"
