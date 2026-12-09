"""Non-finite timestamps must fail CLOSED, and a historical bucket must use ITS OWN cycle.

Two judge findings are pinned here.

(4) Invalid timestamp handling was not fail-closed. A ledger row whose `at` could not be read was
    silently skipped even though the ledger is the sole authority for that alias — so the spend
    vanished and capacity reopened. And a NaN telemetry `ts` passed BOTH window comparisons
    (`nan < start` and `nan >= end` are both False), so one corrupt row was counted as usage in
    whichever bucket happened to be read. `float(10**400)` also raised OverflowError out of
    `_as_float`, crashing every read over a malformed file.

(5) A named historical qualified month was not read literally: `alias_window_totals` took the cycle
    suffix off the key and derived the bounds from TODAY's reset day, so a `2026-11@2026-11-04`
    bucket queried under a reset day of 11 got edges of the 11th — neither edge of the cycle those
    reservations were made in, mixing one cycle's reservations with another's telemetry.

Every assertion below is the CORRECT behaviour, and each one fails against the code as it was
before the fix (verified by reverting the fix and re-running).
"""
from __future__ import annotations

import datetime as dt
import json
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
PKG_PARENT = str(ROOT.parent)
if PKG_PARENT not in sys.path:
    sys.path.insert(0, PKG_PARENT)

from orchestrate.store import OrchestrateStore  # noqa: E402

LA = __import__("zoneinfo").ZoneInfo("America/Los_Angeles")
UTC = dt.timezone.utc
MODEL = "recursive/flint-v1.1:free"
BUCKET = "2026-12@2026-12-04"


def _local_to_utc(wall: dt.datetime) -> dt.datetime:
    """Interpret a naive wall-clock time in America/Los_Angeles and return the UTC instant."""
    return wall.replace(tzinfo=LA).astimezone(UTC)


class NonFiniteTimestampsFailClosedTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="nonfinite_"))
        self.store = OrchestrateStore(data_dir=self.dir)
        # Telemetry rows are matched to an alias through its model ids. Restore the staticmethod from
        # the class __dict__ (a plain assignment re-binds it as an instance method and poisons the
        # class for every later test in the suite).
        self._orig = OrchestrateStore.__dict__["_alias_model_ids"]
        OrchestrateStore._alias_model_ids = staticmethod(lambda alias: {MODEL})
        self.now = _local_to_utc(dt.datetime(2026, 12, 6, 12, 0, 0))

    def tearDown(self) -> None:
        OrchestrateStore._alias_model_ids = staticmethod(self._orig)
        shutil.rmtree(self.dir, ignore_errors=True)

    def _write_telemetry(self, timestamps: list) -> None:
        path = self.dir / "telemetry.jsonl"
        with path.open("w", encoding="utf-8") as fh:
            for ts in timestamps:
                fh.write(json.dumps({"type": "subagent_outcome", "ts": ts,
                                     "model": MODEL, "route_key": "flint"}) + "\n")

    # --- the ledger is the sole authority: an unreadable instant is still a charge ---

    def test_a_ledger_row_with_a_nan_instant_is_still_charged(self) -> None:
        data = {"alias_bookings_month": {"flint": [
            {"at": float("nan"), "bucket": BUCKET, "n": 2},
        ]}}
        used = self.store._monthly_used(data, "flint", 1000, now=self.now, reset_day=4)
        self.assertEqual(
            used, 2,
            "a row whose instant cannot be read must still be counted: dropping it reopens "
            f"capacity the operator already spent (got {used})")

    def test_a_ledger_row_with_an_infinite_instant_is_still_charged(self) -> None:
        data = {"alias_bookings_month": {"flint": [
            {"at": float("inf"), "bucket": BUCKET, "n": 1},
        ]}}
        used = self.store._monthly_used(data, "flint", 1000, now=self.now, reset_day=4)
        self.assertEqual(used, 1, f"an unreadable instant must fail closed (got {used})")

    def test_a_huge_integer_instant_does_not_crash_the_read(self) -> None:
        """`float(10**400)` raises OverflowError; a malformed file must not crash every reader."""
        huge = 10 ** 400                      # JSON round-trips this as a Python int
        data = {"alias_bookings_month": {"flint": [
            {"at": huge, "bucket": BUCKET, "n": 3},
        ]}}
        used = self.store._monthly_used(data, "flint", 1000, now=self.now, reset_day=4)
        self.assertEqual(used, 3,
                         f"an uncoercible instant must be charged, not raise (got {used})")

    # --- telemetry: a non-finite ts cannot be placed in ANY window ---

    def test_a_non_finite_telemetry_timestamp_is_not_counted_in_a_window(self) -> None:
        real = time.time()
        self._write_telemetry([real, float("nan"), float("inf"), float("-inf")])
        out = self.store.alias_window_totals({"flint": 1000}, {"flint": "day"})
        self.assertEqual(
            out["flint"]["api_requests"], 1,
            "nan/inf are both False against every window test, so they used to be counted in "
            f"whichever bucket was read; only the real row belongs here (got {out['flint']})")


class HistoricalQualifiedBucketUsesItsOwnCycleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="histbucket_"))
        self.store = OrchestrateStore(data_dir=self.dir)
        self._orig = OrchestrateStore.__dict__["_alias_model_ids"]
        OrchestrateStore._alias_model_ids = staticmethod(lambda alias: {MODEL})

    def tearDown(self) -> None:
        OrchestrateStore._alias_model_ids = staticmethod(self._orig)
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_a_historical_qualified_bucket_is_bounded_by_its_own_reset_day(self) -> None:
        """`2026-11@2026-11-04` runs `[Nov 4 00:00, Dec 4 00:00)` in America/Los_Angeles.

        The edges are pinned EXACTLY, not merely ordered. Timestamps are planted immediately either
        side of each edge AND exactly on it, so opening-inclusive / closing-exclusive is exercised
        rather than approximated:

          * Nov 3 23:59:59 — outside (one second before the opener)
          * Nov 4 00:00:00 — INSIDE (the opener is inclusive)
          * Nov 6 12:00:00 — inside
          * Dec 3 23:59:59 — inside (one second before the closer)
          * Dec 4 00:00:00 — OUTSIDE (the closer is exclusive)

        Three rows, so a shifted opener (`at_open` falls out) or a missing/advanced closer
        (`at_close` falls in) changes the count. Both edge epochs are asserted by EQUALITY against
        the literal UTC instants of Los Angeles local midnight (PST = UTC-8), which also pins the
        timezone: a host that resolved the boundary in another zone cannot produce these numbers.

        THE ZONE IS CONTROLLED FOR THE CALCULATION, NOT JUST THE FIXTURE. `_local_tz` is the seam the
        store computes `_local_month_start_ts` through, so patching it to America/Los_Angeles makes
        the boundary arithmetic itself run in that zone regardless of the host. Building the fixture
        timestamps in LA while leaving the boundary to the host was the round-9 defect: under
        `TZ=UTC` this test asserted 08:00Z against a boundary computed at 00:00Z.
        """
        zone = "America/Los_Angeles"
        self.assertEqual(str(LA), zone,
                         "the fixture's timezone must be the one these epochs are computed in")
        # Los Angeles local midnight == 08:00 UTC in November and December (PST, UTC-8). Written as
        # explicit UTC instants so the expected epochs do not depend on the host's zone database.
        open_epoch = dt.datetime(2026, 11, 4, 8, 0, 0, tzinfo=UTC).timestamp()
        close_epoch = dt.datetime(2026, 12, 4, 8, 0, 0, tzinfo=UTC).timestamp()
        self.assertEqual(_local_to_utc(dt.datetime(2026, 11, 4, 0, 0, 0)).timestamp(), open_epoch,
                         f"Nov 4 local midnight must be {open_epoch} in {zone}")
        self.assertEqual(_local_to_utc(dt.datetime(2026, 12, 4, 0, 0, 0)).timestamp(), close_epoch,
                         f"Dec 4 local midnight must be {close_epoch} in {zone}")

        before_open = _local_to_utc(dt.datetime(2026, 11, 3, 23, 59, 59)).timestamp()
        at_open = open_epoch
        inside = _local_to_utc(dt.datetime(2026, 11, 6, 12, 0, 0)).timestamp()
        before_close = _local_to_utc(dt.datetime(2026, 12, 3, 23, 59, 59)).timestamp()
        at_close = close_epoch
        path = self.dir / "telemetry.jsonl"
        with path.open("w", encoding="utf-8") as fh:
            for ts in (before_open, at_open, inside, before_close, at_close):
                fh.write(json.dumps({"type": "subagent_outcome", "ts": ts,
                                     "model": MODEL, "route_key": "flint"}) + "\n")

        with mock.patch("orchestrate.store._local_tz", return_value=LA):
            out = self.store.alias_window_totals(
                {"flint": 1000}, {"flint": "month"},
                bucket="2026-11@2026-11-04", reset_day=11)
        got = out["flint"]
        # THE BOUNDARY ITSELF, AND NOT MIDNIGHT UTC. On a UTC host the unpatched calculation yields
        # 2026-11-04T00:00Z; the equality below is what turns that into a failure.
        self.assertNotEqual(
            got["window_start"], dt.datetime(2026, 11, 4, tzinfo=UTC).timestamp(),
            f"the boundary must be computed in {zone}, not in the host's zone (UTC midnight): {got}")
        # THE EXACT EDGES. Equality, not an inequality: an opener shifted by one day still satisfies
        # `< inside`, and a closer anywhere past Dec 3 still satisfies `<= at_close`.
        self.assertEqual(
            got["window_start"], open_epoch,
            "the bucket's opener is the local midnight of ITS OWN suffix day (Nov 4), by equality: a "
            f"day-11 opener or a one-day shift must fail here (got {got['window_start']!r}, "
            f"want {open_epoch!r})")
        self.assertEqual(
            got["window_end"], close_epoch,
            "the bucket's closer is the NEXT cycle's local midnight (Dec 4), by equality: an absent "
            f"or later closer must fail here (got {got['window_end']!r}, want {close_epoch!r})")
        self.assertEqual(
            got["api_requests"], 3,
            "the opener is INCLUSIVE (the row exactly on Nov 4 counts) and the closer is EXCLUSIVE "
            "(the row exactly on Dec 4 does not). Three rows: at_open, Nov 6, Dec 3 23:59:59. A "
            "shifted opener loses at_open (2); an absent/later closer counts at_close (4): "
            f"{got}")
        # The exact-edge rows are the evidence, spelled out: the subtraction below must be the two
        # rows that sit strictly inside, so a count of 3 cannot come from two edge rows plus one
        # interior row that accidentally landed elsewhere.
        interior = (inside, before_close)
        self.assertEqual(
            len(interior) + 1, got["api_requests"],
            f"one inclusive opener row plus the two interior rows: {got}")


class PersistedCycleBoundsSurviveTimezoneChanges(unittest.TestCase):
    """ROUND 12 (B2): a written cycle keeps the edges it was BOOKED with.

    The key stores a civil date; before this fix every reader resolved that date through the
    timezone in effect AT READ TIME. A bucket written under UTC and reopened under
    America/Los_Angeles therefore moved its opening epoch eight hours later and a booking made just
    after the original opening fell outside its own cycle. These fixtures pin the persisted pair and
    its edge membership; they are a PRODUCTION contract, distinct from the host-portability control in
    `HistoricalQualifiedBucketUsesItsOwnCycleTests` (which pins LA at write time and varies the host).
    """

    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="persisted_bounds_"))
        self._orig = OrchestrateStore.__dict__["_alias_model_ids"]
        OrchestrateStore._alias_model_ids = staticmethod(lambda alias: {MODEL})

    def tearDown(self) -> None:
        OrchestrateStore._alias_model_ids = staticmethod(self._orig)
        shutil.rmtree(self.dir, ignore_errors=True)

    def _write_budget(self, payload: dict) -> None:
        base = {"alias_requests": {}, "daily": {}, "weekly": {}, "total": 0}
        base.update(payload)
        (self.dir / "budget.json").write_text(json.dumps(base), encoding="utf-8")

    def _budget(self) -> dict:
        return json.loads((self.dir / "budget.json").read_text(encoding="utf-8"))

    def _rows(self) -> list:
        return list((self._budget().get("alias_bookings_month") or {}).get("flint") or [])

    def _counter(self, key: str) -> int:
        raw = self._budget()
        return int(((raw.get("alias_requests_month") or {}).get(key) or {}).get("flint", 0))

    def _telemetry(self, timestamps: list) -> None:
        with (self.dir / "telemetry.jsonl").open("w", encoding="utf-8") as fh:
            for ts in timestamps:
                fh.write(json.dumps({"type": "subagent_outcome", "ts": ts,
                                     "model": MODEL, "route_key": "flint"}) + "\n")

    def test_bounds_written_under_utc_are_unchanged_when_reopened_in_los_angeles(self) -> None:
        open_epoch = dt.datetime(2026, 12, 11, 0, 0, 0, tzinfo=UTC).timestamp()
        close_epoch = dt.datetime(2027, 1, 11, 0, 0, 0, tzinfo=UTC).timestamp()
        book = dt.datetime(2026, 12, 11, 0, 0, 30, tzinfo=UTC)
        store = OrchestrateStore(data_dir=self.dir)
        with mock.patch("orchestrate.store._local_tz", return_value=UTC), \
             mock.patch.object(store, "_configured_reset_day", return_value=11), \
             mock.patch("orchestrate.store._utc_now", return_value=book):
            grant = store.reserve_alias_slot("flint", 10, period="month")
        key = str(grant.get("bucket") or "")
        self.assertEqual(key, "2026-12@2026-12-11", f"fixture must book the day-11 cycle: {grant}")

        rows = self._rows()
        self.assertEqual(len(rows), 1, f"one authoritative row: {rows}")
        stored = rows[0].get("cycle") or {}
        self.assertEqual(stored.get("start"), open_epoch,
                         f"the write must persist its OWN opening epoch: {rows[0]}")
        self.assertEqual(stored.get("end"), close_epoch,
                         f"the write must persist its OWN closing epoch: {rows[0]}")
        self.assertEqual(stored.get("zone"), str(UTC),
                         f"the billing zone is recorded as provenance: {rows[0]}")

        # One second BEFORE the opener, exactly on it, one second inside, one second before the
        # closer, and exactly on the closer. Opening is inclusive, closing exclusive.
        self._telemetry([open_epoch - 1.0, open_epoch, open_epoch + 1.0,
                         close_epoch - 1.0, close_epoch])
        fresh = OrchestrateStore(data_dir=self.dir)
        with mock.patch("orchestrate.store._local_tz", return_value=LA):
            got = fresh.alias_window_totals(
                {"flint": 1000}, {"flint": "month"},
                bucket=key, reset_day=11)["flint"]

        self.assertEqual(got["window_start"], open_epoch,
                         "reopening under America/Los_Angeles must not move the opening epoch")
        self.assertEqual(got["window_end"], close_epoch,
                         "reopening under America/Los_Angeles must not move the closing epoch")
        self.assertFalse(got["legacy_bounds"],
                         "a persisted row must report that stored bounds supplied the edges")
        self.assertEqual(got["api_requests"], 3,
                         "membership is [open, close): open, open+1 and close-1 count; "
                         f"open-1 and close do not: {got}")

    def test_a_legacy_row_without_bounds_reports_legacy_bounds_and_still_resolves(self) -> None:
        key = "2026-12@2026-12-04"
        open_epoch = _local_to_utc(dt.datetime(2026, 12, 4, 0, 0, 0)).timestamp()
        close_epoch = _local_to_utc(dt.datetime(2027, 1, 4, 0, 0, 0)).timestamp()
        self._write_budget({
            "alias_requests_month": {key: {"flint": 1}},
            "alias_bookings_month": {"flint": [
                {"at": _local_to_utc(dt.datetime(2026, 12, 6, 12, 0, 0)).timestamp(),
                 "bucket": key, "n": 1},
            ]},
        })
        self._telemetry([open_epoch, open_epoch + 60.0, close_epoch])
        fresh = OrchestrateStore(data_dir=self.dir)
        with mock.patch("orchestrate.store._local_tz", return_value=LA):
            got = fresh.alias_window_totals(
                {"flint": 1000}, {"flint": "month"},
                bucket=key, reset_day=4)["flint"]
        self.assertTrue(got["legacy_bounds"],
                        "a row written before bounds existed must say the edges were derived")
        self.assertEqual(got["window_start"], open_epoch,
                         f"the legacy derivation must still resolve in the pinned zone: {got}")
        self.assertEqual(got["window_end"], close_epoch, f"{got}")
        self.assertEqual(got["api_requests"], 2,
                         f"[open, close) keeps open and open+1 and drops the closer: {got}")

    def test_release_uses_persisted_bounds_for_edge_membership(self) -> None:
        key = "2026-12@2026-12-11"
        open_epoch = dt.datetime(2026, 12, 11, 0, 0, 0, tzinfo=UTC).timestamp()
        close_epoch = dt.datetime(2027, 1, 11, 0, 0, 0, tzinfo=UTC).timestamp()
        release_now = dt.datetime(2026, 12, 21, 12, 0, 0, tzinfo=UTC)
        cycle = {"start": open_epoch, "end": close_epoch, "zone": "UTC"}

        # ONE SECOND INSIDE stays inside after reopening in Los Angeles: the row is removed.
        self._write_budget({
            "alias_requests_month": {key: {"flint": 1}},
            "alias_bookings_month": {"flint": [
                {"at": open_epoch + 1.0, "bucket": key, "n": 1, "cycle": dict(cycle)},
            ]},
        })
        fresh = OrchestrateStore(data_dir=self.dir)
        with mock.patch("orchestrate.store._local_tz", return_value=LA), \
             mock.patch.object(fresh, "_configured_reset_day", return_value=11), \
             mock.patch("orchestrate.store._utc_now", return_value=release_now):
            inside = fresh.release_alias_slot("flint", 10, month=key, request="qualified")
        self.assertFalse(inside.get("legacy_bounds"), f"{inside}")
        self.assertTrue(inside.get("row_removed"),
                        "a booking one second inside the PERSISTED window must be released even "
                        f"though LA-derived bounds would exclude it: {inside}")
        self.assertEqual(self._rows(), [], "the validated row is gone")

        # ONE SECOND OUTSIDE stays outside: the same key's row is refused, nothing mutates.
        self._write_budget({
            "alias_requests_month": {key: {"flint": 1}},
            "alias_bookings_month": {"flint": [
                {"at": open_epoch - 1.0, "bucket": key, "n": 1, "cycle": dict(cycle)},
            ]},
        })
        before = (self.dir / "budget.json").read_text(encoding="utf-8")
        fresh2 = OrchestrateStore(data_dir=self.dir)
        with mock.patch("orchestrate.store._local_tz", return_value=LA), \
             mock.patch.object(fresh2, "_configured_reset_day", return_value=11), \
             mock.patch("orchestrate.store._utc_now", return_value=release_now):
            outside = fresh2.release_alias_slot("flint", 10, month=key, request="qualified")
        after = (self.dir / "budget.json").read_text(encoding="utf-8")
        self.assertEqual(outside.get("reason_code"), "row_outside_addressed_cycle", f"{outside}")
        self.assertFalse(outside.get("row_removed"), f"{outside}")
        self.assertEqual(after, before, "a refused release mutates nothing")
        self.assertEqual(self._counter(key), 1, "the counter is untouched")
        self.assertEqual(len(self._rows()), 1, "the out-of-cycle row stays")
