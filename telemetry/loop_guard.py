"""Quality-preserving tool-loop & oscillation blocker (never downgrades orchestrator quality)."""

from __future__ import annotations

import hashlib
import json
import threading
from collections import deque
from dataclasses import dataclass
from typing import Any

from .config import TelemetryConfig
from .ledger import TelemetryLedger


@dataclass(frozen=True)
class _ToolEvent:
    signature: str
    tool_name: str
    failed: bool
    error_key: str


class ToolLoopGuard:
    """Blocks stuck repeated failing tool calls and A->B->A->B failure oscillations."""

    def __init__(self, config: TelemetryConfig, ledger: TelemetryLedger) -> None:
        self._config = config
        self._ledger = ledger
        self._lock = threading.RLock()
        self._history: dict[str, deque[_ToolEvent]] = {}
        self._pending_sig: dict[str, tuple[str, str]] = {}

    @staticmethod
    def _scope_key(
        conversation_id: str | None,
        session_id: str | None,
        subagent_id: str | None,
    ) -> str:
        root = conversation_id or session_id or "default"
        return f"{root}::{subagent_id or 'main'}"

    @staticmethod
    def _signature(tool_name: str, args: Any) -> str:
        try:
            canonical = json.dumps(args or {}, sort_keys=True, default=str)
        except Exception:
            canonical = repr(args)
        digest = hashlib.sha256(f"{tool_name}:{canonical}".encode("utf-8")).hexdigest()[:16]
        return f"{tool_name}:{digest}"

    @staticmethod
    def _is_failure(
        status: Any, error_type: Any, error_message: Any, result: Any
    ) -> tuple[bool, str]:
        st = str(status or "").lower()
        if st in {"error", "failed", "timeout", "exception"}:
            return True, f"{error_type or st}:{str(error_message or '')[:80]}"
        if error_type or error_message:
            return True, f"{error_type or 'error'}:{str(error_message or '')[:80]}"
        if isinstance(result, dict):
            for key in ("exit_code", "returncode", "return_code", "exitCode"):
                if isinstance(result.get(key), (int, float)) and int(result[key]) != 0:
                    return True, f"exit_code:{int(result[key])}"
            if result.get("ok") is False or result.get("status") in ("error", "failed"):
                return True, str(result.get("error") or result.get("status") or "failed")[:80]
        if isinstance(result, str):
            stripped = result.lstrip()
            if stripped.startswith("{") and stripped.endswith("}"):
                try:
                    parsed = json.loads(stripped)
                    if isinstance(parsed, dict):
                        for key in ("exit_code", "returncode", "return_code", "exitCode"):
                            if isinstance(parsed.get(key), (int, float)) and int(parsed[key]) != 0:
                                return True, f"exit_code:{int(parsed[key])}"
                        if parsed.get("ok") is False or parsed.get("status") in ("error", "failed"):
                            return True, str(parsed.get("error") or "failed")[:80]
                except Exception:
                    pass
            head = stripped[:160].lower()
            if head.startswith(("error:", "traceback (most recent call last)", '{"error"')):
                return True, head[:80]
        return False, ""

    def on_pre_tool_call(self, **kwargs: Any) -> dict[str, Any] | None:
        if not self._config.loop_guard_enabled:
            return None
        tool_name = str(kwargs.get("tool_name") or kwargs.get("name") or "")
        if not tool_name:
            return None

        conv_id = kwargs.get("conversation_id")
        session_id = kwargs.get("session_id")
        subagent_id = kwargs.get("subagent_id") or kwargs.get("child_subagent_id")
        scope = self._scope_key(conv_id, session_id, subagent_id)
        tool_args = kwargs.get("tool_args")
        if tool_args is None:
            tool_args = kwargs.get("args") or kwargs.get("arguments") or {}

        sig = self._signature(tool_name, tool_args)
        tool_call_id = str(kwargs.get("tool_call_id") or f"{scope}:{sig}")

        with self._lock:
            self._pending_sig[tool_call_id] = (scope, sig)
            hist = self._history.get(scope)
            if not hist:
                return None

            reason = self._detect_loop(hist, sig)
            if reason is None:
                return None

            hist.clear()

        self._ledger.record_loop_block(
            session_id, tool_name, reason, conversation_id=conv_id
        )
        return {
            "action": "block",
            "message": (
                f"[Orchestrate LoopGuard] Blocked `{tool_name}` ({reason}). "
                "Stop retrying identical failing arguments: inspect the prior error, "
                "adjust parameters, or switch to an alternative approach."
            ),
        }

    def on_post_tool_call(self, **kwargs: Any) -> None:
        if not self._config.loop_guard_enabled:
            return
        tool_name = str(kwargs.get("tool_name") or kwargs.get("name") or "")
        conv_id = kwargs.get("conversation_id")
        session_id = kwargs.get("session_id")
        subagent_id = kwargs.get("subagent_id") or kwargs.get("child_subagent_id")
        tool_call_id = str(kwargs.get("tool_call_id") or "")

        status = kwargs.get("status")
        if str(status or "").lower() == "blocked":
            with self._lock:
                self._pending_sig.pop(tool_call_id, None)
            return

        failed, err_key = self._is_failure(
            status,
            kwargs.get("error_type"),
            kwargs.get("error_message"),
            kwargs.get("result"),
        )

        with self._lock:
            pending = self._pending_sig.pop(tool_call_id, None)
            if pending is not None:
                scope, sig = pending
            else:
                scope = self._scope_key(conv_id, session_id, subagent_id)
                tool_args = kwargs.get("tool_args")
                if tool_args is None:
                    tool_args = kwargs.get("args") or kwargs.get("arguments") or {}
                sig = self._signature(tool_name, tool_args)

            maxlen = max(
                self._config.loop_repeat_threshold + 2,
                self._config.loop_oscillation_window + 2,
            )
            hist = self._history.setdefault(scope, deque(maxlen=maxlen))
            if not failed:
                hist.clear()
                return
            hist.append(
                _ToolEvent(
                    signature=sig,
                    tool_name=tool_name,
                    failed=True,
                    error_key=err_key,
                )
            )

    def clear_session(self, session_id: str | None) -> None:
        if not session_id:
            return
        prefix = f"{session_id}::"
        with self._lock:
            for key in [k for k in self._history if k.startswith(prefix)]:
                self._history.pop(key, None)

    def _detect_loop(self, hist: deque[_ToolEvent], next_sig: str) -> str | None:
        thresh = self._config.loop_repeat_threshold
        if thresh > 0 and len(hist) >= thresh:
            tail = list(hist)[-thresh:]
            if all(ev.failed and ev.signature == next_sig for ev in tail):
                return f"identical failing call repeated {thresh}x"

        win = self._config.loop_oscillation_window
        if win >= 4 and len(hist) >= 4:
            recent = list(hist)[-4:]
            if all(ev.failed for ev in recent):
                a, b, a2, b2 = (ev.signature for ev in recent)
                if a != b and a == a2 and b == b2 and next_sig == a:
                    return (
                        f"oscillating failure cycle "
                        f"({recent[0].tool_name} <-> {recent[1].tool_name})"
                    )

        return None
