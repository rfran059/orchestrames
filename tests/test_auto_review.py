"""Offline unit tests for auto-release review at the proof checkpoint."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
if str(PLUGIN_ROOT.parent) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT.parent))

import orchestrate  # noqa: E402
from orchestrate import gitstate, rules  # noqa: E402
from orchestrate.gates import GateHandlers  # noqa: E402
from orchestrate.runtime import OrchestrateRuntime  # noqa: E402
from orchestrate.settings import OrchestrateSettings  # noqa: E402
from orchestrate.store import OrchestrateStore  # noqa: E402


class FakeLlm:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def complete_structured(self, **kwargs):
        self.calls.append(kwargs)
        if not self.responses:
            raise RuntimeError("No stub response left")
        nxt = self.responses.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt


class FakeCtx:
    def __init__(self, llm=None):
        self.llm = llm or FakeLlm([])


def _snap(repo_root="/tmp/repo", fingerprint="fp1234567890", truncated=False,
          has_changes=True, diff_stat=" a.py | 2 +-"):
    return gitstate.GitSnapshot(
        repo_root=repo_root,
        head="abc",
        fingerprint=fingerprint,
        status_short=" M a.py",
        diff_stat=diff_stat,
        diff_text="diff",
        truncated=truncated,
        has_changes=has_changes,
    )


def _material_snap(diff_stat=" a.py | 2 +-\n b.py | 2 +-\n c.py | 2 +-"):
    return _snap(diff_stat=diff_stat)


class TestAutoReview(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="auto_review_"))
        self.store = OrchestrateStore(data_dir=self.tmp / "data")
        self.settings = OrchestrateSettings()
        self.llm = FakeLlm([])
        self.ctx = FakeCtx(llm=self.llm)
        self.runtime = OrchestrateRuntime(
            store=self.store, get_settings=lambda: self.settings, ctx=self.ctx
        )
        # high lane by default for these tests
        self.store.update_conv("c1", lane="high")
        self.gates = GateHandlers(ctx=self.ctx, store=self.store, get_settings=lambda: self.settings)
        self.runtime.gates = self.gates

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run(self, cmd="pytest", result=None, conv_id="c1", snapshot=None, fp="fp1234567890"):
        if result is None:
            result = {"exit_code": 0, "output": "1 passed"}
        if snapshot is None:
            snapshot = _material_snap()
        # align fingerprint
        snapshot = gitstate.GitSnapshot(
            repo_root=snapshot.repo_root,
            head=snapshot.head,
            fingerprint=fp,
            status_short=snapshot.status_short,
            diff_stat=snapshot.diff_stat,
            diff_text=snapshot.diff_text,
            truncated=snapshot.truncated,
            has_changes=snapshot.has_changes,
            diff_total_chars=snapshot.diff_total_chars,
            diff_seen_chars=snapshot.diff_seen_chars,
        )
        # Seed the PRE-hook provenance. The auto-review refuses to approve a tree whose pre-command
        # fingerprint it never captured, because a "before" taken after the proof cannot prove the
        # tree was unchanged during it. The real flow gets this from on_pre_tool_call; a test that
        # calls the post-hook directly has to stand in for it.
        self.runtime._pending_proof = {
            "conv_id": conv_id,
            "cmd": cmd,
            "cwd": snapshot.repo_root,
            "fingerprint": fp,
            "repo_root": snapshot.repo_root,
        }
        with mock.patch("orchestrate.gitstate.collect_snapshot", return_value=snapshot), \
             mock.patch("orchestrate.gitstate.compute_diff_fingerprint", return_value=(snapshot.repo_root, fp)):
            self.runtime.on_post_tool_call(
                conversation_id=conv_id,
                tool_name="terminal",
                tool_args={"command": cmd},
                result=result,
            )
        return snapshot

    # (a)
    def test_green_high_material_triggers_one_judge_call(self):
        self.llm.responses.append(SimpleNamespace(
            parsed={"verdict": "release", "summary": "ok", "findings": [], "blocking_reason": ""},
            model="gpt-6.2-sol", provider="openai-codex", usage={},
        ))
        self._run()
        self.assertEqual(len(self.llm.calls), 1)

    # (b)
    def test_non_material_triggers_none(self):
        snap = _snap(diff_stat=" a.py | 2 +-")
        self.llm.responses.append(SimpleNamespace(
            parsed={"verdict": "release", "summary": "ok", "findings": []},
            model="gpt-6.2-sol", provider="openai-codex", usage={},
        ))
        self._run(snapshot=snap)
        self.assertEqual(len(self.llm.calls), 0)

    # (c)
    def test_standard_lane_triggers_none(self):
        self.store.update_conv("c1", lane="standard")
        self.llm.responses.append(SimpleNamespace(
            parsed={"verdict": "release", "summary": "ok", "findings": []},
            model="gpt-6.2-sol", provider="openai-codex", usage={},
        ))
        self._run()
        self.assertEqual(len(self.llm.calls), 0)

    # (d)
    def test_unlocked_triggers_none(self):
        self.store.update_conv("c1", lane="high", unlocked=True)
        self.llm.responses.append(SimpleNamespace(
            parsed={"verdict": "release", "summary": "ok", "findings": []},
            model="gpt-6.2-sol", provider="openai-codex", usage={},
        ))
        self._run()
        self.assertEqual(len(self.llm.calls), 0)

    # (e)
    def test_truncated_triggers_none(self):
        snap = _material_snap()
        snap = gitstate.GitSnapshot(
            repo_root=snap.repo_root, head=snap.head, fingerprint=snap.fingerprint,
            status_short=snap.status_short, diff_stat=snap.diff_stat, diff_text=snap.diff_text,
            truncated=True, has_changes=True,
        )
        self.llm.responses.append(SimpleNamespace(
            parsed={"verdict": "release", "summary": "ok", "findings": []},
            model="gpt-6.2-sol", provider="openai-codex", usage={},
        ))
        self._run(snapshot=snap)
        self.assertEqual(len(self.llm.calls), 0)

    # (f)
    def test_same_fingerprint_not_reviewed_twice_new_is(self):
        self.llm.responses.append(SimpleNamespace(
            parsed={"verdict": "release", "summary": "ok", "findings": []},
            model="gpt-6.2-sol", provider="openai-codex", usage={},
        ))
        self._run(fp="fpAAA")
        self.assertEqual(len(self.llm.calls), 1)
        # same fingerprint again
        self.llm.responses.append(SimpleNamespace(
            parsed={"verdict": "release", "summary": "ok", "findings": []},
            model="gpt-6.2-sol", provider="openai-codex", usage={},
        ))
        self._run(fp="fpAAA")
        self.assertEqual(len(self.llm.calls), 1)
        # new fingerprint
        self.llm.responses.append(SimpleNamespace(
            parsed={"verdict": "release", "summary": "ok", "findings": []},
            model="gpt-6.2-sol", provider="openai-codex", usage={},
        ))
        self._run(fp="fpBBB")
        self.assertEqual(len(self.llm.calls), 2)

    # (g)
    def test_a_clean_auto_review_does_not_grant_a_commit(self):
        """ADVISORY: a clean automatic review must NOT unlock `git commit`.

        An automatic check cannot prove the tree it reviewed is the tree the proof ran against, so it
        reports findings but never grants permission. This test replaces the previous
        "release writes the field set the commit hook accepts" expectation: that behaviour was rejected
        in four consecutive reviews for exactly this reason.
        """
        self.llm.responses.append(SimpleNamespace(
            parsed={"verdict": "release", "summary": "ok", "findings": []},
            model="gpt-6.2-sol", provider="openai-codex", usage={},
        ))
        fp = "fpRELEASE"
        self._run(fp=fp)
        conv = self.store.get_conv("c1")
        self.assertEqual(conv.get("release_verdict"), "reviewed_clean",
                         "an automatic review recorded a release")
        self.assertIsNone(conv.get("release_fingerprint"),
                          "an automatic review wrote a release fingerprint")
        # And the real consequence: the commit hook must still BLOCK.
        with mock.patch("orchestrate.gitstate.compute_diff_fingerprint",
                        return_value=("/tmp/repo", fp)), \
             mock.patch("orchestrate.gitstate.staged_index_problem", return_value=None), \
             mock.patch("orchestrate.gitstate.commit_problem", return_value=None):
            res = self.runtime.on_pre_tool_call(
                conversation_id="c1",
                tool_name="terminal",
                tool_args={"command": 'git -C "/tmp/repo" commit -m "x"'},
            )
        self.assertIsNotNone(res, "an advisory review unlocked git commit")

    # (h)
    def test_stop_persists_blocking_reason_and_findings_rules_contains(self):
        self.llm.responses.append(SimpleNamespace(
            parsed={
                "verdict": "stop",
                "summary": "no",
                "findings": [{"severity": "A", "file": "a.py", "issue": "bad thing", "fix": "fix it"}],
                "blocking_reason": "the thing is broken",
            },
            model="gpt-6.2-sol", provider="openai-codex", usage={},
        ))
        self._run()
        conv = self.store.get_conv("c1")
        self.assertEqual(conv.get("release_verdict"), "stop")
        self.assertEqual(conv.get("blocking_reason"), "the thing is broken")
        self.assertEqual(conv.get("release_findings"), ["bad thing"])
        ctx_str = rules.build_turn_context(
            conv=conv,
            budget=self.store.budget_status(self.settings.sol_budget_per_day, self.settings.sol_budget_per_week),
            settings=self.settings,
            unlocked=False,
        )
        self.assertIn("the thing is broken", ctx_str)
        self.assertIn("bad thing", ctx_str)

    # (i)
    def test_judge_exception_does_not_break(self):
        self.llm.responses.append(RuntimeError("boom"))
        # should not raise
        try:
            self._run()
        except Exception as exc:
            self.fail(f"exception escaped: {exc}")
        # error logged
        ledger = self.store.read_ledger(limit=50)
        self.assertTrue(any(r.get("event") == "auto_review_error" for r in ledger))


if __name__ == "__main__":
    unittest.main()
