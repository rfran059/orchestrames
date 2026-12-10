"""Task-level-only route escalation tracker (never triggers on single tool errors)."""

from __future__ import annotations

import hashlib
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Iterable

from ..settings import BASALT_SIBLING_ALIASES, ROLE_DEFAULT_ALIASES, canonical_alias
from .config import TelemetryConfig
from .ledger import TelemetryLedger


@dataclass
class _TaskFailure:
    failed_alias: str
    ts: float
    reason: str


class TaskEscalationTracker:
    """Promotes retries of failed delegated tasks up the alias ladder (local -> flint -> beam -> deepseek)."""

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

    def next_alias(
        self, current_alias: str, eligible: Callable[[str], bool] | None = None
    ) -> str | None:
        """The rung above ``current_alias``, or None when there is nowhere to go.

        ``eligible`` is the CAPABILITY filter: a candidate that fails it (for example an entry that
        declares ``single_shot`` and so cannot be spawned) is skipped and the walk continues to the
        next rung, so a marked alias never becomes a dead end at dispatch. It is never a check on
        the alias NAME or provider.

        An unrecognised name (a bare role like ``scout`` that leaked in as a alias) is resolved to
        that role's default alias first. It must never fall through to the END of the ladder, which
        would silently jump a local failure straight to the most expensive alias.

        SIBLING aliases are skipped. ``qwen4`` and ``swift`` are two 262,144-context profiles on the
        SAME local box; neither is a bigger window for the other, and a failure of one is not fixed
        by the other — it climbs PROVIDER-side to ``beam`` instead.
        """
        def _take(candidates: Iterable[str]) -> str | None:
            for candidate in candidates:
                if eligible is not None and not eligible(candidate):
                    continue
                return candidate
            return None

        ladder = self._config.escalation_ladder
        alias = str(current_alias or "").strip().lower()
        # Resolve a PRE-RENAME name first. A config or ledger written before the qwen4x4->qwen4
        # rename still says the old word; without this it is an unknown alias and escalation refuses
        # to move at all (returns None), so a failing local task is never retried anywhere.
        alias = canonical_alias(alias)
        if alias not in ladder:
            role_alias = ROLE_DEFAULT_ALIASES.get(alias)
            if role_alias:
                alias = canonical_alias(role_alias)
        if alias == "flint" and "flint" not in ladder:
            # flint is the OFFLINE / parallelism ALTERNATIVE to the local aliases, not a rung. A task
            # that fails there still has to be retried somewhere, and the honest place is the next
            # rung ABOVE the local alias it stands in for — beam — not another local model.
            # Without this, `flint` was an unknown alias and next_alias() returned None, so a failed
            # flint task was never retried at all.
            after_local = [r for r in ladder if r != "qwen4" and r != "swift"]
            return _take(after_local)
        if alias not in ladder:
            # A sibling that is deliberately OFF the ladder. `swift` is not a rung — it is an
            # alternative worker class, chosen rather than escalated into — but a FAILED swift task
            # still has to go somewhere, and where it must NOT go is `qwen4` (same box, mutually
            # exclusive, so the retry would 500 on the KV pool). Climb from the point its sibling
            # sits on the ladder instead: swift -> flint -> beam -> deepseek.
            for peer, sibs in BASALT_SIBLING_ALIASES.items():
                if alias not in sibs:
                    continue
                if peer in ladder:
                    alias = peer
                    break
        try:
            idx = ladder.index(alias)
        except ValueError:
            # Returning ladder[0] here meant an unrecognised alias "escalated" to `local` — the
            # CHEAPEST rung — so a failing beam task was retried on the weakest model. Refuse to
            # guess: None means "cannot escalate", and the caller keeps the requested alias.
            return None
        siblings = BASALT_SIBLING_ALIASES.get(alias, frozenset())
        return _take(nxt for nxt in ladder[idx + 1:] if nxt not in siblings)

    def resolve_route(
        self,
        *,
        session_id: str | None,
        conversation_id: str | None = None,
        task: dict[str, Any],
        requested_alias: str,
        role_hint: str | None = None,
        eligible: Callable[[str], bool] | None = None,
    ) -> tuple[str, bool]:
        """Return (effective_alias, was_escalated) for OrchestrateDelegationProvider.route_task.

        ``eligible`` filters ESCALATION CANDIDATES by the entry's declared capability — an alias
        marked single-shot is never selected (let alone selected and then refused at dispatch).
        There is no name or provider check: any alias the ladder offers and the entry allows can be
        the escalation target.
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

        upgraded = self.next_alias(failed_alias, eligible=eligible)
        if not upgraded or upgraded == requested_alias:
            return requested_alias, False

        self._ledger.record_escalation(
            root, failed_alias, upgraded, conversation_id=conversation_id
        )
        return upgraded, True
