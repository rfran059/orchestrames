"""A plan approval must be bound to the ledger PATH, not only to its content.

`PLAN_HEADER` is canonical, so two freshly created ledgers are byte-identical and hash equal. Approval
was decided by `approved_fp == live_fp` alone, so project A's verdict for its own empty ledger also
certified project B's empty ledger — a plan that was never submitted to the judge.

Measured before the fix: A approved at 4602c0ec..., a brand-new B ledger hashed 4602c0ec..., and
plan_gate_problem(conv, cwd=B) returned None -> B could release on A's approval.

This is the same rule the diff fingerprint already enforces: approving one artifact must not approve a
different artifact that happens to look the same.
"""
from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

from orchestrate import planfile  # noqa: E402


class PlanApprovalIsPathBoundTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="orch_planpath_"))
        self.a = self.tmp / "A"
        self.b = self.tmp / "B"
        for d in (self.a, self.b):
            (d / "docs").mkdir(parents=True)
        self.ledger_a = planfile.ensure_plan(str(self.a))
        self.ledger_b = planfile.ensure_plan(str(self.b))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _approved_conv(self) -> dict:
        fp = planfile.parse_plan(self.ledger_a)["fingerprint"]
        return {
            "plan_required": True,
            "plan_approval_verdict": "approved",
            "plan_approval_fingerprint": fp,
            "plan_approval_path": str(self.ledger_a),
        }

    def test_two_fresh_ledgers_are_byte_identical(self) -> None:
        """The precondition that makes content-only binding unsafe."""
        fa = planfile.parse_plan(self.ledger_a)["fingerprint"]
        fb = planfile.parse_plan(self.ledger_b)["fingerprint"]
        self.assertEqual(fa, fb,
                         "the canonical header is identical, which is why path must be compared")

    def test_an_approval_does_not_transfer_to_a_different_project(self) -> None:
        conv = self._approved_conv()
        result = planfile.plan_gate(conv, cwd=str(self.b), enabled=True)
        self.assertNotEqual(result["state"], "approved",
                            "project B's ledger was never judged; A's verdict cannot certify it")
        self.assertFalse(result["ok"])
        self.assertIsNotNone(planfile.plan_gate_problem(conv, cwd=str(self.b), enabled=True))

    def test_a_different_path_reports_never_submitted_not_stale(self) -> None:
        """`stale` would imply re-running fixes it; nothing was ever judged for this path."""
        conv = self._approved_conv()
        result = planfile.plan_gate(conv, cwd=str(self.b), enabled=True)
        self.assertEqual(result["state"], "never_submitted")

    def test_the_same_ledger_still_approves(self) -> None:
        """The guard must not overfire: the approved project still passes."""
        conv = self._approved_conv()
        result = planfile.plan_gate(conv, cwd=str(self.a), enabled=True)
        self.assertEqual(result["state"], "approved")
        self.assertIsNone(planfile.plan_gate_problem(conv, cwd=str(self.a), enabled=True))

    def test_an_approval_without_a_recorded_path_still_works(self) -> None:
        """Conversations that predate the path binding keep their approval."""
        conv = self._approved_conv()
        conv.pop("plan_approval_path")
        result = planfile.plan_gate(conv, cwd=str(self.a), enabled=True)
        self.assertEqual(result["state"], "approved",
                         "no recorded path means the older content-only binding applies")


if __name__ == "__main__":
    unittest.main()
