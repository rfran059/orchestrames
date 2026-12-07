"""Guards for the tier -> alias rename: no stale references, and old configs still load.

The rename's failure mode is not a crash — it is a SILENT empty result. A reader that asks only for
`aliases` against a config.yaml still saying `tiers` gets an empty list, so the Config tab renders
no models, every role looks dangling, and routing quietly falls back to defaults. Nothing raises.
"""
from __future__ import annotations

import pathlib
import re
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

# Legitimate remaining uses, each an EXACT literal rather than a fuzzy window.
#
# `service_tier` is a provider API field, not our concept. The rest are the OLD key names that the
# migration must be able to spell: a back-compat read that cannot name the key it is reading looks
# like a bug and gets "cleaned up" by the next person.
ALLOWED_LITERALS = {
    "service_tier",
    "tier_requests",
    "tier_requests_day",
    "tier_requests_month",
    # The PRE-RENAME build's own method name, called only from the rollback test that runs HEAD's
    # reader against state we wrote. It is an external API identifier, like `tier_requests`.
    "month_tier_usage",
    # PRE-RENAME store methods, called through a narrow getattr fallback. The fallback is what
    # keeps the quota cap ENFORCED against an older store; without the old spelling to look up,
    # the guard would silently fail open. External API names, like `tier_requests`.
    "reserve_tier_slot",
    "record_tier_dispatch",
    "default_tier",
    "local_offline_tier",
    "offline_role_tiers",
    "role_default_tiers",
    "free_tier_monthly_cap",
    "free_tier_cap_period",
    "free_tier_cap_overflow",
    "free_tier_request_cap",
    "judge_tier",
    "tier_model",
    "tier_vision",
    "tier_assignment",
}

# Files whose whole purpose is the migration, so they must be free to name both spellings.
MIGRATION_FILES = {
    "test_alias_rename.py",
    "test_no_stale_tier_words.py",
    "test_legacy_key_normalization.py",
    # Documents WHICH retired keys the render fixture used to feed and why they are dead. Its prose
    # has to name them, exactly like the two files above.
    "test_render_fixture_keys.py",
}

# Matches `tier`, `tiers`, and identifiers containing it, CASE-INSENSITIVELY.
#
# The earlier pattern matched bare `\btiers?\b` case-SENSITIVELY, so a heading reading "Tier ladder"
# or "TIER ALIASES" sailed straight through — the check reported zero stale references while stale
# ones were on screen. A vocabulary guard that misses the most visible form of the word is worse than
# none: it certifies the thing it failed to look at.
_TIER_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*[Tt][Ii][Ee][Rr][A-Za-z0-9_]*|\b[Tt][Ii][Ee][Rr][Ss]?\b")


class NoStaleTierReferencesTests(unittest.TestCase):
    def _files(self):
        skip = {".git", "__pycache__", "node_modules", "plugin-data"}
        for path in ROOT.rglob("*"):
            if not path.is_file() or path.suffix not in {".py", ".js", ".cjs", ".md", ".yaml", ".yml", ".json"}:
                continue
            if any(part in skip for part in path.parts):
                continue
            yield path

    def test_no_shipped_text_still_says_tier(self) -> None:
        """`tier` and `alias` must mean the same thing to the user and to the code.

        A split vocabulary is how "the Config tab is blank" happens: someone edits the label, someone
        edits the key, and nothing connects them. `service_tier` is exempt because it is a provider
        API field, not our concept.
        """
        offenders: list[str] = []
        for path in self._files():
            if path.name in MIGRATION_FILES:
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            for m in _TIER_RE.finditer(text):
                word = m.group(0)
                low = word.lower()
                if low in {a.lower() for a in ALLOWED_LITERALS}:
                    continue
                start, end = m.span()
                line_start = text.rfind("\n", 0, start) + 1
                line = text[line_start: text.find("\n", end) if text.find("\n", end) != -1 else len(text)]
                # A bare `tier`/`tiers` is legitimate ONLY as a QUOTED literal naming the old key —
                # `block.get("tiers")`, `ev.get("tier")`, a docstring saying `tiers` — because that
                # is the migration naming what it migrates. Prose that merely says the word ("the
                # Tier ladder", "tier is really an alias") is stale and must be caught: that is the
                # user-visible vocabulary this rename exists to fix.
                if low in {"tier", "tiers"} and (f'"{word}"' in line or f"'{word}'" in line
                                                 or f"`{word}`" in line):
                    continue
                # `tier->alias` is the rename ITSELF, an unambiguous notation that cannot be read as
                # a live concept. Migration comments need to be able to name the change they make.
                if "tier->alias" in line:
                    continue
                rel = path.relative_to(ROOT)
                offenders.append(f"{rel}:{text[: start].count(chr(10)) + 1} {word!r}")
        self.assertEqual(offenders[:25], [], f"{len(offenders)} stale 'tier' references remain")

    def test_the_vocabulary_guard_catches_case_variants(self) -> None:
        """A guard that only catches lowercase is a guard that misses headings.

        The first version of this check matched `\\btiers?\\b` case-SENSITIVELY while identifiers were
        matched case-insensitively, so a heading reading "Tier ladder" reported clean. That is the
        most visible form of the word, so the check was certifying the thing it failed to look at.
        """
        for variant in ("The Tier ladder", "TIER ALIASES", "Tier", "TIERS"):
            with self.subTest(variant=variant):
                self.assertTrue(_TIER_RE.search(variant),
                                f"the guard does not even match {variant!r}")

    def test_prose_mentioning_tier_is_caught_but_a_quoted_key_is_not(self) -> None:
        """Prose is stale; a quoted literal is the migration naming what it migrates."""
        def is_flagged(line: str) -> bool:
            for m in _TIER_RE.finditer(line):
                word, low = m.group(0), m.group(0).lower()
                if low in {a.lower() for a in ALLOWED_LITERALS}:
                    continue
                if low in {"tier", "tiers"} and (f'"{word}"' in line or f"'{word}'" in line
                                                 or f"`{word}`" in line):
                    continue
                if "tier->alias" in line:
                    continue
                return True
            return False

        self.assertTrue(is_flagged("# Model tier ladder"), "prose must be flagged")
        self.assertTrue(is_flagged("the tiers are stored here"), "prose must be flagged")
        self.assertFalse(is_flagged('    legacy = block.get("tiers")'),
                         "a quoted legacy key must be allowed")
        self.assertFalse(is_flagged("    # BACK-COMPAT: `tiers` is what old configs use"),
                         "a backticked legacy key must be allowed")
        self.assertFalse(is_flagged("    # before the tier->alias rename"),
                         "the rename notation must be allowed")
        self.assertFalse(is_flagged('    """Read an event\'s alias, accepting `tier`."""'),
                         "a docstring naming the old field must be allowed")

    def test_a_legacy_tiers_config_still_loads_its_aliases(self) -> None:
        """The silent-empty-result case: a pre-rename config must produce aliases, not nothing.

        `load_settings` accepts the orchestrate BLOCK (or a full config with it nested), not a path.
        Passing a path string fell through to the "treat any mapping as the block" branch and the
        test silently measured the defaults instead — the same shape of mistake this file guards.
        """
        from orchestrate.settings import load_settings

        block = {
            "default_alias": "qwen4",
            # The OLD key name, exactly as an un-migrated config.yaml has it.
            "tiers": [
                {"name": "qwen4", "provider": "custom:basalt", "model": "qwen4-35b-a3b-256k",
                 "context_length": 262144, "supports_vision": True, "billing": "unmetered"},
                {"name": "flint", "provider": "commandcode", "model": "recursive/flint-v1.1:free",
                 "context_length": 262144, "supports_vision": False, "billing": "request_cap"},
            ],
        }
        s = load_settings(block)
        self.assertEqual([a.get("name") for a in s.aliases], ["qwen4", "flint"],
                         "a legacy `tiers:` config loaded zero (or default) aliases")

    def test_the_renamed_config_and_the_legacy_config_agree(self) -> None:
        """Both spellings must produce the SAME model ladder, or the rename changed behaviour."""
        from orchestrate.settings import load_settings

        ladder = [
            {"name": "qwen4", "provider": "custom:basalt", "model": "qwen4-35b-a3b-256k",
             "context_length": 262144, "supports_vision": True, "billing": "unmetered"},
            {"name": "beam", "provider": "commandcode", "model": "reflection/beam-contributor:free",
             "context_length": 1000000, "supports_vision": False, "billing": "request_cap"},
        ]
        new = load_settings({"default_alias": "qwen4", "aliases": ladder})
        old = load_settings({"default_alias": "qwen4", "tiers": ladder})
        self.assertEqual([a.get("name") for a in new.aliases], ["qwen4", "beam"])
        self.assertEqual([a.get("name") for a in old.aliases],
                         [a.get("name") for a in new.aliases],
                         "the legacy key produced a different ladder than the new one")
        self.assertEqual(old.default_alias, new.default_alias)


if __name__ == "__main__":
    unittest.main()
