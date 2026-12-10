"""No alias or provider is a hardcoded limit: any entry may judge, spawn, escalate or be default.

The operator ruling: an alias profile may serve as judge AND as a worker/escalation target AND as
the default route. The ONLY limiter is the ENTRY's own declared capability (`single_shot`). These
tests go through the real paths — `GateHandlers.judge_plan` for judging, `route_task` for spawning,
and `TaskEscalationTracker.resolve_route` for escalation selection — and a final static assertion
proves no dispatch module compares a name or a provider to decide what a model may be used for.
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
if str(PLUGIN_ROOT.parent) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT.parent))

from orchestrate.delegation import DelegationRouteError, OrchestrateDelegationProvider  # noqa: E402
from orchestrate.gates import GateHandlers  # noqa: E402
from orchestrate.settings import load_settings  # noqa: E402
from orchestrate.store import OrchestrateStore  # noqa: E402
from orchestrate.telemetry.config import TelemetryConfig  # noqa: E402
from orchestrate.telemetry.escalation import TaskEscalationTracker  # noqa: E402
from orchestrate.telemetry.ledger import TelemetryLedger  # noqa: E402


class _Llm:
    def __init__(self, responses: list[Any]) -> None:
        self.responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def complete_structured(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        return self.responses.pop(0)


def _block(**extra: Any) -> dict[str, Any]:
    block: dict[str, Any] = {
        "basalt_health_url": "http://127.0.0.1:1/v1/models",
        "basalt_probe_timeout_s": 0.05,
        "basalt_probe_ttl_s": 0.0,
        "basalt_load_probe": False,
    }
    block.update(extra)
    return {"delegation": {"backend": "orchestrate", "backends": {"orchestrate": block}}}


CODEX_ALIAS = {"name": "sol", "provider": "openai-codex", "model": "gpt-6.2-sol"}
BEAM_ALIAS = {"name": "beam", "provider": "commandcode", "model": "beam-1"}


class AliasMayJudgeAndSpawnTests(unittest.TestCase):
    """(a) + (b): one alias, provider `openai-codex`, judges AND spawns in the same session."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="cap_route_"))
        self.store = OrchestrateStore(data_dir=self.tmp / "data")

    def tearDown(self) -> None:
        import shutil

        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_codex_alias_judges_and_is_spawnable_and_can_be_the_default(self) -> None:
        cfg = _block(judge_alias="sol", default_alias="sol", aliases=[CODEX_ALIAS, BEAM_ALIAS])
        settings = load_settings(cfg)

        # (a) judging resolves through the alias table with no provider/name restriction.
        llm = _Llm([SimpleNamespace(
            parsed={"verdict": "run", "summary": "ok", "findings": []},
            model="gpt-6.2-sol", provider="openai-codex", usage={"total_tokens": 3},
        )])
        gates = GateHandlers(
            ctx=SimpleNamespace(llm=llm), store=self.store, get_settings=lambda: settings
        )
        out = json.loads(gates.judge_plan(
            {"gate": "plan", "goal": "g", "plan": "1. do it", "repo_path": str(self.tmp)},
            conversation_id="c-cap-judge",
        ))
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["judge_alias"], "sol")
        self.assertEqual(llm.calls[0]["provider"], "openai-codex")
        self.assertEqual(llm.calls[0]["model"], "gpt-6.2-sol")

        # (b) the SAME alias spawns as a subagent in the same session, and can be the default route.
        provider = OrchestrateDelegationProvider()
        explicit = provider.route_task({"alias": "sol", "goal": "work"}, cfg["delegation"])
        self.assertEqual(explicit["provider"], "openai-codex")
        self.assertEqual(explicit["model"], "gpt-6.2-sol")
        by_default = provider.route_task({"goal": "work"}, cfg["delegation"])
        self.assertEqual(by_default["model"], "gpt-6.2-sol")


class EscalationCapabilityTests(unittest.TestCase):
    """(c): a declared `single_shot` is filtered from selection; an ordinary alias is choosable."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="cap_esc_"))

    def tearDown(self) -> None:
        import shutil

        shutil.rmtree(self.tmp, ignore_errors=True)

    def _eligible(self, aliases: dict[str, dict[str, Any]], settings: Any):
        return lambda n: not OrchestrateDelegationProvider._is_single_shot_alias(
            n, aliases, settings
        )

    def test_single_shot_is_never_an_escalation_target_and_sol_is(self) -> None:
        marked = {"name": "judgeonly", "provider": "openai-codex", "model": "gpt-6.2-sol",
                  "single_shot": True}
        # The ladder deliberately names the marked alias FIRST above beam. It must be skipped, not
        # selected and then refused at dispatch.
        cfg = TelemetryConfig(
            escalation_ladder=("beam", "judgeonly", "sol"),
            data_dir=self.tmp / "t1",
        )
        aliases = {t["name"]: t for t in (BEAM_ALIAS, marked, CODEX_ALIAS)}
        settings = load_settings(_block(
            aliases=[BEAM_ALIAS, marked, CODEX_ALIAS],
        ))
        tracker = TaskEscalationTracker(cfg, None)
        self.assertEqual(tracker.next_alias("beam", eligible=self._eligible(aliases, settings)), "sol")

        only_marked = TelemetryConfig(
            escalation_ladder=("beam", "judgeonly"),
            data_dir=self.tmp / "t2",
        )
        skips = TaskEscalationTracker(only_marked, None)
        self.assertIsNone(
            skips.next_alias("beam", eligible=self._eligible(aliases, settings)),
            "a marked alias must be skipped, never selected as an escalation target",
        )

    def test_ordinary_sol_escalates_and_dispatches_and_marked_one_does_not(self) -> None:
        cfg = _block(aliases=[BEAM_ALIAS, CODEX_ALIAS])
        # Ordinary `sol`: escalation selects it and the route dispatches on its provider/model.
        cfg["delegation"]["backends"]["orchestrate"]["aliases"] = [BEAM_ALIAS, CODEX_ALIAS]
        tcfg = TelemetryConfig(escalation_ladder=("beam", "sol"), data_dir=self.tmp / "t3")
        ledger = TelemetryLedger(tcfg)
        self.addCleanup(ledger.close)
        tracker = TaskEscalationTracker(tcfg, ledger)
        provider = OrchestrateDelegationProvider(escalation=tracker)
        first = provider.route_task({"alias": "beam", "goal": "fix"}, cfg["delegation"])
        self.assertEqual(first["model"], "beam-1")
        second = provider.route_task(
            {"alias": "beam", "goal": "fix", "escalate_from": "beam"}, cfg["delegation"]
        )
        self.assertEqual(second["model"], "gpt-6.2-sol")
        self.assertIn("escalated", second["label"])

        # Marked alias on the ladder: selection yields nothing, so the route stays put instead of
        # building a route the dispatch path would then refuse.
        marked = {"name": "judgeonly", "provider": "openai-codex", "model": "gpt-6.2-sol",
                  "single_shot": True}
        mcfg = _block(aliases=[BEAM_ALIAS, marked])
        mtcfg = TelemetryConfig(escalation_ladder=("beam", "judgeonly"), data_dir=self.tmp / "t4")
        mledger = TelemetryLedger(mtcfg)
        self.addCleanup(mledger.close)
        mtracker = TaskEscalationTracker(mtcfg, mledger)
        mprovider = OrchestrateDelegationProvider(escalation=mtracker)
        stayed = mprovider.route_task(
            {"alias": "beam", "goal": "fix", "escalate_from": "beam"}, mcfg["delegation"]
        )
        self.assertEqual(stayed["model"], "beam-1")
        self.assertNotIn("escalated", stayed["label"])
        with self.assertRaises(DelegationRouteError):
            mprovider.route_task({"alias": "judgeonly", "goal": "fix"}, mcfg["delegation"])


class NoHardcodedRestrictionTests(unittest.TestCase):
    """(d): no dispatch module decides usage by comparing an alias name or a provider name."""

    BANNED = {
        "delegation.py": ('DEFAULT_JUDGE_ALIAS', '"openai-codex"', '== "sol"', '!= "sol"'),
        "telemetry/escalation.py": ('"openai-codex"', '== "sol"', '!= "sol"'),
        "commands.py": ('== "sol"', '!= "sol"', '+ ["sol"]'),
        "gates.py": ('== "sol"', '!= "sol"', '"openai-codex"'),
        "rules.py": ('== "sol"', '!= "sol"'),
    }

    def test_no_name_or_provider_literal_restricts_usage(self) -> None:
        for relative, needles in self.BANNED.items():
            source = (PLUGIN_ROOT / relative).read_text(encoding="utf-8")
            for needle in needles:
                self.assertNotIn(
                    needle, source,
                    f"{relative} still contains {needle!r} — a name/provider restriction on use",
                )


if __name__ == "__main__":
    unittest.main()
