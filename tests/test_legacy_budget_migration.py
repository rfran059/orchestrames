"""An unreadable legacy counter must never reopen a spent cap on upgrade.

The tier->alias rename reads old counters and folds them into new keys. Two lossy steps made a spent
allowance look fresh:

  1. the migration coerced an unreadable count (`"1000+"`, `"~1200"`) through `_as_int`, which is 0 by
     design for a bookkeeping counter, and then DROPPED the alias when no real count survived;
  2. `quota_status` read through `month_alias_usage`, which applies the same `_as_int` coercion even
     for a CAPPED alias.

Together those reported `used=0, remaining=1000, exhausted=False` for an allowance that was gone, so
the router happily spent quota it did not have. `_cap_as_int` fails closed; these tests require that
the migration PRESERVES the unreadable value and that the capped read path actually reaches it.
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

from orchestrate.store import OrchestrateStore  # noqa: E402


def _store_with(budget: dict) -> OrchestrateStore:
    tmp = Path(tempfile.mkdtemp(prefix="orch-budget-"))
    (tmp / "budget.json").write_text(json.dumps(budget), encoding="utf-8")
    return OrchestrateStore(tmp)


class LegacyBudgetMigrationTests(unittest.TestCase):
    def test_an_unreadable_count_is_preserved_not_zeroed(self) -> None:
        """Dropping it erases the reservation; keeping it lets the capped read fail closed."""
        st = _store_with({
            "tier_requests_month": {"2026-12": {"flint": "1000+"}},
            "tier_requests_day": {"2026-12-06": {"flint": 1000}},
        })
        data = st._load_budget()
        month = (data.get("alias_requests_month") or {}).get("2026-12", {})
        self.assertIn("flint", month, "the alias was dropped during migration")
        self.assertEqual(month["flint"], "1000+",
                         "the unreadable value must survive so the cap can fail closed")
        # A readable day counter migrates normally.
        day = (data.get("alias_requests_day") or {}).get("2026-12-06", {})
        self.assertEqual(day.get("flint"), 1000)

    def test_a_capped_read_fails_closed_after_migration(self) -> None:
        st = _store_with({"tier_requests_month": {"2026-12": {"flint": "1000+"}}})
        q = st.quota_status("flint", 1000, month="2026-12")
        self.assertTrue(q["capped"])
        self.assertEqual(q["remaining"], 0,
                         f"a spent cap reopened: remaining={q['remaining']} used={q['used']}")
        self.assertTrue(q["exhausted"], "an unreadable counter must read as exhausted")

    def test_a_clean_counter_still_reads_normally(self) -> None:
        st = _store_with({"alias_requests_month": {"2026-12": {"flint": 3}}})
        q = st.quota_status("flint", 1000, month="2026-12")
        self.assertEqual(q["used"], 3)
        self.assertEqual(q["remaining"], 997)
        self.assertFalse(q["exhausted"])

    def test_the_larger_real_count_wins_on_conflict(self) -> None:
        """Under-counting is what silently exceeds a provider cap."""
        st = _store_with({
            "tier_requests_month": {"2026-12": {"flint": 900}},
            "alias_requests_month": {"2026-12": {"flint": 40}},
        })
        data = st._load_budget()
        month = (data.get("alias_requests_month") or {}).get("2026-12", {})
        self.assertEqual(month.get("flint"), 900)


if __name__ == "__main__":
    unittest.main()
