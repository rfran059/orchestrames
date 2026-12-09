"""A release with no ledger row must report FAILURE. Reporting success returns nothing.

`release_alias_slot` called `_ledger_remove` and ignored its result, then derived `released` from the
raw counters. That is a different question, and it is wrong exactly where the ledger matters:

  * A grant released from an ABSORBED legacy balance leaves the qualified counter positive while the
    surviving AUTHORITATIVE row sits under the BARE key. The next release takes the
    qualified-counter branch, `_ledger_remove` finds no row for that bucket, and the call still
    returned `released: True` — a slot reported as returned while usage never moved.
  * A daily/non-ledger release must keep behaving exactly as before, so that path is pinned here
    too rather than merely left untested.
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
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

from orchestrate.store import OrchestrateStore, _month_key  # noqa: E402

UTC = dt.timezone.utc
CAP = 5


def _at(*a) -> dt.datetime:
    return dt.datetime(*a, tzinfo=UTC)


class ASecondReleaseDoesNotClaimASlotItNeverReturned(unittest.TestCase):
    """Release drives off row removal, so an empty ledger is a FAILED release, not a success."""

    def _budget(self, tmp: Path) -> dict:
        return json.loads((tmp / "budget.json").read_text(encoding="utf-8"))

    def _used(self, tmp: Path) -> int:
        return int(OrchestrateStore(data_dir=tmp)
                   .quota_status("flint", CAP, period="month")["used"])

    def test_releasing_past_the_ledger_reports_false_and_leaves_usage_alone(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            live = _month_key()
            # A pre-upgrade file: 1 carried in the bare live month, no ledger rows at all.
            (tmp / "budget.json").write_text(json.dumps({
                "alias_requests": {}, "daily": {}, "weekly": {}, "total": 0,
                "alias_requests_month": {live: {"flint": 1}},
            }), encoding="utf-8")
            store = OrchestrateStore(data_dir=tmp)
            carried = int(store.quota_status("flint", CAP, period="month")["used"])
            grant = store.reserve_alias_slot("flint", CAP, period="month")
            after_grant = self._used(tmp)
            # RELEASE THE LIVE GRANT. This is the release that legitimately returns one slot.
            first = OrchestrateStore(data_dir=tmp).release_alias_slot("flint", CAP, period="month")
            after_first = self._used(tmp)
            # THE SECOND RELEASE ADDRESSES THE SAME QUALIFIED BUCKET, which now has no row — the
            # surviving authoritative row is the CARRIED one. Before the fix this decremented the
            # leftover qualified counter and reported success while the row it never touched kept
            # charging; the row-removal path instead returns that carried booking.
            second = OrchestrateStore(data_dir=tmp).release_alias_slot("flint", CAP, period="month")
            after_second = self._used(tmp)
            # NOW THERE ARE NO ROWS LEFT. Anything further is a phantom release, and it must say so
            # instead of decrementing a counter nothing reads.
            third = OrchestrateStore(data_dir=tmp).release_alias_slot("flint", CAP, period="month")
            after_third = self._used(tmp)
            disk = self._budget(tmp)

        self.assertEqual(carried, 1, f"the carried balance must read as 1: {carried}")
        self.assertTrue(grant.get("granted"), f"cap 5 with 1 carried must grant: {grant}")
        self.assertEqual(after_grant, 2, f"1 carried + 1 granted = 2: {after_grant}")
        self.assertTrue(first.get("released"), f"the live grant must be released: {first}")
        self.assertEqual(after_first, 1,
                         f"one release removes ONE booking, leaving the carried balance: "
                         f"{after_first}")
        self.assertTrue(second.get("released"),
                        f"the carried row is live in this window and must be the booking released: "
                        f"{second}")
        self.assertEqual(after_second, 0,
                         f"the second release removes the carried booking: {after_second}")
        self.assertFalse(
            third.get("released"),
            f"the ledger is EMPTY, so a release has no row to remove and must NOT report success: "
            f"{third} (usage was {after_second}, "
            f"ledger={disk.get('alias_bookings_month')})")
        self.assertTrue(third.get("reason"),
                        f"a refused release must say why: {third}")
        self.assertEqual(after_third, after_second,
                         f"a refused release must not change usage: {after_second} -> {after_third}")

    def test_the_refusal_survives_a_round_trip_through_disk(self):
        """The property is about PERSISTED usage, not the in-memory dict."""
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            (tmp / "budget.json").write_text(json.dumps({
                "alias_requests": {}, "daily": {}, "weekly": {}, "total": 0,
                "alias_requests_month": {_month_key(): {"flint": 2}},
            }), encoding="utf-8")
            OrchestrateStore(data_dir=tmp).reserve_alias_slot("flint", CAP, period="month")
            # 2 carried + 1 granted = 3 bookings, so exactly three releases can succeed.
            results = [OrchestrateStore(data_dir=tmp)
                       .release_alias_slot("flint", CAP, period="month") for _ in range(4)]
            reloaded = OrchestrateStore(data_dir=tmp).quota_status("flint", CAP, period="month")
            raw = json.loads((tmp / "budget.json").read_text(encoding="utf-8"))
        self.assertEqual([bool(r.get("released")) for r in results],
                         [True, True, True, False],
                         f"three bookings means three released slots and then a refusal: {results}")
        self.assertEqual(reloaded.get("used"), 0,
                         f"every booking was released exactly once: {reloaded}")
        self.assertEqual(raw.get("alias_bookings_month"), {"flint": []},
                         f"the ledger is empty, so nothing may be re-derived from a counter: {raw}")


class AnAbsorbedLegacyBalanceIsReleasedByItsSurvivingRow(unittest.TestCase):
    """The charge may sit under a DIFFERENT bucket that is live in the SAME window — remove that row.

    After a reset-day change the carried spend survives as a row under the bare December key while
    the grant addresses `2027-01@2027-01-04`. Both are live in Jan 4 - Feb 4, so a release that
    addresses the qualified key must remove the surviving row instead of reporting success and
    decrementing a counter nothing reads.
    """

    def _call(self, store, fn, when, reset_day):
        with mock.patch.object(store, "_configured_reset_day", return_value=reset_day), \
             mock.patch("orchestrate.store._utc_now", return_value=when):
            return fn()

    def _status(self, tmp: Path, when, reset_day=4):
        store = OrchestrateStore(data_dir=tmp)
        return self._call(store, lambda: store.quota_status("flint", 3, period="month"),
                          when, reset_day)

    def test_a_release_finds_the_row_under_the_bare_key(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            (tmp / "budget.json").write_text(json.dumps({
                "alias_requests": {}, "daily": {}, "weekly": {}, "total": 0,
                "alias_requests_month": {"2026-12": {"flint": 2}},
                "month_key_cutover": {"flint": {
                    "ts": _at(2026, 12, 20).timestamp(),
                    "booked_ts": _at(2027, 1, 5).timestamp(),
                    "reset_day": 11, "history": [11]}},
            }), encoding="utf-8")
            grant = self._call(OrchestrateStore(data_dir=tmp),
                               lambda: OrchestrateStore(data_dir=tmp)
                               .reserve_alias_slot("flint", 3, period="month"),
                               _at(2027, 1, 6, 12), 4)
            after_grant = self._status(tmp, _at(2027, 1, 6, 12))
            first = self._call(OrchestrateStore(data_dir=tmp),
                               lambda: OrchestrateStore(data_dir=tmp)
                               .release_alias_slot("flint", 3, period="month"),
                               _at(2027, 1, 6, 13), 4)
            after_first = self._status(tmp, _at(2027, 1, 6, 13))
            second = self._call(OrchestrateStore(data_dir=tmp),
                                lambda: OrchestrateStore(data_dir=tmp)
                                .release_alias_slot("flint", 3, period="month"),
                                _at(2027, 1, 6, 14), 4)
            after_second = self._status(tmp, _at(2027, 1, 6, 14))
        self.assertTrue(grant.get("granted"), f"2 of 3 must grant: {grant}")
        self.assertEqual(after_grant.get("used"), 3, f"2 carried + 1 granted: {after_grant}")
        self.assertTrue(first.get("released"), f"the new booking must be releasable: {first}")
        self.assertEqual(after_first.get("used"), 2,
                         f"one release returns one slot, leaving the carried 2: {after_first}")
        self.assertTrue(second.get("released"),
                        f"the carried row is still live in this window and must be releasable: "
                        f"{second}")
        self.assertEqual(after_second.get("used"), 1,
                         f"the second release removes ONE carried booking: {after_second}")


class TheDailyCounterPathIsUnchanged(unittest.TestCase):
    """No ledger for daily windows: releases must behave exactly as they always did."""

    def test_a_daily_double_release_still_refuses_the_second(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            OrchestrateStore(data_dir=tmp).reserve_alias_slot("flint", 10, period="day")
            first = OrchestrateStore(data_dir=tmp).release_alias_slot("flint", 10, period="day")
            second = OrchestrateStore(data_dir=tmp).release_alias_slot("flint", 10, period="day")
            used = OrchestrateStore(data_dir=tmp).quota_status("flint", 10, period="day")["used"]
        self.assertTrue(first.get("released"), f"the reservation must be returned: {first}")
        self.assertFalse(second.get("released"),
                         f"an empty day holds nothing to release: {second}")
        self.assertEqual(used, 0, f"usage must not go below zero: {used}")


if __name__ == "__main__":
    unittest.main()
