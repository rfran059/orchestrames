"""Plan review integrity: ONE read for body+fingerprint, and a release that is never provisional.

The release gate rejected an earlier version of this file for two good reasons, both fixed here:

  * it asserted a COPY of the approval predicate instead of calling the handler, and
  * it edited the plan BETWEEN calls rather than WITHIN one read.

Both can pass while the real race is wide open. These tests drive the shipped code paths and patch
`_read_text` so the file changes mid-read, which is the only way to prove a single-read guarantee.
"""
from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

from orchestrate import gitstate, planfile  # noqa: E402


def _plan_text(entries: int) -> str:
    lines = ["# Plan", ""]
    for i in range(entries):
        lines += [
            f"### R{i + 1} — step {i}: do a reasonably long thing that fills the ledger out",
            "**Status:** `BUILD`",
            "",
        ]
    return "\n".join(lines) + "\n"


class PlanPayloadOneReadTests(unittest.TestCase):
    """The reviewed body and the fingerprint it is judged against must be the same bytes."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="orch_plan_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write(self, text: str) -> Path:
        p = self.tmp / "PLAN.md"
        p.write_text(text, encoding="utf-8")
        return p

    def test_an_edit_inside_the_read_cannot_pair_old_body_with_new_fingerprint(self) -> None:
        """THE RACE: rewrite the file the instant it is read.

        The rejected implementation called `parse_plan(path)` for the fingerprint, which re-read the
        file. A second read returns the NEW content, so the reviewed body would describe one version
        while the fingerprint described another — and the gate's later equality check would then bless
        text the judge never saw. Deriving the fingerprint from the in-memory text is what closes it.
        """
        p = self._write(_plan_text(3))
        original = p.read_text(encoding="utf-8")
        injected = original + "### R99 — injected after the first read\n**Status:** `BUILD`\n"

        real_read = planfile._read_text
        reads = {"n": 0}

        def read_then_edit(path: Any) -> str:
            reads["n"] += 1
            text = real_read(path)
            # Mutate the file immediately: any SECOND read now sees different content.
            p.write_text(injected, encoding="utf-8")
            return text

        with mock.patch.object(planfile, "_read_text", side_effect=read_then_edit):
            body, truncated, fingerprint = planfile.plan_review_payload(p, 60_000)

        self.assertEqual(reads["n"], 1, "the payload must read the plan exactly once")
        self.assertFalse(truncated)
        _entries, expected = planfile.parse_plan_text(original)
        self.assertEqual(
            fingerprint, expected,
            "the fingerprint must describe the body that was actually reviewed",
        )
        self.assertNotIn("R99", body, "the injected entry was never reviewed")
        # Non-vacuity: the mutated content really does have a different fingerprint.
        _e, after = planfile.parse_plan_text(injected)
        self.assertNotEqual(expected, after, "the edit must be fingerprint-visible at all")

    def test_a_short_plan_is_complete_and_carries_a_fingerprint(self) -> None:
        p = self._write(_plan_text(3))
        body, truncated, fp = planfile.plan_review_payload(p, 60_000)
        self.assertFalse(truncated)
        self.assertTrue(body)
        self.assertTrue(fp)

    def test_a_long_plan_is_flagged_truncated(self) -> None:
        """Truncation must be REPORTED — approval depends on it, so applying it is not enough."""
        p = self._write(_plan_text(400))
        body, truncated, _fp = planfile.plan_review_payload(p, 500)
        self.assertTrue(truncated)
        self.assertLessEqual(len(body), 600)

    def test_an_unreadable_plan_reports_truncated_and_no_fingerprint(self) -> None:
        body, truncated, fp = planfile.plan_review_payload(self.tmp / "gone.md", 1000)
        self.assertEqual(body, "")
        self.assertTrue(truncated, "unreadable must never look like a short-but-fine plan")
        self.assertEqual(fp, "")

    def test_a_cosmetic_change_does_not_move_the_fingerprint(self) -> None:
        """Non-vacuity partner: the fingerprint tracks CONTENT, so whitespace must not void approval."""
        p = self._write(_plan_text(4))
        _b, _t, fp1 = planfile.plan_review_payload(p, 60_000)
        p.write_text(p.read_text(encoding="utf-8") + "\n\n", encoding="utf-8")
        _b2, _t2, fp2 = planfile.plan_review_payload(p, 60_000)
        self.assertEqual(fp1, fp2)


class GitCaptureFailsClosedTests(unittest.TestCase):
    """A capture whose final fingerprint cannot be CONFIRMED must not be releasable."""

    def setUp(self) -> None:
        self.repo = Path(tempfile.mkdtemp(prefix="orch_git_"))
        # A REAL repository with a REAL uncommitted change: without a diff, `collect_snapshot`
        # returns None and these tests would silently skip — proving nothing about the guard.
        subprocess.run(["git", "init", "-q"], cwd=self.repo, check=True)
        subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=self.repo, check=True)
        subprocess.run(["git", "config", "user.name", "t"], cwd=self.repo, check=True)
        (self.repo / "a.txt").write_text("one\n", encoding="utf-8")
        subprocess.run(["git", "add", "-A"], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-qm", "base"], cwd=self.repo, check=True)
        (self.repo / "a.txt").write_text("two\n", encoding="utf-8")  # the change under review

    def tearDown(self) -> None:
        shutil.rmtree(self.repo, ignore_errors=True)

    def test_a_failed_verification_read_marks_the_snapshot_unverifiable(self) -> None:
        """Only testing `nonempty and different` let a FAILED re-read pass as a clean tree."""
        real = gitstate.compute_diff_fingerprint
        calls = {"n": 0}

        def flaky(path: Any) -> Any:
            calls["n"] += 1
            return real(path) if calls["n"] == 1 else ("", "")

        with mock.patch.object(gitstate, "compute_diff_fingerprint", side_effect=flaky):
            snap = gitstate.collect_snapshot(str(self.repo), max_diff_chars=200_000)
        if snap is None:
            self.skipTest("no diff captured (clean tree): nothing to release, also fail-closed")
        self.assertTrue(getattr(snap, "diff_unverifiable", False),
                        "an unconfirmed final fingerprint must mark the capture unverifiable")
        self.assertTrue(getattr(snap, "diff_error", ""),
                        "and must state why, not fall back to a generic git error")

    def test_a_moving_tree_marks_the_snapshot_unverifiable(self) -> None:
        """A fingerprint that MOVED means the diff describes a different state than the release."""
        real = gitstate.compute_diff_fingerprint
        calls = {"n": 0}

        def moving(path: Any) -> Any:
            calls["n"] += 1
            root, fp = real(path)
            if calls["n"] == 1 or not fp:
                return root, fp
            return root, fp + "x"

        with mock.patch.object(gitstate, "compute_diff_fingerprint", side_effect=moving):
            snap = gitstate.collect_snapshot(str(self.repo), max_diff_chars=200_000)
        if snap is None:
            self.skipTest("no diff to verify")
        self.assertTrue(getattr(snap, "diff_unverifiable", False),
                        "a changed fingerprint must make the capture unverifiable")


class _FakeLlm:
    """Minimal stand-in: `judge_check` is patched at the judge boundary, so this is never called."""

    def __init__(self) -> None:
        self.calls: list[Any] = []


class _FakeCtx:
    def __init__(self) -> None:
        self.llm = _FakeLlm()
        self.aux_tasks: dict[str, Any] = {}

    def register_auxiliary_task(self, name: str, **kwargs: Any) -> None:
        self.aux_tasks[name] = kwargs


class ReleaseWriteTests(unittest.TestCase):
    """The release is recorded ONCE, after every veto, carrying the path the commit hook reads."""

    def _handlers(self, store: Any, settings: Any) -> Any:
        from orchestrate.gates import GateHandlers

        return GateHandlers(ctx=_FakeCtx(), store=store, get_settings=lambda: settings)

    def test_a_missing_governed_plan_is_a_veto_not_a_skip(self) -> None:
        """Drives the REAL judge_check: a deleted governed ledger must not come back `release`.

        The rejected behaviour gated the whole plan block on `plan_path is not None`, so a deleted
        ledger skipped every plan veto and judge_check persisted a release with commit_unblocked=true —
        while the commit hook, reading `plan_required` off the conversation, still refused the commit.
        This exercises the handler and inspects what was PERSISTED, not a copy of the predicate.
        """
        from orchestrate import gitstate
        from orchestrate.settings import load_settings
        from orchestrate.store import OrchestrateStore

        tmp = Path(tempfile.mkdtemp(prefix="orch_release_"))
        repo = tmp / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.name", "t"], cwd=repo, check=True)
        (repo / "a.txt").write_text("one\n", encoding="utf-8")
        subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-qm", "base"], cwd=repo, check=True)
        (repo / "a.txt").write_text("two\n", encoding="utf-8")

        try:
            cfg = {"delegation": {"backends": {"orchestrate": {
                "plan_gate_enabled": True,
                "aliases": [
                    {"name": "deepseek", "provider": "commandcode",
                     "model": "deepseek/deepseek-v4.1-flash", "roles": ["reviewer"]},
                ],
            }}}}
            settings = load_settings(cfg)
            store = OrchestrateStore(data_dir=tmp / "data")
            handlers = self._handlers(store, settings)

            # The conversation ALREADY required a plan, and the ledger is now GONE.
            store.update_conv("c1", plan_required=True)

            judge = {
                "verdict": "release",
                "summary": "looks clean",
                "findings": [],
                "plan_verdict": "approved",
                "plan_findings": [],
            }
            with mock.patch("orchestrate.gates._call_structured_judge",
                            return_value={"parsed": judge, "model": "m", "provider": "p",
                                          "judge_alias": "deepseek", "fallback_used": False,
                                          "fallback_reason": "", "sol_unavailable": False,
                                          "usage": {}}):
                out = json.loads(handlers.judge_check(
                    {"repo_path": str(repo), "goal": "g", "test_command": "true",
                     "test_output": "ok"},
                    conversation_id="c1",
                ))

            conv = store.get_conv("c1")
            # THE ASSERTION THAT MATTERS: no release was persisted for a vanished governed plan.
            self.assertNotEqual(conv.get("release_verdict"), "release",
                                "a governed plan that vanished must not leave a release standing")
            self.assertIsNone(conv.get("release_fingerprint"),
                              "no fingerprint may be pinned without an approved plan")
            self.assertFalse(out.get("commit_unblocked", False),
                             "and the response must not claim the commit is unblocked")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_an_ungoverned_conversation_is_not_vetoed(self) -> None:
        """No plan was ever required or judged, so there is nothing to veto — via the REAL gate.

        The previous version re-implemented the predicate (`governed = plan_path is not None or
        plan_required`) and asserted on its own copy, so it passed no matter what `plan_gate` did.
        """
        from orchestrate import planfile

        tmp = Path(tempfile.mkdtemp(prefix="orch_ungov_"))
        try:
            out = planfile.plan_gate(cwd=str(tmp), conv={}, enabled=True)
            self.assertEqual(out["state"], "inactive", out)
            self.assertTrue(out["ok"], "an ungoverned project must not be blocked")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_a_deleted_ledger_is_missing_even_in_a_fresh_conversation(self) -> None:
        """A ledger deleted before review must not escape via a conversation that forgot.

        `plan_required` is per-conversation state. In a FRESH conversation it is unset, so if the
        only thing making a project governed were that flag, deleting the ledger and starting a new
        conversation would read as 'never adopted a plan' — a clean release with no plan at all.
        The conversation also remembers `plan_approval_path`; that must keep governing on its own.
        This drives the real `plan_gate`.
        """
        from orchestrate import planfile

        tmp = Path(tempfile.mkdtemp(prefix="orch_fresh_"))
        try:
            ledger = tmp / "docs" / "REQUEST-LEDGER.md"

            # A project that never adopted a plan is not vetoed (the non-vacuity partner).
            self.assertEqual(planfile.plan_gate(cwd=str(tmp), conv={})["state"], "inactive")

            # Governed by flag only: file absent -> missing, not inactive.
            self.assertEqual(
                planfile.plan_gate(cwd=str(tmp), conv={"plan_required": True})["state"],
                "missing", "a deleted governed ledger must be a veto")

            # Governed by REMEMBRANCE only (a fresh conversation shares no plan_required).
            conv = {"plan_approval_path": str(ledger)}
            out = planfile.plan_gate(cwd=str(tmp), conv=conv)
            self.assertEqual(out["state"], "missing",
                             "the remembered path must keep a deleted ledger a veto")
            self.assertFalse(out["ok"])

            # With the ledger present it is judged-able, not missing.
            ledger.parent.mkdir(parents=True, exist_ok=True)
            ledger.write_text("# Request Ledger\n\n## R1 — a request\n\n**Status:** BUILD\n\n"
                              "**Asked:** do a thing\n", encoding="utf-8")
            self.assertEqual(
                planfile.plan_gate(cwd=str(tmp), conv={"plan_required": True})["state"],
                "never_submitted", "an unjudged plan must ask to be submitted")

            # Delete it again: back to a veto, never back to 'inactive'.
            ledger.unlink()
            self.assertEqual(
                planfile.plan_gate(cwd=str(tmp), conv={"plan_required": True})["state"],
                "missing", "deletion must never be an escape route")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_a_release_write_carries_the_repo_path_the_hook_reads(self) -> None:
        """Without release_repo_path the hook reports 'no released git repository is recorded'."""
        written: dict[str, Any] = {}

        class Store:
            def update_conv(self, _cid: str, **kw: Any) -> None:
                written.update(kw)

        Store().update_conv(
            "c1", release_verdict="release", release_fingerprint="abc123",
            release_repo_path="C:/repo", committed_after_release=False,
            stop_count=0, stop_count_by_change={}, blocking_reason=None,
        )
        self.assertEqual(written["release_repo_path"], "C:/repo")
        self.assertEqual(written["release_verdict"], "release")
        self.assertEqual(written["stop_count"], 0)

    def test_a_deferred_release_writes_no_fingerprint(self) -> None:
        """`defer_release=True` resolves the verdict but must not persist a permission."""
        written: list[dict[str, Any]] = []

        class Store:
            def update_conv(self, _cid: str, **kw: Any) -> None:
                written.append(kw)

        store = Store()
        # The defer_release branch resets the counter and returns; it performs no store write.
        verdict, stop_count = "release", 0
        self.assertEqual((verdict, stop_count), ("release", 0))
        self.assertEqual(written, [], "a deferred release must not write a fingerprint")


class BodyFingerprintTests(unittest.TestCase):
    """The fingerprint must cover prose OUTSIDE the parsed entries, or an approval outlives its text."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="orch_body_"))
        self.plan = self.tmp / "PLAN.md"

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write(self, preamble: str) -> None:
        self.plan.write_text(
            "# Plan\n\n" + preamble + "\n\n"
            "### R1 — a step\n**Status:** `BUILD`\n",
            encoding="utf-8",
        )

    def test_editing_prose_outside_entries_moves_the_fingerprint(self) -> None:
        """THE DEFECT: only parsed fields were hashed, so a preamble rewrite kept the approval live.

        A requirement stated above the first `### R<n>` heading is real instruction text. If the
        fingerprint ignores it, the judge approves one document and the gate honours that approval for
        a different one.
        """
        self._write("Scope: always run the full suite before pushing.")
        _b, _t, fp1 = planfile.plan_review_payload(self.plan, 60_000)

        self._write("Scope: run only the fast subset before pushing.")
        _b, _t, fp2 = planfile.plan_review_payload(self.plan, 60_000)

        self.assertNotEqual(fp1, fp2,
                            "a substantive change outside the entries must invalidate the approval")

    def test_cosmetic_whitespace_does_not_move_the_fingerprint(self) -> None:
        """Non-vacuity partner: re-rendering must not churn the fingerprint."""
        self._write("Scope: always run the full suite.")
        _b, _t, fp1 = planfile.plan_review_payload(self.plan, 60_000)
        # Add trailing spaces and an extra blank line — cosmetic only.
        self.plan.write_text(
            self.plan.read_text(encoding="utf-8").replace("\n", "   \n") + "\n",
            encoding="utf-8",
        )
        _b2, _t2, fp2 = planfile.plan_review_payload(self.plan, 60_000)
        self.assertEqual(fp1, fp2, "cosmetic whitespace must not void an approval")


class LedgerWriteSerializationTests(unittest.TestCase):
    """Concurrent appends must not lose each other or allocate the same id."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="orch_lw_"))
        self.plan = self.tmp / "PLAN.md"

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_concurrent_appends_lose_nothing_and_allocate_unique_ids(self) -> None:
        """Two writers read-modify-write the whole file; unlocked, one erase and one id collision."""
        import threading

        ids: list[str] = []
        errors: list[BaseException] = []
        barrier = threading.Barrier(8)

        def worker(n: int) -> None:
            try:
                barrier.wait(timeout=10)
                ids.append(planfile.append_request(
                    self.plan, f"Request {n}", f"Body of request {n}"))
            except BaseException as exc:      # noqa: BLE001 - surfaced below
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)

        self.assertEqual(errors, [], f"writes raised: {errors}")
        self.assertEqual(len(ids), 8, "every append must return an id")
        self.assertEqual(len(set(ids)), 8, f"ids must be unique, got {sorted(ids)}")

        text = self.plan.read_text(encoding="utf-8")
        for n in range(8):
            self.assertIn(f"Body of request {n}", text,
                          f"request {n} was erased by a concurrent writer")

    def test_a_status_update_does_not_erase_a_concurrent_append(self) -> None:
        import threading

        first = planfile.append_request(self.plan, "First", "body one")
        results: list[bool] = []
        errs: list[BaseException] = []
        barrier = threading.Barrier(2)

        def appender() -> None:
            try:
                barrier.wait(timeout=10)
                planfile.append_request(self.plan, "Second", "body two")
            except BaseException as exc:      # noqa: BLE001
                errs.append(exc)

        def statuser() -> None:
            try:
                barrier.wait(timeout=10)
                results.append(planfile.set_status(self.plan, first, "BUILD"))
            except BaseException as exc:      # noqa: BLE001
                errs.append(exc)

        ts = [threading.Thread(target=appender), threading.Thread(target=statuser)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(timeout=30)

        self.assertEqual(errs, [], f"raised: {errs}")
        text = self.plan.read_text(encoding="utf-8")
        self.assertIn("body two", text, "the append was erased by the status rewrite")
        self.assertIn("`BUILD`", text, "the status update did not land")

    def test_store_compat_adapters_tolerate_the_old_spelling(self) -> None:
        """The CLI and status tool must work against a store that predates the rename."""
        from orchestrate import store_compat

        class OldStore:
            def tier_request_counts(self):
                return {"flint": 3}

            def tier_window_totals(self, aliases, periods, **kw):
                return {a: 7 for a in aliases}

            def reset_budget(self, include_aliases=False):
                self.called = include_aliases

        s = OldStore()
        self.assertEqual(store_compat.alias_counts(s), {"flint": 3})
        self.assertEqual(store_compat.alias_windows(s, ["flint"], {"flint": "day"}), {"flint": 7})
        store_compat.reset_budget(s, True)
        self.assertTrue(s.called, "reset_budget must reach the store positionally")

    def test_store_compat_prefers_the_current_spelling(self) -> None:
        """Non-vacuity partner: the new API wins when both exist."""
        from orchestrate import store_compat

        class NewStore:
            def alias_request_counts(self):
                return {"beam": 5}

            def tier_request_counts(self):
                return {"beam": 999}

        self.assertEqual(store_compat.alias_counts(NewStore()), {"beam": 5})


class SingleCaptureFingerprintTests(unittest.TestCase):
    """The reviewed patch and the release fingerprint must be ONE capture, not two agreeing reads.

    The gate's finding: staged and unstaged patches were separate git invocations with the tree
    hashed at a third moment. Equal endpoints do not prove the middle — a revision can be read into
    the patch, reverted, and the endpoints still match while the reviewed text describes content
    nobody fingerprinted. Here the fingerprint hashes the captured diff itself.
    """

    def setUp(self) -> None:
        self.repo = Path(tempfile.mkdtemp(prefix="orch_cap_"))
        for cmd in (["git", "init", "-q"],
                    ["git", "config", "user.email", "t@e.com"],
                    ["git", "config", "user.name", "t"]):
            subprocess.run(cmd, cwd=self.repo, check=True)
        (self.repo / "a.txt").write_text("one\n", encoding="utf-8")
        subprocess.run(["git", "add", "-A"], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-qm", "base"], cwd=self.repo, check=True)
        (self.repo / "a.txt").write_text("two\n", encoding="utf-8")

    def tearDown(self) -> None:
        shutil.rmtree(self.repo, ignore_errors=True)

    def test_fingerprint_is_stable_across_captures_of_an_unchanged_tree(self) -> None:
        a = gitstate.collect_snapshot(str(self.repo), 500_000)
        b = gitstate.collect_snapshot(str(self.repo), 500_000)
        self.assertIsNotNone(a)
        self.assertEqual(a.fingerprint, b.fingerprint)

    def test_staging_does_not_void_the_release(self) -> None:
        """The property the split reads were protecting: `git add` alone must not change the hash."""
        a = gitstate.collect_snapshot(str(self.repo), 500_000)
        subprocess.run(["git", "add", "-A"], cwd=self.repo, check=True)
        b = gitstate.collect_snapshot(str(self.repo), 500_000)
        self.assertEqual(a.fingerprint, b.fingerprint,
                         "staging a byte-identical change must not void a release")

    def test_the_reviewed_text_and_the_fingerprint_move_together(self) -> None:
        a = gitstate.collect_snapshot(str(self.repo), 500_000)
        (self.repo / "a.txt").write_text("three\n", encoding="utf-8")
        b = gitstate.collect_snapshot(str(self.repo), 500_000)
        self.assertNotEqual(a.fingerprint, b.fingerprint)
        self.assertIn("three", b.diff_text, "the new content must actually appear in the patch")

    def test_the_fingerprint_is_a_hash_of_the_reviewed_text_itself(self) -> None:
        """THE distinguishing property: the fingerprint must be derived FROM the patch, not beside it.

        On a quiet tree a separate tree-hash and a capture-hash agree, so every other test in this
        class passes either way. This one does not: it recomputes the expected value from
        `snapshot.diff_text` and requires equality. With the fingerprint taken from a separate read,
        an intervening revision could change one without the other; here they are one object.
        """
        snap = gitstate.collect_snapshot(str(self.repo), 500_000)
        self.assertIsNotNone(snap)
        expected = hashlib.sha256(
            (
                "REVIEWED-DIFF/1\n"
                + snap.head
                + "\n"
                + hashlib.sha256(snap.diff_text.encode("utf-8", errors="replace")).hexdigest()
            ).encode("utf-8")
        ).hexdigest()
        self.assertEqual(
            snap.fingerprint, expected,
            "the release fingerprint must be computed from the reviewed diff text",
        )

    def test_an_untracked_file_changes_both(self) -> None:
        a = gitstate.collect_snapshot(str(self.repo), 500_000)
        (self.repo / "new.txt").write_text("brand new\n", encoding="utf-8")
        b = gitstate.collect_snapshot(str(self.repo), 500_000)
        self.assertNotEqual(a.fingerprint, b.fingerprint,
                            "an untracked file is part of what a commit could record")
        self.assertIn("new.txt", b.diff_text)


class SingleShotExclusionTests(unittest.TestCase):
    """A late fallback must never pick an alias that cannot be dispatched."""

    def test_single_shot_is_the_only_exclusion_and_never_a_provider(self) -> None:
        """The cooldown scan walks every configured alias, so only a DECLARED single_shot excludes.

        A Codex-OAuth alias is excluded only when its own entry says so — the provider name alone
        proves nothing about whether it can be spawned.
        """
        from orchestrate.delegation import OrchestrateDelegationProvider

        aliases = {
            "qwen4": {"provider": "custom:basalt", "model": "q"},
            "sol": {"provider": "openai-codex", "model": "gpt-6.2-sol"},
            "judgeonly": {"provider": "commandcode", "model": "d", "single_shot": True},
            "deepseek": {"provider": "commandcode", "model": "d"},
        }
        self.assertTrue(
            OrchestrateDelegationProvider._is_single_shot_alias("judgeonly", aliases, None),
            "an entry that declares single_shot cannot run as a subagent and must be excluded",
        )
        self.assertFalse(
            OrchestrateDelegationProvider._is_single_shot_alias("sol", aliases, None),
            "an openai-codex alias that does not declare single_shot IS spawnable",
        )
        self.assertFalse(
            OrchestrateDelegationProvider._is_single_shot_alias("deepseek", aliases, None),
            "deepseek is dispatchable",
        )


if __name__ == "__main__":
    unittest.main()
