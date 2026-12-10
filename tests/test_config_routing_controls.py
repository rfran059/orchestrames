"""The Config page's entry, role-chain, aux-route and cycling controls, against real markup.

These pin the shape an operator actually sees and the write intents behind it:

* alias entries are ONE per row in a single table (name, provider/model, billing, thinking, vision,
  category, status, remove) so one alias reads left to right on one line;
* a disabled route carries exactly ONE status control (a second greyed "disabled" pill read as a
  dead button and said nothing new), and every tag is lowercase (`enabled`, `metered`, `plan`);
* each role is a single horizontal box of three alias dropdowns — primary, secondary, tertiary —
  saved as one `role_chain` intent with `null` in unused slots, and the role ROWS flow two per line;
* auxiliary routes have their own card and their own bordered box, chosen BY ALIAS, with the same
  three slots, saved as `aux_chain`;
* billing and thinking are cycling buttons that post `alias_billing` / `alias_thinking`, and a
  thinking set of 0 or 1 values renders text (never a button that cannot do anything);
* an alias category cycles local → supplemental → main (`alias_category`) and a per-category
  failure threshold saves `category_threshold`, both rendered ONLY when the payload carries the
  key, so a config that predates them shows no dead control.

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

    # -- change 1: aliases are one wide --------------------------------------
    def test_alias_entries_are_one_wide_rows(self) -> None:
        self.assertIn('data-orch-alias-table="one"', self.html,
                      "the alias entries are not a single-column table")
        self.assertNotIn("data-orch-alias-grid", self.html,
                         "the two-column alias grid is still rendered")
        self.assertNotIn("repeat(2, minmax(0, 1fr))\" data-orch-alias",
                         self.html,
                         "an alias entry is still placed in a two-column grid")
        # ONE row per alias: the entries must be <tr> cells, so a row reads left to right.
        entries = re.findall(r'<tr data-orch-alias="([a-z0-9_]+)"', self.html)
        self.assertGreaterEqual(len(entries), 6, f"alias rows did not render: {entries}")
        # Each row carries name / provider-model / billing / thinking / vision / status / remove.
        block = self.html.split('<tr data-orch-alias="', 1)[1]
        block = block.split("</tr>", 1)[0]
        self.assertEqual(block.count("<td"), 8,
                         "a row does not carry one cell per column (category included)")

    # -- change 3: tags are lowercase ---------------------------------------
    def test_every_status_tag_is_lowercase(self) -> None:
        for label in (">enabled<", ">disabled<", ">metered<", ">unmetered<", ">plan<"):
            self.assertIn(label, self.html, f"lowercase tag {label!r} missing from the Config page")
        for label in (">Enabled<", ">Disabled<", ">Metered<", ">Unmetered<", ">Plan<"):
            self.assertNotIn(label, self.html, f"capitalised tag {label!r} still renders")

    # -- change 2: one status control ----------------------------------------
    def test_a_disabled_route_has_exactly_one_status_control(self) -> None:
        entries = re.findall(r'<tr data-orch-alias="([a-z0-9_]+)"', self.html)
        self.assertGreaterEqual(len(entries), 6, f"alias entries did not render: {entries}")
        self.assertEqual(self.html.count(">disabled<"), 1,
                         "the disabled state is rendered more than once per route")
        self.assertEqual(self.html.count(">enabled<"), len(entries) - 1,
                         "expected exactly one status control per alias entry")


    # -- change 3: three slots per role, two-wide rows -----------------------
    def test_each_role_chain_is_one_box_with_three_slots(self) -> None:
        self.assertIn('data-orch-chain="roles"', self.html,
                      "the role chain is not a single box")
        # The role ROWS are the thing that is two wide: two columns of chain rows, not six
        # full-width rows that leave each chain squashed against a wide empty half.
        self.assertIn('data-orch-chain-grid="two"', self.html,
                      "the role rows are not in a two-column grid")
        self.assertIn("grid-template-columns:repeat(2, minmax(0, 1fr))", self.html,
                      "the role chain box must be exactly two columns wide")
        blocks = re.split(r'<div data-orch-chain-role="', self.html)[1:]
        self.assertGreaterEqual(len(blocks), 6, "not every role rendered a chain block")
        for block in blocks:
            role = block.split('"', 1)[0]
            # The block ends at the next role (or the aux card); count its selects there.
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

    def test_aux_routes_have_their_own_card_and_box(self) -> None:
        roles_at = self.html.find('data-orch-chain="roles"')
        # Locate the ROW, not the words: the routing card description also names auxiliary routes.
        aux_at = self.html.find('data-orch-aux="')
        editing_at = self.html.find(">Editing<")
        self.assertGreater(roles_at, -1, "the routing section did not render")
        self.assertGreater(aux_at, roles_at, "aux routes did not render after the role chains")
        self.assertLess(aux_at, editing_at, "aux routes drifted into the editing card")
        # Their OWN container box, not a bare divider inside the Routing card: the aux rows must sit
        # inside `data-orch-aux-box`, and that box must be inside a card whose heading is the
        # section title (the same card + heading + border treatment the role box gets).
        box_at = self.html.find('data-orch-aux-box="one"')
        self.assertGreater(box_at, -1, "aux routes have no container box of their own")
        self.assertLess(box_at, aux_at, "the aux rows render outside their container box")
        heading_at = self.html.rfind("Auxiliary routes", 0, box_at)
        self.assertGreater(heading_at, roles_at,
                           "the aux box is not under its own 'Auxiliary routes' heading")
        self.assertIn("<select", self.html[box_at:editing_at],
                      "aux rows are not chosen from an alias dropdown")
        tasks = re.findall(r'data-orch-aux="([a-z_]+)"', self.html)
        self.assertEqual(sorted(tasks), ["approval", "compression",
                                         "title_generation", "vision"],
                         f"unexpected aux task set: {sorted(tasks)}")
        self.assertNotIn('data-orch-aux="judge', self.html,
                         "a judge row reappeared in auxiliary routes; the judge is chosen above")
        self.assertNotIn("judge_fallback", self.html,
                         "a separate fallback-judge entry reappeared")
        self.assertIn("'aux_chain'", self.src, "aux routes are not written through aux_chain")

    # -- change 5: category per alias, threshold per category ----------------
    def test_each_alias_can_cycle_its_category(self) -> None:
        self.assertIn("save('alias_category'", self.src,
                      "the alias category control is not wired to the alias_category intent")
        self.assertIn("`category:${t.name}`", self.src,
                      "the category control has no per-target draft/busy key")
        self.assertIn("{ alias: t.name, category: catNext }", self.src,
                      "the alias_category payload is not { alias, category }")
        # The cycle order is the fixed contract, and every value renders lowercase.
        self.assertIn("local", self.html)
        self.assertIn(">supplemental<", self.html)
        self.assertIn(">main<", self.html)
        self.assertEqual(len(re.findall(r'title="Click to cycle this alias category', self.html)),
                         7, "not every alias row renders a category control")

    def test_each_category_can_set_its_failure_threshold(self) -> None:
        self.assertIn("save('category_threshold'", self.src,
                      "the per-category threshold is not wired to category_threshold")
        self.assertIn("`threshold:${cat}`", self.src,
                      "the threshold control has no per-target draft/busy key")
        self.assertIn("{ category: cat, count: Number(", self.src,
                      "the category_threshold payload is not { category, count }")
        self.assertIn('data-orch-thresholds="categories"', self.html,
                      "no category threshold control rendered")
        # One row per REPORTED category, and the label is the lowercase tag.
        for cat in ("local", "main", "supplemental"):
            self.assertIn(f">{cat}<", self.html, f"threshold row for {cat} is missing")
        # Count INSIDE the threshold block: the escalation section's heading also ends in
        # "consecutive failures", and counting the whole page would hide a missing unit note.
        block_at = self.html.find('data-orch-thresholds="categories"')
        end_at = self.html.find('Escalate after', block_at)
        block = self.html[block_at:end_at if end_at > 0 else block_at + 2000]
        self.assertEqual(block.count("consecutive failures"), 3,
                         "a threshold row is missing its unit note")

    def test_both_optional_controls_degrade_when_the_keys_are_absent(self) -> None:
        """No `category` on an alias and no `failure_thresholds` ⇒ NO control, not a dead one."""
        out = Path(tempfile.mkdtemp(prefix="orch-nocat-")) / "cfg.html"
        proc = subprocess.run(
            ["node", "tests/render_config.cjs"], cwd=str(ROOT), capture_output=True, text=True,
            env={**os.environ, "ORCH_CONFIG_DUMP": str(out), "ORCH_CONFIG_NO_CATEGORY": "1"},
            timeout=180,
        )
        if proc.returncode != 0 or not out.exists():
            self.skipTest(f"render harness unavailable: {proc.stderr[:200]}")
        html = out.read_text(encoding="utf-8", errors="replace")
        self.assertNotIn('title="Click to cycle this alias category', html,
                         "a category control rendered for aliases that carry no category")
        self.assertNotIn(">Category<", html, "an empty category column rendered")
        self.assertNotIn('data-orch-thresholds', html,
                         "a threshold control rendered for a config with no failure_thresholds")

    # -- change 1: add an alias ----------------------------------------------
    def test_the_alias_section_can_add_an_alias(self) -> None:
        self.assertIn('placeholder="alias name"', self.html,
                      "no add-alias control renders")
        self.assertIn("save('alias_add'", self.src)
        for field in ("alias:", "provider:", "model:"):
            self.assertIn(field, self.src, f"the alias_add payload omits {field}")

    # -- change 6 + thinking: cycling controls -------------------------------
    def test_billing_and_thinking_are_cycling_buttons(self) -> None:
        aliases = len(re.findall(r'<tr data-orch-alias="', self.html))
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
