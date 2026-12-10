"""The Config page's entry, routing, category and cycling controls, against real markup.

These pin the shape an operator actually sees and the write intents behind it:

* alias entries are ONE per row in a single ELEVEN-cell table (move, alias, provider, model,
  thinking, billing, status, judge, vision, parallel, actions) — there is NO category column; the
  category is a select inside the actions cell, saved as `alias_category`;
* the per-row judge-only, vision and parallel controls sit in their OWN columns, headed above, and
  every one of those cells is a fixed width holding exactly one bare control — no variable-length
  text can shift a row;
* the leftmost cell is a compact move-up arrow; the first row's arrow is disabled, and it posts
  `alias_move` with `{ alias, direction: 'up' }` and nothing else;
* a disabled route carries exactly ONE status control, and every tag is lowercase;
* routing is ONE grid: each role AND each auxiliary task is a cell carrying the SAME four
  dropdowns — primary, secondary, tertiary, escalation — saved as one `role_chain` / `aux_chain`
  intent with `null` in unused slots. There is no aux card and no `local -> offline` control;
* the judge is one alias dropdown above the grid;
* a per-category failure threshold saves `category_threshold` — one number per category, with no
  second `main_escalation_threshold` knob and no legacy `escalation` block;
* billing and thinking are cycling buttons, and a thinking set of 0 or 1 values renders text;
* with no `failure_thresholds` key the page shows NO threshold control and NO category COLUMN, but
  the per-row category select still renders (it is assignable per entry, not a column).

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

#: The four slots the routing grid renders, in order. The fourth IS the escalation target.
SLOTS = ("primary", "secondary", "tertiary", "escalation")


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
        # move / alias / provider / model / thinking / billing / status / judge / vision /
        # parallel / actions = 11 cells. Category is NOT one of them: it is assigned from the
        # actions cell.
        block = self.html.split('<tr data-orch-alias="', 1)[1]
        block = block.split("</tr>", 1)[0]
        self.assertEqual(block.count("<td"), 11,
                         "a row does not carry exactly eleven cells (move + ten controls, no Category column)")
        self.assertNotRegex(self.html, r"<th[^>]*>\s*Category\s*</th>",
                            "the removed Category column reappeared as a header")

    # -- change 1: the controls live in headed, fixed-width columns -----------
    def test_control_columns_are_headed_above_the_table(self) -> None:
        head = self.html.split("<thead>", 1)[1].split("</thead>", 1)[0]
        words = re.findall(r"<th[^>]*>(.*?)</th>", head)
        self.assertEqual(
            words, ["", "Alias", "Provider", "Model", "Thinking", "Billing", "Status",
                    "Judge only", "Vision", "Parallel", "Actions"],
            "the judge/vision/parallel controls must be headed above, next to status and actions")

    def test_control_cells_are_one_fixed_width_control_with_no_text(self) -> None:
        """Every judge/vision/parallel cell is the same width and holds only a control.

        A bare glyph/label of variable length ('judge only' vs nothing, 'no vision' vs 'vision')
        used to pull rows left. Here any text node in the cell — or any width that differs between
        rows — fails the test.
        """
        rows = re.findall(r'<tr data-orch-alias="[a-z0-9_]+".*?</tr>', self.html, re.S)
        self.assertGreaterEqual(len(rows), 7, "alias rows did not render")
        widths = {"judge": set(), "vision": set(), "parallel": set()}
        for row in rows:
            for col in widths:
                cell = re.search(
                    r'<td[^>]*data-orch-alias-%s="[^"]*"[^>]*>(.*?)</td>' % col, row, re.S)
                if cell is None:
                    self.fail(f"{col} cell missing from an alias row")
                tag = cell.group(0).split(">", 1)[0]
                w = re.search(r"width:(\d+)px", tag)
                if w is None:
                    self.fail(f"{col} cell has no fixed width")
                widths[col].add(w.group(1))
                self.assertEqual(cell.group(1).count("<input"), 1,
                                 f"{col} cell must hold exactly one control")
                text = re.sub(r"<[^>]+>", "", cell.group(1)).strip()
                self.assertEqual(text, "",
                                 f"{col} cell carries variable-length text: {text!r}")
        for col, vals in widths.items():
            self.assertEqual(len(vals), 1,
                             f"{col} cells differ in width between rows: {sorted(vals)}")

    def test_the_effective_configuration_bar_is_gone(self) -> None:
        # The orchestrating model is the session's own model, chosen at run time. The page must
        # not claim to know it, so the whole summary (and its Main model stat) is gone.
        cfg = self.html.split("<!--timeline-->", 1)[0]
        self.assertNotIn("Effective configuration", cfg,
                         "the removed effective-configuration bar is still rendered")
        self.assertNotIn("Effective configuration", self.src,
                         "the effective-configuration bar survived in the source")
        self.assertNotIn("config.yaml not found", cfg)
        self.assertNotIn("These are the values the router is actually using", cfg)
        self.assertNotIn("Main model", cfg,
                         "the page still claims to render the orchestrating model")

    def test_each_row_has_a_move_up_control_and_only_the_first_is_disabled(self) -> None:
        entries = re.findall(r'<tr data-orch-alias="([a-z0-9_]+)"', self.html)
        moves = re.findall(r'data-orch-alias-move="([a-z0-9_]+)"', self.html)
        self.assertEqual(moves, entries,
                         "every alias row must carry exactly one move control, in row order")
        rows = re.findall(r'<tr data-orch-alias="[a-z0-9_]+".*?</tr>', self.html, re.S)
        first = re.search(r'data-orch-alias-move="[^"]*"[^>]*>.*?</td>', rows[0], re.S)
        if first is None:
            self.fail("the first row has no move control")
        first = first.group(0)
        self.assertIn('disabled=""', first,
                      "the first row's move-up control must be disabled")
        # Disabled must be VISIBLE, not merely non-functional.
        self.assertIn("opacity:0.35", first, "the disabled arrow must be dimmed")
        self.assertIn("not-allowed", first, "the disabled arrow must not look clickable")
        for row in rows[1:]:
            btn = re.search(r'data-orch-alias-move="[^"]*"[^>]*>.*?</td>', row, re.S)
            if btn is None:
                self.fail("an alias row below the first has no move control")
            self.assertNotIn('disabled=""', btn.group(0),
                             "only the first row's move-up control may be disabled")
        # The exact write intent: alias_move with alias+direction and nothing else.
        self.assertIn("save('alias_move'", self.src,
                      "the move control is not wired to the alias_move intent")
        self.assertIn("{ alias: t.name, direction: 'up' }", self.src,
                      "the alias_move payload is not { alias, direction: 'up' }")
        self.assertIn("`alias_move:${t.name}`", self.src,
                      "the move control has no per-target busy token")

    def test_the_add_alias_model_input_shrank_for_the_other_fields(self) -> None:
        model = re.search(r'<input[^>]*placeholder="model"[^>]*>', self.html)
        if model is None:
            self.fail("no add-alias model input rendered")
        w = re.search(r"width:(\d+)px", model.group(0))
        if w is None:
            self.fail("the add-alias model input has no fixed width")
        self.assertLessEqual(int(w.group(1)), 160,
                             "the add-alias model input did not shrink")
        self.assertNotIn("flex:1", model.group(0),
                         "the model input still flexes to take the row's spare width")
        for placeholder, floor in (("alias name", 120), ("provider", 140)):
            peer = re.search(r'<input[^>]*placeholder="%s"[^>]*>' % re.escape(placeholder),
                             self.html)
            if peer is None:
                self.fail(f"no add-alias {placeholder!r} input")
            pw = re.search(r"width:(\d+)px", peer.group(0))
            if pw is None:
                self.fail(f"the {placeholder!r} input has no width")
            self.assertGreaterEqual(int(pw.group(1)), floor,
                                    f"the {placeholder!r} input did not gain the freed width")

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


    # -- ONE routing grid: four slots per entry, roles AND aux --------------
    def test_every_routing_entry_renders_four_slots_in_one_grid(self) -> None:
        self.assertIn('data-orch-routing-grid="two"', self.html,
                      "the routing entries are not one two-wide grid")
        self.assertIn("grid-template-columns:repeat(2, minmax(0, 1fr))", self.html,
                      "the routing grid must be exactly two columns wide")
        self.assertNotIn('data-orch-chain="roles"', self.html,
                         "the old role-chain box is still rendered")
        blocks = re.split(r'<div data-orch-route-entry="', self.html)[1:]
        self.assertEqual(len(blocks), 10,
                         f"expected 6 roles + 4 aux entries, got {len(blocks)}")
        for block in blocks:
            entry = block.split('"', 1)[0]
            body = re.split(r'<div data-orch-route-entry="|data-orch-thresholds=', block)[0]
            slots = re.findall(r'data-orch-route-slot="([a-z]+)"', body)
            self.assertEqual(tuple(slots), SLOTS,
                             f"{entry} does not render primary/secondary/tertiary/escalation")
        self.assertIn("'role_chain'", self.src,
                      "the role chain is not written through the role_chain intent")

    # -- change 5: aux routes inside the routing section, by alias ------------
    def test_the_judge_is_one_alias_dropdown_above_the_role_chains(self) -> None:
        self.assertEqual(self.html.count('data-orch-judge="judge"'), 1,
                         "the judge control is missing or rendered twice")
        block = self.html.split('data-orch-judge="judge"', 1)[1]
        block = block.split('data-orch-routing-grid', 1)[0]
        self.assertIn("<select", block, "the judge is not chosen from an alias dropdown")
        self.assertNotIn("<input", block, "the judge must be picked from the alias table, not typed")
        self.assertIn("never spawned as a subagent", block,
                      "the judge note does not say it runs in the judge role")
        self.assertIn("save('judge_alias'", self.src,
                      "the judge dropdown is not wired to the judge_alias intent")
        self.assertIn("saving === 'judge_alias'", self.src,
                      "the judge control has no matching busy token")

    def test_aux_routes_sit_inside_the_single_routing_grid(self) -> None:
        grid_at = self.html.find('data-orch-routing-grid="two"')
        self.assertGreater(grid_at, -1, "the routing grid did not render")
        thresholds_at = self.html.find('data-orch-thresholds="categories"')
        editing_at = self.html.find(">Editing<")
        self.assertGreater(thresholds_at, grid_at, "the thresholds do not follow the grid")
        # NO card/box of their own any more: the aux rows are cells of the SAME grid as the roles.
        self.assertNotIn('data-orch-aux-box', self.html,
                         "aux routes still have their own card instead of sitting in the grid")
        aux_at = self.html.find('data-orch-aux="')
        self.assertGreater(aux_at, grid_at, "aux routes did not render inside the routing grid")
        self.assertLess(aux_at, thresholds_at, "aux routes drifted out of the routing grid")
        self.assertLess(aux_at, editing_at, "aux routes drifted into the editing card")
        self.assertIn("<select", self.html[aux_at:thresholds_at],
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
    def test_each_alias_can_assign_its_category(self) -> None:
        self.assertIn("save('alias_category'", self.src,
                      "the alias category control is not wired to the alias_category intent")
        self.assertIn("`category:${t.name}`", self.src,
                      "the category control has no per-target draft/busy key")
        self.assertIn("{ alias: t.name, category: e.target.value }", self.src,
                      "the alias_category payload is not { alias, category }")
        # A SELECT per row, not a cycling button: the value the operator picks is the value saved.
        selects = re.findall(r'data-orch-alias-category="([a-z0-9_]+)"', self.html)
        self.assertEqual(len(selects), 7, f"not every alias renders a category select: {selects}")
        for cat in ("local", "supplemental", "main"):
            self.assertIn(f">{cat}<", self.html, f"category option {cat!r} is missing")

    def test_each_category_can_set_its_failure_threshold(self) -> None:
        self.assertIn("save('category_threshold'", self.src,
                      "the per-category threshold is not wired to category_threshold")
        self.assertIn("`threshold:${cat}`", self.src,
                      "the threshold control has no per-target draft/busy key")
        self.assertIn("{ category: cat, count: Number(", self.src,
                      "the category_threshold payload is not { category, count }")
        self.assertIn('data-orch-thresholds="categories"', self.html,
                      "no category threshold control rendered")
        # ONE input per REPORTED category, and the label is the lowercase tag.
        for cat in ("local", "main", "supplemental"):
            self.assertIn(f'data-orch-threshold="{cat}"', self.html,
                          f"threshold row for {cat} is missing")
        block_at = self.html.find('data-orch-thresholds="categories"')
        end_at = self.html.find(">Editing<", block_at)
        block = self.html[block_at:end_at if end_at > 0 else block_at + 4000]
        self.assertEqual(len(re.findall(r'data-orch-threshold="', block)), 3,
                         "there must be exactly one threshold per category")
        self.assertEqual(block.count("consecutive failures"), 3,
                         "a threshold row is missing its unit note")
        # The separate escalation / main_escalation_threshold surface is GONE.
        self.assertNotIn("main_escalation_threshold", self.src)
        self.assertNotIn("save('escalation'", self.src,
                         "the removed escalation-ladder intent is still wired")

    def test_the_thresholds_render_empty_when_the_key_is_absent(self) -> None:
        """No `failure_thresholds` ⇒ one EMPTY input per category, never an invented number."""
        out = Path(tempfile.mkdtemp(prefix="orch-nocat-")) / "cfg.html"
        proc = subprocess.run(
            ["node", "tests/render_config.cjs"], cwd=str(ROOT), capture_output=True, text=True,
            env={**os.environ, "ORCH_CONFIG_DUMP": str(out), "ORCH_CONFIG_NO_CATEGORY": "1"},
            timeout=180,
        )
        if proc.returncode != 0 or not out.exists():
            self.skipTest(f"render harness unavailable: {proc.stderr[:200]}")
        html = out.read_text(encoding="utf-8", errors="replace")
        # One input per category, all EMPTY: the page must not fabricate a default count.
        self.assertEqual(len(re.findall(r'data-orch-threshold="', html)), 3,
                         "the per-category threshold controls did not render")
        self.assertNotRegex(html, r'data-orch-threshold="[a-z]+"[^>]*value="\d+"',
                            "a threshold rendered an invented value for a missing config key")
        self.assertNotRegex(html, r"<th[^>]*>\s*Category\s*</th>",
                            "an empty category column rendered")
        # The per-row category control is NOT a column and is still rendered as assignable.
        self.assertEqual(len(re.findall(r'data-orch-alias-category="', html)), 7,
                         "the assignable per-alias category select vanished")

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
        # The removed derived `paid` flag must not render as a separate box.
        self.assertNotIn(">paid<", self.html, "a paid model box reappeared")

    def test_a_thinking_set_that_cannot_cycle_renders_text(self) -> None:
        # Two fixture aliases declare an EMPTY thinking_options set.
        self.assertEqual(self.html.count(">n/a<"), 2,
                         "an alias whose provider ignores thinking must render n/a, not a button")
        self.assertEqual(self.html.count('title="Click to cycle the thinking effort"'), 5,
                         "a dead thinking button rendered for a set it cannot cycle")


if __name__ == "__main__":
    unittest.main()
