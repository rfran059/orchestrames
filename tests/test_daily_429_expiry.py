"""Daily 429 expiry: a rate-limited DAILY-capped alias parks only until local midnight.

A flat 12-hour cooldown is wrong for a per-day cap: it can hold a route out after its quota
returned, or let it back before midnight. A 429 on flint/beam (or any daily-capped alias) must
park only until the next local midnight, so the new day starts at 0 requests.
"""
from __future__ import annotations

import datetime as dt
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

from orchestrate import ratelimit as RL  # noqa: E402
from orchestrate import store as S  # noqa: E402
from orchestrate.ratelimit import RouteCooldowns  # noqa: E402

LA = __import__("zoneinfo").ZoneInfo("America/Los_Angeles")
UTC = dt.timezone.utc

DAY = 24 * 60 * 60


def _utc(wall_local: dt.datetime) -> dt.datetime:
    return wall_local.replace(tzinfo=LA).astimezone(UTC)


class Daily429ExpiryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.data_dir = self.tmp / "d"

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    # (a) daily alias parks until next local midnight, not 12h
    def test_daily_429_parks_until_next_local_midnight(self) -> None:
        now = _utc(dt.datetime(2026, 12, 6, 14, 30, 0))  # 14:30 local
        with mock.patch.object(S, "_utc_now", return_value=now):
            entry = RL.note_from_http_status(
                429, "commandcode", "recursive/flint-v1.1:free",
                data_dir=str(self.data_dir),
            )
        self.assertIsNotNone(entry)
        self.assertGreater(entry["cooldown_s"], 0)
        self.assertLessEqual(entry["cooldown_s"], DAY)
        # lands on next local midnight
        midnight = _utc(dt.datetime(2026, 12, 7, 0, 0, 0))
        self.assertAlmostEqual(entry["until"], midnight.timestamp(), delta=2.0)
        # helper agrees
        with mock.patch.object(S, "_utc_now", return_value=now):
            secs = S.reset_horizon_seconds("day")
        self.assertAlmostEqual(secs, entry["cooldown_s"], delta=1.0)
        self.assertGreater(secs, 0)
        self.assertLessEqual(secs, DAY)

    def test_helper_seconds_in_range_and_on_midnight(self) -> None:
        now = _utc(dt.datetime(2026, 12, 6, 23, 45, 0))
        with mock.patch.object(S, "_utc_now", return_value=now):
            secs = RL.reset_horizon_seconds(alias="flint")
        self.assertGreater(secs, 0)
        self.assertLessEqual(secs, DAY)
        midnight = _utc(dt.datetime(2026, 12, 7, 0, 0, 0))
        self.assertAlmostEqual(now.timestamp() + secs, midnight.timestamp(), delta=2.0)

    # (b) rolled-over day is not parked, starts fresh
    def test_rolled_over_day_not_parked(self) -> None:
        before_midnight = _utc(dt.datetime(2026, 12, 6, 23, 30, 0))
        after_midnight = _utc(dt.datetime(2026, 12, 7, 0, 30, 0))
        with mock.patch.object(S, "_utc_now", return_value=before_midnight):
            RL.note_from_http_status(
                429, "commandcode", "recursive/flint-v1.1:free",
                data_dir=str(self.data_dir),
            )
        # before midnight: cooling
        with mock.patch.object(S, "_utc_now", return_value=before_midnight):
            self.assertTrue(RL.RouteCooldowns(self.data_dir).is_cooling(
                "commandcode", "recursive/flint-v1.1:free", now=before_midnight.timestamp()))
        # after midnight: expired -> starts fresh
        with mock.patch.object(S, "_utc_now", return_value=after_midnight):
            self.assertFalse(RL.RouteCooldowns(self.data_dir).is_cooling(
                "commandcode", "recursive/flint-v1.1:free", now=after_midnight.timestamp()))
            self.assertIsNone(RL.RouteCooldowns(self.data_dir).active(
                "commandcode", "recursive/flint-v1.1:free", now=after_midnight.timestamp()))

    # (c) monthly-capped alias keeps monthly-scale horizon
    def test_monthly_alias_monthly_horizon(self) -> None:
        now = _utc(dt.datetime(2026, 12, 6, 12, 0, 0))
        with mock.patch.object(S, "_utc_now", return_value=now):
            entry = RL.note_from_http_status(
                429, "nous", "upstage/solar-mini-4-5:free",
                data_dir=str(self.data_dir),
                # `alias` must name the alias, not just describe the period. The cap-period path now
                # requires an alias with a REAL configured cap: `_default_period_for` answers "month"
                # for any unlisted route, so trusting the period alone parked uncapped routes (DeepSeek)
                # until a monthly reset over a transient 429. Solar genuinely is monthly-capped.
                alias="solar",
                period="month",
            )
        self.assertIsNotNone(entry)
        self.assertGreater(entry["cooldown_s"], DAY)
        self.assertLessEqual(entry["cooldown_s"], 31 * DAY)
        with mock.patch.object(S, "_utc_now", return_value=now):
            secs = S.reset_horizon_seconds("month")
        self.assertAlmostEqual(secs, entry["cooldown_s"], delta=2.0)

    # (d) clamp blocks sub-minute and negative windows
    def test_clamp_blocks_subminute_and_negative(self) -> None:
        self.assertEqual(S.clamp_horizon(-5), 60.0)
        self.assertEqual(S.clamp_horizon(0), 60.0)
        self.assertEqual(S.clamp_horizon(30), 60.0)
        self.assertEqual(S.clamp_horizon(59), 60.0)
        self.assertEqual(S.clamp_horizon(60), 60.0)
        self.assertEqual(S.clamp_horizon(10**12), 31 * DAY)
        # ratelimit re-export agrees
        self.assertEqual(RL.clamp_horizon(-1), 60.0)
        self.assertEqual(RL.clamp_seconds(30), 60.0)

    # (e) non-429 statuses park nothing
    def test_non_429_parks_nothing(self) -> None:
        for status in (500, 502, 503, 400, 404, None):
            d = self.tmp / f"d{status}"
            res = RL.note_from_http_status(
                status, "commandcode", "recursive/flint-v1.1:free",
                data_dir=str(d),
            )
            self.assertIsNone(res, f"status {status} should not park")
            # no cooldown file entry
            rc = RouteCooldowns(d)
            self.assertIsNone(rc.active("commandcode", "recursive/flint-v1.1:free"))

    def test_timeout_does_not_park(self) -> None:
        d = self.tmp / "t"
        # A timeout is not an HTTP status; entry point must no-op.
        self.assertIsNone(RL.note_from_http_status(
            None, "commandcode", "recursive/flint-v1.1:free", data_dir=str(d)))
        self.assertIsNone(RouteCooldowns(d).active(
            "commandcode", "recursive/flint-v1.1:free"))


if __name__ == "__main__":
    unittest.main()