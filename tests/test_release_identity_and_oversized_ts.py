"""A release must remove the row it VALIDATED, and an oversized timestamp must not crash a read.

Two judge findings are pinned here.

(B2) Release removed by BUCKET NAME. `_ledger_remove` takes a bucket and picks the first row that
    carries it, which is only an identity while a bucket cannot hold rows of different ages. It can:
    one bucket can hold a STALE booking beside a LIVE one (a reset-day change re-keys the live window
    while older bookings keep the key they were written under, and a migrated aggregate lands beside a
    fresh booking). The release validated the live row's instant, then asked `_ledger_remove` for "a
    row of this bucket" — which returned the STALE one. Measured: `released: true`, the live charge
    still summed by the reader, usage unchanged.

(B3) The telemetry filter called `math.isfinite(ts)` directly on the JSON value. `10**400` passes
    `isinstance(ts, (int, float))` but makes `math.isfinite` raise OverflowError, so one corrupt line
    took down every read that walked the file — the overflow-safe conversion added to `_as_float` was
    never reached.

Both assertions fail against the code as it was before the fix (verified by reverting each fix and
re-running; the failure text is quoted in the fix report).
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
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

from orchestrate.store import (  # noqa: E402
    BILLING_RESET_DAY, OrchestrateStore, _cycle_key, _month_key,
)

UTC = dt.timezone.utc
ALIAS = "flint"
CAP = 10
MODEL = "recursive/flint-v1.1:free"


def _utc(*parts) -> dt.datetime:
    return dt.datetime(*parts, tzinfo=UTC)


class ABucketWithStaleAndLiveRowsReleasesTheLiveOne(unittest.TestCase):
    """One bucket, three rows: a stale one FIRST, then two live ones.

    The stale row sits first in the list, which is exactly the order `_ledger_remove`'s bucket scan
    reached first. So a release that re-selects by bucket name removes THAT row, reports success, and
    leaves both live charges in place — the reader keeps summing them.
    """

    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="release-identity-"))
        self.now = _utc(2027, 1, 6, 12, 0, 0)
        self.reset_day = 4
        # The bucket a grant on Jan 6 under reset day 4 writes, and the window it names.
        self.bucket = self._live_bucket()
        self.stale_at = _utc(2026, 12, 20, 12, 0, 0).timestamp()
        self.live_at = _utc(2027, 1, 6, 9, 0, 0).timestamp()

    def tearDown(self) -> None:
        shutil.rmtree(self.dir, ignore_errors=True)

    def _live_bucket(self) -> str:
        from orchestrate.store import _cycle_start_ts
        return _cycle_key(_month_key(self.now, reset_day=self.reset_day),
                          _cycle_start_ts(self.now.timestamp(), reset_day=self.reset_day))

    def _write(self) -> None:
        """On-disk fixture: STALE row first, then two LIVE rows, all under ONE bucket."""
        rows = [
            {"at": self.stale_at, "bucket": self.bucket, "n": 1},
            {"at": self.live_at, "bucket": self.bucket, "n": 1},
            {"at": self.live_at + 60.0, "bucket": self.bucket, "n": 1},
        ]
        (self.dir / "budget.json").write_text(json.dumps({
            "alias_requests": {}, "daily": {}, "weekly": {}, "total": 0,
            "alias_requests_month": {self.bucket: {ALIAS: 3}},
            "alias_bookings_month": {ALIAS: rows},
        }), encoding="utf-8")

    def _call(self, fn):
        store = OrchestrateStore(data_dir=self.dir)
        with mock.patch.object(store, "_configured_reset_day", return_value=self.reset_day), \
             mock.patch("orchestrate.store._utc_now", return_value=self.now):
            return fn(store)

    def _used(self) -> int:
        """Usage from a FRESH store instance, so the figure comes off disk, not a live dict."""
        return int(self._call(
            lambda s: s.quota_status(ALIAS, CAP, period="month"))["used"])

    def _ledger(self) -> list:
        raw = json.loads((self.dir / "budget.json").read_text(encoding="utf-8"))
        return list((raw.get("alias_bookings_month") or {}).get(ALIAS) or [])

    def test_the_release_removes_a_LIVE_row_and_leaves_the_stale_one(self) -> None:
        self._write()
        before = self._used()
        out = self._call(lambda s: s.release_alias_slot(ALIAS, CAP, period="month"))
        after = self._used()
        rows = self._ledger()
        stale_still_there = any(float(r.get("at", -1)) == self.stale_at for r in rows
                                if isinstance(r, dict))
        live_left = [r for r in rows
                     if isinstance(r, dict) and float(r.get("at", -1)) != self.stale_at]

        self.assertEqual(before, 2,
                         "the reader must count the two LIVE rows and exclude the stale one, or the "
                         f"fixture does not describe a mixed bucket (got {before})")
        self.assertTrue(out.get("released"),
                        f"a live booking is present, so the release must succeed: {out}")
        self.assertEqual(
            after, before - 1,
            "the release must hand back EXACTLY ONE live slot. Usage that does not move means the "
            "stale row was removed by bucket name while the live charge stayed charged; a drop of "
            f"two means both live rows went: {before} -> {after}, ledger={rows}")
        self.assertTrue(
            stale_still_there,
            f"the STALE row is not live usage and must be preserved by the release: ledger={rows}")
        self.assertEqual(
            len(live_left), 1,
            f"exactly one live row may be consumed: ledger={rows}")

    def test_a_second_release_takes_the_other_LIVE_row_and_then_refuses(self) -> None:
        """Both live rows must be reachable; the stale row alone is not a booking to return."""
        self._write()
        first = self._call(lambda s: s.release_alias_slot(ALIAS, CAP, period="month"))
        after_first = self._used()
        second = self._call(lambda s: s.release_alias_slot(ALIAS, CAP, period="month"))
        after_second = self._used()
        third = self._call(lambda s: s.release_alias_slot(ALIAS, CAP, period="month"))
        after_third = self._used()
        rows = self._ledger()

        self.assertTrue(first.get("released"), f"{first}")
        self.assertEqual(after_first, 1,
                         f"one live row of two released, the stale one still excluded: {after_first}")
        self.assertTrue(second.get("released"), f"{second}")
        self.assertEqual(after_second, 0,
                         f"the second live row released: {after_second}")
        self.assertFalse(
            third.get("released"),
            "only a STALE row is left, which no reader counts — releasing it would report a slot "
            f"returned while usage stayed 0: {third}, ledger={rows}")
        self.assertEqual(after_third, 0,
                         f"a refused release must not move usage: {after_second} -> {after_third}")
        self.assertEqual(
            [round(float(r.get("at")), 3) for r in rows if isinstance(r, dict)],
            [round(self.stale_at, 3)],
            f"the stale row must be the only survivor: ledger={rows}")


class AnOversizedTelemetryTimestampDoesNotBreakTheRead(unittest.TestCase):
    """`10**400` is a legal JSON integer and an illegal float.

    `isinstance(ts, (int, float))` accepts it, so the type check that was supposed to enforce the
    numeric policy let it through and the NEXT call — `math.isfinite(ts)` — raised OverflowError out
    of the reader. One corrupt line stopped the monthly cap being measured at all.
    """

    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="oversized-ts-"))
        self._orig = OrchestrateStore.__dict__["_alias_model_ids"]
        OrchestrateStore._alias_model_ids = staticmethod(lambda alias: {MODEL})

    def tearDown(self) -> None:
        # Restore from the class __dict__: a plain assignment re-binds it as an instance method and
        # poisons the class for every later test in the suite.
        OrchestrateStore._alias_model_ids = staticmethod(self._orig)
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_an_on_disk_10_to_the_400_timestamp_is_skipped_not_fatal(self) -> None:
        real = time.time()
        lines = [
            {"type": "subagent_outcome", "ts": real, "model": MODEL, "route_key": ALIAS},
            # WRITTEN TO DISK and read back: json.dumps/loads round-trip this as a Python int, which
            # is the shape that raised. A float('inf') fixture would NOT reproduce the defect.
            {"type": "subagent_outcome", "ts": 10 ** 400, "model": MODEL, "route_key": ALIAS},
        ]
        with (self.dir / "telemetry.jsonl").open("w", encoding="utf-8") as fh:
            for row in lines:
                fh.write(json.dumps(row) + "\n")
        # The round-trip is what the reader sees; assert the fixture really is an oversized int.
        on_disk = [json.loads(ln) for ln in
                   (self.dir / "telemetry.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertIsInstance(on_disk[1]["ts"], int)
        self.assertGreater(on_disk[1]["ts"], 10 ** 399,
                           "the fixture must carry an integer no float can represent")

        store = OrchestrateStore(data_dir=self.dir)
        try:
            out = store.alias_window_totals({ALIAS: 1000}, {ALIAS: "day"})
        except OverflowError as exc:                       # pragma: no cover - the defect
            self.fail("an oversized telemetry timestamp must be SKIPPED, not raised out of the "
                      f"reader: OverflowError({exc}). One corrupt line stopped every alias's "
                      "monthly cap being measured")

        got = out[ALIAS]
        self.assertEqual(
            got["api_requests"], 1,
            "only the readable in-window row counts; the oversized one cannot be placed in any "
            f"window and must not be counted (got {got})")
        self.assertEqual(got["used"], max(got["reserved"], 1),
                         f"the reader must complete normally: {got}")


if __name__ == "__main__":
    unittest.main()
