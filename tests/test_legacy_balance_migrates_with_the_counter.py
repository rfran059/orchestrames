"""A carried balance the COUNTER counts must be the one MIGRATION carries — or a grant erases it.

The judge's case: on Jan 6 under reset day 4, a December balance whose only timing evidence is an
alias-level Jan 5 booking stamp (made under a reset-day-11 policy) and which has no `booked_keys`
entry. The aggregate fallback accepted it, so admission saw 2 of 3 used and granted the last slot —
but `_ledger_migrate` had its own, NARROWER bare-key rule that never consulted `_legacy_ts`, so it
migrated nothing, the grant established a ledger holding only the new booking, and the reload
reported 1 of 3. The cap reopened while the live window ran on.

The fix is one predicate (`_legacy_bucket_live_at`) called by BOTH the aggregate reader and the
migration, which is why these tests assert agreement rather than each rule separately: two copies of
a rule drift, and the drift is invisible until a write makes one of them authoritative.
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
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

from orchestrate.store import OrchestrateStore  # noqa: E402

UTC = dt.timezone.utc
CAP = 3
#: The alias-level booking stamp: booked Jan 5 under the day-11 policy, so its bucket is `2026-12`.
BOOKED_TS = dt.datetime(2027, 1, 5, tzinfo=UTC).timestamp()
#: Read/act instants. Jan 6 under reset day 4 is inside Jan 4 - Feb 4, so the December charge is live;
#: Jan 11 under day 4 is still inside the same window, so it must STILL hold there.
JAN_6 = dt.datetime(2027, 1, 6, 12, tzinfo=UTC)
JAN_11 = dt.datetime(2027, 1, 11, 12, tzinfo=UTC)


def _seed_legacy_partial(tmp: Path, carried: int = 2) -> None:
    """The on-disk shape of a real pre-`booked_keys` install.

    `alias_requests_month` holds the spend in the BARE `2026-12` bucket, and the cutover record
    carries a reset day, a history and a `booked_ts` — but NO `booked_keys`, which is what every
    install upgraded from an older build looks like.
    """
    (tmp / "budget.json").write_text(json.dumps({
        "alias_requests": {}, "daily": {}, "weekly": {}, "total": 0,
        "alias_requests_month": {"2026-12": {"flint": carried}},
        "month_key_cutover": {"flint": {"ts": dt.datetime(2026, 12, 20, tzinfo=UTC).timestamp(),
                                        "booked_ts": BOOKED_TS,
                                        "reset_day": 11, "history": [11]}},
    }), encoding="utf-8")


class ACarriedBalanceSurvivesTheGrantThatEstablishesTheLedger(unittest.TestCase):
    """The aggregate and the migration must accept the SAME balances, before and after a reload."""

    def _call(self, store, fn, when, reset_day):
        with mock.patch.object(store, "_configured_reset_day", return_value=reset_day), \
             mock.patch("orchestrate.store._utc_now", return_value=when):
            return fn()

    def _status(self, store, when=JAN_6, reset_day=4):
        return self._call(store, lambda: store.quota_status("flint", CAP, period="month"),
                          when, reset_day)

    def _reserve(self, store, when=JAN_6, reset_day=4):
        return self._call(store, lambda: store.reserve_alias_slot("flint", CAP, period="month"),
                          when, reset_day)

    def _budget(self, tmp: Path) -> dict:
        return json.loads((tmp / "budget.json").read_text(encoding="utf-8"))

    def test_the_aggregate_sees_the_balance_and_the_ledger_keeps_it_in_step(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            _seed_legacy_partial(tmp)
            store = OrchestrateStore(data_dir=tmp)
            # 1. NO LEDGER YET: this figure can only come from the aggregate fallback.
            before = self._status(store)
            # 2. THE GRANT IS THE WRITE THAT ESTABLISHES THE LEDGER.
            grant = self._reserve(store)
            after_grant = self._status(OrchestrateStore(data_dir=tmp))
            # 3. RELOAD: from here the ledger is the sole authority.
            reloaded = self._status(OrchestrateStore(data_dir=tmp))
            disk = self._budget(tmp)
            # 4. AND THE CAP IS NOT REOPENED.
            refused = self._reserve(OrchestrateStore(data_dir=tmp))

        self.assertEqual(before.get("used"), 2,
                         f"the carried December balance must be counted by the aggregate: {before}")
        self.assertFalse(before.get("exhausted"), f"2 of 3 still has one slot: {before}")
        self.assertTrue(grant.get("granted"), f"2 of 3 must grant the last slot: {grant}")
        self.assertEqual(int(grant.get("used")), CAP,
                         f"the carried 2 plus this grant is a full cap: {grant}")
        self.assertEqual(after_grant.get("used"), 3,
                         f"carried 2 + 1 granted = 3: {after_grant}")
        self.assertEqual(reloaded.get("used"), 3,
                         f"after a RELOAD the carried spend must still be there — the ledger the "
                         f"grant established must hold every balance the aggregate accepted: "
                         f"{reloaded} (ledger={disk.get('alias_bookings_month')})")
        self.assertTrue(reloaded.get("exhausted"),
                        f"the cap is spent after the reload: {reloaded}")
        self.assertFalse(refused.get("granted"),
                         f"capacity must NOT reopen without a rollover: {refused}")
        # THE CARRIED ROW IS THE ONE MIGRATION WROTE, AT THE ALIAS-LEVEL BOOKING TIME. A migration
        # that skipped this bucket leaves only the new qualified row, so this is the positive record
        # that the December spend was CARRIED rather than described by a bare counter that a reload
        # would stop reading.
        rows = {str(r.get("bucket")): r for r in (disk.get("alias_bookings_month") or {}).get(
            "flint", []) if isinstance(r, dict)}
        self.assertIn("2026-12", rows,
                      f"the carried December balance must become a ledger row: "
                      f"{disk.get('alias_bookings_month')}")
        self.assertEqual(int(rows["2026-12"].get("n", 0)), 2,
                         f"one row carrying the whole balance: {rows['2026-12']}")
        self.assertAlmostEqual(float(rows["2026-12"].get("at", 0)), BOOKED_TS, delta=1.0,
                               msg=f"the carried row must carry the alias-level booking instant, "
                                   f"not the read clock: {rows['2026-12']}")

    def test_the_carried_balance_still_holds_at_the_named_rollover_instant(self):
        """The window that contains Jan 11 is Jan 4 - Feb 4, so the charge must not evaporate there.

        A migration that re-derived the key from the READ clock resolved the day-11 policy to
        `2027-01` on Jan 11 and found nothing, which is why the booking instant — not the read
        instant — has to be recorded.
        """
        for label, when in (("Jan 6", JAN_6), ("Jan 11", JAN_11)):
            with tempfile.TemporaryDirectory() as d:
                tmp = Path(d)
                _seed_legacy_partial(tmp)
                grant = self._reserve(OrchestrateStore(data_dir=tmp), when)
                reloaded = self._status(OrchestrateStore(data_dir=tmp), when)
            self.assertTrue(grant.get("granted"),
                            f"{label}: 2 of 3 must grant: {grant}")
            self.assertEqual(reloaded.get("used"), 3,
                             f"{label}: the carried spend must survive the reload: {reloaded}")
            self.assertTrue(reloaded.get("exhausted"),
                            f"{label}: the cap is spent: {reloaded}")


class AnUndateableBalanceIsPreservedByBothReaders(unittest.TestCase):
    """No stamp at all, but migration history and a count: preserved — and migrated as such.

    This is the third arm of the predicate. It counts once in the aggregate and must therefore also
    migrate; otherwise the same grant-then-reload erasure happens to a balance nobody can date.
    """

    def _call(self, store, fn, when, reset_day):
        with mock.patch.object(store, "_configured_reset_day", return_value=reset_day), \
             mock.patch("orchestrate.store._utc_now", return_value=when):
            return fn()

    def test_an_undateable_balance_is_counted_and_carried(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            (tmp / "budget.json").write_text(json.dumps({
                "alias_requests": {}, "daily": {}, "weekly": {}, "total": 0,
                "alias_requests_month": {"2026-12": {"flint": 2}},
                # NO `ts` AND NO `booked_ts`: nothing dateable, but this alias HAS history.
                "month_key_cutover": {"flint": {"reset_day": 11, "history": [11]}},
            }), encoding="utf-8")
            store = OrchestrateStore(data_dir=tmp)
            before = self._call(store, lambda: store.quota_status("flint", CAP, period="month"),
                                JAN_6, 4)
            grant = self._call(store, lambda: store.reserve_alias_slot("flint", CAP, period="month"),
                               JAN_6, 4)
            reloaded = self._call(
                OrchestrateStore(data_dir=tmp),
                lambda: OrchestrateStore(data_dir=tmp).quota_status("flint", CAP, period="month"),
                JAN_6, 4)
        self.assertEqual(before.get("used"), 2,
                         f"an undateable balance with history must be preserved: {before}")
        self.assertTrue(grant.get("granted"), f"2 of 3 must grant: {grant}")
        self.assertEqual(reloaded.get("used"), 3,
                         f"the preserved balance must also MIGRATE, or the grant erases it: "
                         f"{reloaded}")


if __name__ == "__main__":
    unittest.main()
