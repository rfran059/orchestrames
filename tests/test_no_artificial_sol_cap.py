"""Sol spend is USAGE-BASED: no artificial limit may be shipped as a default.

The user's requirement, verbatim: "there should be no cap on sol calls. we went over this last time.
its purely usage based no artificial limits. we have plenty of usage left this week. i care more about
quality than any other metric."

A non-zero default here is uniquely damaging because it fails SILENTLY: `_call_structured_judge` falls
back to DeepSeek when the budget is spent, so the gate keeps "working" while reviewing with a weaker
model. Nobody sees an error; the reviews just get worse. That is the opposite of what the gate is for.

This has been re-litigated more than once, so it is pinned here rather than left to documentation.
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

from orchestrate import settings as _S  # noqa: E402
from orchestrate.store import OrchestrateStore  # noqa: E402


class NoArtificialSolCapTests(unittest.TestCase):
    def test_shipped_defaults_are_uncapped(self) -> None:
        s = _S.load_settings({})
        self.assertEqual(s.sol_budget_per_day, 0,
                         "a shipped per-day cap rations quality; the provider quota is the only ceiling")
        self.assertEqual(s.sol_budget_per_week, 0,
                         "a shipped per-week cap rations quality; the provider quota is the only ceiling")

    def test_an_unconfigured_alias_block_stays_uncapped(self) -> None:
        """An alias block that omits sol_budget must not inherit a cap from anywhere."""
        s = _S.load_settings({"aliases": [{"name": "deepseek", "provider": "commandcode",
                                          "model": "deepseek/deepseek-v4.1-flash"}]})
        self.assertEqual(s.sol_budget_per_day, 0)
        self.assertEqual(s.sol_budget_per_week, 0)

    def test_zero_budget_permits_sol(self) -> None:
        """0 must mean UNLIMITED, not 'zero calls allowed'."""
        st = OrchestrateStore(data_dir=Path(tempfile.mkdtemp(prefix="solcap-")))
        b = st.budget_status(0, 0)
        self.assertTrue(b["allowed"],
                        f"0 was read as 'spend nothing': {b}. Unlimited must not be inverted.")

    def test_auto_review_is_enabled_by_default(self) -> None:
        """Reviewing at the proof checkpoint is the point; defaulting it off would restore the bug."""
        s = _S.load_settings({})
        self.assertTrue(s.auto_review_enabled)

    def test_an_explicit_brake_in_the_old_key_is_never_imposed(self) -> None:
        """`sol_budget` was REMOVED: a judge budget cap is never imposed, explicit or not."""
        import warnings

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            s = _S.load_settings({"sol_budget": {"per_day": 5, "per_week": 20}})
        self.assertEqual(s.sol_budget_per_day, 0,
                         "an explicit per-day brake must not be imposed")
        self.assertEqual(s.sol_budget_per_week, 0,
                         "an explicit per-week brake must not be imposed")
        self.assertTrue(any("sol_budget" in str(w.message) for w in caught),
                        "the ignored key must be announced, not silently dropped")
        self.assertNotIn("sol_budget", _S.normalize_legacy_keys({"sol_budget": {"per_day": 5}}),
                         "the retired key must be migrated out of the block, not carried forward")


if __name__ == "__main__":
    unittest.main()
