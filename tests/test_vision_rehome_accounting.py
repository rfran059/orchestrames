"""End to end: a vision re-home after a cap overflow must move the charge, not duplicate it.

This exercises the executed `route_task` path rather than the store API, because the defect was in the
ORDER of operations in the router: reserve, then re-home, with no release and no re-charge.

The reachable path needs a VISION-CAPABLE alias that is itself capped. An earlier probe aimed at flint
and saw no reservation at all, because flint/beam are text-only and an earlier guard re-homes them
before the cap block ever runs — so that shape cannot exhibit the bug in either version. qwen4 (capped,
vision-capable) with a text-only overflow is what actually reaches it.

Measured before the fix: reserve(qwen4), reserve(beam), then the route re-homed to deepseek with NO
release — beam billed for a request it never received, deepseek never metered.

Fixture note: the vision-capable capped alias (qwen4) is declared with an explicit
`supports_vision: True` and is NOT a Basalt alias. A Basalt alias's capability is verified against the
live endpoint, and there is no endpoint in this unit test, so the route would re-home the task away
before the cap block ever ran and no reservation would ever be taken.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

from orchestrate.delegation import OrchestrateDelegationProvider  # noqa: E402
from orchestrate.health import BasaltHealthMonitor  # noqa: E402

QWEN4 = {"name": "qwen4", "provider": "commandcode", "model": "qwen4-35b-a3b-512k",
         "supports_vision": True}
BEAM = {"name": "beam", "provider": "commandcode", "model": "reflection/beam-contributor:free"}
DEEPSEEK = {"name": "deepseek", "provider": "commandcode",
            "model": "deepseek/deepseek-v4.1-flash", "supports_vision": True}

CONFIG = {
    "aliases": [QWEN4, BEAM, DEEPSEEK],
    "free_alias_monthly_cap": {"qwen4": 100, "beam": 100},
    "free_alias_cap_period": {"qwen4": "month", "beam": "day"},
    "free_alias_cap_overflow": "beam",
}


class _RecordingQuotaStore:
    """Records reserve/release calls so the ordering is observable."""

    def __init__(self, exhausted: set[str]) -> None:
        self.calls: list[tuple[str, str]] = []
        self._used: dict[str, int] = {}
        self.exhausted = exhausted

    def reserve_alias_slot(self, alias, cap, month=None, period=None):
        self.calls.append(("reserve", alias))
        if alias in self.exhausted:
            return {"granted": False, "alias": alias, "used": cap, "cap": cap,
                    "period": period or "day", "bucket": "b", "month": "b", "capped": True,
                    "remaining": 0, "resets": "tomorrow"}
        self._used[alias] = self._used.get(alias, 0) + 1
        return {"granted": True, "alias": alias, "used": self._used[alias], "cap": cap,
                "period": period or "day", "bucket": "b", "month": "b", "capped": True,
                "remaining": max(0, cap - self._used[alias]), "resets": "tomorrow"}

    def release_alias_slot(self, alias, cap, month=None, period=None):
        self.calls.append(("release", alias))
        self._used[alias] = max(0, self._used.get(alias, 0) - 1)
        return {"released": True, "alias": alias, "period": period or "day", "bucket": "b"}

    def used(self, alias: str) -> int:
        return self._used.get(alias, 0)


class VisionRehomeAccountingTests(unittest.TestCase):
    def _route(self, exhausted: set[str], config=None):
        quota = _RecordingQuotaStore(exhausted)
        provider = OrchestrateDelegationProvider(health=BasaltHealthMonitor(), quota=quota)
        route = provider.route_task(
            {"goal": "inspect this image", "conversation_id": "c-vis", "lane": "standard",
             "vision_required": True, "alias": "qwen4"},
            config or CONFIG,
        )
        label = str(route.get("label") or "").split("(")[0].split(":")[0].strip()
        return label, route, quota

    def test_the_abandoned_overflow_alias_is_refunded(self) -> None:
        """qwen4 is exhausted, so beam is charged for the overflow — and must be given back."""
        label, _route, quota = self._route({"qwen4"})
        self.assertNotEqual(label, "beam", "a vision task must not land on a text-only alias")
        self.assertIn("beam", [a for _k, a in quota.calls],
                      f"the overflow alias was never tried: {quota.calls}")
        self.assertEqual(quota.used("beam"), 0,
                         f"beam was abandoned but stayed charged: calls={quota.calls}")
        self.assertEqual(quota.used("qwen4"), 0,
                         f"the exhausted original was charged anyway: calls={quota.calls}")

    def test_a_release_is_issued_for_the_overflow_alias(self) -> None:
        """The overflow alias (beam) is charged for the retry and then abandoned by the vision re-home,
        so the router must give that reservation back."""
        _label, _route, quota = self._route({"qwen4"})
        self.assertIn(("reserve", "qwen4"), quota.calls)
        self.assertIn(("reserve", "beam"), quota.calls,
                       f"the overflow alias was never tried: {quota.calls}")
        self.assertIn(("release", "beam"), quota.calls,
                      f"no release named the overflow alias: {quota.calls}")

    def test_the_destination_is_metered_when_it_has_a_cap(self) -> None:
        """Homed to an alias with a configured allowance, the real destination must be charged."""
        cfg = {**CONFIG,
               "free_alias_monthly_cap": {"qwen4": 100, "beam": 100, "deepseek": 100}}
        _label, _route, quota = self._route({"qwen4"}, cfg)
        self.assertIn(("release", "beam"), quota.calls,
                      f"the overflow alias reservation was not released: {quota.calls}")
        self.assertEqual(quota.used("beam"), 0,
                         f"beam was abandoned but stayed charged: calls={quota.calls}")
        self.assertEqual(quota.used("deepseek"), 1,
                         f"the alias that actually ran was never metered: calls={quota.calls}")

    def test_a_task_that_keeps_its_alias_is_charged_normally(self) -> None:
        """The negative: no overflow, no re-home, so the reservation must simply stand."""
        _label, _route, quota = self._route(set())
        self.assertEqual(quota.used("qwen4"), 1,
                         f"a normal dispatch must be metered once: calls={quota.calls}")
        self.assertNotIn(("release", "qwen4"), quota.calls,
                         f"a kept reservation must not be released: calls={quota.calls}")
        self.assertEqual(quota.calls, [("reserve", "qwen4")],
                         f"a kept dispatch must be metered exactly once with no release: calls={quota.calls}")

    def test_a_double_overflow_refuses_instead_of_dispatching_an_image_text_only(self) -> None:
        """Every vision-capable alias exhausted: REFUSE, do not settle on the text-only overflow.

        One repair is not enough — re-reserving the vision destination can overflow AGAIN onto a
        text-only alias, and dispatching that hands the child an image it never receives.
        """
        from orchestrate.delegation import DelegationRouteError

        cfg = {**CONFIG,
               "free_alias_monthly_cap": {"qwen4": 100, "beam": 100, "deepseek": 100}}
        quota = _RecordingQuotaStore({"qwen4", "deepseek"})
        provider = OrchestrateDelegationProvider(health=BasaltHealthMonitor(), quota=quota)
        with self.assertRaises(DelegationRouteError):
            provider.route_task(
                {"goal": "inspect this image", "conversation_id": "c-vis-double",
                 "lane": "standard", "vision_required": True, "alias": "qwen4"},
                cfg,
            )
        self.assertEqual(quota.used("beam"), 0,
                         f"the abandoned overflow alias stayed charged: calls={quota.calls}")
        self.assertEqual(quota.used("deepseek"), 0,
                         f"the refused destination must not stay metered: calls={quota.calls}")


if __name__ == "__main__":
    unittest.main()
