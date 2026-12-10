"""The dispatch/stop join: what the writers actually persist, and what the metric may claim.

Measured context (live ledger, 2026-12-09): 176 route rows, 128 stop rows, and NO row on either
side that named the other. `dispatch_matches_stop` was a subtraction of those two lifetime totals,
which reported "75 routed with no stop event" while ~113 stops could not be attributed to anything.
Neither number was a pairing; the join was impossible by construction, because a route row is
written before the child exists and therefore carries no per-dispatch id, while a stop row is keyed
by the child's own session id.

These tests pin the replacement, and they pin it at the WRITER (a real store, read back off disk),
not against a fixture shaped to agree with the theory:

  * a dispatch with no stop stays counted as unmatched — it is evidence, not a failure to hide;
  * a stop with no dispatch stays visible as orphaned / unattributed;
  * a matched pair counts ONCE, whatever order the rows arrive in and however often they repeat;
  * the metric's denominator is stated, and route rows never enter it.
"""

from __future__ import annotations

import math
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
if str(PLUGIN_ROOT.parent) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT.parent))

import importlib.util as _ilu  # noqa: E402

_INIT = PLUGIN_ROOT / "__init__.py"
if PLUGIN_ROOT.name != "orchestrate":  # pragma: no cover - clone-directory escape hatch
    _spec = _ilu.spec_from_file_location(
        "orchestrate", _INIT, submodule_search_locations=[str(PLUGIN_ROOT)]
    )
    _mod = _ilu.module_from_spec(_spec)
    sys.modules["orchestrate"] = _mod
    _spec.loader.exec_module(_mod)  # type: ignore[union-attr]

from orchestrate.runtime import OrchestrateRuntime  # noqa: E402
from orchestrate.store import OrchestrateStore  # noqa: E402
from orchestrate.telemetry.dispatch_pairing import (  # noqa: E402
    DEFAULT_GRACE_S,
    pair_dispatches,
    pair_ledger_file,
)

CHILD = "20261209_101010_abcdef"
CHILD_TWO = "20261209_111111_0fedcb"


def _iso(seconds_ago: float) -> str:
    """An ISO-8601 UTC stamp the ledger writer would produce."""
    stamp = time.gmtime(time.time() - seconds_ago)
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", stamp)


def _start(child: str, seconds_ago: float = 10.0) -> dict:
    return {"event": "dispatch_start", "ts": _iso(seconds_ago), "dispatch_id": child,
            "parent_session_id": "local-parent", "model": "qwen4-35b-a3b-512k"}


def _stop(child: str | None, seconds_ago: float = 5.0) -> dict:
    row = {"event": "subagent_stop", "ts": _iso(seconds_ago), "status": "completed"}
    if child:
        row["dispatch_id"] = child
    return row


def _route(seconds_ago: float = 20.0) -> dict:
    return {"event": "route", "ts": _iso(seconds_ago), "alias": "qwen4",
            "model": "qwen4-35b-a3b-512k", "agent_role": "scout", "goal_preview": "map files"}


class _StoreCase(unittest.TestCase):
    """A real OrchestrateStore in a private data directory — the writer, not a stand-in."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="orch-pair-"))
        self.data = self.tmp / "plugin-data" / "orchestrate"
        self.data.mkdir(parents=True)
        self._old_home = os.environ.get("HERMES_HOME")
        self._old_data = os.environ.get("ORCHESTRATE_DATA_DIR")
        os.environ["HERMES_HOME"] = str(self.tmp)
        os.environ["ORCHESTRATE_DATA_DIR"] = str(self.data)
        # Pinned to the private dir: resolve_data_dir() may fall back to the operator's real
        # ~/.hermes when the host storage module is not importable, and a test that then reads its
        # own empty tmp dir measures nothing. The fixture must own the file it asserts on.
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

    def rows(self) -> list[dict]:
        """The ledger as written, read back off disk (not from an in-memory buffer)."""
        import json

        path = self.data / "ledger.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in
                path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def first_turn(self, child: str = CHILD, **extra) -> None:
        self.runtime.on_pre_llm_call(
            session_id=child, parent_session_id="local-parent", is_first_turn=True,
            model="qwen4-35b-a3b-512k", turn_id="t1", user_message="map files", **extra,
        )

    def stop(self, child: str = CHILD, **extra) -> None:
        self.runtime.on_subagent_stop(
            child_session_id=child, parent_session_id="local-parent", child_status="completed",
            child_role="scout", duration_ms=1234, **extra,
        )


class WriterWritesOneSharedId(_StoreCase):
    """The key exists at write time, on both rows, before any reader runs."""

    def test_a_dispatch_and_its_stop_persist_the_same_id(self) -> None:
        self.first_turn()
        self.stop()

        rows = self.rows()
        starts = [r for r in rows if r["event"] == "dispatch_start"]
        stops = [r for r in rows if r["event"] == "subagent_stop"]
        self.assertEqual(len(starts), 1, rows)
        self.assertEqual(len(stops), 1, rows)
        self.assertEqual(starts[0]["dispatch_id"], CHILD)
        self.assertEqual(stops[0]["dispatch_id"], CHILD,
                         "the stop must carry the SAME id the dispatch started with")
        # The start row is evidence about the child, not about the routing decision: it must not be
        # written as a `route` row, or it would inflate the route population the page displays.
        self.assertEqual(sum(1 for r in rows if r["event"] == "route"), 0)

    def test_a_later_turn_does_not_write_a_second_start(self) -> None:
        self.first_turn()
        self.runtime.on_pre_llm_call(
            session_id=CHILD, parent_session_id="local-parent", is_first_turn=False,
            model="qwen4-35b-a3b-512k", turn_id="t2", user_message="continue",
        )
        starts = [r for r in self.rows() if r["event"] == "dispatch_start"]
        self.assertEqual(len(starts), 1, "one dispatch is one row; a later turn is not a dispatch")

    def test_repeated_hook_calls_for_one_child_still_write_one_row(self) -> None:
        # A host that omits `is_first_turn` (or a resumed child) must not turn one dispatch into
        # several: the denominator counts DISPATCHES.
        self.first_turn()
        self.first_turn()
        starts = [r for r in self.rows() if r["event"] == "dispatch_start"]
        self.assertEqual(len(starts), 1, self.rows())

    def test_nothing_is_written_while_orchestrate_is_off(self) -> None:
        self.store.set_enabled(False)
        self.first_turn()
        self.stop()
        self.assertEqual(self.rows(), [],
                         "a disabled plugin must not record dispatches it did not route")

    def test_the_written_pair_is_reported_as_one_match(self) -> None:
        self.first_turn()
        self.stop()
        result = pair_ledger_file(self.data / "ledger.jsonl")
        self.assertEqual(result["denominator_n"], 1)
        self.assertEqual(result["matched"], 1)
        self.assertEqual(result["open_lost"], 0)
        self.assertEqual(result["orphan_stops"], 0)


class UnmatchedDispatchStaysVisible(unittest.TestCase):
    """A dispatch that never reported back is COUNTED, not hidden — it is the point of the check."""

    def test_a_dispatch_past_the_grace_window_is_lost(self) -> None:
        result = pair_dispatches([_start(CHILD, seconds_ago=4 * 3600)])
        self.assertEqual(result["dispatches"], 1)
        self.assertEqual(result["matched"], 0)
        self.assertEqual(result["lost"], 1)
        self.assertEqual(result["open_lost"], 1)
        self.assertFalse(result["ok"])
        self.assertIn("never reported back", result["detail"])

    def test_a_young_dispatch_is_in_flight_not_lost(self) -> None:
        result = pair_dispatches([_start(CHILD, seconds_ago=60)])
        self.assertEqual(result["in_flight"], 1)
        self.assertEqual(result["lost"], 0)
        self.assertIn("still in flight", result["detail"])

    def test_a_legacy_count_only_ack_is_history_and_closes_nothing(self) -> None:
        """A count says HOW MANY were approved, never WHICH. It cannot retire a dispatch.

        The old code subtracted the count from the open set, so a single historical approval could
        hide a later, never-approved loss and report `open_lost` at zero while `open_lost_ids` was
        still populated — which also suppressed the remedy for the live gap.
        """
        rows = [_start(CHILD, 4 * 3600), _start(CHILD_TWO, 4 * 3600),
                {"event": "dispatch_reconciled", "silent_count": 1}]
        result = pair_dispatches(rows)
        self.assertEqual(result["lost"], 2)
        self.assertEqual(result["acked"], 0, "a count names no dispatch, so it closes none")
        self.assertEqual(result["legacy_acknowledged"], 1, "the count is still reported as history")
        self.assertEqual(result["open_lost"], 2,
                         "an old count must not be a transferable credit against a newer loss")
        self.assertEqual(result["open_lost_ids"], sorted([CHILD, CHILD_TWO]))
        self.assertEqual(result["open_lost"], len(result["open_lost_ids"]),
                         "the count and the ids must come from the same set")
        self.assertFalse(result["ok"])
        self.assertIn("historical count-only acknowledgement", result["detail"])


class AcknowledgementsAreBoundToIds(unittest.TestCase):
    """An ack closes the dispatches it NAMES, revalidated against the current pairing."""

    def test_an_id_bound_ack_closes_only_the_named_dispatch(self) -> None:
        rows = [_start(CHILD, 4 * 3600), _start(CHILD_TWO, 4 * 3600),
                {"event": "dispatch_reconciled", "dispatch_ids": [CHILD]}]
        result = pair_dispatches(rows)
        self.assertEqual(result["lost"], 2)
        self.assertEqual(result["acknowledged_ids"], [CHILD])
        self.assertEqual(result["open_lost_ids"], [CHILD_TWO],
                         "the id that was NOT named must stay open")
        self.assertEqual(result["open_lost"], 1)
        self.assertFalse(result["ok"])

    def test_an_ack_for_a_completed_dispatch_cannot_close_a_newer_loss(self) -> None:
        """The race the judge described: the named dispatch finished, a different one went overdue.

        A count-based ack would subtract one from whatever is lost at READ time, retiring the new
        loss the operator never saw. An id-bound ack that names the finished dispatch closes nothing.
        """
        rows = [
            _start(CHILD, 4 * 3600),                # the dispatch the gap was displayed for
            _start(CHILD_TWO, 4 * 3600),            # a different dispatch, also overdue
            _stop(CHILD),                            # ...the displayed one reported back
            {"event": "dispatch_reconciled", "dispatch_ids": [CHILD]},
        ]
        result = pair_dispatches(rows)
        self.assertEqual(result["lost"], 1)
        self.assertEqual(result["open_lost_ids"], [CHILD_TWO],
                         "the stale ack must not retire the newer loss")
        self.assertEqual(result["acked"], 0)
        self.assertEqual(result["open_lost"], 1)
        self.assertFalse(result["ok"])

    def test_ids_are_compared_verbatim_not_as_a_count(self) -> None:
        rows = [_start(CHILD, 4 * 3600),
                {"event": "dispatch_reconciled", "dispatch_ids": ["some-other-child"]}]
        result = pair_dispatches(rows)
        self.assertEqual(result["open_lost_ids"], [CHILD])
        self.assertEqual(result["open_lost"], 1, "an id that names nothing closes nothing")


class OrphanStopsStayVisible(unittest.TestCase):
    """A stop that belongs to nothing keeps its own bucket; it is never matched by arrival order."""

    def test_a_stop_with_no_dispatch_is_orphaned(self) -> None:
        result = pair_dispatches([_stop(CHILD)])
        self.assertEqual(result["orphan_stops"], 1)
        self.assertEqual(result["matched"], 0)
        self.assertEqual(result["stops"], 1)
        self.assertIn("stop(s) with no dispatch", result["detail"])

    def test_a_stop_without_an_id_is_unattributed_not_matched(self) -> None:
        rows = [_start(CHILD), _stop(None)]
        result = pair_dispatches(rows)
        self.assertEqual(result["unattributed_stops"], 1)
        self.assertEqual(result["matched"], 0,
                         "an id-less stop cannot be credited to a dispatch by arrival order")
        self.assertIn("unattributed", result["detail"])

    def test_a_literal_None_id_is_not_an_identity(self) -> None:
        # A broken normalizer once wrote the STRING "None" as an id, which made every id-less
        # dispatch look like the same child.
        result = pair_dispatches([_start("None"), _stop("None")])
        self.assertEqual(result["dispatches"], 0)
        self.assertEqual(result["unattributed_stops"], 1)
        self.assertEqual(result["matched"], 0)


class MatchedPairCountsOnce(unittest.TestCase):
    def test_a_duplicate_stop_cannot_consume_a_second_dispatch(self) -> None:
        result = pair_dispatches([_start(CHILD), _start(CHILD_TWO), _stop(CHILD), _stop(CHILD)])
        self.assertEqual(result["matched"], 1)
        self.assertEqual(result["orphan_stops"], 1)
        self.assertEqual(result["dispatches"], 2)

    def test_a_duplicate_start_does_not_inflate_the_denominator(self) -> None:
        result = pair_dispatches([_start(CHILD, 30), _start(CHILD, 20), _stop(CHILD)])
        self.assertEqual(result["denominator_n"], 1)
        self.assertEqual(result["matched"], 1)
        self.assertEqual(result["open_lost"], 0)

    def test_rows_may_arrive_in_any_order(self) -> None:
        forward = pair_dispatches([_start(CHILD), _stop(CHILD)])
        backward = pair_dispatches([_stop(CHILD), _start(CHILD)])
        for key in ("matched", "open_lost", "orphan_stops", "denominator_n"):
            self.assertEqual(forward[key], backward[key], key)


class DenominatorIsStated(unittest.TestCase):
    def test_the_denominator_names_the_population_it_counts(self) -> None:
        result = pair_dispatches([_start(CHILD), _stop(CHILD)])
        self.assertEqual(result["denominator_n"], 1)
        self.assertIn("dispatched child", result["denominator"])
        self.assertIn("dispatch_start.dispatch_id == subagent_stop.dispatch_id", result["basis"])
        self.assertTrue(result["detail"].startswith("denominator: "))

    def test_route_rows_never_enter_the_denominator(self) -> None:
        rows = [_route() for _ in range(5)] + [_start(CHILD), _stop(CHILD)]
        result = pair_dispatches(rows)
        self.assertEqual(result["decisions"], 5)
        self.assertEqual(result["denominator_n"], 1,
                         "a routing DECISION is not a dispatch: it is written before a child exists")
        self.assertEqual(result["decisions_without_dispatch"], 4)
        self.assertIn("decision(s) with no dispatch", result["detail"])

    def test_an_empty_ledger_is_not_judged_rather_than_green(self) -> None:
        result = pair_dispatches([])
        self.assertFalse(result["judged"])
        self.assertFalse(result["ok"], "measuring nothing must not read as passing")
        self.assertIn("nothing judged", result["detail"])

    def test_a_ledger_of_legacy_rows_is_not_judged(self) -> None:
        # What the shipped ledger looks like today: 176 decisions, 128 stops, not one shared id.
        rows = [_route() for _ in range(6)] + [_stop(None) for _ in range(3)] + [_stop(CHILD)]
        result = pair_dispatches(rows)
        self.assertEqual(result["decisions"], 6)
        self.assertEqual(result["stops"], 4)
        self.assertEqual(result["unattributed_stops"], 3)
        self.assertEqual(result["orphan_stops"], 1)
        self.assertFalse(result["judged"])
        self.assertFalse(result["ok"])

    def test_a_missing_ledger_file_reports_not_judged(self) -> None:
        result = pair_ledger_file(Path(tempfile.mkdtemp()) / "nope.jsonl")
        self.assertFalse(result["judged"])
        self.assertFalse(result["ok"])


class MalformedInputIsNotAFailure(unittest.TestCase):
    def test_a_bad_grace_falls_back_to_the_default(self) -> None:
        for bad in (-5, 0, float("nan"), float("inf"), "soon", None):
            result = pair_dispatches([_start(CHILD, seconds_ago=60)], grace_s=bad)
            self.assertEqual(result["grace_s"], DEFAULT_GRACE_S, bad)
            self.assertEqual(result["in_flight"], 1, bad)

    def test_an_undateable_start_is_lost_not_in_flight(self) -> None:
        rows = [{"event": "dispatch_start", "ts": "not-a-date", "dispatch_id": CHILD}]
        result = pair_dispatches(rows)
        self.assertEqual(result["lost"], 1,
                         "a dispatch we cannot date cannot be assumed to be running")
        self.assertFalse(result["ok"])

    def test_an_undateable_stop_still_matches_its_dispatch(self) -> None:
        rows = [_start(CHILD), {"event": "subagent_stop", "ts": None, "dispatch_id": CHILD}]
        result = pair_dispatches(rows)
        self.assertEqual(result["matched"], 1)
        self.assertEqual(result["orphan_stops"], 0)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
