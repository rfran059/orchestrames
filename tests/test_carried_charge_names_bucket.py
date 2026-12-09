"""A carried charge must name the BUCKET it was booked into, not the policy that booked it.

Deriving the historical bucket key from the READ time makes the answer depend on when you ask: exhaust the
allowance on Jan 5 under reset day 11 (the charge lands in `2026-12`), switch to reset day 4, and admission
correctly refuses on Jan 6 — but on Jan 11 the day-11 policy starts naming `2027-01`, so the December charge
is no longer found and the allowance reopens while the configured Jan 4 - Feb 4 window has NOT reset. The
previous regression jumped from Jan 6 to Feb 10 and walked straight past that boundary.

`booked_keys` records each bucket that actually took a charge, with when, so no reader has to re-derive it.
These drive real grants, reload from disk, and assert the exact boundary on both sides.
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


def _at(*args) -> dt.datetime:
    return dt.datetime(*args, tzinfo=UTC)


class CarriedChargeNamesItsBucket(unittest.TestCase):
    CAP = 2

    def _reserve(self, store, when, reset_day):
        with mock.patch.object(store, "_configured_reset_day", return_value=reset_day), \
             mock.patch("orchestrate.store._utc_now", return_value=when):
            return store.reserve_alias_slot("flint", self.CAP, period="month")

    def _exhaust(self, tmp: Path) -> None:
        """Spend the whole cap under reset day 11 in UTC, ending with the charge in `2026-12`."""
        store = OrchestrateStore(data_dir=tmp)
        self.assertTrue(self._reserve(store, _at(2027, 1, 5, 12), 11).get("granted"))
        self.assertTrue(self._reserve(store, _at(2027, 1, 5, 13), 11).get("granted"))
        marker = (json.loads((tmp / "budget.json").read_text(encoding="utf-8"))
                  .get("month_key_cutover") or {}).get("flint") or {}
        self.assertIn("2026-12", marker.get("booked_keys") or {},
                      f"the bucket that took the charge must be recorded: {marker}")

    def test_refused_just_after_the_switch(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            self._exhaust(tmp)
            res = self._reserve(OrchestrateStore(data_dir=tmp), _at(2027, 1, 6, 12), 4)
        self.assertFalse(res.get("granted"), f"the carried charge must hold: {res}")

    def test_STILL_refused_after_the_recorded_policy_starts_naming_a_new_month(self):
        """The boundary the previous fix missed: Jan 11 is inside the SAME configured cycle."""
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            self._exhaust(tmp)
            res = self._reserve(OrchestrateStore(data_dir=tmp), _at(2027, 1, 11, 12), 4)
        self.assertFalse(res.get("granted"),
                         f"Jan 11 is still inside Jan 4 - Feb 4, so the charge must NOT reopen: {res}")

    def test_the_allowance_returns_after_the_CONFIGURED_rollover(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            self._exhaust(tmp)
            res = self._reserve(OrchestrateStore(data_dir=tmp), _at(2027, 2, 5, 12), 4)
        self.assertTrue(res.get("granted"),
                        f"the Jan 4 - Feb 4 window has ended, so capacity must return: {res}")


class MigratedAliasIsNotHeldByTheDefaultDayKey(unittest.TestCase):
    """The pre-upgrade default-day lookup must EXPIRE, or a migrated alias stays held forever.

    With reset day 2 the January 2 cycle has opened, but the compiled-in day-4 calculation still names
    December. Appending December unconditionally (it is only retired when there is NO recorded history)
    meant December's spent count refused January admissions until the 4th, while Status reported the new
    cycle as fresh.
    """

    def test_the_default_day_key_is_NOT_appended_once_migrated(self):
        from orchestrate.store import _month_key_candidates  # noqa: E402

        now = _at(2027, 1, 2, 12)
        keys = _month_key_candidates(
            now=now, reset_day=2, legacy_cutover=_at(2026, 12, 20).timestamp(),
            recorded_reset_days=[2], recorded_ts=_at(2026, 12, 20).timestamp(),
            recorded_keys={"2026-12": _at(2026, 12, 20).timestamp()})
        self.assertEqual([k for k in keys if k == "2026-12"], [],
                         f"a migrated alias must not still consult December: {keys}")

    def test_an_UNMIGRATED_alias_still_consults_the_default_day_key(self):
        """The complement: a genuine upgrade must keep the protection, or the cap reopens."""
        from orchestrate.store import _month_key_candidates  # noqa: E402

        now = _at(2027, 1, 2, 12)
        keys = _month_key_candidates(now=now, reset_day=2, legacy_cutover=None,
                                     recorded_reset_days=None, recorded_ts=None,
                                     recorded_keys=None)
        self.assertIn("2026-12", keys,
                      f"an unmigrated alias must still read the old key: {keys}")


class LegacyMarkerWithoutKeysStillCarries(unittest.TestCase):
    """A record written before `booked_keys` existed must still protect the migration."""

    def test_a_legacy_reset_day_only_record_is_consulted(self):
        from orchestrate.store import _month_key_candidates  # noqa: E402

        now = _at(2026, 12, 8, 12)
        keys = _month_key_candidates(
            now=now, reset_day=4, recorded_reset_days=[11],
            recorded_ts=_at(2026, 12, 8, 9).timestamp(), recorded_keys=None)
        self.assertIn("2026-11", keys,
                      f"a legacy day-11 record made in THIS cycle must still be read: {keys}")

    def test_a_legacy_record_from_an_ended_cycle_is_ignored(self):
        from orchestrate.store import _month_key_candidates  # noqa: E402

        now = _at(2027, 7, 4, 12)
        keys = _month_key_candidates(
            now=now, reset_day=4, recorded_reset_days=[11],
            recorded_ts=_at(2026, 12, 8, 9).timestamp(), recorded_keys=None)
        self.assertNotIn("2027-06", keys, f"an ended cycle must not be consulted: {keys}")


if __name__ == "__main__":
    unittest.main()
