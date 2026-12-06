"""Single-shot GPT 6.2 Sol plan/deadlock and release gates with budget & DeepSeek fallback."""

from __future__ import annotations

import json
from typing import Any, Callable

from . import gitstate
from .schemas import SOL_CHECK_VERDICT_SCHEMA, SOL_PLAN_VERDICT_SCHEMA
from .settings import OrchestrateSettings
from .store import OrchestrateStore

_PLAN_INSTRUCTIONS = """You are the high-stakes engineering judge for a software task.
You cannot edit files and this is a single-shot review. Be concise, concrete, and ruthless about real risks.
Severity levels:
- A: data loss, security flaw, broken invariant, irreversible migration error, or critical bug (blocks approval)
- B: significant correctness, edge-case, rollback, or concurrency issue (blocks approval)
- C: minor improvement or style note (does not block)

For gate='plan':
- Return verdict='run' if no A/B findings remain and the plan is safe to execute.
- Return verdict='change' if A/B findings require revising the plan first.
- Return verdict='ask_user' if a product requirement, destructive choice, or security tradeoff needs human confirmation.

For gate='deadlock':
- Diagnose the root cause of the repeated failures and give a concrete recovery plan.
- Return verdict='run' with the recovery plan if clear, 'change' if the approach must pivot, or 'ask_user' if external input is needed.
"""

_CHECK_INSTRUCTIONS = """You are the final release judge for a high-risk change.
You cannot edit files and this is a single-shot gate. Inspect the diff, test output, and reviewer report carefully.
Severity levels:
- A: critical defect, data/security vulnerability, missing migration safety, unverified claim (MUST stop)
- B: material bug, unhandled error path, incomplete test coverage for risky logic (MUST stop)
- C: minor polish note (does not block release)

Return verdict='release' ONLY if there are zero A or B findings and the proof output supports the change.
Otherwise return verdict='stop' with concrete, actionable findings and a concise blocking_reason.
"""


def next_stop_count(conv: dict[str, Any], fingerprint: str) -> tuple[int, dict[str, int]]:
    """Consecutive 'stop' verdicts for THIS change, plus the map to persist.

    The limit is advertised as "on this change", so it has to be keyed by change. A
    conversation-lifetime counter only reset on a release verdict, which meant that after eleven
    unrelated stops in a long session every later verdict looked like it was thrashing one change
    and the number could never fall however much honest work was done.
    """
    prev = dict(conv.get("stop_count_by_change") or {})
    prev_fp = str(conv.get("release_fingerprint") or "")
    count = int(prev.get(fingerprint, 0)) + 1
    counts = {fingerprint: count}
    if prev and prev_fp != fingerprint:
        # Keep the last finished change's count alongside this one, not the whole history.
        for key, value in prev.items():
            if key != fingerprint:
                counts[key] = value
                break
    return count, counts


def _truncate(text: str | None, limit: int) -> str:
    s = str(text or "")
    if len(s) <= limit:
        return s
    return s[:limit] + f"\n[... truncated at {limit} chars ...]"


def _answered_by(model: str | None, patterns: list[str] | tuple[str, ...]) -> bool:
    """Whether a response model id is one of the configured Sol ids.

    The auxiliary ladder answers on the main provider when the requested one is exhausted, so the
    response model — not the request — is what proves which judge actually ruled. Matching is on
    model-id SEGMENTS rather than a bare substring: the old ``"sol"`` pattern also matched
    ``upstage/solar-mini4:free``, so a SolarMini verdict was reported as a genuine Sol ruling.
    """
    if not model:
        return False
    low = str(model).lower()
    segments = [s for s in low.replace(":", "/").replace("_", "-").split("/") if s]
    for pattern in patterns or ():
        pat = str(pattern).lower().strip()
        if not pat:
            continue
        if "/" in pat or "." in pat:
            if pat in low:
                return True
            continue
        if any(seg == pat or seg.startswith(pat + "-") or seg.endswith("-" + pat) for seg in segments):
            return True
    return False


def _call_structured_judge(
    ctx: Any,
    store: OrchestrateStore,
    settings: OrchestrateSettings,
    *,
    instructions: str,
    prompt_text: str,
    json_schema: dict[str, Any],
    purpose: str,
) -> dict[str, Any]:
    budget = store.budget_status(settings.sol_budget_per_day, settings.sol_budget_per_week)
    use_sol = bool(budget["allowed"])
    fallback_reason = "" if use_sol else "sol_budget_exhausted"

    if use_sol:
        try:
            res = ctx.llm.complete_structured(
                instructions=instructions,
                input=[{"type": "text", "text": prompt_text}],
                json_schema=json_schema,
                task=settings.sol_task,
                purpose=purpose,
            )
            model = getattr(res, "model", None)
            provider = getattr(res, "provider", None)
            # The auxiliary ladder silently falls back to the main provider when Sol is rate
            # limited (HTTP 429 on a used-up plan). A call that never reached Sol must not be
            # reported as a Sol verdict: the gate's whole value is knowing which judge ruled.
            if not _answered_by(model, settings.sol_model_patterns):
                return {
                    "parsed": res.parsed,
                    "model": model,
                    "provider": provider,
                    "usage": getattr(res, "usage", None),
                    "judge_tier": "fallback_quota",
                    "fallback_used": True,
                    "fallback_reason": (
                        f"sol_unavailable: {settings.sol_task} answered by {provider or '?'}"
                        f"/{model or '?'} instead of Sol"
                    ),
                }
            # Spend is billed only once Sol is proven to have answered; the old code counted here
            # unconditionally, inflating the counters for every quota fallback.
            store.record_sol_spend(1)
            return {
                "parsed": res.parsed,
                "model": model,
                "provider": provider,
                "usage": getattr(res, "usage", None),
                "judge_tier": "sol",
                "fallback_used": False,
                "fallback_reason": "",
            }
        except Exception as exc:
            fallback_reason = f"sol_call_failed: {type(exc).__name__}: {exc}"

    try:
        res = ctx.llm.complete_structured(
            instructions=instructions,
            input=[{"type": "text", "text": prompt_text}],
            json_schema=json_schema,
            task=settings.fallback_task,
            purpose=f"{purpose}_fallback",
        )
        return {
            "parsed": res.parsed,
            "model": getattr(res, "model", None),
            "provider": getattr(res, "provider", None),
            "usage": getattr(res, "usage", None),
            "judge_tier": "fallback_deepseek",
            "fallback_used": True,
            "fallback_reason": fallback_reason,
        }
    except Exception as exc:
        raise RuntimeError(
            f"Both Sol ({fallback_reason}) and the fallback judge ({settings.fallback_task}) failed: {exc}"
        ) from exc


class GateHandlers:
    def __init__(
        self,
        ctx: Any,
        store: OrchestrateStore,
        get_settings: Callable[[], OrchestrateSettings],
    ) -> None:
        self.ctx = ctx
        self.store = store
        self.get_settings = get_settings

    def sol_plan(self, params: dict[str, Any], **kwargs: Any) -> str:
        settings = self.get_settings()
        conv_id = self.store.resolve_conv_id(
            conversation_id=kwargs.get("conversation_id"),
            session_id=kwargs.get("session_id"),
            parent_session_id=kwargs.get("parent_session_id"),
        )
        gate = str(params.get("gate") or "plan")
        goal = str(params.get("goal") or "").strip()
        plan = str(params.get("plan") or "").strip()
        files = params.get("files") or []
        risks = str(params.get("risks") or "").strip()
        excerpts = _truncate(params.get("excerpts"), settings.max_diff_chars)

        if not goal or not plan:
            return json.dumps({"ok": False, "error": "sol_plan requires non-empty 'goal' and 'plan'."})

        prompt_parts = [
            f"Gate: {gate}",
            f"Goal: {goal}",
            f"Plan / Attempts:\n{plan}",
        ]
        if files:
            prompt_parts.append("Files:\n" + "\n".join(f"- {f}" for f in files))
        if risks:
            prompt_parts.append(f"Risks:\n{risks}")
        if excerpts:
            prompt_parts.append(f"Excerpts / Evidence:\n{excerpts}")

        try:
            outcome = _call_structured_judge(
                self.ctx,
                self.store,
                settings,
                instructions=_PLAN_INSTRUCTIONS,
                prompt_text="\n\n".join(prompt_parts),
                json_schema=SOL_PLAN_VERDICT_SCHEMA,
                purpose=f"orchestrate_sol_{gate}",
            )
        except Exception as exc:
            self.store.append_ledger("gate_error", gate=f"sol_{gate}", conv_id=conv_id, error=str(exc))
            return json.dumps({"ok": False, "error": str(exc)})

        parsed = outcome["parsed"] or {}
        verdict = str(parsed.get("verdict") or "change").lower()
        summary = str(parsed.get("summary") or "")

        if gate == "plan":
            self.store.update_conv(
                conv_id,
                plan_verdict=verdict,
                plan_summary=summary,
                plan_questions=list(parsed.get("questions") or []),
                # Recorded for diagnostics only: nothing reads plan_scope_files, and the per-edit
                # plan gate was removed because a pre_tool_call hook cannot enforce one soundly.
                plan_scope_files=[str(f) for f in (files or [])],
                release_verdict=None,
                release_fingerprint=None,
            )
        else:
            self.store.update_conv(conv_id, escalated_to_sol=True)

        budget_after = self.store.budget_status(settings.sol_budget_per_day, settings.sol_budget_per_week)
        self.store.append_ledger(
            "gate",
            gate=f"sol_{gate}",
            conv_id=conv_id,
            verdict=verdict,
            summary=summary[:1200],
            findings=[{
                "severity": f.get("severity"),
                "file": f.get("file"),
                "issue": str(f.get("issue") or "")[:400],
                "fix": str(f.get("fix") or "")[:400],
            } for f in (parsed.get("findings") or [])][:12],
            judge_tier=outcome["judge_tier"],
            fallback_used=outcome["fallback_used"],
            fallback_reason=outcome["fallback_reason"],
            model=outcome["model"],
            provider=outcome["provider"],
        )

        return json.dumps(
            {
                "ok": True,
                "gate": gate,
                "verdict": verdict,
                "summary": summary,
                "findings": parsed.get("findings", []),
                "questions": parsed.get("questions", []),
                "approved_scope": parsed.get("approved_scope", ""),
                "edits_unblocked": (gate == "plan" and verdict == "run"),
                "judge_tier": outcome["judge_tier"],
                "fallback_used": outcome["fallback_used"],
                "fallback_reason": outcome["fallback_reason"],
                "sol_unavailable": outcome["judge_tier"] != "sol",
                "model": outcome["model"],
                "provider": outcome["provider"],
                "budget": {
                    "remaining_today": budget_after["remaining_today"],
                    "remaining_week": budget_after["remaining_week"],
                },
            },
            ensure_ascii=False,
        )

    def sol_check(self, params: dict[str, Any], **kwargs: Any) -> str:
        settings = self.get_settings()
        conv_id = self.store.resolve_conv_id(
            conversation_id=kwargs.get("conversation_id"),
            session_id=kwargs.get("session_id"),
            parent_session_id=kwargs.get("parent_session_id"),
        )
        goal = str(params.get("goal") or "").strip()
        test_command = str(params.get("test_command") or "").strip()
        test_output = _truncate(params.get("test_output"), settings.max_output_chars)
        reviewer_report = _truncate(params.get("reviewer_report"), settings.max_output_chars)
        notes = str(params.get("notes") or "").strip()
        repo_arg = params.get("repo_path")

        snap = gitstate.collect_snapshot(repo_arg, max_diff_chars=settings.max_diff_chars)
        if snap is None:
            return json.dumps(
                {
                    "ok": False,
                    "error": (
                        f"Could not locate a git repository at {repo_arg or gitstate.resolve_cwd()}. "
                        "Pass repo_path pointing to the repository root."
                    ),
                }
            )
        if not snap.has_changes:
            return json.dumps(
                {
                    "ok": False,
                    "error": "No uncommitted git changes found to review. Make and test your changes before calling sol_check.",
                    "repo_root": snap.repo_root,
                }
            )

        prompt_parts = [
            f"Repository: {snap.repo_root} (HEAD: {snap.head})",
            f"Diff fingerprint: {snap.fingerprint[:16]}",
            f"Goal: {goal}",
            f"Proof command: {test_command}",
            f"Proof output:\n{test_output}",
        ]
        if reviewer_report:
            prompt_parts.append(f"DeepSeek Reviewer Report:\n{reviewer_report}")
        if notes:
            prompt_parts.append(f"Notes:\n{notes}")
        prompt_parts.append(f"Git Status:\n{snap.status_short}")
        if snap.diff_stat:
            prompt_parts.append(f"Diff Stat:\n{snap.diff_stat}")
        prompt_parts.append(f"Diff:\n{snap.diff_text}")

        try:
            outcome = _call_structured_judge(
                self.ctx,
                self.store,
                settings,
                instructions=_CHECK_INSTRUCTIONS,
                prompt_text="\n\n".join(prompt_parts),
                json_schema=SOL_CHECK_VERDICT_SCHEMA,
                purpose="orchestrate_sol_check",
            )
        except Exception as exc:
            self.store.append_ledger("gate_error", gate="sol_check", conv_id=conv_id, error=str(exc))
            return json.dumps({"ok": False, "error": str(exc)})

        parsed = outcome["parsed"] or {}
        verdict = str(parsed.get("verdict") or "stop").lower()
        summary = str(parsed.get("summary") or "")
        conv = self.store.get_conv(conv_id)

        if verdict == "release":
            self.store.update_conv(
                conv_id,
                release_verdict="release",
                release_fingerprint=snap.fingerprint,
                release_repo_path=snap.repo_root,
                committed_after_release=False,
                stop_count=0,
                stop_count_by_change={},
            )
            stop_count = 0
        else:
            stop_count, new_counts = next_stop_count(conv, snap.fingerprint)
            self.store.update_conv(
                conv_id,
                release_verdict="stop",
                release_fingerprint=None,
                release_repo_path=snap.repo_root,
                stop_count=stop_count,
                stop_count_by_change=new_counts,
            )

        budget_after = self.store.budget_status(settings.sol_budget_per_day, settings.sol_budget_per_week)
        self.store.append_ledger(
            "gate",
            gate="sol_check",
            conv_id=conv_id,
            verdict=verdict,
            # The verdict alone is not actionable. A "stop" with no reason forces a re-run just to
            # learn why, and the panel can only ever show a red badge. Keep the prose and a compact
            # form of the findings — this is the only record of what the judge objected to.
            summary=summary[:1200],
            findings=[{
                "severity": f.get("severity"),
                "file": f.get("file"),
                "issue": str(f.get("issue") or "")[:400],
                "fix": str(f.get("fix") or "")[:400],
            } for f in (parsed.get("findings") or [])][:12],
            blocking_reason=str(parsed.get("blocking_reason") or "")[:600],
            stop_count=stop_count,
            fingerprint=snap.fingerprint[:16],
            diff_truncated=snap.truncated,
            judge_tier=outcome["judge_tier"],
            fallback_used=outcome["fallback_used"],
            fallback_reason=outcome["fallback_reason"],
            model=outcome["model"],
            provider=outcome["provider"],
        )

        resp: dict[str, Any] = {
            "ok": True,
            "verdict": verdict,
            "summary": summary,
            "findings": parsed.get("findings", []),
            "blocking_reason": parsed.get("blocking_reason", ""),
            "fingerprint": snap.fingerprint[:16],
            "repo_root": snap.repo_root,
            "diff_truncated": snap.truncated,
            "commit_unblocked": verdict == "release",
            "stop_count": stop_count,
            "judge_tier": outcome["judge_tier"],
            "fallback_used": outcome["fallback_used"],
            "fallback_reason": outcome["fallback_reason"],
            "sol_unavailable": outcome["judge_tier"] != "sol",
            "model": outcome["model"],
            "provider": outcome["provider"],
            "budget": {
                "remaining_today": budget_after["remaining_today"],
                "remaining_week": budget_after["remaining_week"],
            },
        }
        if stop_count >= 2:
            resp["ask_user_required"] = (
                "sol_check returned 'stop' twice on this change. Escalate to the user before retrying."
            )
        return json.dumps(resp, ensure_ascii=False)
