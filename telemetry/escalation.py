"""Task-level-only route escalation tracker (never triggers on single tool errors)."""

from __future__ import annotations

import hashlib
import threading
import time
from dataclasses import dataclass
from typing import Any

from .config import TelemetryConfig
from .ledger import TelemetryLedger


@dataclass
class _TaskFailure:
    failed_tier: str
    ts: float
    reason: str


class TaskEscalationTracker:
    """Promotes retries of failed delegated tasks up the tier ladder (local -> flint -> beam -> deepseek)."""

    def __init__(self, config: TelemetryConfig, ledger: TelemetryLedger) -> None:
        self._config = config
        self._ledger = ledger
        self._lock = threading.RLock()
        self._failures: dict[tuple[str, str], _TaskFailure] = {}
        self._inflight: dict[str, tuple[str, str, str, str]] = {}

    @staticmethod
    def fingerprint(goal: str | None, role: str | None = None) -> str:
        norm = " ".join(str(goal or "").lower().split())[:240]
        raw = f"{(role or '').lower()}::{norm}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]

    @staticmethod
    def _tier_from_label(label: str | None, fallback: str = "local") -> str:
        if not label:
            return fallback
        head = str(label).split("(", 1)[0].split(":", 1)[0].strip().lower()
        return head or fallback

    def on_subagent_start(self, **kwargs: Any) -> None:
        parent_sid = self._ledger.resolve_root_session(
            kwargs.get("parent_session_id"),
            conversation_id=kwargs.get("conversation_id"),
        )
        child_id = str(
            kwargs.get("child_subagent_id")
            or kwargs.get("task_id")
            or kwargs.get("child_session_id")
            or ""
        )
        role = str(kwargs.get("agent_role") or kwargs.get("child_role") or "")
        label = str(kwargs.get("label") or kwargs.get("route_label") or role or "subagent")
        tier = str(kwargs.get("tier") or self._tier_from_label(label, fallback="local"))
        goal = str(kwargs.get("child_goal") or kwargs.get("goal") or "")
        if not child_id:
            return
        fp = self.fingerprint(goal, role or label)
        with self._lock:
            self._inflight[child_id] = (parent_sid, fp, tier, label)

    def on_subagent_stop(self, **kwargs: Any) -> None:
        child_id = str(
            kwargs.get("child_subagent_id")
            or kwargs.get("task_id")
            or kwargs.get("child_session_id")
            or ""
        )
        parent_sid = self._ledger.resolve_root_session(
            kwargs.get("parent_session_id") or kwargs.get("child_session_id"),
            conversation_id=kwargs.get("conversation_id"),
        )
        status = str(kwargs.get("status") or "ok").lower()
        error = kwargs.get("error") or kwargs.get("error_message")
        exhausted = bool(kwargs.get("exhausted_turns") or kwargs.get("max_iterations_reached"))
        verified = kwargs.get("verified")

        ok = (
            status not in {"error", "failed", "timeout", "cancelled"}
            and not error
            and not exhausted
            and (verified is not False)
        )

        with self._lock:
            meta = self._inflight.pop(child_id, None)
            if meta is not None:
                parent_sid, fp, tier_name, route_label = meta
            else:
                role = str(kwargs.get("agent_role") or kwargs.get("child_role") or "")
                route_label = str(kwargs.get("label") or kwargs.get("route") or role or "subagent")
                tier_name = str(
                    kwargs.get("tier") or self._tier_from_label(route_label, fallback="local")
                )
                fp = self.fingerprint(
                    kwargs.get("child_goal") or kwargs.get("goal"),
                    role or route_label,
                )

            if ok:
                self._failures.pop((parent_sid, fp), None)
            else:
                reason = "exhausted_turns" if exhausted else str(error or status)
                self._failures[(parent_sid, fp)] = _TaskFailure(
                    failed_tier=tier_name,
                    ts=time.time(),
                    reason=reason[:120],
                )

        self._ledger.record_subagent_outcome(
            parent_session_id=parent_sid,
            conversation_id=kwargs.get("conversation_id"),
            child_session_id=kwargs.get("child_session_id"),
            child_subagent_id=kwargs.get("child_subagent_id") or kwargs.get("task_id"),
            route_label=route_label,
            model=kwargs.get("model") or kwargs.get("response_model"),
            ok=ok,
        )

    def next_tier(self, current_tier: str) -> str | None:
        ladder = self._config.escalation_ladder
        try:
            idx = ladder.index(current_tier)
        except ValueError:
            return ladder[-1] if ladder else None
        if idx + 1 < len(ladder):
            return ladder[idx + 1]
        return None

    def resolve_route(
        self,
        *,
        session_id: str | None,
        conversation_id: str | None = None,
        task: dict[str, Any],
        requested_tier: str,
        role_hint: str | None = None,
    ) -> tuple[str, bool]:
        """Return (effective_tier, was_escalated) for OrchestrateDelegationProvider.route_task."""
        if not self._config.task_escalation_enabled:
            return requested_tier, False

        root = self._ledger.resolve_root_session(
            session_id, conversation_id=conversation_id
        )
        explicit_from = task.get("escalate_from")
        goal = task.get("goal") or task.get("prompt")
        fp = self.fingerprint(goal, role_hint or requested_tier)

        with self._lock:
            prior = self._failures.get((root, fp))

        failed_tier: str | None = None
        if explicit_from:
            failed_tier = str(explicit_from)
        elif prior is not None and (time.time() - prior.ts) <= 1_800.0:
            failed_tier = prior.failed_tier

        if not failed_tier:
            return requested_tier, False

        upgraded = self.next_tier(failed_tier)
        if not upgraded or upgraded == requested_tier or upgraded.lower() == "sol":
            return requested_tier, False

        self._ledger.record_escalation(
            root, failed_tier, upgraded, conversation_id=conversation_id
        )
        return upgraded, True
