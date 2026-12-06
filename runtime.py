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


def _governed_conversation(kwargs: dict[str, Any]) -> str | None:
    """The conversation whose lane/gates govern this tool call.

    A subagent runs in its own conversation, so its calls must be judged against the conversation
    that spawned it — otherwise delegating an edit is a trivial way around the parent's gate.
    Returns None when no trustworthy identity is present, which callers treat as "gated".
    """
    for key in ("parent_session_id", "conversation_id", "session_id"):
        val = kwargs.get(key)
        if isinstance(val, str) and val.strip():
            return val
    return None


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
                    # Only the raising turn announces it; the flag used to be written False and
                    # never read, so the notice could repeat on every later turn.
                    auto_raise_announced=True,
                    release_verdict=None,
                    release_fingerprint=None,
                    push_approved_sha=None,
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
            unlocked=self.store.is_conv_unlocked(conv_id),
            basalt_probe=basalt_probe,
            auto_raised_match=matched_risk,
        )
        return {"context": context}

    def on_pre_tool_call(self, **kwargs: Any) -> dict[str, Any] | None:
        if not self.store.is_enabled():
            return None

        settings = self.get_settings()
        governed = _governed_conversation(kwargs)
        conv_id = self._conv_id(kwargs)
        # Judge the call against the conversation that GOVERNS it: a subagent's own conversation id
        # would otherwise be gated by its own (typically standard) lane, which is the bypass.
        if governed and governed != conv_id:
            conv_id = str(governed)
        conv = self.store.get_conv(conv_id)

        # No trustworthy identity: refuse anything that could mutate rather than silently gating
        # (or not gating) a shared "default" bucket.
        if governed is None:
            tool_name = str(kwargs.get("tool_name") or kwargs.get("name") or "")
            if tool_name in settings.edit_tools or tool_name in settings.code_tools:
                self.store.append_ledger(
                    "block", reason="no_conversation_identity", tool=tool_name, conv_id=conv_id
                )
                return {
                    "action": "block",
                    "message": (
                        "Blocked by orchestrate: this tool call carries no conversation identity, so "
                        "the high-risk gate cannot tell whose lane governs it. Pass conversation_id/"
                        "session_id, or run /orchestrate unlock."
                    ),
                }

        if conv.get("lane") != "high" or self.store.is_conv_unlocked(conv_id):
            return None

        tool_name = str(kwargs.get("tool_name") or kwargs.get("name") or "")
        tool_args = kwargs.get("tool_args")
        if tool_args is None:
            tool_args = kwargs.get("args") or kwargs.get("arguments") or {}

        # The per-edit plan gate is gone by design: it could not be made sound inside a
        # pre_tool_call hook, and claiming otherwise was worse than not having it. What remains is
        # the release gate below, which binds an approved diff to the commit that is pushed.
        if tool_name in settings.code_tools:
            self.store.append_ledger("block", reason="code_tool", tool=tool_name, conv_id=conv_id)
            return {
                "action": "block",
                "message": (
                    f"Blocked by orchestrate: `{tool_name}` executes arbitrary code, which cannot be "
                    "inspected before it runs. In the high lane use the file tools, then run "
                    "sol_check before committing."
                ),
            }

        # No plan gate and no scope gate: edits are not blocked in this lane. `scope_violation`
        # still exists as a documented no-op for API compatibility, but it can never return a
        # denial, so it is not consulted here.

        if tool_name in settings.shell_tools:
            cmd = rules.extract_command(tool_args)
            if rules.is_commit_or_push(cmd, settings.commit_command_pattern, settings.shell_wrapper_pattern):
                return self._check_release_gate(conv_id, conv, cmd, settings)
            # No read-only shell allowlist: a string check cannot enforce one, so none is claimed.
            # The release gate above is the lane's actual control.

        return None

    def _check_release_gate(
        self,
        conv_id: str,
        conv: dict[str, Any],
        cmd: str,
        settings: OrchestrateSettings,
    ) -> dict[str, Any] | None:
        """Authorize a commit or push against the exact reviewed tree and the exact commit."""
        is_push = rules.is_git_push(cmd, settings.shell_wrapper_pattern)
        repo_hint = conv.get("release_repo_path")

        if is_push:
            approved_sha = str(conv.get("push_approved_sha") or "")
            if not approved_sha:
                msg = (
                    "Blocked by orchestrate release gate: no committed change has been released. "
                    "Run sol_check(...) on the staged change, commit it, then push."
                )
                self.store.append_ledger(
                    "block", reason="push_not_approved", tool="terminal", command=cmd[:160], conv_id=conv_id
                )
                return {"action": "block", "message": msg}
            problem = rules.push_authorization_problem(cmd, repo_hint, approved_sha)
            if problem:
                self.store.append_ledger(
                    "block",
                    reason="push_not_authorized",
                    tool="terminal",
                    command=cmd[:160],
                    detail=problem,
                    conv_id=conv_id,
                )
                return {"action": "block", "message": f"Blocked by orchestrate release gate: {problem}"}

            # The tree must still be the one that was committed. A file edited between commit and
            # push used to ride an old approval: the push path compared branch SHAs only, so the
            # reviewed content and the pushed content could differ.
            approved_fp = str(conv.get("push_approved_fingerprint") or "")
            if approved_fp:
                _, live_fp = gitstate.compute_diff_fingerprint(repo_hint)
                if live_fp and live_fp != approved_fp:
                    msg = (
                        "Blocked by orchestrate release gate: the working tree changed AFTER the "
                        "released commit, so what would be pushed is not what was reviewed. Commit "
                        "the change and release it with sol_check."
                    )
                    self.store.append_ledger(
                        "block", reason="push_tree_changed", tool="terminal",
                        command=cmd[:160], conv_id=conv_id,
                    )
                    self.store.update_conv(conv_id, push_approved_sha=None,
                                           push_approved_fingerprint=None)
                    return {"action": "block", "message": msg}
            return None

        release_fp = conv.get("release_fingerprint")
        if conv.get("release_verdict") != "release" or not release_fp:
            msg = (
                "Blocked by orchestrate high-risk release gate: call sol_check(...) and obtain "
                "verdict='release' before running git commit or git push. (This gate reads the "
                "terminal command string; a commit launched from a script bypasses it — it is a "
                "workflow control, not a security boundary.)"
            )
            self.store.append_ledger(
                "block", reason="release_gate_missing", tool="terminal", command=cmd[:160], conv_id=conv_id
            )
            return {"action": "block", "message": msg}

        history_problem = gitstate.commit_problem(repo_hint, cmd)
        if history_problem:
            self.store.append_ledger(
                "block", reason="commit_form", tool="terminal", command=cmd[:160], detail=history_problem, conv_id=conv_id
            )
            return {"action": "block", "message": f"Blocked by orchestrate release gate: {history_problem}"}

        # Bind the release to WHAT WILL ACTUALLY BE COMMITTED. The fingerprint compares HEAD to the
        # working tree (which is what makes staging order irrelevant), so on its own it cannot see a
        # staged version that differs from an approved-looking worktree copy. Refuse that case.
        index_problem = gitstate.staged_index_problem(repo_hint or "")
        if index_problem:
            self.store.append_ledger(
                "block", reason="index_worktree_divergence", tool="terminal", command=cmd[:160],
                detail=index_problem, conv_id=conv_id,
            )
            return {"action": "block", "message": f"Blocked by orchestrate release gate: {index_problem}"}

        _, live_fp = gitstate.compute_diff_fingerprint(repo_hint)
        if not live_fp or live_fp != release_fp:
            self.store.update_conv(conv_id, release_verdict=None, release_fingerprint=None)
            msg = (
                "Blocked by orchestrate release gate: repository contents changed after sol_check "
                "issued its 'release' verdict (diff fingerprint mismatch). Re-run proof and sol_check."
            )
            self.store.append_ledger(
                "block", reason="release_fingerprint_voided", tool="terminal", command=cmd[:160], conv_id=conv_id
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

        if rules.is_git_commit(cmd, settings.shell_wrapper_pattern) and exit_code == 0:
            conv = self.store.get_conv(conv_id)
            if conv.get("lane") == "high":
                # Bind the push to the commit that was actually created. Reading HEAD here is what
                # turns "a diff was released" into "this exact commit is pushable".
                repo_hint = conv.get("release_repo_path")
                sha = gitstate.rev_parse_head(repo_hint)
                if sha:
                    # Remember what the tree looked like when it was COMMITTED, so the push can
                    # confirm nothing changed afterwards. Without this, a file edited between commit
                    # and push rode an approval for a tree nobody reviewed — the push path only
                    # compared branch SHAs.
                    _, committed_fp = gitstate.compute_diff_fingerprint(repo_hint)
                    self.store.update_conv(
                        conv_id,
                        committed_after_release=True,
                        push_approved_sha=sha,
                        push_approved_fingerprint=committed_fp,
                        release_verdict=None,
                        release_fingerprint=None,
                    )
                    self.store.append_ledger(
                        "release_committed", conv_id=conv_id, command=cmd[:160], sha=sha[:16]
                    )

        if not rules.is_test_or_build_command(
            cmd, settings.test_command_pattern, settings.shell_wrapper_pattern
        ):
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
        # The host's `subagent_stop` payload uses `child_*` names (child_status, child_role,
        # child_session_id, child_summary) — see agent/subagents/results.py. This hook used to read
        # `status`/`agent_role`/`session_id`, so every outcome was stored with NO status and the tab
        # had nothing to report. Both spellings are read; the child_* one is what actually arrives.
        aliases = {
            "conversation_id": ("conversation_id",),
            "session_id": ("session_id", "child_session_id"),
            "parent_session_id": ("parent_session_id",),
            "task_id": ("task_id",),
            "label": ("label",),
            "route": ("route",),
            "tier": ("tier",),
            "agent_role": ("child_role", "agent_role"),
            "model": ("model",),
            "provider": ("provider",),
            "fallback_activated": ("fallback_activated",),
            "status": ("child_status", "status"),
            "duration_ms": ("duration_ms",),
        }
        for out_key, sources in aliases.items():
            for src in sources:
                if kwargs.get(src) is not None:
                    record[out_key] = kwargs[src]
                    break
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
            "free_tier_monthly_cap": settings.free_tier_monthly_cap,
            "free_tier_cap_overflow": settings.free_tier_cap_overflow,
            "monthly_usage": {
                tier: self.store.quota_status(tier, cap)
                for tier, cap in (settings.free_tier_monthly_cap or {}).items()
            },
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
