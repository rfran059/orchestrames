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
from typing import Any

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

    def __init__(self, **block_extra: Any) -> None:
        self._block_extra = block_extra

    def __enter__(self) -> Path:
        self._prev_home = os.environ.get("HERMES_HOME")
        self._dir = Path(tempfile.mkdtemp(prefix="orch-move-"))
        path = self._dir / "config.yaml"
        block: dict[str, Any] = {
            "default_alias": "qwen4",
            "aliases": copy.deepcopy(ALIASES),
        }
        block.update(self._block_extra)
        path.write_text(
            yaml.safe_dump({"delegation": {"backends": {"orchestrate": block}}}, sort_keys=False),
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
        # The response names the order the TABLE draws, which includes the seeded judge row the
        # file does not store.
        self.assertEqual(res.get("after"), expected + ["sol"],
                         "the response must report the ORDER the table will show, not a silent success")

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


class AliasMoveWithDisabledRoutesTests(unittest.TestCase):
    """The operator's real config shape: a real `aliases:` LIST plus `disabled_aliases`.

    A disabled route still holds a ROW. `disabled_aliases` decides whether a route is dispatched,
    never where it sits in the table, so a swap with a disabled neighbour must persist and the
    payload the table renders must follow on the next read.
    """

    def setUp(self) -> None:
        self._cfg = _TempConfig(disabled_aliases=["qwen4", "swift"])
        self.cfg = self._cfg.__enter__()

    def tearDown(self) -> None:
        self._cfg.__exit__(None, None, None)

    def _order(self) -> list[str]:
        return [str(r.get("name")) for r in agg.read_settings().get("aliases") or []]

    def test_a_non_first_alias_moves_up_over_a_disabled_neighbour(self) -> None:
        before = self._order()
        self.assertIn("swift", before)
        self.assertIn("flint", before)
        # flint sits directly BELOW the disabled swift: the swap crosses a disabled row.
        res = agg.apply_setting("alias_move", {"alias": "flint", "direction": "up"})
        self.assertTrue(res.get("ok"), f"the move was refused: {res.get('error')}")
        expected_file = ["qwen4", "flint", "swift", "deepseek"]
        expected_table = expected_file + ["sol"]
        self.assertEqual(_file_order(self.cfg), expected_file)
        self.assertEqual(self._order(), expected_table,
                         "the payload the table renders did not follow the persisted order")
        self.assertEqual(res.get("after"), expected_table,
                         "the response must report the order the payload will show")

    def test_the_new_order_survives_a_reload(self) -> None:
        self.assertTrue(agg.apply_setting(
            "alias_move", {"alias": "deepseek", "direction": "up"}).get("ok"))
        reloaded = yaml.safe_load(self.cfg.read_text(encoding="utf-8"))
        names = [str(r.get("name")) for r in
                 reloaded["delegation"]["backends"]["orchestrate"]["aliases"]]
        self.assertEqual(names, ["qwen4", "swift", "deepseek", "flint"])
        self.assertEqual(self._order(), names + ["sol"],
                         "a reload must render exactly what the file holds")

    def test_a_seeded_row_can_move_and_the_response_names_every_row(self) -> None:
        """The judge row is a SEED: the table shows it, so its arrow must move it.

        The swap used to be applied to the raw file list, so the response's `after` silently
        omitted the seeded row even though the payload rendered it — the operator saw a list that
        could not match the table.
        """
        self.assertEqual(self._order(), ["qwen4", "swift", "flint", "deepseek", "sol"])
        res = agg.apply_setting("alias_move", {"alias": "sol", "direction": "up"})
        self.assertTrue(res.get("ok"), f"moving the judge row up was refused: {res.get('error')}")
        self.assertEqual(res.get("after"), ["qwen4", "swift", "flint", "sol", "deepseek"],
                         "the response must name every row the table shows, seeded ones included")
        self.assertEqual(self._order(), res.get("after"))


class AliasMoveAcrossASeededRowTests(unittest.TestCase):
    """A move that would CROSS an unstored row cannot be persisted: refuse, write nothing.

    The shipped judge row is a SEED the file does not hold, and the table appends it after the
    stored rows. Swapping a stored row with it can only be reported, never stored: the file keeps
    its own order, the next payload appends the seed again, and the table snaps back while the
    response said the move succeeded. A refusal is the honest answer — nothing is written and the
    operator is told which row is in the way.
    """

    def setUp(self) -> None:
        self._cfg = _TempConfig()
        self.cfg = self._cfg.__enter__()

    def tearDown(self) -> None:
        self._cfg.__exit__(None, None, None)

    def test_moving_down_across_the_seeded_judge_row_is_refused(self) -> None:
        before = self.cfg.read_text(encoding="utf-8")
        res = agg.apply_setting("alias_move", {"alias": "deepseek", "direction": "down"})
        self.assertFalse(
            res.get("ok"),
            "a down move across the seeded judge row reported success, but the file can only "
            f"store the stored rows: {res}",
        )
        self.assertIn("sol", str(res.get("error") or ""),
                      "the refusal must name the seeded row that blocks the move")
        self.assertEqual(self.cfg.read_text(encoding="utf-8"), before,
                         "a refused move must leave the file byte-identical")
        self.assertEqual(self._order(), [a["name"] for a in ALIASES] + ["sol"],
                         "a refused move must not change the order the table draws")

    def test_the_boundary_refusal_for_the_last_stored_row_is_unchanged(self) -> None:
        """The LAST table row still reports \"already last\" — the seed is not treated as a wall."""
        res = agg.apply_setting("alias_move", {"alias": "sol", "direction": "down"})
        self.assertFalse(res.get("ok"))
        self.assertIn("already last", str(res.get("error") or ""), res.get("error"))

    def _order(self) -> list[str]:
        return [str(r.get("name")) for r in agg.read_settings().get("aliases") or []]


class AliasMoveWithUnrepresentableRowsTests(unittest.TestCase):
    """A stored row the table cannot describe must never be dropped by a reorder.

    `alias_move` rebuilds the persisted list from the table's mappings. A stored scalar/list row —
    or a mapping with no name — has no table entry, so persisting the reordered rebuild would
    silently DELETE the operator's row. The move must refuse BEFORE editing and leave the file
    byte-identical (and publish no backup, because nothing is being written).
    """

    def setUp(self) -> None:
        self._cfg = _TempConfig(aliases=copy.deepcopy(ALIASES) + ["legacy note", {"note": "no name"}])
        self.cfg = self._cfg.__enter__()

    def tearDown(self) -> None:
        self._cfg.__exit__(None, None, None)

    def test_a_move_over_mixed_rows_is_refused_with_the_file_untouched(self) -> None:
        before = self.cfg.read_bytes()
        res = agg.apply_setting("alias_move", {"alias": "flint", "direction": "up"})
        self.assertFalse(res.get("ok"), "the move silently discarded unrepresentable rows")
        self.assertIn("not named mapping entries", str(res.get("error") or ""))
        self.assertEqual(res.get("unrepresentable_rows"), 2)
        self.assertEqual(self.cfg.read_bytes(), before,
                         "a refused move must leave the file byte-identical")
        self.assertEqual([p.name for p in self.cfg.parent.iterdir()
                          if ".bak-orchestrate" in p.name], [],
                         "a refusal before editing must not publish a backup")


class DuplicateAliasNamesRefused(unittest.TestCase):
    """Two stored rows sharing a name make any move ambiguous: `by_name`
    would silently select the LAST one. The move is refused with the file
    byte-identical, and a successful reorder preserves full row payloads."""

    def test_duplicate_names_refuse_the_move_without_writing(self) -> None:
        with _TempConfig() as cfg:
            doc = yaml.safe_load(cfg.read_text(encoding="utf-8"))
            block = doc["delegation"]["backends"]["orchestrate"]
            first = dict(block["aliases"][0]); first["model"] = "m-first"
            second = dict(block["aliases"][0]); second["model"] = "m-second"
            block["aliases"] = [first, second] + list(block["aliases"][1:])
            cfg.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
            before = cfg.read_bytes()
            res = agg.apply_setting("alias_move", {"alias": first["name"], "direction": "down"})
            self.assertFalse(res.get("ok"),
                             "a move over duplicate names was allowed (guessed a row)")
            self.assertIn("duplicate", str(res.get("error") or "").lower(), res.get("error"))
            self.assertEqual(cfg.read_bytes(), before,
                             "a refused duplicate move must leave config.yaml byte-identical")

    def test_successful_move_preserves_full_row_payloads(self) -> None:
        with _TempConfig() as cfg:
            before_doc = yaml.safe_load(cfg.read_text(encoding="utf-8"))
            rows_before = [dict(r) for r in
                           before_doc["delegation"]["backends"]["orchestrate"]["aliases"]]
            first_name = rows_before[0]["name"]
            res = agg.apply_setting("alias_move", {"alias": first_name, "direction": "down"})
            self.assertTrue(res.get("ok"), res.get("error"))
            after_doc = yaml.safe_load(cfg.read_text(encoding="utf-8"))
            rows_after = after_doc["delegation"]["backends"]["orchestrate"]["aliases"]
            self.assertEqual(sorted(rows_after, key=lambda r: r["name"]),
                             sorted(rows_before, key=lambda r: r["name"]),
                             "a move must permute rows, never rebuild or drop fields")


if __name__ == "__main__":
    unittest.main()
