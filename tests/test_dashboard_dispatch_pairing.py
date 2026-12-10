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
        # The action names the EXACT dispatch, not just how many there are.
        self.assertEqual(check["action"]["payload"]["dispatch_ids"], ["old-child"])
        self.assertEqual(check["action"]["payload"]["count"], 1)

        remedy = agg.apply_remedy("reconcile_silent_dispatch",
                                  {"dispatch_ids": check["action"]["payload"]["dispatch_ids"],
                                   "count": check["action"]["payload"]["count"]})
        self.assertTrue(remedy.get("ok"), remedy)
        self.assertEqual(remedy["count"], 1)
        self.assertEqual(remedy["dispatch_ids"], ["old-child"])

        after = self.check()
        self.assertTrue(after["ok"], after)
        self.assertIn("1 acknowledged", after["detail"])

    def test_a_count_without_ids_cannot_acknowledge_anything(self) -> None:
        """A count cannot identify WHAT was approved, so it must be refused rather than guessed."""
        self.store.append_ledger("dispatch_start", dispatch_id="old-child", ts=_iso(4 * 3600))
        remedy = agg.apply_remedy("reconcile_silent_dispatch", {"count": 1})
        self.assertFalse(remedy.get("ok"), remedy)
        self.assertIn("dispatch_ids", str(remedy.get("error")))
        self.assertEqual(remedy["open_dispatch_ids"], ["old-child"])
        self.assertFalse(self.check()["ok"], "the loss must remain open")

    def test_a_stale_ack_cannot_close_a_newer_loss(self) -> None:
        """Display a loss; that dispatch completes and a DIFFERENT one goes overdue; replay the
        stale action. It must acknowledge nothing and report exactly what changed."""
        self.store.append_ledger("dispatch_start", dispatch_id="shown-child", ts=_iso(4 * 3600))
        shown = self.check()["action"]["payload"]["dispatch_ids"]
        self.assertEqual(shown, ["shown-child"])

        # The displayed dispatch reports back...
        self.runtime.on_subagent_stop(
            child_session_id="shown-child", parent_session_id="local-parent",
            child_status="completed", child_role="scout", duration_ms=1000,
        )
        # ...and a different dispatch is now overdue.
        self.store.append_ledger("dispatch_start", dispatch_id="new-child", ts=_iso(4 * 3600))

        remedy = agg.apply_remedy("reconcile_silent_dispatch",
                                  {"dispatch_ids": shown, "count": 1})
        self.assertFalse(remedy.get("ok"), remedy)
        self.assertEqual(remedy["dispatch_ids"], [])
        self.assertEqual([r["dispatch_id"] for r in remedy["refused"]], ["shown-child"])
        self.assertIn("reported back", remedy["refused"][0]["reason"])
        self.assertEqual(remedy["still_overdue"], ["new-child"],
                         "the NEW loss must be reported as still open")

        after = self.check()
        self.assertFalse(after["ok"], after)
        self.assertEqual(after["action"]["payload"]["dispatch_ids"], ["new-child"],
                         "the acknowledgement must not have retired the new loss")

    def test_a_stale_ack_acknowledges_only_the_ids_still_overdue(self) -> None:
        """PARTIAL ACCEPTANCE: two ids displayed, one completes, the write persists ONLY the other.

        The previous version of this test submitted two ids that were both still overdue, so it
        never exercised the refusal path at all — a write that silently dropped the still-overdue
        id would have passed it.
        """
        self.store.append_ledger("dispatch_start", dispatch_id="pair-a", ts=_iso(4 * 3600))
        self.store.append_ledger("dispatch_start", dispatch_id="pair-b", ts=_iso(4 * 3600))
        shown = self.check()["action"]["payload"]
        self.assertEqual(shown["dispatch_ids"], ["pair-a", "pair-b"],
                         "the action is rendered for the two overdue dispatches")
        self.assertEqual(shown["count"], 2)

        # ONE of the two reports back after the action was rendered...
        self.runtime.on_subagent_stop(
            child_session_id="pair-a", parent_session_id="local-parent",
            child_status="completed", child_role="scout", duration_ms=1000,
        )
        # ...and an UNRELATED dispatch goes overdue. It was not in the action and must stay open.
        self.store.append_ledger("dispatch_start", dispatch_id="pair-c", ts=_iso(4 * 3600))

        remedy = agg.apply_remedy("reconcile_silent_dispatch", shown)
        self.assertTrue(remedy.get("ok"), remedy)
        self.assertEqual(remedy["dispatch_ids"], ["pair-b"],
                         "the write must persist exactly the still-overdue id")
        self.assertEqual([r["dispatch_id"] for r in remedy["refused"]], ["pair-a"])
        self.assertIn("reported back", remedy["refused"][0]["reason"])
        self.assertEqual(remedy["still_overdue"], ["pair-c"],
                         "the id that was never submitted stays open and is reported as such")
        self.assertEqual(remedy["count"], 1)

        # The PERSISTED row names only the accepted id — no count that could be replayed as credit.
        ack_rows = [r for r in agg.read_ledger() if r.get("event") == "dispatch_reconciled"]
        self.assertEqual(len(ack_rows), 1, ack_rows)
        self.assertEqual(ack_rows[0]["dispatch_ids"], ["pair-b"])
        self.assertNotIn("silent_count", ack_rows[0],
                         "the remedy must never write a count-only acknowledgement")

        after = self.check()
        self.assertFalse(after["ok"], after)
        self.assertEqual(after["action"]["payload"]["dispatch_ids"], ["pair-c"],
                         "only the never-submitted loss remains open")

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


class ACountOnlyAckIsHistory(_PersistedLedger):
    """An old `silent_count` acknowledgement must never act as a transferable credit."""

    def test_a_legacy_count_cannot_hide_a_newer_identified_loss(self) -> None:
        # The old approval, written before ids existed: it names no dispatch.
        self.store.append_ledger("dispatch_reconciled", silent_count=1,
                                 reason="reconciled before ids were recorded")
        # A LATER dispatch starts and never reports back.
        self.store.append_ledger("dispatch_start", dispatch_id="later-child", ts=_iso(4 * 3600))

        check = self.check()
        # The historical count is reported, and it retires nothing: the newer loss is still open,
        # counted, named, and therefore actionable. The old code subtracted the count from the open
        # set and reported 0 open losses while this very id was still listed.
        self.assertFalse(check["ok"], check)
        self.assertIn("1 never reported back", check["detail"])
        self.assertIn("historical count-only acknowledgement", check["detail"])
        self.assertIsNotNone(check["action"], "an unresolved loss must keep its remedy")
        self.assertEqual(check["action"]["payload"]["dispatch_ids"], ["later-child"])
        self.assertEqual(check["action"]["payload"]["count"], 1,
                         "the count offered to the operator must equal the ids offered with it")

        remedy = agg.apply_remedy("reconcile_silent_dispatch", check["action"]["payload"])
        self.assertTrue(remedy.get("ok"), remedy)
        self.assertEqual(remedy["dispatch_ids"], ["later-child"])
        after = self.check()
        self.assertTrue(after["ok"], after)
        self.assertIsNone(after["action"])


class LegacyDataIsNotJudged(_PersistedLedger):
    def test_rows_without_ids_are_reported_as_unverified(self) -> None:
        for _ in range(3):
            self.store.append_ledger("route", alias="qwen4", model="qwen4-35b-a3b-4")
        for _ in range(2):
            self.store.append_ledger("subagent_stop", status="completed")

        health = agg._health(_SETTINGS, {}, agg.read_ledger(), {})
        check = next(c for c in health["checks"] if c["id"] == "dispatch_matches_stop")
        # UNVERIFIED is a third outcome: not a pass (ok true) and not a contradiction (ok false).
        self.assertIsNone(check["ok"], "measuring nothing is neither a pass nor a failure")
        self.assertEqual(check["verdict"], "unverified")
        self.assertTrue(check["advisory"])
        self.assertIsNone(check["action"], "an unjudgeable ledger offers no remedy")
        self.assertIn("nothing judged", check["detail"])
        self.assertIn("2 stop(s) with no id", check["detail"])

        # It increments NEITHER demonstrated NOR contradicted, and does not make health fail.
        self.assertEqual(health["failed"], 0, "legacy-only data is not a contradiction")
        self.assertEqual(health["contradicted"], health["advisory_contradictions"] + health["failed"])
        self.assertGreaterEqual(health["unverified"], 1)
        self.assertTrue(health["ok"])
        demonstrated = sum(1 for c in health["checks"] if c["verdict"] == "demonstrated")
        self.assertEqual(health["passed"], demonstrated)

    def test_the_remedy_on_legacy_data_acknowledges_nothing(self) -> None:
        self.store.append_ledger("route", alias="qwen4", model="qwen4-35b-a3b-4")
        self.store.append_ledger("subagent_stop", status="completed")
        remedy = agg.apply_remedy("reconcile_silent_dispatch")
        self.assertTrue(remedy.get("ok"), remedy)
        self.assertEqual(remedy["count"], 0,
                         "an id-less ledger has no dispatch to acknowledge")


if __name__ == "__main__":
    unittest.main()
