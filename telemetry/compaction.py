"""Cache-aware ContextEngine wrapping Hermes's built-in ContextCompressor.

NOTE ON A PRIVATE IMPORT: this module imports ``agent.context_compressor.ContextCompressor``
and ``agent.context_engine.ContextEngine`` from Hermes core. There is no public plugin API for
registering a compaction engine that wraps the built-in one, so this is the seam it needs.
The import is wrapped in a try/except with a pass-through fallback below: if a future Hermes
release moves or renames these, the plugin keeps working and compaction simply reverts to
Hermes's built-in policy instead of crashing. Do not remove that guard.
"""

from __future__ import annotations

import time
from typing import Any

from .config import TelemetryConfig
from .ledger import TelemetryLedger

try:
    from agent.context_compressor import ContextCompressor  # type: ignore
    from agent.context_engine import ContextEngine  # type: ignore
except Exception:

    class ContextEngine:  # type: ignore
        @property
        def name(self) -> str:
            raise NotImplementedError

    class ContextCompressor:  # type: ignore
        def __init__(self, model: str = "", **kwargs: Any) -> None:
            self.model = model
            self.compression_count = 0
            self.protect_first_n = 3
            self.protect_last_n = 6
            self.context_length = 1_000_000

        def update_model(self, *args: Any, **kwargs: Any) -> None:
            return None

        def update_from_response(self, *args: Any, **kwargs: Any) -> None:
            return None

        def should_compress(self, prompt_tokens: int | None = None) -> bool:
            if not prompt_tokens or not self.context_length:
                return False
            return (prompt_tokens / float(self.context_length)) >= 0.72

        def compress(
            self,
            messages: list[dict[str, Any]],
            current_tokens: int | None = None,
            **kwargs: Any,
        ) -> list[dict[str, Any]]:
            self.compression_count += 1
            return list(messages)


#: Inner-compressor policy fields copied into a per-agent clone. The host's compressor owns no
#: locks or threads of its own (the ledger does), so a fresh instance configured from these is
#: equivalent and avoids deep-copying uncopyable state.
_CLONE_ATTRS = (
    "model",
    "base_url",
    "api_key",
    "provider",
    "api_mode",
    "protect_first_n",
    "protect_last_n",
    "tail_mode",
    "min_tail_user_messages",
    "summary_model",
    "abort_on_summary_failure",
    "proactive_prune_tokens",
    "proactive_prune_min_result_chars",
    "proactive_prune_min_reclaim_tokens",
)


def _make_inner() -> Any:
    """Construct the wrapped compressor.

    ``ContextCompressor.__init__`` takes a required positional ``model``. The host always calls
    ``update_model(model=..., context_length=...)`` before the engine is used, so an empty
    placeholder keeps construction non-blocking.
    """
    try:
        return ContextCompressor(model="", quiet_mode=True)
    except TypeError:
        return ContextCompressor()


def _apply_default_window(engine: "CacheAwareContextEngine") -> None:
    """Give the inner compressor the configured default window until the host supplies the real one.

    An empty model id makes the built-in compressor fall back to its own family default (256k), so
    ratios computed before the host's ``update_model()`` would read several times too high and fire
    hard-ceiling compaction immediately.
    """
    target = engine._config.default_context_length
    # The host always sets a real model id via update_model() before the engine is used; an empty
    # model means "not configured yet", whatever window the inner compressor guessed for itself.
    if target and not (getattr(engine._inner, "model", "") or ""):
        try:
            engine._inner.update_model(model="", context_length=target)
        except Exception:
            engine._inner.context_length = target


class CacheAwareContextEngine(ContextEngine):
    """Wraps Hermes's ContextCompressor to avoid mid-TTL cache-busting compactions."""

    def __init__(
        self,
        config: TelemetryConfig,
        ledger: TelemetryLedger,
        inner: Any | None = None,
        clock: Any | None = None,
        active_check: Any | None = None,
    ) -> None:
        self._config = config
        self._ledger = ledger
        self._inner = inner if inner is not None else _make_inner()
        self._clock = clock or time.time
        self._active_check = active_check
        self._session_id: str | None = None
        self._last_response_ts: float = 0.0
        self._last_cache_read: int = 0
        self._last_prompt_tokens: int = 0
        _apply_default_window(self)

    def _orchestration_active(self) -> bool:
        """False when orchestrate mode is off, so compaction behaves exactly like stock Hermes.

        The deferral policy below is only a win during large orchestrated sessions; when the user
        is working straight-up on one model there is no reason for a plugin to alter when Hermes
        compacts. A missing check (standalone use, tests) means "active".
        """
        if self._active_check is None:
            return True
        try:
            return bool(self._active_check())
        except Exception:
            return True

    @property
    def name(self) -> str:
        return self._config.context_engine_name

    # -- token/model state delegated to the inner compressor -------------------
    # ``ContextEngine`` declares these as CLASS attributes (0 / 0.75 / 3 / 6). Without overriding
    # them, reads on the wrapper return those zeros and the host's preflight, /context readout and
    # usage accounting all see a zero-length window even though the inner compressor is configured.
    @property
    def context_length(self) -> int:
        return int(getattr(self._inner, "context_length", 0) or 0)

    @context_length.setter
    def context_length(self, value: int) -> None:
        self._inner.context_length = value

    @property
    def threshold_tokens(self) -> int:
        return int(getattr(self._inner, "threshold_tokens", 0) or 0)

    @threshold_tokens.setter
    def threshold_tokens(self, value: int) -> None:
        self._inner.threshold_tokens = value

    @property
    def threshold_percent(self) -> float:
        return float(getattr(self._inner, "threshold_percent", 0.75))

    @threshold_percent.setter
    def threshold_percent(self, value: float) -> None:
        self._inner.threshold_percent = value

    @property
    def last_prompt_tokens(self) -> int:
        return int(getattr(self._inner, "last_prompt_tokens", 0) or 0)

    @last_prompt_tokens.setter
    def last_prompt_tokens(self, value: int) -> None:
        self._inner.last_prompt_tokens = value

    @property
    def last_completion_tokens(self) -> int:
        return int(getattr(self._inner, "last_completion_tokens", 0) or 0)

    @last_completion_tokens.setter
    def last_completion_tokens(self, value: int) -> None:
        self._inner.last_completion_tokens = value

    @property
    def last_total_tokens(self) -> int:
        return int(getattr(self._inner, "last_total_tokens", 0) or 0)

    @last_total_tokens.setter
    def last_total_tokens(self, value: int) -> None:
        self._inner.last_total_tokens = value

    @property
    def compression_count(self) -> int:
        return int(getattr(self._inner, "compression_count", 0) or 0)

    @compression_count.setter
    def compression_count(self, value: int) -> None:
        self._inner.compression_count = value

    @property
    def protect_first_n(self) -> int:
        return int(getattr(self._inner, "protect_first_n", 3) or 3)

    @protect_first_n.setter
    def protect_first_n(self, value: int) -> None:
        self._inner.protect_first_n = value

    @property
    def protect_last_n(self) -> int:
        return int(getattr(self._inner, "protect_last_n", 6) or 6)

    @protect_last_n.setter
    def protect_last_n(self, value: int) -> None:
        self._inner.protect_last_n = value

    @property
    def model_thresholds(self) -> dict[str, float]:
        return getattr(self._inner, "model_thresholds", {}) or {}

    @model_thresholds.setter
    def model_thresholds(self, value: dict[str, float]) -> None:
        self._inner.model_thresholds = value

    @property
    def emit_automatic_compaction_status(self) -> bool:
        return bool(getattr(self._inner, "emit_automatic_compaction_status", True))

    @emit_automatic_compaction_status.setter
    def emit_automatic_compaction_status(self, value: bool) -> None:
        self._inner.emit_automatic_compaction_status = value

    # -- lifecycle -------------------------------------------------------------
    def on_session_start(self, session_id: str | None = None, **kwargs: Any) -> None:
        self._session_id = session_id
        self._last_response_ts = 0.0
        self._last_cache_read = 0
        self._last_prompt_tokens = 0
        if hasattr(self._inner, "on_session_start"):
            self._inner.on_session_start(session_id=session_id, **kwargs)

    def on_session_end(
        self, session_id: str | None = None, messages: Any = None, **kwargs: Any
    ) -> None:
        # The host calls this positionally: on_session_end(session_id, messages).
        if hasattr(self._inner, "on_session_end"):
            self._inner.on_session_end(
                session_id, messages if messages is not None else [], **kwargs
            )

    def clone_for_agent(self) -> "CacheAwareContextEngine":
        """Per-agent engine: a fresh inner compressor, never a deep-copied one.

        ``copy.deepcopy(self)`` cannot pickle the ledger's RLock or its writer thread, so the base
        implementation made the host log a copy failure and fall back to the built-in compressor —
        silently disabling this engine for every agent.
        """
        inner = _make_inner()
        for attr in _CLONE_ATTRS:
            if hasattr(self._inner, attr):
                try:
                    setattr(inner, attr, getattr(self._inner, attr))
                except Exception:
                    pass
        if hasattr(self._inner, "max_tokens"):
            try:
                inner.max_tokens = self._inner.max_tokens
            except Exception:
                pass
        context_length = self.context_length
        if context_length:
            try:
                inner.update_model(
                    model=getattr(self._inner, "model", "") or "",
                    context_length=context_length,
                    base_url=getattr(self._inner, "base_url", "") or "",
                    api_key=getattr(self._inner, "api_key", "") or "",
                    provider=getattr(self._inner, "provider", "") or "",
                    api_mode=getattr(self._inner, "api_mode", "") or "",
                )
            except Exception:
                inner.context_length = context_length
        return CacheAwareContextEngine(
            self._config,
            self._ledger,
            inner=inner,
            clock=self._clock,
            active_check=self._active_check,
        )

    def update_model(self, *args: Any, **kwargs: Any) -> Any:
        return self._inner.update_model(*args, **kwargs)

    def update_from_response(self, *args: Any, **kwargs: Any) -> Any:
        self._last_response_ts = float(self._clock())
        usage = kwargs.get("usage")
        if usage is None and args and isinstance(args[0], dict):
            usage = args[0]

        if isinstance(usage, dict):
            details = usage.get("prompt_tokens_details") or {}
            if not isinstance(details, dict):
                details = {}
            self._last_cache_read = int(
                usage.get("cache_read_input_tokens")
                or usage.get("cache_read_tokens")
                or usage.get("prompt_cache_hit_tokens")
                or usage.get("cached_tokens")
                or details.get("cached_tokens")
                or 0
            )
            self._last_prompt_tokens = int(
                usage.get("prompt_tokens") or usage.get("input_tokens") or 0
            )
        else:
            cache_read = kwargs.get("cache_read_tokens") or kwargs.get("cached_tokens")
            if cache_read is not None:
                self._last_cache_read = int(cache_read)
            prompt_tokens = kwargs.get("prompt_tokens")
            if prompt_tokens is not None:
                self._last_prompt_tokens = int(prompt_tokens)

        return self._inner.update_from_response(*args, **kwargs)

    def _context_ratio(self, prompt_tokens: int | None) -> float | None:
        tokens = prompt_tokens if prompt_tokens is not None else self._last_prompt_tokens
        ctx_len = (
            getattr(self._inner, "context_length", None)
            or getattr(self._inner, "max_context_tokens", None)
            or 0
        )
        if not tokens or not ctx_len:
            return None
        return float(tokens) / float(ctx_len)

    def _is_cache_warm(self) -> bool:
        if self._last_response_ts <= 0 or self._last_cache_read <= 0:
            return False
        age = float(self._clock()) - self._last_response_ts
        return age < self._config.cache_ttl_seconds

    def should_compress_info(
        self, prompt_tokens: int | None = None
    ) -> tuple[bool, str | None]:
        # Orchestrate mode off: defer entirely to Hermes's own policy, unchanged.
        if not self._orchestration_active():
            return bool(self._inner.should_compress(prompt_tokens)), None

        ratio = self._context_ratio(prompt_tokens)

        if ratio is not None and ratio >= self._config.hard_compact_ratio:
            return True, f"hard_ceiling ({ratio:.0%})"

        inner_should = bool(self._inner.should_compress(prompt_tokens))
        if not inner_should and ratio is not None and ratio >= self._config.soft_compact_ratio:
            inner_should = True
        if not inner_should:
            return False, None

        if self._is_cache_warm():
            self._ledger.record_compaction_deferred(self._session_id)
            return False, "deferred: warm prompt cache"

        return True, "soft_ceiling_cold_cache"

    def should_compress(self, prompt_tokens: int | None = None) -> bool:
        should, _ = self.should_compress_info(prompt_tokens)
        return should

    def compress(
        self,
        messages: list[dict[str, Any]],
        current_tokens: int | None = None,
        **kwargs: Any,
    ) -> list[dict[str, Any]]:
        self._ledger.record_compaction(self._session_id)
        return self._inner.compress(messages, current_tokens=current_tokens, **kwargs)

    def prune_tool_results_only(self, *args: Any, **kwargs: Any) -> Any:
        """Delegate the cheap preflight prune so the inner trigger policy still applies."""
        fn = getattr(self._inner, "prune_tool_results_only", None)
        if callable(fn):
            return fn(*args, **kwargs)
        messages = args[0] if args else kwargs.get("messages", [])
        return messages, 0

    def prune_old_tool_results(self, *args: Any, **kwargs: Any) -> Any:
        if hasattr(self._inner, "prune_old_tool_results"):
            return self._inner.prune_old_tool_results(*args, **kwargs)
        messages = args[0] if args else kwargs.get("messages", [])
        return messages, 0

    def should_compress_preflight(self, *args: Any, **kwargs: Any) -> bool:
        fn = getattr(self._inner, "should_compress_preflight", None)
        if callable(fn):
            return bool(fn(*args, **kwargs))
        return False

    def should_defer_preflight_to_real_usage(self, *args: Any, **kwargs: Any) -> bool:
        fn = getattr(self._inner, "should_defer_preflight_to_real_usage", None)
        if callable(fn):
            return bool(fn(*args, **kwargs))
        return False

    def has_content_to_compress(self, messages: list[dict[str, Any]]) -> bool:
        fn = getattr(self._inner, "has_content_to_compress", None)
        if callable(fn):
            return bool(fn(messages))
        return True

    def select_context(self, *args: Any, **kwargs: Any) -> Any:
        if hasattr(self._inner, "select_context"):
            return self._inner.select_context(*args, **kwargs)
        return None

    def __getattr__(self, item: str) -> Any:
        # `self._inner` is itself resolved through __getattr__, so looking it up before it exists
        # recurses until Python gives up. `copy.copy(engine)` (the base clone path the host falls
        # back to) hit exactly that and raised RecursionError.
        if item == "_inner":
            raise AttributeError(item)
        return getattr(self._inner, item)
