"""The daily cap window must break at LOCAL midnight, not at UTC midnight relabelled.

`_budget_day_key()` returns a LOCAL calendar date. The cutoff used to be built from that string with
`.replace(tzinfo=timezone.utc)`, which reinterprets a local date as UTC. In PST that puts the boundary
at 07:00 local, so the view counts yesterday's requests into today's allowance and misses the ones
made since local midnight — a day-capped alias then reads either exhausted or fresh at the wrong time.
"""
from __future__ import annotations

import datetime as dt
import importlib.util as ilu
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))


def _load_agg():
    path = ROOT / "dashboard" / "_aggregate.py"
    spec = ilu.spec_from_file_location("orch_day_start", path)
    mod = ilu.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


class LocalMidnightCutoffTests(unittest.TestCase):
    def setUp(self) -> None:
        self.agg = _load_agg()

    def test_the_cutoff_is_local_midnight(self) -> None:
        ts = self.agg._budget_day_start_ts()
        self.assertIsNotNone(ts)
        local = dt.datetime.fromtimestamp(ts)
        self.assertEqual((local.hour, local.minute, local.second, local.microsecond),
                         (0, 0, 0, 0),
                         f"cutoff must be local midnight, got {local.isoformat()}")

    def test_the_cutoff_matches_the_day_key_it_belongs_to(self) -> None:
        """The instant and the key must name the same local day, or the window is off by one."""
        ts = self.agg._budget_day_start_ts()
        key = self.agg._budget_day_key()
        stamp = dt.datetime.fromtimestamp(ts)
        self.assertEqual(stamp.strftime("%Y-%m-%d"), key)

    def test_the_cutoff_is_not_utc_midnight(self) -> None:
        """Non-vacuity: in a non-UTC zone, local midnight is NOT the UTC-midnight instant."""
        ts = self.agg._budget_day_start_ts()
        key = self.agg._budget_day_key()
        utc_relabelled = dt.datetime.strptime(key, "%Y-%m-%d").replace(
            tzinfo=dt.timezone.utc).timestamp()
        offset = dt.datetime.now().astimezone().utcoffset() or dt.timedelta(0)
        if offset == dt.timedelta(0):
            self.skipTest("host is UTC; the two boundaries coincide and cannot be distinguished")
        self.assertNotEqual(
            int(ts), int(utc_relabelled),
            "the cutoff is still UTC midnight relabelled — the exact bug this guards",
        )

    def test_a_known_moment_maps_to_its_own_local_day(self) -> None:
        """A timestamp just after local midnight belongs to that local date, not the UTC one."""
        # 00:30 local today.
        now = dt.datetime.now()
        local_midnight = now.replace(hour=0, minute=30, second=0, microsecond=0)
        when = local_midnight.timestamp()
        self.assertEqual(self.agg._budget_day_key(when), local_midnight.strftime("%Y-%m-%d"))
        start = self.agg._budget_day_start_ts(when)
        self.assertLessEqual(start, when, "the day window must start before the moment it contains")


if __name__ == "__main__":
    unittest.main()
