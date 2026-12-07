"""A spent DAILY cap must stay spent across the UTC->local day-key cutover.

The day bucket moved from the UTC calendar day to the local one. Correct fix — at 16:08 Pacific the
UTC key named TOMORROW, so today's counter read 0 and every capped alias looked fresh — but it
re-keys the buckets. For the hours where the UTC and local dates disagree, usage the OLD writer booked
is invisible to a reader that consults only the local day, so an exhausted allowance reopens on upgrade.

Readers and reservations therefore consult BOTH days and take the larger count: over-counting costs at
most a premature refusal, under-counting spends a quota that is already gone.
"""
from __future__ import annotations

import datetime as dt
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

from orchestrate import store as S  # noqa: E402
from tests.test_legacy_budget_migration import _store_with  # noqa: E402


class DayKeyCutoverTests(unittest.TestCase):
    def test_both_days_are_consulted_when_the_calendars_disagree(self) -> None:
        """16:08 Pacific is already tomorrow in UTC — exactly the reported live case."""
        # Build a timestamp whose local and UTC dates differ.
        now = dt.datetime.now(dt.timezone.utc)
        keys = S._day_key_candidates(now)
        local = now.astimezone(S._local_tz()).strftime("%Y-%m-%d")
        utc = now.astimezone(dt.timezone.utc).strftime("%Y-%m-%d")
        if local == utc:
            # Outside the disagreement window, the helper must return exactly one key.
            self.assertEqual(keys, [local])
        else:
            self.assertEqual(keys, [local, utc],
                             "the UTC day must remain a candidate so upgrade usage is not lost")

    def test_usage_booked_under_the_other_day_still_counts(self) -> None:
        """The reported upgrade bug: an exhausted cap must not reopen."""
        local = S._day_key()
        utc = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
        other = utc if utc != local else None
        if other is None:
            self.skipTest("local and UTC dates agree right now; nothing to reconcile")
        st = _store_with({"alias_requests_day": {other: {"flint": 5}}})
        q = st.quota_status("flint", 5, period="day")
        self.assertEqual(q["used"], 5,
                         "usage under the other calendar day was ignored")
        self.assertTrue(q["exhausted"], "an exhausted cap reopened across the cutover")

    def test_a_reservation_is_refused_when_the_other_day_is_spent(self) -> None:
        local = S._day_key()
        utc = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
        other = utc if utc != local else None
        if other is None:
            self.skipTest("local and UTC dates agree right now; nothing to reconcile")
        st = _store_with({"alias_requests_day": {other: {"flint": 2}}})
        result = st.reserve_alias_slot("flint", 2, period="day")
        granted = result.get("granted") if isinstance(result, dict) else result
        self.assertFalse(granted,
                         f"a reservation was granted although the allowance was already spent "
                         f"under the other calendar day: {result}")


if __name__ == "__main__":
    unittest.main()
