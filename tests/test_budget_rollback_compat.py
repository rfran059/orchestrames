"""Rolling back after a budget write must NOT reopen a spent allowance.

Sol's severity-A: the in-memory payload is normalised onto `alias_requests*` and the legacy
`tier_requests*` keys are dropped on load, so a plain write persisted ONLY the new names. An older
build reads the OLD names — so one write, one rollback, and an exhausted cap looks brand new. A quota
reopening caused by an upgrade is the worst direction for this file to fail in.

The fix mirrors the counts back into the legacy keys on every write, so the file is readable by either
build in either direction. These tests read the file the way the OLD build does.
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

from orchestrate.store import OrchestrateStore, _day_key, _month_key  # noqa: E402


def legacy_reader_counts(path: Path, alias: str) -> tuple[int, int]:
    """Read usage EXACTLY the way HEAD (pre-rename) reads it, bucket-key first.

    The first version of this helper summed every value under the key, which accepted the FLAT
    `{alias: total}` shape that HEAD cannot read. HEAD computes a bucket key from its own clock and
    does `raw.get(bucket, {}).get(alias, 0)`; against a flat map of alias names that lookup finds
    nothing and reports used=0 for an exhausted cap. A helper that is more permissive than the real
    reader makes a broken mirror look correct, so this mirrors HEAD's actual lookup.
    """
    data = json.loads(path.read_text(encoding="utf-8"))

    def used(key: str, bucket: str) -> int:
        raw = data.get(key)
        if not isinstance(raw, dict):
            return 0
        inner = raw.get(bucket)
        if not isinstance(inner, dict):
            # HEAD would find nothing here. Returning 0 is the bug, so surface the shape instead.
            raise AssertionError(
                f"{key} is not keyed by bucket {bucket!r} (found {sorted(raw)[:4]}); HEAD's reader "
                f"does raw.get(<bucket>).get(<alias>) and would see 0 usage for a spent cap"
            )
        return int(inner.get(alias, 0) or 0)

    return used("tier_requests_day", _day_key()), used("tier_requests_month", _month_key())


class BudgetRollbackCompatTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="rollback-"))
        self.store = OrchestrateStore(data_dir=self.tmp / "data")
        self.budget = self.store._budget_path

    def test_a_daily_cap_stays_visible_to_an_old_build_after_a_write(self) -> None:
        r = self.store.reserve_alias_slot("flint", 3, period="day")
        self.assertTrue(r.get("granted"), r)
        day = json.loads(self.budget.read_text(encoding="utf-8"))
        self.assertTrue(day.get("alias_requests_day"), "the new build did not persist its own counter")
        legacy_day, _ = legacy_reader_counts(self.budget, "flint")
        self.assertEqual(
            legacy_day, 1,
            "after the upgrade write an OLD build would read 0 requests used and re-grant a spent "
            "daily allowance",
        )

    def test_a_monthly_cap_stays_visible_to_an_old_build_after_a_write(self) -> None:
        r = self.store.reserve_alias_slot("beam", 3, period="month")
        self.assertTrue(r.get("granted"), r)
        _, legacy_month = legacy_reader_counts(self.budget, "beam")
        self.assertEqual(legacy_month, 1,
                         "an old build would not see the monthly usage and would reopen the cap")

    def test_an_exhausted_cap_still_refuses_after_upgrade_write_and_rollback(self) -> None:
        """The end-to-end shape Sol asked for: spend the allowance, then read it as the old build."""
        for _ in range(3):
            self.store.reserve_alias_slot("flint", 3, period="day")
        q = self.store.quota_status("flint", 3, period="day")
        self.assertTrue(q["exhausted"], q)
        legacy_day, _ = legacy_reader_counts(self.budget, "flint")
        self.assertEqual(legacy_day, 3,
                         "the old build would see a partially-spent cap and re-grant requests")
        self.assertGreaterEqual(legacy_day, 3,
                                "an exhausted allowance must read as exhausted to the old build too")

    def test_the_mirror_does_not_alter_what_the_new_build_reads(self) -> None:
        """Non-vacuity: mirroring must be additive, not a second source of truth."""
        self.store.reserve_alias_slot("flint", 5, period="day")
        q = self.store.quota_status("flint", 5, period="day")
        self.assertEqual(q["used"], 1,
                         "the legacy mirror leaked back into the modern counter and double-counted")

    def test_a_budget_reset_still_mirrors(self) -> None:
        """A reset carries the daily/monthly counters forward, and the mirror must agree with that."""
        self.store.reserve_alias_slot("flint", 3, period="day")
        self.store.reset_budget(include_aliases=True)
        legacy_day, _ = legacy_reader_counts(self.budget, "flint")
        # The daily counter is deliberately NOT reset (it mirrors provider-side metering), so the
        # legacy mirror must still show it. If the mirror were dropped, an old build would see 0 and
        # re-grant an allowance the provider has already counted.
        self.assertEqual(legacy_day, 1,
                         "the reset dropped the legacy mirror, so an old build would reopen the cap")


if __name__ == "__main__":
    unittest.main()
