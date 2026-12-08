"""On the push path, `-n` means `--dry-run` — it must NOT be refused, and `--no-verify` is inert here.

An adversarial review flagged "`git push --no-verify` / `-n` bypasses the pre-push hook" as a hole. It
is not, and acting on it would have broken working pushes:

  * `git push -h` lists `-n, --[no-]dry-run` and `--no-verify  bypass pre-push hook` as SEPARATE
    options. Unlike `git commit` (where `-n` is `--no-verify`), push short `-n` is a dry run, so
    refusing it would block a harmless preview.
  * The release gate is enforced by this plugin's Hermes `pre_tool_call` hook, not by a repository
    pre-push hook, so `--no-verify` skips nothing that guards a release. `core.hooksPath` is unset and
    no non-sample hooks are installed in this repo.

These tests pin the correct behaviour so the flag list is not "hardened" into breaking ordinary pushes
on a future review pass.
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


class PushFlagSemanticsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="orch_pushsem_"))
        remote = self.tmp / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        for cmd in (["git", "init", "-q"],
                    ["git", "config", "user.email", "t@example.com"],
                    ["git", "config", "user.name", "t"],
                    ["git", "remote", "add", "origin", str(remote)]):
            subprocess.run(cmd, cwd=self.repo, check=True)
        (self.repo / "a.py").write_text("x = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-qm", "base"], cwd=self.repo, check=True)
        self.sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.repo,
                                  capture_output=True, text=True, check=True).stdout.strip()
        self.branch = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=self.repo,
                                     capture_output=True, text=True, check=True).stdout.strip()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _problem(self, cmd: str) -> str | None:
        return rules.push_authorization_problem(cmd, str(self.repo), self.sha)

    def test_a_dry_run_is_not_treated_as_no_verify(self) -> None:
        """`-n` is push's `--dry-run`. Refusing it would block a preview, not a bypass."""
        self.assertIsNone(self._problem(f"git push -n origin {self.branch}"),
                          "push -n is --dry-run and must stay authorized")

    def test_no_verify_is_inert_on_the_push_path(self) -> None:
        """It skips a git hook that is not the release control; ordinary pushes still pass."""
        self.assertIsNone(self._problem(f"git push --no-verify origin {self.branch}"))

    def test_ordinary_flags_still_pass(self) -> None:
        for cmd in (f"git push origin {self.branch}",
                    f"git push --quiet origin {self.branch}",
                    f"git push --atomic origin {self.branch}"):
            with self.subTest(cmd=cmd):
                self.assertIsNone(self._problem(cmd), f"ordinary push refused: {cmd}")

    def test_the_actually_dangerous_flags_are_still_refused(self) -> None:
        """The negative that matters: the deny-list must keep catching real bypasses."""
        for cmd in ("git push --mirror", "git push --al", "git push --forc origin main",
                    "git push -f origin main", "git push --delete origin x", "git push --tags"):
            with self.subTest(cmd=cmd):
                self.assertIsNotNone(self._problem(cmd), f"dangerous push authorized: {cmd}")


if __name__ == "__main__":
    unittest.main()
