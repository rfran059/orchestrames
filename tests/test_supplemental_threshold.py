"""The SUPPLEMENTAL failure threshold must govern a decision, end to end.

The defect: the page saved `failure_thresholds.supplemental`, but escalation jumped from the local
threshold straight to a main-rung recommendation, the deadlock threshold was local+main, and the
failed-task retries used a separate alias-name ladder. Changing ONLY the supplemental threshold
changed no decision — a control that looked live and did nothing.

Now the banner escalates in two steps: `local` is where the run leaves the local rung, `supplemental`
is where it may be recommended for `main`, and `local+main` is where the ladder is declared deadlocked.
With the shipped 2/2/2 the two lower boundaries coincide, so the shipped behaviour is unchanged;
raising ONLY `supplemental` moves the main-rung recommendation and inserts a real intermediate step.

These tests write through the REAL dashboard control, reload the file through `load_settings`, and
read the banner the runtime would hand the model.
"""

from __future__ import annotations

import copy
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

from orchestrate.dashboard import _aggregate as agg  # noqa: E402
from orchestrate.rules import build_turn_context  # noqa: E402
from orchestrate.runtime import OrchestrateRuntime  # noqa: E402
from orchestrate.settings import load_settings  # noqa: E402
from orchestrate.store import OrchestrateStore  # noqa: E402

_ALIASES = [
    {"name": "qwen4", "provider": "custom:basalt", "model": "qwen4-35b-a3b-4",
     "category": "local"},
    {"name": "flint", "provider": "commandcode", "model": "recursive/flint-v1.1:free",
     "category": "supplemental"},
    {"name": "deepseek", "provider": "commandcode", "model": "deepseek/deepseek-v4.1-flash",
     "category": "main"},
]


class _TempProfile:
    def __enter__(self) -> Path:
        self._prev_home = os.environ.get("HERMES_HOME")
        self._dir = Path(tempfile.mkdtemp(prefix="orch-supp-"))
        self.path = self._dir / "config.yaml"
        self.path.write_text(
            yaml.safe_dump({"delegation": {"backends": {"orchestrate": {
                "aliases": copy.deepcopy(_ALIASES),
            }}}}, sort_keys=False),
            encoding="utf-8",
        )
        os.environ["HERMES_HOME"] = str(self._dir)
        return self.path

    def __exit__(self, *exc: object) -> None:
        if self._prev_home is None:
            os.environ.pop("HERMES_HOME", None)
        else:
            os.environ["HERMES_HOME"] = self._prev_home
        shutil.rmtree(self._dir, ignore_errors=True)


class SupplementalThresholdGovernsEscalation(unittest.TestCase):
    def setUp(self) -> None:
        self._profile = _TempProfile()
        self.path = self._profile.__enter__()
        self.tmp = Path(tempfile.mkdtemp(prefix="orch-supp-data-"))
        self.store = OrchestrateStore(data_dir=self.tmp / "data")

    def tearDown(self) -> None:
        self._profile.__exit__(None, None, None)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _settings(self):
        return load_settings(yaml.safe_load(self.path.read_text(encoding="utf-8")))

    def _banner_after(self, failures: int, conv: str) -> str:
        runtime = OrchestrateRuntime(store=self.store, get_settings=self._settings)
        for _ in range(failures):
            runtime.on_post_tool_call(
                conversation_id=conv,
                tool_name="terminal",
                tool_args={"command": "pytest tests/"},
                result=json.dumps({"exit_code": 1, "output": "FAILED"}),
            )
        return runtime.on_pre_llm_call(
            conversation_id=conv, user_message="keep going")["context"]

    def _write(self, category: str, count: int) -> None:
        res = agg.apply_setting("category_threshold", {"category": category, "count": count})
        self.assertTrue(res.get("ok"), res)

    def test_the_shipped_defaults_still_escalate_straight_to_main(self) -> None:
        banner = self._banner_after(2, "c-default")
        self.assertIn("ESCALATION (2 consecutive", banner)
        self.assertIn("agent_role=specialist", banner)
        self.assertNotIn("SUPPLEMENTAL STEP", banner,
                         "2/2/2 must keep the shipped behaviour: no extra step")

    def test_raising_only_the_supplemental_threshold_moves_the_escalation_point(self) -> None:
        self._write("supplemental", 5)

        at_two = self._banner_after(2, "c-raised-2")
        self.assertIn("SUPPLEMENTAL STEP (2 consecutive", at_two)
        self.assertNotIn("ESCALATION (2 consecutive", at_two,
                         "the main-rung recommendation must not fire before the supplemental bound")
        self.assertIn("main rung is recommended at 5 consecutive failures", at_two)

        at_five = self._banner_after(5, "c-raised-5")
        self.assertIn("ESCALATION (5 consecutive", at_five)
        self.assertIn("agent_role=specialist", at_five)

    def test_the_local_threshold_still_governs_the_first_step(self) -> None:
        self._write("supplemental", 5)
        self._write("local", 3)

        at_two = self._banner_after(2, "c-local-2")
        self.assertNotIn("SUPPLEMENTAL STEP", at_two)
        self.assertNotIn("ESCALATION (", at_two)

        at_three = self._banner_after(3, "c-local-3")
        self.assertIn("SUPPLEMENTAL STEP (3 consecutive", at_three)

    def test_the_deadlock_point_is_still_local_plus_main(self) -> None:
        banner = self._banner_after(4, "c-deadlock")
        self.assertIn("DEADLOCK ESCALATION (4 consecutive", banner)
        self.assertIn("judge_plan(gate='deadlock')", banner)

    def test_a_raised_supplemental_bound_keeps_the_ladder_in_order(self) -> None:
        """Deadlock must not swallow the main-rung recommendation it now sits behind."""
        self._write("supplemental", 5)
        self.assertIn("ESCALATION (5 consecutive", self._banner_after(5, "c-order-5"))
        self.assertIn("DEADLOCK ESCALATION (6 consecutive", self._banner_after(6, "c-order-6"))

    def test_the_settings_reader_exposes_all_three_boundaries(self) -> None:
        settings = self._settings()
        self.assertEqual(settings.failure_threshold_for("local"), 2)
        self.assertEqual(settings.failure_threshold_for("supplemental"), 2)
        self.assertEqual(settings.main_escalation_threshold(), 2)
        self.assertEqual(settings.deadlock_fail_threshold(), 4)

        self._write("supplemental", 5)
        settings = self._settings()
        self.assertEqual(settings.main_escalation_threshold(), 5,
                         "the supplemental control must move a boundary the banner reads")
        self.assertEqual(settings.deadlock_fail_threshold(), 6,
                         "deadlock follows the recommendation it can no longer precede")


class BannerIsBuiltFromTheSameThresholds(unittest.TestCase):
    """The banner reads `settings`, so a hand-built conversation proves the branch, not the runtime."""

    def test_a_supplemental_step_replaces_the_main_escalation_between_the_two_bounds(self) -> None:
        settings = load_settings({
            "aliases": copy.deepcopy(_ALIASES),
            "failure_thresholds": {"local": 1, "supplemental": 3, "main": 2},
        })
        conv = {"lane": "standard", "consecutive_failures": 2, "stop_count": 0}
        banner = build_turn_context(conv, {}, settings, unlocked=False)
        self.assertIn("SUPPLEMENTAL STEP (2 consecutive", banner)
        self.assertIn("main rung is recommended at 3", banner)


if __name__ == "__main__":
    unittest.main()
