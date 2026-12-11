"""`load_settings` must read a chain POSITIONALLY, so the RUNTIME sees the operator's slots.

The storage half is pinned elsewhere (`test_positional_chain_slots.py`): the page and the write path
keep `[None, None, None, 'deepseek']` for an escalation-only chain. The LOADER then compacted that
value on the way in —

    _items = [str(h).strip() for h in _hops if str(h or "").strip()]

— so `role_chain_for()` (and everything the dispatcher derives from it) saw `['deepseek']`, i.e.
slot 0, i.e. PRIMARY. The page and the store were right; the runtime was not, so the operator's
escalation setting never reached routing. These tests pin the loader rule:

* an escalation-only chain keeps its position and `role_chain_for()` hands the escalation hop to the
  walker, never a primary;
* a primary-only chain is unchanged;
* a legacy COMPACTED list still reads as slot 0 (the old compactor's output never contained a hole,
  so the positional rule reads every value it could have written identically — no migration);
* a two-wide chain stays two-wide;
* only TRAILING empties are dropped, so the file/payload stays compact;
* the hop walker SKIPS a hole rather than treating it as a hop.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

from orchestrate.delegation import OrchestrateDelegationProvider  # noqa: E402
from orchestrate.settings import load_settings, positional_chain  # noqa: E402

ALIASES = {
    "qwen4": {"name": "qwen4", "provider": "custom:basalt", "model": "qwen4-35b-a3b"},
    "flint": {"name": "flint", "provider": "commandcode", "model": "flint-1.1"},
    "solar": {"name": "solar", "provider": "nous", "model": "solar-mini"},
    "beam": {"name": "beam", "provider": "commandcode", "model": "beam"},
    "deepseek": {"name": "deepseek", "provider": "commandcode", "model": "deepseek-v4.1"},
}


def _load(**block: object):
    """Settings for exactly this backend block — no reads of the operator's real config."""
    return load_settings({"delegation": {"backends": {"orchestrate": {
        "aliases": list(ALIASES.values()), **block}}}})


def _provider() -> OrchestrateDelegationProvider:
    """The walker needs no store: `_pick_offline_alias` reads settings and the alias table only."""
    import threading

    p = OrchestrateDelegationProvider.__new__(OrchestrateDelegationProvider)
    p._local_lease = {}
    p._lease_lock = threading.RLock()
    return p


class EscalationOnlyReachesTheRuntime(unittest.TestCase):
    def test_an_escalation_only_chain_keeps_its_position_and_is_not_a_primary(self) -> None:
        """The reported bug: this used to arrive as `['deepseek']` → slot 0 → primary."""
        st = _load(role_chain={"worker": [None, None, None, "deepseek"]})

        self.assertEqual(st.role_chain["worker"], [None, None, None, "deepseek"],
                         "the three leading empties are slot data, not noise")
        chain = st.role_chain_for("worker")
        self.assertEqual(chain, [None, None, None, "deepseek"])
        self.assertIsNone(chain[0], "escalation-only must NOT come back as a primary")
        self.assertEqual(chain[3], "deepseek")
        # What the router can actually walk: the one named hop, and nothing invented before it.
        self.assertEqual([h for h in chain if h], ["deepseek"])

    def test_the_page_writes_blanks_and_they_are_the_same_slots(self) -> None:
        """YAML from the routing box carries `''` rather than `null`; same positions."""
        st = _load(role_chain={"worker": ["", "", "", "deepseek"]})
        self.assertEqual(st.role_chain_for("worker"), [None, None, None, "deepseek"])

    def test_an_aux_chain_is_positional_too(self) -> None:
        st = _load(aux_chain={"approval": ["", "", "", "deepseek"]})
        self.assertEqual(st.aux_chain["approval"], [None, None, None, "deepseek"])


class PrimaryOnlyAndLegacyListsAreUnchanged(unittest.TestCase):
    def test_a_primary_only_chain_stays_in_slot_zero(self) -> None:
        st = _load(role_chain={"coder": ["deepseek"]})
        self.assertEqual(st.role_chain["coder"], ["deepseek"])
        self.assertEqual(st.role_chain_for("coder"), ["deepseek"])
        self.assertEqual(st.role_chain_for("coder")[0], "deepseek")

    def test_a_legacy_compacted_list_still_reads_as_slot_zero(self) -> None:
        """The old writer stored compact chains; none of them may move."""
        st = _load(role_chain={"scout": ["deepseek"]}, aux_chain={"summary": ["flint"]})
        self.assertEqual(st.role_chain_for("scout"), ["deepseek"],
                         "a legacy chain is NOT re-padded — it is read, not rewritten")
        self.assertEqual(st.role_chain_for("scout")[0], "deepseek")
        self.assertEqual(st.aux_chain["summary"], ["flint"])

    def test_a_two_wide_chain_stays_two_wide(self) -> None:
        st = _load(role_chain={"worker": ["qwen4", "flint"]})
        self.assertEqual(st.role_chain_for("worker"), ["qwen4", "flint"])
        self.assertEqual(len(st.role_chain_for("worker")), 2)


class OnlyTrailingEmptiesAreDropped(unittest.TestCase):
    def test_trailing_empties_are_trimmed_so_the_payload_stays_compact(self) -> None:
        st = _load(role_chain={"coder": ["qwen4", "", "", ""],
                               "worker": ["qwen4", None, None, ""]})
        self.assertEqual(st.role_chain["coder"], ["qwen4"])
        self.assertEqual(st.role_chain["worker"], ["qwen4"])

    def test_a_hole_in_front_of_a_hop_is_not_trimmed(self) -> None:
        st = _load(role_chain={"worker": [None, None, "solar", ""]})
        self.assertEqual(st.role_chain["worker"], [None, None, "solar"])

    def test_a_chain_of_only_blanks_is_dropped_entirely(self) -> None:
        """Nothing declared → the legacy pair answers, exactly as before."""
        st = _load(role_chain={"worker": ["", None, "", ""]})
        self.assertNotIn("worker", st.role_chain)

    def test_the_helper_caps_after_trimming_so_no_hole_trails(self) -> None:
        self.assertEqual(positional_chain(["a", "b", "c", None, "d"]), ["a", "b", "c"])
        self.assertEqual(positional_chain(["a", None, "c", None, "e"]), ["a", None, "c"])
        self.assertEqual(positional_chain(None), [])
        self.assertEqual(positional_chain("solo"), ["solo"])


class MapsOnlyOfflineFallbackKeepsItsSlot(unittest.TestCase):
    """A maps-only file can name an offline fallback and NO primary: `[None, offline]`."""

    def test_the_loader_does_not_promote_a_maps_only_fallback(self) -> None:
        st = _load(role_default_aliases={"worker": ""},
                   offline_role_aliases={"worker": "beam"})
        self.assertEqual(st.role_chain_for("worker"), [None, "beam"],
                         "the offline fallback was compacted into slot 0")
        self.assertEqual([h for h in st.role_chain_for("worker") if h], ["beam"])

    def test_the_runtime_picks_that_fallback_after_a_local_failure(self) -> None:
        st = _load(role_default_aliases={"worker": ""},
                   offline_role_aliases={"worker": "beam"})
        self.assertEqual(_provider()._pick_offline_alias("worker", st, ALIASES), "beam")

    def test_a_local_primary_with_a_maps_only_fallback_picks_the_fallback(self) -> None:
        st = _load(role_default_aliases={"worker": "qwen4"},
                   offline_role_aliases={"worker": "beam"})
        self.assertEqual(st.role_chain_for("worker"), ["qwen4", "beam"])
        # `_pick_offline_alias` is the post-local-failure reroute: the local primary is not
        # dispatchable on that path, so slot 1 is the candidate that must be returned.
        self.assertEqual(_provider()._pick_offline_alias("worker", st, ALIASES), "beam")

    def test_a_legacy_compact_pair_still_walks_its_second_hop(self) -> None:
        """No migration: the old writer's compact pair reads exactly as it always did."""
        st = _load(role_chain={"worker": ["qwen4", "beam"]})
        self.assertEqual(st.role_chain_for("worker"), ["qwen4", "beam"],
                         "a legacy compact chain must not be padded or shifted")
        self.assertEqual(_provider()._pick_offline_alias("worker", st, ALIASES), "beam")


class TheHopWalkerSkipsHoles(unittest.TestCase):
    """`_pick_offline_alias` walks `role_chain_for(role)[1:]` — empty slots must not be hops."""

    def test_a_leading_hole_does_not_hide_the_hop_after_it(self) -> None:
        st = _load(role_chain={"worker": [None, "beam"]})
        self.assertEqual(st.role_chain_for("worker"), [None, "beam"])
        self.assertEqual(_provider()._pick_offline_alias("worker", st, ALIASES), "beam",
                         "slot 1 is the fallback hop; slot 0 being empty must not erase it")

    def test_a_hole_in_the_middle_is_skipped_and_the_hop_after_it_returned(self) -> None:
        st = _load(role_chain={"worker": ["qwen4", None, "solar"]})
        self.assertEqual(_provider()._pick_offline_alias("worker", st, ALIASES), "solar")


class SlotKeyedMappingsDecodePositionally(unittest.TestCase):
    """A stored `{escalation: deepseek}` map is POSITIONS, not a stringified dict.

    The YAML may key a chain by slot name (`role_chain: {worker: {escalation: deepseek}}`). The
    dashboard already decoded that shape; the runtime did `str(mapping)` and produced
    `"{'escalation': 'deepseek'}"` as slot 0 — so a setting the page rendered as escalation
    reached routing as an alias named after a Python dict literal. One positional decoder now
    serves sequences, mappings, and holes on both sides.
    """

    def test_a_role_mapping_puts_its_value_in_the_named_slot(self) -> None:
        st = _load(role_chain={"worker": {"escalation": "deepseek"}})
        self.assertEqual(st.role_chain["worker"], [None, None, None, "deepseek"])
        self.assertEqual(st.role_chain_for("worker"), [None, None, None, "deepseek"])
        self.assertNotIn("deepseek", str(st.role_chain["worker"][0]))

    def test_an_aux_mapping_puts_its_value_in_the_named_slot(self) -> None:
        st = _load(aux_chain={"approval": {"escalation": "deepseek"}})
        self.assertEqual(st.aux_chain["approval"], [None, None, None, "deepseek"])

    def test_a_mapping_keeps_holes_between_named_slots(self) -> None:
        st = _load(role_chain={"worker": {"primary": "qwen4", "tertiary": "solar"}})
        self.assertEqual(st.role_chain_for("worker"), ["qwen4", None, "solar"])

    def test_the_helper_decodes_mappings_without_stringifying_them(self) -> None:
        self.assertEqual(positional_chain({"escalation": "deepseek"}),
                         [None, None, None, "deepseek"])
        self.assertEqual(positional_chain({"primary": "qwen4", "escalation": "deepseek"}),
                         ["qwen4", None, None, "deepseek"])
        self.assertEqual(positional_chain({"secondary": "flint"}), [None, "flint"])

    def test_dashboard_and_runtime_decode_the_same_value_alike(self) -> None:
        """No second rule: the page's decoder and the runtime's agree case for case."""
        from orchestrate.dashboard import _aggregate as agg

        cases: list[object] = [
            ["", "", "", "deepseek"],
            [None, None, None, "deepseek"],
            {"escalation": "deepseek"},
            {"primary": "qwen4", "tertiary": "solar"},
            {"primary": "qwen4", "escalation": "deepseek"},
            ["qwen4", "flint"],
            [None, "beam"],
            "solo",
            [],
        ]
        for value in cases:
            with self.subTest(value=value):
                runtime = positional_chain(value)
                dash = agg._chain_slots(value)
                while dash and dash[-1] is None:
                    dash.pop()
                self.assertEqual(runtime, dash)


if __name__ == "__main__":
    unittest.main()
