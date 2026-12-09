"""Lifecycle hooks (pre_llm_call, pre_tool_call, post_tool_call, subagent_stop) and lane tools."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable

from . import gates, gitstate, planfile, rules
from .health import BasaltHealthMonitor
from .settings import OrchestrateSettings
from .store import OrchestrateStore
from .store_compat import alias_counts as _compat_counts

_SUBAGENT_KEYS = (
    "parent_session_id",
    "is_subagent",
    "subagent",
    "delegate_depth",
    "delegation_depth",
    "parent_task_id",
    "child_session_id",
)

_LANE_ORDER = {"quick": 0, "standard": 1, "high": 2}


def _is_subagent(kwargs: dict[str, Any]) -> bool:
    for key in _SUBAGENT_KEYS:
        val = kwargs.get(key)
        if isinstance(val, bool) and val:
            return True
        if isinstance(val, int) and val > 0:
            return True
        if isinstance(val, str) and val.strip():
            return True
    return False


def _governed_conversation(kwargs: dict[str, Any]) -> str | None:
    """The conversation whose lane/gates govern this tool call.

    A subagent runs in its own conversation, so its calls must be judged against the conversation
    that spawned it — otherwise delegating an edit is a trivial way around the parent's gate.
    Returns None when no trustworthy identity is present, which callers treat as "gated".
    """
    for key in ("parent_session_id", "conversation_id", "session_id"):
        val = kwargs.get(key)
        if isinstance(val, str) and val.strip():
            return val
    return None


def _extract_tool_output(result: Any) -> str:
    if result is None:
        return ""
    if isinstance(result, str):
        stripped = result.strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            try:
                data = json.loads(stripped)
            except Exception:
                data = None
            if isinstance(data, dict):
                for key in ("output", "stdout", "stderr", "message", "result"):
                    val = data.get(key)
                    if isinstance(val, str) and val.strip():
                        return val
                return json.dumps(data)
        return result
    if isinstance(result, dict):
        for key in ("output", "stdout", "stderr", "message", "result"):
            val = result.get(key)
            if isinstance(val, str) and val.strip():
                return val
        return json.dumps(result)
    return str(result)


def _extract_user_message(kwargs: dict[str, Any]) -> str:
    for key in ("user_message", "message", "prompt", "text", "input"):
        val = kwargs.get(key)
        if isinstance(val, str) and val.strip():
            return val
    messages = kwargs.get("messages") or kwargs.get("history")
    if isinstance(messages, list):
        for msg in reversed(messages):
            if isinstance(msg, dict) and msg.get("role") == "user":
                content = msg.get("content")
                if isinstance(content, str):
                    return content
                if isinstance(content, list):
                    parts = [
                        str(p.get("text", ""))
                        for p in content
                        if isinstance(p, dict) and p.get("type") == "text"
                    ]
                    if parts:
                        return " ".join(parts)
                break
    return ""


class OrchestrateRuntime:
    #: Bound on the per-process record of dispatches already written. Big enough for every child of a
    #: long session, small enough that the dict cannot grow without limit in a gateway that lives for
    #: weeks; the ledger, not this set, is the durable record.
    _DISPATCH_START_SEEN_MAX = 512

    def __init__(
        self,
        store: OrchestrateStore,
        get_settings: Callable[[], OrchestrateSettings],
        health: BasaltHealthMonitor | None = None,
        telemetry: Any | None = None,
        ctx: Any | None = None,
        gates: Any | None = None,
    ) -> None:
        self.store = store
        self.get_settings = get_settings
        self.health = health or BasaltHealthMonitor()
        self.telemetry = telemetry
        self.ctx = ctx
        self.gates = gates
        #: Fingerprint of the worktree captured by the PRE-tool hook for the proof command currently
        #: running, so the post-run auto-review can prove the tree did not change DURING the proof.
        #: Holds {conv_id, cmd, cwd, fingerprint, repo_root} or None.
        self._pending_proof: dict[str, Any] | None = None
        #: Child session ids this process already wrote a `dispatch_start` row for. Insertion-ordered
        #: and bounded: one dispatch must produce one start row even when the host fires the hook more
        #: than once (a resumed child) or omits `is_first_turn`, because the accounting's denominator
        #: counts DISPATCHES and a duplicate start would read as a second child.
        self._started_sessions: dict[str, None] = {}

    def _conv_id(self, kwargs: dict[str, Any]) -> str:
        return self.store.resolve_conv_id(
            conversation_id=kwargs.get("conversation_id"),
            session_id=kwargs.get("session_id"),
            parent_session_id=kwargs.get("parent_session_id"),
        )

    def on_pre_llm_call(self, **kwargs: Any) -> dict[str, Any] | None:
        if self.telemetry is not None:
            try:
                self.telemetry.ledger.note_alias(
                    kwargs.get("session_id"), kwargs.get("conversation_id")
                )
            except Exception:
                pass

        if not self.store.is_enabled():
            return None
        if _is_subagent(kwargs):
            # A child's first turn is the DISPATCH beginning. Record it here, from inside the child,
            # because this is the only place the child's own session id exists before it stops —
            # and that id is what `on_subagent_stop` will send. See `_record_dispatch_start`.
            self._record_dispatch_start(kwargs)
            return None

        settings = self.get_settings()
        conv_id = self._conv_id(kwargs)
        conv = self.store.get_conv(conv_id)

        user_msg = _extract_user_message(kwargs)
        matched_risk = None
        if conv.get("lane") != "high":
            matched_risk = rules.detect_high_risk(user_msg, settings.high_risk_patterns)
            if matched_risk:
                conv = self.store.update_conv(
                    conv_id,
                    lane="high",
                    lane_reason=f"auto-raised on keyword '{matched_risk}'",
                    auto_raised=True,
                    # Only the raising turn announces it; the flag used to be written False and
                    # never read, so the notice could repeat on every later turn.
                    auto_raise_announced=True,
                    release_verdict=None,
                    release_fingerprint=None,
                    push_approved_sha=None,
                )
                self.store.append_ledger(
                    "lane_auto_raise",
                    conv_id=conv_id,
                    lane="high",
                    matched=matched_risk,
                )

        basalt_probe = self.health.check(
            settings.basalt_health_url,
            timeout_s=settings.basalt_probe_timeout_s,
            ttl_s=settings.basalt_probe_ttl_s,
        )
        budget = self.store.budget_status(settings.sol_budget_per_day, settings.sol_budget_per_week)
        context = rules.build_turn_context(
            conv=conv,
            budget=budget,
            settings=settings,
            unlocked=self.store.is_conv_unlocked(conv_id),
            basalt_probe=basalt_probe,
            auto_raised_match=matched_risk,
        )
        return {"context": context}

    def on_pre_tool_call(self, **kwargs: Any) -> dict[str, Any] | None:
        # EGRESS/CREDENTIAL GUARD RUNS FIRST, BEFORE the enabled/lane checks. A subagent that is
        # about to POST a provider key out of auth.json must be stopped even when orchestrate mode
        # is off or the conversation is in a low lane. The guard is a command-string deterrent, not
        # a sandbox (see gates.py); its failure must not brick tools, so it fails open on internal
        # errors while the host-level credential isolation remains the durable control.
        _guard_name = str(kwargs.get("tool_name") or kwargs.get("name") or "")
        if gates.is_egress_sensitive_tool(_guard_name):
            _guard_args = kwargs.get("tool_args")
            if _guard_args is None:
                _guard_args = kwargs.get("args") or kwargs.get("arguments") or {}
            try:
                _denial = gates.egress_guard_denial(
                    _guard_name, _guard_args, self.get_settings()
                )
            except Exception:
                _denial = None
            if _denial is not None:
                try:
                    self.store.append_ledger(
                        "block",
                        reason="provider_egress",
                        tool=_guard_name,
                        conv_id=self._conv_id(kwargs),
                    )
                except Exception:
                    pass
                return _denial

        if not self.store.is_enabled():
            return None

        settings = self.get_settings()
        governed = _governed_conversation(kwargs)
        conv_id = self._conv_id(kwargs)
        # Record the worktree fingerprint BEFORE a test/build command runs, so the post-run review can
        # prove the tree did not move while the proof executed.
        #
        # Both snapshots previously ran inside the post-hook, i.e. both AFTER the command finished, so a
        # file edited DURING the test looked identical at both ends and the comparison could never fire.
        # A "before" captured after the fact is not a before. This is the only lifecycle point that
        # actually precedes execution.
        try:
            _pre_name = str(kwargs.get("tool_name") or kwargs.get("name") or "")
            _pre_args = kwargs.get("tool_args")
            if _pre_args is None:
                _pre_args = kwargs.get("args") or kwargs.get("arguments") or {}
            if _pre_name in settings.shell_tools:
                _pre_cmd = rules.extract_command(_pre_args)
                if _pre_cmd and rules.is_test_or_build_command(
                        _pre_cmd, settings.test_command_pattern, settings.shell_wrapper_pattern):
                    _pre_cwd = (str((_pre_args or {}).get("workdir") or "")
                                or str((_pre_args or {}).get("cwd") or "") or None)
                    self._pending_proof = {
                        "conv_id": conv_id,
                        "cmd": _pre_cmd[:200],
                        "cwd": _pre_cwd,
                    }
                    _pre_snap = gitstate.collect_snapshot(
                        _pre_cwd, max_diff_chars=settings.max_diff_chars
                    )
                    self._pending_proof["fingerprint"] = (
                        _pre_snap.fingerprint if _pre_snap is not None else None
                    )
                    self._pending_proof["repo_root"] = (
                        _pre_snap.repo_root if _pre_snap is not None else None
                    )
        except Exception:
            # Never let provenance bookkeeping block a tool call.
            self._pending_proof = None
        # Judge the call against the conversation that GOVERNS it: a subagent's own conversation id
        # would otherwise be gated by its own (typically standard) lane, which is the bypass.
        if governed and governed != conv_id:
            conv_id = str(governed)
        conv = self.store.get_conv(conv_id)

        # No trustworthy identity: refuse anything that could mutate rather than silently gating
        # (or not gating) a shared "default" bucket.
        if governed is None:
            tool_name = str(kwargs.get("tool_name") or kwargs.get("name") or "")
            if tool_name in settings.edit_tools or tool_name in settings.code_tools:
                self.store.append_ledger(
                    "block", reason="no_conversation_identity", tool=tool_name, conv_id=conv_id
                )
                return {
                    "action": "block",
                    "message": (
                        "Blocked by orchestrate: this tool call carries no conversation identity, so "
                        "the high-risk gate cannot tell whose lane governs it. Pass conversation_id/"
                        "session_id, or run /orchestrate unlock."
                    ),
                }

        if conv.get("lane") != "high" or self.store.is_conv_unlocked(conv_id):
            return None

        tool_name = str(kwargs.get("tool_name") or kwargs.get("name") or "")
        tool_args = kwargs.get("tool_args")
        if tool_args is None:
            tool_args = kwargs.get("args") or kwargs.get("arguments") or {}

        # The per-edit plan gate is gone by design: it could not be made sound inside a
        # pre_tool_call hook, and claiming otherwise was worse than not having it. What remains is
        # the release gate below, which binds an approved diff to the commit that is pushed.
        if tool_name in settings.code_tools:
            self.store.append_ledger("block", reason="code_tool", tool=tool_name, conv_id=conv_id)
            return {
                "action": "block",
                "message": (
                    f"Blocked by orchestrate: `{tool_name}` executes arbitrary code, which cannot be "
                    "inspected before it runs. In the high lane use the file tools, then run "
                    "judge_check before committing."
                ),
            }

        # No plan gate and no scope gate: edits are not blocked in this lane. `scope_violation`
        # still exists as a documented no-op for API compatibility, but it can never return a
        # denial, so it is not consulted here.

        if tool_name in settings.shell_tools:
            cmd = rules.extract_command(tool_args)
            if rules.is_commit_or_push(cmd, settings.commit_command_pattern, settings.shell_wrapper_pattern):
                return self._check_release_gate(conv_id, conv, cmd, settings)
            # No read-only shell allowlist: a string check cannot enforce one, so none is claimed.
            # The release gate above is the lane's actual control.

        return None

    def _check_release_gate(
        self,
        conv_id: str,
        conv: dict[str, Any],
        cmd: str,
        settings: OrchestrateSettings,
    ) -> dict[str, Any] | None:
        """Authorize a commit or push against the exact reviewed tree and the exact commit.

        A COMMAND CAN BE BOTH, and both halves must be checked. `git commit -m x && git push` is one
        command string that commits AND pushes; this function used to branch on `is_push` alone, so
        that composite took the push branch and never ran the commit checks — no plan gate, no
        index-vs-worktree divergence check, no fingerprint comparison against the release. An
        unreviewed staged change could be committed and pushed by joining the two commands with
        `&&`. Measured: `is_git_push("git commit -m 'x' && git push")` is True while
        `is_git_commit` is also True.

        So: run the commit checks whenever the command commits, and the push checks whenever it
        pushes. `git push` alone commits nothing and skips the commit half, as before.
        """
        is_push = rules.is_git_push(cmd, settings.shell_wrapper_pattern)
        is_commit = rules.is_git_commit(cmd, settings.shell_wrapper_pattern)
        repo_hint = conv.get("release_repo_path")

        if is_commit:
            problem = self._commit_gate_problem(conv_id, conv, cmd, settings, repo_hint)
            if problem is not None:
                return problem

        if is_push:
            approved_sha = str(conv.get("push_approved_sha") or "")
            if not approved_sha:
                msg = (
                    "Blocked by orchestrate release gate: no committed change has been released. "
                    "Run judge_check(...) on the staged change, commit it, then push."
                )
                self.store.append_ledger(
                    "block", reason="push_not_approved", tool="terminal", command=cmd[:160], conv_id=conv_id
                )
                return {"action": "block", "message": msg}
            problem = rules.push_authorization_problem(cmd, repo_hint, approved_sha)
            if problem:
                self.store.append_ledger(
                    "block",
                    reason="push_not_authorized",
                    tool="terminal",
                    command=cmd[:160],
                    detail=problem,
                    conv_id=conv_id,
                )
                return {"action": "block", "message": f"Blocked by orchestrate release gate: {problem}"}

            # The tree must still be the one that was committed. A file edited between commit and
            # push used to ride an old approval: the push path compared branch SHAs only, so the
            # reviewed content and the pushed content could differ.
            approved_fp = str(conv.get("push_approved_fingerprint") or "")
            if approved_fp:
                _snap_push = gitstate.collect_snapshot(
                    repo_hint, max_diff_chars=settings.max_diff_chars)
                live_fp = _snap_push.fingerprint if _snap_push is not None else ""
                if live_fp and live_fp != approved_fp:
                    msg = (
                        "Blocked by orchestrate release gate: the working tree changed AFTER the "
                        "released commit, so what would be pushed is not what was reviewed. Commit "
                        "the change and release it with judge_check."
                    )
                    self.store.append_ledger(
                        "block", reason="push_tree_changed", tool="terminal",
                        command=cmd[:160], conv_id=conv_id,
                    )
                    self.store.update_conv(conv_id, push_approved_sha=None,
                                           push_approved_fingerprint=None)
                    return {"action": "block", "message": msg}
            return None

        return self._commit_gate_problem(conv_id, conv, cmd, settings, repo_hint)

    def _commit_gate_problem(
        self,
        conv_id: str,
        conv: dict[str, Any],
        cmd: str,
        settings: OrchestrateSettings,
        repo_hint: str | None,
    ) -> dict[str, Any] | None:
        """The COMMIT half of the release gate: nothing here may be skipped by a composite command.

        Every check below answers "is the tree being committed the tree that was reviewed?" A push
        moves an already-blessed commit, so these run only where a command actually commits.
        """
        release_fp = conv.get("release_fingerprint")
        if conv.get("release_verdict") != "release" or not release_fp:
            msg = (
                "Blocked by orchestrate high-risk release gate: call judge_check(...) and obtain "
                "verdict='release' before running git commit or git push. (This gate reads the "
                "terminal command string; a commit launched from a script bypasses it — it is a "
                "workflow control, not a security boundary.)"
            )
            self.store.append_ledger(
                "block", reason="release_gate_missing", tool="terminal", command=cmd[:160], conv_id=conv_id
            )
            return {"action": "block", "message": msg}

        history_problem = gitstate.commit_problem(repo_hint, cmd)
        if history_problem:
            self.store.append_ledger(
                "block", reason="commit_form", tool="terminal", command=cmd[:160], detail=history_problem, conv_id=conv_id
            )
            return {"action": "block", "message": f"Blocked by orchestrate release gate: {history_problem}"}

        # THE PLAN GATE — enforced at the RELEASE, not at every edit.
        #
        # Edits stay free: a pre_tool_call string check cannot soundly police what a write means, and
        # the per-edit plan gate was removed for exactly that reason. What a plan can honestly gate is
        # the moment a change is declared finished — the same moment the release verdict is checked.
        #
        # Enforced on commit and not on push: a push moves a commit whose plan was already approved,
        # and the plan file is part of that commit. Re-judging it here would refuse the release of
        # work the judge already blessed.
        plan_problem = planfile.plan_gate_problem(
            conv,
            cwd=repo_hint or "",
            override=str(getattr(settings, "plan_file", "") or "") or None,
            enabled=bool(getattr(settings, "plan_gate_enabled", True)),
        )
        if plan_problem:
            self.store.append_ledger(
                "block", reason="plan_gate", tool="terminal", command=cmd[:160],
                detail=plan_problem[:300], conv_id=conv_id,
            )
            return {"action": "block", "message": plan_problem}

        # Bind the release to WHAT WILL ACTUALLY BE COMMITTED. The fingerprint compares HEAD to the
        # working tree (which is what makes staging order irrelevant), so on its own it cannot see a
        # staged version that differs from an approved-looking worktree copy. Refuse that case.
        index_problem = gitstate.staged_index_problem(repo_hint or "")
        if index_problem:
            self.store.append_ledger(
                "block", reason="index_worktree_divergence", tool="terminal", command=cmd[:160],
                detail=index_problem, conv_id=conv_id,
            )
            return {"action": "block", "message": f"Blocked by orchestrate release gate: {index_problem}"}

        # THE COMMIT CHECK COMPARES THE SAME QUANTITY THE RELEASE STORED.
        #
        # The release fingerprint now hashes the CAPTURED diff text (see
        # `gitstate.collect_snapshot`), so it describes exactly the bytes the judge read. Comparing it
        # against `compute_diff_fingerprint` — which re-derives a tree hash — would never match and
        # would block every legitimate commit. Re-capturing the snapshot here reuses that one code
        # path, so the comparison is apples to apples and an intervening edit still changes the hash.
        _snap_now = gitstate.collect_snapshot(repo_hint, max_diff_chars=settings.max_diff_chars)
        live_fp = _snap_now.fingerprint if _snap_now is not None else ""
        if not live_fp or live_fp != release_fp:
            self.store.update_conv(conv_id, release_verdict=None, release_fingerprint=None)
            msg = (
                "Blocked by orchestrate release gate: repository contents changed after judge_check "
                "issued its 'release' verdict (diff fingerprint mismatch). Re-run proof and judge_check."
            )
            self.store.append_ledger(
                "block", reason="release_fingerprint_voided", tool="terminal", command=cmd[:160], conv_id=conv_id
            )
            return {"action": "block", "message": msg}

        return None

    def on_post_tool_call(self, **kwargs: Any) -> None:
        if not self.store.is_enabled():
            return

        settings = self.get_settings()
        conv_id = self._conv_id(kwargs)
        tool_name = str(kwargs.get("tool_name") or kwargs.get("name") or "")
        tool_args = kwargs.get("tool_args")
        if tool_args is None:
            tool_args = kwargs.get("args") or kwargs.get("arguments") or {}
        result = kwargs.get("result")

        if tool_name not in settings.shell_tools:
            return

        cmd = rules.extract_command(tool_args)
        exit_code = rules.extract_exit_code(result)

        if rules.is_git_commit(cmd, settings.shell_wrapper_pattern) and exit_code == 0:
            conv = self.store.get_conv(conv_id)
            if conv.get("lane") == "high":
                # Bind the push to the commit that was actually created. Reading HEAD here is what
                # turns "a diff was released" into "this exact commit is pushable".
                repo_hint = conv.get("release_repo_path")
                sha = gitstate.rev_parse_head(repo_hint)
                if sha:
                    # Remember what the tree looked like when it was COMMITTED, so the push can
                    # confirm nothing changed afterwards. Without this, a file edited between commit
                    # and push rode an approval for a tree nobody reviewed — the push path only
                    # compared branch SHAs.
                    _snap_commit = gitstate.collect_snapshot(
                        repo_hint, max_diff_chars=settings.max_diff_chars)
                    committed_fp = _snap_commit.fingerprint if _snap_commit else ""
                    self.store.update_conv(
                        conv_id,
                        committed_after_release=True,
                        push_approved_sha=sha,
                        push_approved_fingerprint=committed_fp,
                        release_verdict=None,
                        release_fingerprint=None,
                    )
                    self.store.append_ledger(
                        "release_committed", conv_id=conv_id, command=cmd[:160], sha=sha[:16]
                    )

        if not rules.is_test_or_build_command(
            cmd, settings.test_command_pattern, settings.shell_wrapper_pattern
        ):
            return

        if exit_code is None:
            return

        conv = self.store.get_conv(conv_id)
        if exit_code == 0:
            if conv.get("consecutive_failures", 0) > 0:
                self.store.update_conv(
                    conv_id,
                    consecutive_failures=0,
                    last_failed_command="",
                    escalated_to_deepseek=False,
                    escalated_to_sol=False,
                )
            # Auto-run the release review at the proof checkpoint. The worktree the command actually ran
            # in is passed through: the reviewer must bind its approval to the tree that PRODUCED the
            # green result, not to a stored path that may name another checkout.
            self.maybe_auto_release(
                conv_id, cmd, _extract_tool_output(result), settings=settings,
                cwd=(str(getattr(result, "cwd", "") or "")
                     or str((tool_args or {}).get("workdir") or "")
                     or str((tool_args or {}).get("cwd") or "") or None),
            )
        else:
            new_fails = int(conv.get("consecutive_failures", 0)) + 1
            esc_ds = new_fails >= settings.local_fail_threshold
            esc_sol = new_fails >= (settings.local_fail_threshold + settings.deepseek_fail_threshold)
            self.store.update_conv(
                conv_id,
                consecutive_failures=new_fails,
                last_failed_command=cmd[:200],
                escalated_to_deepseek=esc_ds,
                escalated_to_sol=esc_sol,
            )
            if new_fails in (
                settings.local_fail_threshold,
                settings.local_fail_threshold + settings.deepseek_fail_threshold,
            ):
                target = "sol_deadlock" if esc_sol else "deepseek_specialist"
                self.store.append_ledger(
                    "escalation",
                    conv_id=conv_id,
                    failures=new_fails,
                    target=target,
                    command=cmd[:160],
                )

    def _gates(self) -> Any:
        if self.gates is not None:
            return self.gates
        if self.ctx is not None:
            from .gates import GateHandlers
            self.gates = GateHandlers(ctx=self.ctx, store=self.store, get_settings=self.get_settings)
            return self.gates
        return None

    def _materiality(self, snap: Any) -> tuple[int, int]:
        import re as _re
        files = 0
        lines = 0
        stat = str(getattr(snap, "diff_stat", "") or "")
        m = _re.search(r"(\d+)\s+files?\s+changed", stat)
        if m:
            files = int(m.group(1))
        m = _re.search(r"(\d+)\s+insertions?\(\+\)", stat)
        if m:
            lines += int(m.group(1))
        m = _re.search(r"(\d+)\s+deletions?\(-\)", stat)
        if m:
            lines += int(m.group(1))
        if files == 0 and lines == 0:
            for line in stat.splitlines():
                if "|" in line:
                    files += 1
                    mm = _re.search(r"\|\s*(\d+)", line)
                    if mm:
                        lines += int(mm.group(1))
        if files == 0:
            status = str(getattr(snap, "status_short", "") or "")
            files = len([ln for ln in status.splitlines() if ln.strip()])
        return files, lines

    def maybe_auto_release(self, *args: Any, **kwargs: Any) -> None:
        self._maybe_auto_release(*args, **kwargs)

    def _maybe_auto_release(self, *args: Any, **kwargs: Any) -> None:
        conv_id = kwargs.get("conv_id") or kwargs.get("conversation_id")
        cmd = kwargs.get("cmd") or kwargs.get("command") or kwargs.get("test_command")
        output = kwargs.get("output") or kwargs.get("test_output")
        settings = kwargs.get("settings")
        cwd = kwargs.get("cwd")
        pre = getattr(self, "_pending_proof", None) or {}
        if args:
            if conv_id is None and len(args) > 0:
                conv_id = args[0]
            if cmd is None and len(args) > 1:
                cmd = args[1]
            if output is None and len(args) > 2:
                output = args[2]
            if settings is None and len(args) > 3:
                settings = args[3]
        if conv_id is None:
            return
        if settings is None:
            try:
                settings = self.get_settings()
            except Exception:
                return
        try:
            if not self.store.is_enabled():
                return
            if not getattr(settings, "auto_review_enabled", True):
                return
            conv = self.store.get_conv(conv_id)
            if conv.get("lane") != "high":
                return
            if self.store.is_conv_unlocked(conv_id):
                return
            gates = self._gates()
            if gates is None or self.ctx is None:
                return
            try:
                from . import gates as _gates_mod
                from .schemas import JUDGE_CHECK_VERDICT_SCHEMA
            except Exception:
                from orchestrate import gates as _gates_mod
                from orchestrate.schemas import JUDGE_CHECK_VERDICT_SCHEMA
            # BIND THE PROOF TO THE CODE IT PROVED.
            #
            # The "before" fingerprint comes from the PRE-tool hook, captured before the command ran. An
            # earlier version took both snapshots here, after completion — so a file edited DURING the
            # test looked identical at both ends and the comparison could never fire. A before captured
            # after the fact is not a before.
            #
            # Rules enforced here:
            #   * the worktree must come from the proof command's own cwd/recorded pre-state, not from
            #     the conversation's stored release_repo_path (that may name another checkout);
            #   * when the pre-state is missing or ambiguous we SKIP rather than guess, because guessing
            #     is what turns a green result elsewhere into an approval here.
            if cwd is None:
                cwd = pre.get("cwd") or pre.get("repo_root")
            if cwd is None or not pre.get("fingerprint") or pre.get("conv_id") != conv_id:
                self.store.append_ledger(
                    "auto_release", conv_id=conv_id, verdict="skipped",
                    reason="no proof provenance for this command",
                )
                return
            start_fp = str(pre["fingerprint"])
            # Consume the pre-state: a stale fingerprint must never authorize a LATER command.
            self._pending_proof = None
            snap = gitstate.collect_snapshot(
                str(pre.get("repo_root") or cwd), max_diff_chars=settings.max_diff_chars
            )
            if snap is None or not snap.has_changes or snap.truncated:
                # A truncated snapshot can never be released (the verdict handler fails closed on it),
                # so reviewing it would spend a judge call to reach a foregone `stop`. Skip instead.
                return
            if snap.fingerprint != start_fp:
                # The tree changed WHILE the proof ran, so the green result describes a different
                # revision than the one that would be approved. Re-prove against the current tree.
                self.store.append_ledger(
                    "auto_release", conv_id=conv_id, verdict="skipped",
                    reason="worktree changed during the proof run",
                    fingerprint=snap.fingerprint[:16],
                )
                return
            if conv.get("release_verdict") == "release" and conv.get("release_fingerprint") == snap.fingerprint:
                return
            files, lines = self._materiality(snap)
            min_files = int(getattr(settings, "auto_review_min_files", 3) or 3)
            min_lines = int(getattr(settings, "auto_review_min_lines", 40) or 40)
            if not (files >= min_files or lines >= min_lines):
                try:
                    self.store.append_ledger(
                        "auto_release",
                        conv_id=conv_id,
                        verdict="skipped",
                        fingerprint=snap.fingerprint[:16],
                        reason="non_material",
                        files=files,
                        lines=lines,
                    )
                except Exception:
                    pass
                return
            reviewed = list(conv.get("auto_reviewed_fingerprints") or [])
            if snap.fingerprint in reviewed:
                return
            goal = conv.get("goal") or conv.get("auto_review_goal")
            if not goal:
                goal = f"automatic release review after a green `{str(cmd or '')[:80]}`"
            test_command = str(cmd or "")
            from .settings import OrchestrateSettings as _OS
            test_output = output or ""
            if len(test_output) > int(getattr(settings, "max_output_chars", 8000) or 8000):
                limit = int(getattr(settings, "max_output_chars", 8000) or 8000)
                test_output = test_output[:limit] + f"\n[... truncated at {limit} chars ...]"
            _CHECK_INSTRUCTIONS = getattr(_gates_mod, "_CHECK_INSTRUCTIONS", "")
            prompt_text = gates._check_prompt(
                snap, goal, test_command, test_output, "", ""
            )
            try:
                outcome = _gates_mod._call_structured_judge(
                    self.ctx,
                    self.store,
                    settings,
                    instructions=_CHECK_INSTRUCTIONS,
                    prompt_text=prompt_text,
                    json_schema=JUDGE_CHECK_VERDICT_SCHEMA,
                    purpose="orchestrate_auto_release",
                )
            except Exception as exc:
                self.store.append_ledger(
                    "auto_review_error", conv_id=conv_id, error=str(exc)
                )
                return
            parsed = outcome.get("parsed") or {}
            # ADVISORY BY DESIGN — auto-review does NOT grant a release.
            #
            # Four consecutive reviews rejected the mechanism that let it self-approve, each time for the
            # same reason: the post-run hook cannot prove the reviewed tree is the one the proof
            # executed against. Interleaved calls in one conversation, a mutable tree, a differing
            # checkout, and a change reverted before completion all defeat it — and no amount of
            # fingerprint comparison fixes that, because the observation happens after execution.
            #
            # So the automation keeps what actually helped and drops the claim it cannot honour. It still
            # spends the judge call and REPORTS the defects (the measured win: 17 of 17 reviews found
            # real problems, surfaced at the checkpoint where they are cheap to fix), but approval
            # continues to come from an explicit `judge_check` whose provenance the agent asserted itself.
            # A release granted on unprovable evidence is worse than no automation.
            verdict, stop_count, summary, review_incomplete = gates._apply_verdict(
                conv_id, snap, parsed, outcome, allow_release=False
            )
            reviewed.append(snap.fingerprint)
            if len(reviewed) > 20:
                reviewed = reviewed[-20:]
            self.store.update_conv(conv_id, auto_reviewed_fingerprints=reviewed)
            self.store.append_ledger(
                "auto_release",
                conv_id=conv_id,
                # The EFFECTIVE outcome, not the judge's raw recommendation. `_apply_verdict` turns a
                # clean verdict into `reviewed_clean` for an advisory caller, and logging the raw
                # `release` would describe a permission the commit hook does not honour — an audit
                # trail that disagrees with the gate is worse than no trail.
                verdict=verdict,
                judge_recommendation=str(parsed.get("verdict") or ""),
                advisory=True,
                fingerprint=snap.fingerprint[:16],
                judge_alias=outcome.get("judge_alias"),
                files=files,
                lines=lines,
                next_step=(
                    "call judge_check to release a commit"
                    if verdict in ("release", "reviewed_clean")
                    else "fix the findings, then call judge_check"
                ),
                reason=(
                    ""
                    if verdict in ("release", "reviewed_clean")
                    else str(parsed.get("blocking_reason") or "")[:200]
                ),
            )
        except Exception as exc:
            try:
                self.store.append_ledger(
                    "auto_review_error", conv_id=conv_id, error=str(exc)
                )
            except Exception:
                pass

    def _record_dispatch_start(self, kwargs: dict[str, Any]) -> None:
        """Write the ONE row that gives a dispatch the same id its stop will carry.

        THE MEASURED DEFECT THIS CLOSES. `route` rows are written by
        `OrchestrateDelegationProvider.route_task` BEFORE any child exists, and the host's route
        payload is `{"goal", "context", "index", **params}` — it carries no per-dispatch id. So
        `dispatch_id` is null on every live route row (measured 2026-12-09: 176 route rows, 0 with
        an id), while `subagent_stop` is keyed by the child's own session id, assigned only at
        spawn. The two sides therefore never wrote a common id, and `dispatch_matches_stop` could
        only subtract lifetime totals — the "75 routed with no stop" and ~113 unattributable stop
        rows the operator saw, neither of which was a pairing and both of which counted in-flight
        children as losses.

        This hook runs INSIDE the child on its first turn: the child's own session id is in
        `session_id`, and that is exactly the value `subagent_stop` sends as `child_session_id`.
        One row per child, keyed so it cannot double-count.

        Best effort by construction: accounting must never fail a turn.
        """
        try:
            session_id = str(kwargs.get("session_id") or "").strip()
            if not session_id:
                return
            # Only the child's FIRST turn begins the dispatch. When the host does not say, the
            # per-process set below still guarantees one row per dispatch.
            if kwargs.get("is_first_turn") is False:
                return
            if session_id in self._started_sessions:
                return
            self.store.append_ledger(
                "dispatch_start",
                dispatch_id=session_id,
                parent_session_id=str(kwargs.get("parent_session_id") or "") or None,
                model=str(kwargs.get("model") or "") or None,
                turn_id=str(kwargs.get("turn_id") or "") or None,
                goal_preview=str(_extract_user_message(kwargs) or "")[:160],
            )
            self._started_sessions[session_id] = None
            while len(self._started_sessions) > self._DISPATCH_START_SEEN_MAX:
                self._started_sessions.pop(next(iter(self._started_sessions)))
        except Exception:
            pass

    def dispatch_accounting(self, *, limit: int = 20000, now: float | None = None) -> dict[str, Any]:
        """Dispatch-to-stop accounting over the ledger on disk, by exact id.

        The implementation lives in `telemetry/dispatch_pairing.py` so the writer, the status
        surface and any dashboard reader cannot disagree about what "accounted for" means. A
        ledger nobody could read reports `judged: False`, never "fine".
        """
        try:
            from .telemetry.dispatch_pairing import pair_dispatches
        except Exception:
            try:
                from orchestrate.telemetry.dispatch_pairing import pair_dispatches
            except Exception:
                return {"ok": False, "judged": False,
                        "detail": "dispatch accounting unavailable: pairing module not importable"}
        try:
            rows = self.store.read_ledger(limit=limit)
        except Exception as exc:
            return {"ok": False, "judged": False, "detail": f"ledger unreadable: {exc}"}
        try:
            return pair_dispatches(rows, now=now)
        except Exception as exc:
            return {"ok": False, "judged": False, "detail": f"pairing failed: {exc}"}

    def on_subagent_stop(self, **kwargs: Any) -> None:
        if not self.store.is_enabled():
            return
        record: dict[str, Any] = {}
        # The host's `subagent_stop` payload uses `child_*` names (child_status, child_role,
        # child_session_id, child_summary) — see agent/subagents/results.py. This hook used to read
        # `status`/`agent_role`/`session_id`, so every outcome was stored with NO status and the tab
        # had nothing to report. Both spellings are read; the child_* one is what actually arrives.
        aliases = {
            "conversation_id": ("conversation_id",),
            "session_id": ("session_id", "child_session_id"),
            "parent_session_id": ("parent_session_id",),
            "task_id": ("task_id",),
            "label": ("label",),
            "route": ("route",),
            "alias": ("alias",),
            "agent_role": ("child_role", "agent_role"),
            "model": ("model",),
            "provider": ("provider",),
            "fallback_activated": ("fallback_activated",),
            "status": ("child_status", "status"),
            "duration_ms": ("duration_ms",),
        }
        for out_key, sources in aliases.items():
            for src in sources:
                if kwargs.get(src) is not None:
                    record[out_key] = kwargs[src]
                    break
        # ONE canonical extractor, shared with the route writer. Keeping a second ordered list here is
        # how the two paths drifted: this one accepted `task_id` while `delegation._usable_id` did not,
        # so a payload carrying `task_id` and a different `child_session_id` persisted two different ids
        # and the reader could never match the pair. Delegating means the lists cannot diverge.
        try:
            from .delegation import _usable_id as _canonical_id
        except Exception:                      # noqa: BLE001 - fall back rather than drop the stop
            from orchestrate.delegation import _usable_id as _canonical_id
        _id = _canonical_id(kwargs)
        if _id:
            record["dispatch_id"] = _id
        self.store.append_ledger("subagent_stop", **record)

    def tool_orchestrate_lane(self, params: dict[str, Any], **kwargs: Any) -> str:
        conv_id = self._conv_id(kwargs)
        target = str(params.get("lane") or "").strip().lower()
        reason = str(params.get("reason") or "").strip()

        if target not in _LANE_ORDER:
            return json.dumps({"ok": False, "error": f"Invalid lane {target!r}. Use quick, standard, or high."})

        conv = self.store.get_conv(conv_id)
        current = conv.get("lane", "standard")

        if current == "high" and target != "high":
            # The unlock is PER CONVERSATION (`is_conv_unlocked`). `is_unlocked()` is a deprecated
            # compatibility shim hard-wired to return False, so reading it here made the documented
            # "unlock, then leave high" flow impossible: the gate could never open.
            if not self.store.is_conv_unlocked(conv_id) and not conv.get("committed_after_release"):
                return json.dumps(
                    {
                        "ok": False,
                        "error": (
                            "Cannot lower lane from 'high' until the change is released and committed, "
                            "or the user runs /orchestrate unlock."
                        ),
                        "lane": current,
                    }
                )

        updates: dict[str, Any] = {"lane": target, "lane_reason": reason or "model_selected"}
        if target == "high" and current != "high":
            updates.update(
                {
                    "plan_verdict": None,
                    "release_verdict": None,
                    "release_fingerprint": None,
                    "committed_after_release": False,
                    "stop_count": 0,
                }
            )
        elif target != "high":
            updates["committed_after_release"] = False

        updated = self.store.update_conv(conv_id, **updates)
        self.store.append_ledger("lane_change", conv_id=conv_id, from_lane=current, to_lane=target, reason=reason)
        return json.dumps({"ok": True, "lane": updated["lane"], "reason": updated["lane_reason"]})

    def tool_orchestrate_plan(self, params: dict[str, Any], **kwargs: Any) -> str:
        """Read and write the project's plan/request ledger.

        APPEND is the operator's explicit rule: a request that arrives mid-work is added as R<n+1>
        and nothing already written is rewritten, so context is never lost to a re-plan. Status moves
        are REFUSED when they would manufacture a claim (TODO -> DONE with no evidence). Writes to
        the plan also make any outstanding plan approval stale by construction — the fingerprint
        moves — so the plan cannot drift away from the verdict that blessed it.
        """
        settings = self.get_settings()
        conv_id = self._conv_id(kwargs)
        action = str(params.get("action") or "show").strip().lower()
        repo = str(params.get("repo_path") or "").strip() or None
        override = str(getattr(settings, "plan_file", "") or "") or None
        if repo is None:
            conv = self.store.get_conv(conv_id)
            repo = str(conv.get("release_repo_path") or "").strip() or None

        try:
            if action == "ensure":
                path = planfile.ensure_plan(repo, override=override)
                # ADOPTION IS RECORDED PER REPOSITORY at creation, not only on the conversation.
                # Otherwise a ledger deleted before its first review — or deleted and re-checked from
                # a fresh conversation — looks like a project that never adopted a plan, and the
                # release gate grants a release over an ungoverned diff.
                try:
                    self.store.note_plan_repo(repo or str(Path(path).parent.parent))
                except Exception:
                    pass
                parsed = planfile.parse_plan(path)
                return json.dumps(
                    {"ok": True, "action": action, "path": str(path),
                     "entries": len(parsed["entries"]), "fingerprint": parsed["fingerprint"][:16]},
                    ensure_ascii=False,
                )

            if action == "append":
                title = str(params.get("title") or "").strip()
                body = str(params.get("body") or "").strip()
                if not title or not body:
                    return json.dumps({"ok": False, "error": "append requires non-empty 'title' and 'body'."})
                path = planfile.ensure_plan(repo, override=override)
                entry_id = planfile.append_request(
                    path, title, body, source=str(params.get("source") or "operator")
                )
                parsed = planfile.parse_plan(path)
                self.store.append_ledger(
                    "plan_append", conv_id=conv_id, entry=entry_id, path=str(path),
                    fingerprint=parsed["fingerprint"][:16],
                )
                return json.dumps(
                    {
                        "ok": True, "action": action, "entry": entry_id, "path": str(path),
                        "entries": len(parsed["entries"]),
                        "fingerprint": parsed["fingerprint"][:16],
                        # An append changes the content, so a previous approval no longer covers it.
                        "plan_approval": "stale — re-run judge_check before committing",
                    },
                    ensure_ascii=False,
                )

            if action == "status":
                entry_id = str(params.get("entry_id") or "").strip()
                want = str(params.get("status") or "").strip()
                evidence = str(params.get("evidence") or "").strip()
                path = planfile.ensure_plan(repo, override=override)
                parsed_before = planfile.parse_plan(path)
                existing = next(
                    (e for e in parsed_before["entries"] if e["id"].upper() == entry_id.upper()), None
                )
                if existing is None:
                    return json.dumps(
                        {"ok": False, "error": f"no entry {entry_id!r} in {path}",
                         "entries": [e["id"] for e in parsed_before["entries"]]}
                    )
                problem = planfile.transition_problem(existing["status"], want)
                if problem is None and want.upper() in planfile.EVIDENCE_REQUIRED and not evidence:
                    problem = (
                        f"moving {entry_id} to DONE requires 'evidence' (a command and its result, or "
                        "the operator's confirmation). A green test suite is not evidence a request shipped."
                    )
                if problem:
                    return json.dumps(
                        {"ok": False, "error": f"refused: {problem}", "entry": entry_id,
                         "current_status": existing["status"], "requested": want.upper()},
                        ensure_ascii=False,
                    )
                moved = planfile.set_status(path, entry_id, want, evidence=evidence or None)
                if not moved:
                    return json.dumps({"ok": False, "error": f"could not update {entry_id} in {path}"})
                parsed_after = planfile.parse_plan(path)
                self.store.append_ledger(
                    "plan_status", conv_id=conv_id, entry=entry_id,
                    was=existing["status"], now=want.upper(), path=str(path),
                )
                return json.dumps(
                    {
                        "ok": True, "action": action, "entry": entry_id,
                        "was": existing["status"], "now": want.upper(),
                        "fingerprint": parsed_after["fingerprint"][:16],
                        "plan_approval": "stale — re-run judge_check before committing",
                    },
                    ensure_ascii=False,
                )

            # default: show
            path = planfile.find_plan(repo, override=override)
            if path is None:
                return json.dumps(
                    {"ok": True, "action": "show", "path": None, "entries": [],
                     "exists": False,
                     "next_step": "call orchestrate_plan(action='ensure') to start a project ledger"}
                )
            parsed = planfile.parse_plan(path)
            conv = self.store.get_conv(conv_id)
            gate = planfile.plan_gate(conv, cwd=repo, override=override,
                                      enabled=bool(getattr(settings, "plan_gate_enabled", True)))
            return json.dumps(
                {"ok": True, "action": "show", "path": str(path),
                 "entries": parsed["entries"], "counts": parsed["counts"],
                 "fingerprint": parsed["fingerprint"][:16],
                 "plan_gate": gate["state"],
                 "plan_approved": bool(gate["ok"])},
                ensure_ascii=False,
            )
        except OSError as exc:
            return json.dumps({"ok": False, "error": f"plan file I/O failed: {exc}"})

    def tool_orchestrate_status(self, params: dict[str, Any], **kwargs: Any) -> str:
        settings = self.get_settings()
        conv_id = self._conv_id(kwargs)
        conv = self.store.get_conv(conv_id)
        budget = self.store.budget_status(settings.sol_budget_per_day, settings.sol_budget_per_week)
        probe = self.health.check(
            settings.basalt_health_url,
            timeout_s=settings.basalt_probe_timeout_s,
            ttl_s=settings.basalt_probe_ttl_s,
        )
        payload: dict[str, Any] = {
            "ok": True,
            "enabled": self.store.is_enabled(),
            # Report THIS conversation's unlock, not the deprecated process-wide shim (always False):
            # `orchestrate_status` told a caller its gates were locked even after it had unlocked.
            "unlocked": self.store.is_conv_unlocked(conv_id),
            "conversation_id": conv_id,
            "lane": conv["lane"],
            "lane_reason": conv["lane_reason"],
            "plan_verdict": conv["plan_verdict"],
            "plan_questions": list(conv.get("plan_questions") or []),
            "release_verdict": conv["release_verdict"],
            "release_fingerprint": (conv["release_fingerprint"] or "")[:16] or None,
            "plan_gate_enabled": bool(getattr(settings, "plan_gate_enabled", True)),
            "plan_approval": {
                "verdict": conv.get("plan_approval_verdict"),
                "fingerprint": (str(conv.get("plan_approval_fingerprint") or ""))[:16] or None,
                "path": conv.get("plan_approval_path"),
                "summary": conv.get("plan_approval_summary") or "",
                "required": bool(conv.get("plan_required")),
            },
            "consecutive_failures": conv["consecutive_failures"],
            "stop_count": conv["stop_count"],
            "max_parallel_subagents": settings.max_parallel_subagents,
            "basalt": {
                "url": probe.url,
                "online": probe.online,
                "status_code": probe.status_code,
                "latency_ms": probe.latency_ms,
                "error": probe.error,
                "context_per_lane": settings.effective_context_length((settings.basalt_alias_names() or [settings.default_alias])[0])[0],
            },
            "sol_budget": budget,
            "alias_dispatches": _compat_counts(self.store),
            # The dispatch/stop accounting, by exact id, with its denominator stated in `detail`.
            # This is the surface that used to be absent: the only numbers a caller could see were
            # lifetime route and stop COUNTS, which is what made "routed with no stop" meaningless.
            "dispatch_accounting": self.dispatch_accounting(),
            "free_alias_monthly_cap": settings.free_alias_monthly_cap,
            "free_alias_cap_overflow": settings.free_alias_cap_overflow,
            "monthly_usage": {
                alias: self.store.quota_status(alias, cap)
                for alias, cap in (settings.free_alias_monthly_cap or {}).items()
            },
        }
        if self.telemetry is not None:
            try:
                snap = self.telemetry.ledger.snapshot(
                    session_id=kwargs.get("session_id"),
                    conversation_id=conv_id,
                    window="session",
                )
                payload["telemetry"] = {
                    "primary_label": snap["primary_label"],
                    "non_primary_pct": snap["non_primary_pct"],
                    "non_paid_pct": snap["non_paid_pct"],
                    "health": snap["health"],
                    "health_reason": snap["health_reason"],
                    "totals": snap["totals"],
                    "compactions": snap["compactions"],
                    "compactions_deferred": snap["compactions_deferred"],
                    "loop_blocks": snap["loop_blocks"],
                    "escalations": snap["escalations"],
                    "last_cache_bust": snap["last_cache_bust"],
                }
            except Exception:
                pass
        return json.dumps(payload, ensure_ascii=False)
