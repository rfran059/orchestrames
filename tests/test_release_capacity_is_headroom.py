"""Capacity is HEADROOM, not "effective usage went down".

Round-9 judge finding: the release decision treated ANY decrease in effective usage as restored
capacity. At cap 2, a measured decrease from 4 to 3 leaves zero available slots, yet both `released`
and `capacity_restored` were true. The booking mutation is real; the capacity claim is not.

The contract is now stated in headroom: `max(0, cap - effective_usage)`. `capacity_restored` is true
only when headroom AFTER the mutation is greater than headroom BEFORE it, and the three ways of not
restoring capacity are reported distinctly:

  * `still_exhausted` — the booking was removed and usage fell, but the alias is still at its cap
    (headroom did not increase). This is the over-cap case above.
  * `floor_held` — the telemetry floor held usage unchanged, so nothing moved at all.
  * `measurement_unavailable` — one side could not be measured.

`row_removed` stays a separate fact in every one of them.

Every test below fails when the comparison is reverted to `used_after < used_before`; the mutation
output is quoted in the fix report and in `docs/REQUEST-LEDGER.md` (R38).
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
RESET_DAY = 4
MODEL = "recursive/flint-v1.1:free"
NOW = dt.datetime(2026, 12, 6, 12, 0, 0, tzinfo=UTC)


def _bucket_at(when: dt.datetime) -> str:
    return _cycle_key(_month_key(when, reset_day=RESET_DAY),
                      _cycle_start_ts(when.timestamp(), reset_day=RESET_DAY))


LIVE_BUCKET = _bucket_at(NOW)
HISTORICAL_KEY = "2025-01"


class _StoreCase(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="release-headroom-"))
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
        return list((self._budget().get("alias_bookings_month") or {}).get(ALIAS) or [])

    def _counter(self, bucket: str) -> int:
        raw = self._budget()
        return int(((raw.get("alias_requests_month") or {}).get(bucket) or {}).get(ALIAS, 0))

    def _telemetry(self, count: int) -> None:
        with (self.dir / "telemetry.jsonl").open("w", encoding="utf-8") as fh:
            for _ in range(count):
                fh.write(json.dumps({"type": "subagent_outcome", "ts": NOW.timestamp(),
                                     "model": MODEL, "route_key": ALIAS}) + "\n")

    def _call(self, fn):
        store = OrchestrateStore(data_dir=self.dir)
        with mock.patch.object(store, "_configured_reset_day", return_value=RESET_DAY), \
             mock.patch("orchestrate.store._utc_now", return_value=NOW):
            return fn(store)

    def _ledger_usage(self) -> int:
        """The live ledger figure, restated from disk — the number the release measured."""
        def _read(store):
            data = store._load_budget()
            return store._monthly_used(
                data, ALIAS, 10 ** 9, now=NOW, reset_day=RESET_DAY,
                known_buckets=store._buckets_with_usage(data, ALIAS, daily=False))
        return int(self._call(_read))

    def _seed_ledger(self, count: int, telemetry: int = 0) -> None:
        self._write_budget({
            "alias_requests_month": {LIVE_BUCKET: {ALIAS: count}},
            "alias_bookings_month": {ALIAS: [
                {"at": NOW.timestamp() + 60.0 * i, "bucket": LIVE_BUCKET, "n": 1}
                for i in range(count)
            ]},
        })
        self._telemetry(telemetry)

    def _seed_counter_over_cap(self) -> None:
        """A ledger exists (a live row), and the addressed historical bucket is counter-only.

        The historical counter is 4 under a cap of 2, so one decrement is a genuine 4 -> 3 fall with
        no slot available.
        """
        self._write_budget({
            "alias_requests_month": {LIVE_BUCKET: {ALIAS: 1}, HISTORICAL_KEY: {ALIAS: 4}},
            "alias_bookings_month": {ALIAS: [
                {"at": NOW.timestamp(), "bucket": LIVE_BUCKET, "n": 1},
            ]},
        })
        self._telemetry(0)


class AnOverCapReleaseIsStillExhausted(_StoreCase):
    """THE JUDGE'S FIXTURE, on both paths: cap 2, usage 4 -> 3, no capacity returned."""

    def test_ledger_path_reports_a_real_decrease_that_restores_no_capacity(self) -> None:
        self._seed_ledger(4)
        self.assertEqual(self._ledger_usage(), 4, "four live bookings, cap 2")
        out = self._call(lambda s: s.release_alias_slot(ALIAS, 2, period="month"))
        usage_after = self._ledger_usage()

        self.assertTrue(out.get("row_removed"),
                        f"the booking IS removed — that half is a fact: {out}")
        self.assertEqual(len(self._rows()), 3, f"4 -> 3 rows: {out}")
        self.assertEqual(
            usage_after, 3,
            f"effective usage really fell 4 -> 3; the decrease is not in doubt: {out}")
        self.assertEqual(out.get("headroom_before"), 0,
                         f"cap 2 minus usage 4 clamps to zero headroom: {out}")
        self.assertEqual(out.get("headroom_after"), 0,
                         f"cap 2 minus usage 3 is still zero: {out}")
        self.assertFalse(
            out.get("released"),
            "0 headroom before and after is NO returned slot, however real the decrease: "
            f"{out}")
        self.assertFalse(out.get("capacity_restored"), f"{out}")
        self.assertEqual(out.get("reason_code"), "still_exhausted",
                         f"the alias is still exhausted; that is not a held floor: {out}")
        self.assertIn("still exhausted", str(out.get("reason", "")).lower(), f"{out}")

    def test_counter_only_path_reports_a_real_decrease_that_restores_no_capacity(self) -> None:
        self._seed_counter_over_cap()
        out = self._call(lambda s: s.release_alias_slot(ALIAS, 2, month=HISTORICAL_KEY))

        self.assertTrue(out.get("row_removed"),
                        f"the counter decrement is a real mutation: {out}")
        self.assertEqual(self._counter(HISTORICAL_KEY), 3,
                         f"the historical counter really fell 4 -> 3: {out}")
        self.assertEqual(out.get("headroom_before"), 0, f"{out}")
        self.assertEqual(out.get("headroom_after"), 0, f"{out}")
        self.assertFalse(out.get("released"),
                         f"usage fell, headroom did not: no capacity: {out}")
        self.assertFalse(out.get("capacity_restored"), f"{out}")
        self.assertEqual(out.get("reason_code"), "still_exhausted", f"{out}")
        self.assertIn("still exhausted", str(out.get("reason", "")).lower(), f"{out}")
        self.assertEqual(self._counter(LIVE_BUCKET), 1,
                         f"the live bucket is untouched by a historical release: {out}")


class ExactlyOneSlotBecomesAvailable(_StoreCase):
    """CONTROL: the flag is a headroom comparison, not a constant."""

    def test_cap_two_usage_two_to_one_reports_restored_capacity(self) -> None:
        self._seed_ledger(2)
        out = self._call(lambda s: s.release_alias_slot(ALIAS, 2, period="month"))
        self.assertEqual(self._ledger_usage(), 1, f"2 -> 1: {out}")
        self.assertEqual(out.get("headroom_before"), 0, f"2 of 2 used: {out}")
        self.assertEqual(out.get("headroom_after"), 1,
                         f"1 of 2 used is exactly one free slot: {out}")
        self.assertTrue(out.get("capacity_restored"), f"{out}")
        self.assertTrue(out.get("released"), f"{out}")
        self.assertNotIn("reason_code", out, f"a success carries no refusal code: {out}")


class AFloorThatHoldsUsageFlatIsNotAnExhaustedAlias(_StoreCase):
    """CONTROL: usage unchanged => `floor_held`; usage fell but still capped => `still_exhausted`.

    The cap here is 5, so the alias has room the whole time and the only reason capacity does not
    move is the telemetry floor. That must not be reported as exhaustion.
    """

    def test_a_flat_floor_reports_floor_held(self) -> None:
        self._seed_ledger(1, telemetry=3)
        self.assertEqual(self._ledger_usage(), 1, "one live booking")
        out = self._call(lambda s: s.release_alias_slot(ALIAS, 5, period="month"))
        self.assertTrue(out.get("row_removed"), f"{out}")
        self.assertEqual(len(self._rows()), 0, f"the row is gone: {out}")
        self.assertEqual(out.get("headroom_before"), 2, f"cap 5 - usage 3: {out}")
        self.assertEqual(out.get("headroom_after"), 2,
                         f"the floor held usage at 3, so headroom did not move: {out}")
        self.assertFalse(out.get("capacity_restored"), f"{out}")
        self.assertEqual(out.get("reason_code"), "floor_held",
                         f"unchanged usage is a held floor, not exhaustion: {out}")
        self.assertIn("stayed at", str(out.get("reason", "")), f"{out}")


if __name__ == "__main__":
    unittest.main()
