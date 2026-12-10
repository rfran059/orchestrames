"""`alias_move`: the table's up arrow reorders the persisted alias table.

The Config table renders `read_settings()['aliases']` in payload order, so the ONLY way an
up arrow can be honest is if it moves the entry inside the persisted `aliases` LIST. A
separate `order:` key would be a second truth the payload, the dropdowns and the router
each have to remember to consult; a derived sort would reshuffle on reload. So the intent
swaps two list entries and writes the list back, and that is what these tests pin.

Two properties matter beyond "it moves":

* the FIRST entry cannot move up. That must be a REFUSAL with a reason and NO WRITE. A
  no-op that reports success is worse than an error: the operator presses the arrow on the
  top row, sees "Saved", the table does not move, and the control is indistinguishable
  from a broken one.
* an unrelated write (a model swap, a threshold) must not reshuffle the table. If any
  other branch rebuilds the alias list from a set or a sort, this test catches it.

ISOLATION: `apply_setting` edits the operator's live config.yaml, so every test runs
against a throwaway HERMES_HOME seeded with the fixture below.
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

#: Four entries, so "move up twice" has room and the boundary is a real first element.
ALIASES = [
    {"name": "qwen4", "provider": "custom:basalt", "model": "qwen4-35b-a3b", "category": "local"},
    {"name": "swift", "provider": "custom:basalt", "model": "swift15-nvfp4", "category": "local"},
    {"name": "flint", "provider": "commandcode", "model": "recursive/flint-v1.1:free",
     "category": "supplemental"},
    {"name": "deepseek", "provider": "commandcode", "model": "deepseek/deepseek-v4.1-flash",
     "category": "main"},
]


class _TempConfig:
    """A throwaway HERMES_HOME holding one config.yaml for the write path to edit."""

    def __enter__(self) -> Path:
        self._prev_home = os.environ.get("HERMES_HOME")
        self._dir = Path(tempfile.mkdtemp(prefix="orch-move-"))
        path = self._dir / "config.yaml"
        path.write_text(
            yaml.safe_dump({"delegation": {"backends": {"orchestrate": {
                "default_alias": "qwen4",
                "aliases": copy.deepcopy(ALIASES),
            }}}}, sort_keys=False),
            encoding="utf-8",
        )
        os.environ["HERMES_HOME"] = str(self._dir)
        return path

    def __exit__(self, *exc: object) -> None:
        if self._prev_home is None:
            os.environ.pop("HERMES_HOME", None)
        else:
            os.environ["HERMES_HOME"] = self._prev_home
        shutil.rmtree(self._dir, ignore_errors=True)


def _file_order(path: Path) -> list[str]:
    block = yaml.safe_load(path.read_text(encoding="utf-8"))["delegation"]["backends"]["orchestrate"]
    return [str(row.get("name")) for row in block["aliases"]]


class AliasMoveTests(unittest.TestCase):
    def setUp(self) -> None:
        self._cfg = _TempConfig()
        self.cfg = self._cfg.__enter__()

    def tearDown(self) -> None:
        self._cfg.__exit__(None, None, None)

    def _payload_order(self) -> list[str]:
        return [str(row.get("name")) for row in agg.read_settings().get("aliases") or []]

    def test_the_up_arrow_persists_and_the_next_payload_follows(self) -> None:
        """Move `flint` one position earlier; the payload the table renders must agree."""
        self.assertIn("alias_move", agg.SETTINGS_WRITE_INTENT["editable"],
                      "the page's up arrow is not advertised as a supported write")
        res = agg.apply_setting("alias_move", {"alias": "flint", "direction": "up"})
        self.assertTrue(res.get("ok"), f"moving a real second entry up was refused: {res.get('error')}")
        expected = ["qwen4", "flint", "swift", "deepseek"]
        self.assertEqual(_file_order(self.cfg), expected, "the move was not persisted")
        self.assertEqual(self._payload_order(), expected + ["sol"],
                         "the payload order does not follow the persisted order, so the table "
                         "cannot show the move")
        self.assertEqual(res.get("after"), expected,
                         "the response must report the ORDER, not a silent success")

    def test_the_first_entry_cannot_move_up_and_nothing_is_written(self) -> None:
        before = self.cfg.read_text(encoding="utf-8")
        res = agg.apply_setting("alias_move", {"alias": "qwen4", "direction": "up"})
        self.assertFalse(res.get("ok"), "moving the first entry up must be refused, not a no-op")
        self.assertIn("already first", str(res.get("error") or ""),
                      "the refusal must say WHY, or the operator cannot tell it from a bug")
        self.assertEqual(self.cfg.read_text(encoding="utf-8"), before,
                         "a refused boundary move must leave the file byte-identical")
        self.assertEqual(self._payload_order(), [a["name"] for a in ALIASES] + ["sol"])

    def test_an_unknown_alias_is_refused_and_nothing_is_written(self) -> None:
        before = self.cfg.read_text(encoding="utf-8")
        res = agg.apply_setting("alias_move", {"alias": "ghost", "direction": "up"})
        self.assertFalse(res.get("ok"))
        # A refusal, not a crash dressed as one: the message must say WHICH name was unknown,
        # and the configured names must ride along so the caller can correct the request.
        self.assertIn("unknown alias", str(res.get("error") or ""))
        self.assertIn("ghost", str(res.get("error") or ""))
        self.assertNotIn("KeyError", str(res.get("error") or ""))
        self.assertEqual(self.cfg.read_text(encoding="utf-8"), before)

    def test_an_unrelated_edit_leaves_the_order_alone(self) -> None:
        """A model swap and a threshold write must not reshuffle the table."""
        moved = agg.apply_setting("alias_move", {"alias": "flint", "direction": "up"})
        self.assertTrue(moved.get("ok"), moved.get("error"))
        expected = ["qwen4", "flint", "swift", "deepseek"]
        self.assertEqual(_file_order(self.cfg), expected)

        model = agg.apply_setting("alias_model", {"alias": "flint", "model": "recursive/flint-v1.2:free"})
        self.assertTrue(model.get("ok"), f"the unrelated model edit was refused: {model.get('error')}")

        threshold = agg.apply_setting("category_threshold", {"category": "local", "count": 3})
        self.assertTrue(threshold.get("ok"), threshold.get("error"))

        self.assertEqual(_file_order(self.cfg), expected,
                         "an unrelated write reordered the alias table")
        self.assertEqual(self._payload_order(), expected + ["sol"])

    def test_two_moves_survive_a_reload(self) -> None:
        """Move up twice, then read the file fresh: the two swaps must be what is stored."""
        for _ in range(2):
            res = agg.apply_setting("alias_move", {"alias": "flint", "direction": "up"})
            self.assertTrue(res.get("ok"), res.get("error"))
        expected = ["flint", "qwen4", "swift", "deepseek"]
        # A fresh parse, not the in-memory copy `apply_setting` built: this is what a reload sees.
        reloaded = yaml.safe_load(self.cfg.read_text(encoding="utf-8"))
        names = [str(r.get("name")) for r in
                 reloaded["delegation"]["backends"]["orchestrate"]["aliases"]]
        self.assertEqual(names, expected)
        self.assertEqual(self._payload_order(), expected + ["sol"])

    def test_down_is_accepted_for_symmetry(self) -> None:
        """The page only offers `up`, but a `down` that costs nothing must not be a trap."""
        res = agg.apply_setting("alias_move", {"alias": "qwen4", "direction": "down"})
        self.assertTrue(res.get("ok"), res.get("error"))
        self.assertEqual(_file_order(self.cfg), ["swift", "qwen4", "flint", "deepseek"])


if __name__ == "__main__":
    unittest.main()
