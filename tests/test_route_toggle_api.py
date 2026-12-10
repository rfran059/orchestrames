"""Route enable/disable toggle through the dashboard API.

Hermetic: drives the real `apply_setting` write path against a throwaway config file,
mirroring `test_partial_save_legacy.py`.
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

from orchestrate.dashboard import _aggregate as AGG  # noqa: E402


def _cfg(aliases=None, disabled=None):
    if aliases is None:
        aliases = ["qwen4", "swift"]
    block = {
        "aliases": [{"name": a, "provider": "commandcode", "model": f"{a}/m"} for a in aliases],
    }
    if disabled is not None:
        block["disabled_aliases"] = list(disabled)
    return {"delegation": {"backends": {"orchestrate": block}}}


class RouteToggleApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="route-toggle-"))
        self.path = self.tmp / "config.yaml"
        self._real_path = AGG._config_path
        self._real_load = AGG._load_raw_config
        AGG._config_path = lambda: self.path  # type: ignore[assignment]

    def tearDown(self) -> None:
        AGG._config_path = self._real_path  # type: ignore[assignment]
        AGG._load_raw_config = self._real_load  # type: ignore[assignment]

    def _write(self, cfg):
        self.path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")

    def _read_view(self):
        AGG._load_raw_config = lambda: yaml.safe_load(  # type: ignore[assignment]
            self.path.read_text(encoding="utf-8")) or {}
        try:
            return AGG.read_settings()
        finally:
            AGG._load_raw_config = self._real_load  # type: ignore[assignment]

    def test_legacy_config_reads_every_alias_enabled(self):
        cfg = _cfg(["qwen4", "swift", "flint"])
        # no disabled_aliases key at all
        self._write(cfg)
        view = self._read_view()
        self.assertEqual(view.get("disabled_aliases"), [])
        for row in view.get("aliases") or []:
            if row.get("name") == "sol":
                continue
            self.assertFalse(row.get("disabled"), row)
        # sol appended also enabled
        sol = next((r for r in view["aliases"] if r["name"] == "sol"), None)
        if sol is not None:
            self.assertFalse(sol.get("disabled"))

    def test_toggle_off_persists_one_entry_and_no_collateral(self):
        cfg = _cfg(["qwen4", "swift"])
        self._write(cfg)
        before = yaml.safe_load(self.path.read_text(encoding="utf-8"))
        res = AGG.apply_setting("route_disable", {"alias": "swift", "disabled": True})
        self.assertTrue(res.get("ok"), res)
        after = yaml.safe_load(self.path.read_text(encoding="utf-8"))
        block_before = before["delegation"]["backends"]["orchestrate"]
        block_after = after["delegation"]["backends"]["orchestrate"]
        self.assertEqual(block_after.get("disabled_aliases"), ["swift"])
        # every other key byte-identical (parsed equality)
        for k, v in block_before.items():
            if k == "disabled_aliases":
                continue
            self.assertEqual(block_after.get(k), v, f"collateral change on {k}")
        # and disabled_aliases was absent before -> treated as no entry
        self.assertNotIn("disabled_aliases", block_before)

    def test_toggle_back_on_removes_entry(self):
        cfg = _cfg(["qwen4", "swift"], disabled=["swift"])
        self._write(cfg)
        res = AGG.apply_setting("route_disable", {"alias": "swift", "disabled": False})
        self.assertTrue(res.get("ok"), res)
        after = yaml.safe_load(self.path.read_text(encoding="utf-8"))
        block = after["delegation"]["backends"]["orchestrate"]
        self.assertEqual(block.get("disabled_aliases"), [])

    def test_unknown_alias_refused(self):
        cfg = _cfg(["qwen4", "swift"])
        self._write(cfg)
        before_text = self.path.read_text(encoding="utf-8")
        res = AGG.apply_setting("route_disable", {"alias": "nope", "disabled": True})
        self.assertFalse(res.get("ok"), res)
        self.assertIn("unknown alias", str(res.get("error", "")).lower())
        self.assertEqual(res.get("configured"), ["qwen4", "sol", "swift"])
        # file unchanged
        self.assertEqual(self.path.read_text(encoding="utf-8"), before_text)

    def test_empty_ladder_rail_refuses_last_enabled(self):
        cfg = _cfg(["qwen4"])
        self._write(cfg)
        # `sol` is an ordinary shipped route now, so qwen4 is not the last enabled alias.
        first = AGG.apply_setting("route_disable", {"alias": "qwen4", "disabled": True})
        self.assertTrue(first.get("ok"), first)
        before_text = self.path.read_text(encoding="utf-8")
        res = AGG.apply_setting("route_disable", {"alias": "sol", "disabled": True})
        self.assertFalse(res.get("ok"), res)
        err = str(res.get("error", "")).lower()
        self.assertTrue("zero enabled" in err or "last" in err, err)
        self.assertEqual(self.path.read_text(encoding="utf-8"), before_text)

    def test_empty_ladder_rail_allows_then_refuses_second(self):
        cfg = _cfg(["qwen4", "swift"])
        self._write(cfg)
        r1 = AGG.apply_setting("route_disable", {"alias": "qwen4", "disabled": True})
        self.assertTrue(r1.get("ok"), r1)
        r2 = AGG.apply_setting("route_disable", {"alias": "swift", "disabled": True})
        self.assertTrue(r2.get("ok"), r2)
        # `sol` is the last enabled route, so emptying the ladder is refused on it.
        r3 = AGG.apply_setting("route_disable", {"alias": "sol", "disabled": True})
        self.assertFalse(r3.get("ok"), r3)

    def test_bulk_form(self):
        cfg = _cfg(["qwen4", "swift", "flint"])
        self._write(cfg)
        res = AGG.apply_setting("route_disable", {"qwen4": True, "flint": False})
        self.assertTrue(res.get("ok"), res)
        after = yaml.safe_load(self.path.read_text(encoding="utf-8"))
        block = after["delegation"]["backends"]["orchestrate"]
        self.assertEqual(block.get("disabled_aliases"), ["qwen4"])

    def test_read_path_surfaces_state(self):
        cfg = _cfg(["qwen4", "swift"], disabled=["swift"])
        self._write(cfg)
        view = self._read_view()
        self.assertEqual(view.get("disabled_aliases"), ["swift"])
        rows = {r["name"]: r for r in view.get("aliases") or []}
        self.assertTrue(rows["swift"].get("disabled"))
        self.assertFalse(rows["qwen4"].get("disabled"))

    def test_dedup_and_stable_order(self):
        cfg = _cfg(["qwen4", "swift", "flint"], disabled=["swift"])
        self._write(cfg)
        res = AGG.apply_setting("route_disable", {"alias": "flint", "disabled": True})
        self.assertTrue(res.get("ok"), res)
        res2 = AGG.apply_setting("route_disable", {"alias": "swift", "disabled": True})
        self.assertTrue(res2.get("ok"), res2)
        after = yaml.safe_load(self.path.read_text(encoding="utf-8"))
        block = after["delegation"]["backends"]["orchestrate"]
        # swift already present, stays in original position; flint appended
        self.assertEqual(block.get("disabled_aliases"), ["swift", "flint"])


if __name__ == "__main__":
    unittest.main()
