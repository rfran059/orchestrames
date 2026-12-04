"""Compact turn-context rules, risk detection, and command/exit-code parsing."""

from __future__ import annotations

import json
import re
from typing import Any

from .health import ProbeResult
from .settings import OrchestrateSettings


def detect_high_risk(user_text: str, patterns: list[str]) -> str | None:
    if not user_text:
        return None
    for pat in patterns:
        try:
            m = re.search(pat, user_text, flags=re.IGNORECASE)
        except re.error:
            continue
        if m:
            return m.group(0)
    return None


def extract_command(tool_args: Any) -> str:
    if isinstance(tool_args, str):
        return tool_args
    if isinstance(tool_args, dict):
        for key in ("command", "cmd", "script", "input"):
            val = tool_args.get(key)
            if isinstance(val, str) and val.strip():
                return val
    return ""


def is_commit_or_push(command: str, pattern: str) -> bool:
    if not command:
        return False
    return bool(re.search(pattern, command))


def is_git_commit(command: str) -> bool:
    if not command:
        return False
    return bool(
        re.search(
            r"(?i)(?:^|[;&|]\s*|\$\()git(?:\.exe)?"
            r'(?:\s+(?:-[Cc]\s+(?:"[^"]+"|\'[^\']+\'|\S+)|--git-dir(?:=|\s+)\S+|--work-tree(?:=|\s+)\S+|--no-pager))*'
            r"\s+commit\b",
            command,
        )
    )


def is_test_or_build_command(command: str, pattern: str) -> bool:
    if not command:
        return False
    return bool(re.search(pattern, command))


def extract_exit_code(result: Any) -> int | None:
    data = result
    if isinstance(result, str):
        stripped = result.strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            try:
                data = json.loads(stripped)
            except Exception:
                data = result

    if isinstance(data, dict):
        for key in ("exit_code", "returncode", "return_code", "exitCode", "code"):
            if key in data and isinstance(data[key], (int, float)):
                return int(data[key])
        if data.get("status") in ("error", "failed"):
            return 1
        if data.get("status") in ("ok", "success"):
            return 0
        text_blob = " ".join(
            str(data.get(k, "")) for k in ("output", "stdout", "stderr", "message", "error")
        )
    else:
        text_blob = str(result or "")

    for pat in (
        r"(?i)exit(?:\s+code|\s+status)?\s*[:=]\s*(-?\d+)",
        r"(?i)returned\s+non-zero\s+exit\s+status\s+(-?\d+)",
        r"(?i)returncode\s*[:=]\s*(-?\d+)",
    ):
        m = re.search(pat, text_blob)
        if m:
            try:
                return int(m.group(1))
            except ValueError:
                pass
    return None


def build_turn_context(
    conv: dict[str, Any],
    budget: dict[str, Any],
    settings: OrchestrateSettings,
    unlocked: bool,
    basalt_probe: ProbeResult | None = None,
    auto_raised_match: str | None = None,
) -> str:
    lane = conv.get("lane", "standard")
    plan_ok = bool(conv.get("plan_approved"))
    release_ok = conv.get("release_verdict") == "release"
    fails = int(conv.get("consecutive_failures", 0))
    stops = int(conv.get("stop_count", 0))
    cap = settings.max_parallel_subagents

    basalt_online = True if basalt_probe is None else basalt_probe.online
    if basalt_online:
        local_line = (
            f"Local Basalt: ONLINE ({cap} parallel x {settings.local_context_window} ctx, free) — "
            "reserve `scout`/`worker` strictly for read-only research & explicitly mapped edits (no heavy thinking)."
        )
    else:
        local_line = (
            f"Local Basalt: OFFLINE ({settings.basalt_health_url} not responding) — "
            f"skip local; fan out up to {cap} parallel subagents on free Flint (`coder`/`worker`, 262k) "
            "and Beam (`thinker`/`scout`, 1M). Any `local` route auto-reroutes to Beam/Flint."
        )

    lines: list[str] = [
        "[orchestrate mode ON]",
        (
            f"Lane: {lane} | Plan gate: {'APPROVED' if plan_ok else 'PENDING'} | "
            f"Release gate: {'RELEASED' if release_ok else 'PENDING'} | "
            f"Gates: {'UNLOCKED' if unlocked else 'ENFORCED'} | "
            f"Sol: {budget.get('summary') or 'uncapped'}"
        ),
        local_line,
        (
            f"Ladder (<= {cap} parallel subagents): "
            "local (scout/worker: research & mapped edits, 65k) -> "
            "flint (coder: multi-turn coding/tests/lint/simple bugs, 262k, free) -> "
            "beam (thinker: moderate debug/multi-file refactor/synthesis, 1M, free) -> "
            "deepseek (you + specialist/reviewer: hard thinking/vision/escalation, 1M) -> "
            "sol (single-shot sol_plan/sol_check only, 1.05M)."
        ),
        (
            "IMAGES: flint and beam are text-only and cannot accept images. Any delegated task "
            "that carries images (screenshots, diagrams, photos) must set vision_required=true; "
            "it then runs on deepseek (or local Basalt when DeepSeek is unavailable). Inspect an "
            "image yourself with vision_analyze and pass the findings as text when that is cheaper."
        ),
        (
            "Lanes: quick (do directly) | standard (scout/worker -> coder/thinker -> proof -> DeepSeek reviewer) | "
            "high (sol_plan gate=plan BEFORE edits -> build/specialist -> proof -> DeepSeek reviewer -> sol_check BEFORE git commit/push)."
        ),
        (
            "ASKING THE USER: you hold the project picture, so when a decision is genuinely the user's "
            "— a product requirement, a destructive/irreversible step, a security tradeoff, scope or "
            "cost, or two reasonable paths with different blast radius — ask them directly with the "
            "clarify tool instead of guessing or deferring to Sol. Agents below you cannot ask "
            "(children have no clarify), so their open questions surface in their results: relay those "
            "to the user too, with the context they lack. One clarify call, grouped questions, then "
            "wait — do not proceed on an assumption you flagged as load-bearing."
        ),
    ]

    if auto_raised_match:
        lines.append(
            f"AUTO-RAISED lane to HIGH (matched '{auto_raised_match}'). "
            "Tell the user in one line; they can run /orchestrate unlock if this was a false alarm."
        )

    if lane == "high" and not unlocked:
        plan_verdict = str(conv.get("plan_verdict") or "")
        questions = [str(q) for q in (conv.get("plan_questions") or []) if str(q).strip()]
        if not plan_ok and plan_verdict == "ask_user":
            # Sol asked for a human decision. Relay the questions verbatim and stop: these are
            # product/security tradeoffs the orchestrator must not decide on the user's behalf.
            lines.append(
                "STOP — SOL ASKED YOU A QUESTION. Do not continue the plan and do not edit files. "
                "Ask the user these questions verbatim (use the clarify tool, one call), then wait:"
            )
            for i, q in enumerate(questions, 1):
                lines.append(f"  {i}. {q}")
            if not questions:
                lines.append("  (Sol returned ask_user with no questions; ask the user what to clarify.)")
            lines.append(
                "After the user answers, revise the plan with their answers and call sol_plan again."
            )
        elif not plan_ok:
            lines.append("ACTION REQUIRED: File edits are BLOCKED until sol_plan(gate='plan') returns verdict='run'.")
        elif not release_ok:
            lines.append("GATE ACTIVE: git commit / git push are BLOCKED until sol_check returns verdict='release'.")
        else:
            lines.append("RELEASE VERDICT READY: Commit now; any file edit voids the fingerprint and re-blocks commits.")

    if stops >= 2:
        lines.append(
            f"STOP LIMIT: sol_check returned 'stop' {stops} times on this change. Ask the user before another cycle."
        )

    if fails >= settings.local_fail_threshold + settings.deepseek_fail_threshold:
        lines.append(
            f"DEADLOCK ESCALATION ({fails} consecutive test/build failures): "
            "Call sol_plan(gate='deadlock') with the failing command, exact output, and attempts so far."
        )
    elif fails >= settings.local_fail_threshold:
        lines.append(
            f"ESCALATION ({fails} consecutive test/build failures): "
            "Stop retrying on local/Flint/Beam; delegate to agent_role=specialist (tier=deepseek) with exact error output and prior attempts."
        )

    lines.append("Load skill 'orchestrate:orchestrate' via skill_view if you need the full playbook and brief format.")
    return "\n".join(lines)
