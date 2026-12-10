"""An aux route's PERSISTED pair must follow the hop the page says is selected.

The defect: the page recomputes an aux route's destination as the first ENABLED hop of `aux_chain`,
but the host routes from `auxiliary.<task>.{provider, model}`. `route_disable` changed the disabled
set without touching that pair, so disabling a head left the page reporting the fallback while the
host kept calling the disabled primary. Re-enabling and retargeting had the same problem.

Every test drives the REAL write path against a throwaway HERMES_HOME and reads the persisted file
back, comparing it with what the page's own payload (read through the same reader) would show.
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

_ALIASES = [
    {"name": "qwen4", "provider": "custom:basalt", "model": "qwen4-35b-a3b-4",
     "context_length": 131072, "channels": 4, "billing": "unmetered"},
    {"name": "swift", "provider": "custom:basalt", "model": "swift15-nvfp4-lamina",
     "context_length": 262144, "channels": 1, "billing": "unmetered"},
    {"name": "flint", "provider": "commandcode", "model": "recursive/flint-v1.1:free",
     "context_length": 262144, "billing": "request_cap"},
    {"name": "deepseek", "provider": "commandcode", "model": "deepseek/deepseek-v4.1-flash",
     "context_length": 1000000, "billing": "metered"},
    {"name": "solar", "provider": "nous", "model": "upstage/solar-mini-4-5:free",
     "context_length": 524288, "billing": "usage_cap"},
]


class _TempProfile:
    def __enter__(self) -> Path:
        self._prev_home = os.environ.get("HERMES_HOME")
        self._dir = Path(tempfile.mkdtemp(prefix="orch-aux-sync-"))
        self.path = self._dir / "config.yaml"
        self.path.write_text(
            yaml.safe_dump({"delegation": {"backends": {"orchestrate": {
                "aliases": copy.deepcopy(_ALIASES),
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


def _cfg(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def _pair(path: Path, task: str) -> tuple[str, str]:
    row = (_cfg(path).get("auxiliary") or {}).get(task) or {}
    return str(row.get("provider") or ""), str(row.get("model") or "")


def _alias_pair(path: Path, name: str) -> tuple[str, str]:
    for row in _cfg(path)["delegation"]["backends"]["orchestrate"]["aliases"]:
        if str(row.get("name")) == name:
            return str(row.get("provider") or ""), str(row.get("model") or "")
    raise AssertionError(f"alias {name!r} not in config")


class PersistedPairFollowsTheRoute(unittest.TestCase):
    def setUp(self) -> None:
        self._profile = _TempProfile()
        self.path = self._profile.__enter__()
        res = agg.apply_setting("aux_chain", {"approval": ["deepseek", "flint"]})
        self.assertTrue(res.get("ok"), res)

    def tearDown(self) -> None:
        self._profile.__exit__(None, None, None)

    def _assert_page_and_host_agree(self, task: str) -> str:
        effective = agg.read_settings()["aux_chain_effective"][task]
        self.assertIsNotNone(effective, "the page must report an enabled hop")
        self.assertEqual(_pair(self.path, task), _alias_pair(self.path, str(effective)),
                         f"the persisted pair for {task!r} is not the hop the page reports")
        return str(effective)

    def test_the_write_path_starts_in_step(self) -> None:
        self.assertEqual(self._assert_page_and_host_agree("approval"), "deepseek")

    def test_disabling_the_head_moves_the_pair_to_the_next_hop(self) -> None:
        res = agg.apply_setting("route_disable", {"alias": "deepseek", "disabled": True})
        self.assertTrue(res.get("ok"), res)

        self.assertEqual(self._assert_page_and_host_agree("approval"), "flint")
        self.assertEqual(_pair(self.path, "approval"), _alias_pair(self.path, "flint"))
        self.assertEqual(_cfg(self.path)["delegation"]["backends"]["orchestrate"]
                         ["disabled_aliases"], ["deepseek"],
                         "the disable itself must still be written alongside the pair")

    def test_re_enabling_the_head_moves_the_pair_back(self) -> None:
        self.assertTrue(agg.apply_setting(
            "route_disable", {"alias": "deepseek", "disabled": True}).get("ok"))
        res = agg.apply_setting("route_disable", {"alias": "deepseek", "disabled": False})
        self.assertTrue(res.get("ok"), res)

        self.assertEqual(self._assert_page_and_host_agree("approval"), "deepseek")
        self.assertEqual(_cfg(self.path)["delegation"]["backends"]["orchestrate"]
                         .get("disabled_aliases"), [])

    def test_retargeting_the_selected_alias_moves_the_pair(self) -> None:
        res = agg.apply_setting("alias_model", {
            "alias": "deepseek", "provider": "commandcode",
            "model": "deepseek/deepseek-v4.1-pro",
        })
        self.assertTrue(res.get("ok"), res)

        self.assertEqual(_pair(self.path, "approval"),
                         ("commandcode", "deepseek/deepseek-v4.1-pro"))
        self.assertEqual(self._assert_page_and_host_agree("approval"), "deepseek")

    def test_disabling_every_hop_is_refused_and_writes_nothing(self) -> None:
        before = self.path.read_text(encoding="utf-8")
        self.assertTrue(agg.apply_setting(
            "route_disable", {"alias": "deepseek", "disabled": True}).get("ok"))
        after_first = self.path.read_text(encoding="utf-8")

        res = agg.apply_setting("route_disable", {"alias": "flint", "disabled": True})
        self.assertFalse(res.get("ok"), "a chain with no enabled hop has no pair to persist")
        self.assertIn("approval", str(res.get("error")))
        self.assertIn("no enabled hop", str(res.get("error")))
        self.assertEqual(self.path.read_text(encoding="utf-8"), after_first,
                         "a refused disable must not touch the file")
        self.assertNotEqual(before, after_first)

    def test_a_disabled_hop_reported_by_the_page_is_the_one_the_host_calls(self) -> None:
        """The page's OWN panel row must describe the pair the host will actually use."""
        self.assertTrue(agg.apply_setting(
            "route_disable", {"alias": "deepseek", "disabled": True}).get("ok"))
        settings = agg.read_settings()
        rows = {r["task"]: r for r in agg._aux_routes(
            agg.read_auxiliary_config(), [], [], settings)}
        row = rows["approval"]
        self.assertEqual(row["chain"], ["deepseek", "flint"])
        self.assertEqual(row["resolved_alias"], "flint")
        self.assertEqual((row["provider"], row["model"]), _pair(self.path, "approval"))


class RenameCannotLeaveAStaleAuxPair(unittest.TestCase):
    """A rename is a show-stopper for an aux chain it cannot rewire, exactly like a disable.

    `alias_rename` called `_sync_aux_pairs` but ignored `blocked`/`missing`, so it could succeed
    while `auxiliary.<task>.{provider, model}` pointed at the pre-rename route (or at nothing).
    The host reads that pair, not the chain, so the page and the host would disagree.
    """

    def _boot(self, payload: dict) -> None:
        self._dir = Path(tempfile.mkdtemp(prefix="orch-rename-aux-"))
        self._prev_home = os.environ.get("HERMES_HOME")
        self.path = self._dir / "config.yaml"
        self.path.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")
        os.environ["HERMES_HOME"] = str(self._dir)

    def tearDown(self) -> None:
        prev: str | None = getattr(self, "_prev_home", None)
        if prev is None:
            os.environ.pop("HERMES_HOME", None)
        else:
            os.environ["HERMES_HOME"] = prev
        shutil.rmtree(self._dir, ignore_errors=True)

    def _orchestrate(self) -> dict:
        return _cfg(self.path)["delegation"]["backends"]["orchestrate"]

    def test_a_rename_moves_the_persisted_aux_pair(self) -> None:
        self._boot({
            "delegation": {"backends": {"orchestrate": {
                "aliases": copy.deepcopy(_ALIASES),
                "aux_chain": {"approval": ["deepseek", "flint"]},
            }}},
            # A stale pair proves the write actually moved it.
            "auxiliary": {"approval": {"provider": "commandcode", "model": "stale/model"}},
        })
        res = agg.apply_setting("alias_rename", {"deepseek": "deepseek2"})
        self.assertTrue(res.get("ok"), res)

        block = self._orchestrate()
        self.assertEqual(block["aux_chain"]["approval"], ["deepseek2", "flint"],
                         "every chain reference must follow the rename")
        self.assertEqual(_pair(self.path, "approval"), _alias_pair(self.path, "deepseek2"),
                         "the HOST pair must name the renamed alias' provider/model")
        self.assertNotEqual(_pair(self.path, "approval")[1], "stale/model")

    def test_a_rename_that_would_leave_a_chain_unresolved_is_refused(self) -> None:
        self._boot({
            "delegation": {"backends": {"orchestrate": {
                "aliases": [row for row in copy.deepcopy(_ALIASES)
                            if row["name"] in ("qwen4", "flint")],
                "aux_chain": {"judge_sol": ["flint"]},
                # The chain's only hop is switched off. Renaming it keeps it disabled AND
                # renames the hop, so no enabled hop remains and no pair can be persisted.
                "disabled_aliases": ["flint"],
            }}},
            "auxiliary": {"judge_sol": {"provider": "commandcode",
                                        "model": "recursive/flint-v1.1:free"}},
        })
        before = self.path.read_text(encoding="utf-8")

        res = agg.apply_setting("alias_rename", {"flint": "flint2"})

        self.assertFalse(res.get("ok"), "a rename that cannot rewire the chain must be refused")
        self.assertIn("judge_sol", str(res.get("error")))
        self.assertIn("no enabled hop", str(res.get("error")))
        self.assertEqual(self.path.read_text(encoding="utf-8"), before,
                         "a refused rename must not touch the file")
        self.assertIn("flint", {row["name"] for row in self._orchestrate()["aliases"]},
                      "the old alias must still exist")
        self.assertNotIn("flint2", {row["name"] for row in self._orchestrate()["aliases"]})


if __name__ == "__main__":
    unittest.main()
