"""Two ways a monthly migration can lie, both about WHICH cycle a count belongs to.

1. A reset-day change can make two different cycles share one `YYYY-MM` key: a Jan 5 grant under day 4
   writes `2027-01`, and after switching to day 11 the new Jan 11 cycle also writes `2027-01`. The raw
   count cannot say which cycle it came from, so without the booking identity it is charged to a cycle
   that never spent it.
2. An OLD on-disk record has no `booked_keys` at all — only a reset day. Reading that as an empty mapping
   ("migrated, nothing to carry") silently drops the spend. It must be distinguishable from absence.

These drive the real store, seed a legacy `budget.json`, reload, and compare admission with Status.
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
CAP = 2


def _at(*a) -> dt.datetime:
    return dt.datetime(*a, tzinfo=UTC)


class ReusedMonthKeyBelongsToTheOldCycle(unittest.TestCase):
    def _reserve(self, store, when, reset_day):
        with mock.patch.object(store, "_configured_reset_day", return_value=reset_day), \
             mock.patch("orchestrate.store._utc_now", return_value=when):
            return store.reserve_alias_slot("flint", CAP, period="month")

    def _status(self, store, when, reset_day):
        with mock.patch.object(store, "_configured_reset_day", return_value=reset_day), \
             mock.patch("orchestrate.store._utc_now", return_value=when):
            return store.quota_status("flint", CAP, period="month")

    def test_a_count_in_a_REUSED_key_does_not_refuse_the_fresh_cycle(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            # Spend the cap under day 4 on Jan 5 — the key is `2027-01`.
            store = OrchestrateStore(data_dir=tmp)
            self.assertTrue(self._reserve(store, _at(2027, 1, 5, 12), 4).get("granted"))
            self.assertTrue(self._reserve(store, _at(2027, 1, 5, 13), 4).get("granted"))
            keys = list((json.loads((tmp / "budget.json").read_text(encoding="utf-8"))
                         .get("alias_requests_month") or {}))
            self.assertTrue(any(k.startswith("2027-01") for k in keys),
                            f"the Jan 5 spend must be under a `2027-01` key: {keys}")
            self.assertTrue(any("@" in k for k in keys),
                            f"a monthly write must be CYCLE-QUALIFIED so two cycles cannot collide: "
                            f"{keys}")
            # Switch to reset day 11. Its first cycle is Dec 11 - Jan 11, so Jan 6 is the SAME window:
            # the charge must still hold.
            fresh = OrchestrateStore(data_dir=tmp)
            held = self._reserve(fresh, _at(2027, 1, 6, 12), 11)
            status_held = self._status(fresh, _at(2027, 1, 6, 12), 11)
            # At the Jan 11 rollover that window ends and capacity must return.
            released = self._reserve(OrchestrateStore(data_dir=tmp), _at(2027, 1, 12, 12), 11)
        self.assertFalse(held.get("granted"), f"Jan 6 is inside Dec 11 - Jan 11: {held}")
        self.assertTrue(status_held.get("exhausted"),
                        f"Status must agree the window is spent: {status_held}")
        self.assertTrue(released.get("granted"),
                        f"the Jan 11 rollover must restore capacity: {released}")

    def test_Status_and_the_reader_AGREE_at_the_rollover_BEFORE_any_grant(self):
        """The disagreement has to be checked BEFORE a new grant masks it.

        Asserting only after admitting lets the fresh grant make Status look right for the wrong reason.
        Both surfaces must report ZERO on the first read of the new cycle.
        """
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            store = OrchestrateStore(data_dir=tmp)
            self.assertTrue(self._reserve(store, _at(2027, 1, 5, 12), 4).get("granted"))
            self.assertTrue(self._reserve(store, _at(2027, 1, 5, 13), 4).get("granted"))
            fresh = OrchestrateStore(data_dir=tmp)
            after = _at(2027, 1, 12, 12)
            status = self._status(fresh, after, 11)
            shared = (mock.patch.object(fresh, "_configured_reset_day", return_value=11),
                      mock.patch("orchestrate.store._utc_now", return_value=after))
            with shared[0], shared[1]:
                totals = fresh.alias_window_totals({"flint": CAP}, {"flint": "month"})
        self.assertEqual(status.get("used"), 0,
                         f"the reused key's old count must not survive the rollover: {status}")
        self.assertFalse(status.get("exhausted"), f"the new cycle is fresh: {status}")
        self.assertEqual(int(totals["flint"]["used"]), 0,
                         f"the reader must agree with Status before any grant: {totals}")

    def test_a_LEGACY_record_without_booked_keys_still_carries(self):
        """No `booked_keys` at all — the shape every real install has before this build writes one.

        The charge was booked Jan 5 under day 11, so it sits in `2026-12`. Deriving the legacy bucket from
        the READ clock breaks this at Jan 11: that policy then resolves to `2027-01`, the December bucket
        is never consulted, and an exhausted allowance opens while the live window runs to Feb 4.
        """
        def _seed(tmp: Path) -> None:
            (tmp / "budget.json").write_text(json.dumps({
                "alias_requests": {}, "daily": {}, "weekly": {}, "total": 0,
                "alias_requests_month": {"2026-12": {"flint": CAP}},
                "month_key_cutover": {"flint": {"ts": _at(2026, 12, 20).timestamp(),
                                                "booked_ts": _at(2027, 1, 5).timestamp(),
                                                "reset_day": 11, "history": [11]}},
            }), encoding="utf-8")

        for label, when in (("Jan 6", _at(2027, 1, 6, 12)), ("Jan 11", _at(2027, 1, 11, 12))):
            with tempfile.TemporaryDirectory() as d:
                tmp = Path(d)
                _seed(tmp)
                store = OrchestrateStore(data_dir=tmp)
                res = self._reserve(store, when, 4)
                status = self._status(store, when, 4)
            self.assertFalse(res.get("granted"),
                             f"{label}: a legacy marker's spend must still be found: {res}")
            self.assertTrue(status.get("exhausted"),
                            f"{label}: Status must see the same legacy spend: {status}")


class PartialLegacyBalanceSurvivesTheFirstGrant(unittest.TestCase):
    """The FIRST live grant must not erase a pre-upgrade balance.

    A real pre-upgrade file has 2 of 3 spent in the BARE live month and nothing qualified. Admission
    correctly sees 2 and grants the last slot — but writing `1` to the qualified bucket and then
    projecting `1` over the bare `2` erased the migration record, and after a reload the reader saw only
    the qualified `1` (the projection is excluded as a copy) and reopened capacity.
    """

    CAP = 3

    def test_the_bare_balance_is_absorbed_not_overwritten(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            from orchestrate.store import _month_key
            live = _month_key()
            (tmp / "budget.json").write_text(json.dumps({
                "alias_requests": {}, "daily": {}, "weekly": {}, "total": 0,
                # A pre-upgrade file: NO `month_key_cutover`, spend only in the bare live month.
                "alias_requests_month": {live: {"flint": 2}},
            }), encoding="utf-8")
            store = OrchestrateStore(data_dir=tmp)
            res = store.reserve_alias_slot("flint", self.CAP, period="month")
            after = OrchestrateStore(data_dir=tmp).quota_status("flint", self.CAP, period="month")
            refused = OrchestrateStore(data_dir=tmp).reserve_alias_slot(
                "flint", self.CAP, period="month")
        self.assertTrue(res.get("granted"), f"2 of 3 must grant: {res}")
        self.assertEqual(int(res.get("used")), self.CAP,
                         f"the carried 2 plus this grant is a full cap: {res}")
        self.assertEqual(after.get("used"), self.CAP,
                         f"after a reload the spent balance must still be visible: {after}")
        self.assertTrue(after.get("exhausted"), f"the cap is spent: {after}")
        self.assertFalse(refused.get("granted"),
                         f"capacity must NOT reopen without a rollover: {refused}")


class RenameCarriesTheLedger(unittest.TestCase):
    """Renaming must move the BOOKINGS, not just the counters.

    The ledger overrides the counters, so a rename that moved only the maps left the new alias with no
    rows — a full allowance, i.e. a re-grant — while the old alias kept rows nothing would ever read.
    """

    CAP = 4

    def test_a_rename_moves_usage_and_still_splits_a_later_boundary(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            store = OrchestrateStore(data_dir=tmp)
            for when in (_at(2027, 1, 20, 12), _at(2027, 1, 25, 12)):
                with mock.patch.object(store, "_configured_reset_day", return_value=11),                         mock.patch("orchestrate.store._utc_now", return_value=when):
                    self.assertTrue(store.reserve_alias_slot("flint", self.CAP,
                                                             period="month").get("granted"))
            store.rename_alias_usage("flint", "swift")
            reader = OrchestrateStore(data_dir=tmp)
            with mock.patch.object(reader, "_configured_reset_day", return_value=11),                     mock.patch("orchestrate.store._utc_now", return_value=_at(2027, 1, 26, 12)):
                renamed = reader.quota_status("swift", self.CAP, period="month")
                orphan = reader.quota_status("flint", self.CAP, period="month")
            # And the moved rows can still be split by a boundary between the two bookings.
            splitter = OrchestrateStore(data_dir=tmp)
            with mock.patch.object(splitter, "_configured_reset_day", return_value=22),                     mock.patch("orchestrate.store._utc_now", return_value=_at(2027, 1, 28, 12)):
                split = splitter.quota_status("swift", self.CAP, period="month")
        self.assertEqual(renamed.get("used"), 2, f"the new alias inherits both bookings: {renamed}")
        self.assertEqual(orphan.get("used"), 0, f"nothing is left under the old name: {orphan}")
        self.assertEqual(split.get("used"), 1,
                         f"the moved rows still split at a Jan 22 opening: {split}")


class MigrationIsLosslessAboveOneHundredThousand(unittest.TestCase):
    """A migrated balance must not be truncated, and must not be expanded per unit.

    The first migration expanded one row per unit and capped at 100,000, so a cap of 100,001 with
    100,001 spent left one slot available — an exhausted allowance that grants.
    """

    def test_a_cap_above_the_old_truncation_point_stays_spent(self):
        from orchestrate.store import _month_key
        cap = 100_001
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            live = _month_key()
            (tmp / "budget.json").write_text(json.dumps({
                "alias_requests": {}, "daily": {}, "weekly": {}, "total": 0,
                "alias_requests_month": {live: {"flint": cap}},
            }), encoding="utf-8")
            store = OrchestrateStore(data_dir=tmp)
            status = store.quota_status("flint", cap, period="month")
            grant = store.reserve_alias_slot("flint", cap, period="month")
        self.assertEqual(status.get("used"), cap,
                         f"the whole balance must migrate, untruncated: {status}")
        self.assertTrue(status.get("exhausted"), f"it is spent: {status}")
        self.assertFalse(grant.get("granted"), f"an exhausted cap must refuse: {grant}")


class ReleaseDecrementsAMigratedBalance(unittest.TestCase):
    """A migrated balance is ONE row carrying `n`, so a release must DECREMENT it, not delete it.

    Popping that row erased the whole carried charge: one release could wipe several bookings and hand
    back capacity that was genuinely spent.
    """

    CAP = 5

    def test_one_release_takes_exactly_one_from_a_carried_balance(self):
        from orchestrate.store import _month_key
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            live = _month_key()
            # A pre-upgrade file: 3 carried in the live bare month, no ledger rows.
            (tmp / "budget.json").write_text(json.dumps({
                "alias_requests": {}, "daily": {}, "weekly": {}, "total": 0,
                "alias_requests_month": {live: {"flint": 3}},
            }), encoding="utf-8")
            store = OrchestrateStore(data_dir=tmp)
            before = store.quota_status("flint", self.CAP, period="month")
            # A GRANT PERSISTS THE MIGRATED ROW — that is the state the release must decrement, so the
            # fixture has to pass through a write. Releasing straight after a read exercised only the
            # map path and left the whole-row delete mutation alive.
            grant = store.reserve_alias_slot("flint", self.CAP, period="month")
            after_grant = OrchestrateStore(data_dir=tmp).quota_status("flint", self.CAP, period="month")
            OrchestrateStore(data_dir=tmp).release_alias_slot("flint", self.CAP, period="month")
            after = OrchestrateStore(data_dir=tmp).quota_status("flint", self.CAP, period="month")
        self.assertEqual(before.get("used"), 3, f"the carried balance must be 3: {before}")
        self.assertTrue(grant.get("granted"), f"cap 5 with 3 carried must grant: {grant}")
        self.assertEqual(after_grant.get("used"), 4,
                         f"3 carried + 1 granted = 4: {after_grant}")
        self.assertEqual(after.get("used"), 3,
                         f"one release removes ONE booking, not the whole balance: {after}")


class ReleaseRemovesOnlyTheAddressedBooking(unittest.TestCase):
    """A release with no matching booking must fail, not consume an unrelated one."""

    CAP = 6

    def test_releasing_an_unbooked_bucket_removes_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            store = OrchestrateStore(data_dir=tmp)
            with mock.patch.object(store, "_configured_reset_day", return_value=11),                     mock.patch("orchestrate.store._utc_now", return_value=_at(2027, 1, 20, 12)):
                self.assertTrue(store.reserve_alias_slot("flint", self.CAP,
                                                         period="month").get("granted"))
            # Name a bucket that holds no booking for this alias.
            with mock.patch.object(store, "_configured_reset_day", return_value=11),                     mock.patch("orchestrate.store._utc_now", return_value=_at(2027, 1, 20, 13)):
                res = store.release_alias_slot("flint", self.CAP, month="2026-01",
                                               period="month")
            after = OrchestrateStore(data_dir=tmp)
            with mock.patch.object(after, "_configured_reset_day", return_value=11),                     mock.patch("orchestrate.store._utc_now", return_value=_at(2027, 1, 20, 14)):
                status = after.quota_status("flint", self.CAP, period="month")
        self.assertFalse(res.get("released"),
                         f"nothing matched, so nothing may be released: {res}")
        self.assertEqual(status.get("used"), 1,
                         f"the real booking must survive the failed release: {status}")


class StraddlingBookingsSplitExactly(unittest.TestCase):
    """Two bookings in ONE bucket, split by a boundary that falls between them.

    This is the case an aggregate CANNOT answer, and the fixture is built to prove it: the two grants
    share a single cycle bucket, so the map stores `count=2` with ONE `booked_at` (the later one). Opening
    the window between the two bookings must yield 1; an aggregate reports 2 because the earlier booking
    never got its own timestamp. A version of this test using two DIFFERENT buckets is vacuous — the
    aggregate can separate those by `booked_at` — so the shared bucket is the whole point.
    """

    CAP = 6

    def test_one_bucket_straddling_a_new_boundary_reports_only_the_later_booking(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            store = OrchestrateStore(data_dir=tmp)
            # Day 11 policy, both bookings inside the SAME cycle (Jan 11 - Feb 11).
            for when in (_at(2027, 1, 20, 12), _at(2027, 1, 25, 12)):
                with mock.patch.object(store, "_configured_reset_day", return_value=11),                         mock.patch("orchestrate.store._utc_now", return_value=when):
                    self.assertTrue(store.reserve_alias_slot("flint", self.CAP,
                                                             period="month").get("granted"))
            stored = json.loads((tmp / "budget.json").read_text(encoding="utf-8"))
            live_buckets = {k: v for k, v in (stored.get("alias_requests_month") or {}).items()
                            if "@" in k and (v or {}).get("flint")}
            self.assertEqual(len(live_buckets), 1,
                             f"the fixture must put BOTH bookings in one bucket: {live_buckets}")
            self.assertEqual(int(list(live_buckets.values())[0]["flint"]), 2,
                             f"and the bucket must hold 2: {live_buckets}")
            # Reset day 22: the window now opens Jan 22, so only the Jan 25 booking belongs.
            reader = OrchestrateStore(data_dir=tmp)
            with mock.patch.object(reader, "_configured_reset_day", return_value=22),                     mock.patch("orchestrate.store._utc_now", return_value=_at(2027, 1, 28, 12)):
                split = reader.quota_status("flint", self.CAP, period="month")
        self.assertEqual(split.get("used"), 1,
                         f"a Jan 22 opening keeps only the Jan 25 booking, not both: {split}")


class TheLiveSumUsesTheOldBuildsUTCKey(unittest.TestCase):
    """The authoritative monthly sum must consult HEAD's UTC bucket, not a locally-derived one.

    The previous build chose its month key from a UTC datetime; `_month_key` converts to LOCAL first.
    On a host far enough from UTC — and around a reset boundary — those name DIFFERENT months, so a
    spent balance sits in a bucket a locally-derived reader never looks at, and the allowance reopens.
    """

    CAP = 3

    def test_a_spent_UTC_bucket_is_not_missed_when_local_names_another_month(self):
        import zoneinfo
        from unittest import mock
        from orchestrate.store import _month_key, _month_key_candidates, BILLING_RESET_DAY
        # 06:00 UTC on Jan 4 is still Jan 3 in Los Angeles. With reset day 4 the UTC branch does NOT roll
        # back (day 4 is not < 4) while the local branch DOES (day 3 < 4) — different months, one instant.
        at = dt.datetime(2027, 1, 4, 6, 0, tzinfo=dt.timezone.utc)
        la = zoneinfo.ZoneInfo("America/Los_Angeles")
        local_month = _month_key(at.astimezone(la), reset_day=4)
        head_keys = [k for k in _month_key_candidates(at, reset_day=4) if "@" not in k]
        self.assertTrue(head_keys, f"the candidate list must name HEAD's key: {head_keys}")
        # Prove the fixture actually distinguishes the two, or the test cannot prove anything.
        differs = any(k != local_month for k in head_keys)
        if not differs:
            self.skipTest(f"UTC and local agree here ({local_month}); nothing to distinguish")
        spent_key = next(k for k in head_keys if k != local_month)
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            # A pre-upgrade file: spend ONLY in HEAD's UTC bucket, no cutover record.
            (tmp / "budget.json").write_text(json.dumps({
                "alias_requests": {}, "daily": {}, "weekly": {}, "total": 0,
                "alias_requests_month": {spent_key: {"flint": 3}},
            }), encoding="utf-8")
            store = OrchestrateStore(data_dir=tmp)
            with mock.patch.object(store, "_configured_reset_day", return_value=4),                     mock.patch("orchestrate.store._utc_now", return_value=at),                     mock.patch("orchestrate.store._local_tz", return_value=la):
                status = store.quota_status("flint", self.CAP, period="month")
                grant = store.reserve_alias_slot("flint", self.CAP, period="month")
        self.assertEqual(status.get("used"), 3,
                         f"HEAD's spent bucket ({spent_key}) must be found, local is {local_month}: {status}")
        self.assertTrue(status.get("exhausted"), f"the cap is spent: {status}")
        self.assertFalse(grant.get("granted"),
                         f"a spent UTC bucket must refuse a grant: {grant}")


class NonLiveWritesDoNotConsumeTheLiveAllowance(unittest.TestCase):
    """A write into an explicitly named FUTURE or PAST month must not touch the current cap.

    `_monthly_used` accepted any bare bucket without booking metadata, so a reservation booked into a
    named future month counted against the live allowance — the operator could exhaust this month by
    writing to next month.
    """

    CAP = 3

    def test_a_named_FUTURE_write_does_not_consume_the_live_cap(self):
        from orchestrate.store import _month_key
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            store = OrchestrateStore(data_dir=tmp)
            future = "2099-07"
            self.assertNotEqual(future, _month_key())
            self.assertTrue(store.reserve_alias_slot("flint", self.CAP, month=future,
                                                     period="month").get("granted"))
            live = OrchestrateStore(data_dir=tmp).quota_status("flint", self.CAP, period="month")
            grant = OrchestrateStore(data_dir=tmp).reserve_alias_slot("flint", self.CAP,
                                                                     period="month")
        self.assertEqual(live.get("used"), 0,
                         f"a future reservation must not count this month: {live}")
        self.assertTrue(grant.get("granted"),
                        f"the live cycle must still have its full cap: {grant}")

    def test_a_named_HISTORICAL_write_does_not_consume_the_live_cap(self):
        from orchestrate.store import _month_key
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            store = OrchestrateStore(data_dir=tmp)
            past = "2020-03"
            self.assertNotEqual(past, _month_key())
            self.assertTrue(store.reserve_alias_slot("flint", self.CAP, month=past,
                                                     period="month").get("granted"))
            live = OrchestrateStore(data_dir=tmp).quota_status("flint", self.CAP, period="month")
        self.assertEqual(live.get("used"), 0,
                         f"a historical reservation must not count this month: {live}")


class MirrorIsAnOutputNotAnInput(unittest.TestCase):
    """The rollback mirror must not be re-read as usage.

    `tier_requests_*` exists so an OLD build can read the file, and this build writes it. Merging it back
    on load made a PROJECTION indistinguishable from a BOOKING — a copy of one cycle's total behaved like
    independent spend, which is the root of every "projection counted as usage" defect here. Our mirror
    carries a sentinel an old build never looks up; a genuine old-build file has none and still migrates.
    """

    def test_a_marked_mirror_is_DISCARDED_on_load(self):
        """The projection is LARGER than the truth, so a MAX merge would show 5 instead of 2."""
        from orchestrate.store import _MIRROR_SENTINEL, _month_key, _WRITER_KEY, WRITER_BUILD
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            live = _month_key()
            (tmp / "budget.json").write_text(json.dumps({
                "alias_requests": {}, "daily": {}, "weekly": {}, "total": 0,
                "alias_requests_month": {live: {"flint": 2}},
                # Our own projection: deliberately LARGER, so an equal-value fixture could not hide a
                # reintroduced MAX merge.
                "tier_requests_month": {live: {"flint": 5, _MIRROR_SENTINEL: 1}},
                _WRITER_KEY: WRITER_BUILD,
            }), encoding="utf-8")
            store = OrchestrateStore(data_dir=tmp)
            used = store.quota_status("flint", 9, period="month")["used"]
        self.assertEqual(used, 2,
                         f"the mirror must not raise the real count: {used} != 2")

    def test_a_marked_mirror_from_ANOTHER_build_fails_closed(self):
        """A marked mirror with no writer identity was written by a build we cannot reconcile."""
        from orchestrate.store import _MIRROR_SENTINEL, _month_key, BudgetRollbackConflict
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            live = _month_key()
            (tmp / "budget.json").write_text(json.dumps({
                "alias_requests": {}, "daily": {}, "weekly": {}, "total": 0,
                "alias_requests_month": {live: {"flint": 2}},
                "tier_requests_month": {live: {"flint": 2, _MIRROR_SENTINEL: 1}},
                # no writer_build: a foreign build wrote this
            }), encoding="utf-8")
            with self.assertRaises(BudgetRollbackConflict) as ctx:
                OrchestrateStore(data_dir=tmp).quota_status("flint", 5, period="month")
        self.assertIn("different build", str(ctx.exception))

    def test_an_UNMARKED_old_build_file_still_migrates(self):
        """The complement: a genuine downgrade-written file must still be imported."""
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            from orchestrate.store import _month_key
            live = _month_key()
            (tmp / "budget.json").write_text(json.dumps({
                "alias_requests": {}, "daily": {}, "weekly": {}, "total": 0,
                "alias_requests_month": {},
                "tier_requests_month": {live: {"flint": 2}},   # NO sentinel: an old build wrote this
            }), encoding="utf-8")
            store = OrchestrateStore(data_dir=tmp)
            used = store.quota_status("flint", 5, period="month")["used"]
        self.assertEqual(used, 2, f"an old build's own record must migrate: {used}")


class DailyLegacyBalanceIsCarried(unittest.TestCase):
    """A partial UTC-key balance must survive the day cutover.

    Admission counted it (local 1 + UTC 2 of a cap 3), but only `_own + 1` was written and then the UTC
    key was retired — two spent slots vanished and a reload admitted another grant.
    """

    def test_local_plus_legacy_is_carried_not_dropped(self):
        import zoneinfo
        from orchestrate.store import _day_key, _utc_now
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            local = _day_key()
            # A UTC-day key that differs from the local one.
            other = (_utc_now().strftime("%Y-%m-%d"))
            if other == local:
                self.skipTest("local and UTC dates coincide on this host/instant")
            (tmp / "budget.json").write_text(json.dumps({
                "alias_requests": {}, "daily": {}, "weekly": {}, "total": 0,
                "alias_requests_day": {local: {"flint": 1}, other: {"flint": 2}},
            }), encoding="utf-8")
            store = OrchestrateStore(data_dir=tmp)
            res = store.reserve_alias_slot("flint", 3, period="day")
            after = OrchestrateStore(data_dir=tmp).quota_status("flint", 3, period="day")
        self.assertEqual(int(res.get("used")), 3, f"1 + 2 + this grant = a full cap: {res}")
        self.assertEqual(after.get("used"), 3,
                         f"after a reload the carried spend must still count: {after}")
        self.assertTrue(after.get("exhausted"), f"the cap is spent: {after}")


class QualifiedKeyIsALiveWindow(unittest.TestCase):
    """The key a monthly reserve RETURNS must read back as live.

    It is `2026-12@2026-12-04`. Two defects hid behind that spelling: `_is_daily_key` split it into four
    dash-separated pieces and classified it as a DAILY bucket, so the reader looked in the day map and
    reported 0; and the liveness comparison matched whole keys, so a bare live month and its qualified
    form disagreed. One allowance must not have two numbers.
    """

    CAP = 10

    def test_the_returned_qualified_key_reads_the_same_usage_as_implicit(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            store = OrchestrateStore(data_dir=tmp)
            grant = store.reserve_alias_slot("flint", self.CAP, period="month")
            self.assertTrue(grant.get("granted"), grant)
            key = grant["bucket"]
            self.assertIn("@", key, f"a monthly write must be cycle-qualified: {key}")
            implicit = store.quota_status("flint", self.CAP, period="month")
            explicit = store.quota_status("flint", self.CAP, month=key, period="month")
            usage = store.alias_usage({"flint": "month"}, month=key)
            totals = store.alias_window_totals({"flint": self.CAP}, {"flint": "month"}, bucket=key)
        self.assertEqual(explicit.get("used"), implicit.get("used"),
                         f"one allowance, one number: implicit={implicit.get('used')} "
                         f"explicit={explicit.get('used')}")
        self.assertEqual(int(usage.get("flint", 0)), 1,
                         f"alias_usage must read the qualified live key: {usage}")
        self.assertEqual(int(totals["flint"]["used"]), 1,
                         f"the shared reader must agree: {totals}")
        self.assertGreater(float(totals["flint"]["window_start"]), 1e9,
                           f"the window must not fall back to epoch zero: {totals}")


class RollbackSeesEveryLiveBooking(unittest.TestCase):
    """A downgrade must inherit the TOTAL, not one bucket's slice.

    A Jan 5 grant under day 4 and a Jan 6 grant under day 11 are BOTH live before Jan 11. Publishing the
    second bucket's own count (1) under the bare key HEAD reads made a downgrade see half the usage and
    re-grant a slot this build had already spent.
    """

    CAP = 4

    def _reserve(self, store, when, reset_day):
        with mock.patch.object(store, "_configured_reset_day", return_value=reset_day),              mock.patch("orchestrate.store._utc_now", return_value=when):
            return store.reserve_alias_slot("flint", self.CAP, period="month")

    def test_the_bare_key_holds_the_aggregate_not_one_bucket(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            first = OrchestrateStore(data_dir=tmp)
            self.assertTrue(self._reserve(first, _at(2027, 1, 5, 12), 4).get("granted"))
            second = OrchestrateStore(data_dir=tmp)
            self.assertTrue(self._reserve(second, _at(2027, 1, 6, 12), 11).get("granted"))
            # PINNED READ. Both bookings are in the FUTURE relative to the wall clock this suite runs
            # at, and a booking after the window closes is not live spend — so an unpinned read here
            # asserted the opposite of the rule. Read at a moment inside both bookings' shared window.
            reader = OrchestrateStore(data_dir=tmp)
            with mock.patch.object(reader, "_configured_reset_day", return_value=11),                     mock.patch("orchestrate.store._utc_now", return_value=_at(2027, 1, 10, 12)):
                live = reader.quota_status("flint", self.CAP, period="month")
            stored = json.loads((tmp / "budget.json").read_text(encoding="utf-8"))
            bare = {k: v for k, v in (stored.get("alias_requests_month") or {}).items()
                    if "@" not in k and "flint" in (v or {})}
        self.assertEqual(live.get("used"), 2,
                         f"two live bookings must read as 2: {live}")
        self.assertTrue(bare, f"a bare rollback key must exist: {stored.get('alias_requests_month')}")
        for key, bucket in bare.items():
            self.assertGreaterEqual(int(bucket.get("flint", 0)), 2,
                                    f"the bare key {key!r} must carry the AGGREGATE (2), not one "
                                    f"bucket's slice: {bucket}")


class CarriedChargeIsNotRePersisted(unittest.TestCase):
    """A grant must record ONE booking, not the carried aggregate.

    The day-4 charge is still in scope when the day-11 bucket takes its first grant. Writing the
    AGGREGATE into that bucket stored two for one booking, and the next sum counted three for two.
    """

    CAP = 6

    def _reserve(self, store, when, reset_day):
        with mock.patch.object(store, "_configured_reset_day", return_value=reset_day),              mock.patch("orchestrate.store._utc_now", return_value=when):
            return store.reserve_alias_slot("flint", self.CAP, period="month")

    def _status(self, store, when, reset_day):
        with mock.patch.object(store, "_configured_reset_day", return_value=reset_day),              mock.patch("orchestrate.store._utc_now", return_value=when):
            return store.quota_status("flint", self.CAP, period="month")

    def test_each_grant_adds_exactly_one_while_the_old_charge_is_carried(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            first = OrchestrateStore(data_dir=tmp)
            self.assertTrue(self._reserve(first, _at(2027, 1, 5, 12), 4).get("granted"))
            # Day-11 grant at Jan 6: the day-4 charge is STILL live, so the aggregate is 2 and this
            # bucket's own count is 0. Persisting the aggregate would store 2 here.
            second = OrchestrateStore(data_dir=tmp)
            self.assertTrue(self._reserve(second, _at(2027, 1, 6, 12), 11).get("granted"))
            after_two = self._status(OrchestrateStore(data_dir=tmp), _at(2027, 1, 6, 12), 11)
            # A third grant under day 11 must read 3, not 4.
            third = OrchestrateStore(data_dir=tmp)
            self.assertTrue(self._reserve(third, _at(2027, 1, 6, 13), 11).get("granted"))
            after_three = self._status(OrchestrateStore(data_dir=tmp), _at(2027, 1, 6, 13), 11)
        self.assertEqual(after_two.get("used"), 2,
                         f"two grants must read as two, not as the carried aggregate: {after_two}")
        self.assertEqual(after_three.get("used"), 3,
                         f"three grants must read as three, not four: {after_three}")


class PartialSpendsAcrossCyclesAreSummed(unittest.TestCase):
    """MAX undercounted DISTINCT grants, so admission allowed a fifth request.

    Two grants under day 4 and two under day 11 all fall inside the Jan 4 - Feb 4 window once the policy
    returns to day 4. Those are FOUR bookings; a maximum across the buckets reported two. Each booking
    must be counted once, and the rollback projections must not be counted at all.
    """

    CAP = 4

    def _reserve(self, store, when, reset_day):
        with mock.patch.object(store, "_configured_reset_day", return_value=reset_day),              mock.patch("orchestrate.store._utc_now", return_value=when):
            return store.reserve_alias_slot("flint", self.CAP, period="month")

    def _status(self, store, when, reset_day):
        with mock.patch.object(store, "_configured_reset_day", return_value=reset_day),              mock.patch("orchestrate.store._utc_now", return_value=when):
            return store.quota_status("flint", self.CAP, period="month")

    def test_two_grants_under_each_policy_are_counted_as_FOUR(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            first = OrchestrateStore(data_dir=tmp)
            self.assertTrue(self._reserve(first, _at(2027, 1, 5, 12), 4).get("granted"))
            self.assertTrue(self._reserve(first, _at(2027, 1, 5, 13), 4).get("granted"))
            second = OrchestrateStore(data_dir=tmp)
            self.assertTrue(self._reserve(second, _at(2027, 1, 12, 12), 11).get("granted"))
            self.assertTrue(self._reserve(second, _at(2027, 1, 12, 13), 11).get("granted"))
            # Back to day 4 on Jan 13: ALL FOUR grants lie inside Jan 4 - Feb 4.
            third = OrchestrateStore(data_dir=tmp)
            status = self._status(third, _at(2027, 1, 13, 12), 4)
            refused = self._reserve(third, _at(2027, 1, 13, 12), 4)
            # SAME PINNED INSTANT. Calling the shared reader outside this patch read the wall clock,
            # which is months before these bookings, so every bucket looked like a future cycle and the
            # reader agreed with admission only by accident.
            with mock.patch.object(third, "_configured_reset_day", return_value=4),                     mock.patch("orchestrate.store._utc_now", return_value=_at(2027, 1, 13, 12)):
                shared = third.alias_window_totals({"flint": self.CAP}, {"flint": "month"})
        self.assertEqual(status.get("used"), 4,
                         f"each booking must be counted once, not merged: {status}")
        self.assertTrue(status.get("exhausted"), f"the cap is spent: {status}")
        self.assertFalse(refused.get("granted"), f"a fifth request must be refused: {refused}")
        self.assertEqual(int(shared["flint"]["used"]), 4, f"the reader must agree: {shared}")


class ResetDayRoundTripKeepsTheCharge(unittest.TestCase):
    """4 -> 11 -> 4 must not erase a charge, and must not carry it forever either.

    With one number per month key, the second cycle OVERWROTE the first cycle's count and its booking
    metadata, so returning to the original policy on Jan 13 found the Jan 5 spend already destroyed and
    granted against a spent cap. Cycle-qualified keys make that impossible: two cycles sharing a month
    are different buckets.
    """

    CAP = 2

    def _reserve(self, store, when, reset_day):
        with mock.patch.object(store, "_configured_reset_day", return_value=reset_day),              mock.patch("orchestrate.store._utc_now", return_value=when):
            return store.reserve_alias_slot("flint", self.CAP, period="month")

    def _status(self, store, when, reset_day):
        with mock.patch.object(store, "_configured_reset_day", return_value=reset_day),              mock.patch("orchestrate.store._utc_now", return_value=when):
            return store.quota_status("flint", self.CAP, period="month")

    def test_the_original_charge_survives_a_4_11_4_round_trip(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            # Spend the cap under day 4 on Jan 5.
            first = OrchestrateStore(data_dir=tmp)
            self.assertTrue(self._reserve(first, _at(2027, 1, 5, 12), 4).get("granted"))
            self.assertTrue(self._reserve(first, _at(2027, 1, 5, 13), 4).get("granted"))
            # Switch to day 11 and admit on Jan 12 — a DIFFERENT cycle, so it may grant.
            second = OrchestrateStore(data_dir=tmp)
            self.assertTrue(self._reserve(second, _at(2027, 1, 12, 12), 11).get("granted"),
                            "a different cycle must not be blocked by the old one")
            # Back to day 4 on Jan 13: still inside Jan 4 - Feb 4, so the Jan 5 spend must hold.
            third = OrchestrateStore(data_dir=tmp)
            held = self._reserve(third, _at(2027, 1, 13, 12), 4)
            status = self._status(third, _at(2027, 1, 13, 12), 4)
            keys = list((json.loads((tmp / "budget.json").read_text(encoding="utf-8"))
                         .get("alias_requests_month") or {}))
        self.assertFalse(held.get("granted"),
                         f"the Jan 5 charge must survive a policy round trip: {held}")
        self.assertTrue(status.get("exhausted"), f"Status must agree: {status}")
        self.assertGreaterEqual(len(keys), 2,
                                f"the two cycles must occupy different buckets: {keys}")

    def test_the_charge_is_released_after_the_original_cycle_ends(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            first = OrchestrateStore(data_dir=tmp)
            self.assertTrue(self._reserve(first, _at(2027, 1, 5, 12), 4).get("granted"))
            self.assertTrue(self._reserve(first, _at(2027, 1, 5, 13), 4).get("granted"))
            later = self._reserve(OrchestrateStore(data_dir=tmp), _at(2027, 2, 5, 12), 4)
        self.assertTrue(later.get("granted"),
                        f"a spent previous cycle must not refuse a fresh one: {later}")


class UnreadableMarkerStillProtects(unittest.TestCase):
    """A marker we cannot date must NOT be resolved from the read clock.

    Corrupt or missing `booked_ts` + a day-11 history + a spent `2026-12` bucket: on Jan 11 under day 4,
    deriving from the clock gives `2027-01` and the December charge is invisible before the Feb 4 reset.
    We cannot prove the bucket is stale, so it must be preserved — a premature refusal is the cheap error.
    """

    def _seed(self, tmp: Path, marker: dict) -> None:
        (tmp / "budget.json").write_text(json.dumps({
            "alias_requests": {}, "daily": {}, "weekly": {}, "total": 0,
            "alias_requests_month": {"2026-12": {"flint": CAP}},
            "month_key_cutover": {"flint": marker},
        }), encoding="utf-8")

    def _check(self, when: dt.datetime, marker: dict) -> None:
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            self._seed(tmp, marker)
            store = OrchestrateStore(data_dir=tmp)
            with mock.patch.object(store, "_configured_reset_day", return_value=4),                  mock.patch("orchestrate.store._utc_now", return_value=when):
                res = store.reserve_alias_slot("flint", CAP, period="month")
                status = store.quota_status("flint", CAP, period="month")
        self.assertFalse(res.get("granted"),
                         f"an undateable marker must not reopen the cap: {res}")
        self.assertTrue(status.get("exhausted"),
                        f"Status must see the same spent balance: {status}")

    def test_an_ABSENT_timestamp_is_preserved(self):
        for when in (_at(2027, 1, 6, 12), _at(2027, 1, 11, 12)):
            self._check(when, {"reset_day": 11, "history": [11]})

    def test_a_CORRUPT_timestamp_is_preserved(self):
        for when in (_at(2027, 1, 6, 12), _at(2027, 1, 11, 12)):
            self._check(when, {"ts": "not-a-number", "booked_ts": "garbage",
                               "reset_day": 11, "history": [11]})


class HistoricalWritesAccumulate(unittest.TestCase):
    """A backdated reservation must ADD to its bucket, not replace what is already recorded.

    Staleness is a property of the LIVE window. Applying it to an explicitly named historical month set
    that bucket's total back to 1, silently losing every earlier entry.
    """

    def test_an_explicit_historical_reservation_increments(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            (tmp / "budget.json").write_text(json.dumps({
                "alias_requests": {}, "daily": {}, "weekly": {}, "total": 0,
                "alias_requests_month": {"2026-09": {"flint": 5}},
                # TRACKED with a booking that a rollover has left behind — the only shape for which
                # staleness applies at all. An untracked bucket is never stale.
                "month_key_cutover": {"flint": {
                    "ts": _at(2026, 9, 5).timestamp(),
                    "booked_ts": _at(2026, 9, 5).timestamp(),
                    "booked_keys": {"2026-09": {"booked_at": _at(2026, 9, 5).timestamp(),
                                                "cycle_start": _at(2026, 8, 4).timestamp()}},
                    "reset_day": 4, "history": [4]}},
            }), encoding="utf-8")
            store = OrchestrateStore(data_dir=tmp)
            with mock.patch.object(store, "_configured_reset_day", return_value=4),                  mock.patch("orchestrate.store._utc_now",
                            return_value=_at(2026, 12, 20, 12)):
                res = store.reserve_alias_slot("flint", 100, month="2026-09", period="month")
            stored = (json.loads((tmp / "budget.json").read_text(encoding="utf-8"))
                      .get("alias_requests_month") or {}).get("2026-09") or {}
            # ALL THREE READERS must return the preserved count for the same historical month.
            with mock.patch.object(store, "_configured_reset_day", return_value=4),                  mock.patch("orchestrate.store._utc_now",
                            return_value=_at(2026, 12, 20, 12)):
                via_usage = store.alias_usage({"flint": "month"}, month="2026-09")
                via_totals = store.alias_window_totals({"flint": 100}, {"flint": "month"},
                                                       bucket="2026-09")
                via_status = store.quota_status("flint", 100, month="2026-09", period="month")
        self.assertTrue(res.get("granted"), f"the historical bucket has room: {res}")
        self.assertEqual(stored.get("flint"), 6,
                         f"a backdated reservation must ADD to the recorded total, not replace it: "
                         f"{stored}")
        self.assertEqual(via_usage.get("flint"), 6,
                         f"alias_usage must read a named historical month literally: {via_usage}")
        self.assertEqual(int(via_totals["flint"]["reserved"]), 6,
                         f"alias_window_totals must agree: {via_totals}")
        self.assertEqual(via_status.get("used"), 6,
                         f"quota_status must agree: {via_status}")


if __name__ == "__main__":
    unittest.main()
