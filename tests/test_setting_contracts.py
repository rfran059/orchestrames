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

    def test_judge_alias_accepts_configured_aliases_and_the_builtin_judge(self) -> None:
        """The judge may name any configured alias, plus the built-in single-shot entry.

        `sol` is intentionally absent from the fixture's `aliases` list: it is not dispatchable, so
        it is not in the file's table, but it is still a legal judge. An unknown name must be
        refused and must name what IS available.
        """
        ok = agg.apply_setting("judge_alias", "qwen4")
        self.assertTrue(ok.get("ok"), f"configured alias refused: {ok.get('error')}")
        self.assertEqual(agg.read_settings().get("judge_alias"), "qwen4")

        builtin = agg.apply_setting("judge_alias", "sol")
        self.assertTrue(builtin.get("ok"), f"built-in judge alias refused: {builtin.get('error')}")

        bad = agg.apply_setting("judge_alias", "ghost")
        self.assertFalse(bad.get("ok"), "an unknown judge alias must be refused")
        self.assertIn("unknown judge alias", str(bad.get("error")))
        self.assertIn("qwen4", str(bad.get("error")), "the refusal must name the available aliases")

    def test_every_alias_the_payload_shows_is_writable(self) -> None:
        """The page and the validator must agree on which aliases exist.

        The live defect: the payload exposed `sol`, but every validator compared against only the
        config's own entries, so editing the judge failed with `unknown alias 'sol'`. This iterates
        the payload's OWN alias names and exercises cap, model, billing and thinking writes. A name
        may be refused for a real reason (e.g. a provider that ignores thinking) but never as
        unknown while the page is showing it.
        """
        view = agg.read_settings()
        rows = {r["name"]: r for r in view.get("aliases") or []}
        self.assertIn("sol", rows, "a fresh config must still expose the shipped judge alias")
        for name, row in rows.items():
            with self.subTest(alias=name):
                writes = [
                    ("free_alias_monthly_cap", {name: 5}),
                    ("alias_model", {"alias": name,
                                     "provider": row.get("provider") or "",
                                     "model": row.get("model") or ""}),
                    ("alias_billing", {"alias": name, "billing": row.get("billing") or "metered"}),
                ]
                opts = row.get("thinking_options") or []
                writes.append(("alias_thinking", {"alias": name,
                                                  "thinking": row.get("thinking") or (opts[0] if opts else "")}))
                for key, value in writes:
                    res = agg.apply_setting(key, value)
                    self.assertNotIn(
                        "unknown alias", str(res.get("error") or ""),
                        f"{key} refused {name!r} as unknown even though the payload exposes it: {res}")
                self.assertIn(name, [r["name"] for r in agg.read_settings()["aliases"]])

    def test_the_judge_is_seeded_and_fully_writable_like_any_alias(self) -> None:
        """The reported defect: the `sol` row looked editable but no write could reach it.

        It used to be a hardcoded row APPENDED to the payload, with no alias record in config, so
        every edit was written nowhere and the page re-rendered the constant. The first write must
        seed a real entry, and that entry must then carry model, provider, billing and thinking —
        and the judge route must resolve the edited values, not a second synthetic row.
        """
        res = agg.apply_setting("alias_model", {
            "alias": "sol", "provider": "commandcode",
            "model": "deepseek/deepseek-v4.1-flash",
        })
        self.assertTrue(res.get("ok"), f"judge model edit refused: {res.get('error')}")
        view = agg.read_settings()
        rows = [r for r in view["aliases"] if r["name"] == "sol"]
        self.assertEqual(len(rows), 1, "the judge must be ONE real alias row, not a synthetic copy")
        self.assertEqual(rows[0]["provider"], "commandcode")
        self.assertEqual(rows[0]["model"], "deepseek/deepseek-v4.1-flash")

        from orchestrate.settings import load_settings
        raw = yaml.safe_load(agg._config_path().read_text(encoding="utf-8"))
        route = load_settings(raw).judge_route()
        self.assertEqual((route["provider"], route["model"]),
                         ("commandcode", "deepseek/deepseek-v4.1-flash"),
                         "the judge route still resolves the shipped model, not the edited one")

        billing = agg.apply_setting("alias_billing", {"alias": "sol", "billing": "metered"})
        self.assertTrue(billing.get("ok"), f"judge billing edit refused: {billing.get('error')}")
        thinking = agg.apply_setting("alias_thinking", {"alias": "sol", "thinking": "high"})
        self.assertTrue(thinking.get("ok"), f"judge thinking edit refused: {thinking.get('error')}")
        row = next(r for r in agg.read_settings()["aliases"] if r["name"] == "sol")
        self.assertEqual(row["billing"], "metered")
        self.assertEqual(row["reasoning_effort"], "high")

        vision = agg.apply_setting("alias_vision", {"alias": "sol", "vision": True})
        self.assertTrue(vision.get("ok"), f"judge vision edit refused: {vision.get('error')}")
        row = next(r for r in agg.read_settings()["aliases"] if r["name"] == "sol")
        self.assertTrue(row["trust_supports_vision"])

    def test_the_judge_role_survives_deleting_sol_and_pointing_at_another_alias(self) -> None:
        """The ROLE is special, never the name. Replacing the judge must leave no code path behind."""
        self.assertTrue(agg.apply_setting("alias_model", {
            "alias": "sol", "provider": "commandcode",
            "model": "deepseek/deepseek-v4.1-flash",
        }).get("ok"))
        self.assertTrue(agg.apply_setting("alias_add", {
            "alias": "my-judge", "provider": "commandcode",
            "model": "deepseek/deepseek-v4.1-flash", "billing": "metered",
        }).get("ok"))
        self.assertTrue(agg.apply_setting("judge_alias", "my-judge").get("ok"))
        # The new judge must occupy the `main` rung before Sol is removed: every rung keeps at
        # least one alias, and Sol is a real route now.
        designated = agg.apply_setting("alias_category",
                                       {"alias": "my-judge", "category": "main"})
        self.assertTrue(designated.get("ok"), f"designating the new judge refused: {designated}")
        removed = agg.apply_setting("alias_remove", {"alias": "sol"})
        self.assertTrue(removed.get("ok"), f"deleting the replaced judge was refused: {removed}")

        view = agg.read_settings()
        names = [r["name"] for r in view["aliases"]]
        self.assertNotIn("sol", names, "the default judge must not be re-seeded after it is deleted")
        self.assertIn("my-judge", names)
        self.assertEqual(view["judge_alias"], "my-judge")

        from orchestrate.settings import load_settings
        raw = yaml.safe_load(agg._config_path().read_text(encoding="utf-8"))
        route = load_settings(raw).judge_route()
        self.assertEqual(route["name"], "my-judge")
        self.assertEqual(route["model"], "deepseek/deepseek-v4.1-flash")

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
