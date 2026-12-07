"""Prove quota is reserved only for the alias that is actually dispatched.

The defect: ``route_task`` reserved quota before cooldown and the final routing
corrections, so an abandoned candidate could be charged and the dispatched alias
could run unreserved. These tests pin the corrected order.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
if str(PLUGIN_ROOT.parent) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT.parent))

from orchestrate.delegation import DelegationRouteError, OrchestrateDelegationProvider  # noqa: E402
from orchestrate.health import BasaltHealthMonitor, ProbeResult  # noqa: E402
from orchestrate.settings import load_settings  # noqa: E402


def _cfg(aliases, **extra):
    return {"delegation": {"backend": "orchestrate",
                           "backends": {"orchestrate": {"aliases": aliases, **extra}}}}


FLINT = {"name": "flint", "provider": "commandcode", "model": "recursive/flint-v1.1:free"}
SOLAR = {"name": "solar", "provider": "nous", "model": "upstage/solar-mini-4-5:free"}
BEAM = {"name": "beam", "provider": "commandcode", "model": "reflection/beam-contributor:free"}
DEEPSEEK = {"name": "deepseek", "provider": "commandcode", "model": "deepseek/deepseek-v4.1-flash"}


class _FakeStore:
    """In-memory quota store tracking who was charged."""

    def __init__(self):
        self.counts = {}
        self.status = {}

    def quota_status(self, alias, cap):
        used = self.counts.get(alias, 0)
        exhausted = bool(cap and used >= cap)
        # allow per-alias override for cooldown-style tests
        if alias in self.status:
            return dict(self.status[alias])
        return {"alias": alias, "cap": cap, "used": used, "exhausted": exhausted}

    def reserve_alias_slot(self, alias, cap, period=None, month=None):
        used = self.counts.get(alias, 0)
        granted = (not cap) or used < cap
        if granted:
            self.counts[alias] = used + 1
        return {"granted": granted, "alias": alias, "used": self.counts.get(alias, used),
                "cap": cap, "period": period or "month"}


def _offline_health():
    h = BasaltHealthMonitor()
    h.check = lambda *a, **k: ProbeResult(url="x", online=False, status_code=None,
                                          latency_ms=1, checked_at=0.0, error="off")
    return h


class TestRoutingReservation(unittest.TestCase):
    def test_abandoned_candidate_is_not_charged(self):
        # flint is cooling, so the route starts on flint but lands on solar.
        store = _FakeStore()
        provider = OrchestrateDelegationProvider(health=_offline_health(), quota=store)
        # force flint to look cooling
        provider._route_cooldown = lambda p, m: {"reason": "429"} if "flint" in m else None
        cfg = _cfg([FLINT, SOLAR, DEEPSEEK],
                   free_alias_monthly_cap={"flint": 10, "solar": 10},
                   free_alias_cap_overflow="solar")
        # make solar the cooldown alternative by ensuring _pick_cooldown_alternative works
        route = provider.route_task({"agent_role": "coder", "goal": "t", "alias": "flint"}, cfg)
        # dispatched alias must not be flint
        self.assertNotEqual(route["label"].split(":")[0], "flint")
        # flint must not have been charged
        self.assertEqual(store.counts.get("flint", 0), 0)

    def test_dispatched_alias_is_charged_exactly_once(self):
        store = _FakeStore()
        provider = OrchestrateDelegationProvider(health=_offline_health(), quota=store)
        cfg = _cfg([FLINT, SOLAR, DEEPSEEK],
                   free_alias_monthly_cap={"flint": 10},
                   free_alias_cap_overflow="solar")
        route = provider.route_task({"agent_role": "coder", "goal": "t", "alias": "flint"}, cfg)
        dispatched = route["label"].split(":")[0]
        self.assertEqual(store.counts.get(dispatched, 0), 1)
        # total charges across all aliases == 1
        self.assertEqual(sum(store.counts.values()), 1)

    def test_cooling_candidate_skipped_and_replacement_reserved(self):
        store = _FakeStore()
        provider = OrchestrateDelegationProvider(health=_offline_health(), quota=store)
        provider._route_cooldown = lambda p, m: {"reason": "429"} if "flint" in m else None
        cfg = _cfg([FLINT, SOLAR, DEEPSEEK],
                   free_alias_monthly_cap={"flint": 10, "solar": 10},
                   free_alias_cap_overflow="solar")
        route = provider.route_task({"agent_role": "coder", "goal": "t", "alias": "flint"}, cfg)
        dispatched = route["label"].split(":")[0]
        self.assertNotEqual(dispatched, "flint")
        self.assertEqual(store.counts.get(dispatched, 0), 1)
        self.assertEqual(store.counts.get("flint", 0), 0)

    def test_approval_role_not_on_non_approved_even_with_quota(self):
        # flint has quota; deepseek is uncapped. Approval must still not land on flint.
        store = _FakeStore()
        store.counts["flint"] = 0  # flint has room
        provider = OrchestrateDelegationProvider(health=_offline_health(), quota=store)
        cfg = _cfg([FLINT, DEEPSEEK],
                   free_alias_monthly_cap={"flint": 10})
        route = provider.route_task({"agent_role": "approval", "goal": "review", "alias": "flint"}, cfg)
        dispatched = route["label"].split(":")[0]
        self.assertIn(dispatched, {"deepseek", "sol"})
        self.assertEqual(store.counts.get("flint", 0), 0)

    def test_all_candidates_ineligible_returns_error(self):
        store = _FakeStore()
        # exhaust flint and solar
        store.counts["flint"] = 10
        store.counts["solar"] = 10
        provider = OrchestrateDelegationProvider(health=_offline_health(), quota=store)
        # make _next_overflow_alias see both exhausted
        provider._route_cooldown = lambda p, m: None
        cfg = _cfg([FLINT, SOLAR, DEEPSEEK],
                   free_alias_monthly_cap={"flint": 10, "solar": 10},
                   free_alias_cap_overflow="solar")
        # flint exhausted, overflow solar exhausted -> _apply_monthly_cap raises on second hop? 
        # Actually overflow solar exhausted raises. Expect error.
        with self.assertRaises(DelegationRouteError):
            provider.route_task({"agent_role": "coder", "goal": "t", "alias": "flint"}, cfg)

    def test_next_overflow_alias_empty_when_none_eligible(self):
        store = _FakeStore()
        store.status["flint"] = {"exhausted": True}
        store.status["solar"] = {"exhausted": True}
        provider = OrchestrateDelegationProvider(quota=store)
        settings = load_settings(_cfg([FLINT, SOLAR, DEEPSEEK],
                                     free_alias_monthly_cap={"flint": 1, "solar": 1}))
        aliases = settings.resolved_alias_map()
        # normalize names
        aliases = {a["name"]: a for a in settings.aliases} if False else aliases
        res = provider._next_overflow_alias(["flint", "solar"], settings, aliases=aliases)
        self.assertEqual(res, "")


if __name__ == "__main__":
    unittest.main()
