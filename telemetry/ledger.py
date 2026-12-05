"""Thread-safe raw token/cache/task telemetry ledger with non-blocking rotated JSONL."""

from __future__ import annotations

import json
import logging
import os
import queue
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

from .config import TelemetryConfig

logger = logging.getLogger(__name__)


@dataclass
class TokenUsage:
    in_new: int = 0
    cache_read: int = 0
    cache_write: int = 0
    out: int = 0
    reasoning: int = 0

    @property
    def total(self) -> int:
        return self.in_new + self.cache_read + self.cache_write + self.out

    def add(self, other: "TokenUsage") -> None:
        self.in_new += other.in_new
        self.cache_read += other.cache_read
        self.cache_write += other.cache_write
        self.out += other.out
        self.reasoning += other.reasoning


@dataclass
class RouteStats:
    route_key: str
    label: str
    model: str
    kind: str  # "orchestrator" | "subagent" | "auxiliary"
    is_primary: bool
    is_paid: bool = False
    calls: int = 0
    errors: int = 0
    in_new: int = 0
    cache_read: int = 0
    cache_write: int = 0
    out: int = 0
    reasoning: int = 0
    tasks_ok: int = 0
    tasks_total: int = 0

    @property
    def total_tokens(self) -> int:
        return self.in_new + self.cache_read + self.cache_write + self.out

    def to_dict(self) -> dict[str, Any]:
        return {
            "route_key": self.route_key,
            "label": self.label,
            "model": self.model,
            "kind": self.kind,
            "is_primary": self.is_primary,
            "is_paid": self.is_paid,
            "calls": self.calls,
            "errors": self.errors,
            "in_new": self.in_new,
            "cache_read": self.cache_read,
            "cache_write": self.cache_write,
            "out": self.out,
            "reasoning": self.reasoning,
            "total_tokens": self.total_tokens,
            "tasks_ok": self.tasks_ok,
            "tasks_total": self.tasks_total,
        }


@dataclass
class CacheBustEvent:
    ts: float
    model: str
    route_label: str
    prev_cache_read: int
    new_cache_read: int
    new_cache_write: int
    culprit: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class _SessionState:
    session_id: str
    started_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    routes: dict[str, RouteStats] = field(default_factory=dict)
    compactions: int = 0
    compactions_deferred: int = 0
    loop_blocks: int = 0
    escalations: int = 0
    last_cache_bust: CacheBustEvent | None = None
    last_marker: tuple[float, str] | None = None
    last_model_state: dict[str, tuple[float, int]] = field(default_factory=dict)


def normalize_usage(raw: dict[str, Any] | None) -> TokenUsage:
    """Normalize provider usage payloads (OpenAI, Anthropic, OpenRouter, DeepSeek, Basalt)."""
    if not isinstance(raw, dict):
        return TokenUsage()

    prompt_details = raw.get("prompt_tokens_details") or raw.get("input_tokens_details") or {}
    if not isinstance(prompt_details, dict):
        prompt_details = {}
    completion_details = raw.get("completion_tokens_details") or raw.get("output_tokens_details") or {}
    if not isinstance(completion_details, dict):
        completion_details = {}

    cache_read = int(
        raw.get("cache_read_input_tokens")
        or raw.get("cache_read_tokens")
        or raw.get("prompt_cache_hit_tokens")
        or raw.get("cached_tokens")
        or raw.get("cachedContentTokenCount")          # Gemini / Vertex camelCase
        or prompt_details.get("cached_tokens")
        or prompt_details.get("cache_read_tokens")
        or prompt_details.get("cachedContentTokenCount")
        or 0
    )
    cache_write = int(
        raw.get("cache_creation_input_tokens")
        or raw.get("cache_write_tokens")
        or prompt_details.get("cache_write_tokens")
        or 0
    )
    out = int(
        raw.get("completion_tokens")
        or raw.get("output_tokens")
        or raw.get("candidatesTokenCount")             # Gemini / Vertex camelCase
        or 0
    )
    reasoning = int(
        raw.get("reasoning_tokens")
        or completion_details.get("reasoning_tokens")
        or completion_details.get("thoughtsTokenCount")
        or 0
    )

    if "prompt_cache_miss_tokens" in raw:
        in_new = max(0, int(raw.get("prompt_cache_miss_tokens") or 0))
    elif "input_tokens" in raw and "prompt_tokens" not in raw:
        in_new = max(0, int(raw.get("input_tokens") or 0))
    elif "promptTokenCount" in raw and "prompt_tokens" not in raw:
        # Gemini-shaped payload: promptTokenCount already includes the cached prefix.
        total_prompt = int(raw.get("promptTokenCount") or 0)
        in_new = max(0, total_prompt - cache_read)
    else:
        total_prompt = int(raw.get("prompt_tokens") or raw.get("input_tokens") or 0)
        in_new = max(0, total_prompt - cache_read - cache_write)

    return TokenUsage(
        in_new=in_new,
        cache_read=max(0, cache_read),
        cache_write=max(0, cache_write),
        out=max(0, out),
        reasoning=max(0, reasoning),
    )


class _AsyncJsonlWriter:
    """Non-blocking, size-rotated JSONL persistence for telemetry records."""

    def __init__(self, path: Path, max_bytes: int, backups: int) -> None:
        self._path = path
        self._max_bytes = max_bytes
        self._backups = backups
        self._queue: queue.Queue[dict[str, Any] | None] = queue.Queue(maxsize=2048)
        self._closed = False
        self._dropped = 0
        self._drop_logged_at = 0
        self._thread = threading.Thread(
            target=self._worker,
            name="hermes-orchestrate-telemetry-io",
            daemon=True,
        )
        self._thread.start()

    def write(self, record: dict[str, Any]) -> None:
        if self._closed:
            return
        try:
            self._queue.put_nowait(record)
        except queue.Full:
            # Silent drops used to make the 24h totals quietly wrong. Count them and say so.
            self._dropped += 1
            if self._dropped - self._drop_logged_at >= 100:
                self._drop_logged_at = self._dropped
                logger.warning(
                    "orchestrate telemetry: dropped %d record(s); writer queue is full",
                    self._dropped,
                )

    @property
    def dropped(self) -> int:
        return self._dropped

    def flush(self, timeout: float = 2.0) -> None:
        deadline = time.monotonic() + timeout
        while self._queue.unfinished_tasks > 0 and time.monotonic() < deadline:
            time.sleep(0.01)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._queue.put(None, timeout=1.0)
        except queue.Full:
            pass
        self._thread.join(timeout=2.0)

    def _rotate_if_needed(self) -> None:
        try:
            if not self._path.exists():
                return
            if self._path.stat().st_size < self._max_bytes:
                return
            # Shift .N -> .N+1 oldest-first, then the active file -> .1.
            # The previous version used src=".jsonl.{i}" for i>1 and src=".jsonl" for i==1, which
            # moved the ACTIVE file to .2 and never created .1 at all: files ended up as
            # .2/.3/.4 while `_hydrate_recent_window` scans .1/.2/.3, so the newest backup was
            # invisible and a restart restored only a subset of the window.
            oldest = self._path.with_suffix(f".jsonl.{self._backups + 1}")
            if oldest.exists():
                oldest.unlink(missing_ok=True)
            for i in range(self._backups, 0, -1):
                src = self._path.with_suffix(f".jsonl.{i - 1}" if i > 1 else ".jsonl")
                dst = self._path.with_suffix(f".jsonl.{i}")
                if src.exists():
                    os.replace(src, dst)
        except OSError:
            pass

    def _worker(self) -> None:
        while True:
            rec = self._queue.get()
            try:
                if rec is None:
                    return
                self._path.parent.mkdir(parents=True, exist_ok=True)
                self._rotate_if_needed()
                line = json.dumps(rec, separators=(",", ":"), ensure_ascii=True) + "\n"
                with self._path.open("a", encoding="utf-8") as fh:
                    fh.write(line)
            except Exception as exc:  # noqa: BLE001 - a bad record must never kill the writer
                # Only OSError used to be caught, so a single non-serializable record (a bad
                # `reason`, a hydrated key of the wrong type) killed the thread permanently and
                # every later record queued up and vanished.
                logger.debug("orchestrate telemetry: dropped unwritable record (%s)", exc)
            finally:
                self._queue.task_done()


class TelemetryLedger:
    """Thread-safe aggregator for session and rolling 24h orchestration token metrics."""

    def __init__(
        self,
        config: TelemetryConfig,
        on_change: Callable[[str | None], None] | None = None,
    ) -> None:
        self.config = config
        self._lock = threading.RLock()
        self._on_change = on_change

        self._sessions: dict[str, _SessionState] = {}
        self._active_session_id: str | None = None

        self._child_to_root: dict[str, str] = {}
        self._child_route_label: dict[str, str] = {}
        self._subagent_route_label: dict[str, str] = {}
        self._alias_to_root: dict[str, str] = {}

        self._window_events: deque[dict[str, Any]] = deque()

        self._log_path = config.resolved_data_dir() / "telemetry.jsonl"
        self._writer = _AsyncJsonlWriter(
            self._log_path, max_bytes=config.max_log_bytes, backups=config.log_backups
        )
        self._hydrate_recent_window()

    def set_change_callback(self, cb: Callable[[str | None], None]) -> None:
        self._on_change = cb

    def flush(self, timeout: float = 2.0) -> None:
        self._writer.flush(timeout=timeout)

    def close(self) -> None:
        self._writer.close()

    def note_alias(self, session_id: str | None, conversation_id: str | None) -> None:
        if not session_id or not conversation_id or str(session_id) == str(conversation_id):
            return
        with self._lock:
            self._alias_to_root[str(session_id)] = str(conversation_id)

    def resolve_root_session(
        self,
        session_id: str | None = None,
        *,
        conversation_id: str | None = None,
        parent_session_id: str | None = None,
    ) -> str:
        with self._lock:
            if conversation_id and session_id and str(conversation_id) != str(session_id):
                self._alias_to_root[str(session_id)] = str(conversation_id)

            sid = str(
                conversation_id
                or parent_session_id
                or session_id
                or self._active_session_id
                or "default"
            )
            seen: set[str] = set()
            while sid not in seen:
                seen.add(sid)
                if sid in self._child_to_root:
                    sid = self._child_to_root[sid]
                elif sid in self._alias_to_root:
                    sid = self._alias_to_root[sid]
                else:
                    break
            return sid

    def on_session_start(
        self,
        session_id: str | None,
        *,
        conversation_id: str | None = None,
    ) -> None:
        if not session_id and not conversation_id:
            return
        with self._lock:
            root = self.resolve_root_session(session_id, conversation_id=conversation_id)
            self._sessions.setdefault(root, _SessionState(session_id=root))
            if not session_id or str(session_id) not in self._child_to_root:
                self._active_session_id = root

    def on_session_reset(
        self,
        session_id: str | None,
        *,
        conversation_id: str | None = None,
    ) -> None:
        if not session_id and not conversation_id:
            return
        with self._lock:
            root = self.resolve_root_session(session_id, conversation_id=conversation_id)
            self._sessions[root] = _SessionState(session_id=root)
        self._notify(root)

    def register_subagent_start(
        self,
        *,
        parent_session_id: str | None,
        conversation_id: str | None = None,
        child_session_id: str | None,
        child_subagent_id: str | None,
        route_label: str | None,
    ) -> None:
        with self._lock:
            root = self.resolve_root_session(
                parent_session_id, conversation_id=conversation_id
            )
            self._sessions.setdefault(root, _SessionState(session_id=root))
            label = str(route_label or "subagent")
            if child_session_id:
                self._child_to_root[str(child_session_id)] = root
                self._child_route_label[str(child_session_id)] = label
            if child_subagent_id:
                self._subagent_route_label[str(child_subagent_id)] = label

    def record_subagent_outcome(
        self,
        *,
        parent_session_id: str | None,
        conversation_id: str | None = None,
        child_session_id: str | None,
        child_subagent_id: str | None,
        route_label: str | None,
        model: str | None,
        ok: bool,
    ) -> None:
        now = time.time()
        with self._lock:
            root = self.resolve_root_session(
                parent_session_id or child_session_id,
                conversation_id=conversation_id,
            )
            state = self._sessions.setdefault(root, _SessionState(session_id=root))
            label = (
                route_label
                or (child_subagent_id and self._subagent_route_label.get(str(child_subagent_id)))
                or (child_session_id and self._child_route_label.get(str(child_session_id)))
                or "subagent"
            )
            model_name = str(model or "unknown")
            if model_name == "unknown":
                # `subagent_stop` carries no model, so this defaulted to "unknown" and created a
                # SECOND route row (`Subagent: scout (unknown)`, 0 tokens) beside the real
                # `subagent:scout:<model>` row that holds the tokens — splitting one child's
                # telemetry across two rows. Recover the model from the route already recorded for
                # this child/label before falling back.
                model_name = (
                    self._recover_route_model(state, label, child_subagent_id, child_session_id)
                    or "unknown"
                )
            route_key = f"subagent:{label}:{model_name}"
            rs = self._get_or_create_route(
                state,
                route_key=route_key,
                label=f"Subagent: {label}",
                model=model_name,
                kind="subagent",
            )
            rs.tasks_total += 1
            if ok:
                rs.tasks_ok += 1
            state.updated_at = now

            ev = {
                "type": "subagent_outcome",
                "ts": now,
                "session_id": root,
                "route_key": route_key,
                "label": rs.label,
                "model": model_name,
                "kind": "subagent",
                "is_primary": rs.is_primary,
                "is_paid": rs.is_paid,
                "ok": bool(ok),
            }
            self._append_event(ev)
        self._notify(root)

    def mark_event(
        self,
        session_id: str | None,
        marker: str,
        *,
        conversation_id: str | None = None,
    ) -> None:
        with self._lock:
            root = self.resolve_root_session(session_id, conversation_id=conversation_id)
            state = self._sessions.setdefault(root, _SessionState(session_id=root))
            state.last_marker = (time.time(), marker)

    def record_api_call(
        self,
        *,
        session_id: str | None = None,
        conversation_id: str | None = None,
        parent_session_id: str | None = None,
        subagent_id: str | None = None,
        model: str | None,
        usage_raw: dict[str, Any] | None,
        kind: str = "orchestrator",
        aux_task: str | None = None,
        route_label: str | None = None,
        is_error: bool = False,
    ) -> None:
        now = time.time()
        usage = normalize_usage(usage_raw)
        model_name = str(model or "unknown")

        with self._lock:
            is_child = bool(
                subagent_id
                or parent_session_id
                or (session_id and str(session_id) in self._child_to_root)
            )
            root = self.resolve_root_session(
                session_id,
                conversation_id=conversation_id,
                parent_session_id=parent_session_id,
            )
            state = self._sessions.setdefault(root, _SessionState(session_id=root))
            if not is_child and (session_id or conversation_id):
                self._active_session_id = root

            if aux_task:
                eff_kind = "auxiliary"
                eff_label = f"Aux: {aux_task}"
                route_key = f"aux:{aux_task}:{model_name}"
            elif is_child or kind == "subagent":
                eff_kind = "subagent"
                sub_lbl = (
                    route_label
                    or (subagent_id and self._subagent_route_label.get(str(subagent_id)))
                    or (session_id and self._child_route_label.get(str(session_id)))
                    or "worker"
                )
                eff_label = f"Subagent: {sub_lbl}"
                route_key = f"subagent:{sub_lbl}:{model_name}"
            else:
                eff_kind = "orchestrator"
                eff_label = "Orchestrator"
                route_key = f"orchestrator:{model_name}"

            rs = self._get_or_create_route(
                state,
                route_key=route_key,
                label=eff_label,
                model=model_name,
                kind=eff_kind,
            )
            rs.calls += 1
            if is_error:
                rs.errors += 1
            rs.in_new += usage.in_new
            rs.cache_read += usage.cache_read
            rs.cache_write += usage.cache_write
            rs.out += usage.out
            rs.reasoning += usage.reasoning
            state.updated_at = now

            if eff_kind != "auxiliary" and not is_error:
                self._check_cache_bust(state, model_name, eff_label, usage, now)

            ev = {
                "type": "api_call",
                "ts": now,
                "session_id": root,
                "route_key": route_key,
                "label": eff_label,
                "model": model_name,
                "kind": eff_kind,
                "is_primary": rs.is_primary,
                "is_paid": rs.is_paid,
                "in_new": usage.in_new,
                "cache_read": usage.cache_read,
                "cache_write": usage.cache_write,
                "out": usage.out,
                "reasoning": usage.reasoning,
                "is_error": is_error,
            }
            self._append_event(ev)

        self._notify(root)

    def record_compaction(
        self, session_id: str | None, *, conversation_id: str | None = None
    ) -> None:
        now = time.time()
        with self._lock:
            root = self.resolve_root_session(session_id, conversation_id=conversation_id)
            state = self._sessions.setdefault(root, _SessionState(session_id=root))
            state.compactions += 1
            state.last_marker = (now, "session:compress")
            self._append_event({"type": "compaction", "ts": now, "session_id": root})
        self._notify(root)

    def record_compaction_deferred(
        self, session_id: str | None, *, conversation_id: str | None = None
    ) -> None:
        now = time.time()
        with self._lock:
            root = self.resolve_root_session(session_id, conversation_id=conversation_id)
            state = self._sessions.setdefault(root, _SessionState(session_id=root))
            state.compactions_deferred += 1
            self._append_event({"type": "compaction_deferred", "ts": now, "session_id": root})
        self._notify(root)

    def record_loop_block(
        self,
        session_id: str | None,
        tool_name: str,
        reason: str,
        *,
        conversation_id: str | None = None,
    ) -> None:
        now = time.time()
        with self._lock:
            root = self.resolve_root_session(session_id, conversation_id=conversation_id)
            state = self._sessions.setdefault(root, _SessionState(session_id=root))
            state.loop_blocks += 1
            self._append_event(
                {
                    "type": "loop_block",
                    "ts": now,
                    "session_id": root,
                    "tool_name": tool_name,
                    "reason": reason,
                }
            )
        self._notify(root)

    def record_escalation(
        self,
        session_id: str | None,
        from_route: str,
        to_route: str,
        *,
        conversation_id: str | None = None,
    ) -> None:
        now = time.time()
        with self._lock:
            root = self.resolve_root_session(session_id, conversation_id=conversation_id)
            state = self._sessions.setdefault(root, _SessionState(session_id=root))
            state.escalations += 1
            state.last_marker = (now, f"escalate:{from_route}->{to_route}")
            self._append_event(
                {
                    "type": "escalation",
                    "ts": now,
                    "session_id": root,
                    "from_route": from_route,
                    "to_route": to_route,
                }
            )
        self._notify(root)

    def reset_session(
        self,
        session_id: str | None = None,
        *,
        conversation_id: str | None = None,
    ) -> None:
        with self._lock:
            root = self.resolve_root_session(session_id, conversation_id=conversation_id)
            self._sessions[root] = _SessionState(session_id=root)
        self._notify(root)

    def snapshot(
        self,
        *,
        session_id: str | None = None,
        conversation_id: str | None = None,
        window: str = "session",
    ) -> dict[str, Any]:
        with self._lock:
            if window == "24h":
                return self._build_window_snapshot()
            root = self.resolve_root_session(session_id, conversation_id=conversation_id)
            state = self._sessions.get(root) or _SessionState(session_id=root)
            return self._format_snapshot(
                window="session",
                session_id=root,
                routes=list(state.routes.values()),
                compactions=state.compactions,
                compactions_deferred=state.compactions_deferred,
                loop_blocks=state.loop_blocks,
                escalations=state.escalations,
                last_cache_bust=state.last_cache_bust,
            )

    def _build_window_snapshot(self) -> dict[str, Any]:
        cutoff = time.time() - self.config.rolling_window_seconds
        self._prune_window(cutoff)

        routes: dict[str, RouteStats] = {}
        compactions = 0
        compactions_deferred = 0
        loop_blocks = 0
        escalations = 0
        last_bust: CacheBustEvent | None = None

        for ev in self._window_events:
            etype = ev.get("type")
            if etype == "api_call":
                rk = ev["route_key"]
                rs = routes.get(rk)
                if rs is None:
                    model_name = str(ev["model"])
                    rs = RouteStats(
                        route_key=rk,
                        label=str(ev["label"]),
                        model=model_name,
                        kind=str(ev["kind"]),
                        is_primary=bool(
                            ev.get("is_primary", self.config.is_primary_model(model_name))
                        ),
                        is_paid=bool(ev.get("is_paid", self.config.is_paid_model(model_name))),
                    )
                    routes[rk] = rs
                rs.calls += 1
                if ev.get("is_error"):
                    rs.errors += 1
                rs.in_new += int(ev.get("in_new", 0))
                rs.cache_read += int(ev.get("cache_read", 0))
                rs.cache_write += int(ev.get("cache_write", 0))
                rs.out += int(ev.get("out", 0))
                rs.reasoning += int(ev.get("reasoning", 0))
            elif etype == "subagent_outcome":
                rk = ev["route_key"]
                rs = routes.get(rk)
                if rs is None:
                    model_name = str(ev["model"])
                    rs = RouteStats(
                        route_key=rk,
                        label=str(ev["label"]),
                        model=model_name,
                        kind="subagent",
                        is_primary=bool(
                            ev.get("is_primary", self.config.is_primary_model(model_name))
                        ),
                        is_paid=bool(ev.get("is_paid", self.config.is_paid_model(model_name))),
                    )
                    routes[rk] = rs
                rs.tasks_total += 1
                if ev.get("ok"):
                    rs.tasks_ok += 1
            elif etype == "compaction":
                compactions += 1
            elif etype == "compaction_deferred":
                compactions_deferred += 1
            elif etype == "loop_block":
                loop_blocks += 1
            elif etype == "escalation":
                escalations += 1
            elif etype == "cache_bust":
                last_bust = CacheBustEvent(
                    ts=float(ev["ts"]),
                    model=str(ev["model"]),
                    route_label=str(ev["route_label"]),
                    prev_cache_read=int(ev["prev_cache_read"]),
                    new_cache_read=int(ev["new_cache_read"]),
                    new_cache_write=int(ev["new_cache_write"]),
                    culprit=str(ev["culprit"]),
                )

        return self._format_snapshot(
            window="24h",
            session_id=self._active_session_id,
            routes=list(routes.values()),
            compactions=compactions,
            compactions_deferred=compactions_deferred,
            loop_blocks=loop_blocks,
            escalations=escalations,
            last_cache_bust=last_bust,
        )

    def _format_snapshot(
        self,
        *,
        window: str,
        session_id: str | None,
        routes: list[RouteStats],
        compactions: int,
        compactions_deferred: int,
        loop_blocks: int,
        escalations: int,
        last_cache_bust: CacheBustEvent | None,
    ) -> dict[str, Any]:
        kind_order = {"orchestrator": 0, "subagent": 1, "auxiliary": 2}
        ordered = sorted(
            routes,
            key=lambda r: (kind_order.get(r.kind, 9), -r.total_tokens, r.label),
        )

        tot_in_new = sum(r.in_new for r in ordered)
        tot_cache_r = sum(r.cache_read for r in ordered)
        tot_cache_w = sum(r.cache_write for r in ordered)
        tot_out = sum(r.out for r in ordered)
        tot_reasoning = sum(r.reasoning for r in ordered)
        total_all = tot_in_new + tot_cache_r + tot_cache_w + tot_out

        non_primary_tokens = sum(r.total_tokens for r in ordered if not r.is_primary)
        non_primary_pct = (
            round((non_primary_tokens / total_all) * 100.0, 1) if total_all > 0 else 0.0
        )

        non_paid_tokens = sum(r.total_tokens for r in ordered if not r.is_paid)
        non_paid_pct = (
            round((non_paid_tokens / total_all) * 100.0, 1) if total_all > 0 else 0.0
        )

        prompt_total = tot_in_new + tot_cache_r + tot_cache_w
        cache_hit_rate = (
            round(tot_cache_r / prompt_total, 4) if prompt_total > 0 else None
        )

        health = "idle"
        health_reason = "No turns recorded yet"
        if total_all > 0:
            if loop_blocks > 0:
                health = "warn"
                health_reason = f"{loop_blocks} loop block(s) triggered"
            elif (
                cache_hit_rate is not None
                and prompt_total >= self.config.cache_bust_min_prev_read
                and cache_hit_rate < self.config.warn_cache_hit_rate
            ):
                health = "warn"
                health_reason = f"Low cache hit rate ({round(cache_hit_rate * 100)}%)"
            else:
                health = "ok"
                health_reason = "Cache warm"

        return {
            "window": window,
            "session_id": session_id,
            "updated_at": time.time(),
            "primary_label": self.config.primary_label,
            "non_primary_pct": non_primary_pct,
            "non_primary_pct_int": int(round(non_primary_pct)),
            "non_paid_pct": non_paid_pct,
            "non_paid_pct_int": int(round(non_paid_pct)),
            "health": health,
            "health_reason": health_reason,
            "totals": {
                "in_new": tot_in_new,
                "cache_read": tot_cache_r,
                "cache_write": tot_cache_w,
                "out": tot_out,
                "reasoning": tot_reasoning,
                "total": total_all,
                "cache_hit_rate": cache_hit_rate,
            },
            "compactions": compactions,
            "compactions_deferred": compactions_deferred,
            "loop_blocks": loop_blocks,
            "escalations": escalations,
            "last_cache_bust": last_cache_bust.to_dict() if last_cache_bust else None,
            "routes": [r.to_dict() for r in ordered],
        }

    def _recover_route_model(
        self,
        state: "_SessionState",
        label: str,
        child_subagent_id: str | None,
        child_session_id: str | None,
    ) -> str | None:
        """Best-effort model for a child, from any route already recorded against it.

        Used by ``record_subagent_outcome`` because ``subagent_stop`` sends no model. Without it
        the outcome created a second ``(unknown)`` route row next to the real one, splitting a
        child's token accounting across two rows.
        """
        prefix = f"subagent:{label}:"
        for key, rs in state.routes.items():
            if key.startswith(prefix) and not key.endswith(":unknown") and rs.model:
                return str(rs.model)
        # Fall back to the label the router recorded for this child, then to any single route.
        for ident in (child_subagent_id, child_session_id):
            if not ident:
                continue
            mapped = self._subagent_route_label.get(str(ident)) or self._child_route_label.get(
                str(ident)
            )
            if mapped:
                for key, rs in state.routes.items():
                    if mapped in key and not key.endswith(":unknown") and rs.model:
                        return str(rs.model)
        return None

    def _get_or_create_route(
        self,
        state: _SessionState,
        *,
        route_key: str,
        label: str,
        model: str,
        kind: str,
    ) -> RouteStats:
        rs = state.routes.get(route_key)
        if rs is None:
            rs = RouteStats(
                route_key=route_key,
                label=label,
                model=model,
                kind=kind,
                is_primary=self.config.is_primary_model(model),
                is_paid=self.config.is_paid_model(model),
            )
            state.routes[route_key] = rs
        return rs

    def _check_cache_bust(
        self,
        state: _SessionState,
        model: str,
        route_label: str,
        usage: TokenUsage,
        now: float,
    ) -> None:
        prev = state.last_model_state.get(model)
        state.last_model_state[model] = (now, usage.cache_read)
        if prev is None:
            return

        prev_ts, prev_read = prev
        if prev_read < self.config.cache_bust_min_prev_read:
            return

        dropped = usage.cache_read <= int(
            prev_read * (1.0 - self.config.cache_bust_drop_ratio)
        )
        rewrote = usage.cache_write >= max(1_000, int(prev_read * 0.25))
        if not (dropped and rewrote):
            return

        culprit = "prefix_mutation"
        if now - prev_ts >= self.config.cache_ttl_seconds:
            culprit = "ttl_expired"
        elif state.last_marker is not None and (now - state.last_marker[0]) <= 30.0:
            culprit = state.last_marker[1]

        bust = CacheBustEvent(
            ts=now,
            model=model,
            route_label=route_label,
            prev_cache_read=prev_read,
            new_cache_read=usage.cache_read,
            new_cache_write=usage.cache_write,
            culprit=culprit,
        )
        state.last_cache_bust = bust
        self._append_event({"type": "cache_bust", **bust.to_dict()})

    def _append_event(self, ev: dict[str, Any]) -> None:
        self._window_events.append(ev)
        self._prune_window(time.time() - self.config.rolling_window_seconds)
        self._writer.write(ev)

    def _prune_window(self, cutoff: float) -> None:
        while self._window_events and float(self._window_events[0].get("ts", 0)) < cutoff:
            self._window_events.popleft()

    def _hydrate_recent_window(self) -> None:
        """Rebuild the rolling window from the active file AND its rotated backups.

        Only the active ``telemetry.jsonl`` used to be read, so after a rotation + restart every
        in-window event sitting in ``.jsonl.1/.2/.3`` was silently lost and ``/tokens 24h``
        undercounted. Backups are read oldest-first so ordering is preserved.
        """
        cutoff = time.time() - self.config.rolling_window_seconds
        sources: list[Path] = []
        for i in range(self.config.log_backups, 0, -1):
            backup = self._log_path.with_suffix(f".jsonl.{i}")
            if backup.exists():
                sources.append(backup)
        if self._log_path.exists():
            sources.append(self._log_path)

        for path in sources:
            try:
                with path.open("r", encoding="utf-8", errors="replace") as fh:
                    for line in fh:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            ev = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        # Validate the SHAPE before touching it. `.get` on a syntactically valid
                        # non-object line (`[]`, `123`, `"x"`) raises AttributeError, which the
                        # except clause below does not cover, so one such line aborted hydration
                        # and took the whole window with it.
                        if not isinstance(ev, dict):
                            continue
                        try:
                            ts = float(ev.get("ts", 0) or 0)
                        except (TypeError, ValueError):
                            # A non-numeric ts cannot be placed in the window; skip this record.
                            continue
                        if ts >= cutoff:
                            self._window_events.append(ev)
            except OSError:
                continue
        # Re-sort so events from several files interleave in timestamp order.
        try:
            self._window_events = deque(
                sorted(self._window_events, key=lambda e: float(e.get("ts", 0) or 0))
            )
        except Exception:
            pass
        self._prune_window(cutoff)

    def _notify(self, session_id: str | None) -> None:
        cb = self._on_change
        if cb is not None:
            try:
                cb(session_id)
            except Exception:
                pass
