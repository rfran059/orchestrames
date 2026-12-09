"""Admission must give the SAME answer whether or not the caller names the live bucket.

`reserve_alias_slot` gates its monthly re-key migration on `month is None`, so any caller that passed the
current key explicitly skipped the check: with the configured bucket `2026-11` and an exhausted legacy count
sitting in `2026-12`, an implicit reservation was refused while an explicit `month="2026-11"` granted.
Same cycle, opposite answers — the guard was bypassable by passing an argument.

It also pins the inverse: writing into a HISTORICAL or FUTURE bucket must not advance the live migration
marker, since a backdated write proves nothing about the live cycle.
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


class ExplicitBucketIsNotExempt(unittest.TestCase):
    CAP = 3

    def _store(self, tmp: Path) -> OrchestrateStore:
        return OrchestrateStore(data_dir=tmp)

    def _seed(self, tmp: Path, consumed: int, *, month_store="alias_requests_month",
              bucket="2026-12") -> None:
        (tmp / "budget.json").write_text(json.dumps({
            "alias_requests": {}, "daily": {}, "weekly": {}, "total": 0,
            month_store: {bucket: {"flint": consumed}},
        }), encoding="utf-8")

    def _reserve(self, store: OrchestrateStore, month, clock):
        # ISOLATE THE GATE. `reserve_alias_slot` also applies a TELEMETRY floor (it asks
        # `alias_window_totals`, which consults the migration candidates itself). That floor ALSO refuses
        # an exhausted cycle, so leaving it on MASKED the bypass: the explicit path looked safe purely
        # because a second, unrelated guard caught it. Neutralised here so the migration check is the
        # only protection under test — otherwise this test would pass against the bug.
        empty = {"flint": {"cap": self.CAP, "period": "month", "reserved": 0,
                            "api_requests": 0, "used": 0}}
        with mock.patch.object(store, "_configured_reset_day", return_value=11), \
             mock.patch("orchestrate.store._utc_now", return_value=clock), \
             mock.patch.object(store, "alias_window_totals", return_value=empty):
            return store.reserve_alias_slot("flint", self.CAP, month=month, period="month")

    def _cases(self):
        """The clock that makes the two keys DISAGREE, which is the only case that can be bypassed.

        Reset day 11 on **Dec 5**: the configured key rolls BACK to `2026-11` (day 5 < 11), while the
        compiled-in default day 4 still names `2026-12` (day 5 >= 4). So the live bucket is `2026-11`
        and the exhausted legacy count sits in `2026-12` — exactly the state the guard exists for.
        """
        clock = dt.datetime(2026, 12, 5, 12, 0, tzinfo=dt.timezone.utc)
        return clock

    LIVE_KEY = "2026-11"
    LEGACY_EXHAUSTED_KEY = "2026-12"

    def test_an_EXPLICIT_live_bucket_is_refused_when_the_live_cycle_is_exhausted(self):
        clock = self._cases()
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            self._seed(tmp, self.CAP, bucket=self.LEGACY_EXHAUSTED_KEY)
            store = self._store(tmp)
            res = self._reserve(store, self.LIVE_KEY, clock)
        self.assertFalse(res.get("granted"),
                         f"naming the live bucket must not bypass the guard: {res}")

    def test_an_IMPLICIT_reservation_is_refused_when_the_live_cycle_is_exhausted(self):
        clock = self._cases()
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            self._seed(tmp, self.CAP, bucket=self.LEGACY_EXHAUSTED_KEY)
            store = self._store(tmp)
            res = self._reserve(store, None, clock)
        self.assertFalse(res.get("granted"),
                         f"an implicit reservation must refuse an exhausted cycle: {res}")

    def test_the_two_paths_AGREE(self):
        """The whole point: same cycle, same answer, either way it is named."""
        clock = self._cases()
        answers = {}
        for label, month in (("implicit", None), ("explicit", self.LIVE_KEY)):
            with tempfile.TemporaryDirectory() as d:
                tmp = Path(d)
                self._seed(tmp, self.CAP, bucket=self.LEGACY_EXHAUSTED_KEY)
                store = self._store(tmp)
                answers[label] = bool(self._reserve(store, month, clock).get("granted"))
        self.assertEqual(answers["implicit"], answers["explicit"],
                         f"an argument must not change the verdict for the same cycle: {answers}")

    def test_a_HISTORICAL_write_does_not_retire_the_live_migration(self):
        """A backdated write proves nothing about the live cycle, so it must not stamp the marker."""
        clock = self._cases()
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            (tmp / "budget.json").write_text(json.dumps({
                "alias_requests": {}, "daily": {}, "weekly": {}, "total": 0,
                "alias_requests_month": {},
            }), encoding="utf-8")
            store = self._store(tmp)
            res = self._reserve(store, "2026-09", clock)
            after = json.loads((tmp / "budget.json").read_text(encoding="utf-8"))
        self.assertTrue(res.get("granted"), f"an empty historical bucket has headroom: {res}")
        marker = (after.get("month_key_cutover") or {}).get("flint") or {}
        self.assertFalse(marker.get("ts"),
                         f"a non-live write must not record a live migration: {marker}")


if __name__ == "__main__":
    unittest.main()
