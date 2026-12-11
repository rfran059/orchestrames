"""Escalation climbs CATEGORIES, not names: the same rule for any alias an entry defines.

These pin the generic replacement for the name-keyed fallbacks (a literal `flint` branch and a
vendor-keyed sibling map) that used to sit in `TaskEscalationTracker.next_alias`. The intent they
preserved — an off-ladder failure is still retried somewhere, and two alternatives of each other
are never selected for each other — is asserted here THROUGH THE REAL PATH
(`TaskEscalationTracker.resolve_route`, and `OrchestrateDelegationProvider.route_task` for the
wiring), with invented alias names so no test can pass by recognising a vendor.

Every test is written to fail against the old behaviour: an off-ladder failing alias used to return
None unless its name was `flint`, and an on-ladder failure used to take the next LADDER entry even
when that entry was the same category's twin.
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
if str(PLUGIN_ROOT.parent) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT.parent))

from orchestrate.delegation import OrchestrateDelegationProvider  # noqa: E402
from orchestrate.settings import load_settings  # noqa: E402
from orchestrate.telemetry.config import TelemetryConfig  # noqa: E402
from orchestrate.telemetry.escalation import TaskEscalationTracker  # noqa: E402
from orchestrate.telemetry.ledger import TelemetryLedger  # noqa: E402


def _entry(name: str, category: str, **extra: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "name": name,
        "provider": "unit-hosted",
        "model": f"model-{name}",
        "category": category,
    }
    row.update(extra)
    return row


def _block(aliases: list[dict[str, Any]]) -> dict[str, Any]:
    return {"delegation": {"backend": "orchestrate", "backends": {"orchestrate": {
        "basalt_health_url": "http://127.0.0.1:1/v1/models",
        "basalt_probe_timeout_s": 0.05,
        "basalt_probe_ttl_s": 0.0,
        "basalt_load_probe": False,
        "aliases": aliases,
    }}}}


class CategoryClimbTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="esc_cat_"))

    def tearDown(self) -> None:
        import shutil

        shutil.rmtree(self.tmp, ignore_errors=True)

    def _tracker(self, aliases: list[dict[str, Any]], ladder: tuple[str, ...], name: str):
        settings = load_settings(_block(aliases))
        table = {t["name"]: t for t in aliases}
        cfg = TelemetryConfig(escalation_ladder=ladder, data_dir=self.tmp / name)
        ledger = TelemetryLedger(cfg)
        self.addCleanup(ledger.close)
        tracker = TaskEscalationTracker(cfg, ledger)
        eligible = lambda n: not OrchestrateDelegationProvider._is_single_shot_alias(  # noqa: E731
            n, table, settings
        )
        return settings, tracker, eligible

    def _resolve(self, tracker, settings, eligible, failed: str, requested: str):
        return tracker.resolve_route(
            session_id="sess",
            conversation_id="conv",
            task={"goal": "g", "escalate_from": failed},
            requested_alias=requested,
            eligible=eligible,
            category_of=settings.category_of,
        )

    # 1 -----------------------------------------------------------------------------------------
    def test_an_off_ladder_local_failure_climbs_to_the_next_category(self) -> None:
        """An alias off the ladder is still retried — in a LATER category, never a local peer.

        Old behaviour: `edge` was not on the ladder and not named `flint`, so next_alias returned
        None and the failed task was never retried anywhere.
        """
        aliases = [
            _entry("edge", "local"),
            _entry("peer", "local"),
            _entry("mid", "supplemental"),
            _entry("top", "main"),
        ]
        settings, tracker, eligible = self._tracker(aliases, ("peer", "mid", "top"), "t1")

        chosen, escalated = self._resolve(tracker, settings, eligible, "edge", "edge")
        self.assertTrue(escalated, "a failed off-ladder alias must still be retried")
        self.assertEqual(chosen, "mid")
        self.assertNotEqual(chosen, "peer", "a local failure must never retry on another local alias")

    # 2 -----------------------------------------------------------------------------------------
    def test_two_aliases_in_one_category_never_select_each_other(self) -> None:
        """Two entries seeded `local` are alternatives: the climb leaves their shared category.

        This is the generic form of "a failed qwen4 task must not retry on swift". Old behaviour took
        the next LADDER entry, which here is `beta` — the twin — because the name-keyed sibling map
        did not know an alias it had never seen.
        """
        aliases = [
            _entry("alpha", "local"),
            _entry("beta", "local"),
            _entry("gamma", "supplemental"),
        ]
        settings, tracker, eligible = self._tracker(aliases, ("alpha", "beta", "gamma"), "t2")

        for failed, twin in (("alpha", "beta"), ("beta", "alpha")):
            chosen = tracker.next_alias(
                failed, eligible=eligible, category_of=settings.category_of
            )
            self.assertEqual(chosen, "gamma")
            self.assertNotEqual(chosen, twin, f"{failed} must not escalate into its twin")

    # 3 -----------------------------------------------------------------------------------------
    def test_a_single_shot_alias_is_skipped(self) -> None:
        """A declared `single_shot` entry is skipped and the walk continues to the next category.

        Old behaviour returned None for the off-ladder source; a rewrite that dropped the capability
        filter would return `marked`, which cannot be spawned at all.
        """
        aliases = [
            _entry("edge", "local"),
            _entry("peer", "local"),
            _entry("marked", "supplemental", single_shot=True),
            _entry("top", "main"),
        ]
        settings, tracker, eligible = self._tracker(aliases, ("peer", "marked", "top"), "t3")

        chosen = tracker.next_alias("edge", eligible=eligible, category_of=settings.category_of)
        self.assertEqual(chosen, "top", "a single_shot alias must be skipped, not selected")

    # 4 -----------------------------------------------------------------------------------------
    def test_an_unknown_alias_returns_none_rather_than_a_guessed_route(self) -> None:
        """No entry, no category, no rung. Guessing is how a cheap failure jumps to the top."""
        aliases = [_entry("alpha", "local"), _entry("top", "main")]
        settings, tracker, eligible = self._tracker(aliases, ("alpha", "top"), "t4")

        self.assertIsNone(tracker.next_alias("ghost", eligible=eligible,
                                             category_of=settings.category_of))
        chosen, escalated = self._resolve(tracker, settings, eligible, "ghost", "alpha")
        self.assertFalse(escalated)
        self.assertEqual(chosen, "alpha", "the requested alias is kept when there is no route")

    # 5 -----------------------------------------------------------------------------------------
    def test_route_task_uses_the_entry_category_through_the_real_dispatch_path(self) -> None:
        """The dispatcher passes the CATEGORY reader, so a custom alias climbs on its own field.

        Without that wiring the tracker falls back to the shipped seed table, `edge` is unknown and
        the route stays put — which is exactly what the old code did.
        """
        aliases = [
            _entry("edge", "supplemental"),
            _entry("mid", "supplemental"),
            _entry("top", "main"),
        ]
        settings, tracker, eligible = self._tracker(aliases, ("mid", "top"), "t5")
        provider = OrchestrateDelegationProvider(escalation=tracker)

        route = provider.route_task(
            {"alias": "edge", "goal": "work", "escalate_from": "edge"},
            _block(aliases)["delegation"],
        )
        self.assertEqual(route["model"], "model-top")
        self.assertIn("escalated", route["label"])

    # 6 -----------------------------------------------------------------------------------------
    def test_a_declared_target_never_replaces_the_category_walk_at_runtime(self) -> None:
        """The RUNTIME keeps the legacy category answer; the entry's slot is not a second route.

        `next_alias`/`resolve_route` have no declared-target reader, so an entry that names one
        still climbs by CATEGORY. That is the pre-release behaviour this slice restores: the
        fourth routing dropdown ships with the full reader/writer/UI contract, not ahead of it.
        """
        aliases = [
            _entry("edge", "local", escalation="top"),
            _entry("mid", "supplemental"),
            _entry("top", "main"),
        ]
        settings, tracker, eligible = self._tracker(aliases, ("edge", "mid", "top"), "t6")

        self.assertEqual(
            tracker.next_alias("edge", eligible=eligible, category_of=settings.category_of),
            "mid",
            "the runtime must still climb the category ladder, not follow the declared slot",
        )
        chosen, escalated = self._resolve(tracker, settings, eligible, "edge", "edge")
        self.assertTrue(escalated)
        self.assertEqual(chosen, "mid")

    def test_no_target_missing_target_self_target_and_ineligible_target_all_climb(self) -> None:
        """Every unusable declaration falls back to CATEGORY ORDER — never to a refusal.

        This pins the base answer for the four shapes the runtime can encounter: no slot,
        a dangling name, the entry itself, and a target the capability filter rejects. The
        category climb is the single fallback in all four cases.
        """
        base = [
            _entry("mid", "supplemental"),
            _entry("top", "main"),
            _entry("marked", "main", single_shot=True),
        ]
        for label, extra in (
            ("no target", {}),
            ("missing", {"escalation": "ghost"}),
            ("self", {"escalation": "edge"}),
            ("ineligible", {"escalation": "marked"}),
        ):
            with self.subTest(target=label):
                aliases = [_entry("edge", "local", **extra)] + base
                settings = load_settings(_block(aliases))
                table = {t["name"]: t for t in aliases}
                eligible = lambda n: not OrchestrateDelegationProvider._is_single_shot_alias(  # noqa: E731
                    n, table, settings
                )
                self.assertEqual(
                    settings.escalation_successor("edge", eligible=eligible),
                    "mid",
                    "an unusable declared target must fall back to the category successor",
                )
                self.assertEqual(
                    settings.escalation_candidates("edge", eligible=eligible),
                    ["mid", "top"],
                    "the category walk still offers every eligible later rung",
                )

    # 7 -----------------------------------------------------------------------------------------
    def test_the_vendor_keyed_sibling_map_is_gone_from_the_escalation_path(self) -> None:
        """The rewrite must not keep a name-keyed sibling table as a hidden second rule."""
        source = (PLUGIN_ROOT / "telemetry" / "escalation.py").read_text(encoding="utf-8")
        self.assertNotIn("BASALT_SIBLING_ALIASES", source)


if __name__ == "__main__":
    unittest.main()
