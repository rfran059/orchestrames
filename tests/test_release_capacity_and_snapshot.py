"""A release must report RESTORED CAPACITY truthfully, and must not straddle a rollover.

Two judge findings are pinned here.

(B) RELEASE SUCCESS IS NOT PROOF A SLOT WAS FREED. `release_alias_slot` treated a successful row
    removal as "one live slot came back". `quota_status` reports `max(reservations, telemetry)`, so
    when the provider has already billed at least the remaining local total, the telemetry floor holds
    effective usage at exactly the same value. The release then claimed capacity that the very next
    read contradicted. The fix measures effective usage on both sides of the removal and returns the
    weaker, truthful answer (`released: false`, `row_removed: true`, a reason) when it did not move.

(C) TWO CLOCKS ACROSS A ROLLOVER. Release resolved the addressed bucket and the live classification
    from one reading of the clock, then captured a fresh clock (and a fresh reset policy) for row
    validation. If a rollover landed between the two, the fallback scan — "any other row live in this
    window" — looked for rows in the NEXT window and consumed one belonging to it, while the window
    that authorised the release kept its charge. The fix derives every value from ONE snapshot.

Both tests fail against the code as it was before each fix (verified by reverting them; the failure
text is quoted in the fix report).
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
RESET_DAY = 4
MODEL = "recursive/flint-v1.1:free"
NOW = dt.datetime(2026, 12, 6, 12, 0, 0, tzinfo=UTC)


def _bucket_at(when: dt.datetime) -> str:
    return _cycle_key(_month_key(when, reset_day=RESET_DAY),
                      _cycle_start_ts(when.timestamp(), reset_day=RESET_DAY))


LIVE_BUCKET = _bucket_at(NOW)
NOV_BUCKET = _bucket_at(dt.datetime(2026, 11, 20, 12, 0, 0, tzinfo=UTC))
DEC_BUCKET = _bucket_at(dt.datetime(2026, 12, 5, 12, 0, 0, tzinfo=UTC))


class ReleaseUnderATelemetryFloorReportsTheWeakerTruth(unittest.TestCase):
    """The removal is real; the capacity is not. Both are reported."""

    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="release-floor-"))
        self._orig = OrchestrateStore.__dict__["_alias_model_ids"]
        OrchestrateStore._alias_model_ids = staticmethod(lambda alias: {MODEL})

    def tearDown(self) -> None:
        OrchestrateStore._alias_model_ids = staticmethod(self._orig)
        shutil.rmtree(self.dir, ignore_errors=True)

    def _bookings(self, count: int) -> None:
        (self.dir / "budget.json").write_text(json.dumps({
            "alias_requests": {}, "daily": {}, "weekly": {}, "total": 0,
            "alias_requests_month": {LIVE_BUCKET: {ALIAS: count}},
            "alias_bookings_month": {ALIAS: [
                {"at": NOW.timestamp(), "bucket": LIVE_BUCKET, "n": 1} for _ in range(count)
            ]},
        }), encoding="utf-8")

    def _telemetry(self, count: int) -> None:
        with (self.dir / "telemetry.jsonl").open("w", encoding="utf-8") as fh:
            for _ in range(count):
                fh.write(json.dumps({"type": "subagent_outcome", "ts": NOW.timestamp(),
                                     "model": MODEL, "route_key": "flint"}) + "\n")

    def _rows(self) -> list:
        raw = json.loads((self.dir / "budget.json").read_text(encoding="utf-8"))
        return list((raw.get("alias_bookings_month") or {}).get(ALIAS) or [])

    def _call(self, fn):
        store = OrchestrateStore(data_dir=self.dir)
        with mock.patch.object(store, "_configured_reset_day", return_value=RESET_DAY), \
             mock.patch("orchestrate.store._utc_now", return_value=NOW):
            return fn(store)

    def _used(self) -> int:
        return int(self._call(lambda s: s.quota_status(ALIAS, CAP, period="month"))["used"])

    def test_a_floor_that_holds_usage_refuses_to_claim_a_freed_slot(self) -> None:
        self._bookings(1)
        # THREE provider requests already billed this month; one local booking remains. Usage is 3
        # either way, so removing the booking cannot return capacity.
        self._telemetry(3)
        before = self._used()
        out = self._call(lambda s: s.release_alias_slot(ALIAS, CAP, period="month"))
        after = self._used()
        rows = self._rows()

        self.assertEqual(before, 3, f"the floor, not the single booking, is the reported usage: {before}")
        self.assertTrue(out.get("row_removed"),
                        f"the booking IS removed — that half is a fact: {out}")
        self.assertEqual(rows, [], f"the row really was removed: {rows}")
        self.assertFalse(
            out.get("released"),
            "effective usage did not move, so the call must NOT report a freed slot: "
            f"{out}")
        self.assertFalse(out.get("capacity_restored"), f"{out}")
        self.assertTrue(out.get("reason"), f"a weaker result must say why: {out}")
        self.assertEqual(
            after, before,
            f"this is the whole point: usage genuinely did not move ({before} -> {after})")

    def test_a_floor_below_the_ledger_still_reports_the_release(self) -> None:
        """The flag must be a measurement, not a constant: three bookings and one telemetry row."""
        self._bookings(3)
        self._telemetry(1)
        before = self._used()
        out = self._call(lambda s: s.release_alias_slot(ALIAS, CAP, period="month"))
        after = self._used()
        self.assertEqual(before, 3, f"three bookings: {before}")
        self.assertTrue(out.get("released"), f"one booking fewer is one slot back: {out}")
        self.assertTrue(out.get("capacity_restored"), f"{out}")
        self.assertEqual(after, 2, f"the ledger, not the floor, now governs: {after}")


class AReleaseCannotConsumeTheNextWindowsRow(unittest.TestCase):
    """A rollover between the bucket resolution and the row scan must not move the release.

    The fixture has one booking in the NOVEMBER window and one in the DECEMBER window. The clock is
    advanced artificially after the first three reads — which is exactly the shape the old code had:
    bucket + liveness resolved from the first read, row validation from the fourth.
    """

    NOV_NOW = dt.datetime(2026, 11, 30, 12, 0, 0, tzinfo=UTC)
    DEC_NOW = dt.datetime(2026, 12, 5, 12, 0, 0, tzinfo=UTC)

    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="release-rollover-"))
        (self.dir / "budget.json").write_text(json.dumps({
            "alias_requests": {}, "daily": {}, "weekly": {}, "total": 0,
            "alias_requests_month": {
                NOV_BUCKET: {ALIAS: 1},
                DEC_BUCKET: {ALIAS: 1},
            },
            "alias_bookings_month": {ALIAS: [
                {"at": dt.datetime(2026, 11, 20, 12, 0, 0, tzinfo=UTC).timestamp(),
                 "bucket": NOV_BUCKET, "n": 1},
                {"at": dt.datetime(2026, 12, 5, 9, 0, 0, tzinfo=UTC).timestamp(),
                 "bucket": DEC_BUCKET, "n": 1},
            ]},
        }), encoding="utf-8")

    def tearDown(self) -> None:
        shutil.rmtree(self.dir, ignore_errors=True)

    def _rows(self) -> list:
        raw = json.loads((self.dir / "budget.json").read_text(encoding="utf-8"))
        return [r for r in ((raw.get("alias_bookings_month") or {}).get(ALIAS) or [])
                if isinstance(r, dict)]

    def _used(self, when: dt.datetime) -> int:
        store = OrchestrateStore(data_dir=self.dir)
        with mock.patch.object(store, "_configured_reset_day", return_value=RESET_DAY), \
             mock.patch("orchestrate.store._utc_now", return_value=when):
            return int(store.quota_status(ALIAS, CAP, period="month")["used"])

    def _release_over_a_rollover(self) -> dict:
        """Any read AFTER the first is already the next day.

        The release must resolve its window, its bucket, its liveness answer and its row bounds from
        ONE clock reading; a second reading is a different window entirely. Under one snapshot every
        derived value describes November. Under the old per-use reads the window that authorises the
        release is November while the window used to validate rows is December.
        """
        calls = {"n": 0}

        def clock() -> dt.datetime:
            calls["n"] += 1
            return self.NOV_NOW if calls["n"] == 1 else self.DEC_NOW

        store = OrchestrateStore(data_dir=self.dir)
        with mock.patch.object(store, "_configured_reset_day", return_value=RESET_DAY), \
             mock.patch("orchestrate.store._utc_now", side_effect=clock):
            return store.release_alias_slot(ALIAS, CAP, period="month")

    def test_a_release_stays_inside_the_window_that_authorised_it(self) -> None:
        before_nov = self._used(self.NOV_NOW)
        before_dec = self._used(self.DEC_NOW)
        out = self._release_over_a_rollover()
        after_nov = self._used(self.NOV_NOW)
        after_dec = self._used(self.DEC_NOW)
        rows = self._rows()
        buckets = sorted(str(r.get("bucket")) for r in rows)

        self.assertEqual(before_nov, 1, f"one November booking: {before_nov}")
        self.assertEqual(before_dec, 1, f"one December booking: {before_dec}")
        self.assertEqual(
            out.get("bucket"), NOV_BUCKET,
            f"the release addresses the window it resolved: {out}")
        self.assertEqual(
            buckets, [DEC_BUCKET],
            "the NOVEMBER booking is the one this release returns; the DECEMBER row belongs to the "
            f"next window and must survive: {rows}")
        self.assertEqual(
            after_dec, before_dec,
            "the next window's usage must not move: consuming its row is the defect — a booking no "
            f"caller asked to return, released into a window that never counted it "
            f"({before_dec} -> {after_dec}, ledger={rows})")
        self.assertEqual(
            after_nov, before_nov - 1,
            f"the window that authorised the release is the one that gives the slot back: "
            f"{before_nov} -> {after_nov}")


if __name__ == "__main__":
    unittest.main()
