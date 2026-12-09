"""A NAMED window must be read literally, and an explicitly named LIVE bucket must not be exempt.

Two ways a migration query leaks into a window it does not describe:

1. `alias_usage()` (which `alias_window_totals`, and therefore the Budget view, uses) resolved migration
   candidates and folded them into EVERY requested month. Asking about a historical or future month
   therefore reported the CURRENT cycle's reservations — one month's spend appearing in another's row —
   and omitted the `recorded_ts` bound, so an expired policy still counted.
2. `quota_status()` consulted the legacy UTC day only when `month is None`, so naming today's local date
   skipped the UTC-day migration: the explicit read showed headroom while admission refused.

Both are asserted here against the real store, with the clock pinned so the two calendars disagree.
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

UTC = dt.timezone.utc


class NamedWindowIsReadLiterally(unittest.TestCase):
    def _budget(self, tmp: Path, payload: dict) -> None:
        (tmp / "budget.json").write_text(json.dumps(payload), encoding="utf-8")

    def test_a_HISTORICAL_month_does_not_inherit_the_live_count(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            self._budget(tmp, {"alias_requests": {}, "daily": {}, "weekly": {}, "total": 0,
                               "alias_requests_month": {"2026-12": {"flint": 40}}})
            store = OrchestrateStore(data_dir=tmp)
            live = store.alias_usage({"flint": "month"}, month="2026-12")
            old = store.alias_usage({"flint": "month"}, month="2026-09")
        self.assertEqual(live.get("flint"), 40, f"the live month must report its own count: {live}")
        self.assertEqual(old.get("flint"), 0,
                         f"an empty historical month must not inherit live usage: {old}")

    def test_a_FUTURE_month_does_not_inherit_the_live_count(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            self._budget(tmp, {"alias_requests": {}, "daily": {}, "weekly": {}, "total": 0,
                               "alias_requests_month": {"2026-12": {"flint": 40}}})
            store = OrchestrateStore(data_dir=tmp)
            fut = store.alias_usage({"flint": "month"}, month="2027-03")
        self.assertEqual(fut.get("flint"), 0,
                         f"a future month must not inherit live usage: {fut}")

    def test_an_EXPLICIT_historical_month_is_returned_when_it_HAS_usage(self):
        """The complement: literal reading must not mean 'always zero'."""
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            self._budget(tmp, {"alias_requests": {}, "daily": {}, "weekly": {}, "total": 0,
                               "alias_requests_month": {"2026-09": {"flint": 7},
                                                         "2026-12": {"flint": 40}}})
            store = OrchestrateStore(data_dir=tmp)
            old = store.alias_usage({"flint": "month"}, month="2026-09")
        self.assertEqual(old.get("flint"), 7, f"September's own count must be returned: {old}")


class ExplicitLiveBucketIsNotExempt(unittest.TestCase):
    """`quota_status` must give one answer for one window, however the caller names it."""

    def _status(self, store, when, reset_day, **kw):
        with mock.patch.object(store, "_configured_reset_day", return_value=reset_day), \
             mock.patch("orchestrate.store._utc_now", return_value=when):
            return store.quota_status("flint", 3, **kw)

    def test_explicit_and_implicit_daily_reads_AGREE(self):
        """The spend sits on the UTC day key, which the explicit local read must still consult."""
        when = dt.datetime(2026, 12, 9, 7, 30, tzinfo=UTC)      # 23:30 PST on the 8th
        import zoneinfo
        la = zoneinfo.ZoneInfo("America/Los_Angeles")
        local_day = when.astimezone(la).strftime("%Y-%m-%d")     # 2026-12-08
        utc_day = when.strftime("%Y-%m-%d")                      # 2026-12-09
        self.assertNotEqual(local_day, utc_day, "fixture must make the calendars disagree")
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            (tmp / "budget.json").write_text(json.dumps({
                "alias_requests": {}, "daily": {}, "weekly": {}, "total": 0,
                # The whole cap booked under the UTC day, the key the local read never names.
                "alias_requests_day": {utc_day: {"flint": 3}},
            }), encoding="utf-8")
            store = OrchestrateStore(data_dir=tmp)
            implicit = self._status(store, when, 4)
            explicit = self._status(store, when, 4, month=local_day)
        self.assertEqual(implicit.get("used"), explicit.get("used"),
                         f"one window, one count: implicit={implicit.get('used')} "
                         f"explicit={explicit.get('used')}")
        self.assertTrue(implicit.get("exhausted") or implicit.get("used") == 3,
                        f"the spent UTC day must be visible at all: {implicit}")


if __name__ == "__main__":
    unittest.main()
