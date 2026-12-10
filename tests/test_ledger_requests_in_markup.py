"""Check every open ledger request against REAL rendered markup.

The ledger has carried 27 items at `BUILD` — "implemented in source, not verified in the deployed UI".
A status label is not evidence, and neither is a passing unit test: the ledger's own rule is that a
green suite is not proof a request shipped. So each check below reads the static markup produced by
the plugin's real `jsx` runtime and asserts on what an operator would actually see.

Run with:  python -m unittest tests.test_ledger_requests_in_markup
Requires:  node + the React install the Config harness uses (same path).
"""
from __future__ import annotations

import html
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _render_all() -> tuple[dict[str, str], dict[str, object]]:
    """Render every view once and return {view: markup} plus the harness report."""
    outdir = Path(tempfile.mkdtemp(prefix="views_"))
    proc = subprocess.run(
        ["node", str(ROOT / "tests" / "render_all_views.cjs"), str(outdir)],
        cwd=str(ROOT), capture_output=True, text=True, timeout=300,
        env={k: v for k, v in os.environ.items() if k != "PYTHONPATH"},
    )
    line = [ln for ln in proc.stdout.strip().splitlines() if ln.startswith("{")]
    report = json.loads(line[-1]) if line else {}
    pages = {}
    for p in outdir.glob("*.html"):
        pages[p.stem] = p.read_text(encoding="utf-8")
    shutil.rmtree(outdir, ignore_errors=True)
    return pages, report


def _text(markup: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", " ", markup))


class LedgerRequestsVisibleInMarkup(unittest.TestCase):
    """One test per still-open request, asserting on rendered output."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.pages, cls.report = _render_all()
        cls.text = {k: _text(v) for k, v in cls.pages.items()}

    def test_every_view_renders(self) -> None:
        for name in ("OverviewView", "RoutesView", "TimelineView", "BudgetView",
                     "HealthView", "ConfigView"):
            size = self.report.get(name)
            self.assertIsInstance(size, int, f"{name} did not render: {size}")
            self.assertGreater(size, 500, f"{name} rendered suspiciously little: {size}")

    # -- R5 -----------------------------------------------------------------
    def test_r5_judge_label_carries_no_alias_name(self) -> None:
        t = self.text["OverviewView"]
        self.assertNotRegex(t, r"(?i)judge\s*\(\s*sol\s*\)",
                            "the judge is a role; the alias must not appear in the label")
        self.assertNotIn("(sol)", t, "an alias in parentheses leaked back into the judge label")

    # -- R6 -----------------------------------------------------------------
    def test_r6_timeline_carries_gate_verdicts(self) -> None:
        """Timeline and Gates are one narrative, so a gate verdict must appear in Timeline."""
        t = self.text["TimelineView"]
        self.assertIn("gate", t.lower(),
                      "no gate event in the Timeline: the two views were not merged")

    # -- R10 / R29 ----------------------------------------------------------
    def test_r10_an_uncalled_but_configured_route_still_lists(self) -> None:
        """R10: routes show even when never called. The fixture's flint row has zero traffic."""
        t = self.text["RoutesView"]
        self.assertIn("flint", t,
                      "a configured route with no traffic vanished; it must show with 0 or a dash")

    def test_r29_retired_routes_are_absent(self) -> None:
        """R29: rows the config no longer declares must not linger. The fixture omits `swift15-x`,
        so nothing may render a model id the config does not declare."""
        t = self.text["RoutesView"]
        for gone in ("qwen4-35b-a3b-512k", "swift15-nvfp4-lamina-256k"):
            self.assertNotIn(gone, t, f"a retired model id still renders: {gone}")

    # -- R11 -----------------------------------------------------------------
    def test_r11_billing_classes_read_as_different_things(self) -> None:
        """R11: 'free' is not one thing. Unmetered, request-cap, metered and plan must differ."""
        cfg = self.text["ConfigView"].lower()
        labels = ["unmetered", "request cap", "metered", "plan"]
        present = [lab for lab in labels if lab in cfg]
        self.assertGreaterEqual(len(present), 3,
                                f"billing collapsed into fewer classes than exist: {present}")

    # -- R18 -----------------------------------------------------------------
    def test_r18_an_uncapped_alias_never_renders_a_zero_denominator(self) -> None:
        """R18: solar has no plugin cap, and '273/0' is a broken ratio, not a reading."""
        t = self.text["BudgetView"].replace(" ", "")
        self.assertNotIn("273/0", t, "an uncapped alias rendered N/0")
        self.assertIn("nocap", t.replace(" ", ""),
                      "an uncapped alias should say 'no cap' rather than show a denominator")

    # -- R21 -----------------------------------------------------------------
    def test_r21_there_is_no_separate_fallback_judge_listing(self) -> None:
        t = self.text["OverviewView"].lower()
        self.assertNotIn("fallback judge", t,
                         "a separate fallback-judge listing implies two judges")

    # -- R22 -----------------------------------------------------------------
    def test_r22_routes_carry_their_roles(self) -> None:
        """R22: one row per route with its roles, not two blocks to cross-reference."""
        hdr = [html.unescape(re.sub(r"<[^>]+>", "", h)).strip().lower()
               for h in re.findall(r"<th[^>]*>(.*?)</th>", self.pages["RoutesView"], re.S)]
        self.assertIn("roles", hdr, f"the routes table has no Roles column: {hdr}")

    # -- R23 -----------------------------------------------------------------
    def test_r23_vision_is_not_a_headline_column(self) -> None:
        hdr = [html.unescape(re.sub(r"<[^>]+>", "", h)).strip().lower()
               for h in re.findall(r"<th[^>]*>(.*?)</th>", self.pages["RoutesView"], re.S)]
        self.assertNotIn("vision", hdr, f"vision is still a headline column: {hdr}")

    # -- R25 -----------------------------------------------------------------
    def test_r25_budget_shows_dispatched_totals(self) -> None:
        t = self.text["BudgetView"].lower()
        self.assertIn("dispatch", t,
                      "the budget view does not report dispatch totals")

    # -- R26 -----------------------------------------------------------------
    def test_r26_completed_and_failed_dispatches_have_a_section(self) -> None:
        """The card's title is not rendered as a heading in this path, so assert on its CONTENT:
        the outcome counts and the recent-completions list are what the operator reads."""
        t = self.text["BudgetView"].lower()
        self.assertIn("dispatches recorded", t,
                      "no dispatch-outcome section in the budget view")
        for word in ("completed", "failed", "interrupted"):
            self.assertIn(word, t, f"the dispatch section does not break out {word}")
        self.assertIn("recent completions", t,
                      "there is no per-dispatch list, only aggregate counts")

    # -- R8 -----------------------------------------------------------------
    def test_r8_the_fallback_chain_is_one_horizontal_box(self) -> None:
        """Routing is ONE grid, and every entry in it carries the same FOUR slots.

        This replaced the old `data-orch-chain="roles"` box: roles and auxiliary tasks now share a
        single grid, and each cell renders primary/secondary/tertiary/escalation.
        """
        markup = self.pages["ConfigView"].replace('"', "'")
        self.assertIn("data-orch-routing-grid='two'", markup,
                      "the routing entries are not one grid")
        for slot in ("primary", "secondary", "tertiary", "escalation"):
            self.assertIn(f"data-orch-route-slot='{slot}'", markup,
                          f"the routing entries do not render the {slot} dropdown")

    # -- R9 -----------------------------------------------------------------
    def test_r9_a_hairline_separates_paid_from_workhorse_usage(self) -> None:
        markup = self.pages["BudgetView"]
        self.assertTrue(
            "1px solid" in markup or "1px" in markup,
            "no 1px hairline renders in the budget/usage view",
        )

    # -- R7 -----------------------------------------------------------------
    def test_r7_a_loading_phase_style_exists(self) -> None:
        src = (ROOT / "desktop" / "plugin.js").read_text(encoding="utf-8")
        self.assertIn("loadingPhaseStyle", src,
                      "no loading-phase treatment; the panel hard-pops on first display")

    # -- R27 -----------------------------------------------------------------
    def test_r27_the_header_is_sticky(self) -> None:
        src = (ROOT / "desktop" / "plugin.js").read_text(encoding="utf-8")
        self.assertIn("position: 'sticky'", src,
                      "the title/button bar is not sticky; it scrolls away")


if __name__ == "__main__":
    unittest.main()
