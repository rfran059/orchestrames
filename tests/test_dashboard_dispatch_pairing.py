"""The dashboard's health check and its remedy join dispatches by EXACT ID.

The defect: `dispatch_matches_stop` (and the identical formula in `apply_remedy(
"reconcile_silent_dispatch")`) still subtracted lifetime totals — `route rows - stop rows -
acknowledged` — which the judge called phantom gaps: two populations that never shared an id, a
child still in flight counted as lost, and a stop belonging to nothing invisible.

These tests go through the REAL writer (a real `OrchestrateStore` + `OrchestrateRuntime`, read back
off disk by the dashboard's own reader) so they pin the persisted artefacts, not a fixture shaped to
agree with the theory:

  * an exact start/stop pair reads as one matched dispatch, green;
  * an overdue start with no stop is judged and counted (open_lost), with a remedy that closes it;
  * legacy rows (no ids at all) are reported as NOT JUDGED, never as a passing gate or a failure.
"""

from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
if str(PLUGIN_ROOT.parent) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT.parent))

from orchestrate.dashboard import _aggregate as agg  # noqa: E402
from orchestrate.runtime import OrchestrateRuntime  # noqa: E402
from orchestrate.store import OrchestrateStore  # noqa: E402

CHILD = "20261209_101010_pair01"

_SETTINGS = {
    "aliases": [{"name": "qwen4", "provider": "custom:basalt", "model": "qwen4-35b-a3b-4"}],
    "escalation_ladder": ["qwen4"],
}


def _iso(seconds_ago: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - seconds_ago))


class _PersistedLedger(unittest.TestCase):
    """A real store + runtime writing the plugin's ledger in a private data dir."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="orch-dash-pair-"))
        self.data = self.tmp / "plugin-data" / "orchestrate"
        self.data.mkdir(parents=True)
        self._old_home = os.environ.get("HERMES_HOME")
        self._old_data = os.environ.get("ORCHESTRATE_DATA_DIR")
        os.environ["HERMES_HOME"] = str(self.tmp)
        os.environ["ORCHESTRATE_DATA_DIR"] = str(self.data)
        self.store = OrchestrateStore(data_dir=self.data)
        self.store.set_enabled(True)
        self.runtime = OrchestrateRuntime(store=self.store, get_settings=lambda: None)

    def tearDown(self) -> None:
        for key, old in (("HERMES_HOME", self._old_home),
                         ("ORCHESTRATE_DATA_DIR", self._old_data)):
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old
        import shutil

        shutil.rmtree(self.tmp, ignore_errors=True)

    def first_turn(self, child: str = CHILD) -> None:
        self.runtime.on_pre_llm_call(
            session_id=child, parent_session_id="local-parent", is_first_turn=True,
            model="qwen4-35b-a3b-4", turn_id="t1", user_message="map files",
        )

    def stop(self, child: str = CHILD) -> None:
        self.runtime.on_subagent_stop(
            child_session_id=child, parent_session_id="local-parent", child_status="completed",
            child_role="scout", duration_ms=1234,
        )

    def check(self) -> dict:
        """The dashboard's own health row, built from the ledger it reads off disk."""
        health = agg._health(_SETTINGS, {}, agg.read_ledger(), {})
        return next(c for c in health["checks"] if c["id"] == "dispatch_matches_stop")


class ExactPairIsGreen(_PersistedLedger):
    def test_a_start_and_its_stop_is_one_matched_dispatch(self) -> None:
        self.first_turn()
        self.stop()

        check = self.check()
        self.assertTrue(check["ok"], check)
        self.assertIn("denominator: 1 dispatched child", check["detail"])
        self.assertIn("1 matched, 0 never reported back", check["detail"])

    def test_the_check_does_not_count_decisions_as_dispatch_losses(self) -> None:
        """A route row is a DECISION, written before a child exists. It is information, not a loss."""
        self.store.append_ledger("route", alias="qwen4", model="qwen4-35b-a3b-4",
                                 agent_role="scout", goal_preview="map files")
        self.store.append_ledger("route", alias="qwen4", model="qwen4-35b-a3b-4",
                                 agent_role="scout", goal_preview="map files")
        self.first_turn()
        self.stop()

        check = self.check()
        self.assertTrue(check["ok"], check)
        self.assertIn("denominator: 1 dispatched child", check["detail"])
        # TWO decisions, ONE dispatch: the unpaired decision is reported as information.
        self.assertIn("1 decision(s) with no dispatch", check["detail"])


class OverdueStartIsJudged(_PersistedLedger):
    def test_an_overdue_unmatched_start_is_reported_and_closable_by_the_remedy(self) -> None:
        self.store.append_ledger("dispatch_start", dispatch_id="old-child",
                                 ts=_iso(4 * 3600), model="qwen4-35b-a3b-4")

        check = self.check()
        self.assertFalse(check["ok"], check)
        self.assertNotIn("nothing judged", check["detail"],
                         "an overdue dispatch with an id IS judged, not skipped")
        self.assertIn("1 never reported back", check["detail"])
        self.assertEqual(check["action"]["kind"], "reconcile_silent_dispatch")
        self.assertEqual(check["action"]["payload"]["count"], 1)

        remedy = agg.apply_remedy("reconcile_silent_dispatch",
                                  {"count": check["action"]["payload"]["count"]})
        self.assertTrue(remedy.get("ok"), remedy)
        self.assertEqual(remedy["count"], 1)

        after = self.check()
        self.assertTrue(after["ok"], after)
        self.assertIn("1 acknowledged", after["detail"])

    def test_a_young_unmatched_start_is_in_flight_not_lost(self) -> None:
        self.first_turn()
        check = self.check()
        self.assertTrue(check["ok"], check)
        self.assertIn("1 still in flight", check["detail"])

    def test_an_orphan_stop_is_visible_rather_than_passing(self) -> None:
        self.stop()
        check = self.check()
        self.assertIn("stop(s) with no dispatch", check["detail"])
        self.assertIsNone(check["action"],
                          "an orphan stop is not a lost dispatch, so there is nothing to acknowledge")


class LegacyDataIsNotJudged(_PersistedLedger):
    def test_rows_without_ids_are_reported_as_not_judged(self) -> None:
        for _ in range(3):
            self.store.append_ledger("route", alias="qwen4", model="qwen4-35b-a3b-4")
        for _ in range(2):
            self.store.append_ledger("subagent_stop", status="completed")

        check = self.check()
        self.assertFalse(check["ok"], "measuring nothing must not read as passing")
        self.assertTrue(check["advisory"])
        self.assertIn("nothing judged", check["detail"])
        self.assertIn("2 stop(s) with no id", check["detail"])

    def test_the_remedy_on_legacy_data_acknowledges_nothing(self) -> None:
        self.store.append_ledger("route", alias="qwen4", model="qwen4-35b-a3b-4")
        self.store.append_ledger("subagent_stop", status="completed")
        remedy = agg.apply_remedy("reconcile_silent_dispatch")
        self.assertTrue(remedy.get("ok"), remedy)
        self.assertEqual(remedy["count"], 0,
                         "an id-less ledger has no dispatch to acknowledge")


if __name__ == "__main__":
    unittest.main()
