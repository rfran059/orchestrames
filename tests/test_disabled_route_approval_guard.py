"""The approval guard must survive an operator disabling EVERY approved route.

The child's own test covers deepseek-disabled-with-sol-absent. This covers the adversarial variant
that actually matters: sol IS configured but is ALSO disabled, so the ladder still has flint/beam/
solar/qwen4 available. A disabled-everywhere approval must refuse, never quietly satisfy itself with
a route the operator explicitly excluded from approvals ("I dont want flint doing approvals ever").
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

from orchestrate.delegation import (  # noqa: E402
    APPROVAL_ALLOWED_ALIASES,
    DelegationRouteError,
    OrchestrateDelegationProvider,
)
from orchestrate.health import BasaltHealthMonitor  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_disabled_routes import (  # noqa: E402
    ALL,
    _cfg,
)


class ApprovalGuardSurvivesDisableTests(unittest.TestCase):
    def setUp(self) -> None:
        # Same construction the sibling routing tests use: a real health monitor, mocked per-call
        # below. There is no module-level `_probe_basalt_load` to patch — the probe is a method.
        self.provider = OrchestrateDelegationProvider(health=BasaltHealthMonitor())
        patcher = mock.patch.object(self.provider, "_check_load", return_value=None, create=True)
        self.addCleanup(patcher.stop)
        patcher.start()

    def test_every_approved_alias_disabled_still_refuses_and_never_uses_an_excluded_one(self):
        """deepseek AND sol both disabled, with plenty of unapproved routes left to tempt it."""
        with self.assertRaises(DelegationRouteError) as cm:
            self.provider.route_task(
                {"agent_role": "approval", "goal": "review the diff",
                 "conversation_id": "c-adv"},
                _cfg(ALL, disabled=["deepseek", "sol"]),
            )
        msg = str(cm.exception)
        # It must refuse, and it must say which routes the operator turned off.
        self.assertIn("deepseek", msg)
        self.assertIn("sol", msg)
        # The refusal must not offer an unapproved alias as the thing that will run the approval.
        for excluded in ("flint", "beam", "solar"):
            self.assertNotIn(
                f"use {excluded}", msg.lower(),
                f"{excluded} must never be offered as an approval route: {msg}",
            )

    def test_disabling_deepseek_gives_a_toggle_aware_error_not_a_sol_refusal(self):
        """Sol is allowed by POLICY but cannot be dispatched, so disabling deepseek cannot fall to it.

        This is the defect the toggle exposed: `APPROVAL_FALLBACK_ORDER` offered sol as the correction
        for a misrouted approval, and `route_task` then refused it unconditionally with "GPT 6.2 Sol
        cannot run as a delegated subagent" — an error that never mentions the switch the operator
        just flipped. One click in Config made every approval fail that way.
        """
        with self.assertRaises(DelegationRouteError) as cm:
            self.provider.route_task(
                {"agent_role": "approval", "goal": "review the diff", "conversation_id": "c-one"},
                _cfg(ALL, disabled=["deepseek"]),
            )
        msg = str(cm.exception)
        # It must explain the real cause: the operator disabled the only dispatchable approval route.
        self.assertIn("deepseek", msg, msg)
        self.assertIn("Config", msg, msg)
        # And it must not be the confusing single-shot refusal.
        self.assertNotIn("cannot run as a delegated subagent", msg, msg)
        # Nor may it quietly offer an unapproved alias as the fix.
        for excluded in ("flint", "beam", "solar", "qwen4", "swift"):
            self.assertNotIn(f"use {excluded}", msg.lower(), msg)

    def test_a_disabled_alias_is_absent_from_the_reported_route(self):
        """Whatever comes back must never BE the disabled one."""
        route = self.provider.route_task(
            {"agent_role": "scout", "goal": "map", "conversation_id": "c-abs"},
            _cfg(ALL, disabled=["flint", "solar"]),
        )
        label = str(route.get("label") or route.get("alias") or "").lower()
        self.assertNotIn("flint", label,
                         f"a disabled alias was dispatched: {route}")
        self.assertNotIn("solar", label,
                         f"a disabled alias was dispatched: {route}")


if __name__ == "__main__":
    unittest.main()
