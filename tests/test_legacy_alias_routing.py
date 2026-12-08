"""A caller-supplied alias is canonicalised before lookup.

`canonical_alias` maps the pre-rename spellings (`qwen4x4`, `swiftx1`, `local`, `deep`) to their
current identities, and every other consumer on the routing path already applies it — the lease keys,
the disabled set, the escalation tracker. `route_task` compared the raw caller string against the
config, so a plan, ledger entry, or caller still saying `local` was refused as unknown while the
escalation tracker mapped the same name to qwen4 and declined to escalate: neither dispatched nor
retried.

Measured before the fix: `route_task({'alias': 'qwen4x4'})` raised
`DelegationRouteError: Unknown alias 'qwen4x4'` against a config that had qwen4.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

from orchestrate.delegation import DelegationRouteError, OrchestrateDelegationProvider  # noqa: E402
from orchestrate.health import BasaltHealthMonitor  # noqa: E402

QWEN4 = {"name": "qwen4", "provider": "custom:basalt", "model": "qwen4-35b-a3b-512k",
         "base_url": "http://127.0.0.1:8081/v1"}
FLINT = {"name": "flint", "provider": "commandcode", "model": "recursive/flint-v1.1:free"}
CONFIG = {"aliases": [QWEN4, FLINT]}


def _label(route) -> str:
    return str(route.get("label") or "").split("(")[0].split(":")[0].strip()


class LegacyAliasNameTests(unittest.TestCase):
    def setUp(self) -> None:
        self.provider = OrchestrateDelegationProvider(health=BasaltHealthMonitor())

    def _route(self, alias):
        return self.provider.route_task(
            {"goal": "probe", "conversation_id": "c-legacy", "alias": alias}, CONFIG
        )

    def test_pre_rename_names_are_accepted(self) -> None:
        """`qwen4x4` and `local` are both qwen4; neither may be refused as unknown."""
        for alias in ("qwen4x4", "local"):
            with self.subTest(alias=alias):
                route = self._route(alias)
                self.assertIn("model", route)

    def test_the_current_name_still_works(self) -> None:
        self.assertIn("model", self._route("qwen4"))

    def test_a_genuinely_absent_alias_is_still_refused(self) -> None:
        """Canonicalisation must not turn an unknown name into a silent default."""
        with self.assertRaises(DelegationRouteError) as ctx:
            self._route("not-an-alias-at-all")
        self.assertIn("Unknown alias", str(ctx.exception))

    def test_a_legacy_name_for_an_unconfigured_alias_reports_the_canonical_name(self) -> None:
        """`swiftx1` maps to `swift`, which this config lacks — the message must say `swift`."""
        with self.assertRaises(DelegationRouteError) as ctx:
            self._route("swiftx1")
        self.assertIn("swift", str(ctx.exception))
        self.assertNotIn("swiftx1", str(ctx.exception),
                         "the error should name the canonical alias, not the stale spelling")


if __name__ == "__main__":
    unittest.main()
