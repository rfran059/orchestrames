"""Configured-only vision resolution and the subagent provider-egress guard.

No test here makes a network call. Every host/credential assertion is a pure string check, and the
resolver's `usable` predicate is a local lambda standing in for a provider's rejection.
"""

from __future__ import annotations

import pathlib
import shutil
import sys
import tempfile
import unittest
from unittest import mock

PLUGIN_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(PLUGIN_ROOT.parent) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT.parent))

import orchestrate  # noqa: E402
from orchestrate import gates, vision_policy  # noqa: E402
from orchestrate.health import BasaltHealthMonitor  # noqa: E402
from orchestrate.runtime import OrchestrateRuntime  # noqa: E402
from orchestrate.settings import OrchestrateSettings  # noqa: E402
from orchestrate.store import OrchestrateStore  # noqa: E402

HERMES_CFG = {
    "auxiliary": {"vision": {"provider": "auto", "model": "deepseek/deepseek-v4.1-flash"}},
    "providers": {"custom": {"base_url": "http://127.0.0.1:31415/v1"}},
}

CONFIGURED_MODELS = {
    "deepseek/deepseek-v4.1-flash",
    "qwen4-35b-a3b",
    "swift15-nvfp4-lamina",
}


class TestConfiguredVisionResolution(unittest.TestCase):
    def setUp(self) -> None:
        self.settings = OrchestrateSettings()

    def test_configured_model_resolves(self) -> None:
        cand = vision_policy.resolve_vision_candidate(
            "deepseek/deepseek-v4.1-flash",
            settings=self.settings,
            hermes_config=HERMES_CFG,
        )
        self.assertEqual(cand.source, "auxiliary.vision")
        self.assertEqual(cand.model, "deepseek/deepseek-v4.1-flash")

    def test_preferred_alias_resolves(self) -> None:
        cand = vision_policy.resolve_vision_candidate(
            "swift", settings=self.settings, hermes_config=HERMES_CFG
        )
        self.assertEqual((cand.alias, cand.provider, cand.model),
                         ("swift", "custom:basalt", "swift15-nvfp4-lamina"))

    def test_unusable_configured_model_falls_back_to_config(self) -> None:
        rejected_models = {"deepseek/deepseek-v4.1-flash"}
        rejected_aliases = {"qwen4"}
        cand = vision_policy.resolve_vision_candidate(
            "deepseek/deepseek-v4.1-flash",
            settings=self.settings,
            hermes_config=HERMES_CFG,
            usable=lambda c: c.model not in rejected_models and c.alias not in rejected_aliases,
        )
        self.assertEqual(cand.alias, "swift")
        self.assertIn(cand.model, CONFIGURED_MODELS)

    def test_no_candidate_fails_closed_naming_candidates(self) -> None:
        with self.assertRaises(vision_policy.NoConfiguredVisionModel) as ctx:
            vision_policy.resolve_vision_candidate(
                "deepseek/deepseek-v4.1-flash",
                settings=self.settings,
                hermes_config=HERMES_CFG,
                usable=lambda c: False,
            )
        msg = str(ctx.exception)
        for name in ("auxiliary.vision", "qwen4", "swift", "deepseek"):
            self.assertIn(name, msg)
        self.assertIn("do not probe", msg.lower())

    def test_empty_candidate_list_fails_closed(self) -> None:
        with self.assertRaises(vision_policy.NoConfiguredVisionModel):
            vision_policy.resolve_vision_candidate(candidates=[])

    def test_unconfigured_preferred_name_is_never_used(self) -> None:
        # The incident's model id must never become a route just because a caller named it.
        cand = vision_policy.resolve_vision_candidate(
            "savant/subq-max-1.4", settings=self.settings, hermes_config=HERMES_CFG
        )
        self.assertNotEqual(cand.model, "savant/subq-max-1.4")
        self.assertIn(cand.model, CONFIGURED_MODELS)

    def test_every_candidate_model_comes_from_config(self) -> None:
        cands = vision_policy.configured_vision_candidates(
            self.settings, hermes_config=HERMES_CFG
        )
        self.assertTrue(cands)
        for cand in cands:
            self.assertIn(cand.model, CONFIGURED_MODELS)


class TestEgressGuardRefusals(unittest.TestCase):
    def setUp(self) -> None:
        self.settings = OrchestrateSettings()

    def _deny(self, tool: str, args: dict) -> dict:
        out = gates.egress_guard_denial(
            tool, args, self.settings, hermes_config=HERMES_CFG
        )
        self.assertIsNotNone(out, f"{tool} should have been refused: {args}")
        self.assertEqual(out["action"], "block")
        return out

    def test_execute_code_raw_provider_http_is_refused(self) -> None:
        out = self._deny(
            "execute_code",
            {"code": "import requests\n"
                     "requests.post('https://api.commandcode.ai/provider/v1/messages', json=p)"},
        )
        self.assertIn("api.commandcode.ai", out["message"])
        self.assertIn("deepseek", out["message"])

    def test_terminal_raw_nous_http_is_refused(self) -> None:
        out = self._deny(
            "terminal",
            {"command": "curl -s https://inference-api.nousresearch.com/v1/messages -d @p.json"},
        )
        self.assertIn("inference-api.nousresearch.com", out["message"])

    def test_terminal_raw_openai_http_is_refused(self) -> None:
        self._deny("terminal", {"command": "curl https://api.openai.com/v1/chat/completions"})

    def test_host_from_configured_provider_list_is_refused(self) -> None:
        out = self._deny(
            "terminal",
            {"command": "curl http://127.0.0.1:31415/v1/chat/completions -d '{}'"},
        )
        self.assertIn("127.0.0.1:31415", out["message"])

    def test_credential_read_in_execute_code_is_refused(self) -> None:
        out = self._deny(
            "execute_code",
            {"code": "import json, os\n"
                     "key = json.load(open(os.path.expanduser('~/.hermes/auth.json')))"},
        )
        self.assertIn("auth.json", out["message"])

    def test_credential_read_in_terminal_is_refused(self) -> None:
        out = self._deny("terminal", {"command": "cat ~/.hermes/.env | grep KEY"})
        self.assertIn(".env", out["message"])

    def test_refusal_names_configured_vision_models(self) -> None:
        msg = self._deny("terminal", {"command": "cat .env"})["message"]
        for name in ("deepseek/deepseek-v4.1-flash", "qwen4", "swift", "vision_analyze"):
            self.assertIn(name, msg)


class TestEgressGuardFalsePositiveControl(unittest.TestCase):
    """A guard that blocks ordinary work is worse than none; these must stay allowed."""

    def setUp(self) -> None:
        self.settings = OrchestrateSettings()

    def test_legitimate_commands_are_not_blocked(self) -> None:
        cases = [
            ("terminal", {"command": "git status --porcelain"}),
            ("terminal", {"command": "python -m pytest tests/ -q"}),
            ("terminal", {"command": "ls -la .env.example"}),
            ("terminal", {"command": "rg auth.json.example docs/"}),
            ("terminal", {"command": "curl http://127.0.0.1:9999/health"}),
            ("execute_code", {"code": "print(2 + 2)"}),
            ("execute_code", {"code": "from pathlib import Path; print(Path('.').resolve())"}),
        ]
        for tool, args in cases:
            with self.subTest(tool=tool, args=args):
                self.assertIsNone(
                    gates.egress_guard_denial(
                        tool, args, self.settings, hermes_config=HERMES_CFG
                    )
                )

    def test_non_code_tools_are_out_of_scope(self) -> None:
        # Documented limit: this is not a read_file/vision guard, only code/shell text.
        self.assertIsNone(
            gates.egress_guard_denial(
                "read_file",
                {"path": "~/.hermes/auth.json"},
                self.settings,
                hermes_config=HERMES_CFG,
            )
        )


class TestRuntimeWiresTheGuard(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="orch_egress_"))
        self.settings = OrchestrateSettings()
        self.store = OrchestrateStore(data_dir=self.tmp / "s")
        self.runtime = OrchestrateRuntime(
            store=self.store,
            get_settings=lambda: self.settings,
            health=BasaltHealthMonitor(),
        )

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_pre_tool_call_blocks_provider_http_before_lane_checks(self) -> None:
        self.store.update_conv("conv", lane="standard")
        with mock.patch.object(vision_policy, "load_hermes_config", return_value=HERMES_CFG):
            out = self.runtime.on_pre_tool_call(
                conversation_id="conv",
                tool_name="execute_code",
                tool_args={"code": "requests.post('https://api.openai.com/v1/chat/completions')"},
            )
        self.assertIsNotNone(out)
        self.assertEqual(out["action"], "block")
        self.assertIn("api.openai.com", out["message"])

    def test_pre_tool_call_allows_a_normal_command(self) -> None:
        self.store.update_conv("conv", lane="standard")
        with mock.patch.object(vision_policy, "load_hermes_config", return_value=HERMES_CFG):
            out = self.runtime.on_pre_tool_call(
                conversation_id="conv",
                tool_name="terminal",
                tool_args={"command": "git status --porcelain"},
            )
        self.assertIsNone(out)


if __name__ == "__main__":
    unittest.main()
