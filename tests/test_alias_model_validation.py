"""Changing a local alias model must be verified against the ENDPOINT, not the browser.

Reported defect (operator, verbatim): *"i tried editing the routing alias from qwen4-35b-a3b-512k
to qwen4-35b-a3b which is what basalt is currently serving ... and it says it cant do it and
throws an error."*

Root cause: `apply_setting('alias_model', ...)` validated local ids against the list the BROWSER
posted, and `read_settings()` never exposed `served_models`. The Config view therefore posted
`[]` on every save, and the handler refused EVERY local model edit with "Cannot verify ... Basalt's
model list is unavailable". The UI was unusable exactly when the operator was correcting a stale id.

The contract these tests pin:

a. a genuinely-served id is ACCEPTED when the probe works;
b. a not-served id is REFUSED with the served list AND a nearest-match suggestion
   (`qwen4-35b-a3b-512k` -> `qwen4-35b-a3b`), because the suffixed value is the stale one;
c. when the probe fails and nothing is posted the edit is ACCEPTED with a WARNING. Deliberate
   decision, documented in `_aggregate._served_models_from_endpoint` and here: refusing makes the
   UI unusable while the rig is restarting, and an unverifiable id is no worse than the stale id
   already in the file. It is never silent — the response says it could not verify;
d. `read_settings()` exposes `served_models`, so the UI stops posting an empty list;
e. the LIVE probe wins over the posted list when the two disagree;
f. a non-local alias is NEVER validated against Basalt's list.

ISOLATION: these exercise the write path, which edits config.yaml and rotates backups beside it.
Every test runs against a temporary HERMES_HOME, and the endpoint is stubbed at the ONE seam the
plugin already uses (`settings.served_catalogue_from_url`, behind `settings._catalogue` and its
short TTL caches) — no second HTTP client, no network.
"""
from __future__ import annotations

import os
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

from orchestrate import settings as _S  # noqa: E402
from orchestrate.dashboard import _aggregate as agg  # noqa: E402

#: The rig's live catalogue, as measured. `qwen4-35b-a3b` is what Basalt serves; `-512k` is the
#: invented suffix that sat in config and made every local edit look wrong.
SERVED = ["qwen3.8-fn-nvfp4-dq6_k", "qwen4-35b-a3b", "swift15-iq3_xxs-np8-65k",
          "swift15-nvfp4-lamina"]
#: A url nothing listens on for the *deliberate-failure* tests. Kept distinct from the healthy url
#: so the plugin's per-url caches cannot leak an answer from one case into the other.
TEST_URL = "http://127.0.0.1:8099/v1/models"

_FIXTURE_ALIASES = [
    # The operator's stale state: an invented `-512k` suffix on a rig that serves the bare id.
    {"name": "qwen4", "provider": "custom:basalt", "model": "qwen4-35b-a3b-512k",
     "health_url": TEST_URL, "base_url": "http://127.0.0.1:8099/v1", "context_length": 524288,
     "channels": 4, "billing": "unmetered", "supports_vision": True,
     "trust_supports_vision": True, "api_key": "no-key-required", "description": "local fast"},
    {"name": "swift", "provider": "custom:basalt", "model": "swift15-nvfp4-lamina-256k",
     "health_url": TEST_URL, "base_url": "http://127.0.0.1:8099/v1", "context_length": 262144,
     "channels": 1, "billing": "unmetered", "supports_vision": True,
     "trust_supports_vision": True},
    {"name": "flint", "provider": "commandcode", "model": "recursive/flint-v1.1:free",
     "context_length": 262144, "billing": "request_cap"},
    {"name": "deepseek", "provider": "commandcode", "model": "deepseek/deepseek-v4.1-flash",
     "context_length": 1000000, "billing": "metered", "paid": True},
    {"name": "beam", "provider": "commandcode", "model": "reflection/beam-contributor:free",
     "context_length": 1000000, "billing": "request_cap"},
]


class _TempConfig:
    """A throwaway HERMES_HOME holding one config.yaml for the write path to edit."""

    def __enter__(self) -> Path:
        self._prev_home = os.environ.get("HERMES_HOME")
        self._dir = Path(tempfile.mkdtemp(prefix="orch-alias-"))
        path = self._dir / "config.yaml"
        path.write_text(
            yaml.safe_dump({"delegation": {"backends": {"orchestrate": {
                "default_alias": "qwen4",
                "pass_context_length_in_route": False,
                "aliases": [dict(a) for a in _FIXTURE_ALIASES],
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


def _models(path: Path) -> dict[str, str]:
    block = yaml.safe_load(path.read_text(encoding="utf-8"))
    rows = block["delegation"]["backends"]["orchestrate"]["aliases"]
    return {str(r["name"]): str(r["model"]) for r in rows}


class _Probe:
    """Stub for the endpoint read at the seam the plugin already uses, plus cache hygiene.

    The probe is `settings.served_catalogue_from_url`, reached through `settings._catalogue`, which
    is what makes this test prove REUSE: the handler must go through the cached catalogue rather
    than its own socket code.
    """

    def __init__(self, ids: list[str] | None) -> None:
        self.ids = [] if ids is None else list(ids)
        self.calls = 0

    def catalogue(self, url: str, timeout_s: float = 1.5):  # noqa: ANN201
        self.calls += 1
        if self.ids:
            return list(self.ids), {m: 262144 for m in self.ids}
        return [], {}

    def props(self, url: str, timeout_s: float = 0.75):  # noqa: ANN201
        if self.ids:
            return {"model_alias": self.ids[0], "n_ctx": 262144, "total_slots": 1}
        return {}

    def __enter__(self) -> "_Probe":
        self._real_cat = _S.served_catalogue_from_url
        self._real_props = _S.served_props_from_url
        _S.served_catalogue_from_url = self.catalogue
        _S.served_props_from_url = self.props
        self.clear()
        return self

    def __exit__(self, *exc: object) -> None:
        _S.served_catalogue_from_url = self._real_cat
        _S.served_props_from_url = self._real_props
        self.clear()

    @staticmethod
    def clear() -> None:
        for cache in (_S._CATALOGUE_CACHE, _S._PROPS_CACHE):
            cache.clear()
        for miss in (_S._CATALOGUE_MISS, _S._PROPS_MISS):
            miss.clear()


class AliasModelValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._cfg = _TempConfig()
        self.cfg = self._cfg.__enter__()

    def tearDown(self) -> None:
        self._cfg.__exit__(None, None, None)
        _Probe.clear()

    # ---------------------------------------------------------------- (a) served id accepted
    def test_a_served_id_is_accepted_when_the_probe_works(self) -> None:
        with _Probe(SERVED) as probe:
            res = agg.apply_setting("alias_model", {"alias": "qwen4", "model": "qwen4-35b-a3b"},
                                    {"served_models": []})
            self.assertTrue(res.get("ok"), f"a genuinely served id was refused: {res.get('error')}")
            self.assertEqual(res.get("served_from"), "endpoint",
                             "the decision must be based on the live endpoint, not the empty payload")
            self.assertGreaterEqual(probe.calls, 1)
        self.assertEqual(_models(self.cfg)["qwen4"], "qwen4-35b-a3b")

    # -------------------------------------------------- (b) not served: list + nearest match
    def test_a_not_served_id_is_refused_with_the_served_list_and_a_suggestion(self) -> None:
        before = _models(self.cfg)["qwen4"]
        with _Probe(SERVED):
            res = agg.apply_setting("alias_model",
                                    {"alias": "qwen4", "model": "qwen4-35b-a3b-512k"},
                                    {"served_models": []})
        self.assertFalse(res.get("ok"), "an id the rig does not serve must be refused")
        err = str(res.get("error") or "")
        for served_id in SERVED:
            self.assertIn(served_id, err,
                          f"the refusal must list what IS served; {served_id!r} was missing")
        # The operator's exact case: the SUFFIXED value is the wrong one, so the suggestion must
        # strip the invented context suffix.
        self.assertEqual(res.get("suggestion"), "qwen4-35b-a3b",
                         f"nearest-match suggestion wrong: {res.get('suggestion')!r}")
        self.assertIn("qwen4-35b-a3b", err)
        self.assertEqual(_models(self.cfg)["qwen4"], before,
                         "a refused write must not change the file")

    def test_a_suggestion_is_offered_even_without_a_context_suffix(self) -> None:
        with _Probe(SERVED):
            res = agg.apply_setting("alias_model", {"alias": "qwen4", "model": "qwen4-35b-a3b9"},
                                    {"served_models": []})
        self.assertFalse(res.get("ok"))
        self.assertEqual(res.get("suggestion"), "qwen4-35b-a3b",
                         f"a near-miss id must still suggest: {res.get('error')}")

    # ----------------------------------------- (c) probe fails, nothing posted -> warn and accept
    def test_unverifiable_edit_is_accepted_with_a_warning(self) -> None:
        """Deliberate: refusing here is what made the Config UI unusable during a rig restart.

        An id we cannot check is no worse than the stale id already in the file, so accept it and
        SAY we could not verify rather than blocking the operator's only way to correct the file.
        """
        with _Probe(None):
            res = agg.apply_setting("alias_model", {"alias": "qwen4", "model": "qwen4-35b-a3b"},
                                    {"served_models": []})
        self.assertTrue(res.get("ok"), f"an unverifiable edit must not be blocked: {res.get('error')}")
        warning = str(res.get("warning") or "")
        self.assertIn("could not verify model id", warning,
                      f"accepting silently hides an unverified write: {res!r}")
        self.assertIn("Basalt", warning)
        self.assertEqual(res.get("served_from"), "none")
        self.assertEqual(_models(self.cfg)["qwen4"], "qwen4-35b-a3b")

    def test_posted_list_is_used_when_the_probe_fails(self) -> None:
        with _Probe(None):
            bad = agg.apply_setting("alias_model", {"alias": "qwen4", "model": "ghost-model"},
                                    {"served_models": SERVED})
        self.assertFalse(bad.get("ok"), "with a probe failure the posted list is still evidence")
        self.assertEqual(bad.get("served_from"), "posted")
        self.assertIn("qwen4-35b-a3b", str(bad.get("error") or ""))

    # ------------------------------------------------------- (d) read_settings exposes ids
    def test_read_settings_exposes_served_models(self) -> None:
        with _Probe(SERVED):
            view = agg.read_settings()
            self.assertIn("served_models", view,
                          "the Config UI posts this list; without it every local edit was blind")
            self.assertEqual(sorted(view["served_models"]), sorted(SERVED),
                             f"served_models did not carry the live catalogue: {view['served_models']}")

    def test_read_settings_still_exposes_an_empty_served_models_when_offline(self) -> None:
        with _Probe(None):
            view = agg.read_settings()
        self.assertIn("served_models", view)
        self.assertEqual(view["served_models"], [])

    def test_overview_config_carries_served_models(self) -> None:
        """`config.served_models` is what the Config view actually reads."""
        with _Probe(SERVED):
            cfg = agg.overview()["config"]
        self.assertEqual(sorted(cfg.get("served_models") or []), sorted(SERVED))

    # ------------------------------------------------ (e) the live probe beats the payload
    def test_the_live_probe_wins_over_the_posted_list(self) -> None:
        # The browser claims an id the rig does NOT serve: trusting it would write a 404ing alias.
        with _Probe(SERVED):
            res = agg.apply_setting("alias_model", {"alias": "qwen4", "model": "ghost-model"},
                                    {"served_models": SERVED + ["ghost-model"]})
            self.assertFalse(res.get("ok"),
                             "the posted list overrode the live catalogue")
            self.assertEqual(res.get("served_from"), "endpoint")

        # And the reverse: the browser posts nothing, the rig serves the id -> accept.
        with _Probe(SERVED):
            ok = agg.apply_setting("alias_model", {"alias": "qwen4", "model": "qwen4-35b-a3b"},
                                   {"served_models": []})
            self.assertTrue(ok.get("ok"), f"live catalogue was ignored: {ok.get('error')}")

    # --------------------------------- (f) non-local aliases are never checked against Basalt
    def test_a_non_local_alias_is_never_validated_against_basalt(self) -> None:
        with _Probe(SERVED):
            res = agg.apply_setting("alias_model", {"alias": "flint", "model": "recursive/flint-v1.2:free"},
                                    {"served_models": SERVED})
            self.assertTrue(res.get("ok"),
                            f"a Command Code id must not be checked against Basalt: {res.get('error')}")
            self.assertEqual(res.get("served_from"), "none")
        self.assertEqual(_models(self.cfg)["flint"], "recursive/flint-v1.2:free")

    def test_a_non_local_alias_is_accepted_even_when_no_probe_is_possible(self) -> None:
        with _Probe(None):
            res = agg.apply_setting("alias_model", {"alias": "deepseek", "model": "deepseek/deepseek-v4-pro"},
                                    None)
        self.assertTrue(res.get("ok"), f"cloud alias refused: {res.get('error')}")
        self.assertNotIn("could not verify", str(res.get("warning") or ""),
                         "a cloud alias is out of scope for the Basalt probe")

    # ------------------------------------------------------------- no second HTTP client
    def test_the_validator_does_not_open_its_own_socket(self) -> None:
        """The task: REUSE the plugin's cached catalogue, never a second client or cache."""
        source = Path(agg.__file__).read_text(encoding="utf-8")
        offenders = [ln.strip() for ln in source.splitlines()
                     if re.match(r"\s*(?:import|from)\s+(urllib\.request|http\.client|requests)\b",
                                 ln)]
        self.assertEqual(offenders, [],
                         f"_aggregate.py grew a second HTTP client {offenders}; reuse "
                         "settings._catalogue so the TTL/miss caches stay authoritative")


if __name__ == "__main__":
    unittest.main()
