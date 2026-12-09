"""A policy switch must be judged against when the policy LAST BOOKED usage, not the original upgrade.

The expiry bound on migration carryover compares a recorded marker's cycle with the live cycle. Using the
UPGRADE stamp (which never moves) meant a spend booked in a later cycle was judged against an install from
months earlier: metered in December, cap spent under day 11 on Jan 5, policy switched to day 4 on Jan 6 —
both January instants fall outside the December cycle, so the January spend was dropped even though they
are within one day-4 cycle. That is the most expensive direction: it reopens a spent allowance.

These drive REAL grants through `reserve_alias_slot`, reload the store between steps, and assert refusal
before the configured rollover and a fresh allowance after it.
"""
from __future__ import annotations

import datetime as dt
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
PKG_PARENT = str(ROOT.parent)
if PKG_PARENT not in sys.path:
    sys.path.insert(0, PKG_PARENT)

from orchestrate.store import OrchestrateStore  # noqa: E402

UTC = dt.timezone.utc
JAN5 = dt.datetime(2027, 1, 5, 12, 0, tzinfo=UTC)
JAN6 = dt.datetime(2027, 1, 6, 12, 0, tzinfo=UTC)
DEC20 = dt.datetime(2026, 12, 20, 12, 0, tzinfo=UTC)


class PolicySwitchUsesTheLastBooking(unittest.TestCase):
    def _store(self, tmp: Path) -> OrchestrateStore:
        return OrchestrateStore(data_dir=tmp)

    def _status(self, store, when, reset_day, cap=1000):
        with mock.patch.object(store, "_configured_reset_day", return_value=reset_day),              mock.patch("orchestrate.store._utc_now", return_value=when):
            return store.quota_status("flint", cap, period="month")

    def _reserve(self, store, when, reset_day, cap=1000, month=None):
        with mock.patch.object(store, "_configured_reset_day", return_value=reset_day), \
             mock.patch("orchestrate.store._utc_now", return_value=when):
            return store.reserve_alias_slot("flint", cap, month=month, period="month")

    def test_the_LATEST_booking_is_recorded_separately_from_the_upgrade(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            # First metered in December under day 11.
            self.assertTrue(self._reserve(self._store(tmp), DEC20, 11).get("granted"))
            # Then a spend in JANUARY under day 11 — a different cycle, same policy.
            self.assertTrue(self._reserve(self._store(tmp), JAN5, 11).get("granted"))
            marker = (json.loads((tmp / "budget.json").read_text(encoding="utf-8"))
                      .get("month_key_cutover") or {}).get("flint") or {}
        self.assertTrue(marker.get("ts"), f"the upgrade marker must survive: {marker}")
        self.assertTrue(marker.get("booked_ts"),
                        f"the LAST booking must be recorded, or the bound judges against the upgrade: "
                        f"{marker}")
        self.assertGreater(float(marker["booked_ts"]), float(marker["ts"]),
                           f"booked_ts must advance past the original install: {marker}")

    def test_a_DECEMBER_spend_falls_out_of_the_January_window_exactly(self):
        """Exact attribution after a policy switch: Dec 20 is NOT inside a window that opens Jan 4.

        This test previously asserted the OPPOSITE — that a Dec 20 booking and a Jan 5 booking, made
        under reset day 11, must jointly exhaust a day-4 window that opens Jan 4. That is the defect,
        not the guard: the day-4 cycle containing Jan 6 began on Jan 4, so the December booking belongs
        to a cycle that has ended. An aggregate could not tell the two apart because they shared one
        bucket with one timestamp, and the test then pinned the wrong answer. With per-booking rows the
        split is exact, and the January booking alone is what must hold.
        """
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            self.assertTrue(self._reserve(self._store(tmp), DEC20, 11, cap=2).get("granted"))
            self.assertTrue(self._reserve(self._store(tmp), JAN5, 11, cap=2).get("granted"))
            # Switch to day 4 the next day; the store RELOADS from disk. Read the STATUS FIRST — the
            # grant itself is a booking, so reading after it would count the very request under test.
            status = self._status(self._store(tmp), JAN6, 4, cap=2)
            res = self._reserve(self._store(tmp), JAN6, 4, cap=2)
        self.assertEqual(status.get("used"), 1,
                         f"only the Jan 5 booking is inside the Jan 4 window: {status}")
        self.assertTrue(res.get("granted"),
                        f"cap 2 with 1 in-window booking must grant, exactly: {res}")

    def test_a_JANUARY_spend_under_the_same_policy_is_still_refused(self):
        """The guard itself: a booking INSIDE the live window must still hold the cap."""
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            self.assertTrue(self._reserve(self._store(tmp), JAN5, 11, cap=1).get("granted"))
            res = self._reserve(self._store(tmp), JAN6, 4, cap=1)
        self.assertFalse(res.get("granted"),
                         f"a Jan 5 booking IS inside the Jan 4 window, so it must refuse: {res}")

    def test_AFTER_the_configured_rollover_the_allowance_returns(self):
        """The other half: carrying forever is equally wrong, so a later cycle must be fresh."""
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            self.assertTrue(self._reserve(self._store(tmp), DEC20, 11, cap=2).get("granted"))
            self.assertTrue(self._reserve(self._store(tmp), JAN5, 11, cap=2).get("granted"))
            # A full cycle later under day 4 — the January spend describes a cycle that has ENDED.
            later = dt.datetime(2027, 2, 10, 12, 0, tzinfo=UTC)
            res = self._reserve(self._store(tmp), later, 4, cap=2)
        self.assertTrue(res.get("granted"),
                        f"a spent previous cycle must not refuse a fresh one: {res}")


if __name__ == "__main__":
    unittest.main()
