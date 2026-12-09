"""A recorded reset-day policy must stop governing once the CONFIGURED cycle rolls over.

The monthly re-key migration consults the buckets booked by every reset day that has ever metered an
alias, because a day-11 charge (`2026-11`) is invisible to a day-4 reader (`2026-12`). That carryover
was UNBOUNDED, so it outlived the cycle it protected: exhausted under day 11, operator switches to day
4, and on July 4 the configured key is July while day 11 still names June — June's spent count refused
July admissions until the 11th even though Status reported the day-4 reset as having happened.

The transition is only real until the configured cycle rolls over once. These tests pin both
directions, because "stop carrying" and "keep carrying" are each wrong in the other's window.
"""
from __future__ import annotations

import datetime as dt
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PKG_PARENT = str(ROOT.parent)
if PKG_PARENT not in sys.path:
    sys.path.insert(0, PKG_PARENT)

from orchestrate import store as store_mod  # noqa: E402

UTC = dt.timezone.utc


def _keys(now: dt.datetime, reset_day: int, recorded_days: list[int], recorded_ts, **kw):
    return store_mod._month_key_candidates(
        now=now, reset_day=reset_day, recorded_reset_days=recorded_days,
        recorded_ts=recorded_ts, **kw)


class RecordedPolicyIsBoundedToItsCycle(unittest.TestCase):
    def test_a_policy_recorded_in_the_LIVE_cycle_still_carries(self):
        """Inside the cycle it protects, the history MUST be read — this is the upgrade case."""
        now = dt.datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
        # Recorded on Dec 8 under day 11: same cycle that day 4's window also covers (Dec 4 -> Jan 4).
        keys = _keys(now, 4, [11], dt.datetime(2026, 12, 8, 9, 0, tzinfo=UTC).timestamp())
        self.assertIn("2026-11", keys,
                      f"a charge booked under day 11 during THIS cycle must stay countable: {keys}")

    def test_a_policy_recorded_BEFORE_the_configured_cycle_NO_longer_carries(self):
        """After ONE configured rollover the recorded buckets describe a cycle that has ended."""
        now = dt.datetime(2027, 7, 4, 12, 0, tzinfo=UTC)
        keys = _keys(now, 4, [11], dt.datetime(2026, 12, 8, 9, 0, tzinfo=UTC).timestamp())
        self.assertNotIn("2027-06", keys,
                         f"June's exhausted bucket must NOT govern July admissions: {keys}")
        self.assertNotIn("2026-11", keys,
                         f"a six-month-old policy must not still be consulted: {keys}")
        self.assertIn("2027-07", keys, f"the configured key must still be read: {keys}")

    def test_a_STALE_history_does_not_refuse_a_fresh_cycle(self):
        """The bug as measured: a spent June bucket refused July, while Status said the reset happened."""
        now = dt.datetime(2027, 7, 4, 12, 0, tzinfo=UTC)
        keys = _keys(now, 4, [11], dt.datetime(2026, 12, 8, 9, 0, tzinfo=UTC).timestamp())
        stale = [k for k in keys if k.startswith("2027-06")]
        self.assertEqual(stale, [], f"no stale bucket may be consulted: {keys}")

    def test_no_recorded_history_means_only_configured_and_legacy(self):
        now = dt.datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
        keys = _keys(now, 11, [], None)
        self.assertIn("2026-12", keys, keys)
        self.assertIn("2026-11", keys, f"the default-day legacy key must still be read: {keys}")

    def test_a_malformed_timestamp_fails_OPEN_and_keeps_carrying(self):
        """Refusing carryover on unreadable input would silently reopen a spent cap. Keep carrying.

        The bucket is NOT derived from the read clock — that reintroduces the defect this section exists
        to remove (on Jan 11 a day-11 policy resolves to `2027-01` while the charge sits in `2026-12`).
        With no booking instant, every bucket that actually holds a count is preserved instead.
        """
        now = dt.datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
        for bad in ("nope", {}, []):
            keys = _keys(now, 4, [11], bad, known_buckets=["2026-11", "2026-12"])
            self.assertIn("2026-11", keys,
                          f"unreadable marker {bad!r} must not drop the migration: {keys}")
            self.assertIn("2026-12", keys,
                          f"every char-holding bucket must be preserved: {keys}")

    def test_a_DATEABLE_marker_does_NOT_consult_unrelated_buckets(self):
        """The complement: with a usable booking time, only genuinely live buckets are read.

        Otherwise "preserve everything" would be indistinguishable from never migrating at all.
        """
        now = dt.datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
        keys = _keys(now, 4, [11], dt.datetime(2026, 12, 8, 9, 0, tzinfo=UTC).timestamp(),
                     known_buckets=["2026-11", "2026-12"])
        # Every candidate here IS a bucket holding a count for this alias, and with cycle-qualified keys
        # each names a real cycle — the staleness rule (not key archaeology) decides which still count.
        # What must NOT happen is pulling in a key from outside the alias's own buckets.
        self.assertNotIn("2025-01", keys,
                         f"a bucket the alias never wrote must not be pulled in: {keys}")


if __name__ == "__main__":
    unittest.main()
