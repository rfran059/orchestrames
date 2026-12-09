"""Migration must carry the ONE bare balance the aggregate reader reports — its MAXIMUM, not their sum.

The reader treats bare (unqualified) buckets as ALTERNATIVES: they are carried balances from the
pre-ledger document, at most one of which is the alias's spend, so `_monthly_used` takes
`bare_total = max(...)`. `_ledger_migrate` wrote a row for EVERY bucket the shared predicate accepted,
so the ledger then held the SUM of numbers the reader had treated as alternatives.

Measured consequence: an alias whose document holds two eligible, unmirrored bare balances of 2 and 3
reported 3 before the first write and 5 after it — the grant that established the ledger invented two
bookings on a cap of 3, and a reload kept them.

The fix is to migrate exactly the balance the reader reports: the max over the SAME accept set (same
`_legacy_bucket_live_at`, same `bare_ok`), as ONE row carrying that amount at the winning bucket's own
in-window instant. Qualified buckets are untouched: they are DISTINCT bookings and the reader sums
them.

Each assertion below fails against the per-bucket migration (verified by restoring it; the first
assertion then reports `5 != 3`).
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
ALIAS = "flint"
#: Read/act instant: Dec 6 under reset day 4 is inside Dec 4 - Jan 4, so both carried balances are
#: live. The alias-level booking stamp is the same instant, which is the only timing evidence a
#: pre-`booked_keys` document carries.
NOW = dt.datetime(2026, 12, 6, 12, 0, 0, tzinfo=UTC)
RESET_DAY = 4


def _seed_two_bare_balances(tmp: Path) -> None:
    """The on-disk shape of an install that carries TWO bare balances and no ledger.

    Neither bucket has its own `booked_keys` record; the alias-level `booked_ts` is inside the live
    window, which is what makes both of them eligible for the shared predicate.
    """
    (tmp / "budget.json").write_text(json.dumps({
        "alias_requests": {}, "daily": {}, "weekly": {}, "total": 0,
        "alias_requests_month": {
            "2026-11": {ALIAS: 3},
            "2026-12": {ALIAS: 2},
        },
        "month_key_cutover": {ALIAS: {
            "ts": NOW.timestamp(),
            "booked_ts": NOW.timestamp(),
            "reset_day": RESET_DAY,
            "history": [RESET_DAY],
        }},
    }), encoding="utf-8")


class TwoBareBalancesAreOneNumberBeforeAndAfterMigration(unittest.TestCase):
    """The ledger may not hold more than the reader it replaces said was there."""

    def _call(self, store, fn, cap=None, when=NOW):
        with mock.patch.object(store, "_configured_reset_day", return_value=RESET_DAY), \
             mock.patch("orchestrate.store._utc_now", return_value=when):
            return fn(store)

    def _status(self, tmp: Path, cap: int) -> dict:
        store = OrchestrateStore(data_dir=tmp)
        return self._call(store, lambda s: s.quota_status(ALIAS, cap, period="month"))

    def _reserve(self, tmp: Path, cap: int) -> dict:
        store = OrchestrateStore(data_dir=tmp)
        return self._call(store, lambda s: s.reserve_alias_slot(ALIAS, cap, period="month"))

    def _release(self, tmp: Path, cap: int) -> dict:
        store = OrchestrateStore(data_dir=tmp)
        return self._call(store, lambda s: s.release_alias_slot(ALIAS, cap, period="month"))

    def _ledger(self, tmp: Path) -> list:
        raw = json.loads((tmp / "budget.json").read_text(encoding="utf-8"))
        return list((raw.get("alias_bookings_month") or {}).get(ALIAS) or [])

    def test_the_two_balances_read_three_and_still_read_three_after_a_reload(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            _seed_two_bare_balances(tmp)
            # 1. THE AGGREGATE READER, before this build has persisted anything: 3 (the max), not 5.
            before = self._status(tmp, 3)
            # 2. THE WRITE THAT ESTABLISHES THE LEDGER. The cap is already spent (3 of 3), so the
            #    reservation is refused — and the refusal still persists, which is what makes the
            #    migrated ledger reachable on the next load.
            attempt = self._reserve(tmp, 3)
            after_write = self._ledger(tmp)
            # 3. A FRESH LOAD: from here the ledger is the sole authority.
            reloaded = self._status(tmp, 3)
            # 4. ONE RELEASE RETURNS ONE BOOKING.
            out = self._release(tmp, 3)
            released = self._status(tmp, 3)

        self.assertEqual(
            before.get("used"), 3,
            "two eligible unmirrored bare balances are ALTERNATIVES, not addends: the reader reports "
            f"their maximum, 3. Reading 5 means the migration summed them: {before}")
        self.assertTrue(before.get("exhausted"), f"3 of 3 is exhausted: {before}")
        self.assertFalse(attempt.get("granted"), f"a spent cap must refuse: {attempt}")
        totals = [int(r.get("n", 0)) for r in after_write if isinstance(r, dict)]
        self.assertEqual(
            sum(totals), 3,
            f"migration wrote {sum(totals)} worth of bookings for a balance the reader called 3: "
            f"{after_write}")
        self.assertEqual(
            len(after_write), 1,
            f"the carried balance is ONE number, so it is ONE row: {after_write}")
        self.assertEqual(
            reloaded.get("used"), 3,
            f"after the grant and a fresh reload usage must STILL be 3: {reloaded}")
        self.assertTrue(out.get("released"),
                        f"the carried booking is live and must be releasable: {out}")
        self.assertEqual(
            released.get("used"), 2,
            f"one release returns one booking, leaving 2 of the 3 carried: {released}")

    def test_a_successful_grant_adds_exactly_one_to_the_carried_balance(self) -> None:
        """The other half of the property: the ledger must not lose the balance the reader counted."""
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            _seed_two_bare_balances(tmp)
            before = self._status(tmp, 10)
            grant = self._reserve(tmp, 10)
            reloaded = self._status(tmp, 10)
            first = self._release(tmp, 10)
            after_first = self._status(tmp, 10)
            second = self._release(tmp, 10)
            after_second = self._status(tmp, 10)

        self.assertEqual(before.get("used"), 3, f"3, not 5: {before}")
        self.assertTrue(grant.get("granted"), f"3 of 10 must grant: {grant}")
        self.assertEqual(
            reloaded.get("used"), 4,
            f"the carried 3 plus the one new booking is 4 (a sum here would say 6): {reloaded}")
        self.assertTrue(first.get("released"), f"{first}")
        self.assertEqual(after_first.get("used"), 3,
                         f"one release leaves the carried balance: {after_first}")
        self.assertTrue(second.get("released"), f"{second}")
        self.assertEqual(after_second.get("used"), 2,
                         f"the second release removes one carried booking: {after_second}")


if __name__ == "__main__":
    unittest.main()
