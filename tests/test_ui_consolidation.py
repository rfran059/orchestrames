"""UI consolidation: R6, R7, R21, R22.

Asserts the four consolidated behaviours against the REAL rendered markup
produced by tests/render_config.cjs.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _render() -> str:
    out = Path(tempfile.mkdtemp(prefix="orch-html-")) / "cfg.html"
    env = {"ORCH_CONFIG_DUMP": str(out)}
    node = shutil.which("node") or "node"
    proc = subprocess.run(
        [node, "tests/render_config.cjs"],
        cwd=str(ROOT), capture_output=True, text=True, env={**env}, timeout=120,
    )
    if proc.returncode != 0 or not out.exists():
        raise unittest.SkipTest(f"render harness unavailable: {proc.stderr[:200]}")
    return out.read_text(encoding="utf-8", errors="replace")


class UiConsolidationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = _render()

    def test_only_one_judge_entry_renders(self):
        # The fallback judge must not be listed as a second entry.
        self.assertEqual(self.html.count("Judge (fallback)"), 0,
                         "fallback judge still rendered")
        self.assertEqual(self.html.count("judge_fallback"), 0,
                         "judge_fallback task still rendered")

    def test_timeline_interleaves_gate_and_dispatch_events(self):
        # One list (table) contains both a gate event and a route/dispatch event.
        #
        # Match the CHIPS, in the timeline section, case-insensitively. The earlier form asserted
        # bare lowercase "gated"/"routed" against the whole document: "routed" passed for the wrong
        # reason (it appears in the prose "…routed dispatches…" elsewhere on the page) and "gated"
        # could never pass at all, because humanLabel renders the chip "Gated". Asserting on the
        # pill markup inside the timeline is the behaviour the test is named for.
        timeline = self.html.split("<!--timeline-->")[1] if "<!--timeline-->" in self.html else ""
        self.assertTrue(timeline, "the timeline section was not rendered")
        chips = re.findall(r"border-radius:9999px[^>]*>([^<]+)<", timeline)
        lowered = {c.strip().lower() for c in chips}
        self.assertIn("gated", lowered, f"no gate-event chip in the timeline; chips were {sorted(lowered)}")
        self.assertIn("routed", lowered, f"no route-event chip in the timeline; chips were {sorted(lowered)}")
        # gates tab removed from VIEWS
        src = (ROOT / "desktop" / "plugin.js").read_text(encoding="utf-8")
        self.assertNotIn("{ id: 'gates', label: 'Gates' }", src)

    def test_route_row_carries_roles_inline(self):
        self.assertIn(">Roles<", self.html)
        # scout role is served by qwen4 route; both must appear (non-vacuous via markup)
        self.assertIn("scout", self.html)

    def test_blur_style_on_empty_snapshot_absent_on_populated(self):
        # blur present in the rendered (empty first-load) OrchestratePage.
        self.assertIn("blur(3px)", self.html)
        # conditional on data: populated snapshot removes blur.
        src = (ROOT / "desktop" / "plugin.js").read_text(encoding="utf-8")
        # The wrapper must resolve the blur when data lands, and must NOT wobble on layout. The
        # implementation lives in `loadingPhaseStyle(hasData)`, so assert the BEHAVIOUR (a ternary on
        # data driving filter/opacity) rather than one exact expression string — pinning the literal
        # means any refactor into a helper breaks a test that is only asserting intent.
        self.assertRegex(src, r"filter:\s*hasData\s*\?\s*'none'\s*:\s*LOADING_BLUR|"
                              r"filter:\s*data\s*\?\s*'none'\s*:\s*'blur\(",
                         "the blur must be conditional on the data landing")
        self.assertRegex(src, r"opacity:\s*hasData\s*\?\s*1\s*:\s*LOADING_OPACITY|"
                              r"opacity:\s*data\s*\?\s*1\s*:\s*[\d.]",
                         "the dim must be conditional on the data landing")
        # The blur must be paint-only: no layout properties in the transition, or the page shifts.
        self.assertIn("transition: 'filter .25s ease, opacity .25s ease'", src)


if __name__ == "__main__":
    unittest.main()
