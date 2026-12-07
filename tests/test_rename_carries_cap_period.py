"""Renaming an alias must carry its CAP PERIOD, not just its counters.

Sol (A): "alias_rename moves the counters but does not move the effective cap window. Renaming
daily-capped flint to a new name leaves its usage in the daily map while routing defaults the new name
to monthly and reads zero. A legacy-only cap can also be left under the old name."

Moving the counters without the window re-opens the same cap by a different door, so this asserts the
END state the operator cares about: after renaming an exhausted alias, a reservation against the NEW
name is still refused.
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

from orchestrate.store import DEFAULT_ALIAS_CAP_PERIOD, OrchestrateStore  # noqa: E402


class RenameCarriesCapPeriodTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="rename-period-"))
        self.store = OrchestrateStore(data_dir=self.tmp / "data")

    def test_a_renamed_day_capped_alias_is_still_refused_after_rename(self) -> None:
        cap = 2
        for _ in range(cap):
            self.assertTrue(self.store.reserve_alias_slot("flint", cap, period="day").get("granted"))
        self.assertTrue(self.store.quota_status("flint", cap, period="day")["exhausted"])

        moved = self.store.rename_alias_usage("flint", "flint_renamed")
        self.assertTrue(moved, "usage did not move, so the new name starts fresh")

        # The decisive assertion: the renamed alias must still be REFUSED for its day.
        after = self.store.reserve_alias_slot("flint_renamed", cap, period="day")
        self.assertFalse(
            after.get("granted"),
            f"the renamed alias was granted ({after}) — the cap was laundered by the rename",
        )
        self.assertTrue(self.store.quota_status("flint_renamed", cap, period="day")["exhausted"])

    def test_the_usage_did_not_land_in_a_different_window(self) -> None:
        """Day usage must not be readable as the monthly figure, or vice versa."""
        self.store.reserve_alias_slot("beam", 5, period="day")
        self.store.rename_alias_usage("beam", "beam2")
        self.assertEqual(self.store.quota_status("beam2", 5, period="day")["used"], 1)
        self.assertEqual(self.store.quota_status("beam2", 5, period="month")["used"], 0,
                         "day usage leaked into the monthly window after the rename")

    def test_the_default_period_map_still_covers_the_canonical_names(self) -> None:
        """A rename does not edit the built-in map: it must keep naming the canonical aliases."""
        self.assertEqual(DEFAULT_ALIAS_CAP_PERIOD.get("flint"), "day")
        self.assertEqual(DEFAULT_ALIAS_CAP_PERIOD.get("beam"), "day")


if __name__ == "__main__":
    unittest.main()
