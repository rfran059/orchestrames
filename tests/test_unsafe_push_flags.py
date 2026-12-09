"""Unsafe push flags on the release gate.

Recovered from the lost source (only ``tests/__pycache__/test_unsafe_push_flags.cpython-314.pyc``
survived a git reset; source mtime 2026-12-07 16:12:19). That compiled module asserted that
``git push --no-verify`` and ``git push -n`` were refused like any other unsafe push flag.
That assertion is WRONG on the push path and is deliberately NOT restored:

  * On ``git push``, ``-n`` is ``--dry-run``, not ``--no-verify`` (``git push -h`` lists
    ``-n, --[no-]dry-run`` and ``--no-verify  bypass pre-push hook`` as SEPARATE options),
    so refusing it blocks a harmless preview.
  * ``--no-verify`` only skips a repository pre-push hook; this gate runs as a Hermes
    ``pre_tool_call`` hook, so no control depends on it. ``core.hooksPath`` is unset and no
    non-sample hooks are installed in this repo.

Pinned as *allowed* by ``tests/test_push_flag_semantics.py`` (``test_a_dry_run_is_not_treated_as_no_verify``,
``test_no_verify_is_inert_on_the_push_path``), committed in 5af17af after the bytecode's source mtime.

Dropped as duplicates of that module / the push-gate tests in ``tests/test_orchestrate.py``:
  * ``test_the_ordinary_push_is_still_authorized`` (plain ``git push origin <branch>`` authorized) —
    already covered by ``test_push_flag_semantics.test_ordinary_flags_still_pass`` and the authorized
    cases in ``test_orchestrate``'s push-gate tests.

Kept:
  * ``test_force_clustered_with_dry_run_is_still_refused`` — ``git push -fn origin <branch>`` is
    refused because it carries ``-f`` (force); the cluster must not slip through even though ``-n``
    alone is a harmless dry run. Not otherwise asserted verbatim anywhere.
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


class UnsafePushFlagTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="orch_pushflag_"))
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

    def test_force_clustered_with_dry_run_is_still_refused(self) -> None:
        """``-fn`` carries ``-f`` (force); the cluster must still be refused even though
        ``-n`` alone is a harmless dry run."""
        cmd = f"git push -fn origin {self.branch}"
        with self.subTest(cmd=cmd):
            self.assertIsNotNone(self._problem(cmd), f"{cmd!r} must be refused as unsafe")

    # SEPARATE from the recovered module: these forms are refused by `_UNSAFE_PUSH_FLAGS` but had no
    # assertion anywhere, so a future edit to the tuple could have dropped one silently. Enumerating the
    # whole list here makes the tuple and the behaviour inseparable.
    REFUSED_FORMS = (
        "--all", "--mirror", "--tags", "--force", "-f", "--force-with-lease",
        "--delete", "-d", "--prune", "--set-upstream", "-u", "--follow-tags",
    )

    def test_every_listed_unsafe_flag_is_refused(self) -> None:
        for flag in self.REFUSED_FORMS:
            cmd = f"git push {flag} origin {self.branch}"
            with self.subTest(flag=flag):
                self.assertIsNotNone(
                    self._problem(cmd),
                    f"{cmd!r} must be refused: {flag!r} is in _UNSAFE_PUSH_FLAGS")

    def test_the_force_refspec_shorthand_is_refused(self) -> None:
        """`+<refspec>` is force semantics without any flag token, so the parser must catch the `+`."""
        cmd = f"git push origin +{self.branch}"
        with self.subTest(cmd=cmd):
            self.assertIsNotNone(self._problem(cmd), f"{cmd!r} must be refused as unsafe")

    def test_abbreviated_long_flags_are_refused(self) -> None:
        """Git accepts unambiguous prefixes (`--tag` for `--tags`); the classifier must match them,
        otherwise typing fewer letters bypasses the list."""
        for flag in ("--tag", "--mir", "--set-up", "--fol"):
            cmd = f"git push {flag} origin {self.branch}"
            with self.subTest(flag=flag):
                self.assertIsNotNone(
                    self._problem(cmd),
                    f"{cmd!r} must be refused: {flag!r} abbreviates a listed unsafe flag")

    def test_ordinary_pushes_are_not_caught_by_the_net(self) -> None:
        """The counterpart: a net that refuses everything proves nothing. These must pass, including
        `-n` (push's dry run) and `--no-verify` (inert here — see the module docstring)."""
        for cmd in (f"git push origin {self.branch}",
                    f"git push --atomic origin {self.branch}",
                    f"git push -n origin {self.branch}",
                    f"git push --dry-run origin {self.branch}",
                    f"git push --no-verify origin {self.branch}"):
            with self.subTest(cmd=cmd):
                self.assertIsNone(
                    self._problem(cmd),
                    f"{cmd!r} must be allowed — refusing it would break an ordinary push")