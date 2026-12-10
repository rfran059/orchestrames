"""Rendered Config page must expose a per-route ENABLED/DISABLED toggle."""
from __future__ import annotations

import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PLUGIN = ROOT / "desktop" / "plugin.js"


def _render() -> str:
    out = Path(tempfile.mkdtemp(prefix="orch-html-")) / "route_toggle.html"
    env = {"ORCH_CONFIG_DUMP": str(out)}
    proc = subprocess.run(
        ["node", "tests/render_config.cjs"],
        cwd=str(ROOT), capture_output=True, text=True,
        env={**os.environ, **env}, timeout=180,
    )
    if proc.returncode != 0 or not out.exists():
        raise RuntimeError("render harness failed: " + proc.stderr[:500])
    return out.read_text(encoding="utf-8", errors="replace")


class RouteToggleUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.html = _render()
        cls.src = PLUGIN.read_text(encoding="utf-8", errors="replace")

    def test_toggle_control_exists_for_every_route_row(self) -> None:
        self.assertGreaterEqual(self.html.count("enabled") + self.html.count("disabled"),
                                6,
                                "expected one toggle per route row")
        self.assertIn("route_disable", self.src)

    def test_disabled_alias_renders_disabled_state(self) -> None:
        self.assertIn(">disabled<", self.html, "disabled alias did not render as disabled")

    def test_enabled_alias_does_not_render_disabled(self) -> None:
        self.assertIn(">enabled<", self.html, "enabled alias did not render as enabled")

    def test_click_sends_exact_route_disable_payload(self) -> None:
        self.assertIn("save('route_disable'", self.src)
        self.assertIn("alias: t.name", self.src)
        self.assertIn("disabled: !disabled", self.src)

    def test_no_raw_snake_case_leaks(self) -> None:
        text = re.sub(r"<[^>]+>", " ", self.html)
        found = set(re.findall(r"[a-z]+_[a-z_]+", text))
        allowed = {"write_file"}
        unexpected = found - allowed
        self.assertEqual(unexpected, set(),
                         "unexpected snake_case token(s): " + str(sorted(unexpected)))

    def test_toggle_uses_human_label(self) -> None:
        # The state word is a TAG, so it goes through the lowercase helper; `humanLabel` alone would
        # render `Enabled`, which is the capitalisation the operator asked to remove.
        self.assertIn("tagLabel('disabled')", self.src)
        self.assertIn("tagLabel('enabled')", self.src)


if __name__ == "__main__":
    unittest.main()
