"""Renaming an alias must not launder its spent allowance.

Sol (A): the exposed `alias_rename` operation moved the config keys but left the USAGE under the old
name. The provider meters by MODEL, so renaming an alias that had already spent its day refreshed
nothing upstream — it orphaned the local counter and started the new name at 0, letting the same model
be dispatched again past a cap it had already met.

`rename_alias_usage` closes that at the store, where the lock and the legacy mirror live.
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

from orchestrate.store import OrchestrateStore  # noqa: E402


class RenameCarriesUsageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="rename-usage-"))
        self.store = OrchestrateStore(data_dir=self.tmp / "data")

    def test_a_spent_daily_cap_is_still_spent_under_the_new_name(self) -> None:
        for _ in range(3):
            self.store.reserve_alias_slot("flint", 3, period="day")
        self.assertTrue(self.store.quota_status("flint", 3, period="day")["exhausted"])

        moved = self.store.rename_alias_usage("flint", "flint2")
        self.assertTrue(moved, "nothing was migrated, so the new name starts at 0")

        after = self.store.quota_status("flint2", 3, period="day")
        self.assertEqual(after["used"], 3, after)
        self.assertTrue(
            after["exhausted"],
            "the renamed alias looks FRESH, so the same provider model can be dispatched again past a "
            "cap it has already met — the rename laundered a spent allowance",
        )
        self.assertEqual(self.store.quota_status("flint", 3, period="day")["used"], 0,
                         "the old name kept its counter, so the usage is now double-recorded")

    def test_a_spent_monthly_cap_is_still_spent_under_the_new_name(self) -> None:
        self.store.reserve_alias_slot("beam", 2, period="month")
        self.store.reserve_alias_slot("beam", 2, period="month")
        self.store.rename_alias_usage("beam", "beam_2")
        after = self.store.quota_status("beam_2", 2, period="month")
        self.assertEqual(after["used"], 2, after)
        self.assertTrue(after["exhausted"], after)

    def test_usage_is_merged_not_dropped_when_both_names_exist(self) -> None:
        self.store.reserve_alias_slot("a", 9, period="day")
        self.store.reserve_alias_slot("b", 9, period="day")
        self.store.rename_alias_usage("a", "b")
        self.assertEqual(self.store.quota_status("b", 9, period="day")["used"], 2,
                         "counts were replaced instead of added — under-counting is the unsafe "
                         "direction because it exceeds a real cap")

    def test_renaming_to_the_same_name_is_a_noop(self) -> None:
        self.store.reserve_alias_slot("flint", 3, period="day")
        self.assertFalse(self.store.rename_alias_usage("flint", "flint"))
        self.assertEqual(self.store.quota_status("flint", 3, period="day")["used"], 1)

    def test_the_windowed_usage_follows_the_rename_and_the_old_name_is_clean(self) -> None:
        """A daily reservation lives in the windowed map; the rename must move it, not copy it."""
        self.store.reserve_alias_slot("flint", 3, period="day")
        moved = self.store.rename_alias_usage("flint", "flint2")
        self.assertIn("alias_requests_day", moved, moved)
        self.assertEqual(moved["alias_requests_day"], 1)
        self.assertEqual(self.store.quota_status("flint2", 3, period="day")["used"], 1)
        self.assertEqual(self.store.quota_status("flint", 3, period="day")["used"], 0,
                         "the counter was copied instead of moved, so usage is now double-recorded")
        # And the flat map, when it exists, is moved too (an old build reads THAT one).
        self.store.record_alias_dispatch("flint", 2)
        self.store.rename_alias_usage("flint", "flint3")
        counts = self.store.alias_request_counts()
        self.assertEqual(counts.get("flint3", 0), 2, counts)
        self.assertEqual(counts.get("flint", 0), 0, counts)


if __name__ == "__main__":
    unittest.main()
