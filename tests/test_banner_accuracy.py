"""Banner accuracy: the per-turn mode banner must state only things that are true.

Guards against stale hardcoded claims (1 engine slot, 1000/month, Sol as permanent judge,
vision as a headline feature, retired `tier` vocabulary).
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PKG_PARENT = str(ROOT.parent)
if PKG_PARENT not in sys.path:
    sys.path.insert(0, PKG_PARENT)

from orchestrate.rules import build_turn_context  # noqa: E402
from orchestrate.settings import OrchestrateSettings, load_settings  # noqa: E402


def _render(settings=None):
    if settings is None:
        settings = OrchestrateSettings()
    conv = {
        "lane": "standard",
        "release_verdict": None,
        "consecutive_failures": 0,
        "stop_count": 0,
    }
    budget = {"summary": "uncapped"}
    return build_turn_context(conv=conv, budget=budget, settings=settings, unlocked=False)


class BannerAccuracyTests(unittest.TestCase):
    def test_parent_tracks_multistep_delegation_in_native_tasks(self):
        text = _render()
        rule = next((line for line in text.splitlines() if line.startswith("TRACK PROGRESS:")), "")
        for phrase in ("todo_list", "before dispatch", "as results arrive", "after verifying"):
            self.assertIn(phrase, rule)
        self.assertLess(text.index(rule), text.index("DELEGATE BY DEFAULT:"))

    def test_no_hardcoded_1000_per_month_claim(self):
        text = _render()
        self.assertNotIn("1000/month", text)
        self.assertNotIn("per month", text.lower())

    def test_states_per_day_request_cap(self):
        text = _render()
        self.assertIn("per day", text.lower())

    def test_does_not_present_one_engine_slot_as_fixed(self):
        text = _render()
        self.assertNotIn("1 engine slot", text)

    def test_names_gate_by_function_not_one_model(self):
        text = _render()
        self.assertIn("judge_plan/judge_check", text)
        self.assertNotIn("Sol:", text)

    def test_free_of_retired_vocabulary(self):
        text = _render()
        self.assertNotIn("tier", text.lower())

    def test_default_settings_renders(self):
        settings = load_settings(None)
        text = _render(settings)
        self.assertIn("[orchestrate mode ON]", text)
        self.assertIn("1000 requests per day", text)


if __name__ == "__main__":
    unittest.main()