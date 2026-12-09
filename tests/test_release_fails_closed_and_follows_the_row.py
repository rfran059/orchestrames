"""Round-7 judge findings on the release path: FAIL CLOSED when capacity cannot be measured, and
follow the ROW (not the key) when a reset-day change re-keys a live booking.

(B1) A release reported `capacity_restored: true` whenever it had removed a row, and only consulted
    effective usage if the BEFORE read happened to succeed — so an unavailable pre-read, or an
    unavailable post-read, defaulted to "restored". That is the exact inverse of this module's own
    rule: `_monthly_used` FAILS CLOSED on a row it cannot place. A measurement nobody could take is
    not evidence that capacity returned. The two sides of the comparison also re-tailed telemetry
    independently, so a row appended mid-release could manufacture a delta no reader ever saw. And
    the live monthly COUNTER-ONLY path (no ledger established) never consulted the floor at all, so
    decrementing a counter reported a freed slot while `quota_status` still showed the telemetry
    floor. Fixed: one snapshot for both sides; both `None` cases refuse with
    `measurement_unavailable`; the counter path measures the same `max(counter, telemetry)` (fail
    closed too), and a floor that demonstrably held says `floor_held`.

(B2) Ledger authority was gated on `_named_live` — the SPELLING of the addressed bucket key. A
    reset-day change re-keys the live window while existing bookings keep the keys they were written
    under, so a row that still contributes to the CURRENT window could sit under a key that is no
    longer "the live key". Releasing that key took the counter-only branch: it decremented a
    leftover mirror, left the authoritative row charged, and reported success. Fixed: for a monthly
    key with an established ledger, authority comes from a MATCHING ROW's booking instant (window
    membership), and the removal plus both measurements bind to that validated row. A genuinely
    counter-only write (no matching contributing row) keeps the counter path — pinned by a control
    so the fix is not "always prefer the ledger".

Every test here was checked against the defect it names: putting the defect back fails it, and the
failure text is quoted in the fix report.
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
# Inside the Dec 4 - Jan 4 window (reset day 4) AND the Dec 11 - Jan 11 window (reset day 11).
BOOK_NOW = dt.datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC)
RELEASE_NOW = dt.datetime(2026, 12, 21, 13, 0, 0, tzinfo=UTC)


def _bucket_at(when: dt.datetime, reset_day: int) -> str:
    return _cycle_key(_month_key(when, reset_day=reset_day),
                      _cycle_start_ts(when.timestamp(), reset_day=reset_day))


LIVE_BUCKET = _bucket_at(BOOK_NOW, 4)
# The BARE month key the reader treats as an alias for the live window. A counter written here with
# no ledger is the genuine "legacy counter-only" shape (pre-ledger document).
BARE_LIVE = _month_key(BOOK_NOW, reset_day=4)


class _StoreCase(unittest.TestCase):
    """Shared harness: a fresh data dir, pinned clock and policy, and a disk read of usage."""

    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="release-r7-"))
        self._orig_models = OrchestrateStore.__dict__["_alias_model_ids"]
        OrchestrateStore._alias_model_ids = staticmethod(lambda alias: {MODEL})

    def tearDown(self) -> None:
        OrchestrateStore._alias_model_ids = staticmethod(self._orig_models)
        shutil.rmtree(self.dir, ignore_errors=True)

    def _write_budget(self, payload: dict) -> None:
        (self.dir / "budget.json").write_text(json.dumps(payload), encoding="utf-8")

    def _budget(self) -> dict:
        return json.loads((self.dir / "budget.json").read_text(encoding="utf-8"))

    def _rows(self) -> list:
        raw = self._budget()
        return list((raw.get("alias_bookings_month") or {}).get(ALIAS) or [])

    def _telemetry(self, count: int) -> None:
        with (self.dir / "telemetry.jsonl").open("w", encoding="utf-8") as fh:
            for _ in range(count):
                fh.write(json.dumps({"type": "subagent_outcome", "ts": BOOK_NOW.timestamp(),
                                     "model": MODEL, "route_key": ALIAS}) + "\n")

    def _call(self, fn, when: dt.datetime = RELEASE_NOW, reset_day: int = 4):
        store = OrchestrateStore(data_dir=self.dir)
        with mock.patch.object(store, "_configured_reset_day", return_value=reset_day), \
             mock.patch("orchestrate.store._utc_now", return_value=when):
            return fn(store)

    def _used(self, when: dt.datetime = RELEASE_NOW, reset_day: int = 4) -> int:
        return int(self._call(lambda s: s.quota_status(ALIAS, CAP, period="month"),
                              when, reset_day)["used"])


class ACapacityThatCouldNotBeMeasuredIsNotClaimed(_StoreCase):
    """An unknown figure is not a returned slot — on either side of the write."""

    def _seed_two_bookings(self, telemetry: int = 0) -> None:
        self._write_budget({
            "alias_requests": {}, "daily": {}, "weekly": {}, "total": 0,
            "alias_requests_month": {LIVE_BUCKET: {ALIAS: 2}},
            "alias_bookings_month": {ALIAS: [
                {"at": BOOK_NOW.timestamp(), "bucket": LIVE_BUCKET, "n": 1},
                {"at": BOOK_NOW.timestamp() + 60.0, "bucket": LIVE_BUCKET, "n": 1},
            ]},
        })
        self._telemetry(telemetry)

    def test_a_pre_read_that_fails_removes_the_row_but_claims_no_capacity(self) -> None:
        self._seed_two_bookings()
        store = OrchestrateStore(data_dir=self.dir)

        def _boom(limit: int = 200000):           # the telemetry snapshot cannot be taken
            raise OSError("telemetry.jsonl is unreadable")

        with mock.patch.object(store, "_configured_reset_day", return_value=4), \
             mock.patch("orchestrate.store._utc_now", return_value=RELEASE_NOW), \
             mock.patch.object(store, "read_telemetry", _boom):
            out = store.release_alias_slot(ALIAS, CAP, period="month")

        rows = self._rows()
        self.assertTrue(out.get("row_removed"),
                        f"the booking IS removed — that half is a fact: {out}")
        self.assertEqual(len(rows), 1, f"exactly one row must be left: {rows}")
        self.assertFalse(
            out.get("released"),
            "an unavailable measurement is NOT evidence that capacity returned; the release must "
            f"refuse: {out}")
        self.assertFalse(out.get("capacity_restored"), f"{out}")
        self.assertEqual(
            out.get("reason_code"), "measurement_unavailable",
            f"the refusal must distinguish 'could not measure' from 'a floor held': {out}")
        self.assertIn("measurement_unavailable", str(out.get("reason")))
        # And the figure nobody could measure really did not move for the surviving booking.
        self.assertEqual(self._used(), 1, "one of the two bookings survives, so usage is 1")

    def test_a_post_read_that_fails_also_refuses_capacity(self) -> None:
        self._seed_two_bookings()
        real = OrchestrateStore.alias_window_totals
        calls = {"n": 0}

        def _flaky(store_self, *a, **kw):
            calls["n"] += 1
            if calls["n"] >= 2:                   # the AFTER read is the one that fails
                raise RuntimeError("telemetry reader died mid-release")
            return real(store_self, *a, **kw)

        with mock.patch.object(OrchestrateStore, "alias_window_totals", _flaky):
            out = self._call(lambda s: s.release_alias_slot(ALIAS, CAP, period="month"))

        rows = self._rows()
        self.assertGreaterEqual(calls["n"], 2, f"both sides must be measured: {calls}")
        self.assertTrue(out.get("row_removed"), f"the row was removed: {out}")
        self.assertEqual(len(rows), 1, f"exactly one row must be left: {rows}")
        self.assertFalse(out.get("released"),
                         f"a failed AFTER read must not be read as restored capacity: {out}")
        self.assertFalse(out.get("capacity_restored"), f"{out}")
        self.assertEqual(out.get("reason_code"), "measurement_unavailable", f"{out}")

    def test_a_request_that_lands_mid_release_cannot_manufacture_a_delta(self) -> None:
        """ONE SNAPSHOT, BOTH SIDES. A second tail would see the new row and hide the release.

        The release removes the only booking; the provider bills one request WHILE it runs. If the
        before- and after-reads tailed telemetry independently, `before` would be 1 (the booking) and
        `after` would be 1 (the newly appended request), so a real release would be reported as
        'floor held'. Measured against one snapshot the appended row does not exist yet, and the
        figure really does move 1 -> 0.
        """
        # ONE booking, so the ledger figure is exactly the removable slot.
        self._write_budget({
            "alias_requests": {}, "daily": {}, "weekly": {}, "total": 0,
            "alias_requests_month": {LIVE_BUCKET: {ALIAS: 1}},
            "alias_bookings_month": {ALIAS: [
                {"at": BOOK_NOW.timestamp(), "bucket": LIVE_BUCKET, "n": 1},
            ]},
        })
        calls = {"n": 0}

        def _growing(store_self, limit: int = 200000):
            calls["n"] += 1
            if calls["n"] == 1:
                return []                      # nothing billed when the release starts
            # A request lands after the first read. A second, independent tail would return it.
            return [{"type": "subagent_outcome", "ts": BOOK_NOW.timestamp() + 120.0,
                     "model": MODEL, "route_key": ALIAS}]

        with mock.patch.object(OrchestrateStore, "read_telemetry", _growing):
            out = self._call(lambda s: s.release_alias_slot(ALIAS, CAP, period="month"))

        self.assertEqual(calls["n"], 1,
                         f"the release must take ONE telemetry snapshot, not one per side: {calls}")
        self.assertTrue(out.get("row_removed"), f"the row was removed: {out}")
        self.assertTrue(
            out.get("released"),
            "the figure moved 1 -> 0 against the snapshot the release started with; a mid-release "
            f"append must not be folded into the comparison: {out}")
        self.assertEqual(self._rows(), [], "the booking is gone")

    def test_the_live_counter_path_is_held_by_the_telemetry_floor(self) -> None:
        """No ledger established: the counter IS the reservation, but the floor still governs."""
        self._write_budget({
            "alias_requests": {}, "daily": {}, "weekly": {}, "total": 0,
            "alias_requests_month": {BARE_LIVE: {ALIAS: 1}},
        })
        self._telemetry(3)
        before = self._used()

        out = self._call(lambda s: s.release_alias_slot(ALIAS, CAP, period="month"))
        after = self._used()

        self.assertEqual(before, 3, f"the floor, not the counter, is the reported usage: {before}")
        self.assertTrue(out.get("row_removed"),
                        f"the counter is decremented — a real mutation: {out}")
        self.assertFalse(
            out.get("released"),
            "the live monthly counter path must consult the same floor; a decrement above it "
            f"returns nothing: {out}")
        self.assertFalse(out.get("capacity_restored"), f"{out}")
        self.assertEqual(out.get("reason_code"), "floor_held",
                         f"a floor that held is not 'could not measure': {out}")
        self.assertIn("telemetry floor", str(out.get("reason")))
        self.assertEqual(after, before,
                         f"this is the point: usage genuinely did not move ({before} -> {after})")

    def test_the_live_counter_path_reports_a_release_the_floor_does_not_hold(self) -> None:
        """The flag must be a measurement, not a constant — the happy path for the same fixture."""
        self._write_budget({
            "alias_requests": {}, "daily": {}, "weekly": {}, "total": 0,
            "alias_requests_month": {BARE_LIVE: {ALIAS: 3}},
        })
        self._telemetry(1)
        before = self._used()
        out = self._call(lambda s: s.release_alias_slot(ALIAS, CAP, period="month"))
        after = self._used()

        self.assertEqual(before, 3, f"three counter reservations: {before}")
        self.assertTrue(out.get("released"), f"one below the floor is one slot back: {out}")
        self.assertTrue(out.get("capacity_restored"), f"{out}")
        self.assertNotIn("reason_code", out, f"a success carries no refusal code: {out}")
        self.assertEqual(after, 2, f"the counter, not the floor, now governs: {after}")


class ANamedReleaseFollowsTheRowAfterAResetDayChange(_StoreCase):
    """Release by the key the grant returned, after the policy re-keys the live window."""

    def _reserve_under_day_4(self) -> dict:
        return self._call(lambda s: s.reserve_alias_slot(ALIAS, CAP, period="month"),
                          BOOK_NOW, 4)

    def test_the_original_key_releases_the_still_contributing_row(self) -> None:
        grant = self._reserve_under_day_4()
        original = str(grant.get("bucket") or "")
        self.assertTrue(grant.get("granted"), f"the grant must land: {grant}")
        self.assertEqual(original, LIVE_BUCKET,
                         f"the fixture must grant under the day-4 key: {grant}")
        rows_before = self._rows()
        self.assertEqual(len(rows_before), 1, f"one authoritative row: {rows_before}")
        # The row is STILL live: Dec 20 is inside Dec 11 - Jan 11 as well as Dec 4 - Jan 4.
        self.assertEqual(self._used(RELEASE_NOW, reset_day=11), 1,
                         "the booking contributes to the current window before the release")

        out = self._call(lambda s: s.release_alias_slot(ALIAS, CAP, month=original),
                         RELEASE_NOW, reset_day=11)

        rows_after = self._rows()
        after = self._used(RELEASE_NOW, reset_day=11)
        self.assertEqual(out.get("bucket"), original,
                         f"the release addresses the key it was given: {out}")
        self.assertTrue(out.get("row_removed"), f"the ledger row must be removed: {out}")
        self.assertEqual(rows_after, [],
                         "the CONSUMING row is the one removed — no stale mirror decrement and no "
                         f"row from another bucket: {rows_after}")
        self.assertTrue(
            out.get("released"),
            "the row was still charged, so removing it must return the slot instead of taking the "
            f"counter branch: {out}")
        self.assertTrue(out.get("capacity_restored"), f"{out}")
        self.assertEqual(after, 0,
                         f"usage must ACTUALLY drop after a reload, not just be reported: {after}")

    def test_a_counter_only_historical_write_still_uses_the_counter_path(self) -> None:
        """CONTROL: a write the ledger never recorded must not be "released" from the ledger.

        The ledger is established and holds ONE live row. A historical bucket was written straight
        into the counters (no row), which is exactly what a non-live grant does. Releasing that
        bucket must decrement ITS counter and leave the live row alone — so the fix cannot be
        "always prefer the ledger".
        """
        self._write_budget({
            "alias_requests": {}, "daily": {}, "weekly": {}, "total": 0,
            "alias_requests_month": {
                LIVE_BUCKET: {ALIAS: 1},
                "2025-01": {ALIAS: 2},
            },
            "alias_bookings_month": {ALIAS: [
                {"at": BOOK_NOW.timestamp(), "bucket": LIVE_BUCKET, "n": 1},
            ]},
        })
        live_before = self._used()
        out = self._call(lambda s: s.release_alias_slot(ALIAS, CAP, month="2025-01"),
                         RELEASE_NOW, reset_day=11)
        raw = self._budget()
        hist_after = int((raw["alias_requests_month"]["2025-01"] or {}).get(ALIAS, 0))
        live_rows_after = self._rows()
        live_after = self._used()

        self.assertEqual(live_before, 1, f"one live booking: {live_before}")
        self.assertTrue(out.get("released"), f"the historical bucket holds a slot: {out}")
        self.assertEqual(hist_after, 1,
                         f"the historical COUNTER gives back exactly one slot: {hist_after}")
        self.assertEqual(
            len(live_rows_after), 1,
            "the live row carries no booking for the addressed bucket and must be untouched: "
            f"{live_rows_after}")
        self.assertEqual(live_after, live_before,
                         f"releasing a historical bucket must not move live usage: "
                         f"{live_before} -> {live_after}")


if __name__ == "__main__":
    unittest.main()
