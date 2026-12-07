"""Cap-window accounting audit: does the daily cap reflect TODAY (local), and is usage
carried over from a previous day?

These tests pin the CORRECT behaviour (America/Los_Angeles day boundaries). They are
expected to FAIL against the current store.py, whose `_day_key()` keys on the UTC date,
so a Los_Angeles day is split at 16:00 local instead of at midnight.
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
PKG_PARENT = str(ROOT.parent)
if PKG_PARENT not in sys.path:
    sys.path.insert(0, PKG_PARENT)

from orchestrate import store as store_mod  # noqa: E402
from orchestrate.store import OrchestrateStore  # noqa: E402

LA = __import__("zoneinfo").ZoneInfo("America/Los_Angeles")
UTC = dt.timezone.utc


def _local_to_utc(wall: dt.datetime) -> dt.datetime:
    """Interpret a naive wall-clock time in America/Los_Angeles and return the UTC instant."""
    return wall.replace(tzinfo=LA).astimezone(UTC)


class CapWindowAccountingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.st = OrchestrateStore(data_dir=str(self.tmp / "d"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    # --- pure day-key conversion -----------------------------------------

    def test_day_key_before_local_midnight_is_today_local(self) -> None:
        """23:59 local on 2026-12-06 must key to 2026-12-06, not the UTC date (2026-12-07)."""
        now = _local_to_utc(dt.datetime(2026, 12, 6, 23, 59, 0))
        self.assertEqual(store_mod._day_key(now), "2026-12-06")

    def test_day_key_after_local_midnight_is_next_day(self) -> None:
        now = _local_to_utc(dt.datetime(2026, 12, 7, 0, 1, 0))
        self.assertEqual(store_mod._day_key(now), "2026-12-07")

    def test_day_key_twelve_hours_apart_same_local_day_agree(self) -> None:
        a = _local_to_utc(dt.datetime(2026, 12, 6, 8, 0, 0))
        b = _local_to_utc(dt.datetime(2026, 12, 6, 20, 0, 0))
        self.assertEqual(store_mod._day_key(a), store_mod._day_key(b))
        self.assertEqual(store_mod._day_key(a), "2026-12-06")

    # --- end-to-end reservation bucketing --------------------------------

    def test_requests_around_midnight_land_in_different_buckets(self) -> None:
        with mock.patch.object(store_mod, "_utc_now", return_value=_local_to_utc(dt.datetime(2026, 12, 6, 23, 59, 0))):
            r1 = self.st.reserve_alias_slot("flint", 1000, period="day")
        with mock.patch.object(store_mod, "_utc_now", return_value=_local_to_utc(dt.datetime(2026, 12, 7, 0, 1, 0))):
            r2 = self.st.reserve_alias_slot("flint", 1000, period="day")
        self.assertNotEqual(r1["bucket"], r2["bucket"],
                            "a request at 23:59 and one at 00:01 must not share a day bucket")
        self.assertEqual(r1["bucket"], "2026-12-06")
        self.assertEqual(r2["bucket"], "2026-12-07")

    def test_requests_twelve_hours_apart_same_local_day_same_bucket(self) -> None:
        with mock.patch.object(store_mod, "_utc_now", return_value=_local_to_utc(dt.datetime(2026, 12, 6, 8, 0, 0))):
            r1 = self.st.reserve_alias_slot("flint", 1000, period="day")
        with mock.patch.object(store_mod, "_utc_now", return_value=_local_to_utc(dt.datetime(2026, 12, 6, 20, 0, 0))):
            r2 = self.st.reserve_alias_slot("flint", 1000, period="day")
        self.assertEqual(r1["bucket"], r2["bucket"],
                         "two requests 12h apart in one local day must share a bucket")
        self.assertEqual(r1["bucket"], "2026-12-06")

    def test_yesterdays_bucket_not_counted_in_today_usage(self) -> None:
        # Spend 5 yesterday, then 2 today.
        with mock.patch.object(store_mod, "_utc_now", return_value=_local_to_utc(dt.datetime(2026, 12, 5, 12, 0, 0))):
            for _ in range(5):
                self.st.reserve_alias_slot("flint", 1000, period="day")
        with mock.patch.object(store_mod, "_utc_now", return_value=_local_to_utc(dt.datetime(2026, 12, 6, 12, 0, 0))):
            for _ in range(2):
                self.st.reserve_alias_slot("flint", 1000, period="day")
            qs = self.st.quota_status("flint", 1000, period="day")
        self.assertEqual(qs["used"], 2, "today's usage must not include yesterday's 5")
        self.assertNotEqual(qs["used"], 7)

    def test_per_alias_counts_are_independent(self) -> None:
        for _ in range(3):
            self.st.reserve_alias_slot("flint", 3, period="day")
        self.assertFalse(self.st.reserve_alias_slot("flint", 3, period="day")["granted"])
        qs = self.st.quota_status("beam", 3, period="day")
        self.assertEqual(qs["used"], 0)
        self.assertFalse(qs["exhausted"])

    def test_the_dashboard_day_key_matches_the_store_day_key(self) -> None:
        """Two implementations of "today" is two chances to disagree — and they did.

        After the store moved the per-day counter to local midnight, the dashboard still computed a
        UTC day. The store booked usage under the user's today while the view looked it up under a
        different date, so it showed 0 used and a full allowance on a spent cap. Pin them equal.
        """
        from orchestrate.dashboard import _aggregate as agg

        self.assertEqual(agg._budget_day_key(), store_mod._day_key(),
                         "the dashboard and the store must agree on which day it is")
