"""A FINITE but impossible booking instant is UNREADABLE — charged, and refused by a release.

The timestamp guard handled conversion overflow (`10**400`) and non-finite values (NaN/inf), but not
finite values that cannot be a booking time. `10**100` converts cleanly, is finite, is therefore
"after the window closes" — and the ledger sum DROPPED it, reopening the capacity the operator had
already spent. That is the exact failure the fail-closed rule exists to prevent, one magnitude down.

The bound is the plugin's own lifetime, stated in `store.py`:
  * not before `_PLAUSIBLE_TS_FLOOR` (2024-01-01Z — nothing was booked before the plugin existed),
  * not more than a year past the instant reading it (no writer here stamps a row forward: a live
    booking carries the write clock, a migrated balance an instant inside the live window).

An impossible instant must be treated exactly like an unreadable one: CHARGED by `_monthly_used`
(fail closed) and REFUSED by `_ledger_row_is_live` (a release must not hand back quota nobody can
locate). Each assertion fails against the plausibility-less guard (verified by reverting it).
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
    OrchestrateStore, _cycle_key, _cycle_start_ts, _ledger_row_window_state, _live_month_window,
    _month_key,
)

UTC = dt.timezone.utc
ALIAS = "flint"
CAP = 10
RESET_DAY = 4
NOW = dt.datetime(2026, 12, 6, 12, 0, 0, tzinfo=UTC)
LIVE_BUCKET = _cycle_key(_month_key(NOW, reset_day=RESET_DAY),
                         _cycle_start_ts(NOW.timestamp(), reset_day=RESET_DAY))
ABSURD = 10 ** 100          # finite as a float, and not a place in time


class AnImpossibleInstantIsChargedNotDropped(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="implausible-ts-"))

    def tearDown(self) -> None:
        shutil.rmtree(self.dir, ignore_errors=True)

    def _write(self, rows: list) -> None:
        """Rows go to DISK and come back through json, which is the shape a corrupt file has."""
        (self.dir / "budget.json").write_text(json.dumps({
            "alias_requests": {}, "daily": {}, "weekly": {}, "total": 0,
            "alias_requests_month": {LIVE_BUCKET: {ALIAS: sum(int(r["n"]) for r in rows)}},
            "alias_bookings_month": {ALIAS: rows},
        }), encoding="utf-8")

    def _used(self) -> int:
        store = OrchestrateStore(data_dir=self.dir)
        return int(store._monthly_used(store._load_budget(), ALIAS, CAP,
                                        now=NOW, reset_day=RESET_DAY))

    def _rows_on_disk(self) -> list:
        raw = json.loads((self.dir / "budget.json").read_text(encoding="utf-8"))
        return list((raw.get("alias_bookings_month") or {}).get(ALIAS) or [])

    def test_a_finite_but_absurd_instant_is_still_a_charge(self) -> None:
        self._write([{"at": ABSURD, "bucket": LIVE_BUCKET, "n": 3}])
        # The fixture really is the shape that used to slip through: a JSON int that float() accepts.
        on_disk = self._rows_on_disk()[0]["at"]
        self.assertIsInstance(on_disk, int)
        self.assertTrue(float(on_disk) == float(ABSURD), "the fixture must survive json as a number")
        used = self._used()
        self.assertEqual(
            used, 3,
            "a row whose instant is impossible must be COUNTED, not classified as a future booking "
            f"and dropped — dropping it reopens capacity the operator already spent (got {used})")

    def test_a_finite_but_ancient_instant_is_still_a_charge(self) -> None:
        self._write([{"at": 100.0, "bucket": LIVE_BUCKET, "n": 2}])
        used = self._used()
        self.assertEqual(
            used, 2,
            "a stamp from 1970 cannot be a booking either; it must be charged like any other "
            f"unreadable instant (got {used})")

    def test_an_impossible_instant_is_UNREADABLE_not_a_future_booking(self) -> None:
        """The classification itself: `None`, so the release polarity refuses it by rule."""
        row = {"at": ABSURD, "bucket": LIVE_BUCKET, "n": 1}
        start, end = _live_month_window(NOW, reset_day=RESET_DAY)
        state = _ledger_row_window_state(row, start, end, NOW.timestamp())
        self.assertIsNone(
            state,
            "an impossible instant is unreadable, not a booking that happens to sit after this "
            f"window (got {state!r}); a `False` here is what let the sum drop it")

    def test_a_release_refuses_an_impossible_instant_and_leaves_the_row(self) -> None:
        self._write([{"at": ABSURD, "bucket": LIVE_BUCKET, "n": 1}])
        store = OrchestrateStore(data_dir=self.dir)
        with mock.patch.object(store, "_configured_reset_day", return_value=RESET_DAY), \
             mock.patch("orchestrate.store._utc_now", return_value=NOW):
            out = store.release_alias_slot(ALIAS, CAP, period="month")
        rows = self._rows_on_disk()
        self.assertFalse(
            out.get("released"),
            f"a booking nobody can place must not be released: {out}")
        self.assertFalse(out.get("row_removed"), f"nothing may be removed: {out}")
        self.assertTrue(out.get("reason"), f"a refusal must say why: {out}")
        self.assertEqual(len(rows), 1,
                         f"the unreadable booking must survive: {rows}")


class ThePlausibilityBoundDoesNotNarrowTheLiveWindow(unittest.TestCase):
    """The bound must reject only the impossible: a clock-skewed booking stays LIVE.

    A release stamped 23:59:59.9 and read at 00:00:00.1 is ordinary, and a `now`-tight ceiling would
    turn it into an unreadable charge. The same test pins the other direction: a booking from the NEXT
    window is still classified by the window rule (excluded from THIS sum, not charged).
    """

    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="plausible-ts-"))

    def tearDown(self) -> None:
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_one_day_of_clock_skew_and_a_next_window_booking(self) -> None:
        skewed = dt.datetime(2026, 12, 7, 9, 0, 0, tzinfo=UTC).timestamp()
        next_window = dt.datetime(2027, 1, 20, 9, 0, 0, tzinfo=UTC).timestamp()
        (self.dir / "budget.json").write_text(json.dumps({
            "alias_requests": {}, "daily": {}, "weekly": {}, "total": 0,
            "alias_bookings_month": {ALIAS: [
                {"at": skewed, "bucket": LIVE_BUCKET, "n": 1},
                {"at": next_window, "bucket": LIVE_BUCKET, "n": 1},
            ]},
        }), encoding="utf-8")
        store = OrchestrateStore(data_dir=self.dir)
        used = int(store._monthly_used(store._load_budget(), ALIAS, CAP,
                                        now=NOW, reset_day=RESET_DAY))
        start, end = _live_month_window(NOW, reset_day=RESET_DAY)
        state = _ledger_row_window_state({"at": next_window}, start, end, NOW.timestamp())
        self.assertEqual(
            used, 1,
            "only the booking inside this window counts: the skewed one is live (a booking can be "
            f"stamped a little after the clock that reads it) and the January one is a real future "
            f"window, not an unreadable value (got {used})")
        self.assertIs(state, False,
                      "a plausible instant after this window is a BOOKING of another window, not an "
                      f"unreadable value (got {state!r})")


if __name__ == "__main__":
    unittest.main()
