"""A routing chain is stored POSITIONALLY: slot 3 stays slot 3.

The routing box posts four slots per entry, so "escalate to deepseek, nothing else" arrives as
`['', '', '', 'deepseek']`. The reader that used to handle that value stripped the blanks and
dropped repeats, which turned the chain into `['deepseek']` — a compact list that reloads into
PRIMARY. That is the operator's report verbatim: "you can't set escalation model without filling in
primary, secondary and tertiary first". The page was fixed; these tests pin the STORAGE half:

* escalation-only round-trips through write and read with its positions intact;
* primary-only still lands in slot 0;
* a legacy compacted chain still reads as slot 0, so no existing config silently moves;
* a slot-keyed mapping (`{primary: …, escalation: …}`) is ACCEPTED and mapped onto the same storage
  instead of being refused with "unknown alias(es)";
* the hop walker SKIPS empty positions rather than treating them as hops;
* a deliberate repeat of one alias in two slots is kept, never dropped silently.
"""
from __future__ import annotations

import copy
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

from orchestrate.dashboard import _aggregate as agg  # noqa: E402
from orchestrate.settings import load_settings  # noqa: E402


def _loaded(path: Path):
    """Runtime settings for the config this test just wrote — the READ half of the round trip."""
    return load_settings(yaml.safe_load(path.read_text(encoding="utf-8")) or {})


_FIXTURE_ALIASES = [
    {"name": "qwen4", "provider": "custom:basalt", "model": "qwen4-35b-a3b-4",
     "context_length": 131072, "channels": 4, "billing": "unmetered"},
    {"name": "flint", "provider": "commandcode", "model": "recursive/flint-v1.1:free",
     "context_length": 262144, "billing": "request_cap"},
    {"name": "deepseek", "provider": "commandcode", "model": "deepseek/deepseek-v4.1-flash",
     "context_length": 1000000, "billing": "metered"},
    {"name": "solar", "provider": "nous", "model": "upstage/solar-mini-4-5:free",
     "context_length": 524288, "billing": "usage_cap"},
]


class _TempProfile:
    """A throwaway HERMES_HOME: the write path edits ITS config.yaml, never the real one."""

    def __init__(self, block_extra: dict | None = None) -> None:
        self._block_extra = dict(block_extra or {})

    def __enter__(self) -> Path:
        self._prev_home = os.environ.get("HERMES_HOME")
        self._dir = Path(tempfile.mkdtemp(prefix="orch-slots-"))
        block = {"aliases": copy.deepcopy(_FIXTURE_ALIASES)}
        block.update(copy.deepcopy(self._block_extra))
        (self._dir / "config.yaml").write_text(
            yaml.safe_dump({"delegation": {"backends": {"orchestrate": block}}}, sort_keys=False),
            encoding="utf-8",
        )
        os.environ["HERMES_HOME"] = str(self._dir)
        return self._dir / "config.yaml"

    def __exit__(self, *exc: object) -> None:
        if self._prev_home is None:
            os.environ.pop("HERMES_HOME", None)
        else:
            os.environ["HERMES_HOME"] = self._prev_home
        shutil.rmtree(self._dir, ignore_errors=True)


def _block(path: Path) -> dict:
    return (yaml.safe_load(path.read_text(encoding="utf-8"))
            or {})["delegation"]["backends"]["orchestrate"]


class _WriteTest(unittest.TestCase):
    block_extra: dict = {}

    def setUp(self) -> None:
        self._profile = _TempProfile(self.block_extra)
        self.path = self._profile.__enter__()

    def tearDown(self) -> None:
        self._profile.__exit__(None, None, None)


class EscalationOnlyRoundTrip(_WriteTest):
    def test_escalation_only_is_stored_and_reloaded_in_slot_three(self) -> None:
        """The reported bug: this used to reload as PRIMARY."""
        res = agg.apply_setting("role_chain", {"worker": ["", "", "", "deepseek"]})
        self.assertTrue(res.get("ok"), res)

        stored = _block(self.path)["role_chain"]["worker"]
        self.assertEqual(stored, [None, None, None, "deepseek"],
                         "the three leading blanks are slot data, not noise")

        payload = agg.read_settings()["role_chain"]["worker"]
        self.assertEqual(payload, [None, None, None, "deepseek"])
        self.assertIsNone(payload[0], "escalation-only must NOT come back as a primary")
        self.assertEqual(payload[3], "deepseek")

    def test_escalation_only_does_not_invent_a_legacy_primary(self) -> None:
        """The two legacy maps are the pair an older reader dispatches from — they stay unset."""
        res = agg.apply_setting("role_chain", {"worker": ["", "", "", "deepseek"]})
        self.assertTrue(res.get("ok"), res)
        block = _block(self.path)
        self.assertNotIn("worker", block.get("role_default_aliases") or {},
                         "no alias may be promoted into the primary slot")
        self.assertNotIn("worker", block.get("offline_role_aliases") or {})

    def test_escalation_only_is_the_hop_the_router_walks(self) -> None:
        agg.apply_setting("role_chain", {"worker": ["", "", "", "deepseek"]})
        self.assertEqual(agg.read_settings()["role_chain_effective"]["worker"], "deepseek")

    def test_the_same_holds_for_an_aux_chain(self) -> None:
        res = agg.apply_setting("aux_chain", {"approval": ["", "", "", "deepseek"]})
        self.assertTrue(res.get("ok"), res)
        self.assertEqual(_block(self.path)["aux_chain"]["approval"],
                         [None, None, None, "deepseek"])
        self.assertEqual(agg.read_settings()["aux_chain"]["approval"],
                         [None, None, None, "deepseek"])


class PrimaryOnlyAndLegacyReads(_WriteTest):
    def test_primary_only_lands_in_slot_zero(self) -> None:
        res = agg.apply_setting("role_chain", {"coder": ["deepseek"]})
        self.assertTrue(res.get("ok"), res)
        self.assertEqual(_block(self.path)["role_chain"]["coder"], ["deepseek"])
        self.assertEqual(agg.read_settings()["role_chain"]["coder"],
                         ["deepseek", None, None, None])
        self.assertEqual(_block(self.path)["role_default_aliases"]["coder"], "deepseek")

    def test_trailing_holes_are_trimmed_so_the_file_does_not_grow(self) -> None:
        agg.apply_setting("role_chain", {"coder": ["qwen4", "flint", "", ""]})
        self.assertEqual(_block(self.path)["role_chain"]["coder"], ["qwen4", "flint"])


class LegacyCompactedChainStillReadsAsSlotZero(_WriteTest):
    """No existing config may move: the old writer stored COMPACT chains."""

    block_extra = {"role_chain": {"scout": ["deepseek"]}}

    def test_a_compacted_list_is_read_as_the_primary(self) -> None:
        settings = agg.read_settings()
        self.assertEqual(settings["role_chain"]["scout"],
                         ["deepseek", None, None, None])
        self.assertEqual(settings["role_chain_effective"]["scout"], "deepseek")


class SlotKeyedMappingIsAccepted(_WriteTest):
    def test_a_mapping_keyed_by_slot_name_is_stored_positionally(self) -> None:
        res = agg.apply_setting("role_chain", {"reviewer": {"escalation": "deepseek"}})
        self.assertTrue(res.get("ok"), res)
        self.assertNotIn("unknown alias", str(res.get("error") or "").lower())
        self.assertEqual(_block(self.path)["role_chain"]["reviewer"],
                         [None, None, None, "deepseek"])
        # CANONICAL WRITE, CANONICAL READ: the runtime decoder reads the same mapping the
        # dashboard accepted instead of stringifying it into slot 0.
        loaded = _loaded(self.path)
        self.assertEqual(loaded.role_chain["reviewer"], [None, None, None, "deepseek"])
        self.assertEqual(loaded.role_chain_for("reviewer"), [None, None, None, "deepseek"])

    def test_a_mapping_fills_its_own_slots_and_nothing_else(self) -> None:
        res = agg.apply_setting("role_chain",
                                {"reviewer": {"primary": "qwen4", "escalation": "deepseek"}})
        self.assertTrue(res.get("ok"), res)
        self.assertEqual(_block(self.path)["role_chain"]["reviewer"],
                         ["qwen4", None, None, "deepseek"])
        payload = agg.read_settings()["role_chain"]["reviewer"]
        self.assertEqual(payload, ["qwen4", None, None, "deepseek"])
        self.assertEqual(_loaded(self.path).role_chain_for("reviewer"),
                         ["qwen4", None, None, "deepseek"])

    def test_an_aux_mapping_round_trips_through_write_and_runtime_read(self) -> None:
        res = agg.apply_setting("aux_chain", {"approval": {"escalation": "deepseek"}})
        self.assertTrue(res.get("ok"), res)
        self.assertEqual(_block(self.path)["aux_chain"]["approval"],
                         [None, None, None, "deepseek"])
        self.assertEqual(agg.read_settings()["aux_chain"]["approval"],
                         [None, None, None, "deepseek"])
        self.assertEqual(_loaded(self.path).aux_chain["approval"],
                         [None, None, None, "deepseek"])


class HopWalkerSkipsEmpties(unittest.TestCase):
    def test_empties_are_skipped_not_counted_as_hops(self) -> None:
        self.assertEqual(agg._chain_hops([None, None, "flint", None]), ["flint"])
        self.assertEqual(agg._chain_hops(["", "", "", "deepseek"]), ["deepseek"])
        self.assertEqual(agg._chain_hops(["qwen4", "", "solar", ""]), ["qwen4", "solar"])

    def test_the_first_enabled_hop_ignores_the_empty_positions(self) -> None:
        self.assertEqual(agg._first_enabled([None, None, None, "deepseek"], set()), "deepseek")
        self.assertEqual(agg._first_enabled([None, "flint", None, None], {"flint"}), None)


class DeliberateRepeatIsNotDropped(_WriteTest):
    """A repeat in two slots is the operator's choice; it must be stored, not silently removed."""

    def test_a_repeated_alias_keeps_both_positions(self) -> None:
        res = agg.apply_setting("role_chain", {"worker": ["flint", "", "", "flint"]})
        self.assertTrue(res.get("ok"), res)
        self.assertEqual(_block(self.path)["role_chain"]["worker"],
                         ["flint", None, None, "flint"])
        self.assertEqual(agg.read_settings()["role_chain"]["worker"],
                         ["flint", None, None, "flint"])
        self.assertEqual(agg._chain_hops(["flint", None, None, "flint"]),
                         ["flint", "flint"])


class LegacyAssignmentKeepsPositionalTail(unittest.TestCase):
    """The legacy `alias_assignment` writer edits slots 0 and 1 and nothing else.

    A legacy client posts the (online, offline) PAIR, which the chain stores in slots 0 and 1.
    The sync that kept `role_chain` in step used to compact that pair and re-append everything
    after slot 1, so a tertiary became a secondary and an escalation target became a primary —
    `deepseek` as the primary of a role that only ever named it as where to escalate. Positions
    are data: replacing or clearing the pair must leave slots 2 and 3 exactly where they are,
    including when the pair itself has a leading or middle hole.
    """

    def _write(self, chain: dict, payload: dict) -> tuple[Path, dict, dict]:
        with _TempProfile({"role_chain": chain}) as path:
            res = agg.apply_setting("alias_assignment", payload)
            self.assertTrue(res.get("ok"), res.get("error"))
            # Read INSIDE the context: `read_settings` resolves HERMES_HOME at call time.
            return path, _block(path), agg.read_settings()

    def test_replacing_the_pair_keeps_tertiary_and_escalation(self) -> None:
        _, block, _ = self._write({"worker": [None, None, "solar", "deepseek"]},
                                  {"worker": {"primary": "qwen4", "offline": "flint"}})
        self.assertEqual(block["role_chain"]["worker"], ["qwen4", "flint", "solar", "deepseek"],
                         "the pair must fill slots 0-1, never compact the tail")
        self.assertEqual(block["role_default_aliases"]["worker"], "qwen4")
        self.assertEqual(block["offline_role_aliases"]["worker"], "flint")

    def test_a_leading_hole_in_the_pair_is_a_position_not_a_compaction(self) -> None:
        _, block, _ = self._write({"worker": [None, None, "solar", "deepseek"]},
                                  {"worker": {"primary": "", "offline": "flint"}})
        self.assertEqual(block["role_chain"]["worker"], [None, "flint", "solar", "deepseek"],
                         "an empty primary is slot 0 empty, not permission to promote the offline hop")
        self.assertNotIn("worker", block.get("role_default_aliases") or {})
        self.assertEqual(block["offline_role_aliases"]["worker"], "flint")

    def test_clearing_the_pair_keeps_a_tertiary_and_an_escalation(self) -> None:
        _, block, settings = self._write(
            {"worker": ["qwen4", None, "solar", "deepseek"]},
            {"worker": {"primary": "", "offline": ""}},
        )
        self.assertEqual(block["role_chain"]["worker"], [None, None, "solar", "deepseek"],
                         "clearing the pair must not promote a tertiary into primary")
        self.assertNotIn("worker", block.get("role_default_aliases") or {})
        self.assertNotIn("worker", block.get("offline_role_aliases") or {})
        # And the read path agrees: slot 2 is still the tertiary the router walks.
        self.assertEqual(settings["role_chain"]["worker"], [None, None, "solar", "deepseek"])
        self.assertEqual(settings["role_chain_effective"]["worker"], "solar")

    def test_a_legacy_config_without_a_chain_stays_legacy_shaped(self) -> None:
        """The maps-only fallback is kept: no chain is invented for a legacy file."""
        with _TempProfile() as path:
            res = agg.apply_setting("alias_assignment", {"worker": "deepseek"})
            self.assertTrue(res.get("ok"), res.get("error"))
            block = _block(path)
            self.assertNotIn("role_chain", block,
                             "a legacy write must not grow a chain the file never had")
            self.assertEqual(block["role_default_aliases"]["worker"], "deepseek")
            self.assertEqual(block["offline_role_aliases"]["worker"], "deepseek")


class MapsOnlyOfflineFallbackKeepsItsSlot(_WriteTest):
    """A legacy file can name an offline fallback with NO primary: that is `[None, offline]`.

    Compacting the pair to `[offline]` promotes the fallback into slot 0, so the router treats the
    thing it should only fall back to as the primary. The maps are position-bearing data too.
    """

    block_extra = {
        "role_default_aliases": {"worker": ""},
        "offline_role_aliases": {"worker": "flint"},
    }

    def test_the_dashboard_reads_the_fallback_in_slot_one(self) -> None:
        payload = agg.read_settings()["role_chain"]["worker"]
        self.assertEqual(payload, [None, "flint", None, None],
                         "the offline fallback was promoted into the primary slot")
        self.assertEqual(agg.read_settings()["role_chain_effective"]["worker"], "flint")

    def test_editing_an_unrelated_role_does_not_promote_it(self) -> None:
        res = agg.apply_setting("role_chain", {"coder": ["deepseek"]})
        self.assertTrue(res.get("ok"), res.get("error"))

        block = _block(self.path)
        self.assertEqual(block["role_chain"]["worker"], [None, "flint"],
                         "the writer derivation compacted a maps-only fallback")
        self.assertFalse((block.get("role_default_aliases") or {}).get("worker"),
                         "the writer invented a primary for the untouched role")
        self.assertEqual((block.get("offline_role_aliases") or {}).get("worker"), "flint")

        payload = agg.read_settings()["role_chain"]["worker"]
        self.assertEqual(payload, [None, "flint", None, None])

    def test_editing_another_role_via_the_legacy_pair_keeps_it_too(self) -> None:
        res = agg.apply_setting("alias_assignment",
                                {"coder": {"primary": "deepseek", "offline": "flint"}})
        self.assertTrue(res.get("ok"), res.get("error"))
        self.assertEqual(agg.read_settings()["role_chain"]["worker"],
                         [None, "flint", None, None])


class AFifthHopIsStillRefused(_WriteTest):
    def test_a_fifth_hop_is_refused_rather_than_truncated(self) -> None:
        res = agg.apply_setting("role_chain",
                                {"scout": ["qwen4", "flint", "solar", "deepseek", "qwen4"]})
        self.assertFalse(res.get("ok"))
        self.assertIn("at most 4", str(res.get("error")))


class UnknownSlotKeysRefused(_WriteTest):
    """A misspelled slot key must never decode as a clear: the writers
    refuse the whole write, name the keys, and leave bytes identical.
    An intentional clear (empty list) remains the positive control."""

    def _populated(self) -> bytes:
        res = agg.apply_setting("role_chain", {"worker": ["flint", "deepseek"]})
        self.assertTrue(res.get("ok"), res.get("error"))
        res2 = agg.apply_setting("aux_chain", {"vision": ["flint", "deepseek"]})
        self.assertTrue(res2.get("ok"), res2.get("error"))
        return self.path.read_bytes()

    def test_unknown_only_mapping_refuses_both_writers(self) -> None:
        populated = self._populated()
        for key, payload in (
            ("role_chain", {"worker": {"escalaton": "deepseek"}}),
            ("aux_chain", {"vision": {"primari": "flint"}}),
        ):
            res = agg.apply_setting(key, payload)
            self.assertFalse(res.get("ok"),
                             f"{key} accepted an unknown slot key as a clear")
            self.assertIn("unknown slot key", str(res.get("error") or "").lower(),
                          res.get("error"))
            self.assertEqual(self.path.read_bytes(), populated,
                             f"{key} refusal must leave config.yaml byte-identical")

    def test_mixed_valid_unknown_mapping_refuses_whole_write(self) -> None:
        populated = self._populated()
        for key, name in (("role_chain", "worker"), ("aux_chain", "vision")):
            with self.subTest(writer=key):
                res = agg.apply_setting(key, {name: {"primary": "flint", "escalaton": "deepseek"}})
                self.assertFalse(res.get("ok"), res)
                self.assertEqual(res.get("unknown_slot_keys"), ["escalaton"])
                self.assertIn("escalaton", res["error"])
                self.assertEqual(self.path.read_bytes(), populated)
                self.assertEqual(_block(self.path)[key][name], ["flint", "deepseek"])

    def test_intentional_clear_still_works(self) -> None:
        self._populated()
        for key, name in (("role_chain", "worker"), ("aux_chain", "vision")):
            with self.subTest(writer=key):
                res = agg.apply_setting(key, {name: []})
                self.assertTrue(res.get("ok"), res.get("error"))
                self.assertNotIn(name, _block(self.path).get(key) or {})


class MalformedStoredSlotsRefused(_WriteTest):
    def test_nonstring_slot_reads_as_hole_but_blocks_write(self) -> None:
        original = yaml.safe_load(self.path.read_bytes())
        for field, name, target in (("role_chain", "worker", "coder"),
                                    ("aux_chain", "vision", "approval")):
            for malformed in (False, 0, True, 7, ["flint"], {"alias": "flint"}):
                with self.subTest(field=field, malformed=malformed):
                    doc = copy.deepcopy(original)
                    doc["delegation"]["backends"]["orchestrate"][field] = {name: [malformed, "flint"]}
                    self.path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
                    before = self.path.read_bytes()
                    self.assertEqual(agg.read_settings()[field][name], [None, "flint", None, None])
                    self.assertEqual(getattr(_loaded(self.path), field)[name], [None, "flint"])
                    res = agg.apply_setting(field, {target: ["deepseek"]})
                    self.assertFalse(res.get("ok"), res)
                    self.assertIn(f"stored {field}.{name} slot 1 must be a string or null", res["error"])
                    self.assertEqual(self.path.read_bytes(), before)
                    self.assertEqual(list(self.path.parent.glob("config.yaml.bak-orchestrate-*")), [])
            for invalid in ([False, "flint"], [None, None, None, None, "flint"]):
                self.path.write_text(yaml.safe_dump(original, sort_keys=False), encoding="utf-8")
                before = self.path.read_bytes()
                res = agg.apply_setting(field, {target: invalid})
                self.assertFalse(res.get("ok"), res)
                self.assertEqual(self.path.read_bytes(), before)
                self.assertEqual(list(self.path.parent.glob("config.yaml.bak-orchestrate-*")), [])

    def test_present_nonmapping_legacy_roles_refuse_migration(self) -> None:
        original = yaml.safe_load(self.path.read_bytes())
        for field in ("role_default_aliases", "offline_role_aliases"):
            for malformed in (None, "flint", [["worker", "flint"]]):
                with self.subTest(field=field, malformed=malformed):
                    doc = copy.deepcopy(original)
                    doc["delegation"]["backends"]["orchestrate"][field] = malformed
                    self.path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
                    before = self.path.read_bytes()
                    for writer, update in (
                        ("role_chain", {"coder": ["flint"]}),
                        ("alias_assignment", {"coder": {"primary": "flint", "offline": "deepseek"}}),
                    ):
                        with self.subTest(writer=writer):
                            res = agg.apply_setting(writer, update)
                            self.assertFalse(res.get("ok"), res)
                            self.assertIn(f"stored {field} must be a mapping", res["error"])
                            self.assertEqual(self.path.read_bytes(), before)
                            self.assertEqual(list(self.path.parent.glob("config.yaml.bak-orchestrate-*")), [])

    def test_explicit_beam_scout_survives_legacy_migration(self) -> None:
        import warnings

        doc = yaml.safe_load(self.path.read_bytes())
        block = doc["delegation"]["backends"]["orchestrate"]
        block["aliases"].append({"name": "beam", "provider": "commandcode", "model": "fixture/beam"})
        block["role_default_aliases"] = {}
        block["offline_role_aliases"] = {"scout": "beam"}
        self.assertNotIn("role_chain", block)
        self.path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
        for after_edit in (False, True):
            with self.subTest(after_edit=after_edit):
                if after_edit:
                    res = agg.apply_setting("role_chain", {"coder": ["deepseek"]})
                    self.assertTrue(res.get("ok"), res)
                    self.assertEqual(_block(self.path)["role_chain"],
                                     {"coder": ["deepseek"], "scout": [None, "beam"]})
                    self.assertEqual(_block(self.path)["offline_role_aliases"]["scout"], "beam")
                with warnings.catch_warnings(record=True) as seen:
                    warnings.simplefilter("always")
                    self.assertEqual(_loaded(self.path).role_chain_for("scout"), [None, "beam"])
                self.assertTrue(any("This override is still" in str(w.message) for w in seen))
                self.assertEqual(agg.read_settings()["role_chain"]["scout"], [None, "beam", None, None])

    def test_primary_only_legacy_pair_is_stable_across_unrelated_migration(self) -> None:
        doc = yaml.safe_load(self.path.read_bytes())
        block = doc["delegation"]["backends"]["orchestrate"]
        block["role_default_aliases"] = {"worker": "flint"}
        block["offline_role_aliases"] = {}
        self.path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
        defaults = load_settings({})
        self.assertTrue(defaults.offline_role_aliases["worker"])
        default_pair = defaults.role_chain_for("scout")
        self.assertEqual(len(default_pair), 2)
        for after_edit in (False, True):
            if after_edit:
                res = agg.apply_setting("role_chain", {"coder": ["deepseek"]})
                self.assertTrue(res.get("ok"), res)
                self.assertEqual(_block(self.path)["role_chain"], {"coder": ["deepseek"], "worker": ["flint"]})
            with self.subTest(after_edit=after_edit):
                dashboard = agg.read_settings()["role_chain"]
                runtime = _loaded(self.path)
                self.assertEqual(dashboard["worker"], ["flint", None, None, None])
                self.assertEqual(runtime.role_chain_for("worker"), ["flint"])
                self.assertEqual(dashboard["scout"], [*default_pair, None, None])
                self.assertEqual(runtime.role_chain_for("scout"), default_pair)

    def test_maps_only_reader_preserves_absent_and_null_primary_after_assignment(self) -> None:
        original = yaml.safe_load(self.path.read_bytes())
        for primary in ({}, {"worker": None}):
            with self.subTest(primary=primary):
                doc = copy.deepcopy(original)
                block = doc["delegation"]["backends"]["orchestrate"]
                block["role_default_aliases"] = primary
                block["offline_role_aliases"] = {"worker": "flint"}
                self.path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
                res = agg.apply_setting("alias_assignment", {"coder": {"primary": "deepseek", "offline": "flint"}})
                self.assertTrue(res.get("ok"), res)
                saved = _block(self.path)
                self.assertNotIn("role_chain", saved)
                self.assertEqual(saved["role_default_aliases"], {**primary, "coder": "deepseek"})
                self.assertEqual(saved["offline_role_aliases"], {"worker": "flint", "coder": "flint"})
                self.assertEqual(agg.read_settings()["role_chain"]["worker"], [None, "flint", None, None])
                self.assertEqual(_loaded(self.path).role_chain_for("worker"), [None, "flint"])

    def test_malformed_legacy_alias_never_migrates_an_unrelated_role(self) -> None:
        original = yaml.safe_load(self.path.read_bytes())
        for field in ("role_default_aliases", "offline_role_aliases"):
            for role, invalid in (("worker", 7), ("worker", False), (1, "flint")):
                with self.subTest(field=field, role=role, invalid=invalid):
                    doc = copy.deepcopy(original)
                    block = doc["delegation"]["backends"]["orchestrate"]
                    block["role_default_aliases"] = {"worker": None}
                    block["offline_role_aliases"] = {"worker": "flint"}
                    block[field][role] = invalid
                    self.path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
                    before = self.path.read_bytes()
                    for writer, payload in (
                        ("role_chain", {"coder": ["deepseek"]}),
                        ("alias_assignment", {"coder": {"primary": "deepseek", "offline": "flint"}}),
                    ):
                        with self.subTest(writer=writer):
                            res = agg.apply_setting(writer, payload)
                            self.assertFalse(res.get("ok"), res)
                            self.assertIn(f"{field} entry for role {role!r}", res["error"])
                            self.assertEqual(self.path.read_bytes(), before)
                            self.assertEqual(list(self.path.parent.glob("config.yaml.bak-orchestrate-*")), [])
        block["role_default_aliases"] = {"worker": None}
        block["offline_role_aliases"] = {"worker": "flint"}
        self.path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
        res = agg.apply_setting("role_chain", {"coder": ["deepseek"]})
        self.assertTrue(res.get("ok"), res)
        self.assertEqual(_block(self.path)["role_chain"], {"coder": ["deepseek"], "worker": [None, "flint"]})

    def test_bare_null_and_blank_scalar_do_not_clear_populated_targets(self) -> None:
        for field, target in (("role_chain", "worker"), ("aux_chain", "approval")):
            with self.subTest(writer=field):
                res = agg.apply_setting(field, {target: ["flint", None, None, "deepseek"]})
                self.assertTrue(res.get("ok"), res)
                before = self.path.read_bytes()
                backups = {p.name: p.read_bytes() for p in self.path.parent.glob("config.yaml.bak-orchestrate-*")}
                for invalid in (None, "  "):
                    res = agg.apply_setting(field, {target: invalid})
                    self.assertFalse(res.get("ok"), res)
                    self.assertIn(repr(target), res["error"])
                    self.assertIn("slot list or slot mapping", res["error"])
                    self.assertEqual(self.path.read_bytes(), before)
                    self.assertEqual({p.name: p.read_bytes() for p in self.path.parent.glob(
                        "config.yaml.bak-orchestrate-*")}, backups)
                self.assertTrue(agg.apply_setting(field, {target: {}}).get("ok"))
                self.assertNotIn(target, _block(self.path)[field])

    def test_clear_only_does_not_materialize_unrelated_legacy_fallback(self) -> None:
        doc = yaml.safe_load(self.path.read_bytes())
        block = doc["delegation"]["backends"]["orchestrate"]
        block["role_chain"] = {"coder": [], "thinker": []}
        block["offline_role_aliases"] = {"worker": "flint"}
        self.path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
        before_chain = agg.read_settings()["role_chain"]["worker"]
        self.assertEqual(before_chain[1], "flint")
        res = agg.apply_setting("role_chain", {"coder": []})
        self.assertTrue(res.get("ok"), res)
        self.assertEqual(_block(self.path)["role_chain"], {"thinker": []})
        self.assertEqual(_block(self.path)["offline_role_aliases"], {"worker": "flint"})
        self.assertEqual(agg.read_settings()["role_chain"]["worker"], before_chain)

    def test_direct_aux_route_leaves_empty_and_absent_target_chains_unchanged(self) -> None:
        original = yaml.safe_load(self.path.read_bytes())
        for extra in ({}, {"approval": []}):
            with self.subTest(extra=extra):
                doc = copy.deepcopy(original)
                expected = {"vision": ["flint", None, "deepseek"], **extra}
                doc["delegation"]["backends"]["orchestrate"]["aux_chain"] = expected
                self.path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
                res = agg.apply_setting("aux_route", {"task": "approval", "provider": "commandcode",
                                                       "model": "recursive/flint-v1.1:free"})
                self.assertTrue(res.get("ok"), res)
                self.assertEqual(_block(self.path)["aux_chain"], expected)
                self.assertEqual(yaml.safe_load(self.path.read_bytes())["auxiliary"]["approval"],
                                 {"provider": "commandcode", "model": "recursive/flint-v1.1:free"})

    def test_unrelated_write_never_rebuilds_malformed_stored_chain(self) -> None:
        cases = (
            ("role_chain", {"coder": ["flint"]}, "role_chain", "worker"),
            ("aux_chain", {"approval": ["flint"]}, "aux_chain", "vision"),
            ("alias_assignment", {"coder": {"primary": "flint", "offline": "deepseek"}},
             "role_chain", "worker"),
            ("aux_route", {"task": "approval", "provider": "commandcode",
                           "model": "recursive/flint-v1.1:free"}, "aux_chain", "vision"),
            ("alias_rename", {"deepseek": "deepseek2"}, "role_chain", "worker"),
            ("alias_rename", {"deepseek": "deepseek2"}, "aux_chain", "vision"),
        )
        original = self.path.read_bytes()
        for writer, update, field, untouched in cases:
            for malformed in ([], ["flint"], "flint", None):
                with self.subTest(writer=writer, field=field, malformed=malformed):
                    doc = yaml.safe_load(original)
                    doc["delegation"]["backends"]["orchestrate"][field] = malformed
                    self.path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
                    before = self.path.read_bytes()
                    backups = set(self.path.parent.glob("config.yaml.bak-orchestrate-*"))
                    res = agg.apply_setting(writer, update)
                    self.assertFalse(res.get("ok"), res)
                    self.assertIn(f"stored {field} must be a mapping", res["error"])
                    self.assertEqual(self.path.read_bytes(), before)
                    self.assertEqual(set(self.path.parent.glob("config.yaml.bak-orchestrate-*")), backups)
            for slots in ({"escalaton": "deepseek"},
                          {"primary": "flint", "escalaton": "deepseek"}):
                with self.subTest(writer=writer, field=field, slots=slots):
                    doc = yaml.safe_load(original)
                    block = doc["delegation"]["backends"]["orchestrate"]
                    block[field] = {untouched: slots}
                    if writer == "aux_route":
                        block[field]["approval"] = ["deepseek"]
                    self.path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
                    before = self.path.read_bytes()
                    backups = set(self.path.parent.glob("config.yaml.bak-orchestrate-*"))
                    res = agg.apply_setting(writer, update)
                    self.assertFalse(res.get("ok"), res)
                    self.assertIn(f"{field}.{untouched}", res["error"])
                    self.assertIn("escalaton", res["error"])
                    self.assertEqual(self.path.read_bytes(), before)
                    self.assertEqual(set(self.path.parent.glob("config.yaml.bak-orchestrate-*")), backups)
            block[field][untouched] = {"primary": "flint", "escalation": "deepseek"}
            with self.subTest(writer=writer, field=field, collision=True):
                block[field].update({1: ["flint"], "1": ["deepseek"]})
                self.path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
                before = self.path.read_bytes()
                backups = set(self.path.parent.glob("config.yaml.bak-orchestrate-*"))
                res = agg.apply_setting(writer, update)
                self.assertFalse(res.get("ok"), res)
                self.assertIn(f"stored {field} entry key 1 must be a string", res["error"])
                self.assertEqual(self.path.read_bytes(), before)
                self.assertEqual(set(self.path.parent.glob("config.yaml.bak-orchestrate-*")), backups)
                del block[field][1], block[field]["1"]
            with self.subTest(writer=writer, field=field, control="valid stored slots"):
                block[field][untouched] = {"primary": "flint", "escalation": "deepseek"}
                unrelated = "scout" if field == "role_chain" else "compression"
                block[field][unrelated] = ["flint", None, "flint"]
                empty = "thinker" if field == "role_chain" else "title_generation"
                block[field][empty] = []
                if writer == "aux_route":
                    block[field]["approval"] = ["deepseek", None, None, "deepseek"]
                original_aliases = copy.deepcopy(block["aliases"])
                self.path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
                res = agg.apply_setting(writer, update)
                self.assertTrue(res.get("ok"), res)
                saved = _block(self.path)
                tail = "deepseek2" if writer == "alias_rename" else "deepseek"
                expected_map = {untouched: ["flint", None, None, tail],
                                unrelated: ["flint", None, "flint"], empty: []}
                if writer != "alias_rename":
                    target = "coder" if field == "role_chain" else "approval"
                    expected_map[target] = {
                        "alias_assignment": ["flint", "deepseek"],
                        "aux_route": ["flint", None, None, "deepseek"],
                    }.get(writer, ["flint"])
                else:
                    original_aliases = [dict(row, name="deepseek2") if row["name"] == "deepseek"
                                        else row for row in original_aliases]
                self.assertEqual(saved[field], expected_map)
                self.assertEqual(saved["aliases"], original_aliases)
                if writer in ("role_chain", "aux_chain"):
                    res = agg.apply_setting(writer, {target: []})
                    self.assertTrue(res.get("ok"), res)
                    del expected_map[target]
                    self.assertEqual(_block(self.path)[field], expected_map)


if __name__ == "__main__":
    unittest.main()
