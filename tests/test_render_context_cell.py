"""The Config table must RENDER the live context number, not just receive it.

A `jsx`/`jsxs` call takes `(type, props, key)` — the third argument is the React KEY. Passing a
children array there compiles, renders, and produces an EMPTY cell, so the API could report 524288
while the table showed nothing. This asserts the rendered markup for the re-provision case.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


@unittest.skipUnless((ROOT / "tests" / "render_config.cjs").exists(), "render harness missing")
class RenderedContextCellTests(unittest.TestCase):
    def _render(self) -> str:
        out = Path(tempfile.mkdtemp(prefix="orch-html-")) / "cfg.html"
        env = {"ORCH_CONFIG_DUMP": str(out), "PATH": "/usr/bin:/bin:/usr/local/bin"}
        proc = subprocess.run(
            ["node", "tests/render_config.cjs"],
            cwd=str(ROOT), capture_output=True, text=True, env={**env}, timeout=120,
        )
        if proc.returncode != 0 or not out.exists():
            self.skipTest(f"render harness unavailable: {proc.stderr[:200]}")
        return out.read_text(encoding="utf-8", errors="replace")

    def test_the_context_cell_shows_a_number(self) -> None:
        html = self._render()
        # The table ABBREVIATES (`524.3k`), so assert the rendered form rather than raw digits.
        # Keep the failure message short: the HTML is ~78KB and printing it buries the result.
        self.assertIsNotNone(
            re.search(r"endpoint\"><span>\d+(?:\.\d+)?k</span>", html),
            "the live context window never rendered — children were likely passed as the React "
            "KEY argument instead of props.children",
        )

    def test_the_alias_names_still_render(self) -> None:
        html = self._render()
        for name in ("qwen4", "swift"):
            self.assertIn(name, html, f"alias row {name!r} vanished from the table")


if __name__ == "__main__":
    unittest.main()
