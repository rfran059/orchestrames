"""Two routing guarantees that were previously only preferences, not rules.

1. An APPROVAL must never land on `flint` (or any alias outside {deepseek, sol}). The user's rule:
   "I dont want flint doing approvals ever. its not smart enough and its a waste of a request. have
   approvals done by deepseek or sol." Enforced in config alone, any escalation / offline reroute /
   cap overflow / cooldown fallback could move it after the role map was read.

2. BASALT FIRST. A capped free alias is not an equal alternative to the local rig: it is the overflow
   for a local reason. The user: "use basalt unless there is some outstanding reason." The old code
   only LABELLED the spill (`_avoidable_free_spend`); it did not prevent it.

Both are proven non-vacuously: removing the guard in `delegation.py` makes these fail.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

from orchestrate.settings import (  # noqa: E402
    APPROVAL_ALLOWED_ALIASES,
    APPROVAL_FALLBACK_ORDER,
)

from tests.basalt_fixture import start_mock_basalt as _start_mock_basalt  # noqa: E402


class ApprovalGuardTests(unittest.TestCase):
    """The guard is a pure decision, so it can be tested without a dispatch."""

    def setUp(self) -> None:
        from orchestrate.delegation import OrchestrateDelegationProvider
        from orchestrate.health import BasaltHealthMonitor
        from orchestrate.settings import load_settings

        self.provider = OrchestrateDelegationProvider(health=BasaltHealthMonitor())
        self.settings = load_settings({})  # defaults: all aliases present
        self.aliases = {
            "qwen4": {"provider": "custom:basalt"},
            "swift": {"provider": "custom:basalt"},
            "flint": {"provider": "commandcode"},
            "beam": {"provider": "commandcode"},
            "deepseek": {"provider": "commandcode"},
            "sol": {"provider": "openai-codex"},
        }

    def test_constants_encode_the_users_rule(self) -> None:
        self.assertNotIn("flint", APPROVAL_ALLOWED_ALIASES)
        self.assertEqual(set(APPROVAL_FALLBACK_ORDER), set(APPROVAL_ALLOWED_ALIASES))

    def test_a_flint_approval_is_corrected(self) -> None:
        out = self.provider._guard_approval_alias(
            "flint", self.aliases, self.settings, agent_role="approver"
        )
        self.assertIsNotNone(out, "an approval on flint was allowed through")
        self.assertIn(out, APPROVAL_ALLOWED_ALIASES)
        self.assertEqual(out, "deepseek", "preference order should reach deepseek first")

    def test_every_non_approved_alias_is_corrected(self) -> None:
        for bad in ("qwen4", "swift", "flint", "beam"):
            with self.subTest(alias=bad):
                out = self.provider._guard_approval_alias(
                    bad, self.aliases, self.settings, agent_role="approver"
                )
                self.assertIn(out, APPROVAL_ALLOWED_ALIASES)

    def test_an_allowed_approval_is_left_alone(self) -> None:
        for good in ("deepseek", "sol"):
            with self.subTest(alias=good):
                self.assertIsNone(
                    self.provider._guard_approval_alias(
                        good, self.aliases, self.settings, agent_role="approver"
                    )
                )

    def test_a_non_approval_is_never_touched(self) -> None:
        """The guard must not hijack ordinary work — flint is a valid worker alias."""
        for role in ("worker", "scout", "coder", "thinker", "", None):
            with self.subTest(role=role):
                self.assertIsNone(
                    self.provider._guard_approval_alias(
                        "flint", self.aliases, self.settings, agent_role=role
                    )
                )

    def test_it_does_not_touch_the_callers_dict(self) -> None:
        before = dict(self.aliases)
        self.provider._guard_approval_alias(
            "flint", self.aliases, self.settings, agent_role="approver"
        )
        self.assertEqual(self.aliases.keys(), before.keys())


class BasaltFirstTests(unittest.TestCase):
    """A capped hosted alias must not take work the idle local rig could do."""

    def setUp(self) -> None:
        from orchestrate.delegation import OrchestrateDelegationProvider
        from orchestrate.health import BasaltHealthMonitor
        from orchestrate.settings import load_settings

        self.provider = OrchestrateDelegationProvider(health=BasaltHealthMonitor())
        self.settings = load_settings({})
        self.aliases = {
            "qwen4": {"provider": "custom:basalt", "supports_vision": True},
            "swift": {"provider": "custom:basalt", "supports_vision": True},
            "flint": {"provider": "commandcode", "supports_vision": False},
            "beam": {"provider": "commandcode", "supports_vision": False},
            "deepseek": {"provider": "commandcode", "supports_vision": True},
            "sol": {"provider": "openai-codex", "supports_vision": True},
        }

    def _prefer(self, chosen, **kw):
        base = dict(
            requested_alias="worker",
            aliases=self.aliases,
            settings=self.settings,
            basalt_offline=False,
            basalt_busy=False,
            require_vision=False,
        )
        base.update(kw)
        return self.provider._prefer_local_alias(chosen, **base)

    def test_a_hosted_alias_is_replaced_by_the_local_rig(self) -> None:
        out = self._prefer("flint")
        self.assertEqual(out, "qwen4", "work leaked to a capped alias with the rig idle")

    def test_solar_is_also_replaced(self) -> None:
        self.assertEqual(self._prefer("solar"), "qwen4")

    def test_basalt_offline_is_a_stated_reason(self) -> None:
        self.assertIsNone(self._prefer("flint", basalt_offline=True))

    def test_a_busy_slot_is_a_stated_reason_parallelism(self) -> None:
        self.assertIsNone(self._prefer("flint", basalt_busy=True))

    def test_an_escalated_task_is_a_stated_reason(self) -> None:
        """Escalation exists because the cheap route already failed; do not drag it back down."""
        self.assertIsNone(self._prefer("beam", task_escalated=True))

    def test_an_explicit_request_is_honoured(self) -> None:
        self.assertIsNone(self._prefer("flint", requested_alias="flint"))

    def test_a_paid_alias_is_never_rewritten(self) -> None:
        """This guard is about capped-FREE spill only; it must not touch deepseek/sol."""
        for paid in ("deepseek", "sol"):
            with self.subTest(alias=paid):
                self.assertIsNone(self._prefer(paid))

    def test_a_local_choice_is_untouched(self) -> None:
        self.assertIsNone(self._prefer("qwen4"))

    def test_vision_requirement_skips_a_blind_local_alias(self) -> None:
        blind = dict(self.aliases)
        blind["qwen4"] = {"provider": "custom:basalt", "supports_vision": False}
        blind["swift"] = {"provider": "custom:basalt", "supports_vision": False}
        out = self._prefer("flint", aliases=blind, require_vision=True)
        self.assertIsNone(out, "a text-only local alias was chosen for an image task")

    def test_no_local_alias_configured_leaves_the_route(self) -> None:
        only_cloud = {"flint": {"provider": "commandcode"}}
        self.assertIsNone(self._prefer("flint", aliases=only_cloud))


class GuardsAreReachedInTheRealRouteTests(unittest.TestCase):
    """End-to-end: the guards run on the FINAL alias, after every reroute."""

    def test_a_worker_task_on_a_healthy_rig_dispatches_locally(self) -> None:
        from orchestrate.delegation import OrchestrateDelegationProvider
        from orchestrate.health import BasaltHealthMonitor

        srv, _thread, basalt_url = _start_mock_basalt()
        try:
            provider = OrchestrateDelegationProvider(health=BasaltHealthMonitor())
            route = provider.route_task(
                {"agent_role": "worker", "goal": "mapped edit", "conversation_id": "c-g1"},
                {"basalt_health_url": basalt_url, "basalt_probe_timeout_s": 1.0},
            )
            self.assertTrue(
                str(route.get("provider", "")).lower().startswith("custom:basalt"),
                f"a healthy rig routed ordinary work to {route.get('alias')!r}",
            )
        finally:
            srv.shutdown()


if __name__ == "__main__":
    unittest.main()
