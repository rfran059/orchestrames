"""Typed configuration for integrated orchestration telemetry, cache-aware compaction, and guardrails."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..store import resolve_data_dir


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
    # so the hover popover also reports % off paid tiers (local/free share).
    paid_model_patterns: tuple[str, ...] = ("sol", "deepseek")

    # Ordered delegation tiers from cheapest -> strongest for task-level escalation.
    # Never includes Sol (Sol stays strictly single-shot via sol_plan / sol_check).
    escalation_ladder: tuple[str, ...] = ("local", "flint", "beam", "deepseek")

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
        if not model:
            return False
        low = model.lower()
        return any(pat.lower() in low for pat in self.primary_model_patterns)

    def is_paid_model(self, model: str | None) -> bool:
        if not model:
            return False
        low = model.lower()
        return any(pat.lower() in low for pat in self.paid_model_patterns)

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

        return cls(
            plugin_id=str(merged.get("plugin_id") or plugin_id),
            primary_label=str(merged.get("primary_label") or cls.primary_label),
            primary_model_patterns=_tuple("primary_model_patterns", cls.primary_model_patterns),
            paid_model_patterns=_tuple("paid_model_patterns", cls.paid_model_patterns),
            escalation_ladder=_tuple("escalation_ladder", cls.escalation_ladder),
            context_engine_name=str(merged.get("context_engine_name") or cls.context_engine_name),
            default_context_length=max(
                4096, int(merged.get("default_context_length", cls.default_context_length))
            ),
            cache_ttl_seconds=float(merged.get("cache_ttl_seconds", cls.cache_ttl_seconds)),
            soft_compact_ratio=float(merged.get("soft_compact_ratio", cls.soft_compact_ratio)),
            hard_compact_ratio=float(merged.get("hard_compact_ratio", cls.hard_compact_ratio)),
            cache_bust_min_prev_read=int(
                merged.get("cache_bust_min_prev_read", cls.cache_bust_min_prev_read)
            ),
            cache_bust_drop_ratio=float(
                merged.get("cache_bust_drop_ratio", cls.cache_bust_drop_ratio)
            ),
            loop_guard_enabled=bool(merged.get("loop_guard_enabled", cls.loop_guard_enabled)),
            loop_repeat_threshold=max(
                1, int(merged.get("loop_repeat_threshold", cls.loop_repeat_threshold))
            ),
            loop_oscillation_window=max(
                4, int(merged.get("loop_oscillation_window", cls.loop_oscillation_window))
            ),
            task_escalation_enabled=bool(
                merged.get("task_escalation_enabled", cls.task_escalation_enabled)
            ),
            warn_cache_hit_rate=float(
                merged.get("warn_cache_hit_rate", cls.warn_cache_hit_rate)
            ),
            data_dir=Path(merged["data_dir"]) if merged.get("data_dir") else None,
            max_log_bytes=max(65_536, int(merged.get("max_log_bytes", cls.max_log_bytes))),
            log_backups=max(1, int(merged.get("log_backups", cls.log_backups))),
            rolling_window_seconds=max(
                60.0, float(merged.get("rolling_window_seconds", cls.rolling_window_seconds))
            ),
            broadcast_min_interval_ms=max(
                50, int(merged.get("broadcast_min_interval_ms", cls.broadcast_min_interval_ms))
            ),
        )
