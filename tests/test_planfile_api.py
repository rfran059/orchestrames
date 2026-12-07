"""Direct coverage for the planfile API that had none: find_plan, ensure_plan, transition_problem.

These are the create/read half of the plan ledger. The gate tests exercise `plan_gate`, which calls
into them, but nothing pinned their own contracts — so a change to resolution order or to the
create-once guarantee would have shown up only as a confusing gate failure.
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

from orchestrate import planfile  # noqa: E402


class PlanFileApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="planapi_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _git_repo(self) -> Path:
        repo = self.tmp / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        return repo

    # ---------------------------------------------------------------- find_plan
    def test_find_plan_is_none_until_one_exists(self) -> None:
        self.assertIsNone(planfile.find_plan(str(self.tmp)),
                          "a project with no ledger must report None, not invent a path")

    def test_find_plan_resolves_under_the_repo_root_from_a_subdirectory(self) -> None:
        """The ledger belongs to the REPO, so a nested cwd must not look for a nested ledger.

        Two resolvers disagreeing is how a commit gate reads a different plan than the agent wrote.
        """
        repo = self._git_repo()
        nested = repo / "src" / "deep"
        nested.mkdir(parents=True)
        ledger = repo / "docs" / "REQUEST-LEDGER.md"
        ledger.parent.mkdir(parents=True)
        ledger.write_text("# Request Ledger\n", encoding="utf-8")

        found = planfile.find_plan(str(nested))
        self.assertIsNotNone(found, "the repo-root ledger must be found from a subdirectory")
        self.assertEqual(found.resolve(), ledger.resolve())

    def test_an_override_that_does_not_exist_is_none_not_a_guess(self) -> None:
        """A configured plan_file names an exact file; falling back would silently ignore config."""
        self.assertIsNone(
            planfile.find_plan(str(self.tmp), override=str(self.tmp / "nope.md")))

    # -------------------------------------------------------------- ensure_plan
    def test_ensure_plan_creates_once_with_the_canonical_header(self) -> None:
        path = planfile.ensure_plan(str(self.tmp))
        self.assertTrue(path.is_file())
        first = path.read_text(encoding="utf-8")
        self.assertIn("Request Ledger", first)

        # A second call must not rewrite it — the create-once guarantee.
        path.write_text(first + "\n## R1 — mine\n\n**Status:** BUILD\n", encoding="utf-8")
        again = planfile.ensure_plan(str(self.tmp))
        self.assertEqual(again.resolve(), path.resolve())
        self.assertIn("## R1 — mine", again.read_text(encoding="utf-8"),
                      "ensure_plan truncated a ledger that already had content")

    def test_ensure_plan_returns_an_existing_ledger_untouched(self) -> None:
        ledger = self.tmp / "docs" / "REQUEST-LEDGER.md"
        ledger.parent.mkdir(parents=True)
        ledger.write_text("# Custom\n\n## R7 — theirs\n", encoding="utf-8")
        out = planfile.ensure_plan(str(self.tmp))
        self.assertEqual(out.read_text(encoding="utf-8"), "# Custom\n\n## R7 — theirs\n")

    # -------------------------------------------------------- append / transition
    def test_append_request_numbers_sequentially_and_is_idempotent(self) -> None:
        ledger = planfile.ensure_plan(str(self.tmp))
        first = planfile.append_request(ledger, title="one", body="do a thing")
        second = planfile.append_request(ledger, title="two", body="do another")
        self.assertNotEqual(first, second, "each request needs its own id")

        # The same title+body must not create a duplicate entry.
        before = ledger.read_text(encoding="utf-8")
        planfile.append_request(ledger, title="one", body="do a thing")
        after = ledger.read_text(encoding="utf-8")
        self.assertEqual(before, after, "a repeated append must be idempotent")

    def test_a_todo_cannot_jump_straight_to_done(self) -> None:
        """'Implemented and verified' must not be claimable without ever being built."""
        problem = planfile.transition_problem("TODO", "DONE")
        self.assertIsNotNone(problem, "TODO -> DONE must be refused")
        self.assertIn("BUILD", problem, "the refusal must name the step being skipped")

    def test_legal_and_illegal_transitions(self) -> None:
        self.assertIsNone(planfile.transition_problem("TODO", "BUILD"))
        self.assertIsNone(planfile.transition_problem("BUILD", "DONE"))
        self.assertIsNone(planfile.transition_problem("BUILD", "BUILD"),
                          "a no-op move is legal")
        self.assertIsNotNone(planfile.transition_problem("BUILD", "NONSENSE"),
                             "an unknown target status is refused")
        self.assertIsNotNone(planfile.transition_problem("WAT", "BUILD"),
                             "an unrecognised current status refuses every move")


if __name__ == "__main__":
    unittest.main()
