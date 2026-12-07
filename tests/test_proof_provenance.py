"""Automatic approval must be bound to the tree that the proof command actually ran in.

Sol raised this twice, and both times for the same reason: the earlier fix still captured BOTH
fingerprints inside the post-run review, i.e. both after the command had exited. A file edited during
the proof looked identical at both ends, so the comparison could never fire - a "before" captured after
the fact is not a before.

The fix captures the pre-state in the PRE-tool hook, the only lifecycle point that precedes execution.
These tests therefore drive the REAL hook boundary (on_pre_tool_call -> on_post_tool_call) with a
gitstate stub that models the tree actually changing mid-run, instead of handing the post-hook two
pre-cooked snapshots.
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

from orchestrate import gitstate  # noqa: E402
from orchestrate import settings as _S  # noqa: E402
from orchestrate.runtime import OrchestrateRuntime  # noqa: E402
from orchestrate.store import OrchestrateStore  # noqa: E402


def snap(fingerprint: str, root: str = "C:/repo", truncated: bool = False) -> gitstate.GitSnapshot:
    return gitstate.GitSnapshot(
        repo_root=root, head="abc123", fingerprint=fingerprint,
        status_short=" M a.py\n M b.py\n M c.py",
        diff_stat=" a.py | 20 ++++++\n b.py | 20 ++++++\n c.py | 20 ++++++",
        diff_text="diff --git a/a.py b/a.py\n+1\n+2\n+3",
        truncated=truncated, has_changes=True,
        diff_total_chars=1000, diff_seen_chars=200 if truncated else 1000,
    )


class Tree:
    """A stub worktree whose fingerprint can change between the pre and post hooks."""

    def __init__(self, fingerprint: str, root: str = "C:/repo") -> None:
        self.fingerprint = fingerprint
        self.root = root
        self.seen: list = []

    def collect(self, path=None, **_kw):  # noqa: ANN001, ANN003
        self.seen.append(path)
        return snap(self.fingerprint, root=self.root)


class ProofProvenanceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="prov-"))
        self.store = OrchestrateStore(data_dir=self.tmp)
        self.conv = "c-prov"
        # A deliberately DIFFERENT stored repo path: it must never be used as provenance.
        self.store.update_conv(self.conv, lane="high", release_repo_path="C:/OTHER-CHECKOUT")
        self.calls: list = []
        outer = self

        class FakeCtx:
            class llm:  # noqa: N801
                @staticmethod
                def complete_structured(**kw):
                    outer.calls.append(kw)
                    return SimpleNamespace(
                        parsed={"verdict": "release", "summary": "ok", "findings": []},
                        model="gpt-6.2-sol", provider="openai-codex", usage={},
                    )

        self.settings = _S.load_settings({})
        self.runtime = OrchestrateRuntime(
            ctx=FakeCtx(), store=self.store, get_settings=lambda: self.settings,
        )

    def _hooks(self, tree: Tree, cwd: str = "C:/repo", mutate_to: str = "") -> None:
        """Run pre-hook, optionally change the tree mid-proof, then the post-hook."""
        args = {"command": "pytest -q", "workdir": cwd}
        with mock.patch("orchestrate.gitstate.collect_snapshot", side_effect=tree.collect), \
             mock.patch("orchestrate.gitstate.compute_diff_fingerprint",
                        return_value=("C:/repo", "fp")):
            self.runtime.on_pre_tool_call(
                conversation_id=self.conv, tool_name="terminal", tool_args=args,
            )
            if mutate_to:
                tree.fingerprint = mutate_to
            self.runtime.on_post_tool_call(
                conversation_id=self.conv, tool_name="terminal", tool_args=args,
                result={"exit_code": 0, "output": "1 passed"},
            )

    def test_a_worktree_change_during_the_proof_blocks_approval(self) -> None:
        """The PRE-hook fingerprint must be compared against the post-run tree."""
        self._hooks(Tree("fpBEFORE"), mutate_to="fpAFTER")
        self.assertEqual(len(self.calls), 0,
                         "the judge reviewed a tree that changed while the proof ran")
        self.assertNotEqual(self.store.get_conv(self.conv).get("release_verdict"), "release")

    def test_an_unchanged_worktree_proceeds_to_review(self) -> None:
        """Non-vacuity: a stable tree must not be blocked, or the guard disables the feature."""
        self._hooks(Tree("fpSAME"))
        self.assertEqual(len(self.calls), 1, "a stable worktree was wrongly refused review")

    def test_the_stored_repo_path_is_never_used_as_provenance(self) -> None:
        tree = Tree("fpSAME")
        self._hooks(tree)
        self.assertNotIn("C:/OTHER-CHECKOUT", tree.seen,
                         "a stored release_repo_path was trusted as proof provenance")

    def test_no_proof_provenance_skips_rather_than_guesses(self) -> None:
        """Without a pre-hook capture there is no proof, so nothing may be approved."""
        with mock.patch("orchestrate.gitstate.collect_snapshot", return_value=snap("fpX")):
            self.runtime.maybe_auto_release(
                self.conv, "pytest -q", "1 passed", settings=self.settings, cwd="C:/repo",
            )
        self.assertEqual(len(self.calls), 0)
        self.assertNotEqual(self.store.get_conv(self.conv).get("release_verdict"), "release")

    def test_a_truncated_diff_is_not_reviewed(self) -> None:
        args = {"command": "pytest -q", "workdir": "C:/repo"}
        with mock.patch("orchestrate.gitstate.collect_snapshot",
                        side_effect=lambda *a, **k: snap("fpT", truncated=True)), \
             mock.patch("orchestrate.gitstate.compute_diff_fingerprint",
                        return_value=("C:/repo", "fp")):
            self.runtime.on_pre_tool_call(
                conversation_id=self.conv, tool_name="terminal", tool_args=args,
            )
            self.runtime.on_post_tool_call(
                conversation_id=self.conv, tool_name="terminal", tool_args=args,
                result={"exit_code": 0, "output": "1 passed"},
            )
        self.assertEqual(len(self.calls), 0,
                         "a truncated diff can never release, so reviewing it wastes a call")

    def test_a_non_test_command_records_no_pre_state(self) -> None:
        """A plain shell command must not leave provenance lying around for a later proof."""
        self.runtime.on_pre_tool_call(
            conversation_id=self.conv, tool_name="terminal",
            tool_args={"command": "ls -la", "workdir": "C:/repo"},
        )
        self.assertIsNone(getattr(self.runtime, "_pending_proof", None))


if __name__ == "__main__":
    unittest.main()
