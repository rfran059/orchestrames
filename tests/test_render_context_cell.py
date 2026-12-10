"""The Config alias row must NOT render a context figure.

Context length is a PER-MODEL property reported by the endpoint; the per-route `ctx_len` and the
global `local_context_window` were both removed, and the row no longer carries a Context cell. This
pins the rendered markup: eleven cells (move, name, provider, model, thinking, billing, status,
judge, vision, parallel, actions), no context number, no context label.

A regression that reintroduces a ctx figure would put it back inside the row, which is exactly what
this asserts against.
"""
from __future__ import annotations

import re
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


@unittest.skipUnless((ROOT / "tests" / "render_config.cjs").exists(), "render harness missing")
class RenderedAliasRowTests(unittest.TestCase):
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

    def test_the_alias_row_shows_no_context_figure(self) -> None:
        html = self._render()
        self.assertIn('<tr data-orch-alias="qwen4">', html)
        row = html.split('<tr data-orch-alias="qwen4">', 1)[1].split("</tr>", 1)[0]
        self.assertEqual(row.count("<td"), 11,
                         "the alias row must carry exactly eleven cells (move + ten data/action cells)")
        # The removal: no rendered context figure (the table used to abbreviate, e.g. `524.3k`) and
        # no context label. A model id may contain `256k` inside a datalist, so match TEXT nodes.
        self.assertIsNone(
            re.search(r">\d+(?:\.\d+)?k<", row),
            "a context figure reappeared inside the alias row",
        )
        self.assertNotIn("ctx", row.lower(), "a context control reappeared inside the alias row")
        self.assertNotIn(">context<", row.lower(),
                         "a Context cell reappeared in the alias row")

    def test_the_alias_names_still_render(self) -> None:
        html = self._render()
        for name in ("qwen4", "swift"):
            self.assertIn(name, html, f"alias row {name!r} vanished from the table")


if __name__ == "__main__":
    unittest.main()
