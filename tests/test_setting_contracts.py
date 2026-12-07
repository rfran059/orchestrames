"""The Config tab's edit controls must actually PERSIST, and must not be broken by a name clash.

Two defects this pins, both found by exercising the real handler rather than reading it:

1. `alias_vision` was rejected as "not editable" (the key was missing from the allowlist) and, once
   allowlisted, failed with `AttributeError: 'bool' object has no attribute 'splitlines'` — the
   handler rebound `raw`, which is the config.yaml TEXT later spliced. Every vision toggle failed.
2. `alias_model` only accepted `{aliasName: model}`, while the UI sends `{alias, provider, model}`,
   so the provider/model editor could never save. Both shapes must work now.

ISOLATION: these exercise the WRITE path, which edits the operator's live config.yaml and rotates
backups next to it. Running them against the real profile left persistent changes behind (a channels
edit that never restored swift, a vision toggle that did not restore trust_supports_vision), so every
test here runs against a temporary HERMES_HOME seeded from a fixture.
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

#: A minimal but complete orchestrate block. Deliberately self-contained: the point is to prove the
#: write path, not to depend on whatever the operator's profile happens to contain today.
_FIXTURE_ALIASES = [
    {"name": "qwen4", "provider": "custom:basalt", "model": "qwen4-35b-a3b-256k",
     "context_length": 262144, "channels": 4, "billing": "unmetered",
     "supports_vision": True, "trust_supports_vision": False},
    {"name": "swift", "provider": "custom:basalt", "model": "swift15-nvfp4-lamina-256k",
     "context_length": 262144, "channels": 1, "billing": "unmetered",
     "supports_vision": True, "trust_supports_vision": False},
    {"name": "flint", "provider": "commandcode", "model": "recursive/flint-v1.1:free",
     "context_length": 262144, "billing": "request_cap"},
]


class _TempConfig:
    """A throwaway HERMES_HOME holding one config.yaml for the write path to edit."""

    def __enter__(self) -> Path:
        self._prev_home = os.environ.get("HERMES_HOME")
        self._dir = Path(tempfile.mkdtemp(prefix="orch-cfg-"))
        (self._dir / "config.yaml").write_text(
            yaml.safe_dump({"delegation": {"backends": {"orchestrate": {
                "aliases": copy.deepcopy(_FIXTURE_ALIASES),
            }}}}, sort_keys=False),
            encoding="utf-8",
        )
        os.environ["HERMES_HOME"] = str(self._dir)
        return self._dir / "config.yaml"

    def __exit__(self, *exc: object) -> None:
        if self._prev_home is None:
            os.environ.pop("HERMES_HOME", None)
        else:
            os.environ["HERMES_HOME"] = self._prev_home
        shutil.rmtree(self._dir, ignore_errors=True)


def _alias_row(name: str) -> dict:
    for a in agg.read_settings().get("aliases", []):
        if str(a.get("name")) == name:
            return a
    raise AssertionError(f"alias {name!r} not configured")


class SettingContractTests(unittest.TestCase):
    """Every test here WRITES, so each one gets its own throwaway profile."""

    def setUp(self) -> None:
        self._cfg = _TempConfig()
        self._cfg.__enter__()

    def tearDown(self) -> None:
        self._cfg.__exit__(None, None, None)

    def test_every_advertised_editable_key_is_accepted(self) -> None:
        """Advertising a key the dispatcher rejects is how a control silently does nothing."""
        advertised = set(agg.SETTINGS_WRITE_INTENT.get("editable") or [])
        self.assertTrue(advertised)
        for key in advertised:
            with self.subTest(key=key):
                res = agg.apply_setting(key, None)
                self.assertNotIn("is not editable", str(res.get("error") or ""),
                                 f"{key} is advertised as editable but the dispatcher refuses it")

    def test_vision_toggle_persists_for_a_local_alias(self) -> None:
        """The reported failure: clicking vision on swift said it was not editable.

        Reads `trust_supports_vision` because R23 removed `supports_vision` from the view payload
        (vision is no longer a headline column). Persistence is what this test guards.
        """
        before = _alias_row("swift").get("trust_supports_vision")
        try:
            res = agg.apply_setting("alias_vision", {"swift": not before})
            self.assertTrue(res.get("ok"), f"vision toggle failed: {res.get('error')}")
            self.assertEqual(_alias_row("swift").get("trust_supports_vision"), not before,
                             "the toggle reported success but the value did not persist")
        finally:
            agg.apply_setting("alias_vision", {"swift": before})
        self.assertEqual(_alias_row("swift").get("trust_supports_vision"), before)

    def test_vision_rejects_a_non_boolean_without_writing(self) -> None:
        before = _alias_row("swift").get("trust_supports_vision")
        res = agg.apply_setting("alias_vision", {"swift": "maybe"})
        self.assertFalse(res.get("ok"), "a non-boolean vision value must be refused")
        self.assertEqual(_alias_row("swift").get("trust_supports_vision"), before,
                         "a refused write must not change the value")

    def test_vision_coerces_the_boolean_words_strictly(self) -> None:
        """'false' must mean False: treating it as truthy sends images to a text-only model.

        R23 moved the capability from `supports_vision` to `trust_supports_vision` in the view payload
        (it is no longer a headline per-alias column), so the assertion reads the field that now
        carries the claim. The SAFETY property is unchanged and is the point of the test: the string
        "false" must never become True, because routing uses this claim to decide whether an alias may
        receive images.
        """
        before = _alias_row("swift").get("trust_supports_vision")
        try:
            res = agg.apply_setting("alias_vision", {"swift": "false"})
            self.assertTrue(res.get("ok"), f"string boolean should coerce: {res.get('error')}")
            self.assertIs(_alias_row("swift").get("trust_supports_vision"), False,
                          "the string 'false' must not become True")
        finally:
            agg.apply_setting("alias_vision", {"swift": before})

    def test_the_view_payload_no_longer_carries_vision_as_a_column_but_routing_still_does(self) -> None:
        """R23: drop the headline COLUMN, keep the capability.

        "most models have it natively, we just have routing for it specifically just in case a model
        is called that doesnt have it" — so the view stops tabulating it, but the alias CONFIG must
        keep an authoritative claim or a vision task could be routed to a text-only model.
        """
        row = _alias_row("swift")
        self.assertNotIn("supports_vision", row,
                         "R23 removed vision as a headline per-alias column")
        self.assertIn("trust_supports_vision", row,
                      "the capability must survive as underlying data or routing cannot see it")

        # The config side — what routing actually reads — must still declare it.
        cfg_path = ROOT.parent.parent / "config.yaml"
        if cfg_path.exists():
            text = cfg_path.read_text(encoding="utf-8", errors="replace")
            self.assertIn("supports_vision", text,
                          "the alias config must keep the capability claim that routing reads")

    def test_model_edit_accepts_the_ui_payload_shape(self) -> None:
        """The UI sends {alias, provider, model}; a handler expecting {name: model} never saves."""
        row = _alias_row("flint")
        res = agg.apply_setting("alias_model", {
            "alias": "flint", "provider": row.get("provider"), "model": row.get("model"),
        })
        self.assertTrue(res.get("ok"), f"the UI payload shape was rejected: {res.get('error')}")

    def test_model_edit_still_accepts_the_legacy_shape(self) -> None:
        row = _alias_row("flint")
        res = agg.apply_setting("alias_model", {"flint": row.get("model")})
        self.assertTrue(res.get("ok"), f"the legacy payload shape was rejected: {res.get('error')}")

    def test_channels_are_editable_and_persist(self) -> None:
        """The local rig is no longer uniform: qwen4 serves several parallel tasks, swift one.

        The operator must be able to change that without hand-editing config.yaml (which the agent
        is forbidden from touching), so it belongs in the audited settings path.
        """
        before = _alias_row("qwen4").get("channels")
        try:
            res = agg.apply_setting("alias_channels", {"qwen4": 4, "swift": 1})
            self.assertTrue(res.get("ok"), f"channels edit rejected: {res.get('error')}")
            self.assertEqual(_alias_row("qwen4").get("channels"), 4)
            self.assertEqual(_alias_row("swift").get("channels"), 1,
                             "swift must stay at one parallel task")
        finally:
            agg.apply_setting("alias_channels", {"qwen4": before or 1})

    def test_channels_refuse_impossible_counts(self) -> None:
        """0 means 'serves nothing' and an unbounded number promises capacity that does not exist."""
        before = _alias_row("qwen4").get("channels")
        for bad in (0, -1, 999, "four"):
            with self.subTest(value=bad):
                res = agg.apply_setting("alias_channels", {"qwen4": bad})
                self.assertFalse(res.get("ok"), f"{bad!r} should have been refused")
        self.assertEqual(_alias_row("qwen4").get("channels"), before,
                         "a refused channels write must not change the config")


if __name__ == "__main__":
    unittest.main()
