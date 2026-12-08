"""`basalt_probe_ttl_s: 0` disables local-seat leases; that must not happen silently.

One setting controls two things:
  * how long a `/slots` probe is cached, and
  * whether the local-seat lease exists AT ALL — `delegation._claim_local_slot` returns early when
    `ttl <= 0`, so qwen4/swift exclusivity stops being enforced and rests entirely on whatever a live
    probe reports.

Setting TTL to 0 to mean "always probe fresh" therefore also downgrades capacity enforcement. The
behaviour is a legitimate, test-exercised opt-out, so the fix is a warning rather than an override:
the failure worth preventing is a SILENT downgrade.
"""
from __future__ import annotations

import sys
import unittest
import warnings
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

from orchestrate import settings as settings_mod  # noqa: E402


class ProbeTtlWarningTests(unittest.TestCase):
    def _load(self, ttl: float):
        block = {"basalt_probe_ttl_s": ttl}
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            s = settings_mod.load_settings(block) if hasattr(settings_mod, "load_settings") else None
        return s, caught

    def test_ttl_zero_warns_that_leases_are_disabled(self) -> None:
        if not hasattr(settings_mod, "load_settings"):
            self.skipTest("settings has no load_settings entry point")
        _s, caught = self._load(0)
        messages = [str(w.message) for w in caught]
        self.assertTrue(
            any("leases are DISABLED" in m for m in messages),
            f"TTL 0 silently disabled admission; warnings seen: {messages}",
        )

    def test_the_shipped_default_does_not_warn(self) -> None:
        """15.0 is the default and must stay quiet, or the warning becomes noise."""
        self.assertEqual(15.0, settings_mod.OrchestrateSettings().basalt_probe_ttl_s)
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            settings_mod.load_settings({})
        self.assertFalse(any("leases are DISABLED" in str(w.message) for w in caught),
                         "the shipped default must not warn")

    def test_a_positive_ttl_does_not_warn(self) -> None:
        if not hasattr(settings_mod, "load_settings"):
            self.skipTest("settings has no load_settings entry point")
        _s, caught = self._load(15.0)
        self.assertFalse(any("leases are DISABLED" in str(w.message) for w in caught))


if __name__ == "__main__":
    unittest.main()
