"""A commit and a push in ONE command string must pass BOTH halves of the release gate.

The defect this pins: `_check_release_gate` branched on `is_push` alone, so the composite
`git commit -m x && git push` took the push branch and returned before running the commit checks —
no plan gate, no index-vs-worktree divergence check, no fingerprint comparison against the release.
Joining the two commands with `&&` therefore committed and pushed an unreviewed staged change.

The security boundary is still the command string (a script bypasses all of this), but the gate must
not have a hole that a plain `&&` opens.
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

from orchestrate import rules  # noqa: E402
from orchestrate.runtime import OrchestrateRuntime  # noqa: E402
from orchestrate.settings import load_settings  # noqa: E402
from orchestrate.store import OrchestrateStore  # noqa: E402


class CompositeCommandGateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="orch_composite_"))
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        for cmd in (["git", "init", "-q"],
                    ["git", "config", "user.email", "t@example.com"],
                    ["git", "config", "user.name", "t"]):
            subprocess.run(cmd, cwd=self.repo, check=True)
        (self.repo / "a.py").write_text("x = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-qm", "base"], cwd=self.repo, check=True)

        self.store = OrchestrateStore(data_dir=self.tmp / "s")
        self.settings = load_settings({"delegation": {"backends": {"orchestrate": {}}}})
        self.runtime = OrchestrateRuntime(store=self.store, get_settings=lambda: self.settings)
        self.store.update_conv("c1", lane="high", release_repo_path=str(self.repo))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ------------------------------------------------------------------ the predicates
    def test_a_composite_command_is_both_a_commit_and_a_push(self) -> None:
        """The precondition for the fix: the vocabulary must be able to see both halves."""
        pat = self.settings.shell_wrapper_pattern
        for cmd in ("git commit -m 'x' && git push",
                    "git commit -m x; git push origin main",
                    "git add -A && git commit -m sneak && git push"):
            self.assertTrue(rules.is_git_commit(cmd, pat), f"commit not seen: {cmd}")
            self.assertTrue(rules.is_git_push(cmd, pat), f"push not seen: {cmd}")

    # ------------------------------------------------------------------ the gate
    def test_a_release_command_with_no_release_is_blocked_on_the_commit_half(self) -> None:
        """No judge_check release: the composite must be refused for the COMMIT, not waved through.

        Before the fix this command was classified push-only, so with no approved push SHA the
        block came from the push branch and the commit checks silently never ran. The message must
        now name the missing release.
        """
        blocked = self.runtime._check_release_gate(
            "c1", self.store.get_conv("c1"), "git commit -m 'x' && git push", self.settings)
        self.assertIsNotNone(blocked, "a composite commit+push with no release must be blocked")
        self.assertIn("release gate", str(blocked.get("message", "")).lower())

    def test_the_commit_half_is_checked_even_when_the_push_half_is_already_approved(self) -> None:
        """The precise hole: an approved push must not excuse an unreviewed commit.

        The push authorization here is REAL and valid — the approved SHA is the actual HEAD — so the
        push half passes on its own. Only the commit half can refuse it, because the conversation has
        no release fingerprint for the tree being committed.

        Measured on the original code: `_check_release_gate` returned None for this exact setup, i.e.
        the composite was ALLOWED. This test therefore fails if the commit half is ever skipped again.
        """
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.repo,
                              capture_output=True, text=True, check=True).stdout.strip()
        self.store.update_conv("c1", push_approved_sha=head, push_approved_fingerprint="")

        blocked = self.runtime._check_release_gate(
            "c1", self.store.get_conv("c1"), "git commit -m sneak && git push", self.settings)
        self.assertIsNotNone(
            blocked,
            "an approved push must not authorize the commit half of a composite command")
        # Name the COMMIT reason specifically. A block for the push half would mean the push
        # authorization is broken, which is a different defect and must not satisfy this test.
        self.assertIn("judge_check", str(blocked.get("message", "")),
                      "the refusal must come from the commit half (missing release verdict)")

    def test_a_plain_push_does_not_require_a_release_fingerprint(self) -> None:
        """The guard must not overfire: pushing an already-released commit stays allowed.

        Without this, the fix would make every legitimate `git push` after a commit impossible.
        The approved SHA must be the REAL HEAD: the gate compares them, which is the behaviour
        being preserved here.
        """
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.repo,
                              capture_output=True, text=True, check=True).stdout.strip()
        self.store.update_conv("c1", push_approved_sha=head, push_approved_fingerprint="")
        blocked = self.runtime._check_release_gate(
            "c1", self.store.get_conv("c1"), "git push", self.settings)
        self.assertIsNone(blocked,
                          "a bare push of the released commit must remain allowed")


if __name__ == "__main__":
    unittest.main()
