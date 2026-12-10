"""The judge tools are named judge_plan/judge_check, and the judge MODEL is configurable.

Covers four things the rename must prove:
  * the new tool names are registered and callable;
  * the deprecated `sol_plan`/`sol_check` aliases forward, return the same shape, and warn once;
  * the judge call actually dispatches to the configured alias's provider/model (not merely a
    config read), including a NON-Sol alias, while that alias stays refused as a SUBAGENT;
  * a missing judge alias fails with a clear message instead of silently calling Sol.
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
if str(PLUGIN_ROOT.parent) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT.parent))

import orchestrate  # noqa: E402
from orchestrate import gates as gates_mod  # noqa: E402
from orchestrate import gitstate  # noqa: E402
from orchestrate.delegation import DelegationRouteError, OrchestrateDelegationProvider  # noqa: E402
from orchestrate.gates import GateHandlers  # noqa: E402
from orchestrate.settings import (  # noqa: E402
    DEFAULT_JUDGE_ALIAS,
    JudgeAliasError,
    load_settings,
)
from orchestrate.store import OrchestrateStore  # noqa: E402


class FakeLlm:
    def __init__(self, responses: list[Any] | None = None) -> None:
        self.responses = list(responses or [])
        self.calls: list[dict[str, Any]] = []

    def complete_structured(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if not self.responses:
            raise RuntimeError("No stub response left")
        nxt = self.responses.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt


class FakeState:
    def __init__(self) -> None:
        self._data: dict[str, Any] = {}

    def get(self, key: str, default: Any = None) -> Any:
        return self._data.get(key, default)

    def set(self, key: str, value: Any) -> None:
        self._data[key] = value


class FakeCtx:
    """Minimal PluginContext stand-in: records registrations, no host."""

    def __init__(self, config: dict[str, Any], llm: Any = None) -> None:
        self.config = config
        self.state = FakeState()
        self.llm = llm or FakeLlm()
        self.delegation_providers: list[Any] = []
        self.aux_tasks: dict[str, dict[str, Any]] = {}
        self.tools: dict[str, dict[str, Any]] = {}
        self.hooks: dict[str, list[Any]] = {}
        self.commands: dict[str, Any] = {}
        self.skills: dict[str, str] = {}
        self.context_engines: list[Any] = []
        self.routes: dict[tuple[str, str], Any] = {}

    def register_delegation_provider(self, provider: Any) -> None:
        self.delegation_providers.append(provider)

    def register_auxiliary_task(self, name: str, **kwargs: Any) -> None:
        self.aux_tasks[name] = kwargs

    def register_tool(self, name: str, toolset: str, schema: dict[str, Any], handler: Any) -> None:
        self.tools[name] = {"toolset": toolset, "schema": schema, "handler": handler}

    def register_hook(self, event: str, callback: Any) -> None:
        self.hooks.setdefault(event, []).append(callback)

    def register_command(self, name: str, handler: Any, **kwargs: Any) -> None:
        self.commands[name] = {"handler": handler, **kwargs}

    def register_skill(self, name: str, path: str) -> None:
        self.skills[name] = path

    def register_context_engine(self, engine: Any) -> None:
        self.context_engines.append(engine)


def _cfg(judge_alias: str | None = None) -> dict[str, Any]:
    block: dict[str, Any] = {
        "basalt_health_url": "http://127.0.0.1:1/v1/models",
        "basalt_probe_timeout_s": 0.05,
        "basalt_probe_ttl_s": 0.0,
        "basalt_load_probe": False,
    }
    if judge_alias is not None:
        block["judge_alias"] = judge_alias
    return {"delegation": {"backend": "orchestrate", "backends": {"orchestrate": block}}}


def _snap(repo_root: str, fingerprint: str = "fp-0123456789ab") -> gitstate.GitSnapshot:
    return gitstate.GitSnapshot(
        repo_root=repo_root,
        head="abc1234",
        fingerprint=fingerprint,
        status_short=" M a.py",
        diff_stat=" a.py | 1 +",
        diff_text="diff --git a/a.py b/a.py",
        truncated=False,
        has_changes=True,
    )


class TestJudgeToolNames(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="judge_names_"))
        self.config = _cfg()

    def tearDown(self) -> None:
        import shutil

        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_new_names_are_registered_and_callable(self) -> None:
        ctx = FakeCtx(config=self.config)
        orchestrate.register(ctx)
        self.assertIn("judge_plan", ctx.tools)
        self.assertIn("judge_check", ctx.tools)
        self.assertEqual(ctx.tools["judge_plan"]["schema"]["name"], "judge_plan")
        self.assertEqual(ctx.tools["judge_check"]["schema"]["name"], "judge_check")
        self.assertTrue(callable(ctx.tools["judge_plan"]["handler"]))
        self.assertTrue(callable(ctx.tools["judge_check"]["handler"]))
        # Deprecated names stay registered so old prompts/cron/skills keep resolving.
        self.assertIn("sol_plan", ctx.tools)
        self.assertIn("sol_check", ctx.tools)
        self.assertEqual(ctx.tools["sol_plan"]["schema"]["name"], "sol_plan")
        self.assertEqual(ctx.tools["sol_check"]["schema"]["name"], "sol_check")


class TestDeprecatedJudgeAliases(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="judge_dep_"))
        self.settings = load_settings(_cfg())
        self.store = OrchestrateStore(data_dir=self.tmp / "data")
        gates_mod._DEPRECATION_WARNED.clear()

    def tearDown(self) -> None:
        import shutil

        shutil.rmtree(self.tmp, ignore_errors=True)

    def _plan_response(self, model: str = "gpt-6.2-sol") -> SimpleNamespace:
        return SimpleNamespace(
            parsed={"verdict": "run", "summary": "safe", "findings": []},
            model=model,
            provider="openai-codex",
            usage={"total_tokens": 10},
        )

    def test_deprecated_plan_alias_forwards_with_same_shape_and_warns_once(self) -> None:
        llm = FakeLlm([self._plan_response(), self._plan_response()])
        gates = GateHandlers(ctx=FakeCtx(_cfg(), llm), store=self.store,
                             get_settings=lambda: self.settings)
        params = {"gate": "plan", "goal": "g", "plan": "1. do it", "repo_path": str(self.tmp)}

        new_out = json.loads(gates.judge_plan(params, conversation_id="c-new"))
        with self.assertLogs("orchestrate.gates", level="WARNING") as logs:
            old_out = json.loads(gates.sol_plan(params, conversation_id="c-old"))
            # A SECOND call must not log again: the notice is once per process.
            json.loads(gates.sol_plan(params, conversation_id="c-old2"))

        self.assertEqual(set(new_out), set(old_out), "the deprecated alias must return the same shape")
        self.assertEqual(new_out["verdict"], old_out["verdict"])
        deprecations = [r for r in logs.records if "sol_plan is deprecated" in r.getMessage()]
        self.assertEqual(len(deprecations), 1, "deprecation must be logged once, not per call")
        self.assertIn("sol_plan", gates_mod._DEPRECATION_WARNED)
        self.assertTrue(len(llm.calls) >= 3)

    def test_deprecated_check_alias_forwards_with_same_shape(self) -> None:
        snap = _snap(str(self.tmp))
        llm = FakeLlm([
            SimpleNamespace(parsed={"verdict": "release", "summary": "ok", "findings": [],
                                    "plan_verdict": "no_plan"},
                            model="gpt-6.2-sol", provider="openai-codex",
                            usage={"total_tokens": 10}),
            SimpleNamespace(parsed={"verdict": "release", "summary": "ok", "findings": [],
                                    "plan_verdict": "no_plan"},
                            model="gpt-6.2-sol", provider="openai-codex",
                            usage={"total_tokens": 10}),
        ])
        gates = GateHandlers(ctx=FakeCtx(_cfg(), llm), store=self.store,
                             get_settings=lambda: self.settings)
        params = {"goal": "g", "test_command": "pytest", "test_output": "1 passed",
                  "repo_path": str(self.tmp)}
        with mock.patch.object(gates_mod.gitstate, "collect_snapshot", return_value=snap), \
             mock.patch.object(gates_mod.planfile, "find_plan", return_value=None), \
             mock.patch.object(OrchestrateStore, "plan_repo_requires_plan", return_value=False):
            new_out = json.loads(gates.judge_check(params, conversation_id="c-new"))
            with self.assertLogs("orchestrate.gates", level="WARNING"):
                old_out = json.loads(gates.sol_check(params, conversation_id="c-old"))
        self.assertEqual(set(new_out), set(old_out))
        self.assertEqual(new_out["verdict"], "release")
        self.assertEqual(old_out["verdict"], "release")


class TestJudgeOverrideTrust(unittest.TestCase):
    """An untrusted install must keep working on the DEFAULT judge, and fail loudly otherwise."""

    class _TrustRefusingLlm(FakeLlm):
        def complete_structured(self, **kwargs: Any) -> Any:
            self.calls.append(kwargs)
            if kwargs.get("provider") or kwargs.get("model"):
                raise type("PluginLlmTrustError", (PermissionError,), {})(
                    "cannot override the provider"
                )
            return self.responses.pop(0)

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="judge_trust_"))
        self.store = OrchestrateStore(data_dir=self.tmp / "data")

    def tearDown(self) -> None:
        import shutil

        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_default_judge_falls_back_to_the_plugin_owned_aux_task(self) -> None:
        llm = self._TrustRefusingLlm([SimpleNamespace(
            parsed={"verdict": "run", "summary": "ok", "findings": []},
            model="gpt-6.2-sol", provider="openai-codex", usage={"total_tokens": 5},
        )])
        settings = load_settings(_cfg())
        gates = GateHandlers(ctx=FakeCtx(_cfg(), llm), store=self.store,
                             get_settings=lambda: settings)
        out = json.loads(gates.judge_plan(
            {"gate": "plan", "goal": "g", "plan": "1. do it", "repo_path": str(self.tmp)},
            conversation_id="c-trust-sol",
        ))
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["judge_alias"], "sol")
        self.assertEqual(len(llm.calls), 2, "one refused override, then the task-only legacy call")
        self.assertNotIn("provider", llm.calls[1])
        self.assertNotIn("model", llm.calls[1])

    def test_non_default_judge_without_override_trust_fails_loudly(self) -> None:
        llm = self._TrustRefusingLlm([])
        settings = load_settings(_cfg(judge_alias="qwen4"))
        gates = GateHandlers(ctx=FakeCtx(_cfg(judge_alias="qwen4"), llm), store=self.store,
                             get_settings=lambda: settings)
        out = json.loads(gates.judge_plan(
            {"gate": "plan", "goal": "g", "plan": "1. do it", "repo_path": str(self.tmp)},
            conversation_id="c-trust-qwen",
        ))
        self.assertFalse(out["ok"])
        self.assertIn("llm.provider_override", out["error"])
        self.assertEqual(len(llm.calls), 1, "must not fall through to the fallback judge")


class TestJudgeFollowsConfiguredAlias(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="judge_alias_"))
        self.store = OrchestrateStore(data_dir=self.tmp / "data")
        gates_mod._DEPRECATION_WARNED.clear()

    def tearDown(self) -> None:
        import shutil

        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_non_sol_judge_dispatches_to_that_aliass_provider_and_model(self) -> None:
        settings = load_settings(_cfg(judge_alias="qwen4"))
        llm = FakeLlm([
            SimpleNamespace(
                parsed={"verdict": "run", "summary": "local judge says go", "findings": []},
                model="qwen4-35b-a3b",
                provider="custom:basalt",
                usage={"total_tokens": 12},
            ),
            SimpleNamespace(
                parsed={"verdict": "release", "summary": "local judge releases", "findings": [],
                        "plan_verdict": "no_plan"},
                model="qwen4-35b-a3b",
                provider="custom:basalt",
                usage={"total_tokens": 13},
            ),
        ])
        gates = GateHandlers(ctx=FakeCtx(_cfg(judge_alias="qwen4"), llm), store=self.store,
                             get_settings=lambda: settings)
        out = json.loads(gates.judge_plan(
            {"gate": "plan", "goal": "g", "plan": "1. do it", "repo_path": str(self.tmp)},
            conversation_id="c-qwen",
        ))

        # END-TO-END: the CALL CARRIED the alias's provider/model, and the verdict is attributed to it.
        self.assertEqual(len(llm.calls), 1)
        self.assertEqual(llm.calls[0]["provider"], "custom:basalt")
        self.assertEqual(llm.calls[0]["model"], "qwen4-35b-a3b")
        self.assertEqual(out["judge_alias"], "qwen4")
        self.assertEqual(out["provider"], "custom:basalt")
        self.assertEqual(out["model"], "qwen4-35b-a3b")
        self.assertFalse(out["fallback_used"])
        self.assertFalse(out["sol_unavailable"], "the configured judge DID answer")

        # The RELEASE tool follows the same configured alias.
        snap = _snap(str(self.tmp))
        with mock.patch.object(gates_mod.gitstate, "collect_snapshot", return_value=snap), \
             mock.patch.object(gates_mod.planfile, "find_plan", return_value=None), \
             mock.patch.object(OrchestrateStore, "plan_repo_requires_plan", return_value=False):
            rel = json.loads(gates.judge_check(
                {"goal": "g", "test_command": "pytest", "test_output": "1 passed",
                 "repo_path": str(self.tmp)},
                conversation_id="c-qwen-check",
            ))
        self.assertEqual(llm.calls[-1]["provider"], "custom:basalt")
        self.assertEqual(llm.calls[-1]["model"], "qwen4-35b-a3b")
        self.assertEqual(rel["judge_alias"], "qwen4")
        self.assertEqual(rel["verdict"], "release")

    def test_sol_judges_and_also_spawns_as_a_subagent(self) -> None:
        # The operator ruling: an alias may be judge AND worker. Nothing may refuse `sol` by name
        # or by its provider; only an ENTRY that declares `single_shot` is kept out of spawning.
        block = {
            "basalt_health_url": "http://127.0.0.1:1/v1/models",
            "basalt_probe_timeout_s": 0.05,
            "basalt_probe_ttl_s": 0.0,
            "basalt_load_probe": False,
            "judge_alias": "sol",
            "aliases": [
                {"name": "qwen4", "provider": "custom:basalt", "model": "qwen4-35b-a3b"},
                {"name": "sol", "provider": "openai-codex", "model": "gpt-6.2-sol"},
            ],
        }
        cfg = {"delegation": {"backend": "orchestrate", "backends": {"orchestrate": block}}}
        provider = OrchestrateDelegationProvider()
        route = provider.route_task({"alias": "sol", "goal": "do work"}, cfg["delegation"])
        self.assertEqual(route["provider"], "openai-codex")
        self.assertEqual(route["model"], "gpt-6.2-sol")

        # The JUDGE call with the same alias works too — it never calls route_task.
        settings = load_settings(cfg)
        llm = FakeLlm([SimpleNamespace(
            parsed={"verdict": "run", "summary": "sol ruled", "findings": []},
            model="gpt-6.2-sol",
            provider="openai-codex",
            usage={"total_tokens": 11},
        )])
        gates = GateHandlers(ctx=FakeCtx(cfg, llm), store=self.store,
                             get_settings=lambda: settings)
        out = json.loads(gates.judge_plan(
            {"gate": "plan", "goal": "g", "plan": "1. do it", "repo_path": str(self.tmp)},
            conversation_id="c-sol",
        ))
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["judge_alias"], "sol")
        self.assertEqual(llm.calls[0]["provider"], "openai-codex")
        self.assertEqual(llm.calls[0]["model"], "gpt-6.2-sol")

    def test_an_entry_declaring_single_shot_is_refused_and_a_plain_entry_spawns(self) -> None:
        block = {
            "basalt_health_url": "http://127.0.0.1:1/v1/models",
            "basalt_probe_timeout_s": 0.05,
            "basalt_probe_ttl_s": 0.0,
            "basalt_load_probe": False,
            "aliases": [
                {"name": "judgeonly", "provider": "custom:basalt", "model": "qwen4",
                 "single_shot": True},
                {"name": "worker", "provider": "commandcode", "model": "deepseek-v4.1-flash"},
            ],
        }
        cfg = {"delegation": {"backend": "orchestrate", "backends": {"orchestrate": block}}}
        provider = OrchestrateDelegationProvider()
        with self.assertRaises(DelegationRouteError) as caught:
            provider.route_task({"alias": "judgeonly", "goal": "do work"}, cfg["delegation"])
        self.assertIn("single_shot", str(caught.exception))
        route = provider.route_task({"alias": "worker", "goal": "do work"}, cfg["delegation"])
        self.assertEqual(route["model"], "deepseek-v4.1-flash")

    def test_default_judge_alias_is_todays_sol_alias(self) -> None:
        settings = load_settings(_cfg())
        self.assertEqual(settings.judge_alias, DEFAULT_JUDGE_ALIAS)
        route = settings.judge_route()
        self.assertEqual(route["name"], "sol")
        self.assertEqual(route["provider"], "openai-codex")
        self.assertEqual(route["model"], "gpt-6.2-sol")

    def test_missing_judge_alias_fails_clearly_without_calling_a_model(self) -> None:
        settings = load_settings(_cfg(judge_alias="not-a-real-alias"))
        with self.assertRaises(JudgeAliasError):
            settings.judge_route()
        llm = FakeLlm([])
        gates = GateHandlers(ctx=FakeCtx(_cfg(judge_alias="not-a-real-alias"), llm),
                             store=self.store, get_settings=lambda: settings)
        out = json.loads(gates.judge_plan(
            {"gate": "plan", "goal": "g", "plan": "1. do it", "repo_path": str(self.tmp)},
            conversation_id="c-missing",
        ))
        self.assertFalse(out["ok"])
        self.assertIn("not-a-real-alias", out["error"])
        self.assertIn("Available aliases", out["error"])
        self.assertIn("qwen4", out["error"])
        self.assertIn("sol", out["error"])
        self.assertEqual(llm.calls, [], "a missing judge alias must not silently call Sol")


if __name__ == "__main__":
    unittest.main()
