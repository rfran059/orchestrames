"""A transient 429 on an UNCAPPED route must not park it until a billing reset.

`_default_period_for` answers "month" for any alias not in the cap table — a bucketing convention, not
a claim that the alias has a monthly allowance. The 429 path used that answer directly, so a momentary
throttle on DeepSeek (no request cap at all) parked the route until the next MONTHLY reset. One burst
disabled a fully usable model for weeks.

Reset-bound cooldowns are for exhausted allowances. A route with no allowance has nothing to reset.
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

from orchestrate import ratelimit as RL  # noqa: E402
from orchestrate import store as ST  # noqa: E402

FLINT = "recursive/flint-v1.1:free"
DEEPSEEK = "deepseek/deepseek-v4.1-flash"


class UncappedRouteCooldownTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="uncapped-"))

    def _park(self, alias: str, model: str, status: int = 429):
        RL.note_from_http_status(status, "commandcode", model, data_dir=self.tmp,
                                 alias=alias, period=None)
        return RL.RouteCooldowns(self.tmp).active("commandcode", model)

    def test_a_capped_daily_alias_parks_until_midnight(self) -> None:
        """The behaviour the user asked for must survive: flint still parks to its reset."""
        parked = self._park("flint", FLINT)
        self.assertIsNotNone(parked, "a 429 on flint parked nothing")
        hours = parked["remaining_s"] / 3600.0
        self.assertLessEqual(hours, 24.0)
        self.assertGreater(hours, 0)
        # Must be the midnight horizon, not the flat 12h default (they differ unless it is exactly noon).
        self.assertNotAlmostEqual(hours, 12.0, delta=0.02,
                                 msg="flint got the flat 12h default instead of the reset horizon")

    def test_an_uncapped_alias_gets_a_bounded_cooldown_not_a_month(self) -> None:
        """DeepSeek has no request cap, so a monthly park is a multi-week outage for one burst."""
        parked = self._park("deepseek", DEEPSEEK)
        self.assertIsNotNone(parked, "a 429 parked nothing at all")
        hours = parked["remaining_s"] / 3600.0
        self.assertLessEqual(
            hours, 13.0,
            f"an uncapped route was parked {hours:.1f}h; a transient throttle must not become a "
            f"multi-week outage",
        )

    def test_an_uncapped_alias_is_not_parked_for_a_month(self) -> None:
        parked = self._park("deepseek", DEEPSEEK)
        days = parked["remaining_s"] / 86400.0
        self.assertLess(days, 1.0, f"uncapped route parked {days:.1f} days")

    def test_non_rate_limit_statuses_still_park_nothing(self) -> None:
        for status in (500, 503, 408, 200):
            tmp = Path(tempfile.mkdtemp(prefix=f"nr-{status}-"))
            RL.note_from_http_status(status, "commandcode", FLINT, data_dir=tmp,
                                     alias="flint", period="day")
            self.assertIsNone(RL.RouteCooldowns(tmp).active("commandcode", FLINT),
                              f"status {status} parked a route")

    def test_capped_alias_detection(self) -> None:
        self.assertTrue(ST._is_capped_alias("flint"))
        self.assertTrue(ST._is_capped_alias("beam"))
        self.assertTrue(ST._is_capped_alias("solar"))
        self.assertFalse(ST._is_capped_alias("deepseek"),
                         "deepseek has no request cap and must not be treated as reset-bound")


if __name__ == "__main__":
    unittest.main()
