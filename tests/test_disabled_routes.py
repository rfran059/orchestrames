"""Per-route disable toggles at the MODEL layer.

A route listed in `delegation.backends.orchestrate.disabled_aliases` must be
treated as unavailable by `route_task`: never dispatched, never charged, and the
ladder falls through to the next eligible candidate. Empty/absent = no change.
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
    DelegationRouteError,
    LOAD_BUSY,
    LOAD_IDLE,
    LoadProbe,
    OrchestrateDelegationProvider,
)
from orchestrate.settings import load_settings  # noqa: E402


DEEPSEEK = {"name": "deepseek", "provider": "commandcode", "model": "deepseek/deepseek-v4.1-flash"}
SOL = {"name": "sol", "provider": "openai-codex", "model": "gpt-6.2-sol"}
FLINT = {"name": "flint", "provider": "commandcode", "model": "recursive/flint-v1.1:free"}
SOLAR = {"name": "solar", "provider": "nous", "model": "upstage/solar-mini-4-5:free"}
BEAM = {"name": "beam", "provider": "commandcode", "model": "reflection/beam-contributor:free"}
QWEN4 = {"name": "qwen4", "provider": "custom:basalt",
         "model": "qwen4-35b-a3b-512k", "base_url": "http://127.0.0.1:8081/v1"}
SWIFT = {"name": "swift", "provider": "custom:basalt",
         "model": "swift15-nvfp4-lamina-256k", "base_url": "http://127.0.0.1:8081/v1"}

ALL = [DEEPSEEK, SOL, FLINT, SOLAR, BEAM, QWEN4, SWIFT]


def _cfg(aliases, disabled=None, **extra):
    block = {"aliases": [dict(a) for a in aliases]}
    if disabled is not None:
        block["disabled_aliases"] = list(disabled)
    block.update(extra)
    # caps so charges are observable
    block.setdefault("free_alias_monthly_cap", {"flint": 1000, "beam": 1000, "solar": 1000})
    return {"delegation": {"backend": "orchestrate", "backends": {"orchestrate": block}}}


def _alias_of(route):
    label = str(route.get("label") or "")
    return label.split("(")[0].split(":")[0].strip()


def _online_health():
    monitor = mock.MagicMock()
    monitor.check.return_value = mock.MagicMock(online=True, status_code=200, latency_ms=1,
                                                checked_at=0.0, error="")
    return monitor


def _idle_load_probe(settings, alias_cfg=None, force=False):
    """A load probe that states the local rig idle (0/1 slots processing).

    The routing tests assert ladder behaviour, not rig occupancy: the live
    Basalt endpoint's /slots can report the single local slot as busy (another
    client holding it), and route_task's busy policy then reroutes the scout
    ladder off qwen4 (the role default) onto flint, which fails the
    assertions that hold for an empty or absent disabled list.
    """
    return LoadProbe(
        LOAD_IDLE, slots=1, busy_slots=0, loaded_model="qwen4-35b-a3b",
        source="slots", detail="0/1 slot(s) idle",
    )


class DisabledRouteSettingsTests(unittest.TestCase):
    def test_settings_attribute_and_helper(self):
        s = load_settings(_cfg(ALL, disabled=["swift", "SOLAR"]))
        self.assertEqual(s.disabled_aliases, ["swift", "SOLAR"])
        self.assertEqual(s.disabled_alias_set(), {"swift", "solar"})

    def test_absent_config_defaults_empty(self):
        s = load_settings(_cfg(ALL))
        self.assertEqual(s.disabled_aliases, [])
        self.assertEqual(s.disabled_alias_set(), set())


class DisabledRouteRoutingTests(unittest.TestCase):
    def setUp(self):
        # The assertion under test ("an empty or absent disabled list changes nothing") is about
        # the LADDER, so the rig's real state must not leak into it: the health monitor is mocked
        # (see _online_health) and the /slots load probe is stated idle (see _idle_load_probe).
        self.provider = OrchestrateDelegationProvider(health=_online_health())
        # The live rig's /slots occupancy is real state this test does not own: state it idle so
        # the routing assertions below are about the ladder, not about rig occupancy.
        self.provider._probe_load = _idle_load_probe

    def test_disabled_alias_never_returned_and_next_charged(self):
        """(a) disabled flint is skipped; the busy reroute lands on solar and charges solar once."""
        provider = OrchestrateDelegationProvider(health=_online_health())
        # force a busy rig so a text task reroutes off qwen4
        provider._probe_load = lambda settings, cfg=None, force=False: LoadProbe(
            LOAD_BUSY, slots=1, busy_slots=1, loaded_model="qwen4-35b-a3b-512k",
            source="slots", detail="1/1"
        )
        quota = mock.MagicMock()
        quota.quota_status.return_value = {"exhausted": False}
        quota.reserve_alias_slot.return_value = {"granted": True, "used": 1, "cap": 1000,
                                                "bucket": "solar", "period": "month",
                                                "resets": "x"}
        provider._quota_store = quota

        route = provider.route_task(
            {"agent_role": "coder", "goal": "fix lint", "conversation_id": "c-a"},
            _cfg(ALL, disabled=["flint"]),
        )
        self.assertEqual(_alias_of(route), "solar",
                         "disabled flint must fall through to the next candidate")
        self.assertNotEqual(_alias_of(route), "flint")
        self.assertIn("disabled_skipped", route)
        self.assertEqual(route["disabled_skipped"], ["flint"])

        reserved = [c.args[0] for c in quota.reserve_alias_slot.call_args_list]
        self.assertIn("solar", reserved, "the chosen candidate must be charged")
        self.assertNotIn("flint", reserved, "a disabled alias must never be charged")
        # charged once
        self.assertEqual(reserved.count("solar"), 1)

    def test_disabling_first_rung_satisfies_scout_via_next_rung(self):
        """(b) qwen4 disabled -> scout still runs, on flint."""
        route = self.provider.route_task(
            {"agent_role": "scout", "goal": "map files", "conversation_id": "c-b"},
            _cfg(ALL, disabled=["qwen4"]),
        )
        self.assertEqual(_alias_of(route), "flint")
        self.assertIn("disabled_skipped", route)
        self.assertEqual(route["disabled_skipped"], ["qwen4"])

    def test_disabling_every_candidate_errors_naming_them(self):
        """(c) all routes disabled -> clear error naming them, no dispatch."""
        with self.assertRaises(DelegationRouteError) as cm:
            self.provider.route_task(
                {"agent_role": "worker", "goal": "edit", "conversation_id": "c-c"},
                _cfg(ALL, disabled=[a["name"] for a in ALL]),
            )
        msg = str(cm.exception)
        for name in ("qwen4", "flint", "deepseek"):
            self.assertIn(name, msg, f"error must name disabled alias {name!r}")

    def test_approval_refuses_when_only_approved_candidate_disabled(self):
        """(d) approval must not fall back to a non-approved alias."""
        # deepseek disabled, sol not configured -> no approved alias available
        aliases = [FLINT, QWEN4, SWIFT]
        with self.assertRaises(DelegationRouteError) as cm:
            self.provider.route_task(
                {"agent_role": "approval", "goal": "review", "conversation_id": "c-d"},
                _cfg(aliases, disabled=["deepseek"]),
            )
        msg = str(cm.exception)
        self.assertIn("deepseek", msg)
        # must not have dispatched to flint
        self.assertNotIn("flint", msg.split("Configured")[0] if "Configured" in msg else msg)

    def test_empty_or_absent_config_changes_nothing(self):
        """(e) empty/absent disabled list leaves the ladder as before."""
        r1 = self.provider.route_task(
            {"agent_role": "scout", "goal": "map", "conversation_id": "c-e1"},
            _cfg(ALL, disabled=[]),
        )
        # A claim on the single local slot is deliberately STICKY, so a second back-to-back dispatch
        # is correctly queued off it. This test asks about the disabled list, not about concurrency,
        # so clear the lease and give each call the same starting state — otherwise r2 leaves for
        # flint and the assertion reads as a disabled-routes bug.
        self.provider._local_lease.clear()
        r2 = self.provider.route_task(
            {"agent_role": "scout", "goal": "map", "conversation_id": "c-e2"},
            _cfg(ALL),
        )
        self.assertEqual(_alias_of(r1), "qwen4")
        self.assertEqual(_alias_of(r2), "qwen4")
        self.assertNotIn("disabled_skipped", r1)
        self.assertNotIn("disabled_skipped", r2)


class DisabledRoutesNonVacuous(unittest.TestCase):
    """Reverting the skip must make a disabled alias reachable again (RED evidence)."""

    def test_neutering_the_skip_makes_disabled_reachable(self):
        from orchestrate import delegation as D

        # Mock health, like the other routing tests: the assertion is about the disabled
        # skip, not about the live rig being reachable.
        provider = OrchestrateDelegationProvider(health=_online_health())
        # State the live rig idle: the assertion is about the disabled skip, not rig occupancy.
        provider._probe_load = _idle_load_probe
        # neuter the up-front skip
        original = D.OrchestrateDelegationProvider.route_task

        def neutered(self, task, config):
            # call original but force disabled set empty by monkeypatching settings
            import orchestrate.settings as S
            orig = S.OrchestrateSettings.disabled_alias_set
            S.OrchestrateSettings.disabled_alias_set = lambda self: set()
            try:
                return original(self, task, config)
            finally:
                S.OrchestrateSettings.disabled_alias_set = orig

        D.OrchestrateDelegationProvider.route_task = neutered
        try:
            route = provider.route_task(
                {"agent_role": "scout", "goal": "map", "conversation_id": "c-nv"},
                _cfg(ALL, disabled=["qwen4"]),
            )
            self.assertEqual(_alias_of(route), "qwen4",
                             "with the skip removed a disabled alias became reachable")
        finally:
            D.OrchestrateDelegationProvider.route_task = original


if __name__ == "__main__":
    unittest.main()
