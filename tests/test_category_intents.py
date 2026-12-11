"""The two Config-page routing intents: `alias_category` and `category_threshold`.

The page cycles a category pill local -> supplemental -> main and saves
``{alias, category}``; it saves a per-category failure threshold as
``{category, count}``. Both must be accepted EXACTLY in those shapes, because a
handler that silently ignores a key the page sends is a control that looks live
and does nothing -- and a rung/limit the operator thinks they changed is worse
than one they know they cannot change.

An unknown category must be REFUSED, not coerced. Coercing a typo to the nearest
real rung is how a cheap route is silently promoted into the paid primary.
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

import yaml  # noqa: E402

from orchestrate.dashboard import _aggregate as agg  # noqa: E402

ALIASES = [
    {"name": "qwen4", "provider": "custom:basalt", "model": "qwen4-35b-a3b", "category": "local"},
    {"name": "flint", "provider": "commandcode", "model": "recursive/flint-v1.1:free",
     "category": "supplemental"},
    {"name": "deepseek", "provider": "commandcode", "model": "deepseek/deepseek-v4.1-flash",
     "category": "main"},
]


class _TempConfig:
    """A throwaway HERMES_HOME holding one config.yaml for the write path to edit."""

    def __init__(self, block_extra: dict | None = None) -> None:
        self._block_extra = dict(block_extra or {})

    def __enter__(self) -> Path:
        self._prev_home = os.environ.get("HERMES_HOME")
        self._dir = Path(tempfile.mkdtemp(prefix="orch-cat-"))
        path = self._dir / "config.yaml"
        block = {
            "default_alias": "qwen4",
            "aliases": [dict(a) for a in ALIASES],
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


def _block(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))["delegation"]["backends"]["orchestrate"]


def _categories(path: Path) -> dict[str, str]:
    return {str(r["name"]): str(r.get("category") or "") for r in _block(path)["aliases"]}


class CategoryInheritanceTests(unittest.TestCase):
    """A shipped NAME inherits its rung only while it still names the shipped PROVIDER."""

    def _settings(self, entries):
        from orchestrate.settings import load_settings

        return load_settings({"aliases": entries})

    def test_a_same_provider_entry_keeps_the_shipped_rung(self) -> None:
        s = self._settings([{"name": "qwen4", "provider": "custom:basalt", "model": "qwen4-35b-a3b"}])
        self.assertEqual(s.category_of("qwen4"), "local",
                         "a pre-category config must keep routing exactly as before")

    def test_a_hosted_alias_reusing_a_local_name_is_not_local(self) -> None:
        """The measured bug: a relay `qwen4` was stamped `local`, probed at the offline rig, and
        promoted to the paid primary before its own cap/vision logic could run."""
        s = self._settings([{"name": "qwen4", "provider": "commandcode", "model": "qwen4:free",
                             "supports_vision": True}])
        self.assertEqual(s.category_of("qwen4"), "supplemental",
                         "an entry that repoints a shipped name must not inherit the local rung")
        self.assertFalse(s.is_local_alias("qwen4"), "the local rig probe must not own a hosted alias")
        self.assertFalse(s.is_basalt_alias("qwen4"))

    def test_an_unclassified_alias_never_becomes_main(self) -> None:
        """A new alias with no category is a middle-rung route, never the paid primary."""
        s = self._settings([{"name": "nova", "provider": "acme", "model": "nova-1"}])
        self.assertEqual(s.category_of("nova"), "supplemental")
        self.assertNotEqual(s.category_of("nova"), "main")


class DashboardCategoryPayloadTests(unittest.TestCase):
    """The page's payload keeps the shipped three-rung contract for this slice.

    Categories-as-data (an arbitrary ordered ladder, `local_category`, `default_category`) is
    DEFERRED: the readers, the writer, the UI and the runtime must ship together. Until then a raw
    `categories:` block in the file changes nothing the page advertises, and the payload lists
    exactly `local -> supplemental -> main`.
    """

    def _payload(self, block_extra: dict | None = None) -> tuple[dict, dict]:
        with _TempConfig(block_extra) as cfg:
            return _block(cfg), agg.read_settings()

    def test_the_payload_lists_the_three_shipped_rungs(self) -> None:
        _, payload = self._payload()
        self.assertEqual(payload["categories"], ["local", "supplemental", "main"])
        self.assertEqual(payload["category_classes"], ["local", "supplemental", "main"])
        self.assertEqual(set(payload["failure_thresholds"]),
                         {"local", "supplemental", "main"},
                         "the threshold control still addresses exactly the three rungs")

    def test_a_raw_categories_block_is_not_advertised(self) -> None:
        """No fourth rung leaks into the page from a config key the writer cannot honour."""
        _, payload = self._payload({"categories": [
            {"name": "local", "threshold": 2},
            {"name": "experimental", "threshold": 3},
            {"name": "main", "threshold": 2},
        ]})
        self.assertEqual(payload["categories"], ["local", "supplemental", "main"],
                         "the page must not offer a ladder the Config writer cannot save")
        self.assertNotIn("experimental", set(payload["failure_thresholds"]))


class AliasCategoryIntentTests(unittest.TestCase):
    def setUp(self) -> None:
        self._cfg = _TempConfig()
        self.cfg = self._cfg.__enter__()

    def tearDown(self) -> None:
        self._cfg.__exit__(None, None, None)

    def test_the_page_shape_moves_the_alias(self) -> None:
        """`{alias, category}` is what the pill sends; it must land on the ENTRY."""
        res = agg.apply_setting("alias_category", {"alias": "flint", "category": "main"})
        self.assertTrue(res.get("ok"), f"the page's shape was refused: {res.get('error')}")
        self.assertEqual(_categories(self.cfg)["flint"], "main")
        # Only the targeted entry moves.
        self.assertEqual(_categories(self.cfg)["qwen4"], "local")
        self.assertEqual(_categories(self.cfg)["deepseek"], "main")

    def test_a_map_shape_still_moves_aliases(self) -> None:
        """Bulk writers send `{alias: category}`; the same intent accepts it."""
        res = agg.apply_setting("alias_category", {"qwen4": "supplemental"})
        self.assertTrue(res.get("ok"), f"the map shape was refused: {res.get('error')}")
        self.assertEqual(_categories(self.cfg)["qwen4"], "supplemental")

    def test_an_unknown_category_is_refused_and_writes_nothing(self) -> None:
        before = self.cfg.read_text(encoding="utf-8")
        res = agg.apply_setting("alias_category", {"alias": "flint", "category": "cheap"})
        self.assertFalse(res.get("ok"), "an unknown category must be refused, not coerced")
        self.assertIn("cheap", str(res.get("error") or ""))
        self.assertEqual(self.cfg.read_text(encoding="utf-8"), before,
                         "a refused write must not touch the file")

    def test_an_unknown_alias_is_refused(self) -> None:
        res = agg.apply_setting("alias_category", {"alias": "ghost", "category": "main"})
        self.assertFalse(res.get("ok"))
        self.assertIn("ghost", str(res.get("error") or ""))


class CategoryThresholdIntentTests(unittest.TestCase):
    def setUp(self) -> None:
        self._cfg = _TempConfig()
        self.cfg = self._cfg.__enter__()

    def tearDown(self) -> None:
        self._cfg.__exit__(None, None, None)

    def test_the_page_shape_writes_the_threshold(self) -> None:
        """`{category, count}` is what the threshold control sends."""
        res = agg.apply_setting("category_threshold", {"category": "local", "count": 3})
        self.assertTrue(res.get("ok"), f"the page's shape was refused: {res.get('error')}")
        self.assertEqual(int(_block(self.cfg)["failure_thresholds"]["local"]), 3)
        # Sibling categories keep their defaults rather than being dropped.
        self.assertEqual(int(_block(self.cfg)["failure_thresholds"]["main"]), 2)

    def test_an_unknown_category_is_refused(self) -> None:
        before = self.cfg.read_text(encoding="utf-8")
        res = agg.apply_setting("category_threshold", {"category": "cheap", "count": 2})
        self.assertFalse(res.get("ok"), "an unknown category must be refused, not coerced")
        self.assertIn("cheap", str(res.get("error") or ""))
        self.assertEqual(self.cfg.read_text(encoding="utf-8"), before)

    def test_a_non_integer_or_zero_count_is_refused(self) -> None:
        for bad in ("two", 0, -1, 99):
            with self.subTest(count=bad):
                res = agg.apply_setting("category_threshold", {"category": "main", "count": bad})
                self.assertFalse(res.get("ok"), f"count {bad!r} must be refused")


if __name__ == "__main__":
    unittest.main()
