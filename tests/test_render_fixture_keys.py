"""The render fixture must feed the payload shape the backend actually emits.

The fixture fed `default_tier`, `local_offline_tier`, `free_tier_cap_overflow`,
`free_tier_monthly_cap` and `free_tier_cap_period` — the PRE-RENAME spellings. `dashboard/_aggregate.py`
stopped emitting them (it builds `default_alias`, `local_offline_alias`, `free_alias_*`) and
`desktop/plugin.js` reads only the alias spellings, so the harness was rendering a payload that
cannot occur.

Measured consequence: with the tier keys the Config header rendered "default alias —" instead of
"default alias qwen4", and every `<select>` lost its `selected` attribute, so all five dropdowns
displayed their FIRST option — "refuse work" for the overflow picker, the wrong primary model for the
role chain. Every assertion about those controls was being made against a wrong render.

Keys that remain only in the source as back-compat READS are allowlisted by
`test_no_stale_tier_words.py` and are correct there; this test is about the payload the UI is handed.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HARNESS = ROOT / "tests" / "render_config.cjs"
PLUGIN_JS = ROOT / "desktop" / "plugin.js"
AGGREGATE = ROOT / "dashboard" / "_aggregate.py"

# The payload keys the UI is entitled to read, and the retired spellings that must not be fed.
LIVE_KEYS = ("default_alias", "free_alias_cap_overflow", "free_alias_monthly_cap",
             "free_alias_cap_period", "category_classes", "failure_thresholds",
             "role_chain", "aux_chain")
RETIRED_KEYS = ("default_tier", "local_offline_tier", "free_tier_cap_overflow",
                "free_tier_monthly_cap", "free_tier_cap_period",
                # Removed from the Config surface entirely: the local->offline box, the global
                # context override, the judge budget cap and the legacy escalation block.
                "local_offline_alias", "local_context_window", "escalation", "sol_budget")


class RenderFixtureUsesLiveKeysTests(unittest.TestCase):
    def _render(self) -> str:
        out = Path(tempfile.mkdtemp(prefix="fixture_pin_")) / "dump.html"
        subprocess.run(["node", "tests/render_config.cjs"], cwd=str(ROOT), check=True,
                       capture_output=True, text=True,
                       env={**os.environ, "ORCH_CONFIG_DUMP": str(out)})
        self.assertTrue(out.exists(), "the harness did not write a dump")
        return out.read_text(encoding="utf-8", errors="replace")

    def test_the_backend_emits_the_alias_keys_not_the_tier_keys(self) -> None:
        """Precondition: the live payload really did move. If this fails, the fixture change is wrong."""
        src = AGGREGATE.read_text(encoding="utf-8", errors="replace")
        for key in LIVE_KEYS:
            self.assertIn(f'"{key}"', src, f"the backend no longer emits {key}")
        # The removed surface must not be WRITTEN as a payload key: no `"local_offline_alias":`.
        for dead in ("local_offline_alias", "local_context_window", "sol_budget_per_day",
                     "sol_budget_per_week"):
            self.assertNotIn(f'"{dead}":', src, f"the backend still emits the removed key {dead}")

    def test_the_ui_reads_the_alias_keys(self) -> None:
        """The UI must actually consume what the fixture now feeds."""
        js = PLUGIN_JS.read_text(encoding="utf-8", errors="replace")
        for key in ("default_alias", "free_alias_cap_overflow", "aux_chain", "failure_thresholds",
                    "category_classes"):
            self.assertIn(key, js, f"plugin.js does not read {key}")
        # The local->offline box was REMOVED from the page: nothing may read its key any more.
        self.assertNotIn("local_offline_alias", js,
                         "plugin.js still reads the removed local->offline setting")

    def test_the_fixture_does_not_feed_retired_tier_keys(self) -> None:
        """No CODE in the fixture may set a retired key.

        Comment lines are skipped: the fixture documents WHY these keys were replaced, and that
        explanation has to be able to name them. Scanning raw text made the comment itself the
        offender — a guard that fails on its own rationale is a guard nobody will keep.
        """
        fixture = HARNESS.read_text(encoding="utf-8", errors="replace")
        code = "\n".join(
            ln for ln in fixture.splitlines()
            if not ln.lstrip().startswith(("//", "*", "/*"))
        )
        for key in RETIRED_KEYS:
            # A retired KEY is `key:` at a property position. A plain substring would also match
            # `task_escalation_enabled` / `escalations`, which are live, unrelated fields.
            self.assertIsNone(
                re.search(rf"\b{re.escape(key)}\s*:", code),
                f"the fixture still feeds {key}, which the backend no longer emits")

    def test_the_rendered_default_alias_select_is_not_blank(self) -> None:
        """The concrete symptom of the defect: the default-alias select must show qwen4.

        The removed "Effective configuration" bar used to print `default alias qwen4`; without
        that bar the same proof lives in the Guardrails select — a dead payload key would leave the
        select on its first option instead of the configured `default_alias`.
        """
        html = self._render()
        self.assertIsNotNone(
            re.search(r'default alias</span>\s*<select[^>]*>\s*<option value="qwen4"[^>]*selected=""',
                      html),
            "the default-alias select must render the configured qwen4 as selected; a first-option "
            "fallback means the fixture fed a key the UI cannot read")

    def test_the_rendered_selects_keep_their_selected_option(self) -> None:
        """With dead keys every dropdown fell back to its first option."""
        html = self._render()
        self.assertGreaterEqual(
            html.count('selected=""'), 3,
            "the overflow and role-chain dropdowns must render their configured value as selected; "
            "zero or few selected options means the payload keys are not being read")

    def test_the_harness_still_reports_a_clean_render(self) -> None:
        r = subprocess.run(["node", "tests/render_config.cjs"], cwd=str(ROOT),
                           capture_output=True, text=True, check=True)
        stats = json.loads(r.stdout.strip().splitlines()[-1])
        self.assertFalse(stats["leaks"], "the render must not leak undefined values into the markup")
        # 6 roles + 4 aux entries, 4 dropdowns each, plus judge/category/add controls.
        self.assertGreaterEqual(stats["selects"], 45)


if __name__ == "__main__":
    unittest.main()
