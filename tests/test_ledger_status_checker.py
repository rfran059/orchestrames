"""scripts/ledger-status.py must actually catch what it claims to catch.

The previous version printed "statuses are consistent" over a ledger it had only partially parsed: it
looked for `### R…` headings only, took the first backticked token in a table row, and accepted the
negation "not confirmed by the operator" as confirmation. A checker that reads a subset of the document
and reports clean is worse than no checker, because it certifies the thing it failed to read.

Each case here is a fixture that the checker MUST flag (or MUST allow). The assertions are on the exit
code and the reported problem, not on private internals.
"""

from __future__ import annotations

import importlib.util
import io
import contextlib
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "ledger-status.py"


def _load():
    spec = importlib.util.spec_from_file_location("ledger_status_under_test", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


class LedgerStatusChecker(unittest.TestCase):
    def _run(self, body: str) -> tuple[int, str]:
        mod = _load()
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "LEDGER.md"
            path.write_text(body, encoding="utf-8")
            mod.LEDGER = path
            sys.argv = ["ledger-status", "--check"]
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                rc = mod.main()
            return rc, buf.getvalue()

    # ---- must be caught -------------------------------------------------------------------
    def test_an_undefined_status_is_caught(self):
        rc, out = self._run("### R99 — x\n**Status:** `MAYBE`\n")
        self.assertEqual(rc, 1, out)
        self.assertIn("MAYBE", out)

    def test_a_done_with_no_evidence_is_caught(self):
        rc, out = self._run("### R98 — y\n**Status:** `DONE`\n")
        self.assertEqual(rc, 1, out)

    def test_a_NEGATED_confirmation_does_not_count(self):
        """\"not confirmed by the operator\" reads as confirmation to a naive regex."""
        rc, out = self._run("### R97 — y\n**Status:** `DONE` — not confirmed by the operator\n")
        self.assertEqual(rc, 1, out)

    def test_a_done_in_the_status_TABLE_is_caught(self):
        rc, out = self._run("### R96 — t\n| R96.1 | thing | `DONE` |\n")
        self.assertEqual(rc, 1, out)

    def test_an_undefined_status_in_the_TABLE_is_caught(self):
        rc, out = self._run("### R95 — t\n| R95.1 | thing | `SHIPPED` |\n")
        self.assertEqual(rc, 1, out)

    def test_a_SECOND_inline_status_is_validated(self):
        """R30 carries two statuses on one heading; the first version validated only the first."""
        rc, out = self._run("### R94 — a\n**Status:** `BUILD` — also `TURBO`\n")
        self.assertEqual(rc, 1, out)
        self.assertIn("TURBO", out)

    def test_a_secondary_inline_DONE_without_confirmation_is_caught(self):
        """A second `DONE` on the status line was only vocabulary-checked, so `BUILD` — also
        `DONE` passed --check while the primary was guarded."""
        rc, out = self._run("### R90 — a\n**Status:** `BUILD` — also `DONE`\n")
        self.assertEqual(rc, 1, out)
        self.assertIn("DONE", out)

    def test_a_heading_with_no_status_line_is_caught_as_missing(self):
        """A forgotten status must be reported, not folded into the defined `?` value."""
        rc, out = self._run("### R88 — x\nSome prose, but no status line at all.\n")
        self.assertEqual(rc, 1, out)
        self.assertIn("missing", out)

    def test_a_bare_DONE_in_a_non_status_table_column_is_caught(self):
        """A status-like token outside the status column is still a claim needing confirmation."""
        rc, out = self._run("### R86 — t\n| R86.1 | `DONE` | prose |\n")
        self.assertEqual(rc, 1, out)
        self.assertIn("DONE", out)

    # ---- must be allowed -----------------------------------------------------------------
    def test_a_done_with_recorded_confirmation_is_allowed(self):
        rc, out = self._run(
            "### R93 — z\n**Status:** `DONE` — operator confirmed: \"it works\"\n")
        self.assertEqual(rc, 0, out)

    def test_a_table_done_with_recorded_confirmation_is_allowed(self):
        rc, out = self._run("### R92 — t\n| R92.1 | thing | `DONE` — operator observed it working |\n")
        self.assertEqual(rc, 0, out)

    def test_a_confirmation_that_reports_FAILURE_is_not_evidence(self):
        """\"confirmed that it does not work\" name-checked the confirmation verb and passed."""
        for bad in ("### R90 — z\n**Status:** `DONE` — operator confirmed that it does not work\n",
                    "### R89 — z\n**Status:** `DONE` — operator confirmed it is still broken\n",
                    "### R88 — z\n**Status:** `DONE` — operator observed a regression\n"):
            with self.subTest(fixture=bad.splitlines()[1]):
                rc, out = self._run(bad)
                self.assertEqual(rc, 1, out)

    def test_positive_prose_BEFORE_the_confirmation_is_not_evidence(self):
        """"tests passed, operator confirmed receipt" states no outcome of the confirmation."""
        rc, out = self._run(
            "### R90 — z\n**Status:** `DONE` — tests passed, operator confirmed receipt\n")
        self.assertEqual(rc, 1, out)

    def test_SUFFIXED_request_ids_are_parsed_and_validated(self):
        """Sol's finding: the checker skipped `R16a`/`R30b`, so split claims were never validated.

        A split row is still a claim. Omitting suffixed ids made the tally smaller than the document and
        reported "consistent" while an invalid status on such a row went unnoticed.
        """
        doc = "\n".join([
            "| Request | Subject | Status |",
            "|---|---|---|",
            "| R16a | per-alias ceiling | `VERIFIED-TEST` |",
            # An UNDEFINED status on a suffixed row must be caught, not skipped.
            "| R16b | fifth dispatch refused | `TOTALLY-MADE-UP` |",
            "| R30b | smaller commits | `TODO` |",
        ])
        # Drive the REAL entry point: an undefined status on a suffixed row must fail the check.
        rc, out = self._run(doc)
        self.assertEqual(rc, 1, f"the invalid status must be caught: {out}")
        self.assertIn("TOTALLY-MADE-UP", out,
                      f"the offending status must be named: {out}")

        # And a fully valid suffixed document must pass, so the ids are genuinely COUNTED rather than
        # silently skipped (a skipped row would also "pass", which is the bug).
        ok_doc = "\n".join([
            "| Request | Subject | Status |",
            "|---|---|---|",
            "| R16a | per-alias ceiling | `VERIFIED-TEST` |",
            "| R30b | smaller commits | `TODO` |",
        ])
        rc2, out2 = self._run(ok_doc)
        self.assertEqual(rc2, 0, f"a valid suffixed document must pass: {out2}")
        self.assertRegex(out2, r"TOTAL\s+2",
                         f"both suffixed rows must be counted in the tally: {out2}")

    def test_TOTAL_counts_statuses_carried_in_an_index_table(self):
        """A ledger that moves per-request statuses into a table must not report TOTAL 0.

        Counting only `**Status:**` lines reported zero entries for a real 34-claim ledger, which reads
        as "nothing here" — a false statement about the document itself.
        """
        rc, out = self._run(
            "## Requests\n\n| R1 | a | `BUILD` |\n| R2 | b | `VERIFIED-TEST` |\n")
        self.assertEqual(rc, 0, out)
        self.assertRegex(out, r"TOTAL\s+2\b", out)

    def test_unrelated_positive_prose_beside_a_confirmation_is_not_evidence(self):
        """"operator confirmed X; tests passed" does not record that the operator SAW it work."""
        rc, out = self._run(
            "### R89 — z\n**Status:** `DONE` — operator confirmed the report was received; tests passed\n")
        self.assertEqual(rc, 1, out)

    def test_a_BARE_confirmation_is_not_evidence(self):
        """"operator confirmed" states WHO checked, not what they found.

        `confirmed` was in both the confirmation and the outcome vocabulary, so one word satisfied both
        halves and a claim with no result attached was certified.
        """
        rc, out = self._run("### R88 — z\n**Status:** `DONE` — operator confirmed\n")
        self.assertEqual(rc, 1, out)

    def test_an_observation_with_no_RESULT_is_not_evidence(self):
        """"operator observed it" states no outcome, so it cannot certify that the thing works."""
        rc, out = self._run("### R87 — z\n**Status:** `DONE` — operator observed it\n")
        self.assertEqual(rc, 1, out)

    def test_a_build_only_ledger_is_clean(self):
        rc, out = self._run("### R91 — t\n**Status:** `BUILD`\n")
        self.assertEqual(rc, 0, out)

    def test_a_secondary_inline_DONE_with_confirmation_is_allowed(self):
        rc, out = self._run(
            "### R89 — a\n**Status:** `BUILD` — also `DONE` — operator confirmed: \"it works\"\n")
        self.assertEqual(rc, 0, out)

    def test_an_explicit_question_mark_status_is_allowed_not_missing(self):
        """`?` is a defined value ('interpretation unclear'), not a forgotten status line."""
        rc, out = self._run("### R87 — x\n**Status:** `?`\n")
        self.assertEqual(rc, 0, out)

    def test_a_request_index_row_with_NO_status_is_reported(self):
        """A row of the authoritative index must carry a status.

        This row is not a discussion note: it names a request (R85.1) and says nothing about its state,
        which silently drops a claim from the tally. The old expectation here was rc=0 — i.e. the checker
        CERTIFIED a document with an unclassified request.
        """
        rc, out = self._run(
            "### R85 — t\n**Status:** `TODO`\n| R85.1 | discussion only, no status here |\n")
        self.assertEqual(rc, 1, out)
        self.assertIn("R85.1", out, f"the unclassified row must be named: {out}")

    def test_a_row_may_carry_SEVERAL_scoped_statuses(self):
        """R12 states a `VERIFIED-LIVE` context claim AND a `BUILD` model/parallelism claim.

        Recording only the last token tallied the qualifier in place of the leading claim, so the
        primary claim vanished from the report entirely.
        """
        rc, out = self._run(
            "| Request | Subject | Status |\n|---|---|---|\n"
            "| R12 | context | `VERIFIED-LIVE` for the context claim; `BUILD` for model ownership |\n")
        self.assertEqual(rc, 0, out)
        self.assertIn("VERIFIED-LIVE", out,
                      f"the LEADING scoped claim must be recorded, not just the qualifier: {out}")


if __name__ == "__main__":
    unittest.main()
