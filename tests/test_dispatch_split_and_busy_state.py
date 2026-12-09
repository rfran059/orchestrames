"""Source contract for the Overview "Dispatch split" and the Config per-target busy state.

Reconstructed from the recovered bytecode of the module that was lost from this tree (it had four
tests: `DispatchSplitShowsDeclaredAliases.{test_row_order_is_not_a_hardcoded_alias_list,
test_rows_are_not_filtered_by_traffic}` and `BusyTokenMatchesTheCompare.{test_setSaving_uses_the_draft_key,
test_every_per_target_compare_has_a_matching_draft_key}`), and from the two defects it was written to
prevent:

* the dispatch split ordered itself from a literal
  `const aliasOrder = ['qwen4','swift','flint','beam','deepseek','local','deep','sol']` and then did
  `aliasOrder.filter((t) => byAlias[t])`, so a declared route with no traffic yet — or any alias the
  literal did not name — had no row at all;
* `save()` recorded `setSaving(key)` (the BACKEND key, e.g. `route_disable`) while each control
  compared `saving === `route_disable:${t.name}``, so no comparison was ever true and the '…'
  placeholder never appeared.

These are static contracts over desktop/plugin.js (the UI is a React page loaded as a copy, so there
is no unit-testable component to render).
"""
from __future__ import annotations

import re
import unittest
from pathlib import Path

PLUGIN_JS = Path(__file__).resolve().parent.parent / "desktop" / "plugin.js"


def _src() -> str:
    return PLUGIN_JS.read_text(encoding="utf-8")


def _dispatch_split_block(src: str) -> str:
    """The Overview dispatch-split region: from the alias order to the rows it renders."""
    start = src.find("const byAlias = o.dispatches_by_alias")
    end = src.find("const firstPaid = rows.findIndex(isPaidAlias)", start)
    return src[start:end] if start != -1 and end != -1 else ""


def _save_calls(src: str) -> list[str]:
    """Every `save(...)` call's full text, paren-matched (arguments may span lines)."""
    calls = []
    for m in re.finditer(r"\bsave\(", src):
        i = m.end()
        depth = 1
        while i < len(src) and depth:
            ch = src[i]
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            i += 1
        calls.append(src[m.end():i - 1])
    return calls


def _split_args(call: str) -> list[str]:
    """Split a call's arguments on top-level commas only."""
    args, depth, cur = [], 0, []
    for ch in call:
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        if ch == "," and depth == 0:
            args.append("".join(cur).strip())
            cur = []
            continue
        cur.append(ch)
    if "".join(cur).strip():
        args.append("".join(cur).strip())
    return args


def _draft_prefixes(src: str) -> set[str]:
    """Prefixes a save() call can publish as its busy token.

    The 4th argument is either a template literal (`route_disable:${t.name}`) or an identifier whose
    `const` assignment holds that template (`const pKey = `prim:${role}``). Both are resolved, because
    a comparison that never matches the stored token is exactly the defect.
    """
    out: set[str] = set()
    for call in _save_calls(src):
        args = _split_args(call)
        if len(args) < 4:
            continue
        fourth = args[3]
        literal = re.search(r"`([a-z_]+):\$\{", fourth)
        if literal:
            out.add(literal.group(1))
            continue
        ident = fourth.strip()
        if ident.isidentifier():
            assignment = re.search(
                r"\bconst\s+" + re.escape(ident) + r"\s*=\s*`([a-z_]+):\$\{", src)
            if assignment:
                out.add(assignment.group(1))
    return out


class DispatchSplitShowsDeclaredAliases(unittest.TestCase):
    def test_row_order_is_not_a_hardcoded_alias_list(self) -> None:
        block = _dispatch_split_block(_src())
        self.assertTrue(block, "the dispatch-split region could not be located")
        hardcoded = re.findall(r"aliasOrder\s*=\s*\[([^\]]*)\]", block)
        for body in hardcoded:
            names = re.findall(r"['\"]([a-z0-9_]+)['\"]", body)
            self.assertLess(
                len(names), 3,
                "the dispatch split must derive its order from the configured routes, not a literal "
                f"alias list; found aliasOrder = [{body.strip()}]")
        # ...and the derivation must actually read the config and the ledger.
        self.assertIn("data?.routes", block,
                      "order must come from the declared routes (so an uncalled route still shows)")
        self.assertIn("Object.keys(byAlias)", block,
                      "order must also include any alias the ledger reports")

    def test_rows_are_not_filtered_by_traffic(self) -> None:
        block = _dispatch_split_block(_src())
        self.assertNotRegex(
            block, r"aliasOrder\.filter\(\s*\(t\)\s*=>\s*byAlias\[t\]\s*\)",
            "a declared route with zero dispatches must still get a row: the operator's rule is that "
            "current routes show even if they have not been called")
        self.assertRegex(block, r"const rows = aliasOrder\s*\n",
                         "rows must be the derived order itself, unfiltered")


class BusyTokenMatchesTheCompare(unittest.TestCase):
    def test_setSaving_uses_the_draft_key(self) -> None:
        src = _src()
        self.assertIn(
            "setSaving(draftKey || key)", src,
            "save() must record the SAME token the controls compare against "
            "(`setSaving(key)` stored the backend key, so no per-target compare was ever true)")
        self.assertNotIn(
            "setSaving(key)\n", src,
            "a bare `setSaving(key)` re-introduces the mismatch")

    def test_every_per_target_compare_has_a_matching_draft_key(self) -> None:
        src = _src()
        compares = {m.group(1) for m in re.finditer(r"saving === `([a-z_]+):\$\{", src)}
        self.assertTrue(compares, "no per-target busy comparisons found — did the UI change shape?")
        published = _draft_prefixes(src)
        missing = sorted(compares - published)
        self.assertEqual(
            missing, [],
            "these comparisons can never be true because no save() publishes that token; "
            f"compares={sorted(compares)} published={sorted(published)} missing={missing}")


if __name__ == "__main__":
    unittest.main()
