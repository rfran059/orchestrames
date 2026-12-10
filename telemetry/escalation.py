"""Task-level-only route escalation tracker (never triggers on single tool errors)."""

from __future__ import annotations

import hashlib
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

from ..settings import (
    CATEGORIES,
    DEFAULT_ALIAS_CATEGORY,
    ROLE_DEFAULT_ALIASES,
    canonical_alias,
    normalize_category,
)
from .config import TelemetryConfig
from .ledger import TelemetryLedger


@dataclass
class _TaskFailure:
    failed_alias: str
    ts: float
    reason: str


class TaskEscalationTracker:
    """Promotes retries of failed delegated tasks up the CATEGORY ladder (local -> supplemental -> main)."""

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
    def _alias_from_label(label: str | None, fallback: str = "qwen4") -> str:
        if not label:
            return fallback
        head = str(label).split("(", 1)[0].split(":", 1)[0].strip().lower()
        return head or fallback

    @staticmethod
    def _pick(payload: dict[str, Any], *keys: str) -> Any:
        """First non-empty value among ``keys``.

        Hermes fires ``subagent_start``/``subagent_stop`` with ``child_session_id``,
        ``child_subagent_id``, ``child_role``, ``child_goal`` and ``child_status``
        (agent/subagents/spawn.py, agent/subagents/results.py). The bare names are kept as
        fallbacks so older hosts and the plugin's own tests keep working.
        """
        for key in keys:
            value = payload.get(key)
            if value not in (None, "", 0):
                return value
        return None

    def on_subagent_start(self, **kwargs: Any) -> None:
        parent_sid = self._ledger.resolve_root_session(
            self._pick(kwargs, "parent_session_id"),
            conversation_id=self._pick(kwargs, "conversation_id"),
        )
        child_id = str(
            self._pick(kwargs, "child_subagent_id", "task_id", "child_session_id") or ""
        )
        role = str(self._pick(kwargs, "child_role", "agent_role") or "")
        label = str(self._pick(kwargs, "label", "route_label", "child_role", "agent_role") or role or "subagent")
        alias = str(
            self._pick(kwargs, "alias")
            or self._alias_from_label(label, fallback="qwen4")
        )
        goal = str(self._pick(kwargs, "child_goal", "goal") or "")
        if not child_id:
            return
        fp = self.fingerprint(goal, role or label)
        with self._lock:
            self._inflight[child_id] = (parent_sid, fp, alias, label)
            # Also index by child_session_id: `subagent_stop` sends that and NOT
            # `child_subagent_id`, so a start/stop pair could never match on the primary key.
            sid = str(self._pick(kwargs, "child_session_id") or "")
            if sid and sid != child_id:
                self._inflight[f"sid:{sid}"] = (parent_sid, fp, alias, label)

    def on_subagent_stop(self, **kwargs: Any) -> None:
        child_id = str(
            self._pick(kwargs, "child_subagent_id", "task_id", "child_session_id") or ""
        )
        parent_sid = self._ledger.resolve_root_session(
            self._pick(kwargs, "parent_session_id", "child_session_id"),
            conversation_id=self._pick(kwargs, "conversation_id"),
        )
        status = str(self._pick(kwargs, "child_status", "status") or "ok").lower()
        error = self._pick(kwargs, "error", "error_message")
        exhausted = bool(
            self._pick(kwargs, "exhausted_turns", "max_iterations_reached")
        )
        verified = kwargs.get("verified")

        # `interrupted` (a /stop, a killed child) and `cancelled` are NOT successes: the task did
        # not complete, so retrying it should still escalate. The host reports `interrupted` as a
        # child_status and it was absent from this set, so a killed child incremented tasks_ok and
        # the escalation ladder never advanced on an unfinished task.
        ok = (
            status not in {"error", "failed", "timeout", "cancelled", "interrupted", "stopped"}
            and not error
            and not exhausted
            and (verified is not False)
        )

        with self._lock:
            # Pop by ANY id the host may send. The stop payload carries `child_session_id` and no
            # `child_subagent_id`, so keying `_inflight` only by the start-time id made this pop
            # always miss and sent the code down the fallback path, where it recomputed the
            # fingerprint from a goal the stop payload never sends — storing the failure under a key
            # `resolve_route` never looks up, so escalation never fired at all.
            meta = None
            for key in (
                str(self._pick(kwargs, "child_subagent_id", "task_id") or ""),
                str(self._pick(kwargs, "child_session_id") or ""),
            ):
                if key and key in self._inflight:
                    meta = self._inflight.pop(key)
                    break
            if meta is None:
                meta = self._inflight.pop(child_id, None)
            if meta is not None:
                parent_sid, fp, alias_name, route_label = meta
            else:
                role = str(self._pick(kwargs, "child_role", "agent_role") or "")
                route_label = str(
                    self._pick(kwargs, "label", "route", "child_role", "agent_role") or "subagent"
                )
                alias_name = str(
                    self._pick(kwargs, "alias")
                    or self._alias_from_label(route_label, fallback="")
                    or role
                    or "qwen4"
                )
                fp = self.fingerprint(
                    self._pick(kwargs, "child_goal", "goal"),
                    role or route_label,
                )

            if ok:
                self._failures.pop((parent_sid, fp), None)
            else:
                reason = "exhausted_turns" if exhausted else str(error or status)
                self._failures[(parent_sid, fp)] = _TaskFailure(
                    failed_alias=alias_name,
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

    @staticmethod
    def _resolved_category(
        alias: str, category_of: Callable[[str], str] | None
    ) -> str:
        """The category the alias ENTRY declares, or "" when nothing defines it.

        ``category_of`` is the caller's own ``settings.category_of``, so the category is read off
        the entry exactly as every other routing decision reads it. When a caller has no settings
        object (this class used on its own), the shipped seed table answers — still a field on each
        shipped entry, never a name comparison.
        """
        key = canonical_alias(str(alias or "").strip().lower())
        if not key:
            return ""
        if category_of is not None:
            try:
                declared = normalize_category(category_of(key))
            except Exception:
                declared = ""
            if declared:
                return declared
        return DEFAULT_ALIAS_CATEGORY.get(key, "")

    def _climb(
        self,
        category: str,
        ladder: tuple[str, ...],
        eligible: Callable[[str], bool] | None,
        category_of: Callable[[str], str] | None,
    ) -> str | None:
        """First eligible ladder alias in a category ordered AFTER *category*.

        CATEGORY ORDER IS THE ESCALATION ORDER. Every alias the failing alias's own category
        contains is skipped, so two aliases that are alternatives of each other — same category,
        often the same box — never select one another: a retry always leaves the constrained
        resource instead of re-running the failure on its twin.
        """
        try:
            start = CATEGORIES.index(category)
        except ValueError:
            return None
        for later in CATEGORIES[start + 1:]:
            for candidate in ladder:
                if self._resolved_category(candidate, category_of) != later:
                    continue
                if eligible is not None and not eligible(candidate):
                    continue
                return candidate
        return None

    def next_alias(
        self,
        current_alias: str,
        eligible: Callable[[str], bool] | None = None,
        category_of: Callable[[str], str] | None = None,
    ) -> str | None:
        """The next rung above ``current_alias``, or None when there is nowhere to go.

        The climb is derived from the ENTRY's ``category``, never from its name or provider:
        escalation moves to the first eligible alias on the ladder whose category comes AFTER the
        failing alias's own, and never into that own category. This holds whether or not the failing
        alias itself sits on the configured ladder, so an alias that is deliberately off it (an
        alternative worker class, an offline fallback, a bare role name) is still retried somewhere
        instead of dead-ending — and never onto a peer that shares its constrained resource.

        ``eligible`` is the CAPABILITY filter: a candidate that fails it (for example an entry that
        declares ``single_shot`` and so cannot be spawned) is skipped and the walk continues to the
        next rung, so a marked alias never becomes a dead end at dispatch. It is never a check on
        the alias NAME or provider.

        An unrecognised name (a bare role like ``scout`` that leaked in as an alias) is resolved to
        that role's default alias first. If the category still cannot be resolved — an alias no
        entry defines — this returns None: there is no rung to climb from, and inventing one is how
        a failed cheap task gets retried on the most expensive model.
        """
        ladder = self._config.escalation_ladder
        # Resolve a PRE-RENAME name first: a config or ledger written before a rename still says the
        # old word, and without this it would be an unknown alias that refuses to move at all.
        alias = canonical_alias(str(current_alias or "").strip().lower())
        if alias not in ladder:
            role_alias = ROLE_DEFAULT_ALIASES.get(alias)
            if role_alias:
                alias = canonical_alias(role_alias)
        category = self._resolved_category(alias, category_of)
        if not category:
            return None
        return self._climb(category, ladder, eligible, category_of)

    def resolve_route(
        self,
        *,
        session_id: str | None,
        conversation_id: str | None = None,
        task: dict[str, Any],
        requested_alias: str,
        role_hint: str | None = None,
        eligible: Callable[[str], bool] | None = None,
        category_of: Callable[[str], str] | None = None,
    ) -> tuple[str, bool]:
        """Return (effective_alias, was_escalated) for OrchestrateDelegationProvider.route_task.

        ``eligible`` filters ESCALATION CANDIDATES by the entry's declared capability — an alias
        marked single-shot is never selected (let alone selected and then refused at dispatch).
        ``category_of`` is the caller's own category reader (`settings.category_of`), so the climb
        follows the categories the alias ENTRIES declare. There is no name or provider check: any
        alias on the ladder, in a later category, that the entry allows can be the target.
        """
        if not self._config.task_escalation_enabled:
            return requested_alias, False

        root = self._ledger.resolve_root_session(
            session_id, conversation_id=conversation_id
        )
        explicit_from = task.get("escalate_from")
        goal = task.get("goal") or task.get("prompt")
        fp = self.fingerprint(goal, role_hint or requested_alias)

        with self._lock:
            prior = self._failures.get((root, fp))

        failed_alias: str | None = None
        if explicit_from:
            failed_alias = str(explicit_from)
        elif prior is not None and (time.time() - prior.ts) <= 1_800.0:
            failed_alias = prior.failed_alias

        if not failed_alias:
            return requested_alias, False

        upgraded = self.next_alias(
            failed_alias, eligible=eligible, category_of=category_of
        )
        if not upgraded or upgraded == requested_alias:
            return requested_alias, False

        self._ledger.record_escalation(
            root, failed_alias, upgraded, conversation_id=conversation_id
        )
        return upgraded, True
