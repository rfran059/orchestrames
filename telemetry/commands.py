"""Formatting and slash command handler for /tokens (CLI, TUI, and gateway safe)."""

from __future__ import annotations

from typing import Any

from .ledger import TelemetryLedger


def fmt_tokens(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}k"
    return str(n)


def format_tokens_markdown(snap: dict[str, Any]) -> str:
    window_title = "Rolling 24h" if snap["window"] == "24h" else "Session"
    primary = snap["primary_label"]
    pct = snap["non_primary_pct_int"]
    free_pct = snap.get("non_paid_pct_int", 0)

    lines = [
        f"**{window_title} Token Spread ({pct}% non-{primary} · {free_pct}% local/free)**",
        "",
        "| Route / Model | In (new) | Cache R | Cache W | Out | Tasks |",
        "| --- | ---: | ---: | ---: | ---: | ---: |",
    ]

    routes = snap.get("routes") or []
    totals = snap["totals"]
    if not routes:
        lines.append("| *(no API calls recorded yet)* | 0 | 0 | 0 | 0 | — |")
    else:
        for r in routes:
            tasks = f"{r['tasks_ok']}/{r['tasks_total']}" if r["tasks_total"] else "—"
            lines.append(
                f"| {r['label']} (`{r['model']}`) "
                f"| {fmt_tokens(r['in_new'])} "
                f"| {fmt_tokens(r['cache_read'])} "
                f"| {fmt_tokens(r['cache_write'])} "
                f"| {fmt_tokens(r['out'])} "
                f"| {tasks} |"
            )
        lines.append(
            f"| **Total** "
            f"| **{fmt_tokens(totals['in_new'])}** "
            f"| **{fmt_tokens(totals['cache_read'])}** "
            f"| **{fmt_tokens(totals['cache_write'])}** "
            f"| **{fmt_tokens(totals['out'])}** "
            f"| — |"
        )

    hit = (
        f"{round(totals['cache_hit_rate'] * 100)}%"
        if totals["cache_hit_rate"] is not None
        else "—"
    )
    bust = snap.get("last_cache_bust")
    bust_str = f"`{bust['culprit']}` on `{bust['model']}`" if bust else "none"

    lines.extend(
        [
            "",
            (
                f"Cache hit: **{hit}** · "
                f"Compactions: **{snap['compactions']}** (deferred: {snap['compactions_deferred']}) · "
                f"Loop blocks: **{snap['loop_blocks']}** · "
                f"Escalations: **{snap['escalations']}** · "
                f"Last cache bust: {bust_str}"
            ),
        ]
    )
    return "\n".join(lines)


def handle_tokens_command(
    ledger: TelemetryLedger,
    args: str = "",
    *,
    session_id: str | None = None,
    conversation_id: str | None = None,
) -> str:
    arg = (args or "").strip().lower()
    if arg == "reset":
        ledger.reset_session(session_id=session_id, conversation_id=conversation_id)
        return "Reset orchestration token telemetry counters for the current session."
    window = "24h" if arg in {"24h", "day", "daily"} else "session"
    snap = ledger.snapshot(
        session_id=session_id, conversation_id=conversation_id, window=window
    )
    return format_tokens_markdown(snap)


def register_token_command(ctx: Any, ledger: TelemetryLedger) -> None:
    if not hasattr(ctx, "register_command"):
        return

    def handle_tokens(raw_args: str = "", **kwargs: Any) -> str:
        return handle_tokens_command(
            ledger,
            raw_args,
            session_id=kwargs.get("session_id") or kwargs.get("session_key"),
            conversation_id=kwargs.get("conversation_id"),
        )

    try:
        ctx.register_command(
            "tokens",
            handle_tokens,
            description="Show orchestration token spread, cache health, and route breakdown.",
            args_hint="[session|24h|reset]",
        )
    except TypeError:
        ctx.register_command(
            "tokens",
            handle_tokens,
            description="Show orchestration token spread, cache health, and route breakdown (`/tokens [session|24h|reset]`).",
        )
