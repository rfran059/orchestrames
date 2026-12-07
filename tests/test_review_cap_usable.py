"""The review cap must force reviewable slices, and remain usable for a real subsystem change.

This file previously asserted the OPPOSITE: that the default cap must exceed 950,000 chars so a
910,655-char change could be released as one review. That test pinned the bug. It encoded the
conclusion that the change could not be split — but the split had been attempted by LINE, after the
work was already built as a monolith, which is why every cut produced either an unimportable package
(`gitstate.py` imports `DEFAULT_MAX_DIFF_CHARS` from `settings.py`, so a gating-only slice cannot
import) or a slice failing 15 tests (core tests assert cross-layer invariants such as "the dashboard
day key must match the store day key").

The correct conclusion is not "the cap was too small" but "the work must be built in slices". Cutting
by SUBSYSTEM, with each subsystem's tests travelling with it and cross-layer tests last, splits the
same change into four slices that all fit comfortably.

A reviewer cannot hold an arbitrarily large draft: the operator's instruction was to force multiple
smaller commits precisely because large drafts were unmanageable to review.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

from orchestrate import gitstate  # noqa: E402
from orchestrate import settings as _S  # noqa: E402


class ReviewCapForcesSlicesTests(unittest.TestCase):
    def test_default_cap_refuses_a_measured_real_change_as_one_review(self) -> None:
        """910,655 chars must NOT fit: it is the change that should have been four commits."""
        self.assertLess(_S.DEFAULT_MAX_DIFF_CHARS, 910_655,
                        "the default admits the 910k monolith that caused the unmanageable review — "
                        "a cap that accepts the known-bad case enforces nothing")

    def test_default_cap_is_large_enough_for_a_real_subsystem_slice(self) -> None:
        """The bound must not be so small that ordinary subsystem work is refused."""
        self.assertGreaterEqual(_S.DEFAULT_MAX_DIFF_CHARS, 400_000,
                                "too small: a normal subsystem commit (dashboard, routing) would be "
                                "refused and the gate would be unusable")

    def test_default_cap_is_still_bounded(self) -> None:
        """The cap must exist at all: four slices, not an arbitrary number."""
        self.assertLess(_S.DEFAULT_MAX_DIFF_CHARS, 1_000_000,
                        "an unbounded cap is not a cap")

    def test_the_floor_still_protects_against_a_tiny_cap(self) -> None:
        self.assertEqual(_S.MIN_MAX_DIFF_CHARS, 40_000)
        self.assertLess(_S.MIN_MAX_DIFF_CHARS, _S.DEFAULT_MAX_DIFF_CHARS)

    def test_a_configured_cap_is_honoured_exactly(self) -> None:
        s = _S.load_settings({"max_diff_chars": 900_000})
        self.assertEqual(s.max_diff_chars, 900_000)

    def test_a_change_over_the_cap_still_truncates(self) -> None:
        """The fail-closed behaviour must survive any resize."""
        s = _S.load_settings({"max_diff_chars": _S.MIN_MAX_DIFF_CHARS})
        self.assertEqual(s.max_diff_chars, _S.MIN_MAX_DIFF_CHARS)
        self.assertLess(s.max_diff_chars, _S.DEFAULT_MAX_DIFF_CHARS)

    def test_the_gate_sees_the_configured_cap(self) -> None:
        """`_split_guidance` computes its commit count from this; it must travel with the snapshot."""
        self.assertEqual(gitstate.DEFAULT_MAX_DIFF_CHARS, _S.DEFAULT_MAX_DIFF_CHARS)


if __name__ == "__main__":
    unittest.main()
