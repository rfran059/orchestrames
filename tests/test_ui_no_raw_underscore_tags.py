"""Rendered UI must not leak raw snake_case identifiers as labels.

Timeline event kinds and Config billing classes arrive as identifiers (`subagent_stop`,
`request_cap`). Printed verbatim they force the reader to parse programmer spelling. The shared
`humanLabel()` helper in `desktop/plugin.js` is the one place that turns them into text, and every
display site must route through it.

This test renders the REAL dashboard (Timeline tab + Config billing area) through
`tests/render_config.cjs` and asserts two halves:

  1. No rendered text node contains a raw snake_case token from the known-leaky sets, and the
     human-readable labels DO appear.
  2. The underlying identifiers survive wherever they are used for logic: filter values, save keys
     and config keys written back are still the raw strings (so a display-only change can never
     corrupt a payload).
"""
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
    out = Path(tempfile.mkdtemp(prefix="orch-html-")) / "ui.html"
    env = {"ORCH_CONFIG_DUMP": str(out)}
    proc = subprocess.run(
        ["node", "tests/render_config.cjs"],
        cwd=str(ROOT), capture_output=True, text=True, env={**os.environ, **env}, timeout=180,
    )
    if proc.returncode != 0 or not out.exists():
        raise RuntimeError(f"render harness failed: {proc.stderr[:500]}")
    return out.read_text(encoding="utf-8", errors="replace")


class UiNoRawUnderscoreTagsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.html = _render()
        cls.src = PLUGIN.read_text(encoding="utf-8", errors="replace")

    # --- half 1: displayed text is humanised ---------------------------------
    def test_timeline_human_labels_present(self) -> None:
        for label in ("Subagent stop", "Release committed", "Gates unlocked",
                      "Stop status backfilled", "Lane auto raise", "Dispatch reconciled",
                      "Gates locked", "Auto release", "Auto review error", "Budget adjust"):
            self.assertIn(label, self.html, f"human label {label!r} missing from rendered UI")

    def test_timeline_raw_kinds_absent_from_rendered_text(self) -> None:
        # These are the identifiers that used to leak as chip/pill text.
        for raw in ("subagent_stop", "release_committed", "gates_unlocked",
                    "stop_status_backfilled", "lane_auto_raise", "dispatch_reconciled",
                    "gates_locked", "auto_release", "auto_review_error", "budget_adjust"):
            self.assertNotIn(raw, self.html, f"raw kind {raw!r} still leaks into rendered UI")

    def test_config_billing_human_labels_present(self) -> None:
        # Tags and status pills are LOWERCASE by design (`metered`, not `Metered`): they are status
        # words, not sentence starts. The humanisation still happens — it is the raw `request_cap`
        # token that must never reach the page, and `request cap` proves it did not.
        for label in ("request cap", "metered", "plan", "unmetered"):
            self.assertIn(label, self.html, f"billing label {label!r} missing from rendered UI")
        for label in ("Request cap", "Metered", "Plan", "Unmetered"):
            self.assertNotIn(label, self.html, f"capitalised tag {label!r} still renders")

    def test_config_billing_raw_classes_absent_from_rendered_text(self) -> None:
        for raw in ("request_cap", "usage_cap", "free_alias_monthly_cap",
                    "free_alias_cap_period", "free_alias_request_cap"):
            self.assertNotIn(raw, self.html, f"raw billing key {raw!r} still leaks into rendered UI")

    def test_no_unexpected_snake_case_in_rendered_text(self) -> None:
        # Strip tags and scan the remaining text nodes. `write_file` is a legitimate tool name
        # shown in an editable textarea and is intentionally left raw (it is an identifier, not a
        # label), so it is the only allowed exception.
        text = re.sub(r"<[^>]+>", " ", self.html)
        found = set(re.findall(r"[a-z]+_[a-z_]+", text))
        allowed = {"write_file"}
        unexpected = found - allowed
        self.assertEqual(
            unexpected, set(),
            f"unexpected snake_case token(s) in rendered text: {sorted(unexpected)}",
        )

    # --- half 2: identifiers stay raw where they are logic ---------------------
    def test_timeline_filter_value_stays_raw_kind(self) -> None:
        # The filter compares against the raw kind; humanising the compared value would break filtering.
        self.assertIn("e.kind === filter", self.src,
                      "timeline filter no longer compares raw kinds")

    def test_timeline_chips_keep_raw_key(self) -> None:
        # The button React key (third arg) stays the raw kind so selection identity is stable.
        self.assertIn("children: humanLabel(k),\n      }, k))", self.src)

    def test_saved_payloads_use_raw_keys(self) -> None:
        # Config write keys passed to save() must remain raw identifiers, never humanised.
        # `alias_assignment` / `offline_role_aliases` were replaced by the single `role_chain`
        # intent (primary/secondary/tertiary); aux routes, billing and thinking are their own keys.
        for key in ("alias_rename", "alias_model", "alias_channels", "alias_vision",
                    "alias_move", "alias_add", "alias_billing", "alias_thinking",
                    "role_chain", "aux_chain", "escalation",
                    "free_alias_cap_overflow"):
            self.assertIn(f"'{key}'", self.src,
                          f"raw save key {key!r} missing — payload may have been humanised")

    def test_config_keys_still_written_raw(self) -> None:
        # The save() helper forwards `key` unchanged; humanLabel must not wrap it.
        self.assertIn("const res = await onSave(key, value, servedModels)", self.src)


if __name__ == "__main__":
    unittest.main()