"""A shell redirection is not an argument, and must not count as a push positional.

Observed live, on the released commit, while trying to push it:

    $ git push origin main 2>&1 | tail -8
    Blocked: "a single push may name one remote and one branch in the high lane"

`origin` and `main` are the only positionals; `2>&1` is a stderr redirect. The gate tokenised with a
plain `.split()`, so every redirect survived as an argument and tripped the `len(positionals) > 2`
check - a FALSE REFUSAL of exactly the command the release authorizes. Three spellings reproduced it
(`2>&1`, `> /dev/null`, `2> file`); `&> file` slipped through only because the token started with `&`.

HERMETIC: this builds its own tiny repository with an `origin` remote and a `main` branch. An earlier
version pointed at this checkout and was FLAKY - the gate resolves the branch through real git, so in a
full-suite run (many concurrent git calls) `rev-parse main` intermittently failed and the push was
refused for an unrelated reason. A guard that depends on ambient git state cannot tell its own bug from
git contention.

The danger of "fixing" this by loosening the positional rule is that a genuinely third positional (a
second branch, a second remote) must still be refused, and a refspec/force/delete must still be
refused. Both directions are pinned below.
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


def _git(*args: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True)


class RedirectIsNotAPositionalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.repo = Path(tempfile.mkdtemp(prefix="pushgate-repo-"))
        _git("init", "-q", "-b", "main", cwd=cls.repo)
        _git("config", "user.email", "t@example.invalid", cwd=cls.repo)
        _git("config", "user.name", "t", cwd=cls.repo)
        (cls.repo / "f.txt").write_text("x\\n", encoding="utf-8")
        _git("add", "-A", cwd=cls.repo)
        _git("commit", "-q", "-m", "init", cwd=cls.repo)
        _git("remote", "add", "origin", "https://example.invalid/x.git", cwd=cls.repo)
        cls.sha = _git("rev-parse", "HEAD", cwd=cls.repo).stdout.strip()

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls.repo, ignore_errors=True)

    def problem(self, command: str) -> str | None:
        return rules.push_authorization_problem(command, str(self.repo), self.sha)

    def test_an_ordinary_push_with_a_stderr_redirect_is_authorized(self) -> None:
        for cmd in (
            "git push origin main 2>&1",
            "git push origin main 2>&1 | tail -8",
            "git push origin main > /dev/null",
            "git push origin main 2> /tmp/err.log",
            "git push origin main &>/dev/null",
            "git push origin main >> /tmp/log",
        ):
            self.assertIsNone(self.problem(cmd), f"false refusal of an authorized push: {cmd!r}")

    def test_a_redirect_does_not_hide_a_second_branch(self) -> None:
        """The whole point: removing redirects must only make the count MORE accurate."""
        out = self.problem("git push origin main other 2>&1")
        self.assertIsNotNone(out, "a second branch slipped through behind a redirect")
        self.assertIn("one remote and one branch", out or "")

    def test_a_redirect_does_not_hide_a_force_or_a_refspec(self) -> None:
        self.assertIn("force", (self.problem("git push --force origin main 2>&1") or "").lower())
        self.assertIsNotNone(self.problem("git push origin main:main 2>&1"),
                             "a refspec slipped through behind a redirect")
        self.assertIsNotNone(self.problem("git push --all origin 2>&1"), "`--all` slipped through")

    def test_a_redirect_target_is_not_mistaken_for_a_branch(self) -> None:
        # `> main.log` is a FILE, not a branch. Counting it as a positional would refuse the push for
        # the wrong reason; dropping only the operator would leave `main.log` as a phantom argument.
        self.assertIsNone(self.problem("git push origin main > main.log"),
                          "the redirect TARGET was treated as a branch")
        self.assertIsNone(self.problem("git push origin main < input.txt"),
                          "an input redirect target was treated as a branch")

    def test_the_control_still_authorizes_and_still_refuses_extra_positionals(self) -> None:
        self.assertIsNone(self.problem("git push origin main"))
        self.assertIn("one remote and one branch",
                      self.problem("git push origin main extra") or "")


if __name__ == "__main__":
    unittest.main()
