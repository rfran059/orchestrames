"""Round-8 judge findings: the release MEASUREMENT was composed of things that can be wrong.

Three defects, all in how `release_alias_slot` decides what "usage" was before and after a write.

(1) THE COUNTER WAS PART OF AN AUTHORITATIVE COMPARISON. `_release_effective_usage` returned
    `max(_monthly_used(...), alias_window_totals(...)["used"])`, and that second term is
    `max(reservation counter, telemetry)`. A bucket holding one live row, two stale rows, a
    counter of 3 and a telemetry floor of 2 therefore measured 3. Remove the live row and the
    release itself rewrites the counter to 2 (the stale rows), and the same bucket measures 2 —
    `capacity_restored: true`, although the authoritative figure (ledger 1 -> 0, floor 2) was 2 on
    both sides. The counter moved; nothing was freed. Fixed: a ledger-authoritative release is
    `max(live ledger total, telemetry requests)` and never consults the aggregate reservation
    counter.

(2) AN UNREADABLE ROW WAS TREATED AS AN ABSENT ROW. `_live_row_index` returned None both for "no
    live row under this key" and for "a row is here but its instant cannot be placed". After a
    reset-day change the addressed key is no longer the live key, so the release took the
    counter-only branch, decremented a mirror and reported success — while `_monthly_used` still
    CHARGED the unreadable row. Fixed: the lookup reports the unplaceable row separately and the
    release refuses before mutating anything.

(3) NULL WAS COERCED TO ZERO. `int((tot.get(alias) or {}).get("used") or 0)` turned an incomplete
    post-read (missing alias, null `used`) into a measured 0, manufacturing a decrease. The old
    failure test only injected an EXCEPTION, so this shape was never exercised. Fixed: the
    measurement must carry its counts explicitly (`_explicit_count`); measured zero stays a
    measurement, absent/null is unavailable.

Every fixture below fails when its defect is re-injected; the mutation output is quoted in the
fix report and in `docs/REQUEST-LEDGER.md` (R37).
"""
from __future__ import annotations

import copy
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
    OrchestrateStore, _cycle_key, _cycle_start_ts, _live_month_window, _month_key,
)

UTC = dt.timezone.utc
ALIAS = "flint"
CAP = 10
MODEL = "recursive/flint-v1.1:free"
RESET_DAY = 4
# Inside the Dec 4 - Jan 4 window (reset day 4).
NOW = dt.datetime(2026, 12, 6, 12, 0, 0, tzinfo=UTC)
# Booked under reset day 4 on Dec 20; still inside the Dec 11 - Jan 11 window after the change.
BOOK_NOW = dt.datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC)
RELEASE_NOW = dt.datetime(2026, 12, 21, 13, 0, 0, tzinfo=UTC)


def _bucket_at(when: dt.datetime, reset_day: int) -> str:
    return _cycle_key(_month_key(when, reset_day=reset_day),
                      _cycle_start_ts(when.timestamp(), reset_day=reset_day))


LIVE_BUCKET = _bucket_at(NOW, RESET_DAY)
ORIGINAL_KEY = _bucket_at(BOOK_NOW, 4)          # the key a day-4 grant returned
# A genuinely counter-only historical write: no row ever existed for it.
HISTORICAL_KEY = "2025-01"


class _StoreCase(unittest.TestCase):
    """Fresh data dir, pinned clock and reset policy, and disk reads between steps."""

    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="release-r8-"))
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
        raw = self._budget()
        return list((raw.get("alias_bookings_month") or {}).get(ALIAS) or [])

    def _counter(self, bucket: str) -> int:
        raw = self._budget()
        return int(((raw.get("alias_requests_month") or {}).get(bucket) or {}).get(ALIAS, 0))

    def _telemetry(self, count: int, when: dt.datetime = NOW) -> None:
        with (self.dir / "telemetry.jsonl").open("w", encoding="utf-8") as fh:
            for _ in range(count):
                fh.write(json.dumps({"type": "subagent_outcome", "ts": when.timestamp(),
                                     "model": MODEL, "route_key": ALIAS}) + "\n")

    def _call(self, fn, when: dt.datetime = NOW, reset_day: int = RESET_DAY):
        store = OrchestrateStore(data_dir=self.dir)
        with mock.patch.object(store, "_configured_reset_day", return_value=reset_day), \
             mock.patch("orchestrate.store._utc_now", return_value=when):
            return fn(store)

    def _used(self, when: dt.datetime = NOW, reset_day: int = RESET_DAY) -> int:
        return int(self._call(lambda s: s.quota_status(ALIAS, CAP, period="month"),
                              when, reset_day)["used"])


class TheAggregateCounterIsNotPartOfAnAuthoritativeMeasurement(_StoreCase):
    """(1) Mixed-age rows in ONE bucket: the counter moves, the authoritative figure does not.

    The bucket is the DAY-4 key the grant returned, addressed after the policy moved to day 11. It
    is therefore NOT the live key (so `alias_usage` reports its raw counter rather than the ledger),
    while a row booked inside the current Dec 11 - Jan 11 window still makes the ledger
    authoritative — which is exactly the composition the judge measured: counter 3, floor 2,
    ledger 1.
    """

    def _seed_mixed_age(self, telemetry: int) -> None:
        stale = dt.datetime(2026, 11, 20, 12, 0, 0, tzinfo=UTC).timestamp()
        self._write_budget({
            # The counter the OLD code composed into the measurement: 3, even though only one row
            # in this bucket is live. (The release itself rewrites it to 2 when the live row goes.)
            "alias_requests_month": {ORIGINAL_KEY: {ALIAS: 3}},
            "alias_bookings_month": {ALIAS: [
                {"at": BOOK_NOW.timestamp(), "bucket": ORIGINAL_KEY, "n": 1},   # live (Dec 20)
                {"at": stale, "bucket": ORIGINAL_KEY, "n": 1},                  # stale, same bucket
                {"at": stale - 60.0, "bucket": ORIGINAL_KEY, "n": 1},           # stale, same bucket
            ]},
        })
        self._telemetry(telemetry, when=BOOK_NOW)

    def _authoritative(self) -> int:
        """The release's measurement, restated independently: ledger total vs telemetry requests.

        Rebuilt from disk through the store's own readers on every call, so "after reload" is a
        real reload rather than an in-memory carry-over. The reservation counter is deliberately
        NOT part of it — it is the thing that moves while nothing is freed.
        """
        store = OrchestrateStore(data_dir=self.dir)
        with mock.patch.object(store, "_configured_reset_day", return_value=11), \
             mock.patch("orchestrate.store._utc_now", return_value=RELEASE_NOW):
            data = store._load_budget()
            ledger = store._monthly_used(
                copy.deepcopy(data), ALIAS, CAP, now=RELEASE_NOW, reset_day=11,
                known_buckets=store._buckets_with_usage(data, ALIAS, daily=False))
            start, end = _live_month_window(RELEASE_NOW, reset_day=11)
            tot = store.alias_window_totals(
                {ALIAS: CAP}, {ALIAS: "month"}, bucket=ORIGINAL_KEY,
                cycle_start_epoch=start, cycle_end_epoch=end,
                reset_day=11, telemetry_rows=store.read_telemetry())
            return max(int(ledger), int(tot[ALIAS]["api_requests"]))

    def test_a_counter_that_moves_with_no_capacity_returned_claims_nothing(self) -> None:
        self._seed_mixed_age(telemetry=2)
        before = self._authoritative()
        self.assertEqual(before, 2,
                         "one live row over a floor of two requests: the authoritative figure is "
                         f"2, not the bucket counter of 3: {before}")
        counter_before = self._counter(ORIGINAL_KEY)
        self.assertEqual(counter_before, 3, f"the fixture's counter is 3: {counter_before}")

        out = self._call(lambda s: s.release_alias_slot(ALIAS, CAP, month=ORIGINAL_KEY),
                         RELEASE_NOW, reset_day=11)

        after = self._authoritative()
        self.assertTrue(out.get("row_removed"), f"the live row IS removed: {out}")
        self.assertEqual(len(self._rows()), 2,
                         f"the two stale rows stay — only the live one was returned: {out}")
        self.assertEqual(
            after, before,
            "the authoritative figure was 2 on both sides (ledger 1 -> 0, floor 2 held); a counter "
            f"rewritten 3 -> 2 is not a decrease a release may claim: {before} -> {after}")
        self.assertFalse(
            out.get("released"),
            "nothing was freed, so the call must not report a returned slot: "
            f"{out} (counter {counter_before} -> {self._counter(ORIGINAL_KEY)})")
        self.assertFalse(out.get("capacity_restored"), f"{out}")
        self.assertEqual(out.get("reason_code"), "floor_held",
                         f"the floor held; that is measurable, not unavailable: {out}")

    def test_the_same_fixture_reports_a_release_when_the_figure_really_falls(self) -> None:
        """CONTROL: the flag is a measurement, not a constant — no floor, one slot really returns."""
        self._seed_mixed_age(telemetry=0)
        before = self._authoritative()
        self.assertEqual(before, 1, f"one live row, no floor: {before}")
        out = self._call(lambda s: s.release_alias_slot(ALIAS, CAP, month=ORIGINAL_KEY),
                         RELEASE_NOW, reset_day=11)
        after = self._authoritative()
        self.assertTrue(out.get("released"), f"1 -> 0 is a returned slot: {out}")
        self.assertTrue(out.get("capacity_restored"), f"{out}")
        self.assertEqual(after, 0, f"the ledger really fell to zero: {after}")


class AnUnreadableRowIsNotAnAbsentRow(_StoreCase):
    """(2) An unreadable row under the ORIGINAL key after a reset-day change."""

    def _seed(self, at) -> None:
        self._write_budget({
            # The counter a stale build left for the original key. The row is the charge.
            "alias_requests_month": {ORIGINAL_KEY: {ALIAS: 1}},
            "alias_bookings_month": {ALIAS: [
                {"at": at, "bucket": ORIGINAL_KEY, "n": 1},
            ]},
        })
        self._telemetry(0, when=BOOK_NOW)

    def test_the_release_is_refused_and_the_counter_is_not_touched(self) -> None:
        # 10**100 is finite but cannot be a booking instant: `_monthly_used` CHARGES it, and no
        # caller can place it. The key names the day-4 cycle; the release runs under day 11.
        self._seed(10 ** 100)
        self.assertEqual(self._used(RELEASE_NOW, reset_day=11), 1,
                         "the reader charges the unreadable row before the release")

        out = self._call(lambda s: s.release_alias_slot(ALIAS, CAP, month=ORIGINAL_KEY),
                         RELEASE_NOW, reset_day=11)

        self.assertEqual(self._counter(ORIGINAL_KEY), 1,
                         "the counter must be UNTOUCHED: the charge it names cannot be placed, so "
                         f"this release has nothing it can return: {out}")
        self.assertFalse(out.get("row_removed"),
                         f"and no row was removed either: {out}")
        self.assertFalse(out.get("released"),
                         f"an unreadable charge is not a released slot: {out}")
        self.assertFalse(out.get("capacity_restored"), f"{out}")
        self.assertEqual(out.get("reason_code"), "unplaceable_row",
                         f"the refusal must name the unplaceable row, not 'nothing recorded': {out}")
        self.assertEqual(len(self._rows()), 1, "the row is still there")
        self.assertEqual(self._used(RELEASE_NOW, reset_day=11), 1,
                         "and the reader still charges it after the refused release")

    def test_a_readable_row_outside_the_addressed_cycle_refuses_the_counter(self) -> None:
        """A SAME-KEY ROW OUTSIDE THE ADDRESSED CYCLE is not a counter-only charge.

        A row booked on Nov 20 is readable but lies outside the Dec 4 - Jan 4 cycle the addressed key
        names. The row is still on disk and the leftover counter may be charging it, so a decrement
        here would report a returned slot while the charge survives — the round-12 B1 fallthrough.
        A QUALIFIED request must refuse, leaving both the counter and the row byte-identical.
        """
        self._seed(dt.datetime(2026, 11, 20, 12, 0, 0, tzinfo=UTC).timestamp())
        before = (self.dir / "budget.json").read_text(encoding="utf-8")
        out = self._call(lambda s: s.release_alias_slot(ALIAS, CAP, month=ORIGINAL_KEY),
                         RELEASE_NOW, reset_day=11)
        after = (self.dir / "budget.json").read_text(encoding="utf-8")
        self.assertEqual(out.get("reason_code"), "row_outside_addressed_cycle",
                         f"an out-of-cycle row must refuse, not fall through to the counter: {out}")
        self.assertFalse(out.get("row_removed"), f"{out}")
        self.assertFalse(out.get("released"), f"{out}")
        self.assertFalse(out.get("capacity_restored"), f"{out}")
        self.assertEqual(after, before,
                         "a refused release must not mutate the persisted document at all")
        self.assertEqual(self._counter(ORIGINAL_KEY), 1,
                         f"the counter is untouched: {self._counter(ORIGINAL_KEY)}")
        self.assertEqual(len(self._rows()), 1, f"and the row stays: {self._rows()}")

    def test_a_genuine_counter_only_charge_still_releases(self) -> None:
        """POSITIVE CONTROL: no ledger row for the alias at all means the counter IS the charge."""
        self._write_budget({"alias_requests_month": {ORIGINAL_KEY: {ALIAS: 1}}})
        out = self._call(
            lambda s: s.release_alias_slot(ALIAS, CAP, month=ORIGINAL_KEY,
                                           request="counter_only"),
            RELEASE_NOW, reset_day=11)
        self.assertTrue(out.get("released"), f"a counter-only charge must return its slot: {out}")
        self.assertTrue(out.get("row_removed"), f"{out}")
        self.assertEqual(self._counter(ORIGINAL_KEY), 0, f"{self._counter(ORIGINAL_KEY)}")
        self.assertEqual(self._rows(), [], "the counter path must not invent a booking row")

    def test_counter_only_refuses_when_any_ledger_row_exists(self) -> None:
        """A counter-only request may only address a charge the ledger never recorded."""
        self._seed(dt.datetime(2026, 11, 20, 12, 0, 0, tzinfo=UTC).timestamp())
        before = (self.dir / "budget.json").read_text(encoding="utf-8")
        out = self._call(
            lambda s: s.release_alias_slot(ALIAS, CAP, month=ORIGINAL_KEY,
                                           request="counter_only"),
            RELEASE_NOW, reset_day=11)
        after = (self.dir / "budget.json").read_text(encoding="utf-8")
        self.assertEqual(out.get("reason_code"), "booking_row_present", f"{out}")
        self.assertFalse(out.get("row_removed"), f"{out}")
        self.assertFalse(out.get("released"), f"{out}")
        self.assertEqual(after, before, "a refused counter_only release must mutate nothing")
        self.assertEqual(self._counter(ORIGINAL_KEY), 1, "the counter is untouched")


class AnIncompleteMeasurementIsUnavailableNotZero(_StoreCase):
    """(3) A result that comes back SHORT (not raising) is unavailable — never a measured zero."""

    def _seed_ledger(self, count: int = 2) -> None:
        self._write_budget({
            "alias_requests_month": {LIVE_BUCKET: {ALIAS: count}},
            "alias_bookings_month": {ALIAS: [
                {"at": NOW.timestamp() + 60.0 * i, "bucket": LIVE_BUCKET, "n": 1}
                for i in range(count)
            ]},
        })
        self._telemetry(0)

    def _seed_counter_only(self) -> None:
        """A ledger exists (so `_ledger_established`), but the addressed bucket has no row."""
        self._write_budget({
            "alias_requests_month": {LIVE_BUCKET: {ALIAS: 1}, HISTORICAL_KEY: {ALIAS: 2}},
            "alias_bookings_month": {ALIAS: [
                {"at": NOW.timestamp(), "bucket": LIVE_BUCKET, "n": 1},
            ]},
        })
        self._telemetry(0)

    def _patch_totals(self, results):
        """Return `results[n]` for the n-th `alias_window_totals` call (not an exception)."""
        calls = {"n": 0}

        def _reader(store_self, *a, **kw):
            out = results[min(calls["n"], len(results) - 1)]
            calls["n"] += 1
            return out

        return mock.patch.object(OrchestrateStore, "alias_window_totals", _reader), calls

    def _assert_ledger_unavailable(self, out: dict, calls: dict) -> None:
        self.assertGreaterEqual(calls["n"], 2, f"both sides must be measured: {calls}")
        self.assertTrue(out.get("row_removed"),
                        f"the row is removed — that half is a fact: {out}")
        self.assertEqual(len(self._rows()), 1, f"exactly one row must be left: {self._rows()}")
        self.assertFalse(out.get("released"),
                         f"an unavailable measurement is not a returned slot: {out}")
        self.assertFalse(out.get("capacity_restored"), f"{out}")
        self.assertEqual(out.get("reason_code"), "measurement_unavailable", f"{out}")

    def _assert_counter_only_unavailable(self, out: dict, calls: dict) -> None:
        self.assertGreaterEqual(calls["n"], 2, f"both sides must be measured: {calls}")
        self.assertTrue(out.get("row_removed"),
                        f"the historical counter is decremented — a real mutation: {out}")
        self.assertEqual(self._counter(HISTORICAL_KEY), 1, f"2 -> 1: {out}")
        self.assertFalse(out.get("released"),
                         f"an unavailable measurement is not a returned slot: {out}")
        self.assertFalse(out.get("capacity_restored"), f"{out}")
        self.assertEqual(out.get("reason_code"), "measurement_unavailable", f"{out}")

    def _reset_counter_only_fixture(self) -> None:
        """Re-seed the counter-only document between subTests (each run mutates the counter)."""
        self._write_budget({
            "alias_requests_month": {LIVE_BUCKET: {ALIAS: 1}, HISTORICAL_KEY: {ALIAS: 2}},
            "alias_bookings_month": {ALIAS: [
                {"at": NOW.timestamp(), "bucket": LIVE_BUCKET, "n": 1},
            ]},
        })

    def test_ledger_before_read_with_an_invalid_used_is_unavailable(self) -> None:
        """A COMPLETE pre-read whose only fault is a present-but-invalid `used`.

        This is the case the old null fixture could not see: `reserved` and `api_requests` are both
        valid here, so removing the `used` validation would let the read through and the assertion
        on `measurement_unavailable` fails.
        """
        self._seed_ledger(2)
        for label, invalid in self.INVALID_USED.items():
            with self.subTest(used=label):
                self._seed_ledger(2)
                patcher, calls = self._patch_totals([invalid, self.VALID])
                with patcher:
                    out = self._call(lambda s: s.release_alias_slot(ALIAS, CAP, period="month"))
                self._assert_ledger_unavailable(out, calls)

    def test_ledger_after_read_with_an_invalid_used_is_unavailable(self) -> None:
        self._seed_ledger(2)
        for label, invalid in self.INVALID_USED.items():
            with self.subTest(used=label):
                self._seed_ledger(2)
                patcher, calls = self._patch_totals([self.VALID, invalid])
                with patcher:
                    out = self._call(lambda s: s.release_alias_slot(ALIAS, CAP, period="month"))
                self._assert_ledger_unavailable(out, calls)

    def test_counter_only_before_read_with_an_invalid_used_is_unavailable(self) -> None:
        for label, invalid in self.INVALID_USED.items():
            with self.subTest(used=label):
                self._reset_counter_only_fixture()
                patcher, calls = self._patch_totals([invalid, self.VALID])
                with patcher:
                    out = self._call(lambda s: s.release_alias_slot(ALIAS, CAP,
                                                                    month=HISTORICAL_KEY))
                self._assert_counter_only_unavailable(out, calls)

    def test_counter_only_after_read_with_an_invalid_used_is_unavailable(self) -> None:
        for label, invalid in self.INVALID_USED.items():
            with self.subTest(used=label):
                self._reset_counter_only_fixture()
                patcher, calls = self._patch_totals([self.VALID, invalid])
                with patcher:
                    out = self._call(lambda s: s.release_alias_slot(ALIAS, CAP,
                                                                    month=HISTORICAL_KEY))
                self._assert_counter_only_unavailable(out, calls)

    def test_counter_only_before_read_omitting_reserved_is_unavailable(self) -> None:
        self._seed_counter_only()
        patcher, calls = self._patch_totals([self.OMIT_RESERVED, self.VALID])
        with patcher:
            out = self._call(lambda s: s.release_alias_slot(ALIAS, CAP, month=HISTORICAL_KEY))
        self._assert_counter_only_unavailable(out, calls)

    def test_counter_only_before_read_omitting_api_requests_is_unavailable(self) -> None:
        self._seed_counter_only()
        patcher, calls = self._patch_totals([self.OMIT_API_REQUESTS, self.VALID])
        with patcher:
            out = self._call(lambda s: s.release_alias_slot(ALIAS, CAP, month=HISTORICAL_KEY))
        self._assert_counter_only_unavailable(out, calls)

    def test_counter_only_after_read_omitting_reserved_is_unavailable(self) -> None:
        self._seed_counter_only()
        patcher, calls = self._patch_totals([self.VALID, self.OMIT_RESERVED])
        with patcher:
            out = self._call(lambda s: s.release_alias_slot(ALIAS, CAP, month=HISTORICAL_KEY))
        self._assert_counter_only_unavailable(out, calls)

    def test_counter_only_after_read_omitting_api_requests_is_unavailable(self) -> None:
        self._seed_counter_only()
        patcher, calls = self._patch_totals([self.VALID, self.OMIT_API_REQUESTS])
        with patcher:
            out = self._call(lambda s: s.release_alias_slot(ALIAS, CAP, month=HISTORICAL_KEY))
        self._assert_counter_only_unavailable(out, calls)

    def test_counter_only_explicit_zero_is_still_a_measurement(self) -> None:
        """CONTROL: `reserved: 0` is data on the counter path, not an unavailable result."""
        self._seed_counter_only()
        patcher, calls = self._patch_totals([self.EXPLICIT_ZERO])
        with patcher:
            out = self._call(lambda s: s.release_alias_slot(ALIAS, CAP, month=HISTORICAL_KEY))
        self.assertGreaterEqual(calls["n"], 2, f"both sides must be measured: {calls}")
        self.assertTrue(out.get("row_removed"), f"{out}")
        self.assertEqual(self._counter(HISTORICAL_KEY), 1, f"the mutation is real: {out}")
        self.assertNotEqual(out.get("reason_code"), "measurement_unavailable",
                            f"an explicit zero is a measurement, not an absence: {out}")

    def test_ledger_omitting_the_optional_used_is_still_a_measurement(self) -> None:
        """CONTROL: `used` is optional; its ABSENCE must not invalidate a complete result."""
        self._seed_ledger(2)
        patcher, calls = self._patch_totals([self.OMIT_USED])
        with patcher:
            out = self._call(lambda s: s.release_alias_slot(ALIAS, CAP, period="month"))
        self.assertGreaterEqual(calls["n"], 2, f"both sides must be measured: {calls}")
        self.assertTrue(out.get("row_removed"), f"the row is removed: {out}")
        self.assertTrue(out.get("released"),
                        f"the ledger fell 2 -> 1 and the floor is 0: {out}")
        self.assertTrue(out.get("capacity_restored"), f"{out}")
        self.assertNotIn("reason_code", out, f"a complete result carries no refusal: {out}")

    def test_counter_only_omitting_the_optional_used_is_still_a_measurement(self) -> None:
        self._seed_counter_only()
        patcher, calls = self._patch_totals([self.OMIT_USED, self.OMIT_USED_AFTER_FALL])
        with patcher:
            out = self._call(lambda s: s.release_alias_slot(ALIAS, CAP, month=HISTORICAL_KEY))
        self.assertGreaterEqual(calls["n"], 2, f"both sides must be measured: {calls}")
        self.assertTrue(out.get("row_removed"), f"{out}")
        self.assertEqual(self._counter(HISTORICAL_KEY), 1, f"2 -> 1: {out}")
        self.assertTrue(out.get("released"),
                        f"2 -> 1 with `used` absent is still a measured decrease: {out}")
        self.assertNotIn("reason_code", out, f"a complete result carries no refusal: {out}")


    VALID = {ALIAS: {"cap": CAP, "period": "month", "reserved": 2,
                     "api_requests": 0, "used": 2}}
    INCOMPLETE_BLANK = {}
    INCOMPLETE_NULL_USED = {ALIAS: {"used": None}}
    #: `reserved` OMITTED, `api_requests` valid. This is the round-9 hole: the ledger path validated
    #: `reserved` only when present, so a post-read of `{api_requests: 0}` was accepted and a falling
    #: ledger total then produced `capacity_restored: true`.
    OMIT_RESERVED = {ALIAS: {"cap": CAP, "period": "month",
                             "api_requests": 0, "used": 0}}
    #: `api_requests` OMITTED, `reserved` valid.
    OMIT_API_REQUESTS = {ALIAS: {"cap": CAP, "period": "month",
                                 "reserved": 2, "used": 2}}
    #: OTHERWISE COMPLETE measurements that carry ONE invalid `used`. The old null fixture omitted
    #: both required counts as well, so it failed on the MISSING fields and proved nothing about a
    #: present-but-invalid `used`; these keep `reserved` and `api_requests` valid so the only thing
    #: wrong is the field under test.
    INVALID_USED = {
        "null": {ALIAS: {"cap": CAP, "period": "month", "reserved": 2,
                         "api_requests": 0, "used": None}},
        "string": {ALIAS: {"cap": CAP, "period": "month", "reserved": 2,
                           "api_requests": 0, "used": "2"}},
        "nan": {ALIAS: {"cap": CAP, "period": "month", "reserved": 2,
                        "api_requests": 0, "used": float("nan")}},
        "negative": {ALIAS: {"cap": CAP, "period": "month", "reserved": 2,
                             "api_requests": 0, "used": -1}},
    }
    #: ROUND 11 (B): a PRESENT-BUT-INVALID value for either REQUIRED count. The other fields
    #: (`used` and the other required count) stay valid, so the only defect is the field under
    #: test. The staged tests covered invalid `used` and MISSING required fields; they never
    #: isolated an invalid VALUE in `reserved` or `api_requests` while everything else was valid.
    INVALID_REQUIRED = {
        "null": None,
        "string": "2",
        "nan": float("nan"),
        "negative": -1,
        "infinity": float("inf"),
    }
    #: `used` is OPTIONAL: omitting it entirely must stay a valid measurement.
    OMIT_USED = {ALIAS: {"cap": CAP, "period": "month", "reserved": 2, "api_requests": 0}}
    OMIT_USED_AFTER_FALL = {ALIAS: {"cap": CAP, "period": "month",
                                    "reserved": 1, "api_requests": 0}}
    #: An explicit zero is data, not an absence — on the counter path too.
    EXPLICIT_ZERO = {ALIAS: {"cap": CAP, "period": "month", "reserved": 0,
                             "api_requests": 0, "used": 0}}

    def test_ledger_before_read_incomplete(self) -> None:
        self._seed_ledger(2)
        patcher, calls = self._patch_totals([self.INCOMPLETE_BLANK, self.VALID])
        with patcher:
            out = self._call(lambda s: s.release_alias_slot(ALIAS, CAP, period="month"))
        self.assertGreaterEqual(calls["n"], 2, f"both sides must be measured: {calls}")
        self.assertTrue(out.get("row_removed"), f"the row is removed — that half is a fact: {out}")
        self.assertEqual(len(self._rows()), 1, f"exactly one row must be left: {out}")
        self.assertFalse(out.get("released"),
                         f"an incomplete PRE-read is not zero and not a freed slot: {out}")
        self.assertFalse(out.get("capacity_restored"), f"{out}")
        self.assertEqual(out.get("reason_code"), "measurement_unavailable", f"{out}")
        self.assertEqual(self._used(), 1, "the surviving booking still governs usage")

    def test_ledger_after_read_incomplete_with_a_null_used(self) -> None:
        self._seed_ledger(2)
        patcher, calls = self._patch_totals([self.VALID, self.INCOMPLETE_NULL_USED])
        with patcher:
            out = self._call(lambda s: s.release_alias_slot(ALIAS, CAP, period="month"))
        self.assertGreaterEqual(calls["n"], 2, f"both sides must be measured: {calls}")
        self.assertTrue(out.get("row_removed"), f"{out}")
        self.assertEqual(len(self._rows()), 1, f"{out}")
        self.assertFalse(out.get("released"),
                         "a null `used` is an incomplete result, not a measured zero: "
                         f"{out}")
        self.assertFalse(out.get("capacity_restored"), f"{out}")
        self.assertEqual(out.get("reason_code"), "measurement_unavailable", f"{out}")

    def test_counter_only_before_read_incomplete(self) -> None:
        self._seed_counter_only()
        patcher, calls = self._patch_totals([self.INCOMPLETE_BLANK, self.VALID])
        with patcher:
            out = self._call(lambda s: s.release_alias_slot(ALIAS, CAP, month=HISTORICAL_KEY))
        self.assertGreaterEqual(calls["n"], 2, f"both sides must be measured: {calls}")
        self.assertTrue(out.get("row_removed"),
                        f"the historical counter is decremented — a real mutation: {out}")
        self.assertEqual(self._counter(HISTORICAL_KEY), 1, f"2 -> 1: {out}")
        self.assertFalse(out.get("released"),
                         f"the pre-read returned nothing, so no capacity can be claimed: {out}")
        self.assertFalse(out.get("capacity_restored"), f"{out}")
        self.assertEqual(out.get("reason_code"), "measurement_unavailable", f"{out}")

    def test_counter_only_after_read_incomplete(self) -> None:
        self._seed_counter_only()
        patcher, calls = self._patch_totals([self.VALID, self.INCOMPLETE_NULL_USED])
        with patcher:
            out = self._call(lambda s: s.release_alias_slot(ALIAS, CAP, month=HISTORICAL_KEY))
        self.assertGreaterEqual(calls["n"], 2, f"both sides must be measured: {calls}")
        self.assertTrue(out.get("row_removed"), f"{out}")
        self.assertFalse(out.get("released"),
                         f"an incomplete AFTER read must not become a decrease: {out}")
        self.assertFalse(out.get("capacity_restored"), f"{out}")
        self.assertEqual(out.get("reason_code"), "measurement_unavailable", f"{out}")

    def _with_invalid_required(self, field: str, bad) -> dict:
        """An otherwise COMPLETE result where only *field* is present-but-invalid.

        `reserved` and `api_requests` are the REQUIRED counts and `used` is valid, so the only
        defect is the field under test. Round 11 (B): the staged fixtures isolated an invalid
        OPTIONAL `used` and MISSING required fields; a present-but-invalid required VALUE was
        never isolated, so removing the validity check for that one field left them all green.
        """
        entry = {"cap": CAP, "period": "month", "reserved": 2,
                 "api_requests": 0, "used": 2}
        entry[field] = bad
        return {ALIAS: entry}

    def test_ledger_before_read_with_an_invalid_required_field_is_unavailable(self) -> None:
        for field in ("reserved", "api_requests"):
            for label, bad in self.INVALID_REQUIRED.items():
                with self.subTest(field=field, value=label):
                    self._seed_ledger(2)
                    patcher, calls = self._patch_totals(
                        [self._with_invalid_required(field, bad), self.VALID])
                    with patcher:
                        out = self._call(lambda s: s.release_alias_slot(ALIAS, CAP,
                                                                        period="month"))
                    self._assert_ledger_unavailable(out, calls)

    def test_ledger_after_read_with_an_invalid_required_field_is_unavailable(self) -> None:
        for field in ("reserved", "api_requests"):
            for label, bad in self.INVALID_REQUIRED.items():
                with self.subTest(field=field, value=label):
                    self._seed_ledger(2)
                    patcher, calls = self._patch_totals(
                        [self.VALID, self._with_invalid_required(field, bad)])
                    with patcher:
                        out = self._call(lambda s: s.release_alias_slot(ALIAS, CAP,
                                                                        period="month"))
                    self._assert_ledger_unavailable(out, calls)

    def test_counter_only_before_read_with_an_invalid_required_field_is_unavailable(self) -> None:
        for field in ("reserved", "api_requests"):
            for label, bad in self.INVALID_REQUIRED.items():
                with self.subTest(field=field, value=label):
                    self._reset_counter_only_fixture()
                    patcher, calls = self._patch_totals(
                        [self._with_invalid_required(field, bad), self.VALID])
                    with patcher:
                        out = self._call(lambda s: s.release_alias_slot(ALIAS, CAP,
                                                                        month=HISTORICAL_KEY))
                    self._assert_counter_only_unavailable(out, calls)

    def test_counter_only_after_read_with_an_invalid_required_field_is_unavailable(self) -> None:
        for field in ("reserved", "api_requests"):
            for label, bad in self.INVALID_REQUIRED.items():
                with self.subTest(field=field, value=label):
                    self._reset_counter_only_fixture()
                    patcher, calls = self._patch_totals(
                        [self.VALID, self._with_invalid_required(field, bad)])
                    with patcher:
                        out = self._call(lambda s: s.release_alias_slot(ALIAS, CAP,
                                                                        month=HISTORICAL_KEY))
                    self._assert_counter_only_unavailable(out, calls)

    def test_ledger_before_read_omitting_reserved_is_unavailable(self) -> None:
        """ROUND 9: the PRE-read carries `api_requests` but omits the required `reserved`."""
        self._seed_ledger(2)
        patcher, calls = self._patch_totals([self.OMIT_RESERVED, self.VALID])
        with patcher:
            out = self._call(lambda s: s.release_alias_slot(ALIAS, CAP, period="month"))
        self.assertGreaterEqual(calls["n"], 2, f"both sides must be measured: {calls}")
        self.assertTrue(out.get("row_removed"), f"the mutation is real: {out}")
        self.assertEqual(len(self._rows()), 1, f"exactly one row left: {out}")
        self.assertFalse(out.get("released"),
                         f"a missing required count is not a measurement: {out}")
        self.assertFalse(out.get("capacity_restored"), f"{out}")
        self.assertEqual(out.get("reason_code"), "measurement_unavailable", f"{out}")

    def test_ledger_before_read_omitting_api_requests_is_unavailable(self) -> None:
        """ROUND 9: the PRE-read carries `reserved` but omits the required `api_requests`."""
        self._seed_ledger(2)
        patcher, calls = self._patch_totals([self.OMIT_API_REQUESTS, self.VALID])
        with patcher:
            out = self._call(lambda s: s.release_alias_slot(ALIAS, CAP, period="month"))
        self.assertGreaterEqual(calls["n"], 2, f"both sides must be measured: {calls}")
        self.assertTrue(out.get("row_removed"), f"{out}")
        self.assertEqual(len(self._rows()), 1, f"{out}")
        self.assertFalse(out.get("released"), f"{out}")
        self.assertFalse(out.get("capacity_restored"), f"{out}")
        self.assertEqual(out.get("reason_code"), "measurement_unavailable", f"{out}")

    def test_ledger_after_read_omitting_reserved_is_unavailable(self) -> None:
        """ROUND 9: the POST-read omits `reserved`. Without this check a ledger that fell 2 -> 1
        reported `capacity_restored: true` from a result that never stated a reservation count."""
        self._seed_ledger(2)
        patcher, calls = self._patch_totals([self.VALID, self.OMIT_RESERVED])
        with patcher:
            out = self._call(lambda s: s.release_alias_slot(ALIAS, CAP, period="month"))
        self.assertGreaterEqual(calls["n"], 2, f"both sides must be measured: {calls}")
        self.assertTrue(out.get("row_removed"), f"{out}")
        self.assertEqual(len(self._rows()), 1, f"{out}")
        self.assertFalse(out.get("released"),
                         f"a post-read missing a required count cannot manufacture a decrease: {out}")
        self.assertFalse(out.get("capacity_restored"), f"{out}")
        self.assertEqual(out.get("reason_code"), "measurement_unavailable", f"{out}")

    def test_ledger_after_read_omitting_api_requests_is_unavailable(self) -> None:
        """ROUND 9: the POST-read omits `api_requests` and keeps `reserved`."""
        self._seed_ledger(2)
        patcher, calls = self._patch_totals([self.VALID, self.OMIT_API_REQUESTS])
        with patcher:
            out = self._call(lambda s: s.release_alias_slot(ALIAS, CAP, period="month"))
        self.assertGreaterEqual(calls["n"], 2, f"both sides must be measured: {calls}")
        self.assertTrue(out.get("row_removed"), f"{out}")
        self.assertEqual(len(self._rows()), 1, f"{out}")
        self.assertFalse(out.get("released"), f"{out}")
        self.assertFalse(out.get("capacity_restored"), f"{out}")
        self.assertEqual(out.get("reason_code"), "measurement_unavailable", f"{out}")

    def test_an_explicit_zero_is_still_a_measurement(self) -> None:
        """CONTROL the other way: 0 reported explicitly is data, not an absence."""
        self._seed_ledger(2)
        explicit_zero = {ALIAS: {"cap": CAP, "period": "month", "reserved": 0,
                                 "api_requests": 0, "used": 0}}
        patcher, calls = self._patch_totals([explicit_zero])
        with patcher:
            out = self._call(lambda s: s.release_alias_slot(ALIAS, CAP, period="month"))
        self.assertGreaterEqual(calls["n"], 2, f"both sides must be measured: {calls}")
        self.assertTrue(out.get("released"),
                        f"an explicit 0 floor plus a real ledger fall is a released slot: {out}")
        self.assertTrue(out.get("capacity_restored"), f"{out}")
        self.assertNotIn("reason_code", out, f"a success carries no refusal code: {out}")


if __name__ == "__main__":
    unittest.main()
