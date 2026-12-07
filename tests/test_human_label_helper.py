"""The shared label helper must exist, be used, and stay the ONLY underscore-to-text path.

Config keys and telemetry fields arrive as identifiers (`request_cap`, `sol_budget.per_day`). Printed
verbatim they read as programmer spelling, and two panels rendering the same key slightly differently
makes one setting look like two. The fix was ONE function used at every display site.

This guards three regressions that are all easy to reintroduce:
  1. the helper is deleted and call sites fall back to raw keys;
  2. a second implementation appears as an ad-hoc `.replace()` at a call site, which is how the same
     key ends up spelled two ways;
  3. the helper is defined but never wired in, so nothing actually improves.
"""
from __future__ import annotations

import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PLUGIN = ROOT / "desktop" / "plugin.js"
CHECK = ROOT / "tests" / "check_label_helper.cjs"


class HumanLabelHelperTests(unittest.TestCase):
    def setUp(self) -> None:
        if not PLUGIN.exists():
            self.skipTest("desktop/plugin.js not present")

    def _src(self) -> str:
        return PLUGIN.read_text(encoding="utf-8", errors="replace")

    def test_the_helper_is_defined_and_wired_in(self) -> None:
        src = self._src()
        self.assertIn("function humanLabel(", src, "the shared label helper is gone")
        # Defined AND used: a helper nothing calls changes nothing on screen.
        self.assertGreaterEqual(
            src.count("humanLabel("), 2,
            "humanLabel is defined but never called from a render site",
        )

    def test_no_ad_hoc_underscore_stripping_remains(self) -> None:
        src = self._src()
        self.assertEqual(
            src.count(".replace(/_/g"), 0,
            "an ad-hoc .replace(/_/g) call site exists — every label must go through humanLabel() "
            "so one key cannot be spelled two ways",
        )

    def test_it_produces_readable_text(self) -> None:
        if not CHECK.exists():
            self.skipTest("check_label_helper.cjs missing")
        proc = subprocess.run(
            ["node", "tests/check_label_helper.cjs"],
            cwd=str(ROOT), capture_output=True, text=True, timeout=120,
        )
        if proc.returncode != 0 and "not found" in (proc.stderr or "").lower():
            self.skipTest("node unavailable")
        self.assertEqual(
            proc.returncode, 0,
            f"label helper check failed:\n{proc.stdout[-1500:]}\n{proc.stderr[-800:]}",
        )


if __name__ == "__main__":
    unittest.main()
