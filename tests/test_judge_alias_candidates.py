"""ONE effective alias resolver: runtime, page and writer must agree about the judge.

The defect: `judge_alias_map()` inserted the built-in `sol` unconditionally, so renaming or deleting
the judge left it in the runtime's candidate set for ever — while the page used a DIFFERENT seeding
rule and the writer accepted `sol` even when the table omitted it. The operator's requirement is
that aliases are ENTRIES with no synthetic rows.

Now there is one rule (`settings.judge_seed_applies`, applied by `effective_alias_entries`) that the
runtime resolver, the dashboard payload and the writer's validation all read, and the seed is a real
row the first write that targets it materialises. These tests drive the REAL write path (a throwaway
HERMES_HOME) and compare the three paths after a rename, a delete and a reload.
"""

from __future__ import annotations

import copy
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

from orchestrate.dashboard import _aggregate as agg  # noqa: E402
from orchestrate.settings import (  # noqa: E402
    JudgeAliasError,
    effective_alias_entries,
    judge_seed_applies,
    load_settings,
)

SOL_PROVIDER = "openai-codex"
SOL_MODEL = "gpt-6.2-sol"

_FIXTURE_ALIASES = [
    {"name": "qwen4", "provider": "custom:basalt", "model": "qwen4-35b-a3b-4",
     "context_length": 131072, "channels": 4, "billing": "unmetered"},
    {"name": "swift", "provider": "custom:basalt", "model": "swift15-nvfp4-lamina",
     "context_length": 262144, "channels": 1, "billing": "unmetered"},
    {"name": "flint", "provider": "commandcode", "model": "recursive/flint-v1.1:free",
     "context_length": 262144, "billing": "request_cap"},
    {"name": "deepseek", "provider": "commandcode", "model": "deepseek/deepseek-v4.1-flash",
     "context_length": 1000000, "billing": "metered"},
]


class _TempProfile:
    def __enter__(self) -> Path:
        self._prev_home = os.environ.get("HERMES_HOME")
        self._dir = Path(tempfile.mkdtemp(prefix="orch-judge-seed-"))
        self.path = self._dir / "config.yaml"
        self.path.write_text(
            yaml.safe_dump({"delegation": {"backends": {"orchestrate": {
                "aliases": copy.deepcopy(_FIXTURE_ALIASES),
            }}}}, sort_keys=False),
            encoding="utf-8",
        )
        os.environ["HERMES_HOME"] = str(self._dir)
        return self.path

    def __exit__(self, *exc: object) -> None:
        if self._prev_home is None:
            os.environ.pop("HERMES_HOME", None)
        else:
            os.environ["HERMES_HOME"] = self._prev_home
        shutil.rmtree(self._dir, ignore_errors=True)


def _raw(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def _runtime_names(path: Path) -> set[str]:
    """What the RUNTIME resolves: the same table `judge_route()` reads."""
    return set(load_settings(_raw(path)).judge_alias_map())


def _display_names() -> set[str]:
    """What the PAGE shows as alias rows."""
    return {str(r.get("name")) for r in agg.read_settings().get("aliases") or []}


def _writable_names(path: Path) -> set[str]:
    """What the WRITER accepts: every alias row it will let a write target."""
    accepted: set[str] = set()
    for name in sorted(_display_names()):
        res = agg.apply_setting("alias_channels", {name: 1})
        if res.get("ok") or "unknown alias" not in str(res.get("error") or ""):
            accepted.add(name)
    return accepted


class SeedingRuleTests(unittest.TestCase):
    """The rule itself, without the file plumbing."""

    def test_an_empty_table_seeds_nothing(self) -> None:
        self.assertFalse(judge_seed_applies([], ""))
        self.assertEqual(effective_alias_entries([], judge_alias=""), [])

    def test_a_table_with_no_judge_of_its_own_gets_the_seed(self) -> None:
        rows = [{"name": "qwen4", "provider": "custom:basalt", "model": "m"}]
        self.assertTrue(judge_seed_applies(rows, ""))
        self.assertEqual([r["name"] for r in effective_alias_entries(rows)], ["qwen4", "sol"])

    def test_a_designated_judge_suppresses_the_seed(self) -> None:
        rows = [{"name": "qwen4", "provider": "custom:basalt", "model": "m"}]
        self.assertFalse(judge_seed_applies(rows, "qwen4"))
        self.assertEqual([r["name"] for r in effective_alias_entries(rows, judge_alias="qwen4")],
                         ["qwen4"])

    def test_an_existing_single_shot_entry_suppresses_the_seed(self) -> None:
        rows = [{"name": "my-judge", "provider": "x", "model": "y", "single_shot": True}]
        self.assertFalse(judge_seed_applies(rows, ""))
        self.assertEqual([r["name"] for r in effective_alias_entries(rows)], ["my-judge"])

    def test_a_table_that_names_sol_already_has_it(self) -> None:
        rows = [{"name": "sol", "provider": "x", "model": "y"}]
        self.assertFalse(judge_seed_applies(rows, ""))
        self.assertEqual(len(effective_alias_entries(rows)), 1)


class CandidateSetParityTests(unittest.TestCase):
    def setUp(self) -> None:
        self._profile = _TempProfile()
        self.path = self._profile.__enter__()

    def tearDown(self) -> None:
        self._profile.__exit__(None, None, None)

    def _assert_agree(self) -> None:
        runtime = _runtime_names(self.path)
        display = _display_names()
        self.assertEqual(runtime, display,
                         "the runtime and the page must resolve the SAME alias set")
        self.assertEqual(_writable_names(self.path), display,
                         "every alias the page shows must be writable, and nothing else")
        return runtime

    def test_a_legacy_table_resolves_the_seeded_judge_everywhere(self) -> None:
        names = self._assert_agree()
        self.assertIn("sol", names, "a config with no judge of its own still gets the shipped one")

    def test_rename_keeps_all_three_paths_in_step(self) -> None:
        # Materialise the judge the way an operator does: by editing it.
        res = agg.apply_setting("alias_model", {"alias": "sol", "provider": SOL_PROVIDER,
                                                "model": SOL_MODEL})
        self.assertTrue(res.get("ok"), res)

        res = agg.apply_setting("alias_rename", {"sol": "sol-two"})
        self.assertTrue(res.get("ok"), res)

        names = self._assert_agree()
        self.assertIn("sol-two", names)
        self.assertNotIn("sol", names, "the old name must not survive anywhere as a seed")
        route = load_settings(_raw(self.path)).judge_route()
        self.assertEqual((route["name"], route["provider"], route["model"]),
                         ("sol-two", SOL_PROVIDER, SOL_MODEL),
                         "renaming the acting judge must move judge_alias with it")

    def test_a_deleted_judge_stays_deleted_after_reload(self) -> None:
        self.assertTrue(agg.apply_setting("alias_model", {
            "alias": "sol", "provider": SOL_PROVIDER, "model": SOL_MODEL}).get("ok"))
        self.assertTrue(agg.apply_setting("judge_alias", "qwen4").get("ok"))
        removed = agg.apply_setting("alias_remove", {"alias": "sol"})
        self.assertTrue(removed.get("ok"), removed)

        names = self._assert_agree()
        self.assertNotIn("sol", names, "a deleted judge must not be re-seeded on reload")

        # The RUNTIME candidate set is the file's judge plus the same rule — with the config's own
        # judge designated, `sol` is simply not in it.
        raw = _raw(self.path)
        block = raw["delegation"]["backends"]["orchestrate"]
        self.assertEqual(block.get("judge_alias"), "qwen4")
        self.assertEqual(set(load_settings(raw).judge_alias_map()), names)

        # A judge name that exists NOWHERE is refused rather than silently resolving to the seed.
        block["judge_alias"] = "not-a-real-alias"
        with self.assertRaises(JudgeAliasError):
            load_settings(raw).judge_route()

    def test_appointing_the_shipped_judge_creates_a_real_row(self) -> None:
        self.assertTrue(agg.apply_setting("alias_model", {
            "alias": "sol", "provider": SOL_PROVIDER, "model": SOL_MODEL}).get("ok"))
        self.assertTrue(agg.apply_setting("judge_alias", "qwen4").get("ok"))
        self.assertTrue(agg.apply_setting("alias_remove", {"alias": "sol"}).get("ok"))

        res = agg.apply_setting("judge_alias", "sol")
        self.assertTrue(res.get("ok"), res)
        block = _raw(self.path)["delegation"]["backends"]["orchestrate"]
        self.assertIn("sol", [str(t.get("name")) for t in block["aliases"]],
                      "appointing the shipped judge must materialise the entry, not resolve a phantom")
        route = load_settings(_raw(self.path)).judge_route()
        self.assertEqual((route["provider"], route["model"]), (SOL_PROVIDER, SOL_MODEL))

    def test_an_unknown_judge_is_refused_and_names_what_exists(self) -> None:
        res = agg.apply_setting("judge_alias", "ghost")
        self.assertFalse(res.get("ok"))
        self.assertIn("ghost", str(res.get("error")))
        self.assertIn("qwen4", str(res.get("error")))


if __name__ == "__main__":
    unittest.main()
