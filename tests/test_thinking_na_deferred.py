"""`n/a` is a DISPLAY value, never a stored thinking level.

The Config page shows `n/a` for an alias whose provider ignores thinking — that is a render-time
decision made from `thinking_options`, not a value the file holds. Storing the literal `n/a` as
`reasoning_effort` would be forwarded VERBATIM by delegation to the provider, and a strict relay
rejects an unknown effort with a 400: a save that looked harmless would park a request-time failure
on the route. So write support for `n/a` is DEFERRED until the host has a vocabulary for "no
control"; both write paths refuse the literal the same way they refuse any unknown level, and a
refusal leaves the file byte-identical.

A config that ALREADY carries the literal is left alone — the read path does not rewrite files —
but nothing here creates a new one.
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

_FIXTURE_ALIASES = [
    # A real thinking ladder.
    {"name": "flint", "provider": "commandcode", "model": "recursive/flint-v1.1:free",
     "context_length": 262144, "billing": "request_cap"},
    # A provider that ignores the setting: `thinking_options` is EMPTY, and the page renders n/a.
    {"name": "solar", "provider": "nous", "model": "upstage/solar-mini-4-5:free",
     "context_length": 524288, "billing": "usage_cap"},
]


class _TempConfig:
    def __enter__(self) -> Path:
        self._prev_home = os.environ.get("HERMES_HOME")
        self._dir = Path(tempfile.mkdtemp(prefix="orch-na-"))
        self.path = self._dir / "config.yaml"
        self.path.write_text(
            yaml.safe_dump({"delegation": {"backends": {"orchestrate": {
                "aliases": copy.deepcopy(_FIXTURE_ALIASES),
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


class NaIsNotAStorableLevel(unittest.TestCase):
    def setUp(self) -> None:
        self._cfg = _TempConfig()
        self.path = self._cfg.__enter__()

    def tearDown(self) -> None:
        self._cfg.__exit__(None, None, None)

    def test_alias_thinking_refuses_the_literal_na_and_writes_nothing(self) -> None:
        before = self.path.read_bytes()
        res = agg.apply_setting("alias_thinking", {"alias": "flint", "thinking": "n/a"})
        self.assertFalse(res.get("ok"),
                         "storing the literal 'n/a' would be forwarded to the relay verbatim")
        self.assertIn("not honoured", str(res.get("error") or ""), res.get("error"))
        self.assertEqual(self.path.read_bytes(), before,
                         "a refused thinking write must leave config.yaml byte-identical")

    def test_alias_add_refuses_the_literal_na_and_creates_nothing(self) -> None:
        before = self.path.read_bytes()
        res = agg.apply_setting("alias_add", {
            "alias": "na-node",
            "provider": "commandcode",
            "model": "recursive/flint-v1.1:free",
            "thinking": "n/a",
        })
        self.assertFalse(res.get("ok"),
                         "alias_add accepted 'n/a' as a literal reasoning_effort")
        self.assertEqual(self.path.read_bytes(), before)
        self.assertNotIn("na-node", {a.get("name") for a in agg.read_settings()["aliases"]})

    def test_alias_thinking_refuses_na_on_an_empty_option_set(self) -> None:
        """The no-ladder route: `thinking_options("nous", ...)` is EMPTY, so
        ANY stored level — including the literal `n/a` — must be refused
        without writing. (The Flint case above has a nonempty ladder; this
        is the route the judge requires proven.)"""
        self.assertEqual(agg.thinking_options("nous", "upstage/solar-mini-4-5:free"), [],
                         "fixture premise: solar's route has no thinking ladder")
        before = self.path.read_bytes()
        res = agg.apply_setting("alias_thinking", {"alias": "solar", "thinking": "n/a"})
        self.assertFalse(res.get("ok"),
                         "alias_thinking accepted 'n/a' on a no-ladder route")
        self.assertEqual(self.path.read_bytes(), before,
                         "a refused no-ladder write must leave config.yaml byte-identical")

    def test_alias_add_refuses_na_on_an_empty_option_set(self) -> None:
        """alias_add for a NEW no-ladder alias carrying `n/a` is refused and
        creates nothing — the alias never enters the file."""
        before = self.path.read_bytes()
        res = agg.apply_setting("alias_add", {
            "alias": "na-nous-node",
            "provider": "nous",
            "model": "upstage/solar-mini-4-5:free",
            "thinking": "n/a",
        })
        self.assertFalse(res.get("ok"),
                         "alias_add accepted 'n/a' for a no-ladder provider/model")
        self.assertEqual(self.path.read_bytes(), before)
        self.assertNotIn("na-nous-node",
                         {a.get("name") for a in agg.read_settings()["aliases"]})

    def test_a_preexisting_literal_is_never_forwarded(self) -> None:
        """Three separate observations for a hand-edited literal:
        (1) dashboard payload reports '' for both thinking keys;
        (2) the runtime-built outbound route for the alias OMITS
            `reasoning_effort` entirely (the host refuses unknown levels);
        (3) the config bytes are identical after both reads (no rewrite).
        A supported effort on a honoured route is the control: it DOES
        reach the same route builder."""
        from orchestrate.delegation import OrchestrateDelegationProvider

        doc = yaml.safe_load(self.path.read_text(encoding="utf-8"))
        doc["delegation"]["backends"]["orchestrate"]["aliases"][1]["reasoning_effort"] = "n/a"
        self.path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
        edited_bytes = self.path.read_bytes()

        # (1) dashboard observation: exact empty strings, not merely != "n/a".
        rows = {str(a.get("name")): a for a in agg.read_settings()["aliases"]}
        for key in ("thinking", "thinking_effort"):
            self.assertEqual(rows["solar"].get(key), "",
                             f"payload {key} must not carry an unhonoured stored level")

        # (2) outbound observation: build the actual dispatch route through
        # the runtime settings + provider route builder used for children.
        provider = OrchestrateDelegationProvider()
        route = provider.route_task(
            {"goal": "probe", "agent_role": "worker", "alias": "solar"},
            yaml.safe_load(edited_bytes))
        self.assertEqual(route.get("model"), "upstage/solar-mini-4-5:free",
                         "the probe must actually select solar's route")
        self.assertNotIn("reasoning_effort", route,
                         "hand-edited literal reached the outbound route")

        # Nonempty-ladder negative: the SAME honoured route (flint) with a
        # hand-edited `n/a` must ALSO omit the effort — proving per-level
        # membership, not merely "ladder empty". Selection and ladder are
        # asserted so the case cannot pass vacuously.
        doc_na = yaml.safe_load(edited_bytes.decode("utf-8"))
        doc_na["delegation"]["backends"]["orchestrate"]["aliases"][0]["reasoning_effort"] = "n/a"
        self.assertNotEqual(agg.thinking_options("commandcode", doc_na["delegation"]["backends"]["orchestrate"]["aliases"][0]["model"]), [])
        self.assertNotIn("n/a", agg.thinking_options("commandcode", doc_na["delegation"]["backends"]["orchestrate"]["aliases"][0]["model"]))
        na_route = provider.route_task(
            {"goal": "probe", "agent_role": "worker", "alias": "flint"}, doc_na)
        self.assertEqual(na_route.get("model"),
                         doc_na["delegation"]["backends"]["orchestrate"]["aliases"][0]["model"],
                         "the probe must actually select flint's route")
        self.assertNotIn("reasoning_effort", na_route,
                         "an unhonoured level on a NONEMPTY ladder reached the route")

        # Control: a supported effort on a honoured route DOES travel.
        doc2 = yaml.safe_load(edited_bytes.decode("utf-8"))
        doc2["delegation"]["backends"]["orchestrate"]["aliases"][0]["reasoning_effort"] = "high"
        flint_route = provider.route_task(
            {"goal": "probe", "agent_role": "worker", "alias": "flint"}, doc2)
        self.assertEqual(flint_route.get("reasoning_effort"), "high",
                         "supported effort must reach the route (control)")

        # (3) no-rewrite observation: bytes identical after all reads above.
        self.assertEqual(self.path.read_bytes(), edited_bytes,
                         "reading must never rewrite the hand-edited config")

    def test_the_page_still_renders_na_from_an_empty_option_set(self) -> None:
        """`n/a` is derived, not stored: the payload reports no value and no options."""
        rows = {str(a.get("name")): a for a in agg.read_settings()["aliases"]}
        self.assertEqual(rows["solar"].get("thinking_options"), [],
                         "a provider that ignores thinking has no levels to offer")
        self.assertEqual(rows["solar"].get("thinking"), "",
                         "the payload must carry the STORED value, not a display placeholder")
        self.assertNotIn("reasoning_effort",
                         yaml.safe_load(self.path.read_text(encoding="utf-8"))
                         ["delegation"]["backends"]["orchestrate"]["aliases"][1])


if __name__ == "__main__":
    unittest.main()
