"""A judge verdict belongs to a ROUTE — provider AND model — never to a model string or a name.

Two defects this pins, both confirmed by review:

1. Attribution matched the response MODEL only. A different provider serving the same model id was
   credited as the selected judge, and the judge budget was charged for it.
2. On an override denial the legacy auxiliary retry was chosen because the alias was NAMED `sol`.
   A repointed alias called `sol` therefore sent the release diff to a route the operator never
   selected. The retry is now allowed only when the aux task's PERSISTED pair is the selected
   route; otherwise the call fails before retrying.

ISOLATION: the aux route comes from the active profile's config, so every test PATCHES the loader
with an explicit `auxiliary:` map. A test that read the operator's real config would pass or fail
depending on their file, which is not a test.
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

from orchestrate import gates as gates_mod  # noqa: E402
from orchestrate.gates import GateHandlers  # noqa: E402
from orchestrate.settings import load_settings  # noqa: E402
from orchestrate.store import OrchestrateStore  # noqa: E402

SOL_PROVIDER = "openai-codex"
SOL_MODEL = "gpt-6.2-sol"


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


class _TrustRefusingLlm(FakeLlm):
    """The host refusing any provider/model override, in the shape gates keys on."""

    def complete_structured(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if kwargs.get("provider") or kwargs.get("model"):
            raise type("PluginLlmTrustError", (PermissionError,), {})("cannot override the provider")
        return self.responses.pop(0)


class FakeState:
    def get(self, key: str, default: Any = None) -> Any:
        return default

    def set(self, key: str, value: Any) -> None:
        pass


class FakeCtx:
    def __init__(self, config: dict[str, Any], llm: Any = None) -> None:
        self.config = config
        self.state = FakeState()
        self.llm = llm or FakeLlm()


def _cfg(aliases: list[dict[str, Any]] | None = None, **block: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "basalt_health_url": "http://127.0.0.1:1/v1/models",
        "basalt_probe_timeout_s": 0.05,
        "basalt_probe_ttl_s": 0.0,
        "basalt_load_probe": False,
    }
    if aliases is not None:
        payload["aliases"] = aliases
    payload.update(block)
    return {"delegation": {"backend": "orchestrate", "backends": {"orchestrate": payload}}}


def _response(model: str, provider: str, verdict: str = "run") -> SimpleNamespace:
    return SimpleNamespace(
        parsed={"verdict": verdict, "summary": "judged", "findings": []},
        model=model, provider=provider, usage={"total_tokens": 10},
    )


def _aux(provider: str, model: str, task: str = "judge_sol") -> dict[str, Any]:
    return {"auxiliary": {task: {"provider": provider, "model": model}}}


class JudgeIdentityIsRouteIdentity(unittest.TestCase):
    """Both halves of the responding identity must match the resolved judge route."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="judge_identity_"))
        self.store = OrchestrateStore(data_dir=self.tmp / "data")
        self.settings = load_settings(_cfg())

    def tearDown(self) -> None:
        import shutil

        shutil.rmtree(self.tmp, ignore_errors=True)

    def _judge(self, llm: Any, settings: Any = None) -> dict[str, Any]:
        gates = GateHandlers(ctx=FakeCtx({}, llm), store=self.store,
                             get_settings=lambda: settings or self.settings)
        return json.loads(gates.judge_plan(
            {"gate": "plan", "goal": "g", "plan": "1. do it", "repo_path": str(self.tmp)},
            conversation_id="c-identity",
        ))

    def test_the_route_the_judge_is_pointed_at_names_sol_on_codex(self) -> None:
        route = self.settings.judge_route()
        self.assertEqual((route["provider"], route["model"]), (SOL_PROVIDER, SOL_MODEL))

    def test_same_model_id_from_a_different_provider_is_refused_as_unattributed(self) -> None:
        llm = FakeLlm([_response(SOL_MODEL, "openrouter")])
        out = self._judge(llm)

        self.assertEqual(out["judge_alias"], "fallback_quota",
                         "a different provider serving the same model id is not the selected judge")
        self.assertTrue(out["fallback_used"])
        self.assertIn("openrouter/" + SOL_MODEL, out["fallback_reason"])
        self.assertIn(SOL_PROVIDER, out["fallback_reason"],
                      "the refusal must name the route that was selected")
        self.assertEqual(self.store.budget_status(0, 0)["total_all_time"], 0,
                         "an unattributed answer must not be charged to the judge budget")

    def test_a_matching_provider_and_model_is_credited_and_billed(self) -> None:
        """The control: the fix must not refuse the real judge."""
        llm = FakeLlm([_response(SOL_MODEL, SOL_PROVIDER)])
        out = self._judge(llm)

        self.assertEqual(out["judge_alias"], "sol")
        self.assertFalse(out["fallback_used"])
        self.assertEqual(self.store.budget_status(0, 0)["total_all_time"], 1)

    def test_a_response_with_no_provider_is_not_proof(self) -> None:
        llm = FakeLlm([_response(SOL_MODEL, "")])
        out = self._judge(llm)
        self.assertEqual(out["judge_alias"], "fallback_quota")

    def test_a_bare_family_response_does_not_prove_a_qualified_route(self) -> None:
        """`custom` is a FAMILY, not `custom:basalt`. Two custom entries are different providers."""
        settings = load_settings(_cfg(judge_alias="qwen4"))
        llm = FakeLlm([_response("qwen4-35b-a3b", "custom")])
        out = self._judge(llm, settings)

        self.assertEqual(out["judge_alias"], "fallback_quota",
                         "a family label cannot identify the selected provider INSTANCE")
        self.assertEqual(self.store.budget_status(0, 0)["total_all_time"], 0,
                         "an unproven route must not be charged to the judge budget")

    def test_a_route_with_no_provider_credits_nothing(self) -> None:
        """An unresolved judge provider is no-match, not a wildcard: nothing identifies the route."""
        settings = load_settings(_cfg(aliases=[
            {"name": "qwen4", "provider": "custom:basalt", "model": "qwen4-35b-a3b-4"},
            {"name": "bare-judge", "model": "gpt-x", "single_shot": True},
        ], judge_alias="bare-judge"))
        llm = FakeLlm([_response("gpt-x", "commandcode")])
        out = self._judge(llm, settings)

        self.assertEqual(out["judge_alias"], "fallback_quota")
        self.assertEqual(self.store.budget_status(0, 0)["total_all_time"], 0)


class LegacyRetryFollowsTheRouteNotTheName(unittest.TestCase):
    """The task-only retry is allowed only when the aux task's pair is the selected route."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="judge_retry_"))
        self.store = OrchestrateStore(data_dir=self.tmp / "data")

    def tearDown(self) -> None:
        import shutil

        shutil.rmtree(self.tmp, ignore_errors=True)

    def _judge(self, settings: Any, llm: Any) -> dict[str, Any]:
        gates = GateHandlers(ctx=FakeCtx({}, llm), store=self.store,
                             get_settings=lambda: settings)
        return json.loads(gates.judge_plan(
            {"gate": "plan", "goal": "g", "plan": "1. do it", "repo_path": str(self.tmp)},
            conversation_id="c-retry",
        ))

    def test_the_default_judge_still_retries_when_the_aux_pair_matches(self) -> None:
        settings = load_settings(_cfg())
        llm = _TrustRefusingLlm([_response(SOL_MODEL, SOL_PROVIDER)])
        with mock.patch.object(gates_mod.vision_policy, "load_hermes_config",
                               return_value=_aux(SOL_PROVIDER, SOL_MODEL)):
            out = self._judge(settings, llm)

        self.assertTrue(out["ok"], out)
        self.assertEqual(out["judge_alias"], "sol")
        self.assertEqual(len(llm.calls), 2, "one refused override, then the verified task-only call")
        self.assertNotIn("provider", llm.calls[1])
        self.assertNotIn("model", llm.calls[1])

    def test_a_repointed_alias_named_sol_does_not_retry_another_route(self) -> None:
        """`sol` still exists but now points at deepseek; the aux task still points at Codex."""
        settings = load_settings(_cfg(aliases=[
            {"name": "qwen4", "provider": "custom:basalt", "model": "qwen4-35b-a3b-4"},
            {"name": "sol", "provider": "commandcode",
             "model": "deepseek/deepseek-v4.1-flash", "single_shot": True},
        ]))
        llm = _TrustRefusingLlm([])
        with mock.patch.object(gates_mod.vision_policy, "load_hermes_config",
                               return_value=_aux(SOL_PROVIDER, SOL_MODEL)):
            out = self._judge(settings, llm)

        self.assertFalse(out["ok"], out)
        self.assertIn("judge_sol", out["error"])
        self.assertIn("NOT the selected judge route", out["error"])
        self.assertEqual(len(llm.calls), 1,
                         "the retry must not run on a route the operator did not select")

    def test_an_unreadable_aux_route_never_verifies(self) -> None:
        settings = load_settings(_cfg())
        llm = _TrustRefusingLlm([])
        with mock.patch.object(gates_mod.vision_policy, "load_hermes_config", return_value={}):
            out = self._judge(settings, llm)
        self.assertFalse(out["ok"])
        self.assertEqual(len(llm.calls), 1)

    def test_a_matching_aux_route_under_a_renamed_alias_is_allowed(self) -> None:
        """The name is irrelevant in the other direction too: a `my-judge` alias on the aux pair
        retries, because the ROUTE matches."""
        settings = load_settings(_cfg(
            aliases=[
                {"name": "qwen4", "provider": "custom:basalt", "model": "qwen4-35b-a3b-4"},
                {"name": "my-judge", "provider": "commandcode",
                 "model": "deepseek/deepseek-v4.1-flash", "single_shot": True},
            ],
            judge_alias="my-judge",
        ))
        llm = _TrustRefusingLlm([_response("deepseek/deepseek-v4.1-flash", "commandcode")])
        with mock.patch.object(gates_mod.vision_policy, "load_hermes_config",
                               return_value=_aux("commandcode", "deepseek/deepseek-v4.1-flash")):
            out = self._judge(settings, llm)
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["judge_alias"], "my-judge")

    def test_a_bare_family_label_never_authorises_a_retry(self) -> None:
        """The persisted `custom` does NOT establish `custom:basalt`; the prompt must not be sent."""
        settings = load_settings(_cfg(
            aliases=[
                {"name": "qwen4", "provider": "custom:basalt", "model": "qwen4-35b-a3b"},
                {"name": "local-judge", "provider": "custom:basalt",
                 "model": "qwen4-35b-a3b", "single_shot": True},
            ],
            judge_alias="local-judge",
        ))
        llm = _TrustRefusingLlm([])
        with mock.patch.object(gates_mod.vision_policy, "load_hermes_config",
                               return_value=_aux("custom", "qwen4-35b-a3b")):
            out = self._judge(settings, llm)

        self.assertFalse(out["ok"], out)
        self.assertIn("NOT the selected judge route", out["error"])
        self.assertEqual(len(llm.calls), 1,
                         "a family label must not authorise sending the review")

    def test_an_unresolved_judge_provider_never_authorises_a_retry(self) -> None:
        """With no provider on the selected route, there is no instance to verify — fail closed."""
        settings = load_settings(_cfg(
            aliases=[
                {"name": "qwen4", "provider": "custom:basalt", "model": "qwen4-35b-a3b-4"},
                {"name": "bare-judge", "model": "gpt-x", "single_shot": True},
            ],
            judge_alias="bare-judge",
        ))
        llm = _TrustRefusingLlm([])
        with mock.patch.object(gates_mod.vision_policy, "load_hermes_config",
                               return_value=_aux("commandcode", "gpt-x")):
            out = self._judge(settings, llm)

        self.assertFalse(out["ok"], out)
        self.assertIn("NOT the selected judge route", out["error"])
        self.assertEqual(len(llm.calls), 1, "an unresolved provider must not authorise the retry")

    def test_the_same_provider_instance_and_model_retries(self) -> None:
        """The control: an exact instance+model match still takes the task-only path."""
        settings = load_settings(_cfg(judge_alias="qwen4"))
        llm = _TrustRefusingLlm([_response("qwen4-35b-a3b", "custom:basalt")])
        with mock.patch.object(gates_mod.vision_policy, "load_hermes_config",
                               return_value=_aux("custom:basalt", "qwen4-35b-a3b")):
            out = self._judge(settings, llm)

        self.assertTrue(out["ok"], out)
        self.assertEqual(out["judge_alias"], "qwen4")
        self.assertEqual(len(llm.calls), 2, "one refused override, then the verified call")


if __name__ == "__main__":
    unittest.main()
