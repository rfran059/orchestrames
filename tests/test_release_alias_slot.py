"""An abandoned cap reservation must be returned, and the real destination charged.

`_apply_monthly_cap` increments a counter for the alias the route EXPECTS to dispatch. The vision
re-home path can then move the route to a different alias, because the overflow alias cannot accept
an image. Nothing released the first reservation and nothing charged the destination, so:

  * the abandoned alias burned a request it never received (a real quota is consumed upstream too), and
  * the alias that actually ran was never counted at all.

Measured before the fix: with flint exhausted and `free_alias_cap_overflow: beam`, a
`vision_required` task charged beam and then dispatched to qwen4/deepseek.
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

from orchestrate.store import OrchestrateStore  # noqa: E402


class ReleaseAliasSlotTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="release-slot-"))
        self.store = OrchestrateStore(data_dir=self.tmp / "data")

    def tearDown(self) -> None:
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_a_release_returns_exactly_one_reservation(self) -> None:
        for _ in range(3):
            self.store.reserve_alias_slot("beam", 1000, period="day")
        self.assertEqual(self.store.quota_status("beam", 1000, period="day")["used"], 3)

        out = self.store.release_alias_slot("beam", 1000, period="day")
        self.assertTrue(out["released"])
        self.assertEqual(self.store.quota_status("beam", 1000, period="day")["used"], 2,
                         "the release must give back one slot, not zero and not two")

    def test_a_release_never_goes_below_zero(self) -> None:
        """A double release must not manufacture allowance."""
        self.store.reserve_alias_slot("beam", 1000, period="day")
        self.store.release_alias_slot("beam", 1000, period="day")
        out = self.store.release_alias_slot("beam", 1000, period="day")
        used = self.store.quota_status("beam", 1000, period="day")["used"]
        self.assertEqual(used, 0, f"released below zero: used={used}")
        self.assertFalse(out["released"], "releasing an empty bucket must report nothing released")

    def test_releasing_an_unreserved_alias_is_a_noop(self) -> None:
        out = self.store.release_alias_slot("never-reserved", 1000, period="day")
        self.assertFalse(out["released"])

    def test_an_abandoned_reservation_can_be_handed_to_the_real_destination(self) -> None:
        """The scenario: charge beam, abandon it, charge the alias that actually runs."""
        self.store.reserve_alias_slot("beam", 1000, period="day")   # the cap reservation
        self.store.release_alias_slot("beam", 1000, period="day")   # route re-homed away
        self.store.reserve_alias_slot("deepseek", 100, period="month")  # the real destination

        self.assertEqual(self.store.quota_status("beam", 1000, period="day")["used"], 0,
                         "the abandoned alias is still charged for a request it never received")
        self.assertEqual(self.store.quota_status("deepseek", 100, period="month")["used"], 1,
                         "the alias that actually ran was never metered")


if __name__ == "__main__":
    unittest.main()
