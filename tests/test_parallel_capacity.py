"""Parallel capacity must be discovered from the endpoint AND individually adjustable.

Mirrors how context provenance already works: an explicit per-alias value typed in config
always wins; otherwise the endpoint's discovered `total_slots` is used and reported as
`"endpoint"`; an unreachable endpoint falls back to 1 without raising.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

from orchestrate.settings import (  # noqa: E402
    load_settings,
    parse_served_context,
    parse_served_catalogue,
    parse_served_parallel,
    served_parallel_from_url,
)


class ParallelCapacityTests(unittest.TestCase):
    def _alias(self, **kw):
        base = {"name": "qwen4", "provider": "custom:basalt",
                "model": "qwen4-35b-a3b-512k", "context_length": 262144}
        base.update(kw)
        return base

    def test_explicit_channels_beats_endpoint_discovered_slots(self) -> None:
        """An explicit per-alias value must never be overridden by discovery."""
        s = load_settings(None)
        s.aliases = [self._alias(channels=2)]
        # Endpoint claims a much larger capacity.
        s.served_parallel = {"qwen4": 99}
        effective, source = s.effective_channels("qwen4")
        self.assertEqual(effective, 2,
                         "an explicit channels value must win over the endpoint")
        self.assertEqual(source, "config")

    def test_no_explicit_uses_endpoint_value_with_endpoint_source(self) -> None:
        s = load_settings(None)
        s.aliases = [self._alias()]  # no channels key
        s.served_parallel = {"qwen4": 7}
        effective, source = s.effective_channels("qwen4")
        self.assertEqual(effective, 7)
        self.assertEqual(source, "endpoint",
                         "a discovered value must be reported as endpoint-sourced")

    def test_unreachable_endpoint_falls_back_to_one_without_raising(self) -> None:
        s = load_settings(None)
        s.aliases = [self._alias()]  # no channels key
        s.served_parallel = {}
        effective, source = s.effective_channels("qwen4")
        self.assertEqual(effective, 1)
        self.assertEqual(source, "config")
        # fetcher must be fail-soft
        try:
            got = served_parallel_from_url("http://127.0.0.1:1/v1/models", timeout_s=0.1)
        except Exception as exc:  # pragma: no cover
            self.fail(f"served_parallel_from_url raised: {exc}")
        self.assertEqual(got, {})

    def test_props_context_wins_over_stale_models_meta(self) -> None:
        """The /props n_ctx (524288) must beat the stale /v1/models meta (262144)."""
        props_payload = {
            "default_generation_settings": {"n_ctx": 524288},
            "total_slots": 4,
            "model_alias": "qwen4-35b-a3b-512k",
        }
        stale_models = {
            "data": [{"id": "qwen4-35b-a3b-512k", "meta": {"n_ctx": 262144}}],
        }
        _ids_props, windows_props = parse_served_catalogue(props_payload)
        self.assertEqual(windows_props["qwen4-35b-a3b-512k"], 524288)
        # parse_served_context too
        self.assertEqual(parse_served_context(props_payload)["qwen4-35b-a3b-512k"], 524288)
        # stale models meta is not 524288
        _ids_stale, windows_stale = parse_served_catalogue(stale_models)
        self.assertEqual(windows_stale["qwen4-35b-a3b-512k"], 262144)
        # parallel parse
        self.assertEqual(parse_served_parallel(props_payload),
                         {"qwen4-35b-a3b-512k": 4})


if __name__ == "__main__":
    unittest.main()
