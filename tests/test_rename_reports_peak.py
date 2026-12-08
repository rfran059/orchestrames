"""A rename must report the PEAK bucket count, not the sum across day keys.

One reservation can legitimately appear under two daily buckets while the UTC->local day-key
migration is outstanding: `_write_budget` publishes the rollback mirror under the UTC day (what an
older build reads) and keeps the bucket the modern counters used, and `_load_budget` merges that
mirror back with `max`. Summing the buckets therefore counted a single reservation once per spelling.

Measured before the fix: one `reserve_alias_slot("flint", 3, period="day")` made
`rename_alias_usage("flint", "flint2")` report `alias_requests_day: 2` — the local 2026-12-07 bucket
plus its UTC 2026-12-08 twin — and the test that caught it only failed during the hours when UTC and
local are on different dates.

`max` is the conflict rule every other reader of this map already applies: `_merge_counters._pick`,
the mirror's own `per_alias_total`, and `quota_status`.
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


class RenameReportsPeakNotSumTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="rename-peak-"))
        self.store = OrchestrateStore(data_dir=self.tmp / "data")

    def tearDown(self) -> None:
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_one_reservation_reports_one(self) -> None:
        self.store.reserve_alias_slot("flint", 3, period="day")
        moved = self.store.rename_alias_usage("flint", "flint2")
        self.assertEqual(moved.get("alias_requests_day"), 1,
                         f"one reservation was reported as {moved.get('alias_requests_day')} — the "
                         "same count is being picked up under both the local and the UTC day key")

    def test_three_reservations_report_three(self) -> None:
        for _ in range(3):
            self.store.reserve_alias_slot("flint", 3, period="day")
        moved = self.store.rename_alias_usage("flint", "flint2")
        self.assertEqual(moved.get("alias_requests_day"), 3)

    def test_the_new_name_carries_the_whole_allowance(self) -> None:
        """The peak still has to be the TRUE count, or a rename would launder the spent allowance."""
        for _ in range(3):
            self.store.reserve_alias_slot("flint", 3, period="day")
        self.store.rename_alias_usage("flint", "flint2")
        after = self.store.quota_status("flint2", 3, period="day")
        self.assertEqual(after["used"], 3, after)
        self.assertTrue(after["exhausted"], after)
        self.assertEqual(self.store.quota_status("flint", 3, period="day")["used"], 0)


if __name__ == "__main__":
    unittest.main()
