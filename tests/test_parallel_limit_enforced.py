"""R16: is the per-alias parallel ceiling ENFORCED, or only printed in a description string?

The reported defect was exactly this: "config has a 1 parallel limit on deepseek but you are able to
call 3 subagents". The number was interpolated into prose and consulted nowhere.

These drive the real admission path (`_reserve_local_slot`, which checks capacity AND claims under one
lock) rather than grepping for a constant, so a description-only implementation cannot pass. TTL is
non-zero here because a zero TTL is a documented opt-out from claim tracking, and testing the opt-out
would prove nothing about the ceiling.
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

from orchestrate.delegation import OrchestrateDelegationProvider  # noqa: E402
from orchestrate.health import BasaltHealthMonitor  # noqa: E402
from orchestrate.settings import load_settings  # noqa: E402


class ParallelLimitIsEnforced(unittest.TestCase):
    def setUp(self) -> None:
        # basalt_probe_ttl_s > 0 is what makes claims track task lifetime; 0 is an explicit opt-out.
        self.settings = load_settings({"delegation": {"backends": {"orchestrate": {
            "basalt_probe_ttl_s": 30,
        }}}})
        self.provider = OrchestrateDelegationProvider(health=BasaltHealthMonitor())

    def test_a_hard_ceiling_stops_the_extra_concurrent_task(self) -> None:
        """swift is declared 1-task-max. A second simultaneous claim must be refused."""
        first = self.provider._reserve_local_slot("swift", self.settings, 1)
        second = self.provider._reserve_local_slot("swift", self.settings, 1)
        self.assertTrue(first[0], f"the first claim on an empty ceiling must be granted: {first}")
        self.assertFalse(second[0],
                         f"a second concurrent claim over a 1-task ceiling must be refused: {second}")
        self.assertEqual(second[2], 1, "the refusal must report the occupancy it saw")

    def test_a_ceiling_of_four_admits_exactly_four(self) -> None:
        """qwen4 is declared 4-task-max."""
        granted = [self.provider._reserve_local_slot("qwen4", self.settings, 4)[0]
                   for _ in range(6)]
        self.assertEqual(granted, [True, True, True, True, False, False],
                         f"a 4-task ceiling admitted {sum(granted)} tasks: {granted}")

    def test_releasing_allows_the_next_task(self) -> None:
        ok, claim, _ = self.provider._reserve_local_slot("swift", self.settings, 1)
        self.assertTrue(ok)
        self.provider._release_local_lease("swift", claim)
        self.assertTrue(self.provider._reserve_local_slot("swift", self.settings, 1)[0],
                        "releasing a slot must let the next task in")

    def test_qwen4_and_swift_never_run_together(self) -> None:
        """One profile at a time: a swap is a 20-25s reload, so claiming both is a lie."""
        ok_q, _q, _ = self.provider._reserve_local_slot("qwen4", self.settings, 4)
        self.assertTrue(ok_q)
        ok_s, _s, _ = self.provider._reserve_local_slot("swift", self.settings, 1)
        self.assertFalse(ok_s,
                         "swift was admitted while qwen4 held the rig; they cannot run together")


if __name__ == "__main__":
    unittest.main()
