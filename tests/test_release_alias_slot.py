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


class HistoricalReleaseIsIsolated(unittest.TestCase):
    """Releasing a bucket the caller NAMED must not touch the live allowance.

    The twin search was unconditional, so `release_alias_slot(month=<past>)` on an EMPTY historical
    bucket found a positive live twin and returned released=true while decrementing the live balance —
    a release against nothing, spending real quota.
    """

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="release-hist-"))
        self.store = OrchestrateStore(data_dir=self.tmp / "data")

    def tearDown(self) -> None:
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_an_EMPTY_named_historical_bucket_releases_nothing(self):
        self.store.reserve_alias_slot("flint", 10, period="month")
        live_before = self.store.quota_status("flint", 10, period="month")["used"]
        out = self.store.release_alias_slot("flint", 10, month="2025-01")
        live_after = self.store.quota_status("flint", 10, period="month")["used"]
        self.assertFalse(out["released"],
                         f"an empty historical bucket holds no reservation: {out}")
        self.assertEqual(live_after, live_before,
                         f"a historical release must not spend live quota "
                         f"({live_before} -> {live_after})")

    def test_a_POPULATED_named_historical_bucket_releases_only_itself(self):
        """A release is measured on the HISTORICAL bucket it names, not on a max across every key.

        The reader takes a MAX over candidate buckets, and a bare historical month is itself a
        candidate, so "the live total must not move" is not the property to assert here — the property
        is that the NAMED bucket gives back exactly one slot and no other bucket changes.
        """
        import json as _json
        self.store.reserve_alias_slot("flint", 10, month="2025-01", period="month")
        self.store.reserve_alias_slot("flint", 10, month="2025-01", period="month")
        before = _json.loads((self.tmp / "data" / "budget.json").read_text(encoding="utf-8"))
        from orchestrate.store import _month_key
        live_key = _month_key()
        live_map_before = dict((before.get("alias_requests_month") or {}).get(live_key) or {})
        out = self.store.release_alias_slot("flint", 10, month="2025-01")
        after = _json.loads((self.tmp / "data" / "budget.json").read_text(encoding="utf-8"))
        hist_before = int((before["alias_requests_month"]["2025-01"]).get("flint", 0))
        hist_after = int((after["alias_requests_month"]["2025-01"]).get("flint", 0))
        self.assertTrue(out["released"], out)
        self.assertEqual(hist_after, hist_before - 1,
                         f"the NAMED bucket must give back exactly one slot "
                         f"({hist_before} -> {hist_after})")
        live_map_after = dict((after.get("alias_requests_month") or {}).get(live_key) or {})
        self.assertEqual(live_map_after, live_map_before,
                         f"no OTHER bucket may change: {live_map_before} -> {live_map_after}")


class SameMonthSiblingAndMixedSpellings(unittest.TestCase):
    """Release must identify the RESERVATION, not merely a bucket in the same month.

    Two failures this pins:
      * a historical cycle QUALIFIED IN THE SAME MONTH as the live one (`2027-01@2027-01-04` while
        `2027-01@2027-01-11` is live) was treated as live because only the month label matched, so an
        empty bucket could report a successful release and clear the live projection;
      * an explicit live grant wrote the bare month while an implicit release targeted the qualified
        key, so one release could empty BOTH reservations instead of returning one slot.
    """

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="release-sibling-"))
        self.store = OrchestrateStore(data_dir=self.tmp / "data")

    def tearDown(self) -> None:
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_an_EMPTY_SAME_MONTH_sibling_releases_nothing(self):
        import json as _json
        from unittest import mock as _mock
        from orchestrate.store import _cycle_key, _cycle_start_ts, _month_key
        import datetime as _dt

        self.store.reserve_alias_slot("flint", 10, period="month")
        before = _json.loads((self.tmp / "data" / "budget.json").read_text(encoding="utf-8"))
        live_keys = {k: v for k, v in (before.get("alias_requests_month") or {}).items()
                     if "flint" in (v or {})}
        # A sibling in the SAME month but a DIFFERENT cycle.
        sibling = _cycle_key(_month_key(),
                             _cycle_start_ts(_dt.datetime(2026, 1, 4, tzinfo=_dt.timezone.utc)
                                             .timestamp()))
        out = self.store.release_alias_slot("flint", 10, month=sibling, period="month")
        after = _json.loads((self.tmp / "data" / "budget.json").read_text(encoding="utf-8"))
        live_after = {k: v for k, v in (after.get("alias_requests_month") or {}).items()
                      if "flint" in (v or {})}
        self.assertFalse(out["released"],
                         f"a sibling cycle holds no reservation: {out}")
        self.assertEqual(live_after, live_keys,
                         f"no live counter may change: {live_keys} -> {live_after}")

    def test_a_MIXED_explicit_grant_and_implicit_release_returns_one_slot(self):
        # Explicitly naming the live month must land on the SAME counter an implicit release targets.
        from orchestrate.store import _month_key
        live = _month_key()
        self.store.reserve_alias_slot("flint", 10, month=live, period="month")
        self.store.reserve_alias_slot("flint", 10, month=live, period="month")
        self.store.release_alias_slot("flint", 10, period="month")
        used = self.store.quota_status("flint", 10, period="month")["used"]
        self.assertEqual(used, 1,
                         f"two explicit grants minus one implicit release must leave one: {used}")


class EverySpellingPairResolvesToOneCounter(unittest.TestCase):
    """grant and release must address the SAME counter, however each spells the window.

    `reserve_alias_slot` maps a bare month naming the live window onto the qualified counter, but
    `release_alias_slot` used to leave it bare — so `reserve(month="2026-12")` then
    `release(month="2026-12")` returned released=true, decremented an EMPTY mirror, and left the real
    reservation charged. All three pairings are pinned here and checked after a RELOAD.
    """

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="release-spell-"))
        self.store = OrchestrateStore(data_dir=self.tmp / "data")

    def tearDown(self) -> None:
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _reloaded_used(self) -> int:
        fresh = OrchestrateStore(data_dir=self.tmp / "data")
        return fresh.quota_status("flint", 10, period="month")["used"]

    def _live_month(self) -> str:
        """The month that is live RIGHT NOW, from the same helper the store uses.

        Hard-coding `2026-12` made these fixtures describe a HISTORICAL month once that cycle passed, so
        they silently stopped testing two spellings of one live bucket.
        """
        from orchestrate.store import _month_key
        return _month_key()

    def _pair(self, grant_month, release_month) -> None:
        self.store.reserve_alias_slot("flint", 10, month=grant_month, period="month")
        self.assertEqual(self._reloaded_used(), 1, "the grant must land somewhere")
        out = self.store.release_alias_slot("flint", 10, month=release_month, period="month")
        self.assertTrue(out["released"], f"the same allowance must be released: {out}")
        self.assertEqual(
            self._reloaded_used(), 0,
            f"pairing {(grant_month, release_month)} must return the slot, not leave it charged")

    def test_bare_grant_bare_release(self):
        live = self._live_month()
        self._pair(live, live)

    def test_implicit_grant_bare_release(self):
        self._pair(None, self._live_month())

    def test_bare_grant_implicit_release(self):
        self._pair(self._live_month(), None)


if __name__ == "__main__":
    unittest.main()
