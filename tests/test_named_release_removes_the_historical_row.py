"""Round-10 judge finding (A): a NAMED release must act on the LEDGER ROW of the cycle it addresses.

A cycle-qualified key can address a cycle that has ENDED while its booking row is still on disk.
Judging authority by the LIVE window alone found no row there, so the release took the counter-only
branch: it decremented a leftover mirror, left the authoritative row charged, and reported
`released: true` / `capacity_restored: true` — "restored historical headroom" that no reader showed.
The booking then came back the moment a change of `billing_reset_day` re-keyed the live window to
include it. Measured on the staged build: releasing `2026-12@2026-12-04` on Jan 6 under reset day 4
returned `released: true, capacity_restored: true`, the row was still on disk, `used` read 0 under
day 4 and 1 under day 11 — the returned reservation was spent a second time.

The release now asks whether the ADDRESSED cycle holds a row (the key's own window, resolved from the
key itself, not from `now`) and removes THAT row by index. A charge with no ledger row at all — the
genuine counter-only historical write — still releases through the counter; that control is pinned
below so the fix cannot degrade into "always prefer the ledger".

The mutation that proves the regression is non-vacuous: skip the addressed-cycle lookup so the
counter-only branch handles a ledger-backed historical key again. The final assertion then fails with
the row still present and `used` back at 1 under reset day 11.
"""
from __future__ import annotations

import datetime as dt
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

from orchestrate.store import (  # noqa: E402
    OrchestrateStore, _cycle_key, _cycle_start_ts, _month_key,
)

UTC = dt.timezone.utc
ALIAS = "flint"
CAP = 10
MODEL = "recursive/flint-v1.1:free"
# Booked on Dec 20 under reset day 4: the grant returns `2026-12@2026-12-04`.
BOOK_NOW = dt.datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC)
# Released on Jan 6 under reset day 4: the live window is Jan 4 - Feb 4, so the Dec 20 booking is
# OUTSIDE it. Under reset day 11 the same instant sits inside Dec 11 - Jan 11.
RELEASE_NOW = dt.datetime(2027, 1, 6, 12, 0, 0, tzinfo=UTC)


def _bucket_at(when: dt.datetime, reset_day: int) -> str:
    return _cycle_key(_month_key(when, reset_day=reset_day),
                      _cycle_start_ts(when.timestamp(), reset_day=reset_day))


ORIGINAL_KEY = _bucket_at(BOOK_NOW, 4)
#: A genuinely counter-only historical write: the ledger never records a row for it.
COUNTER_ONLY_KEY = "2025-01"
#: ROUND 11 (A): the addressed cycle is Nov 4 - Dec 4. BOTH rows of the mixed-row regression are
#: filed under this SAME key — one genuinely booked inside the cycle, one stamped outside it.
ADDRESSED_KEY = "2026-11@2026-11-04"
IN_CYCLE_TS = dt.datetime(2026, 11, 20, 12, 0, 0, tzinfo=UTC).timestamp()
#: Outside Nov 4 - Dec 4 but INSIDE Jan 6's day-11 window (Dec 11 - Jan 11): live today, yet not a
#: booking of the cycle the key names.
OUTSIDE_CYCLE_TS = dt.datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC).timestamp()


class _StoreCase(unittest.TestCase):
    """A real data dir, a pinned clock and reset policy, and disk reads between steps."""

    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="release-r10-"))
        self._orig_models = OrchestrateStore.__dict__["_alias_model_ids"]
        OrchestrateStore._alias_model_ids = staticmethod(lambda alias: {MODEL})

    def tearDown(self) -> None:
        OrchestrateStore._alias_model_ids = staticmethod(self._orig_models)
        shutil.rmtree(self.dir, ignore_errors=True)

    def _write_budget(self, payload: dict) -> None:
        base = {"alias_requests": {}, "daily": {}, "weekly": {}, "total": 0}
        base.update(payload)
        (self.dir / "budget.json").write_text(json.dumps(base), encoding="utf-8")

    def _budget(self) -> dict:
        return json.loads((self.dir / "budget.json").read_text(encoding="utf-8"))

    def _rows(self) -> list:
        return list((self._budget().get("alias_bookings_month") or {}).get(ALIAS) or [])

    def _counter(self, bucket: str) -> int:
        raw = self._budget()
        return int(((raw.get("alias_requests_month") or {}).get(bucket) or {}).get(ALIAS, 0))

    def _call(self, fn, when: dt.datetime, reset_day: int):
        store = OrchestrateStore(data_dir=self.dir)
        with mock.patch.object(store, "_configured_reset_day", return_value=reset_day), \
             mock.patch("orchestrate.store._utc_now", return_value=when):
            return fn(store)

    def _used(self, when: dt.datetime, reset_day: int) -> int:
        return int(self._call(lambda s: s.quota_status(ALIAS, CAP, period="month"),
                              when, reset_day)["used"])


class ANamedReleaseActsOnTheEndedCyclesLedgerRow(_StoreCase):
    """The judge's exact sequence, asserted on the persisted document and after a fresh load."""

    def _reserve(self) -> dict:
        return self._call(lambda s: s.reserve_alias_slot(ALIAS, CAP, period="month"),
                          BOOK_NOW, 4)

    def test_1_the_returned_key_removes_the_row_and_claims_no_current_headroom(self) -> None:
        grant = self._reserve()
        self.assertTrue(grant.get("granted"), f"the grant must land: {grant}")
        self.assertEqual(grant.get("bucket"), ORIGINAL_KEY,
                         f"the fixture must grant under the day-4 key: {grant}")
        self.assertEqual(len(self._rows()), 1, f"one authoritative row: {self._rows()}")

        out = self._call(lambda s: s.release_alias_slot(ALIAS, CAP, month=ORIGINAL_KEY),
                         RELEASE_NOW, 4)

        rows = self._rows()
        self.assertEqual(
            rows, [],
            "the booking behind the addressed key must be REMOVED from the ledger, not left on "
            f"disk for a reset-day change to charge again: {rows}")
        self.assertEqual(
            self._counter(ORIGINAL_KEY), 0,
            "the counter for the addressed bucket follows the ledger and must go to zero: "
            f"{self._counter(ORIGINAL_KEY)}")
        # The bookkeeping half is a fact; the capacity claim is a separate question.
        self.assertTrue(out.get("row_removed"), f"a real mutation happened: {out}")
        self.assertFalse(
            out.get("released"),
            "an ended cycle's booking is not headroom in the CURRENT window; claiming the slot "
            f"came back is the defect: {out}")
        self.assertFalse(out.get("capacity_restored"), f"{out}")
        self.assertEqual(out.get("reason_code"), "outside_window",
                         f"the refusal must name the ended cycle, not a held floor: {out}")

    def test_2_the_released_booking_does_not_revive_after_a_reset_day_change_and_reload(self) -> None:
        grant = self._reserve()
        key = str(grant.get("bucket") or "")
        self.assertEqual(key, ORIGINAL_KEY, f"the fixture must grant under the day-4 key: {grant}")

        self._call(lambda s: s.release_alias_slot(ALIAS, CAP, month=key), RELEASE_NOW, 4)

        # A genuinely FRESH load (a new store over the same directory) on the same day and policy.
        self.assertEqual(self._used(RELEASE_NOW, 4), 0,
                         "the released booking must not be charged under the policy it was booked "
                         "against")
        # Now the policy change that re-keys Jan 6 to the Dec 11 - Jan 11 window, which CONTAINS the
        # Dec 20 booking. A counter-only "release" leaves the row here and it is charged again.
        self.assertEqual(
            self._used(RELEASE_NOW, 11), 0,
            "switching billing_reset_day back over the booking instant must not revive a RELEASED "
            "reservation: the row has to be gone from disk, not merely decremented in a counter")
        self.assertEqual(self._rows(), [],
                         f"and the ledger really holds no such booking: {self._rows()}")

    def test_4_a_same_cycle_row_under_another_spelling_is_refused_not_counter_decremented(self) -> None:
        """NO EXACT ROW, BUT THE CYCLE HOLDS ONE: refuse rather than mutate the counter.

        The addressed qualified key has a counter but no row of its own; the same cycle carries a
        booking under the bare month spelling (a carried balance / migrated aggregate). The release
        cannot tell WHICH booking it is returning, and a counter decrement would leave that row
        charged — the defect this change closes. The judge's rule allows refusing without mutating
        the counter when the row cannot be safely identified; this pins that direction.
        """
        self._write_budget({
            "alias_requests_month": {ORIGINAL_KEY: {ALIAS: 1}},
            "alias_bookings_month": {ALIAS: [
                {"at": BOOK_NOW.timestamp(), "bucket": "2026-12", "n": 1},
            ]},
        })
        out = self._call(lambda s: s.release_alias_slot(ALIAS, CAP, month=ORIGINAL_KEY),
                         RELEASE_NOW, 4)

        self.assertFalse(out.get("row_removed"),
                         f"nothing is removed when the booking cannot be identified: {out}")
        self.assertFalse(out.get("released"), f"{out}")
        self.assertFalse(out.get("capacity_restored"), f"{out}")
        self.assertEqual(out.get("reason_code"), "foreign_cycle_row",
                         f"the refusal must name the unidentifiable FOREIGN row: {out}")
        self.assertEqual(self._counter(ORIGINAL_KEY), 1,
                         "the counter must be UNTOUCHED — a decrement would report a slot while "
                         f"the row stays charged: {self._counter(ORIGINAL_KEY)}")
        self.assertEqual(len(self._rows()), 1, f"and the row stays: {self._rows()}")

    def test_3_the_stale_projection_counter_alone_cannot_charge_the_alias(self) -> None:
        """The grant also publishes a bare projection counter. It must not outlive the row.

        The ledger is authoritative once established, so a leftover `2026-12` projection must not
        make `used` read 1 under a day-11 window that includes the booking instant. This is the
        shape the mutation produces: the row survives while only the counter moves.
        """
        grant = self._reserve()
        key = str(grant.get("bucket") or "")
        self._call(lambda s: s.release_alias_slot(ALIAS, CAP, month=key), RELEASE_NOW, 4)
        raw = self._budget()
        # The projection the grant published is a copy, not a booking; it may remain, but every
        # reader must report the ledger's zero.
        self.assertEqual(
            int(((raw.get("alias_requests_month") or {}).get("2026-12") or {}).get(ALIAS, 0)),
            1, "the fixture's projection is still on disk — the read below is the real assertion")
        self.assertEqual(self._used(RELEASE_NOW, 11), 0,
                         "a projection is not a booking: the released charge must read as zero")


class AChargeWithNoLedgerRowStillUsesTheCounter(_StoreCase):
    """CONTROL: the fix must not become \"always prefer the ledger\".

    A historical bucket written STRAIGHT into the counters (a non-live grant never adds a ledger
    row) holds no booking, so its release is a counter decrement. If the new lookup treated every
    key that has a counter as ledger-backed, this would refuse instead of returning the slot.
    """

    def test_a_counter_only_historical_write_releases_through_the_counter(self) -> None:
        self._call(lambda s: s.reserve_alias_slot(ALIAS, CAP, month=COUNTER_ONLY_KEY,
                                                  period="month"), BOOK_NOW, 4)
        self._call(lambda s: s.reserve_alias_slot(ALIAS, CAP, month=COUNTER_ONLY_KEY,
                                                  period="month"), BOOK_NOW, 4)
        self.assertEqual(self._counter(COUNTER_ONLY_KEY), 2,
                         "two explicit historical grants land in the counter")
        self.assertEqual(self._rows(), [],
                         "a non-live grant records NO ledger row — the genuine counter-only shape")

        out = self._call(lambda s: s.release_alias_slot(ALIAS, CAP, month=COUNTER_ONLY_KEY),
                         RELEASE_NOW, 4)

        self.assertTrue(out.get("released"), f"the counter holds the charge: {out}")
        self.assertTrue(out.get("row_removed"), f"the counter decrement is the mutation: {out}")
        self.assertEqual(self._counter(COUNTER_ONLY_KEY), 1,
                         f"exactly one slot is returned: {self._counter(COUNTER_ONLY_KEY)}")
        self.assertEqual(self._rows(), [],
                         "and the ledger is still empty — the counter path must not invent a row")


class ANamedHistoricalReleaseSelectsTheAddressedCyclesRowFirst(_StoreCase):
    """ROUND 11 (A): identity is the cycle the KEY names, never today's live window.

    BOTH rows are filed under `2026-11@2026-11-04`, which names Nov 4 - Dec 4. One is a genuine
    booking of that cycle (Nov 20). The other is stamped Dec 20 — outside the addressed cycle — but
    on Jan 6 under reset day 11 it is inside the live Dec 11 - Jan 11 window. Resolving the row by
    LIVE membership first removed the Dec 20 row: it freed current headroom for a booking the caller
    never addressed and left the addressed Nov 20 booking on disk.

    The order under test: resolve the addressed cycle from the key -> find the row in THAT cycle ->
    only then ask whether that validated row is live today (to price the removal). The exact
    survivor is asserted, not merely a count.
    """

    def _seed_mixed_rows(self) -> None:
        self._write_budget({
            # Both bookings are charged under the addressed bucket; the counter is 2.
            "alias_requests_month": {ADDRESSED_KEY: {ALIAS: 2}},
            "alias_bookings_month": {ALIAS: [
                {"at": IN_CYCLE_TS, "bucket": ADDRESSED_KEY, "n": 1},    # the addressed booking
                {"at": OUTSIDE_CYCLE_TS, "bucket": ADDRESSED_KEY, "n": 1},  # live today, other cycle
            ]},
        })

    def test_the_addressed_booking_goes_and_the_live_outside_row_survives(self) -> None:
        self._seed_mixed_rows()
        used_before = self._used(RELEASE_NOW, 11)
        self.assertEqual(used_before, 1,
                         "only the Dec 20 row contributes to the Jan 6 / day-11 window")

        out = self._call(lambda s: s.release_alias_slot(ALIAS, CAP, month=ADDRESSED_KEY),
                         RELEASE_NOW, 11)

        # (a) THE EXACT PERSISTED SURVIVOR: the Dec 20 row, not the Nov 20 one.
        self.assertEqual(
            self._rows(),
            [{"at": OUTSIDE_CYCLE_TS, "bucket": ADDRESSED_KEY, "n": 1}],
            "the ADDRESSED cycle's Nov 20 row must be the one removed; a row that is live today "
            f"but filed outside that cycle is not the booking this key names: {self._rows()}")
        # (b) THE ADDRESSED COUNTER FOLLOWS ITS REMAINING ROWS (the survivor), not the pre-call 2.
        self.assertEqual(self._counter(ADDRESSED_KEY), 1,
                         "the addressed counter must reflect the surviving Dec 20 row: "
                         f"{self._counter(ADDRESSED_KEY)}")
        # The row half is a fact; the capacity claim is a separate question.
        self.assertTrue(out.get("row_removed"), f"a real row was returned: {out}")
        self.assertFalse(out.get("released"),
                         "the removed booking was never part of today's window, so no current "
                         f"slot came back: {out}")
        self.assertFalse(out.get("capacity_restored"), f"{out}")
        self.assertEqual(out.get("reason_code"), "outside_window", f"{out}")
        # (c) LIVE HEADROOM AFTER A RELOAD IS UNCHANGED — the Dec 20 row still charges the alias.
        self.assertEqual(out.get("headroom_before"), CAP - used_before, f"{out}")
        self.assertEqual(out.get("headroom_after"), CAP - used_before,
                         "live headroom must not move: the removed row was not live today")
        self.assertEqual(self._used(RELEASE_NOW, 11), used_before,
                         "removing a row from an ENDED cycle cannot move live usage: "
                         f"{used_before} -> {self._used(RELEASE_NOW, 11)}")
        # (d) A FRESH LOAD DOES NOT REVIVE THE REMOVED BOOKING. Nov 25 under reset day 4 is inside
        # the addressed Nov 4 - Dec 4 cycle; a counter-only "release" would leave the Nov 20 row
        # here and this read would be 1.
        self.assertEqual(
            self._used(dt.datetime(2026, 11, 25, 12, 0, 0, tzinfo=UTC), 4), 0,
            "the addressed booking must be gone from disk, not merely decremented in a counter")


class AnExplicitQualifiedKeyNeverBorrowsAnotherLiveRow(_StoreCase):
    """ROUND 12 (A): a qualified request resolves ONLY the row it names.

    On Dec 21 under reset day 11 the addressed key `2026-12@2026-12-11` has no row of its own; a Dec
    20 booking is filed under `2026-12@2026-12-04` and IS live in the addressed Dec 11 - Jan 11
    cycle. The old live fallback scanned for "any other live booking" and removed that foreign row —
    a booking the caller never addressed. The qualified contract has no fallback scan: a foreign-only
    situation refuses `foreign_cycle_row` and leaves the document byte-identical.
    """

    ADDRESSED = "2026-12@2026-12-11"
    FOREIGN = "2026-12@2026-12-04"

    def _seed_foreign_only(self) -> None:
        self._write_budget({
            "alias_requests_month": {self.ADDRESSED: {ALIAS: 1}, self.FOREIGN: {ALIAS: 1}},
            "alias_bookings_month": {ALIAS: [
                {"at": dt.datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC).timestamp(),
                 "bucket": self.FOREIGN, "n": 1},
            ]},
        })

    def test_4_the_foreign_row_is_refused_and_nothing_is_mutated(self) -> None:
        self._seed_foreign_only()
        before = (self.dir / "budget.json").read_text(encoding="utf-8")
        out = self._call(
            lambda s: s.release_alias_slot(ALIAS, CAP, month=self.ADDRESSED,
                                           request="qualified"),
            dt.datetime(2026, 12, 21, 12, 0, 0, tzinfo=UTC), reset_day=11)
        after = (self.dir / "budget.json").read_text(encoding="utf-8")

        self.assertEqual(out.get("request"), "qualified", f"{out}")
        self.assertEqual(out.get("reason_code"), "foreign_cycle_row",
                         f"only a foreign row exists, so the release must refuse: {out}")
        self.assertFalse(out.get("row_removed"), f"{out}")
        self.assertFalse(out.get("released"), f"{out}")
        self.assertFalse(out.get("capacity_restored"), f"{out}")
        self.assertEqual(after, before,
                         "a refused qualified release must not mutate a single persisted byte")
        self.assertEqual(len(self._rows()), 1, f"the foreign booking stays: {self._rows()}")
        self.assertEqual(self._counter(self.ADDRESSED), 1, "the addressed counter is untouched")
        self.assertEqual(self._counter(self.FOREIGN), 1, "the foreign counter is untouched")

    def test_5_no_row_at_all_refuses_no_booking(self) -> None:
        """With the ledger established but nothing for the addressed cycle, a qualified request is
        a no-op answer, not permission to decrement a counter or borrow a row."""
        self._write_budget({
            "alias_requests_month": {self.ADDRESSED: {ALIAS: 1}},
            "alias_bookings_month": {ALIAS: []},
        })
        before = (self.dir / "budget.json").read_text(encoding="utf-8")
        out = self._call(
            lambda s: s.release_alias_slot(ALIAS, CAP, month=self.ADDRESSED,
                                           request="qualified"),
            dt.datetime(2026, 12, 21, 12, 0, 0, tzinfo=UTC), reset_day=11)
        after = (self.dir / "budget.json").read_text(encoding="utf-8")

        self.assertEqual(out.get("reason_code"), "no_booking", f"{out}")
        self.assertFalse(out.get("row_removed"), f"{out}")
        self.assertEqual(after, before, "nothing may be mutated when there is no booking")
        self.assertEqual(self._counter(self.ADDRESSED), 1,
                         "the counter is not a licence to release without a row")


if __name__ == "__main__":
    unittest.main()
