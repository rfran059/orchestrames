"""Health rows speak ONE outcome vocabulary, and `advisory` is a SEPARATE flag.

The defect: `add()` turned a failed advisory check into ``verdict: "advisory"`` and a demonstrated
check into ``verdict: "passed"``. Neither word is an outcome. Because the totals counted verdict
strings, an advisory contradiction was dropped from the summary entirely — the check had failed, and
the board did not say so — while a demonstrated row was counted under a name no other outcome
shared. Advisory is a property of the CHECK ("this contradiction is reported, not blocking"), not a
fourth result.

These tests pin the payload, not just the wording: the four cases below are the four combinations
(demonstrated / advisory contradiction / blocking contradiction / unverified) and each asserts both
the per-check fields and the totals the summary exposes.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
if str(PLUGIN_ROOT.parent) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT.parent))

from orchestrate.dashboard import _aggregate as agg  # noqa: E402

VERDICTS = {"demonstrated", "contradicted", "unverified"}
IMAGE = "qwen4-35b-a3b-512k"


def settings(**over) -> dict:
    """A config with nothing wrong with it, so each case introduces exactly one defect."""
    base = {
        "aliases": [{"name": "qwen4", "provider": "custom:basalt", "model": IMAGE,
                     "billing": "metered"}],
        "escalation_ladder": ["qwen4"],
        "free_alias_monthly_cap": {"qwen4": 100},
        "served_models": [IMAGE],
    }
    base.update(over)
    return base


def ledger(n: int = 20, alias: str = "qwen4") -> list[dict]:
    """Route rows only: enough dispatches that `evidence_sufficient` is demonstrated."""
    return [{"event": "route", "ts": 1.0 + i, "alias": alias, "model": IMAGE,
             "agent_role": "scout"} for i in range(n)]


def _check(health: dict, check_id: str) -> dict:
    return next(c for c in health["checks"] if c["id"] == check_id)


def _recount(health: dict, verdict: str) -> int:
    return sum(1 for c in health["checks"] if c["verdict"] == verdict)


class OneOutcomeVocabulary(unittest.TestCase):
    def test_the_vocabulary_is_three_outcomes_and_demonstration_is_one_of_them(self) -> None:
        health = agg._health(settings(), {}, ledger(), {}, loaded_models=[IMAGE])
        seen = {str(c.get("verdict")) for c in health["checks"]}
        self.assertTrue(seen <= VERDICTS, f"non-outcome verdict(s) in payload: {seen - VERDICTS}")
        for check in health["checks"]:
            self.assertIsInstance(check.get("advisory"), bool, check)
            self.assertIsInstance(check.get("blocking"), bool, check)
            if check["verdict"] == "contradicted":
                self.assertIs(check["blocking"], not check["advisory"], check)
            else:
                self.assertFalse(check["blocking"], check)

        # CASE 1: demonstrated. `ok: true` is exactly this verdict, never "passed".
        check = _check(health, "billing_classes_valid")
        self.assertEqual(check["verdict"], "demonstrated")
        self.assertIs(check["ok"], True)
        self.assertFalse(check["advisory"])
        self.assertFalse(check["blocking"])
        # This fixture is clean: nothing is contradicted, so health is green.
        self.assertEqual(health["contradicted"], 0)
        self.assertTrue(health["ok"])
        self.assertEqual(health["status"], "ok")

    def test_an_advisory_contradiction_is_still_counted_as_a_contradiction(self) -> None:
        # Lifetime usage on a capped alias, nothing today: `cap_counter_advancing` is genuinely
        # contradicted and it is ADVISORY (the sample is tiny). `evidence_sufficient` is likewise an
        # always-advisory contradiction at one dispatch. Both must appear in the totals.
        budget = {"alias_requests": {"qwen4": 5}}
        health = agg._health(settings(), budget, ledger(1), {}, loaded_models=[IMAGE])

        stalled = _check(health, "cap_counter_advancing")
        self.assertEqual(stalled["verdict"], "contradicted")
        self.assertIs(stalled["ok"], False, "a failed claim is not a pass because it is advisory")
        self.assertTrue(stalled["advisory"])
        self.assertFalse(stalled["blocking"], "advisory is exactly what stops it blocking")

        advisory_rows = [c["id"] for c in health["checks"]
                         if c["verdict"] == "contradicted" and c["advisory"]]
        self.assertIn("cap_counter_advancing", advisory_rows)
        self.assertIn("evidence_sufficient", advisory_rows)
        self.assertEqual(health["contradicted"], _recount(health, "contradicted"),
                         "the summary counts every contradiction")
        self.assertEqual(health["contradicted"], len(advisory_rows))
        self.assertEqual(health["advisory_contradictions"], len(advisory_rows))
        self.assertEqual(health["blocking_contradictions"], 0)
        self.assertEqual(health["failed"], 0, "`failed` counts BLOCKING contradictions")
        self.assertEqual(health["verdict_totals"]["contradicted"], health["contradicted"])
        self.assertTrue(health["ok"], "an advisory contradiction must not fail health")
        self.assertEqual(health["status"], "ok")

    def test_a_blocking_contradiction_blocks_and_is_counted(self) -> None:
        health = agg._health(
            settings(aliases=[{"name": "x", "model": IMAGE, "billing": "barter"}],
                     escalation_ladder=["x"]),
            {}, ledger(alias="x"), {}, loaded_models=[IMAGE],
        )
        check = _check(health, "billing_classes_valid")
        self.assertEqual(check["verdict"], "contradicted")
        self.assertFalse(check["advisory"])
        self.assertTrue(check["blocking"])

        self.assertEqual(health["blocking_contradictions"],
                         sum(1 for c in health["checks"] if c["blocking"]))
        self.assertEqual(health["blocking_contradictions"], 1)
        self.assertEqual(health["failed"], 1)
        self.assertEqual(health["contradicted"], _recount(health, "contradicted"))
        self.assertEqual(health["advisory_contradictions"], 0)
        self.assertFalse(health["ok"])
        self.assertEqual(health["status"], "warn")

    def test_an_unverified_check_is_neither_a_pass_nor_a_contradiction(self) -> None:
        # No catalogue and no resident-profile probe: those claims were never examined.
        health = agg._health(settings(served_models=[]), {}, ledger(), {})
        for check_id in ("local_models_served", "no_banned_profile_resident"):
            check = _check(health, check_id)
            self.assertEqual(check["verdict"], "unverified", check_id)
            self.assertIsNone(check["ok"], check_id)
            self.assertFalse(check["blocking"], check_id)

        self.assertGreaterEqual(health["unverified"], 2)
        self.assertEqual(health["unverified"], _recount(health, "unverified"))
        self.assertEqual(health["verdict_totals"]["unverified"], health["unverified"])
        # An unverified row inflates neither outcome count.
        self.assertEqual(
            health["passed"],
            sum(1 for c in health["checks"] if c["verdict"] == "demonstrated"),
        )
        self.assertEqual(health["contradicted"], _recount(health, "contradicted"))
        self.assertEqual(health["contradicted"], 0)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
