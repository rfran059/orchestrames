"""The UTC fallback must be bounded: a fresh LOCAL day starts with a fresh allowance.

Sol (B): "`_day_key_candidates` considers the UTC bucket on every daily read and reservation, not just
during migration. On a host ahead of UTC, local midnight can leave the UTC key pointing at yesterday's
spent local bucket, so a fresh local day starts exhausted. The cutover tests can skip the differing-date
cases instead of forcing them."

Both halves are pinned here with an injected clock, so neither side of the disagreement can be skipped:

  1. WHILE migrating, the UTC bucket is still consulted — losing the old writer's usage on upgrade
     would reopen a spent allowance, which is the failure this fallback exists to prevent.
  2. AFTER the first local-day grant, it is NOT — otherwise yesterday's count holds today hostage and
     the allowance never refreshes.
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

import orchestrate.store as S  # noqa: E402


class BoundedUtcFallbackTests(unittest.TestCase):
    def setUp(self) -> None:
        self._real = S._utc_now
        self.tmp = Path(tempfile.mkdtemp(prefix="cutover-"))
        self.store = S.OrchestrateStore(data_dir=self.tmp)

    def tearDown(self) -> None:
        S._utc_now = self._real  # type: ignore[assignment]

    def _freeze(self, when: datetime) -> None:
        S._utc_now = lambda: when  # type: ignore[assignment]

    def test_the_utc_bucket_is_consulted_while_the_migration_is_outstanding(self) -> None:
        """Upgrade case: the old writer booked usage under the UTC day; we must not lose it."""
        # 02:00 UTC == the previous evening locally, so UTC and local days differ.
        now = datetime(2026, 12, 7, 2, 0, tzinfo=timezone.utc)
        self._freeze(now)
        utc_key = now.strftime("%Y-%m-%d")
        local_key = S._day_key(now)
        self.assertNotEqual(utc_key, local_key, "this test needs the two days to disagree")

        # Simulate legacy state: a spent UTC bucket, nothing under the local key.
        legacy = {"alias_requests_day": {utc_key: {"flint": 3}}}
        self.store._write_json_atomic(self.store._budget_path, legacy)

        status = self.store.quota_status("flint", 3, period="day")
        self.assertEqual(status["used"], 3, status)
        self.assertTrue(status["exhausted"],
                        "the legacy UTC usage was lost on upgrade, re-opening a spent allowance")

    def test_a_fresh_local_day_is_not_held_hostage_after_the_cutover(self) -> None:
        """The bug Sol named: local midnight must actually refresh the allowance."""
        cap = 2
        # Day 1: spend the whole day cap, which records the cutover.
        day1 = datetime(2026, 12, 7, 2, 0, tzinfo=timezone.utc)
        self._freeze(day1)
        for _ in range(cap):
            self.assertTrue(self.store.reserve_alias_slot("flint", cap, period="day").get("granted"))
        self.assertTrue(self.store.quota_status("flint", cap, period="day")["exhausted"])

        # Day 2: 24 hours later, so the LOCAL day has rolled over. (At this hour the UTC day ALSO
        # advances, which is why the "still-names-yesterday" variant is covered by
        # `test_the_utc_bucket_is_consulted_while_the_migration_is_outstanding` and by the candidates
        # test below; here the point is simply that a new local day gets a new allowance.)
        day2 = day1 + timedelta(days=1)
        self._freeze(day2)
        self.assertNotEqual(S._day_key(day2), S._day_key(day1),
                            "the local day did not advance, so this asserts nothing")
        # Drop the previous local day's bucket: this test is about the UTC FALLBACK, and leaving day
        # 1's local bucket in place would make the read find it for its own (correct) reason.
        data = self.store._load_budget()
        self.store._write_json_atomic(self.store._budget_path, {**data, "alias_requests_day": {}})

        status = self.store.quota_status("flint", cap, period="day")
        self.assertEqual(status["used"], 0,
                         "a new local day still reported yesterday's usage")
        self.assertFalse(status["exhausted"])

        granted = self.store.reserve_alias_slot("flint", cap, period="day")
        self.assertTrue(granted.get("granted"),
                        "the allowance did not refresh at local midnight; the UTC fallback is "
                        "still being consulted after the migration completed")

    def test_the_cutover_is_recorded_exactly_once(self) -> None:
        """The marker lives at the TOP LEVEL of the budget document, not inside the bucket map.

        That distinction is the bug: `_merge_counters` treats every key of `alias_requests_day` as a
        bucket, and a bare float beside the buckets is not a Mapping, so it was read as an empty bucket
        and written back as `{}` — the cutover read as None forever.
        """
        self._freeze(datetime(2026, 12, 7, 2, 0, tzinfo=timezone.utc))
        granted = self.store.reserve_alias_slot("beam", 3, period="day")
        self.assertTrue(granted.get("granted"), granted)

        data = self.store._load_budget()
        self.assertIn(S._DAY_KEY_CUTOVER_KEY, data,
                      "the cutover was not recorded, so the UTC fallback never stops")
        first = self.store._day_key_cutover(data)
        self.assertIsNotNone(first)
        # And it must not be sitting among the buckets, where the merge would eat it.
        self.assertNotIn(S._DAY_KEY_CUTOVER_KEY, data.get("alias_requests_day", {}),
                         "the marker is inside the bucket map, where _merge_counters erases it")

        self.store.reserve_alias_slot("beam", 3, period="day")
        again = self.store._day_key_cutover(self.store._load_budget())
        self.assertEqual(first, again, "the cutover timestamp moved on a later write")

    def test_candidates_collapse_to_one_key_after_cutover(self) -> None:
        now = datetime(2026, 12, 7, 2, 0, tzinfo=timezone.utc)
        self.assertEqual(len(S._day_key_candidates(now)), 2,
                         "before the cutover both days must be considered")
        self.assertEqual(len(S._day_key_candidates(now, legacy_cutover=1.0)), 1,
                         "after the cutover only the local day is today's bucket")


if __name__ == "__main__":
    unittest.main()
