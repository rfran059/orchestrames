"""Refused commit options must be refused in EVERY spelling git accepts.

`commit_problem` guards the released-commit path against `--amend` (rewrites a commit no release
covers) and `--no-verify` (skips the repository's own hooks). It matched those flags with a literal
`re.search(r"--amend\\b")`, so six of eight spellings passed the gate while git performed the refused
behaviour:

    git commit --amen -m x        # unambiguous prefix of --amend
    git commit --am -m x          # ALSO resolves to --amend (measured: commit count stayed 2)
    git commit --no-veri -m x     # unambiguous prefix of --no-verify
    git commit -n -m x            # git's documented short form of --no-verify
    git commit -nm x              # bundled short flags

Git expands any unambiguous long-option prefix, so a deny-list must match the resolved option, not the
typed token. This is the same defect `rules.canonical_push_flag` already solved on the push path.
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

from orchestrate import gitstate  # noqa: E402


class RefusedCommitFlagTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="orch_flags_"))
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        for cmd in (["git", "init", "-q"],
                    ["git", "config", "user.email", "t@example.com"],
                    ["git", "config", "user.name", "t"]):
            subprocess.run(cmd, cwd=self.repo, check=True)
        (self.repo / "a.py").write_text("x = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-qm", "base"], cwd=self.repo, check=True)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _blocked(self, cmd: str) -> str | None:
        return gitstate.commit_problem(str(self.repo), cmd)

    # ---------------------------------------------------------------- must refuse
    def test_amend_is_refused_in_every_accepted_spelling(self) -> None:
        for cmd in ("git commit --amend -m x",
                    "git commit --amen -m x",
                    "git commit --am -m x",
                    "git commit --ame -m x"):
            with self.subTest(cmd=cmd):
                self.assertIsNotNone(self._blocked(cmd),
                                     f"{cmd!r} rewrites a released commit and must be refused")

    def test_no_verify_is_refused_in_every_accepted_spelling(self) -> None:
        for cmd in ("git commit --no-verify -m x",
                    "git commit --no-veri -m x",
                    "git commit --no-v -m x",
                    "git commit -n -m x",
                    "git commit -nm x",
                    "git commit -an x"):
            with self.subTest(cmd=cmd):
                self.assertIsNotNone(self._blocked(cmd),
                                     f"{cmd!r} skips the repository hooks and must be refused")

    def test_the_refusal_names_the_behaviour(self) -> None:
        """A block that does not say why forces the caller to guess."""
        self.assertIn("--amend", self._blocked("git commit --amen -m x") or "")
        self.assertIn("--no-verify", self._blocked("git commit -n -m x") or "")

    # ------------------------------------------------------------- must NOT refuse
    #
    # The dangerous direction: a deny-list that overfires blocks ordinary work, and people then
    # reach for a bypass. `-n` occurs inside bundled short flags and several safe long options share
    # a prefix with the refused ones.
    def test_ordinary_commits_are_not_blocked(self) -> None:
        safe = [
            "git commit -m x",
            "git commit -am 'fix the thing'",
            "git commit -m 'note: no-verify was avoided'",
            "git commit --message 'amend the parser'",
            "git commit -m x --no-edit",
            "git commit -m x --author 'A <a@b.c>'",
            "git commit -m x --no-gpg-sign",
            "git commit -m x --allow-empty-message",
            "git commit -m x --signoff",
            "git add -A && git commit -m x",
            "git commit --quiet -m x",
            "git commit -m 'added margin'",
        ]
        for cmd in safe:
            with self.subTest(cmd=cmd):
                self.assertIsNone(self._blocked(cmd),
                                  f"{cmd!r} is an ordinary commit and must not be blocked")

    def test_a_message_mentioning_the_flag_does_not_block(self) -> None:
        """The check reads OPTIONS, not prose inside a commit message."""
        self.assertIsNone(self._blocked("git commit -m 'do not use --amend here'"),
                          "the flag name inside a message is text, not an option")


if __name__ == "__main__":
    unittest.main()
