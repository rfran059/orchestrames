"""Prove the approval allowlist end to end, including the cases my earlier probe missed.

An earlier child added a routing-TABLE layer (refuse a disallowed alias before the final guard) and made
an approval role valid even with no role-map entry. Neither was tested by anyone: the child hit its
iteration cap before writing tests. This exercises the executed `route_task` path.
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

from orchestrate.delegation import DelegationRouteError, OrchestrateDelegationProvider  # noqa: E402
from orchestrate.health import BasaltHealthMonitor  # noqa: E402
from orchestrate.settings import APPROVAL_ALLOWED_ALIASES  # noqa: E402


def _cfg(aliases):
    return {"aliases": aliases}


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


def _alias_of(route):
    """The alias a route resolved to.

    A route dict does NOT carry an `alias` key: identity lives in `label` (`"deepseek:approval"`,
    possibly suffixed with tags in parens) plus provider/model. Parsing the label is how every other
    caller identifies the alias, so the test reads it the same way rather than inventing a field.
    """
    label = str(route.get("label") or "")
    return label.split("(")[0].split(":")[0].strip()


class ApprovalAllowlistTests(unittest.TestCase):
    def setUp(self) -> None:
        self.provider = OrchestrateDelegationProvider(health=BasaltHealthMonitor())

    def _route(self, task, aliases=None):
        return self.provider.route_task(
            {"goal": "review this diff", "conversation_id": "c-appr", **task},
            _cfg(aliases if aliases is not None else ALL),
        )

    def test_the_allowlist_is_what_the_user_asked_for(self) -> None:
        self.assertEqual(set(APPROVAL_ALLOWED_ALIASES), {"deepseek", "sol"})

    def test_every_approval_role_lands_only_on_an_approved_alias(self) -> None:
        for role in ("approver", "approval", "judge", "verifier"):
            with self.subTest(role=role):
                route = self._route({"agent_role": role})
                self.assertIn(_alias_of(route), APPROVAL_ALLOWED_ALIASES,
                              f"role {role} routed to {_alias_of(route)!r}")

    def test_an_explicit_flint_request_is_corrected(self) -> None:
        route = self._route({"agent_role": "approval", "alias": "flint"})
        self.assertIn(_alias_of(route), APPROVAL_ALLOWED_ALIASES)
        self.assertNotEqual(_alias_of(route), "flint")
        corrected = route.get("approval_alias_corrected") or {}
        self.assertEqual(corrected.get("from"), "flint")

    def test_a_role_map_pointing_at_a_disallowed_alias_is_refused(self) -> None:
        """The config is a value, not a guarantee — a role map must not smuggle flint in."""
        for bad in ("flint", "solar", "beam", "qwen4", "swift"):
            with self.subTest(bad=bad):
                provider = OrchestrateDelegationProvider(health=BasaltHealthMonitor())
                route = provider.route_task(
                    {"agent_role": "approval", "goal": "review", "conversation_id": "c-map"},
                    {"aliases": ALL, "role_default_aliases": {"approval": bad}},
                )
                self.assertIn(_alias_of(route), APPROVAL_ALLOWED_ALIASES,
                              f"role map entry {bad!r} survived into an approval dispatch")

    def test_non_approval_work_is_untouched(self) -> None:
        """flint is a legitimate worker alias; the guard must not hijack ordinary routing."""
        route = self._route({"agent_role": "reviewer", "alias": "beam"})
        self.assertEqual(_alias_of(route), "beam")

    def test_no_approved_alias_configured_fails_loudly(self) -> None:
        with self.assertRaises(DelegationRouteError):
            self._route({"agent_role": "approval"}, aliases=[FLINT, QWEN4, SWIFT])

    def test_an_unknown_role_still_raises(self) -> None:
        with self.assertRaises(DelegationRouteError):
            self._route({"agent_role": "not-a-role"})


class ApprovalGuardIsNonVacuous(unittest.TestCase):
    """If the guards are removed, an approval reaches flint and these fail."""

    def test_removing_both_layers_leaves_flint_reachable(self) -> None:
        from orchestrate.delegation import OrchestrateDelegationProvider as P

        provider = P(health=BasaltHealthMonitor())
        original_guard = provider._guard_approval_alias
        provider._guard_approval_alias = lambda *a, **k: None  # neuter the final choke point
        try:
            route = provider.route_task(
                {"agent_role": "approval", "alias": "flint", "goal": "review",
                 "conversation_id": "c-neutered"},
                _cfg(ALL),
            )
        finally:
            provider._guard_approval_alias = original_guard
        # The TABLE layer alone would still catch it -- which is the point of having two.
        self.assertIn(_alias_of(route), APPROVAL_ALLOWED_ALIASES,
                      "with the final guard disabled the table layer must still hold")

        # Now neuter BOTH: the disallowed alias becomes reachable, proving the tests above are real.
        provider2 = P(health=BasaltHealthMonitor())
        provider2._guard_approval_alias = lambda *a, **k: None
        from orchestrate import delegation as D

        original_roles = D.APPROVAL_ALLOWED_ALIASES
        try:
            D.APPROVAL_ALLOWED_ALIASES = frozenset({"flint", "solar", "beam", "qwen4", "swift",
                                                    "deepseek", "sol"})
            route2 = provider2.route_task(
                {"agent_role": "approval", "alias": "flint", "goal": "review",
                 "conversation_id": "c-neutered2"},
                _cfg(ALL),
            )
            self.assertEqual(_alias_of(route2), "flint",
                             "the guard cannot be neutralised, so the other tests prove nothing")
        finally:
            D.APPROVAL_ALLOWED_ALIASES = original_roles


if __name__ == "__main__":
    unittest.main()
