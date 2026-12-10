"""The Config rework's backend half: aliases, chains, billing classes and thinking effort.

Five things the UI is being written against, each pinned here against the REAL write path (a
throwaway HERMES_HOME, never the operator's profile):

1. `alias_add` / `alias_remove` — an alias created this way must appear in `data.config.aliases`
   (the one list every dropdown reads), refuse duplicates and unserved local ids, and refuse to
   delete an alias a chain still names.
2. `role_chain` — primary/secondary/tertiary, with the two legacy keys rewritten from it so an
   older reader (and the dispatcher, which only reads those two) keeps working. A config that has
   NO chain must still report the two hops it does have.
3. `aux_chain` — stored BY ALIAS NAME, resolved onto `auxiliary.<task>.{provider, model}`, which is
   the pair the HOST actually routes from; a disabled hop is skipped and the next one is used.
4. `alias_billing` — strictly validated against `BILLING_CLASSES`, which the payload exposes in
   cycle order.
5. `alias_thinking` — per alias, validated against what THAT endpoint honours. The option sets were
   established against the endpoints (Basalt `/apply-template`, the Command Code relay's own 400,
   the Codex Astra ladder); a provider that ignores the key reports an EMPTY option list rather
   than a cosmetic control.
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

_FIXTURE_ALIASES = [
    {"name": "qwen4", "provider": "custom:basalt", "model": "qwen4-35b-a3b-4",
     "context_length": 131072, "channels": 4, "billing": "unmetered",
     "supports_vision": True, "trust_supports_vision": True},
    {"name": "swift", "provider": "custom:basalt", "model": "swift15-nvfp4-lamina",
     "context_length": 262144, "channels": 1, "billing": "unmetered",
     "supports_vision": True, "trust_supports_vision": True},
    {"name": "flint", "provider": "commandcode", "model": "recursive/flint-v1.1:free",
     "context_length": 262144, "billing": "request_cap"},
    {"name": "deepseek", "provider": "commandcode", "model": "deepseek/deepseek-v4.1-flash",
     "context_length": 1000000, "billing": "metered", "paid": True},
    {"name": "solar", "provider": "nous", "model": "upstage/solar-mini-4-5:free",
     "context_length": 524288, "billing": "usage_cap"},
]


class _TempProfile:
    """A throwaway HERMES_HOME: the write path edits ITS config.yaml, never the real one."""

    def __init__(self, block_extra: dict | None = None, drop_keys: tuple[str, ...] = ()) -> None:
        self._block_extra = dict(block_extra or {})
        self._drop = tuple(drop_keys)

    def __enter__(self) -> Path:
        self._prev_home = os.environ.get("HERMES_HOME")
        self._dir = Path(tempfile.mkdtemp(prefix="orch-chains-"))
        block = {"aliases": copy.deepcopy(_FIXTURE_ALIASES)}
        block.update(copy.deepcopy(self._block_extra))
        for key in self._drop:
            block.pop(key, None)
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


def _alias(name: str) -> dict:
    for row in agg.read_settings().get("aliases") or []:
        if str(row.get("name")) == name:
            return row
    raise AssertionError(f"alias {name!r} not in the payload")


class _WriteTest(unittest.TestCase):
    block_extra: dict = {}

    def setUp(self) -> None:
        self._profile = _TempProfile(self.block_extra)
        self.path = self._profile.__enter__()

    def tearDown(self) -> None:
        self._profile.__exit__(None, None, None)


class AliasAddRemoveTests(_WriteTest):
    def test_a_new_alias_appears_in_the_payload_every_dropdown_reads(self) -> None:
        res = agg.apply_setting("alias_add", {
            "alias": "probe", "provider": "nous", "model": "upstage/solar-mini-4-5:free",
            "billing": "usage_cap", "vision": False,
        })
        self.assertTrue(res.get("ok"), res)
        row = _alias("probe")
        self.assertEqual(row["model"], "upstage/solar-mini-4-5:free")
        self.assertEqual(row["provider"], "nous")
        self.assertEqual(row["billing"], "usage_cap")
        self.assertFalse(row["trust_supports_vision"])
        # The file is the same list `alias_model` edits, under its own key.
        self.assertEqual([t["name"] for t in _block(self.path)["aliases"]][-1], "probe")

    def test_a_duplicate_is_refused_including_a_retired_spelling(self) -> None:
        for name in ("flint", "flint", "local"):   # "local" IS qwen4
            with self.subTest(name=name):
                res = agg.apply_setting("alias_add",
                                        {"alias": name, "provider": "nous", "model": "x/y"})
                self.assertFalse(res.get("ok"), f"{name!r} was accepted as new")
                self.assertIn("already exists", str(res.get("error")))

    def test_an_unserved_local_model_id_is_refused_and_nothing_is_written(self) -> None:
        before = [t["name"] for t in _block(self.path)["aliases"]]
        res = agg.apply_setting(
            "alias_add",
            {"alias": "local2", "provider": "custom:basalt", "model": "qwen4-35b-a3b-999k"},
            payload={"served_models": ["qwen4-35b-a3b-512k"]},
        )
        self.assertFalse(res.get("ok"), "a model the rig does not serve must be refused")
        self.assertIn("not served", str(res.get("error")))
        self.assertEqual([t["name"] for t in _block(self.path)["aliases"]], before,
                         "a refused add must not touch the file")

    def test_remove_is_refused_while_a_chain_still_names_the_alias(self) -> None:
        agg.apply_setting("role_chain", {"scout": ["flint", "swift"]})
        res = agg.apply_setting("alias_remove", {"alias": "flint"})
        self.assertFalse(res.get("ok"))
        self.assertIn("role_chain[scout]", " ".join(res.get("referenced_by") or []))
        self.assertIn("flint", [t["name"] for t in _block(self.path)["aliases"]],
                      "a refused remove must not delete the alias")

    def test_remove_is_refused_while_an_aux_chain_names_the_alias(self) -> None:
        agg.apply_setting("aux_chain", {"approval": ["solar"]})
        res = agg.apply_setting("alias_remove", {"alias": "solar"})
        self.assertFalse(res.get("ok"))
        self.assertIn("aux_chain[approval]", " ".join(res.get("referenced_by") or []))

    def test_remove_succeeds_once_nothing_references_it(self) -> None:
        agg.apply_setting("role_chain", {"worker": ["solar", "flint"]})
        agg.apply_setting("role_chain", {"worker": ["flint"]})
        res = agg.apply_setting("alias_remove", {"alias": "solar"})
        self.assertTrue(res.get("ok"), res)
        self.assertNotIn("solar", [t["name"] for t in agg.read_settings()["aliases"]])

    def test_remove_is_refused_for_the_last_alias_in_a_category(self) -> None:
        """A rung with no alias is a hole in the escalation ladder, so its last member stays.

        `deepseek` is the only `main` alias in the fixture and nothing references it, so this is
        the minimal genuine last-in-category removal. The guard must read the SAME derivation the
        payload does (`alias_category` on the entry), not a separate name table.
        """
        res = agg.apply_setting("alias_remove", {"alias": "deepseek"})
        self.assertFalse(res.get("ok"), res)
        self.assertIn("last alias in the 'main' category", str(res.get("error") or ""), res)
        self.assertEqual(res.get("category"), "main")
        self.assertIn("deepseek", [t["name"] for t in _block(self.path)["aliases"]],
                      "a refused remove must not delete the alias")

    def test_remove_of_a_category_member_is_allowed_when_a_peer_remains(self) -> None:
        """The control for the refusal above: two `supplemental` aliases, remove one, it works."""
        res = agg.apply_setting("alias_remove", {"alias": "solar"})
        self.assertTrue(res.get("ok"), res)
        self.assertNotIn("solar", [t["name"] for t in _block(self.path)["aliases"]])
        self.assertIn("flint", [t["name"] for t in _block(self.path)["aliases"]],
                      "the surviving supplemental alias must stay")


class RoleChainTests(_WriteTest):
    block_extra = {
        "role_default_aliases": {"scout": "qwen4", "coder": "qwen4"},
        "offline_role_aliases": {"scout": "flint", "coder": "flint"},
    }

    def test_three_hops_are_stored_and_the_legacy_pair_still_written(self) -> None:
        res = agg.apply_setting("role_chain", {"scout": ["qwen4", "flint", "solar"]})
        self.assertTrue(res.get("ok"), res)
        block = _block(self.path)
        self.assertEqual(block["role_chain"]["scout"], ["qwen4", "flint", "solar"])
        # An older reader (and the dispatcher today) sees primary + offline, not a dangling pair.
        self.assertEqual(block["role_default_aliases"]["scout"], "qwen4")
        self.assertEqual(block["offline_role_aliases"]["scout"], "flint")
        payload = agg.read_settings()["role_chain"]
        self.assertEqual(payload["scout"], ["qwen4", "flint", "solar", None])
        # Unused slots are explicit nulls so the UI can render an empty control. The chain is FOUR
        # wide: primary, secondary, tertiary, escalation.
        self.assertEqual(len(payload["worker"]), 4)

    def test_a_legacy_two_hop_config_derives_its_chain(self) -> None:
        chain = agg.read_settings()["role_chain"]["scout"]
        self.assertEqual(chain, ["qwen4", "flint", None, None],
                         "a config with no role_chain must report the two hops it does have")

    def test_a_disabled_hop_is_skipped_not_greyed(self) -> None:
        agg.apply_setting("route_disable", {"alias": "qwen4", "disabled": True})
        res = agg.apply_setting("role_chain", {"coder": ["qwen4", "flint", "solar"]})
        self.assertTrue(res.get("ok"), res)
        block = _block(self.path)
        # The intent keeps qwen4 first; the alias that will actually be dispatched is flint.
        self.assertEqual(block["role_chain"]["coder"], ["qwen4", "flint", "solar"])
        self.assertEqual(block["role_default_aliases"]["coder"], "flint",
                         "a disabled primary must not be written as the route")
        self.assertEqual(block["offline_role_aliases"]["coder"], "solar")
        self.assertEqual(agg.read_settings()["role_chain_effective"]["coder"], "flint")

    def test_an_unknown_alias_in_a_chain_is_refused(self) -> None:
        res = agg.apply_setting("role_chain", {"scout": ["qwen4", "nope"]})
        self.assertFalse(res.get("ok"))
        self.assertIn("nope", str(res.get("error")))

    def test_a_partial_save_keeps_the_other_roles_chain(self) -> None:
        agg.apply_setting("role_chain", {"scout": ["qwen4", "flint", "solar"]})
        agg.apply_setting("role_chain", {"coder": ["swift"]})
        block = _block(self.path)
        self.assertEqual(block["role_chain"]["scout"], ["qwen4", "flint", "solar"])
        self.assertEqual(block["role_chain"]["coder"], ["swift"])

    def test_legacy_alias_assignment_is_still_accepted_and_moves_the_chain(self) -> None:
        agg.apply_setting("role_chain", {"scout": ["qwen4", "flint", "solar"]})
        res = agg.apply_setting("alias_assignment",
                                {"scout": {"primary": "swift", "offline": "deepseek"}})
        self.assertTrue(res.get("ok"), res)
        block = _block(self.path)
        self.assertEqual(block["role_default_aliases"]["scout"], "swift")
        self.assertEqual(block["offline_role_aliases"]["scout"], "deepseek")
        # The chain follows the pair, keeping a third hop the legacy shape cannot express.
        self.assertEqual(block["role_chain"]["scout"][:2], ["swift", "deepseek"])
        self.assertEqual(block["role_chain"]["scout"][2:], ["solar"])


class AuxChainTests(_WriteTest):
    def test_the_chain_resolves_to_the_provider_model_pair_the_host_reads(self) -> None:
        res = agg.apply_setting("aux_chain", {"approval": ["deepseek", "flint"]})
        self.assertTrue(res.get("ok"), res)
        cfg = yaml.safe_load(self.path.read_text(encoding="utf-8"))
        self.assertEqual(cfg["auxiliary"]["approval"],
                         {"provider": "commandcode", "model": "deepseek/deepseek-v4.1-flash"})
        self.assertEqual(_block(self.path)["aux_chain"]["approval"], ["deepseek", "flint"])
        self.assertEqual(agg.read_settings()["aux_chain"]["approval"],
                         ["deepseek", "flint", None, None])

    def test_the_next_alias_is_used_when_the_head_is_disabled(self) -> None:
        agg.apply_setting("route_disable", {"alias": "deepseek", "disabled": True})
        res = agg.apply_setting("aux_chain", {"compression": ["deepseek", "flint"]})
        self.assertTrue(res.get("ok"), res)
        cfg = yaml.safe_load(self.path.read_text(encoding="utf-8"))
        self.assertEqual(cfg["auxiliary"]["compression"]["model"], "recursive/flint-v1.1:free")
        self.assertEqual(res["resolved"]["compression"]["alias"], "flint")
        self.assertEqual(agg.read_settings()["aux_chain_effective"]["compression"], "flint")

    def test_a_wholly_disabled_chain_is_refused(self) -> None:
        agg.apply_setting("route_disable", {"alias": "solar", "disabled": True})
        res = agg.apply_setting("aux_chain", {"vision": ["solar"]})
        self.assertFalse(res.get("ok"))
        self.assertIn("disabled", str(res.get("error")))

    def test_the_panel_row_shows_the_resolved_route_and_the_chain(self) -> None:
        agg.apply_setting("aux_chain", {"title_generation": ["swift", "flint"]})
        settings = agg.read_settings()
        rows = {r["task"]: r for r in agg._aux_routes(agg.read_auxiliary_config(), [], [], settings)}
        row = rows["title_generation"]
        self.assertEqual(row["resolved_alias"], "swift")
        self.assertEqual(row["provider"], "custom:basalt")
        self.assertEqual(row["model"], "swift15-nvfp4-lamina")
        self.assertEqual(row["chain"], ["swift", "flint"])

    def test_legacy_aux_route_is_still_honoured_without_a_chain(self) -> None:
        """The old write intent keeps working, and it does not invent a chain."""
        res = agg.apply_setting("aux_route", {"task": "approval", "provider": "nous",
                                              "model": "upstage/solar-mini-4-5:free"})
        self.assertTrue(res.get("ok"), res)
        cfg = yaml.safe_load(self.path.read_text(encoding="utf-8"))
        self.assertEqual(cfg["auxiliary"]["approval"]["provider"], "nous")
        self.assertNotIn("approval", agg.read_settings()["aux_chain"])
        rows = {r["task"]: r for r in agg._aux_routes(agg.read_auxiliary_config(), [], [],
                                                      agg.read_settings())}
        self.assertEqual(rows["approval"]["provider"], "nous")
        self.assertEqual(rows["approval"]["chain"], [])

    def test_a_direct_aux_route_write_moves_an_existing_chain_head(self) -> None:
        agg.apply_setting("aux_chain", {"approval": ["deepseek", "flint"]})
        res = agg.apply_setting("aux_route", {"task": "approval", "provider": "nous",
                                              "model": "upstage/solar-mini-4-5:free"})
        self.assertTrue(res.get("ok"), res)
        # solar is the alias carrying that pair, so the chain now names it, then flint.
        self.assertEqual(_block(self.path)["aux_chain"]["approval"], ["solar", "flint"])

    def test_the_compression_assignment_is_gone_but_compaction_stays(self) -> None:
        """The duplicate control is REMOVED; the Compaction aux task (which IS compaction) stays."""
        res = agg.apply_setting("compression_model",
                                {"provider": "commandcode",
                                 "model": "deepseek/deepseek-v4.1-flash"})
        self.assertFalse(res.get("ok"), "the compression assignment must no longer be writable")
        self.assertIn("not editable", str(res.get("error")))
        self.assertNotIn("compression", agg.SETTINGS_WRITE_INTENT["editable"])
        # Compaction is still an aux route with its own chain — the surviving assignment.
        self.assertIn("compression", [row[0] for row in agg.AUX_ROUTES])
        self.assertTrue(agg.apply_setting("aux_chain", {"compression": ["flint"]}).get("ok"))


class BillingTests(_WriteTest):
    def test_the_cycling_set_is_exposed_in_order(self) -> None:
        classes = agg.read_settings()["billing_classes"]
        self.assertEqual(classes, list(agg.BILLING_CLASSES))
        self.assertEqual(classes[0], "unmetered")

    def test_a_valid_class_is_accepted_and_round_trips(self) -> None:
        res = agg.apply_setting("alias_billing", {"alias": "flint", "billing": "plan"})
        self.assertTrue(res.get("ok"), res)
        block = _block(self.path)
        entry = next(t for t in block["aliases"] if t["name"] == "flint")
        self.assertEqual(entry["billing"], "plan")
        self.assertNotIn("paid", entry,
                         "the derived `paid` flag was REMOVED: the billing class is the only fact")
        self.assertNotIn("paid", _alias("flint"),
                         "the payload must not expose a separate paid flag")
        self.assertEqual(_alias("flint")["billing"], "plan")

    def test_an_unknown_class_is_refused_without_writing(self) -> None:
        res = agg.apply_setting("alias_billing", {"alias": "flint", "billing": "cheapish"})
        self.assertFalse(res.get("ok"))
        self.assertIn("unmetered", str(res.get("error")))
        self.assertEqual(_alias("flint")["billing"], "request_cap")

    def test_an_empty_billing_value_is_not_a_class(self) -> None:
        res = agg.apply_setting("alias_billing", {"alias": "flint", "billing": ""})
        self.assertFalse(res.get("ok"))


class ThinkingTests(_WriteTest):
    """Per-alias thinking effort, in the host's own route vocabulary."""

    def test_options_are_per_provider_class(self) -> None:
        self.assertEqual(_alias("qwen4")["thinking_options"], ["none", "low", "high", "xhigh"])
        self.assertEqual(_alias("swift")["thinking_options"], ["none", "low", "medium", "xhigh"])
        self.assertEqual(_alias("deepseek")["thinking_options"],
                         ["low", "medium", "high", "xhigh", "max"])
        # Sol is the Codex Astra ladder: no "none"/"minimal" on that model.
        self.assertEqual(_alias("sol")["thinking_options"],
                         ["low", "medium", "high", "xhigh", "max"])
        # Nous/Solar has no declared set in the host. A control there would be cosmetic.
        self.assertEqual(_alias("solar")["thinking_options"], [])

    def test_a_level_the_route_honours_is_stored_on_the_alias_entry_and_round_trips(self) -> None:
        res = agg.apply_setting("alias_thinking", {"alias": "qwen4", "thinking": "high"})
        self.assertTrue(res.get("ok"), res)
        entry = next(t for t in _block(self.path)["aliases"] if t["name"] == "qwen4")
        # `reasoning_effort` on the entry is the key the host copies onto the delegation route.
        self.assertEqual(entry["reasoning_effort"], "high")
        self.assertEqual(_alias("qwen4")["thinking"], "high")

    def test_a_level_that_clamps_on_that_model_is_refused(self) -> None:
        """qwen4 renders `medium` as high; offering it would be a control that does nothing."""
        res = agg.apply_setting("alias_thinking", {"alias": "qwen4", "thinking": "medium"})
        self.assertFalse(res.get("ok"))
        self.assertEqual(res["thinking_options"], ["none", "low", "high", "xhigh"])
        self.assertNotIn("reasoning_effort",
                         next(t for t in _block(self.path)["aliases"] if t["name"] == "qwen4"))

    def test_a_provider_with_no_set_refuses_rather_than_pretending(self) -> None:
        res = agg.apply_setting("alias_thinking", {"alias": "solar", "thinking": "high"})
        self.assertFalse(res.get("ok"))
        self.assertIn("cosmetic", str(res.get("error")))
        self.assertEqual(res.get("thinking_options"), [])

    def test_disable_spellings_normalise_to_none(self) -> None:
        self.assertTrue(agg.apply_setting("alias_thinking",
                                         {"alias": "swift", "thinking": "off"}).get("ok"))
        self.assertEqual(_alias("swift")["thinking"], "none")

    def test_clearing_returns_the_alias_to_the_provider_default(self) -> None:
        agg.apply_setting("alias_thinking", {"alias": "deepseek", "thinking": "max"})
        res = agg.apply_setting("alias_thinking", {"alias": "deepseek", "thinking": ""})
        self.assertTrue(res.get("ok"), res)
        self.assertEqual(_alias("deepseek")["thinking"], "")
        self.assertNotIn("reasoning_effort",
                         next(t for t in _block(self.path)["aliases"] if t["name"] == "deepseek"))

    def test_alias_add_carries_thinking(self) -> None:
        res = agg.apply_setting("alias_add", {"alias": "solar2", "provider": "commandcode",
                                              "model": "upstage/solar-mini-4-5:free",
                                              "thinking": "low"})
        self.assertTrue(res.get("ok"), res)
        self.assertEqual(_alias("solar2")["thinking"], "low")
        bad = agg.apply_setting("alias_add", {"alias": "solar3", "provider": "nous",
                                              "model": "upstage/solar-mini-4-5:free",
                                              "thinking": "high"})
        self.assertFalse(bad.get("ok"), "a provider with no set must refuse a thinking value")

    def test_a_route_carries_the_effort_because_the_host_reads_it_from_there(self) -> None:
        """End to end: the stored key must reach the delegation route dict."""
        agg.apply_setting("alias_thinking", {"alias": "deepseek", "thinking": "high"})
        from orchestrate.delegation import OrchestrateDelegationProvider
        from orchestrate.health import BasaltHealthMonitor
        provider = OrchestrateDelegationProvider(health=BasaltHealthMonitor())
        res = provider.route_task({"alias": "deepseek", "goal": "probe"},
                                  {"aliases": _block(self.path)["aliases"]})
        self.assertEqual(res.get("reasoning_effort"), "high")


class RoleChainRuntimeTests(unittest.TestCase):
    """The chain must be a ROUTE, not a stored note: the offline path walks hops 2 and 3."""

    _ALIASES = [
        {"name": "qwen4", "provider": "custom:basalt", "model": "qwen4-35b-a3b-4"},
        {"name": "swift", "provider": "custom:basalt", "model": "swift15-nvfp4-lamina"},
        {"name": "flint", "provider": "commandcode", "model": "recursive/flint-v1.1:free"},
    ]

    def _provider(self):
        from orchestrate.delegation import OrchestrateDelegationProvider
        from orchestrate.health import BasaltHealthMonitor
        return OrchestrateDelegationProvider(health=BasaltHealthMonitor())

    def test_the_third_hop_is_used_when_the_second_cannot_serve(self) -> None:
        """Basalt is offline, so hop 1 (qwen4) and hop 2 (swift) are both unusable; hop 3 runs."""
        from orchestrate.settings import load_settings

        cfg = {
            "aliases": copy.deepcopy(self._ALIASES),
            "role_chain": {"coder": ["qwen4", "swift", "flint"]},
            "role_default_aliases": {"coder": "qwen4"},
            "offline_role_aliases": {"coder": "swift"},
        }
        settings = load_settings(cfg)
        chosen = self._provider()._pick_offline_alias("coder", settings, settings.alias_map())
        self.assertEqual(chosen, "flint",
                         "the tertiary hop must serve when the first two cannot")

    def test_a_legacy_offline_map_still_picks_its_single_hop(self) -> None:
        from orchestrate.settings import load_settings

        cfg = {
            "aliases": copy.deepcopy(self._ALIASES),
            "role_default_aliases": {"coder": "qwen4"},
            "offline_role_aliases": {"coder": "flint"},
        }
        settings = load_settings(cfg)
        chosen = self._provider()._pick_offline_alias("coder", settings, settings.alias_map())
        self.assertEqual(chosen, "flint")


class FourSlotChainTests(unittest.TestCase):
    """The routing grid renders FOUR dropdowns per entry (primary/secondary/tertiary/escalation).

    The fourth hop is the entry's escalation target and is submitted as the 4th element of the
    existing `role_chain` / `aux_chain` payload. It must survive write -> reload, three hops must
    keep working, and a FIFTH hop must be refused rather than silently trimmed.
    """

    FOUR = ["qwen4", "flint", "solar", "deepseek"]

    def test_a_four_hop_role_chain_round_trips(self) -> None:
        with _TempProfile() as path:
            res = agg.apply_setting("role_chain", {"worker": list(self.FOUR)})
            self.assertTrue(res.get("ok"), res)
            saved = yaml.safe_load(path.read_text(encoding="utf-8"))
            self.assertEqual(
                saved["delegation"]["backends"]["orchestrate"]["role_chain"]["worker"],
                self.FOUR, "the fourth (escalation) hop was dropped on write")
            payload = agg.read_settings()["role_chain"]["worker"]
            self.assertEqual(payload, self.FOUR, "the reload must still show four hops")
            self.assertEqual(payload[3], "deepseek", "slot 3 IS the entry's escalation")

    def test_a_four_hop_aux_chain_round_trips(self) -> None:
        with _TempProfile() as path:
            res = agg.apply_setting("aux_chain", {"approval": list(self.FOUR)})
            self.assertTrue(res.get("ok"), res)
            cfg = yaml.safe_load(path.read_text(encoding="utf-8"))
            saved = cfg["delegation"]["backends"]["orchestrate"]
            self.assertEqual(saved["aux_chain"]["approval"], self.FOUR)
            # The pair the HOST routes from is still resolved from the first ENABLED hop.
            self.assertEqual(cfg["auxiliary"]["approval"]["model"], "qwen4-35b-a3b-4")
            self.assertEqual(agg.read_settings()["aux_chain"]["approval"], self.FOUR)

    def test_a_three_hop_chain_still_works_and_pads_to_four(self) -> None:
        with _TempProfile() as path:
            self.assertTrue(agg.apply_setting("role_chain", {"worker": self.FOUR[:3]}).get("ok"))
            saved = yaml.safe_load(path.read_text(encoding="utf-8"))[
                "delegation"]["backends"]["orchestrate"]
            self.assertEqual(saved["role_chain"]["worker"], self.FOUR[:3])
            self.assertEqual(agg.read_settings()["role_chain"]["worker"],
                             self.FOUR[:3] + [None], "an unused slot must be explicit null")

    def test_a_fifth_hop_is_refused_on_both_paths(self) -> None:
        with _TempProfile():
            for key, task in (("role_chain", "worker"), ("aux_chain", "approval")):
                res = agg.apply_setting(key, {task: self.FOUR + ["swift"]})
                self.assertFalse(res.get("ok"), f"{key} accepted a fifth hop")
                self.assertIn("at most 4", str(res.get("error")))
                self.assertEqual(res.get("max_hops"), 4)


class VocabularyParityTests(unittest.TestCase):
    """The dashboard duplicates these tables (it loads standalone), so guard the drift."""

    def test_chain_and_thinking_vocabulary_matches_the_settings_module(self) -> None:
        from orchestrate import settings as S

        self.assertEqual(tuple(agg.ROLE_NAMES), tuple(S.ROLES))
        self.assertEqual(int(agg.CHAIN_SLOTS), int(S.CHAIN_MAX_HOPS))
        for name in ("THINKING_OPTIONS_LOCAL_QWEN4", "THINKING_OPTIONS_LOCAL_QWEN",
                     "THINKING_OPTIONS_COMMANDCODE", "THINKING_OPTIONS_CODEX"):
            self.assertEqual(tuple(getattr(agg, name)), tuple(getattr(S, name)), name)
        for provider, model in (("custom:basalt", "qwen4-35b-a3b-4"),
                                ("custom:basalt", "swift15-nvfp4-lamina"),
                                ("commandcode", "deepseek/deepseek-v4.1-flash"),
                                ("openai-codex", "gpt-6.2-sol"),
                                ("nous", "upstage/solar-mini-4-5:free")):
            self.assertEqual(agg.thinking_options(provider, model),
                             S.thinking_options(provider, model), (provider, model))


if __name__ == "__main__":
    unittest.main()
