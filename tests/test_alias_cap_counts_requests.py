"""A request cap must be enforced against REQUESTS, not against dispatches.

The cap `free_alias_monthly_cap` is a provider-request allowance ("you've used all 1000 free
requests"). `reserve_alias_slot` used to compare a DISPATCH counter against it, and one delegated
child that greps, reads and retries issues a request per tool turn — so eleven dispatches can bill
~242 requests while the local guard still reads 11/1000. The guard fired about an order of magnitude
too late, which is the overrun it exists to prevent.

`store.alias_window_totals` already answered "how much have we used" as max(reservations, telemetry
requests); the cap path now asks it instead of keeping a second, wrong implementation.
"""
from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

from orchestrate.store import OrchestrateStore  # noqa: E402

MODEL = "recursive/flint-v1.1:free"


class AliasCapCountsRequestsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="capreq_"))
        self.store = OrchestrateStore(data_dir=self.dir)
        # Point the alias->model map at our model id so telemetry rows match.
        #
        # Restoring a staticmethod by plain assignment RE-BINDS it as an instance method, and the
        # poisoned class then breaks every later test that calls it ("takes 1 positional argument but
        # 2 were given") — five unrelated tests failed in the full suite while this module passed
        # alone. Staticmethods come from the class __dict__ attribute (not getattr, which returns the
        # plain function), and must be put back as a staticmethod.
        self._orig = OrchestrateStore.__dict__["_alias_model_ids"]
        OrchestrateStore._alias_model_ids = staticmethod(lambda alias: {MODEL})

    def tearDown(self) -> None:
        OrchestrateStore._alias_model_ids = staticmethod(self._orig)

    def _write_telemetry(self, n: int, *, age_seconds: float = 0.0) -> None:
        ts = time.time() - age_seconds
        path = self.dir / "telemetry.jsonl"
        with path.open("w", encoding="utf-8") as fh:
            for _ in range(n):
                fh.write(json.dumps({"type": "subagent_outcome", "ts": ts,
                                     "model": MODEL, "route_key": "flint"}) + "\n")

    def test_a_spent_request_budget_refuses_even_with_no_dispatches(self) -> None:
        """The whole defect: zero local dispatches, 1000 provider requests, must refuse."""
        self._write_telemetry(1000)
        res = self.store.reserve_alias_slot("flint", 1000, period="day")
        self.assertFalse(res["granted"],
                         f"a spent request budget must refuse: {res}")
        self.assertGreaterEqual(int(res["used"]), 1000,
                                f"used should report the request count: {res}")

    def test_a_partly_spent_budget_still_grants_and_reports_requests(self) -> None:
        self._write_telemetry(7)
        res = self.store.reserve_alias_slot("flint", 1000, period="day")
        self.assertTrue(res["granted"], f"7 of 1000 must still grant: {res}")
        self.assertGreaterEqual(int(res["used"]), 7,
                                f"used must reflect provider requests: {res}")

    def test_requests_outside_the_window_do_not_count(self) -> None:
        """A daily cap resets at local midnight; yesterday's spend must not hold today hostage."""
        self._write_telemetry(1000, age_seconds=3 * 24 * 3600)
        res = self.store.reserve_alias_slot("flint", 1000, period="day")
        self.assertTrue(res["granted"],
                        f"expired requests must not count against a fresh day: {res}")

    def test_the_dispatch_counter_is_still_a_floor(self) -> None:
        """No telemetry at all: the reservation alone must still count, as before."""
        res = self.store.reserve_alias_slot("flint", 1000, period="day")
        self.assertTrue(res["granted"], f"a fresh alias must grant: {res}")
        self.assertEqual(int(res["used"]), 1,
                         f"one dispatch should read as one used: {res}")


if __name__ == "__main__":
    unittest.main()
