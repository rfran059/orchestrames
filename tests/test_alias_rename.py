"""The tier->alias rename must not lose live data.

These counters live in budget.json on the user's disk. Renaming the code without migrating the file
would make every existing allowance read as ZERO usage — a spent free-tier cap would look untouched
and stop holding, which is a money bug, not a cosmetic one.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

from orchestrate.store import OrchestrateStore  # noqa: E402


class AliasRenameMigrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())

    def tearDown(self) -> None:
        import shutil

        shutil.rmtree(self.tmp, ignore_errors=True)

    def _store_with(self, payload: dict) -> OrchestrateStore:
        (self.tmp / "budget.json").write_text(json.dumps(payload), encoding="utf-8")
        return OrchestrateStore(data_dir=str(self.tmp))

    def test_legacy_tier_request_counters_are_read_as_alias_counters(self) -> None:
        """A pre-rename budget.json must not report zero usage.

        This is the exact shape found on disk: `tier_requests` held per-tier lifetime counts and
        `tier_requests_month` held the current cycle. Reading only the new names would have shown
        flint at 0/1000 with the allowance actually spent.
        """
        st = self._store_with({
            "daily": {"2026-12-06": 3},
            "weekly": {"2026-W49": 10},
            "total": 14,
            "tier_requests": {"flint": 251, "beam": 44, "deep": 7},
            "tier_requests_month": {"2026-12": {"flint": 251, "beam": 44}},
        })
        counts = st.alias_request_counts()
        self.assertEqual(counts.get("flint"), 251, "legacy tier_requests was not migrated")
        self.assertEqual(counts.get("beam"), 44)
        self.assertEqual(counts.get("deep"), 7, "historical alias names must survive verbatim")

        # month_alias_usage returns {alias: count} for the selected window, not {alias: {month: n}}.
        usage = st.month_alias_usage(period="month")
        self.assertEqual(usage.get("flint"), 251)
        self.assertEqual(usage.get("beam"), 44)

    def test_migration_is_idempotent_and_the_new_key_wins(self) -> None:
        """Both spellings can coexist while a gateway restarts mid-rename. New data must not be lost."""
        st = self._store_with({
            "tier_requests": {"flint": 100},
            "alias_requests": {"flint": 251},
        })
        self.assertEqual(st.alias_request_counts().get("flint"), 251,
                         "an existing alias_requests value must win over the legacy one")

    def test_a_migrated_monthly_counter_still_refuses_a_spent_cap(self) -> None:
        """The point of migrating at all: a spent legacy allowance must still say no.

        The legacy file recorded the MONTHLY window, and `reserve_alias_slot` defaults to the
        alias's configured window (day for flint), so this asks for the month explicitly.
        """
        st = self._store_with({"tier_requests_month": {"2026-12": {"flint": 1000}}})
        result = st.reserve_alias_slot("flint", 1000, period="month")
        self.assertFalse(result["granted"], "a fully spent legacy allowance must not re-open")
        self.assertEqual(result.get("used"), 1000, "the migrated usage must be reported, not zeroed")

    def test_a_migrated_daily_counter_is_readable(self) -> None:
        """The daily window the free aliases are actually metered over must migrate too."""
        st = self._store_with({"tier_requests_day": {"2026-12-06": {"beam": 1000}}})
        self.assertEqual(
            st.month_alias_usage(period="day", month="2026-12-06").get("beam"), 1000,
            "the migrated daily bucket must be readable under the new field name",
        )

    def test_the_old_key_is_kept_as_a_rollback_mirror(self) -> None:
        """The legacy key is KEPT, but only as a derived mirror of the modern counter.

        It used to be dropped, which meant a rollback to the pre-rename build read an empty counter and
        re-granted an already-spent allowance. Keeping it as a mirror lets either build read the file.
        The important properties are that it AGREES with the modern count (never double-applied — see
        `_pick`, which merges on load) and that a reset cannot be overridden by a stale mirror value.
        """
        st = self._store_with({"tier_requests": {"flint": 5}})
        st.alias_request_counts()
        st.record_alias_dispatch("flint", 1)  # forces a write, and adds one dispatch
        on_disk = json.loads((self.tmp / "budget.json").read_text(encoding="utf-8"))
        self.assertEqual(on_disk.get("alias_requests", {}).get("flint"), 6)
        self.assertEqual(
            on_disk.get("tier_requests", {}).get("flint"), 6,
            "the rollback mirror must carry the SAME count, so an old build enforces the same cap",
        )
        # And reading it back must not double-count 6 + 6 into 12.
        self.assertEqual(st.alias_request_counts().get("flint"), 6,
                         "the mirror was applied on top of the modern count")


class LegacyLedgerRowTests(unittest.TestCase):
    """The ledger is append-only, so old rows keep the OLD field name forever.

    All 60 route events written before the rename carry `tier`. A reader that looks only for `alias`
    reports every one of them as unattributed, which surfaced as a health warning that looked like
    ledger corruption rather than a rename that had not been applied to history.
    """

    def test_route_events_using_the_old_field_are_still_attributed(self) -> None:
        import importlib.util as ilu

        repo = Path(__file__).resolve().parent.parent
        spec = ilu.spec_from_file_location("agg_legacy_rows", repo / "dashboard" / "_aggregate.py")
        mod = ilu.module_from_spec(spec)
        spec.loader.exec_module(mod)  # type: ignore[union-attr]

        self.assertEqual(mod._event_alias({"tier": "flint"}), "flint",
                         "a pre-rename ledger row must still name its alias")
        self.assertEqual(mod._event_alias({"alias": "beam"}), "beam")
        # New data wins when both are present.
        self.assertEqual(mod._event_alias({"alias": "beam", "tier": "flint"}), "beam")
        self.assertIsNone(mod._event_alias({}))

    def test_the_stalled_counter_check_does_not_fire_on_a_fresh_day(self) -> None:
        """It compared LIFETIME usage against TODAY's bucket, so it fired every new day.

        A warning that fires on a healthy counter is worse than none: it trains you to ignore the
        check that would catch a genuinely broken one. Asserted as BEHAVIOUR rather than source text:
        a source assertion passes on a stale or renamed implementation and proves nothing about what
        the check actually reports. The per-alias window logic now lives in `_health`, so exercise it.
        """
        import importlib.util as ilu

        repo = Path(__file__).resolve().parent.parent
        spec = ilu.spec_from_file_location("agg_fresh_day", repo / "dashboard" / "_aggregate.py")
        mod = ilu.module_from_spec(spec)
        spec.loader.exec_module(mod)  # type: ignore[union-attr]

        settings = {
            "aliases": [
                {"name": "flint", "billing": "request_cap", "provider": "commandcode",
                 "model": "recursive/flint-v1.1:free"},
            ],
            "free_alias_monthly_cap": {"flint": 1000},
            "free_alias_cap_period": {"flint": "day"},
        }
        # flint has LIFETIME usage but nothing today: a fresh day, not a stalled counter.
        budget = {
            "alias_requests": {"flint": 12},
            "alias_requests_day": {mod._budget_day_key(): {}},
            "alias_requests_month": {},
            "daily": {}, "weekly": {}, "total": 12,
        }
        state = {"enabled": True, "conversations": {}}
        health = mod._health(settings, budget, [], state)
        stalled = [c for c in health["checks"]
                   if "stalled" in str(c.get("name", "")).lower()
                   or "advance" in str(c.get("name", "")).lower()]
        for check in stalled:
            self.assertTrue(
                check["ok"],
                f"a fresh day with lifetime usage must not be reported as a stalled counter: "
                f"{check.get('name')} -> {check.get('detail')}",
            )


if __name__ == "__main__":
    unittest.main()
