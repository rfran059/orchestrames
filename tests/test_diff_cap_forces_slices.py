"""The diff cap must force reviewable slices, and say so usefully.

Two properties matter and neither is cosmetic:

  1. The cap is LOW ENOUGH that a change built as a monolith is refused. Raising it until anything
     fits turns the gate into a rubber stamp, which is exactly how a 1.03M-character diff once got
     released as a single review.
  2. The refusal must tell the agent HOW to split, from the diff it actually produced — how many
     commits, grouped by subsystem. "Split the change" is useless at the moment it is needed.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

from orchestrate import settings as S  # noqa: E402
from orchestrate.gates import _split_guidance  # noqa: E402
from orchestrate.gitstate import GitSnapshot  # noqa: E402


def _snap(total: int, seen: int, cap: int, status: str = "") -> GitSnapshot:
    return GitSnapshot(
        repo_root="/r", head="h", fingerprint="f",
        status_short=status, diff_stat="", diff_text="",
        truncated=total > cap, has_changes=True,
        diff_total_chars=total, diff_seen_chars=seen, max_diff_chars=cap,
    )


class CapForcesSlicesTests(unittest.TestCase):
    def test_the_default_cap_refuses_a_one_megabyte_change(self):
        """A change of the size that previously slipped through must NOT fit in one review."""
        self.assertLess(
            S.DEFAULT_MAX_DIFF_CHARS, 1_000_000,
            "the cap is large enough to admit the 1.03M-character diff that caused the original "
            "problem — a cap that accepts everything enforces nothing",
        )

    def test_the_cap_is_still_large_enough_for_a_real_subsystem_slice(self):
        """The bound must not be so small that an ordinary single-subsystem commit cannot pass."""
        self.assertGreaterEqual(
            S.DEFAULT_MAX_DIFF_CHARS, 200_000,
            "too small: a normal subsystem change would be refused and the gate would be unusable",
        )

    def test_the_cap_splits_a_one_megabyte_change_into_a_handful_of_commits(self):
        """At 500k a 1.03M change is 3 commits: split, but not into an absurd number of pieces."""
        need = -(-1_024_566 // S.DEFAULT_MAX_DIFF_CHARS)
        self.assertEqual(need, 3)

    def test_the_floor_cannot_be_configured_away(self):
        self.assertLessEqual(S.MIN_MAX_DIFF_CHARS, S.DEFAULT_MAX_DIFF_CHARS)
        self.assertGreaterEqual(S.MIN_MAX_DIFF_CHARS, 20_000)

    def test_guidance_names_a_commit_count(self):
        text = _split_guidance(_snap(1_025_955, 500_000, 500_000))
        self.assertIn("about 3 commits", text)

    def test_guidance_groups_by_subsystem_not_by_line(self):
        status = "\n".join([
            "M  delegation.py", "M  store.py",
            "M  dashboard/_aggregate.py", "M  dashboard/plugin_api.py",
            "M  desktop/plugin.js",
            "A  tests/test_new.py",
        ])
        text = _split_guidance(_snap(900_000, 250_000, 250_000, status))
        # The groups must be the real directory heads, largest first.
        self.assertIn("dashboard (2 files)", text)
        self.assertIn("tests (1", text)
        self.assertIn("desktop (1", text)
        # And it must warn off the slicing that actually breaks the suite.
        self.assertIn("NOT slice by line", text)

    def test_guidance_tells_the_agent_not_to_raise_the_cap(self):
        text = _split_guidance(_snap(900_000, 250_000, 250_000))
        self.assertIn("do not raise it", text.lower())

    def test_a_change_within_the_cap_is_not_truncated(self):
        snap = _snap(100_000, 100_000, 250_000)
        self.assertFalse(snap.truncated)
        self.assertFalse(snap.diff_truncated)

    def test_the_cap_travels_on_the_snapshot(self):
        """Without the cap on the snapshot the guidance cannot compute a commit count."""
        snap = _snap(900_000, 250_000, 250_000)
        self.assertEqual(snap.max_diff_chars, 250_000)

    def test_guidance_is_readable_with_no_status_lines(self):
        text = _split_guidance(_snap(900_000, 250_000, 250_000, status=""))
        self.assertIn("250,000", text)
        self.assertNotIn("Group by subsystem", text,
                         "with no file list there is nothing to group; it must not claim otherwise")


if __name__ == "__main__":
    unittest.main()
