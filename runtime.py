"""Lifecycle hooks (pre_llm_call, pre_tool_call, post_tool_call, subagent_stop) and lane tools."""

from __future__ import annotations

import json
from typing import Any, Callable

from . import gitstate, rules
from .health import BasaltHealthMonitor
from .settings import OrchestrateSettings
from .store import OrchestrateStore

_SUBAGENT_KEYS = (
    "parent_session_id",
    "is_subagent",
    "subagent",
    "delegate_depth",
    "delegation_depth",
    "parent_task_id",
    "child_session_id",
)

_LANE_ORDER = {"quick": 0, "standard": 1, "high": 2}


def _is_subagent(kwargs: dict[str, Any]) -> bool:
    for key in _SUBAGENT_KEYS:
        val = kwargs.get(key)
        if isinstance(val, bool) and val:
            return True
        if isinstance(val, int) and val > 0:
            return True
        if isinstance(val, str) and val.strip():
            return True
    return False


def _extract_user_message(kwargs: dict[str, Any]) -> str:
    for key in ("user_message", "message", "prompt", "text", "input"):
        val = kwargs.get(key)
        if isinstance(val, str) and val.strip():
            return val
    messages = kwargs.get("messages") or kwargs.get("history")
    if isinstance(messages, list):
        for msg in reversed(messages):
            if isinstance(msg, dict) and msg.get("role") == "user":
                content = msg.get("content")
                if isinstance(content, str):
                    return content
                if isinstance(content, list):
                    parts = [
                        str(p.get("text", ""))
                        for p in content
                        if isinstance(p, dict) and p.get("type") == "text"
                    ]
                    if parts:
                        return " ".join(parts)
                break
    return ""


class OrchestrateRuntime:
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

    def _conv_id(self, kwargs: dict[str, Any]) -> str:
        return self.store.resolve_conv_id(
            conversation_id=kwargs.get("conversation_id"),
            session_id=kwargs.get("session_id"),
            parent_session_id=kwargs.get("parent_session_id"),
        )

    def on_pre_llm_call(self, **kwargs: Any) -> dict[str, Any] | None:
        if self.telemetry is not None:
            try:
                self.telemetry.ledger.note_alias(
                    kwargs.get("session_id"), kwargs.get("conversation_id")
                )
            except Exception:
                pass

        if not self.store.is_enabled():
            return None
        if _is_subagent(kwargs):
            return None

        settings = self.get_settings()
        conv_id = self._conv_id(kwargs)
        conv = self.store.get_conv(conv_id)

        user_msg = _extract_user_message(kwargs)
        matched_risk = None
        if conv.get("lane") != "high":
            matched_risk = rules.detect_high_risk(user_msg, settings.high_risk_patterns)
            if matched_risk:
                conv = self.store.update_conv(
                    conv_id,
                    lane="high",
                    lane_reason=f"auto-raised on keyword '{matched_risk}'",
                    auto_raised=True,
                    auto_raise_announced=False,
                    plan_approved=False,
                    release_verdict=None,
                    release_fingerprint=None,
                )
                self.store.append_ledger(
                    "lane_auto_raise",
                    conv_id=conv_id,
                    lane="high",
                    matched=matched_risk,
                )

        basalt_probe = self.health.check(
            settings.basalt_health_url,
            timeout_s=settings.basalt_probe_timeout_s,
            ttl_s=settings.basalt_probe_ttl_s,
        )
        budget = self.store.budget_status(settings.sol_budget_per_day, settings.sol_budget_per_week)
        context = rules.build_turn_context(
            conv=conv,
            budget=budget,
            settings=settings,
            unlocked=self.store.is_unlocked(),
            basalt_probe=basalt_probe,
            auto_raised_match=matched_risk,
        )
        return {"context": context}

    def on_pre_tool_call(self, **kwargs: Any) -> dict[str, Any] | None:
        if not self.store.is_enabled() or self.store.is_unlocked():
            return None

        settings = self.get_settings()
        conv_id = self._conv_id(kwargs)
        conv = self.store.get_conv(conv_id)
        if conv.get("lane") != "high":
            return None

        tool_name = str(kwargs.get("tool_name") or kwargs.get("name") or "")
        tool_args = kwargs.get("tool_args")
        if tool_args is None:
            tool_args = kwargs.get("args") or kwargs.get("arguments") or {}

        if tool_name in settings.edit_tools and not conv.get("plan_approved"):
            msg = (
                "Blocked by orchestrate high-risk plan gate: call sol_plan(gate='plan', ...) "
                "and obtain verdict='run' before editing files in the high lane "
                "(or ask the user to run /orchestrate unlock if this is a false alarm)."
            )
            self.store.append_ledger("block", reason="plan_gate", tool=tool_name, conv_id=conv_id)
            return {"action": "block", "message": msg}

        if tool_name in settings.shell_tools:
            cmd = rules.extract_command(tool_args)
            if rules.is_commit_or_push(cmd, settings.commit_command_pattern):
                if conv.get("release_verdict") != "release" or not conv.get("release_fingerprint"):
                    msg = (
                        "Blocked by orchestrate high-risk release gate: call sol_check(...) "
                        "and obtain verdict='release' before running git commit or git push."
                    )
                    self.store.append_ledger(
                        "block", reason="release_gate_missing", tool=tool_name, command=cmd[:160], conv_id=conv_id
                    )
                    return {"action": "block", "message": msg}

                repo_hint = conv.get("release_repo_path")
                _, live_fp = gitstate.compute_diff_fingerprint(repo_hint)
                if not live_fp or live_fp != conv.get("release_fingerprint"):
                    self.store.update_conv(
                        conv_id,
                        release_verdict=None,
                        release_fingerprint=None,
                    )
                    msg = (
                        "Blocked by orchestrate release gate: repository contents changed after sol_check "
                        "issued its 'release' verdict (diff fingerprint mismatch). Re-run proof and sol_check."
                    )
                    self.store.append_ledger(
                        "block",
                        reason="release_fingerprint_voided",
                        tool=tool_name,
                        command=cmd[:160],
                        conv_id=conv_id,
                    )
                    return {"action": "block", "message": msg}

        return None

    def on_post_tool_call(self, **kwargs: Any) -> None:
        if not self.store.is_enabled():
            return

        settings = self.get_settings()
        conv_id = self._conv_id(kwargs)
        tool_name = str(kwargs.get("tool_name") or kwargs.get("name") or "")
        tool_args = kwargs.get("tool_args")
        if tool_args is None:
            tool_args = kwargs.get("args") or kwargs.get("arguments") or {}
        result = kwargs.get("result")

        if tool_name not in settings.shell_tools:
            return

        cmd = rules.extract_command(tool_args)
        exit_code = rules.extract_exit_code(result)

        if rules.is_git_commit(cmd) and exit_code == 0:
            conv = self.store.get_conv(conv_id)
            if conv.get("lane") == "high" and conv.get("release_verdict") == "release":
                self.store.update_conv(
                    conv_id,
                    committed_after_release=True,
                    release_verdict=None,
                    release_fingerprint=None,
                )
                self.store.append_ledger("release_committed", conv_id=conv_id, command=cmd[:160])

        if not rules.is_test_or_build_command(cmd, settings.test_command_pattern):
            return

        if exit_code is None:
            return

        conv = self.store.get_conv(conv_id)
        if exit_code == 0:
            if conv.get("consecutive_failures", 0) > 0:
                self.store.update_conv(
                    conv_id,
                    consecutive_failures=0,
                    last_failed_command="",
                    escalated_to_deepseek=False,
                    escalated_to_sol=False,
                )
        else:
            new_fails = int(conv.get("consecutive_failures", 0)) + 1
            esc_ds = new_fails >= settings.local_fail_threshold
            esc_sol = new_fails >= (settings.local_fail_threshold + settings.deepseek_fail_threshold)
            self.store.update_conv(
                conv_id,
                consecutive_failures=new_fails,
                last_failed_command=cmd[:200],
                escalated_to_deepseek=esc_ds,
                escalated_to_sol=esc_sol,
            )
            if new_fails in (
                settings.local_fail_threshold,
                settings.local_fail_threshold + settings.deepseek_fail_threshold,
            ):
                target = "sol_deadlock" if esc_sol else "deepseek_specialist"
                self.store.append_ledger(
                    "escalation",
                    conv_id=conv_id,
                    failures=new_fails,
                    target=target,
                    command=cmd[:160],
                )

    def on_subagent_stop(self, **kwargs: Any) -> None:
        if not self.store.is_enabled():
            return
        record: dict[str, Any] = {}
        for key in (
            "conversation_id",
            "session_id",
            "parent_session_id",
            "task_id",
            "label",
            "route",
            "tier",
            "agent_role",
            "model",
            "provider",
            "fallback_activated",
            "status",
            "duration_ms",
        ):
            if key in kwargs and kwargs[key] is not None:
                record[key] = kwargs[key]
        self.store.append_ledger("subagent_stop", **record)

    def tool_orchestrate_lane(self, params: dict[str, Any], **kwargs: Any) -> str:
        conv_id = self._conv_id(kwargs)
        target = str(params.get("lane") or "").strip().lower()
        reason = str(params.get("reason") or "").strip()

        if target not in _LANE_ORDER:
            return json.dumps({"ok": False, "error": f"Invalid lane {target!r}. Use quick, standard, or high."})

        conv = self.store.get_conv(conv_id)
        current = conv.get("lane", "standard")

        if current == "high" and target != "high":
            if not self.store.is_unlocked() and not conv.get("committed_after_release"):
                return json.dumps(
                    {
                        "ok": False,
                        "error": (
                            "Cannot lower lane from 'high' until the change is released and committed, "
                            "or the user runs /orchestrate unlock."
                        ),
                        "lane": current,
                    }
                )

        updates: dict[str, Any] = {"lane": target, "lane_reason": reason or "model_selected"}
        if target == "high" and current != "high":
            updates.update(
                {
                    "plan_approved": False,
                    "plan_verdict": None,
                    "release_verdict": None,
                    "release_fingerprint": None,
                    "committed_after_release": False,
                    "stop_count": 0,
                }
            )
        elif target != "high":
            updates["committed_after_release"] = False

        updated = self.store.update_conv(conv_id, **updates)
        self.store.append_ledger("lane_change", conv_id=conv_id, from_lane=current, to_lane=target, reason=reason)
        return json.dumps({"ok": True, "lane": updated["lane"], "reason": updated["lane_reason"]})

    def tool_orchestrate_status(self, params: dict[str, Any], **kwargs: Any) -> str:
        settings = self.get_settings()
        conv_id = self._conv_id(kwargs)
        conv = self.store.get_conv(conv_id)
        budget = self.store.budget_status(settings.sol_budget_per_day, settings.sol_budget_per_week)
        probe = self.health.check(
            settings.basalt_health_url,
            timeout_s=settings.basalt_probe_timeout_s,
            ttl_s=settings.basalt_probe_ttl_s,
        )
        payload: dict[str, Any] = {
            "ok": True,
            "enabled": self.store.is_enabled(),
            "unlocked": self.store.is_unlocked(),
            "conversation_id": conv_id,
            "lane": conv["lane"],
            "lane_reason": conv["lane_reason"],
            "plan_approved": conv["plan_approved"],
            "plan_verdict": conv["plan_verdict"],
            "plan_questions": list(conv.get("plan_questions") or []),
            "release_verdict": conv["release_verdict"],
            "release_fingerprint": (conv["release_fingerprint"] or "")[:16] or None,
            "consecutive_failures": conv["consecutive_failures"],
            "stop_count": conv["stop_count"],
            "max_parallel_subagents": settings.max_parallel_subagents,
            "basalt": {
                "url": probe.url,
                "online": probe.online,
                "status_code": probe.status_code,
                "latency_ms": probe.latency_ms,
                "error": probe.error,
                "context_per_lane": settings.local_context_window,
            },
            "sol_budget": budget,
            "tier_dispatches": self.store.tier_request_counts(),
            "free_tier_request_cap": settings.free_tier_request_cap,
        }
        if self.telemetry is not None:
            try:
                snap = self.telemetry.ledger.snapshot(
                    session_id=kwargs.get("session_id"),
                    conversation_id=conv_id,
                    window="session",
                )
                payload["telemetry"] = {
                    "primary_label": snap["primary_label"],
                    "non_primary_pct": snap["non_primary_pct"],
                    "non_paid_pct": snap["non_paid_pct"],
                    "health": snap["health"],
                    "health_reason": snap["health_reason"],
                    "totals": snap["totals"],
                    "compactions": snap["compactions"],
                    "compactions_deferred": snap["compactions_deferred"],
                    "loop_blocks": snap["loop_blocks"],
                    "escalations": snap["escalations"],
                    "last_cache_bust": snap["last_cache_bust"],
                }
            except Exception:
                pass
        return json.dumps(payload, ensure_ascii=False)
