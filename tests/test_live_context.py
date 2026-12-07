"""The context window must come from the ENDPOINT, never from a stored per-entry value.

A stored `context_length` is a snapshot of a provisioning decision. The engine is re-provisioned
independently of the plugin, so the snapshot goes stale silently — measured on this host: config said
262,144 while `/v1/models` reported 524,288 for the same model, so every view advertised HALF the
context the model actually had.

Rules this pins:
  * the endpoint value wins when it is available;
  * the provenance travels with the number ("endpoint" vs "config"), because a stale figure and a live
    one are otherwise indistinguishable;
  * an unparseable or missing value is SKIPPED, never defaulted — a wrong context figure is worse than
    a missing one, since a missing one falls back and says so.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

from orchestrate.settings import load_settings, parse_served_context  # noqa: E402

# The exact shape the Basalt endpoint returns (captured from /v1/models).
ENDPOINT_PAYLOAD = {
    "object": "list",
    "data": [
        {"id": "qwen4-35b-a3b-256k", "object": "model",
         "meta": {"n_ctx": 524288}, "architecture": {"input_modalities": ["text", "image"]}},
        {"id": "swift15-nvfp4-lamina-256k", "object": "model", "meta": {"n_ctx": 262144}},
        {"id": "swift15-iq3_xxs-np8-65k", "object": "model", "meta": {"n_ctx": 65536}},
    ],
}


class EndpointContextTests(unittest.TestCase):
    def test_parses_n_ctx_per_model(self) -> None:
        got = parse_served_context(ENDPOINT_PAYLOAD)
        self.assertEqual(got["qwen4-35b-a3b-256k"], 524288)
        self.assertEqual(got["swift15-nvfp4-lamina-256k"], 262144)
        self.assertEqual(got["swift15-iq3_xxs-np8-65k"], 65536)

    def test_accepts_the_alternate_field_names(self) -> None:
        """Builds differ in where they put the window; reading only one silently yields nothing."""
        got = parse_served_context({"data": [
            {"id": "a", "context_length": 131072},
            {"id": "b", "max_context": 8192},
            {"id": "c", "meta": {"context_length": 4096}},
        ]})
        self.assertEqual(got, {"a": 131072, "b": 8192, "c": 4096})

    def test_unparseable_values_are_skipped_not_defaulted(self) -> None:
        """A defaulted figure would look authoritative while being invented."""
        got = parse_served_context({"data": [
            {"id": "d"},
            {"id": "e", "meta": {"n_ctx": "garbage"}},
            {"id": "f", "meta": {"n_ctx": 0}},
            {"id": "g", "meta": {"n_ctx": 32768}},
        ]})
        self.assertNotIn("d", got)
        self.assertNotIn("e", got)
        self.assertNotIn("f", got, "zero is not a context window")
        self.assertEqual(got["g"], 32768)

    def test_a_junk_payload_does_not_raise(self) -> None:
        for junk in (None, [], "nope", {}, {"data": "nope"}, {"data": [None, 3, "x"]}):
            with self.subTest(payload=junk):
                self.assertEqual(parse_served_context(junk), {})

    def test_the_endpoint_value_beats_the_configured_value(self) -> None:
        """The whole point: a re-provisioned engine must not need a config edit."""
        # A FIXED config, not the operator's: load_settings(None) reads the live config AND probes
        # the live engine, so this test's expectations moved whenever the rig was re-provisioned
        # (measured: /props reported 524288, then 131072 for the same alias).
        s = load_settings({
            "aliases": [{"name": "qwen4", "provider": "custom:basalt",
                         "model": "qwen4-35b-a3b-512k",
                         "base_url": "http://127.0.0.1:8081/v1",
                         "context_length": 524288}]
        })
        configured = 524288
        self.assertEqual(s.alias_map()["qwen4"].get("context_length"), configured)

        # Pretend the endpoint reports a DIFFERENT window for qwen4's model.
        s.served_context = {"qwen4": configured * 2}
        effective, source = s.effective_context_length("qwen4")
        self.assertEqual(effective, configured * 2)
        self.assertEqual(source, "endpoint", "the endpoint must be reported as the source")

    def test_unknown_endpoint_falls_back_and_says_so(self) -> None:
        s = load_settings({
            "aliases": [{"name": "qwen4", "provider": "custom:basalt",
                         "model": "qwen4-35b-a3b-512k",
                         "base_url": "http://127.0.0.1:8081/v1",
                         "context_length": 524288}]
        })
        s.served_context = {}
        effective, source = s.effective_context_length("qwen4")
        self.assertEqual(source, "config",
                         "a fallback must be labelled, not passed off as live")
        self.assertGreater(effective, 0)

    def test_a_non_local_alias_is_never_claimed_as_endpoint_sourced(self) -> None:
        """Only the local engine publishes a catalogue; cloud aliases stay config-sourced."""
        s = load_settings(None)
        s.served_context = {"qwen4": 524288}
        _eff, source = s.effective_context_length("deepseek")
        self.assertEqual(source, "config")


class ReprovisionedModelTests(unittest.TestCase):
    """A re-provision changes the model ID, and a stored ID then 404s.

    Measured on this host: config held `qwen4-35b-a3b-256k` while the endpoint began serving
    `qwen4-35b-a3b-512k`. The stale id answered HTTP 404 on /v1/completions, so every dispatch to that
    alias failed while the dashboard still displayed a healthy model.
    """

    SERVED = ["qwen4-35b-a3b-512k", "swift15-nvfp4-lamina-256k", "swift15-iq3_xxs-np8-65k"]

    def _settings(self, configured: str):
        s = load_settings(None)
        s.aliases = [{"name": "qwen4", "provider": "custom:basalt", "model": configured,
                      "context_length": 262144}]
        s.served_models = list(self.SERVED)
        return s

    def test_follows_the_reprovisioned_id(self) -> None:
        s = self._settings("qwen4-35b-a3b-256k")
        self.assertEqual(s.resolve_model("qwen4"), ("qwen4-35b-a3b-512k", "endpoint"))

    def test_keeps_an_id_the_endpoint_actually_serves(self) -> None:
        """Never guess when the configured id is live — a match could redirect the wrong quant."""
        s = self._settings("qwen4-35b-a3b-512k")
        self.assertEqual(s.resolve_model("qwen4"), ("qwen4-35b-a3b-512k", "endpoint"))

    def test_does_not_redirect_one_alias_to_another_family(self) -> None:
        """swift must never be resolved onto a qwen id just because one candidate is left."""
        s = self._settings("swift15-nvfp4-lamina-256k")
        s.served_models = ["qwen4-35b-a3b-512k"]
        model, source = s.resolve_model("qwen4")
        self.assertEqual(source, "config", f"redirected across families to {model!r}")

    def test_ambiguous_matches_are_refused(self) -> None:
        """Two equally-plausible ids must not silently pick one."""
        s = self._settings("qwen4-35b-a3b-256k")
        s.served_models = ["qwen4-35b-a3b-512k", "qwen4-35b-a3b-1m"]
        model, source = s.resolve_model("qwen4")
        self.assertEqual(model, "qwen4-35b-a3b-256k")
        self.assertEqual(source, "config")

    def test_an_unreachable_catalogue_leaves_the_config_value(self) -> None:
        s = self._settings("qwen4-35b-a3b-256k")
        s.served_models = []
        self.assertEqual(s.resolve_model("qwen4"), ("qwen4-35b-a3b-256k", "config"))

    def test_cloud_ids_are_never_rewritten(self) -> None:
        s = self._settings("recursive/flint-v1.1:free")
        s.aliases[0]["name"] = "flint"
        s.served_models = ["flint-v1.2:free"]
        self.assertEqual(s.resolve_model("flint"), ("recursive/flint-v1.1:free", "config"))

    def test_served_context_follows_the_resolved_id(self) -> None:
        """Context must key on the id actually used, or a re-provision keeps the OLD window."""
        s = self._settings("qwen4-35b-a3b-256k")
        s.served_context = {"qwen4": 524288}
        effective, source = s.effective_context_length("qwen4")
        self.assertEqual((effective, source), (524288, "endpoint"))

    def test_a_near_miss_stem_is_not_treated_as_a_reprovision(self) -> None:
        """`a3b2` is a different architecture from `a3b`, so it must never be substituted."""
        s = self._settings("qwen4-35b-a3b-256k")
        s.served_models = ["qwen4-35b-a3b2-512k"]
        self.assertEqual(s.resolve_model("qwen4"), ("qwen4-35b-a3b-256k", "config"))

    def test_bare_cloud_ids_are_not_rewritten(self) -> None:
        """A slash check is not protection: a bare cloud id has no local 404 to catch."""
        s = self._settings("deepseek-v4.1-flash")
        s.aliases[0]["name"] = "deepseek"
        s.aliases[0]["provider"] = "commandcode"
        s.aliases[0]["model"] = "deepseek-v4.1-flash"
        s.served_models = ["deepseek-v4.1-flash-512k"]
        self.assertEqual(s.resolve_model("deepseek"), ("deepseek-v4.1-flash", "config"))

    def test_a_served_id_without_a_window_still_counts_as_served(self) -> None:
        """An id that states no context is still served; dropping it hides a valid exact match."""
        from orchestrate.settings import parse_served_catalogue

        ids, windows = parse_served_catalogue({"data": [
            {"id": "no-window-model"},
            {"id": "with-window", "meta": {"n_ctx": 4096}},
        ]})
        self.assertIn("no-window-model", ids)
        self.assertNotIn("no-window-model", windows, "a missing window must not be invented")
        self.assertEqual(windows["with-window"], 4096)

    def test_the_dashboard_shows_the_resolved_id_and_window(self) -> None:
        """The dashboard must not disagree with dispatch about the id or the window.

        A re-provision (256k -> 512k) previously left the Config table showing the old id AND the old
        window, while dispatch already sent the new one — so the operator saw a healthy 256k model that
        could not receive a single request.
        """
        from orchestrate.dashboard import _aggregate as agg

        settings = {"aliases": [
            {"name": "qwen4", "provider": "custom:basalt", "model": "qwen4-35b-a3b-256k",
             "context_length": 262144},
        ]}
        payload = agg._with_live_context(
            settings,
            ["qwen4-35b-a3b-512k"],
            {"qwen4-35b-a3b-512k": 524288},
        )
        row = payload["aliases"][0]
        self.assertEqual(row["model"], "qwen4-35b-a3b-512k")
        self.assertEqual(row["configured_model"], "qwen4-35b-a3b-256k",
                         "the configured id must stay visible for diagnosis")
        self.assertEqual(row["context_length"], 524288)
        self.assertEqual(row["context_source"], "endpoint")
        self.assertEqual(row["model_source"], "endpoint")


if __name__ == "__main__":
    unittest.main()
