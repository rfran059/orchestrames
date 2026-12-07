"""A partial dashboard save must not discard the overrides it did not mention.

Sol flagged this three times as severity A, and it is invisible until an operator notices a cap they
set months ago quietly reverted.

Mechanism: the runtime prefers `free_alias_monthly_cap` WHOLESALE over the legacy
`free_tier_monthly_cap`. A one-alias edit built the new map from nothing, so the file ended up with
`free_alias_monthly_cap: {flint: 900}` and the untouched `free_tier_monthly_cap: {flint: 1000, beam: 25}`
- and the runtime, seeing the NEW key present, ignored the old map entirely. Beam's 25 became 1000.

These tests drive the real `apply_setting` write path against a throwaway config file, so they exercise
what the Config panel actually does rather than a helper's internals.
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


def legacy_config() -> dict:
    """A config written before the tier->alias rename, with a deliberate non-default override."""
    return {
        "delegation": {
            "backends": {
                "orchestrate": {
                    "tiers": [
                        {"name": "flint", "provider": "commandcode",
                         "model": "recursive/flint-v1.1:free"},
                        {"name": "beam", "provider": "commandcode",
                         "model": "reflection/beam-contributor:free"},
                    ],
                    "free_tier_monthly_cap": {"flint": 1000, "beam": 25},
                    "role_default_tiers": {"scout": "flint", "thinker": "beam"},
                }
            }
        }
    }


def block_of(cfg: dict) -> dict:
    return cfg["delegation"]["backends"]["orchestrate"]


class PartialSavePreservesLegacyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="partial-"))
        self.path = self.tmp / "config.yaml"
        self._real = AGG._config_path
        AGG._config_path = lambda: self.path  # type: ignore[assignment]

    def tearDown(self) -> None:
        AGG._config_path = self._real  # type: ignore[assignment]

    def _save(self, cfg: dict, key: str, value: dict) -> dict:
        self.path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
        res = AGG.apply_setting(key, value)
        written = yaml.safe_load(self.path.read_text(encoding="utf-8"))
        return {"result": res, "block": block_of(written)}

    def test_editing_one_cap_keeps_the_other_alias_override(self) -> None:
        out = self._save(legacy_config(), "free_alias_monthly_cap", {"flint": 900})
        self.assertTrue(out["result"].get("ok"), out["result"])
        caps = out["block"].get("free_alias_monthly_cap") or {}
        self.assertEqual(caps.get("flint"), 900, "the edited cap did not land")
        self.assertEqual(
            caps.get("beam"), 25,
            "a partial save dropped Beam's legacy 25 cap; the runtime prefers the new key wholesale, "
            "so that override silently reverted to the default",
        )

    def test_a_newer_explicit_value_is_not_overwritten_by_legacy(self) -> None:
        cfg = legacy_config()
        block_of(cfg)["free_alias_monthly_cap"] = {"beam": 500}
        out = self._save(cfg, "free_alias_monthly_cap", {"flint": 900})
        caps = out["block"]["free_alias_monthly_cap"]
        self.assertEqual(caps.get("beam"), 500, "the newer explicit value lost to the legacy one")
        self.assertEqual(caps.get("flint"), 900)

    def test_editing_one_role_keeps_the_other_role_overrides(self) -> None:
        # The Config panel edits role mappings through `alias_assignment`, not the role-map key.
        out = self._save(legacy_config(), "alias_assignment", {"scout": "beam"})
        self.assertTrue(out["result"].get("ok"), out["result"])
        roles = (out["block"].get("role_default_aliases")
                 or out["block"].get("role_default_tiers") or {})
        self.assertEqual(roles.get("scout"), "beam", "the edited role did not land")
        self.assertEqual(roles.get("thinker"), "beam",
                         "a partial role save dropped an untouched legacy role override")

    def test_editing_one_role_keeps_the_other_OFFLINE_overrides(self) -> None:
        """The offline map shadows the same way as the online one."""
        cfg = legacy_config()
        cfg["delegation"]["backends"]["orchestrate"]["tiers"].append(
            {"name": "deepseek", "provider": "commandcode",
             "model": "deepseek/deepseek-v4.1-flash"}
        )
        block_of(cfg)["offline_role_tiers"] = {"scout": "flint", "thinker": "flint"}
        out = self._save(cfg, "alias_assignment",
                         {"coder": {"primary": "flint", "offline": "deepseek"}})
        self.assertTrue(out["result"].get("ok"), out["result"])
        offline = out["block"].get("offline_role_aliases") or {}
        self.assertEqual(offline.get("coder"), "deepseek")
        self.assertEqual(
            offline.get("thinker"), "flint",
            "saving one role's offline fallback dropped an untouched role's offline override",
        )

    def test_reading_a_legacy_config_shows_the_real_role_overrides(self) -> None:
        """A read that falls back to DEFAULTS makes the next save write those defaults over reality."""
        cfg = legacy_config()
        block_of(cfg)["offline_role_tiers"] = {"thinker": "flint"}
        self.path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
        real_raw = AGG._load_raw_config
        AGG._load_raw_config = lambda: yaml.safe_load(  # type: ignore[assignment]
            self.path.read_text(encoding="utf-8")) or {}
        try:
            view = AGG.read_settings()
        finally:
            AGG._load_raw_config = real_raw  # type: ignore[assignment]
        online = view.get("role_default_aliases") or {}
        self.assertEqual(online.get("scout"), "flint",
                         "the Config view showed a built-in default instead of the legacy override")
        offline = view.get("offline_role_aliases") or {}
        self.assertEqual(offline.get("thinker"), "flint",
                         "the Config view ignored the legacy OFFLINE override, so the next save would "
                         "send a default back and overwrite it")

    def test_explicit_zero_survives(self) -> None:
        """0 means unlimited and is a deliberate setting, not an absent one."""
        cfg = legacy_config()
        block_of(cfg)["free_tier_monthly_cap"] = {"flint": 0, "beam": 25}
        out = self._save(cfg, "free_alias_monthly_cap", {"beam": 300})
        caps = out["block"]["free_alias_monthly_cap"]
        self.assertEqual(caps.get("flint"), 0, "the explicit 0 (unlimited) was lost")
        self.assertEqual(caps.get("beam"), 300)


if __name__ == "__main__":
    unittest.main()
