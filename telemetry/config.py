"""Typed configuration for integrated orchestration telemetry, cache-aware compaction, and guardrails."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..store import resolve_data_dir


def _matches_model_patterns(model: str | None, patterns: tuple[str, ...] | list[str]) -> bool:
    """Match a model id against patterns on SEGMENT boundaries.

    ``"sol"`` must match ``gpt-6.2-sol`` and ``openai/sol`` but NOT ``upstage/solar-mini4:free``.
    A bare substring test gets that wrong, which silently reclassified a free model as the paid
    primary. Patterns containing ``/`` or ``.`` are matched as plain substrings.
    """
    if not model:
        return False
    low = str(model).lower()
    segments = [s for s in low.replace(":", "/").replace("_", "-").split("/") if s]
    # Also split on '-' and '.' inside each path segment so `gpt-6.2-sol` decomposes.
    parts: list[str] = []
    for seg in segments:
        parts.append(seg)
        parts.extend(p for p in seg.replace(".", "-").split("-") if p)
    for pattern in patterns or ():
        pat = str(pattern).lower().strip()
        if not pat:
            continue
        if "/" in pat or "." in pat:
            if pat in low:
                return True
            continue
        if any(part == pat or part.startswith(pat + "-") or part.endswith("-" + pat) for part in parts):
            return True
        if any(seg == pat for seg in segments):
            return True
    return False


@dataclass(frozen=True)
class TelemetryConfig:
    """Configuration for integrated orchestration telemetry and guardrails."""

    # Must match plugin.yaml `name` and desktop/plugin.js `PLUGIN_ID`.
    plugin_id: str = "orchestrate"

    # Display label and case-insensitive substrings identifying the primary
    # baseline model shown on the status-bar chip (e.g., "74% non-Sol").
    primary_label: str = "Sol"
    primary_model_patterns: tuple[str, ...] = ("sol",)

    # Case-insensitive substrings identifying paid models (e.g. Sol + DeepSeek)
    # so the hover popover also reports % off paid aliases (local/free share).
    paid_model_patterns: tuple[str, ...] = ("sol", "deepseek")

    # Ordered delegation aliases from cheapest -> strongest for task-level escalation.
    # Never includes Sol (Sol stays strictly single-shot via judge_plan / judge_check).
    # flint and swift are NOT rungs. flint is an equal-intelligence ALTERNATIVE to qwen4 (offline
    # fallback / light parallelism), and swift is the same local box. `next_alias` climbs provider-
    # side, so a local failure lands on beam.
    # Failure climbs PROVIDER, not profile. qwen4 and swift are the same box and mutually exclusive
    # (one profile resident at a time), so escalating a failed qwen4 task onto swift would spend the
    # retry on the very hardware that just failed — and, because the rig is busy, the second call
    # 500s on the KV pool. Swift is therefore reachable by CHOOSING it, never by escalating into it.
    # flint is NOT a rung. It is an ALTERNATIVE to qwen4 of the same intelligence class (offline fallback, or light parallelism while Basalt holds its one slot), so promoting a
    # failed task INTO it would just re-run the same class of model on a metered alias.
    escalation_ladder: tuple[str, ...] = ("qwen4", "beam", "deepseek")

    # Cache-aware compaction timing guard (ContextEngine).
    context_engine_name: str = "orchestrate_cache_aware"
    # Window assumed before the host's update_model() supplies the real one. The built-in
    # ContextCompressor resolves an empty model id to its own family default (256k), which would
    # inflate every pre-update ratio and fire hard-ceiling compaction early; the plugin's stack is
    # 1M-context end to end, so that is the assumption until the host says otherwise.
    default_context_length: int = 1_000_000
    cache_ttl_seconds: float = 300.0       # 5 min prompt-cache warmth window
    soft_compact_ratio: float = 0.72       # Defer compaction while cache is warm
    hard_compact_ratio: float = 0.88       # Always compact at/above this ratio

    # Cache-bust detection sensitivity.
    cache_bust_min_prev_read: int = 4_000  # Ignore tiny cold prefixes
    cache_bust_drop_ratio: float = 0.50    # Flag when cache_read drops >= 50%

    # Quality-preserving loop guard (never downgrades orchestrator model).
    loop_guard_enabled: bool = True
    loop_repeat_threshold: int = 3         # Block after 3 identical failing calls
    loop_oscillation_window: int = 6       # Detect A->B->A->B failing ping-pong

    # Task-level-only route escalation (never escalates on single tool failures).
    task_escalation_enabled: bool = True

    # Health dot threshold for the desktop status-bar chip.
    warn_cache_hit_rate: float = 0.40      # Amber dot if hit rate < 40% (once warm)

    # Local JSONL persistence (counters only; never stores prompts/tool payloads).
    data_dir: Path | None = None
    max_log_bytes: int = 10 * 1024 * 1024  # 10 MiB rotation threshold
    log_backups: int = 3
    rolling_window_seconds: float = 86_400.0  # 24h view

    # Minimum interval between live desktop push broadcasts.
    broadcast_min_interval_ms: int = 400
    extra: dict[str, Any] = field(default_factory=dict)

    def resolved_data_dir(self) -> Path:
        if self.data_dir is not None:
            p = Path(self.data_dir).expanduser()
            p.mkdir(parents=True, exist_ok=True)
            return p
        return resolve_data_dir(self.plugin_id)

    def is_primary_model(self, model: str | None) -> bool:
        """Whether a model id is the primary baseline (Sol).

        Matched on id SEGMENTS, not a bare substring: ``"sol" in "upstage/solar-mini4:free"`` is
        true, which made a free third-party model count as the paid primary in every percentage.
        """
        return _matches_model_patterns(model, self.primary_model_patterns)

    def is_paid_model(self, model: str | None) -> bool:
        return _matches_model_patterns(model, self.paid_model_patterns)

    @classmethod
    def from_mapping(
        cls,
        raw: dict[str, Any] | None,
        *,
        plugin_id: str = "orchestrate",
    ) -> "TelemetryConfig":
        raw = raw or {}
        keys = (
            "plugin_id",
            "primary_label",
            "primary_model_patterns",
            "paid_model_patterns",
            "escalation_ladder",
            "context_engine_name",
            "default_context_length",
            "cache_ttl_seconds",
            "soft_compact_ratio",
            "hard_compact_ratio",
            "cache_bust_min_prev_read",
            "cache_bust_drop_ratio",
            "loop_guard_enabled",
            "loop_repeat_threshold",
            "loop_oscillation_window",
            "task_escalation_enabled",
            "warn_cache_hit_rate",
            "data_dir",
            "max_log_bytes",
            "log_backups",
            "rolling_window_seconds",
            "broadcast_min_interval_ms",
        )

        merged: dict[str, Any] = {}
        if isinstance(raw, dict):
            plugins_blk = raw.get("plugins")
            if isinstance(plugins_blk, dict) and isinstance(plugins_blk.get(plugin_id), dict):
                merged.update(plugins_blk[plugin_id])
            delegation = raw.get("delegation")
            if isinstance(delegation, dict):
                backends = delegation.get("backends")
                if isinstance(backends, dict) and isinstance(backends.get(plugin_id), dict):
                    b = backends[plugin_id]
                    if isinstance(b.get("telemetry"), dict):
                        merged.update(b["telemetry"])
                    for k in keys:
                        if k in b:
                            merged[k] = b[k]
            if isinstance(raw.get("telemetry"), dict):
                merged.update(raw["telemetry"])
            for k in keys:
                if k in raw:
                    merged[k] = raw[k]

        def _tuple(key: str, default: tuple[str, ...]) -> tuple[str, ...]:
            val = merged.get(key)
            if isinstance(val, (list, tuple)) and val:
                return tuple(str(x) for x in val)
            return default

        def _coerce(key: str, caster: Any, default: Any, *, minimum: Any = None) -> Any:  # noqa: ANN401
            """Coerce one config value, falling back to ``default`` instead of raising.

            Every coercion used ``caster(merged.get(key, default))`` unguarded, so a malformed
            value raised at ATTACH time — the whole telemetry subsystem failed to load because one
            number was written as "5s" or "auto". Clamping still applies on the success path.
            """
            raw_val = merged.get(key, default)
            try:
                value = caster(raw_val)
            except (TypeError, ValueError):
                value = default
            if minimum is not None:
                try:
                    value = max(minimum, value)
                except TypeError:
                    value = default
            return value

        return cls(
            plugin_id=str(merged.get("plugin_id") or plugin_id),
            primary_label=str(merged.get("primary_label") or cls.primary_label),
            primary_model_patterns=_tuple("primary_model_patterns", cls.primary_model_patterns),
            paid_model_patterns=_tuple("paid_model_patterns", cls.paid_model_patterns),
            escalation_ladder=_tuple("escalation_ladder", cls.escalation_ladder),
            context_engine_name=str(merged.get("context_engine_name") or cls.context_engine_name),
            default_context_length=_coerce(
                "default_context_length", int, cls.default_context_length, minimum=4096
            ),
            cache_ttl_seconds=_coerce("cache_ttl_seconds", float, cls.cache_ttl_seconds),
            soft_compact_ratio=_coerce("soft_compact_ratio", float, cls.soft_compact_ratio),
            hard_compact_ratio=_coerce("hard_compact_ratio", float, cls.hard_compact_ratio),
            cache_bust_min_prev_read=_coerce(
                "cache_bust_min_prev_read", int, cls.cache_bust_min_prev_read
            ),
            cache_bust_drop_ratio=_coerce(
                "cache_bust_drop_ratio", float, cls.cache_bust_drop_ratio
            ),
            loop_guard_enabled=bool(merged.get("loop_guard_enabled", cls.loop_guard_enabled)),
            loop_repeat_threshold=_coerce(
                "loop_repeat_threshold", int, cls.loop_repeat_threshold, minimum=1
            ),
            loop_oscillation_window=_coerce(
                "loop_oscillation_window", int, cls.loop_oscillation_window, minimum=4
            ),
            task_escalation_enabled=bool(
                merged.get("task_escalation_enabled", cls.task_escalation_enabled)
            ),
            warn_cache_hit_rate=_coerce(
                "warn_cache_hit_rate", float, cls.warn_cache_hit_rate
            ),
            data_dir=Path(merged["data_dir"]) if merged.get("data_dir") else None,
            max_log_bytes=_coerce("max_log_bytes", int, cls.max_log_bytes, minimum=65_536),
            log_backups=_coerce("log_backups", int, cls.log_backups, minimum=1),
            rolling_window_seconds=_coerce(
                "rolling_window_seconds", float, cls.rolling_window_seconds, minimum=60.0
            ),
            broadcast_min_interval_ms=max(
                50, int(merged.get("broadcast_min_interval_ms", cls.broadcast_min_interval_ms))
            ),
        )
