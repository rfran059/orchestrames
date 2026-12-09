"""The Config page's entry, role-chain, aux-route and cycling controls, against real markup.

These pin the shape an operator actually sees and the write intents behind it:

* alias entries are TWO per row (a third column squeezed the model field to a few characters);
* a disabled route carries exactly ONE status control (a second greyed "disabled" pill read as a
  dead button and said nothing new);
* each role is a single horizontal box of three alias dropdowns — primary, secondary, tertiary —
  saved as one `role_chain` intent with `null` in unused slots;
* auxiliary routes live in the same Routing section behind a visible divider, chosen BY ALIAS,
  with the same three slots, saved as `aux_chain`;
* billing and thinking are cycling buttons that post `alias_billing` / `alias_thinking`, and a
  thinking set of 0 or 1 values renders text (never a button that cannot do anything).

Like the rest of the desktop suite this is a contract over the rendered markup and the source: the
page is a React tree built with `jsx()` calls, so there is no component to instantiate.
"""
from __future__ import annotations

import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PLUGIN_JS = ROOT / "desktop" / "plugin.js"


def _src() -> str:
    return PLUGIN_JS.read_text(encoding="utf-8", errors="replace")


class ConfigControlsMarkup(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        out = Path(tempfile.mkdtemp(prefix="orch-ctl-")) / "cfg.html"
        proc = subprocess.run(
            ["node", "tests/render_config.cjs"], cwd=str(ROOT), capture_output=True, text=True,
            env={**os.environ, "ORCH_CONFIG_DUMP": str(out)}, timeout=180,
        )
        if proc.returncode != 0 or not out.exists():
            raise unittest.SkipTest(f"render harness unavailable: {proc.stderr[:200]}")
        cls.html = out.read_text(encoding="utf-8", errors="replace")
        cls.src = _src()

    # -- change 4: two wide ---------------------------------------------------
    def test_alias_entries_are_two_per_row(self) -> None:
        self.assertIn('data-orch-alias-grid="two"', self.html,
                      "the alias entry grid is not marked as a two-column grid")
        self.assertIn("grid-template-columns:repeat(2, minmax(0, 1fr))", self.html,
                      "entry cards must be exactly two per row, not auto-fit thirds")

    # -- change 2: one status control ----------------------------------------
    def test_a_disabled_route_has_exactly_one_status_control(self) -> None:
        entries = re.findall(r"<div data-orch-alias=\"([a-z0-9_]+)\"", self.html)
        self.assertGreaterEqual(len(entries), 6, f"alias entries did not render: {entries}")
        self.assertEqual(self.html.count(">Disabled<"), 1,
                         "the disabled state is rendered more than once per route")
        self.assertEqual(self.html.count(">Enabled<"), len(entries) - 1,
                         "expected exactly one status control per alias entry")

    # -- change 3: three slots per role, one horizontal box -------------------
    def test_each_role_chain_is_one_box_with_three_slots(self) -> None:
        self.assertIn('data-orch-chain="roles"', self.html,
                      "the role chain is not a single box")
        blocks = re.split(r'<div data-orch-chain-role="', self.html)[1:]
        self.assertGreaterEqual(len(blocks), 6, "not every role rendered a chain block")
        for block in blocks:
            role = block.split('"', 1)[0]
            body = block.split('data-orch-chain-role')[0]
            # The block ends at the next role (or the aux divider); count its selects there.
            body = re.split(r'<div data-orch-chain-role="|Auxiliary routes', block)[0]
            self.assertEqual(body.count("<select"), 3,
                             f"{role} does not render primary/secondary/tertiary dropdowns")
            self.assertEqual(body.count("→"), 2, f"{role} chain has no arrows between hops")
        self.assertIn("'role_chain'", self.src,
                      "the role chain is not written through the role_chain intent")

    # -- change 5: aux routes inside the routing section, by alias ------------
    def test_the_judge_is_one_alias_dropdown_above_the_role_chains(self) -> None:
        self.assertEqual(self.html.count('data-orch-judge="judge"'), 1,
                         "the judge control is missing or rendered twice")
        block = self.html.split('data-orch-judge="judge"', 1)[1]
        block = block.split('data-orch-chain="roles"', 1)[0]
        self.assertIn("<select", block, "the judge is not chosen from an alias dropdown")
        self.assertNotIn("<input", block, "the judge must be picked from the alias table, not typed")
        self.assertIn("never spawned as a subagent", block,
                      "the judge note does not say it runs in the judge role")
        self.assertIn("save('judge_alias'", self.src,
                      "the judge dropdown is not wired to the judge_alias intent")
        self.assertIn("saving === 'judge_alias'", self.src,
                      "the judge control has no matching busy token")

    def test_aux_routes_sit_below_the_divider_in_the_routing_section(self) -> None:
        roles_at = self.html.find('data-orch-chain="roles"')
        # Locate the ROW, not the words: the card description also names auxiliary routes.
        aux_at = self.html.find('data-orch-aux="')
        editing_at = self.html.find(">Editing<")
        self.assertGreater(roles_at, -1, "the routing section did not render")
        self.assertGreater(aux_at, roles_at, "aux routes are not inside the routing section")
        self.assertLess(aux_at, editing_at, "aux routes drifted into the editing card")
        tasks = re.findall(r'data-orch-aux="([a-z_]+)"', self.html)
        self.assertEqual(sorted(tasks), ["approval", "compression",
                                         "title_generation", "vision"],
                         f"unexpected aux task set: {sorted(tasks)}")
        self.assertNotIn('data-orch-aux="judge', self.html,
                         "a judge row reappeared in auxiliary routes; the judge is chosen above")
        self.assertNotIn("judge_fallback", self.html,
                         "a separate fallback-judge entry reappeared")
        self.assertIn("'aux_chain'", self.src, "aux routes are not written through aux_chain")

    # -- change 1: add an alias ----------------------------------------------
    def test_the_alias_section_can_add_an_alias(self) -> None:
        self.assertIn('placeholder="alias name"', self.html,
                      "no add-alias control renders")
        self.assertIn("save('alias_add'", self.src)
        for field in ("alias:", "provider:", "model:"):
            self.assertIn(field, self.src, f"the alias_add payload omits {field}")

    # -- change 6 + thinking: cycling controls -------------------------------
    def test_billing_and_thinking_are_cycling_buttons(self) -> None:
        aliases = len(re.findall(r"<div data-orch-alias=", self.html))
        self.assertEqual(self.html.count('title="Click to cycle the billing class"'), aliases,
                         "not every alias renders a cycling billing control")
        self.assertIn("save('alias_billing'", self.src)
        self.assertIn("`billing:${t.name}`", self.src,
                      "the billing control has no per-target busy token")
        self.assertIn("save('alias_thinking'", self.src)
        self.assertIn("`thinking:${t.name}`", self.src,
                      "the thinking control has no per-target busy token")
        # Billing classes are raw tokens; the rendered label must be the human form.
        for raw in ("request_cap", "usage_cap"):
            self.assertNotIn(raw, self.html, f"raw billing token {raw!r} leaked into markup")

    def test_a_thinking_set_that_cannot_cycle_renders_text(self) -> None:
        # Two fixture aliases declare an EMPTY thinking_options set.
        self.assertEqual(self.html.count(">n/a<"), 2,
                         "an alias whose provider ignores thinking must render n/a, not a button")
        self.assertEqual(self.html.count('title="Click to cycle the thinking effort"'), 5,
                         "a dead thinking button rendered for a set it cannot cycle")


if __name__ == "__main__":
    unittest.main()
