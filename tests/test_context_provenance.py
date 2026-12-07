"""Context provenance: the endpoint (especially /props) is authoritative.

Pins the migration step that removes the implicit global fallback:

  * /props `default_generation_settings.n_ctx` beats the stale /v1/models meta;
  * with /props down, the /v1/models value is still used and still labelled "endpoint";
  * with both down and no configured value, the source is an explicit "unknown"
    (value None/0) and NO fabricated number (never `local_context_window`);
  * an explicitly configured `context_length` is reported with source "config";
  * `local_context_window` is never returned as a per-alias answer.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

import orchestrate.settings as settings_mod  # noqa: E402
from orchestrate.settings import load_settings  # noqa: E402


class ContextProvenanceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_reader = settings_mod.served_props_from_url
        # `served_catalogue_from_url` is patched by individual tests now (the /props-vs-/v1/models
        # precedence is resolved at LOAD time, so a test has to stub the loader's inputs). It MUST be
        # restored too: leaving a lambda in place made every later test see a fake endpoint, which
        # showed up as 13 unrelated failures in test_local_slot_hardening when the full suite ran.
        self._orig_catalogue = settings_mod.served_catalogue_from_url
        for cache in (settings_mod._PROPS_CACHE, settings_mod._CATALOGUE_CACHE):
            cache.clear()
        for miss in (settings_mod._PROPS_MISS, settings_mod._CATALOGUE_MISS):
            miss.clear()

    def tearDown(self) -> None:
        settings_mod.served_props_from_url = self._orig_reader
        settings_mod.served_catalogue_from_url = self._orig_catalogue
        for cache in (settings_mod._PROPS_CACHE, settings_mod._CATALOGUE_CACHE):
            cache.clear()
        for miss in (settings_mod._PROPS_MISS, settings_mod._CATALOGUE_MISS):
            miss.clear()

    def _s(self, aliases, served_context=None):
        s = load_settings(None)
        s.aliases = [dict(a) for a in aliases]
        s.served_context = dict(served_context or {})
        s.basalt_health_url = "http://127.0.0.1:8081/v1/models"
        # keep the global from masquerading
        s.local_context_window = 999999
        return s

    def test_props_n_ctx_beats_models_meta(self) -> None:
        """`/props` is the truth and must beat the stale `/v1/models` meta — resolved at LOAD time.

        The precedence lives in `_with_live_catalogue`/`load_settings`, not in
        `effective_context_length`. That accessor is a pure lookup over `served_context`; when it made
        its own HTTP call it could not be tested deterministically and it overrode an injected
        `served_context` with whatever the live rig was serving.
        """
        settings_mod.served_props_from_url = lambda url, timeout_s=0.75: {
            "model_alias": "qwen4-35b-a3b-512k", "n_ctx": 524288,
        }
        # /v1/models reports the STALE 262144 for the same model.
        settings_mod.served_catalogue_from_url = lambda url, timeout_s=0.75: (
            ["qwen4-35b-a3b-512k"], {"qwen4-35b-a3b-512k": 262144},
        )
        settings_mod._PROPS_CACHE.clear()
        settings_mod._PROPS_MISS.clear()
        settings_mod._CATALOGUE_CACHE.clear()
        settings_mod._CATALOGUE_MISS.clear()
        try:
            s = load_settings({
                "basalt_health_url": "http://127.0.0.1:8081/v1/models",
                "aliases": [{"name": "qwen4", "provider": "custom:basalt",
                             "model": "qwen4-35b-a3b-512k", "context_length": 262144}],
            })
        finally:
            settings_mod._PROPS_CACHE.clear()
            settings_mod._PROPS_MISS.clear()
            settings_mod._CATALOGUE_CACHE.clear()
            settings_mod._CATALOGUE_MISS.clear()
        eff, src = s.effective_context_length("qwen4")
        self.assertEqual(eff, 524288,
                         "the stale /v1/models meta won over /props' authoritative n_ctx")
        self.assertEqual(src, "endpoint")

    def test_props_down_uses_models_value_labelled_endpoint(self) -> None:
        settings_mod.served_props_from_url = lambda url, timeout_s=0.75: {}
        aliases = [{"name": "qwen4", "provider": "custom:basalt",
                    "model": "qwen4-35b-a3b-512k", "context_length": 262144}]
        s = self._s(aliases, served_context={"qwen4": 262144})
        eff, src = s.effective_context_length("qwen4")
        self.assertEqual(eff, 262144)
        self.assertEqual(src, "endpoint")

    def test_both_down_no_configured_is_unknown_no_fabricated_number(self) -> None:
        settings_mod.served_props_from_url = lambda url, timeout_s=0.75: {}
        aliases = [{"name": "qwen4", "provider": "custom:basalt",
                    "model": "qwen4-35b-a3b-512k"}]  # no context_length
        s = self._s(aliases, served_context={})
        eff, src = s.effective_context_length("qwen4")
        self.assertEqual(src, "unknown")
        self.assertFalse(eff, "no fabricated number may be shown")
        self.assertNotEqual(eff, 999999,
                            "local_context_window must never masquerade as a per-alias window")

    def test_configured_context_length_reported_as_config(self) -> None:
        settings_mod.served_props_from_url = lambda url, timeout_s=0.75: {}
        aliases = [{"name": "deepseek", "provider": "commandcode",
                    "model": "deepseek/deepseek-v4.1-flash", "context_length": 12345}]
        s = self._s(aliases, served_context={})
        eff, src = s.effective_context_length("deepseek")
        self.assertEqual(eff, 12345)
        self.assertEqual(src, "config")

    def test_local_context_window_never_returned_as_per_alias_answer(self) -> None:
        for alias in ("qwen4", "deepseek"):
            settings_mod.served_props_from_url = lambda url, timeout_s=0.75: {}
            aliases = [{"name": alias, "provider": "custom:basalt" if alias == "qwen4" else "commandcode",
                        "model": "m"}]  # no context_length
            s = self._s(aliases, served_context={})
            eff, src = s.effective_context_length(alias)
            self.assertNotEqual(eff, s.local_context_window,
                                f"local_context_window leaked for {alias}")
            self.assertEqual(src, "unknown")

    def test_props_reader_fail_soft_returns_empty_on_failure(self) -> None:
        # Any failure -> {} and never raises.
        def boom(url, timeout_s=0.75):
            raise RuntimeError("down")
        settings_mod.served_props_from_url = boom
        # effective_context_length must not raise
        aliases = [{"name": "qwen4", "provider": "custom:basalt",
                    "model": "qwen4-35b-a3b-512k"}]
        s = self._s(aliases, served_context={})
        eff, src = s.effective_context_length("qwen4")
        self.assertEqual(src, "unknown")

    def test_props_reader_short_timeout_bounded(self) -> None:
        # served_props_from_url default timeout is short (<=1s).
        import inspect
        sig = inspect.signature(settings_mod.served_props_from_url)
        default = sig.parameters["timeout_s"].default
        self.assertLessEqual(default, 1.0)


if __name__ == "__main__":
    unittest.main()
