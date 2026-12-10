"""Legacy (pre-rename) config keys must load with the same behaviour as the new spellings.

The tier->alias rename renamed config keys (``tiers`` -> ``aliases``,
``default_tier`` -> ``default_alias``, ...). A config.yaml written before the rename
still says the old names; the loader must rewrite them onto the new names BEFORE
defaults are applied, so an untouched legacy file keeps its routes, role maps,
cap overrides and overflow policy instead of silently reverting to defaults.

These tests build a WHOLE legacy block (old key names only) and assert it loads
exactly the same settings as the equivalent block using the new key names.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

from orchestrate.settings import load_settings  # noqa: E402

# ---------------------------------------------------------------------------
# Shared fixture values (identical in the legacy and the new spelling blocks).
# ---------------------------------------------------------------------------

ALIAS_ROWS = [
    {
        "name": "qwen4",
        "provider": "custom:basalt",
        "model": "qwen4-35b-a256k",
        "base_url": "http://127.0.0.1:8081/v1",
        "context_length": 262144,
        "supports_vision": True,
        "billing": "unmetered",
    },
    {
        "name": "flint",
        "provider": "commandcode",
        "model": "recursive/flint-v1.1:free",
        "context_length": 262144,
        "supports_vision": False,
        "billing": "request_cap",
    },
]

OFFLINE_ROLE_MAP = {
    "scout": "flint",
    "worker": "flint",
    "coder": "flint",
    "specialist": "beam",
    "reviewer": "beam",
    "thinker": "beam",
}

ROLE_DEFAULT_MAP = {
    "scout": "swift",
    "worker": "swift",
    "coder": "swift",
    "specialist": "deepseek",
    "reviewer": "deepseek",
    "thinker": "beam",
}

# Every renamed key, with a value that differs from the plugin default so a key
# that is dropped or replaced by a default shows up in the comparison.
LEGACY_BLOCK = {
    "default_tier": "beam",
    "tiers": [dict(r) for r in ALIAS_ROWS],
    "local_offline_tier": "flint",
    "offline_role_tiers": dict(OFFLINE_ROLE_MAP),
    "role_default_tiers": dict(ROLE_DEFAULT_MAP),
    "free_tier_monthly_cap": {"flint": 250, "beam": 0},
    "free_tier_cap_period": {"flint": "month", "beam": "day"},
    # Explicit refusal: the free aliases must NEVER overflow to a paid model.
    "free_tier_cap_overflow": "",
    # Superseded by free_alias_monthly_cap, but still a renamed key.
    "free_tier_request_cap": 1000,
}

NEW_BLOCK = {
    "default_alias": "beam",
    "aliases": [dict(r) for r in ALIAS_ROWS],
    "local_offline_alias": "flint",
    "offline_role_aliases": dict(OFFLINE_ROLE_MAP),
    "role_default_aliases": dict(ROLE_DEFAULT_MAP),
    "free_alias_monthly_cap": {"flint": 250, "beam": 0},
    "free_alias_cap_period": {"flint": "month", "beam": "day"},
    "free_alias_cap_overflow": "",
    "free_alias_request_cap": 1000,
}

# (old key, new key, legacy-only block, new-only block)
RENAMED_CASES = [
    ("tiers", "aliases", {"tiers": [dict(r) for r in ALIAS_ROWS]}, {"aliases": [dict(r) for r in ALIAS_ROWS]}),
    ("default_tier", "default_alias", {"default_tier": "beam"}, {"default_alias": "beam"}),
    # RETIRED pair, not a rename: the old escalation numbers fold onto the ONE per-category knob.
    ("escalation", "failure_thresholds",
     {"escalation": {"local_fail_threshold": 3}},
     {"failure_thresholds": {"local": 3}}),
    ("offline_role_tiers", "offline_role_aliases", {"offline_role_tiers": dict(OFFLINE_ROLE_MAP)}, {"offline_role_aliases": dict(OFFLINE_ROLE_MAP)}),
    ("role_default_tiers", "role_default_aliases", {"role_default_tiers": dict(ROLE_DEFAULT_MAP)}, {"role_default_aliases": dict(ROLE_DEFAULT_MAP)}),
    ("free_tier_monthly_cap", "free_alias_monthly_cap", {"free_tier_monthly_cap": {"flint": 250}}, {"free_alias_monthly_cap": {"flint": 250}}),
    ("free_tier_cap_period", "free_alias_cap_period", {"free_tier_cap_period": {"flint": "month"}}, {"free_alias_cap_period": {"flint": "month"}}),
    ("free_tier_cap_overflow", "free_alias_cap_overflow", {"free_tier_cap_overflow": "beam"}, {"free_alias_cap_overflow": "beam"}),
    ("free_tier_request_cap", "free_alias_request_cap", {"free_tier_request_cap": 5}, {"free_alias_request_cap": 5}),
]


class LegacyKeyNormalizationTests(unittest.TestCase):
    # -- step 1: a wholly legacy block must equal the new-spelling block ----

    def test_a_wholly_legacy_block_loads_the_same_settings_as_the_new_block(self) -> None:
        """Every old key name in LEGACY_BLOCK, and every new key name in NEW_BLOCK,
        must produce the same loaded settings."""
        legacy = load_settings(LEGACY_BLOCK)
        new = load_settings(NEW_BLOCK)
        self.assertEqual(legacy, new,
                         "a legacy config block loaded different settings than the new spelling")

    def test_a_wholly_legacy_block_loads_its_configured_values(self) -> None:
        """The comparison above is non-vacuous: the legacy values must differ from
        the plugin defaults (which is what a dropped key would produce)."""
        s = load_settings(LEGACY_BLOCK)
        self.assertEqual(s.default_alias, "beam")
        # `local_offline_alias` no longer exists: the chain's later hops carry the fallback.
        self.assertFalse(hasattr(s, "local_offline_alias"))
        self.assertEqual(s.offline_role_aliases, OFFLINE_ROLE_MAP)
        self.assertEqual(s.role_default_aliases, ROLE_DEFAULT_MAP)
        self.assertEqual(s.free_alias_monthly_cap["flint"], 250)
        self.assertEqual(s.free_alias_monthly_cap["beam"], 0)
        self.assertEqual(s.free_alias_cap_period["flint"], "month")
        self.assertEqual(s.free_alias_cap_period["beam"], "day")
        # Explicit refusal: "" means "refuse, never overflow to a paid model".
        self.assertEqual(s.free_alias_cap_overflow, "")
        self.assertEqual([a["name"] for a in s.aliases], [r["name"] for r in ALIAS_ROWS])

    def test_every_renamed_key_maps_old_to_new(self) -> None:
        for old, new, old_block, new_block in RENAMED_CASES:
            with self.subTest(old=old, new=new):
                self.assertEqual(load_settings(old_block), load_settings(new_block),
                                 f"the legacy key {old!r} must load like {new!r}")

    # -- step 3: falsy values are real values, not missing values -----------

    def test_an_explicit_empty_overflow_refusal_is_not_replaced_by_the_default(self) -> None:
        """`free_tier_cap_overflow: ""` says "refuse, never overflow". It must survive,
        not fall back to the default overflow target (a paid model)."""
        legacy = load_settings({"free_tier_cap_overflow": ""})
        new = load_settings({"free_alias_cap_overflow": ""})
        self.assertEqual(legacy, new)
        self.assertEqual(legacy.free_alias_cap_overflow, "",
                         "an explicit empty refusal was replaced by the default overflow")

    def test_a_none_overflow_value_is_not_treated_as_missing(self) -> None:
        legacy = load_settings({"free_tier_cap_overflow": None})
        new = load_settings({"free_alias_cap_overflow": None})
        self.assertEqual(legacy, new)
        self.assertEqual(legacy.free_alias_cap_overflow, "")

    def test_a_configured_cap_of_zero_stays_zero(self) -> None:
        legacy = load_settings({"free_tier_monthly_cap": {"flint": 0}})
        new = load_settings({"free_alias_monthly_cap": {"flint": 0}})
        self.assertEqual(legacy, new)
        self.assertEqual(legacy.free_alias_monthly_cap["flint"], 0,
                         "a configured cap of 0 must stay 0, not become the default cap")

    # -- step 4: a mixed config, new keys win ------------------------------

    def test_a_mixed_config_honours_both_spellings_with_new_keys_winning(self) -> None:
        from orchestrate.settings import normalize_legacy_keys

        block = {
            "default_alias": "beam",          # new spelling wins
            "default_tier": "qwen4",         # legacy spelling loses
            "aliases": [dict(r) for r in ALIAS_ROWS],
            "tiers": [{"name": "flint"}],   # legacy list loses
            "local_offline_alias": "flint",
            "local_offline_tier": "solar",   # legacy loses
            "free_alias_cap_overflow": "",    # new spelling: refuse
            "free_tier_cap_overflow": "deepseek",  # legacy loses
        }
        out = normalize_legacy_keys(block)
        self.assertEqual(out["default_alias"], "beam")
        self.assertEqual(out["aliases"], [dict(r) for r in ALIAS_ROWS])
        self.assertEqual(out["free_alias_cap_overflow"], "")
        for old in ("default_tier", "tiers", "local_offline_tier", "free_tier_cap_overflow",
                    "local_offline_alias"):
            self.assertNotIn(old, out, f"the legacy key {old!r} must be dropped")
        s = load_settings(block)
        self.assertEqual(s.default_alias, "beam")
        self.assertFalse(hasattr(s, "local_offline_alias"))
        self.assertEqual(s.free_alias_cap_overflow, "")

    # -- step 5: service_tier is not one of our keys -----------------------

    def test_service_tier_is_not_a_renamed_key(self) -> None:
        from orchestrate.settings import LEGACY_KEY_RENAMES, normalize_legacy_keys

        self.assertNotIn("service_tier", LEGACY_KEY_RENAMES,
                         "service_tier is a provider API field, not a renamed config key")
        self.assertNotIn("service_tier", set(LEGACY_KEY_RENAMES.values()))
        block = {"service_tier": "flint", "default_tier": "beam"}
        out = normalize_legacy_keys(block)
        self.assertIn("service_tier", out, "service_tier must be left untouched")
        self.assertEqual(out["default_alias"], "beam")

    # -- the normalization layer itself ------------------------------------

    def test_normalize_legacy_keys_rewrites_every_legacy_key(self) -> None:
        from orchestrate.settings import LEGACY_KEY_RENAMES, normalize_legacy_keys

        out = normalize_legacy_keys(LEGACY_BLOCK)
        for old in LEGACY_KEY_RENAMES:
            self.assertNotIn(old, out, f"the legacy key {old!r} must be rewritten away")
        self.assertEqual(out["aliases"], [dict(r) for r in ALIAS_ROWS])
        self.assertEqual(out["default_alias"], "beam")
        for retired in ("local_offline_tier", "local_offline_alias"):
            self.assertNotIn(retired, out, f"{retired!r} was removed from the Config surface")
        self.assertEqual(out["offline_role_aliases"], OFFLINE_ROLE_MAP)
        self.assertEqual(out["role_default_aliases"], ROLE_DEFAULT_MAP)
        self.assertEqual(out["free_alias_monthly_cap"], {"flint": 250, "beam": 0})
        self.assertEqual(out["free_alias_cap_period"], {"flint": "month", "beam": "day"})
        self.assertEqual(out["free_alias_cap_overflow"], "")
        self.assertEqual(out["free_alias_request_cap"], 1000)

    def test_normalize_keeps_explicit_falsy_values(self) -> None:
        from orchestrate.settings import normalize_legacy_keys

        block = {"default_tier": "", "free_tier_cap_overflow": "", "free_tier_monthly_cap": {"flint": 0}}
        out = normalize_legacy_keys(block)
        # A falsy value is not a missing value: the rewritten key is present.
        self.assertIn("default_alias", out)
        self.assertEqual(out["default_alias"], "")
        self.assertIn("free_alias_cap_overflow", out)
        self.assertEqual(out["free_alias_cap_overflow"], "")
        self.assertEqual(out["free_alias_monthly_cap"], {"flint": 0})


if __name__ == "__main__":
    unittest.main()
