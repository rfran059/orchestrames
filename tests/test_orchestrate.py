"""Offline unit tests for the 5-tier orchestrate Hermes plugin (stdlib only)."""

from __future__ import annotations

import hashlib
import http.server
import json
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
if str(PLUGIN_ROOT.parent) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT.parent))

import orchestrate
from orchestrate import gitstate
from orchestrate.commands import OrchestrateCommand
from orchestrate.delegation import DelegationRouteError, OrchestrateDelegationProvider
from orchestrate.gates import GateHandlers
from orchestrate.health import BasaltHealthMonitor
from orchestrate.runtime import OrchestrateRuntime
from orchestrate.settings import load_settings
from orchestrate.store import OrchestrateStore


class FakeState:
    def __init__(self) -> None:
        self._data: dict[str, Any] = {}

    def get(self, key: str, default: Any = None) -> Any:
        return self._data.get(key, default)

    def set(self, key: str, value: Any) -> None:
        self._data[key] = value


class FakeLlm:
    def __init__(self, responses: list[Any]) -> None:
        self.responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def complete_structured(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if not self.responses:
            raise RuntimeError("No stub response left")
        nxt = self.responses.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt


class FakeCtx:
    def __init__(self, config: dict[str, Any] | None = None, llm: Any = None) -> None:
        self.config = config or {}
        self.state = FakeState()
        self.llm = llm or FakeLlm([])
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

    def register_dashboard_route(self, method: str, path: str, handler: Any) -> None:
        self.routes[(method.upper(), path)] = handler


class _MockBasaltHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        body = json.dumps({"data": [{"id": "swift15-iq3_xxs-np8-65k"}]}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt: str, *args: Any) -> None:
        return


def _start_mock_basalt() -> tuple[socketserver.TCPServer, threading.Thread, str]:
    srv = socketserver.TCPServer(("127.0.0.1", 0), _MockBasaltHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, t, f"http://127.0.0.1:{port}/v1/models"


def _parse_simple_yaml_lists(text: str) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    current: str | None = None
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if s.endswith(":") and not s.startswith("-"):
            current = s[:-1].strip()
            out.setdefault(current, [])
        elif s.startswith("- ") and current:
            out[current].append(s[2:].strip())
        elif ":" in s:
            current = None
    return out


class TestOrchestratePluginV2(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="orch_v2_test_"))
        self.store = OrchestrateStore(data_dir=self.tmp / "data", ctx_state=FakeState())
        self.health = BasaltHealthMonitor()
        self.config = {
            "delegation": {
                "backend": "orchestrate",
                "backends": {
                    "orchestrate": {
                        "default_tier": "local",
                        "max_parallel_subagents": 8,
                        "basalt_health_url": "http://127.0.0.1:1/v1/models",
                        "basalt_probe_timeout_s": 0.2,
                        "basalt_probe_ttl_s": 0.0,
                        "sol_budget": {"per_day": 2, "per_week": 5},
                        "escalation": {"local_fail_threshold": 2, "deepseek_fail_threshold": 2},
                    }
                },
            }
        }
        self.settings = load_settings(self.config)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_manifest_matches_registration_and_no_reasoning_flags(self) -> None:
        ctx = FakeCtx(config=self.config)
        orchestrate.register(ctx)
        manifest = _parse_simple_yaml_lists((PLUGIN_ROOT / "plugin.yaml").read_text(encoding="utf-8"))
        self.assertEqual(set(manifest["provides_tools"]), set(ctx.tools.keys()))
        self.assertEqual(set(manifest["provides_hooks"]), set(ctx.hooks.keys()))
        self.assertIn("orchestrate", ctx.commands)
        self.assertIn("orchestrate", ctx.skills)
        self.assertEqual(len(ctx.delegation_providers), 1)
        self.assertEqual(ctx.aux_tasks["orchestrate_sol"]["defaults"], {})
        self.assertEqual(ctx.aux_tasks["orchestrate_fallback"]["defaults"], {})

    def test_5_tier_routing_and_live_basalt_online_offline_reroute(self) -> None:
        srv, thread, live_url = _start_mock_basalt()
        try:
            cfg = json.loads(json.dumps(self.config))
            cfg["delegation"]["backends"]["orchestrate"]["basalt_health_url"] = live_url
            cfg["delegation"]["backends"]["orchestrate"]["tiers"] = [
                dict(t, health_url=live_url) if t["name"] == "local" else dict(t)
                for t in load_settings(cfg).tiers
            ]
            dcfg = cfg["delegation"]

            logged: list[dict[str, Any]] = []
            provider = OrchestrateDelegationProvider(health=self.health, on_route=logged.append)

            tmap = load_settings(cfg).tier_map()
            self.assertEqual(tmap["local"]["context_length"], 65536)
            self.assertEqual(tmap["flint"]["context_length"], 262144)
            self.assertEqual(tmap["beam"]["context_length"], 1000000)
            self.assertEqual(tmap["deepseek"]["context_length"], 1000000)

            r_scout = provider.route_task({"agent_role": "scout", "goal": "map files"}, dcfg)
            self.assertEqual(r_scout["model"], "swift15-iq3_xxs-np8-65k")
            self.assertEqual(r_scout["fallback_providers"], [])
            self.assertNotIn("reasoning_effort", r_scout)
            self.assertEqual(r_scout["label"], "local:scout")

            r_worker = provider.route_task({"agent_role": "worker", "goal": "mapped edit"}, dcfg)
            self.assertEqual(r_worker["model"], "swift15-iq3_xxs-np8-65k")
            self.assertEqual(r_worker["label"], "local:worker")

            r_coder = provider.route_task({"agent_role": "coder", "goal": "write tests"}, dcfg)
            self.assertEqual(r_coder["model"], "recursive/flint-v1.1:free")
            self.assertNotIn("reasoning_effort", r_coder)

            r_thinker = provider.route_task({"agent_role": "thinker", "goal": "refactor module"}, dcfg)
            self.assertEqual(r_thinker["model"], "reflection/beam-contributor:free")
            self.assertNotIn("reasoning_effort", r_thinker)

            r_spec = provider.route_task({"agent_role": "specialist", "goal": "hard race"}, dcfg)
            self.assertEqual(r_spec["model"], "deepseek/deepseek-v4.1-flash")

            r_rev = provider.route_task({"agent_role": "reviewer", "goal": "audit diff"}, dcfg)
            self.assertEqual(r_rev["model"], "deepseek/deepseek-v4.1-flash")

            with self.assertRaises(DelegationRouteError):
                provider.route_task({"tier": "sol", "goal": "sneak sol"}, dcfg)

            # Shut down Basalt -> scout skips to Beam (1M), worker skips to Flint (262k)
            srv.shutdown()
            srv.server_close()
            thread.join(timeout=2)
            self.health.invalidate()

            r_scout_off = provider.route_task({"agent_role": "scout", "goal": "map files offline"}, dcfg)
            self.assertEqual(r_scout_off["model"], "reflection/beam-contributor:free")
            self.assertEqual(r_scout_off["label"], "beam:scout(basalt-offline)")

            r_worker_off = provider.route_task({"agent_role": "worker", "goal": "mapped edit offline"}, dcfg)
            self.assertEqual(r_worker_off["model"], "recursive/flint-v1.1:free")
            self.assertEqual(r_worker_off["label"], "flint:worker(basalt-offline)")

            rt = OrchestrateRuntime(
                store=self.store, get_settings=lambda: load_settings(cfg), health=self.health
            )
            ctx_off = rt.on_pre_llm_call(conversation_id="c_off", user_message="read the repo")["context"]
            self.assertIn("Local Basalt: OFFLINE", ctx_off)
            self.assertIn("skip local", ctx_off)
            self.assertTrue(logged[-1]["basalt_offline_reroute"])
        finally:
            try:
                srv.shutdown()
                srv.server_close()
            except Exception:
                pass

    def test_high_lane_auto_raise_plan_gate_and_fingerprinted_commit_gate(self) -> None:
        has_git = shutil.which("git") is not None
        repo = self.tmp / "repo"
        repo.mkdir()
        auth_file = repo / "auth.py"
        auth_file.write_text("def verify(tok):\n    return tok == 'ok'\n", encoding="utf-8")

        if has_git:
            subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True)
            subprocess.run(["git", "add", "auth.py"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

        def run_git(r: Path, *args: str) -> None:
            subprocess.run(["git", *args], cwd=r, check=False, capture_output=True)

        def _fake_fp(repo_path: str | None = None) -> tuple[str, str]:
            digest = hashlib.sha256(auth_file.read_bytes()).hexdigest()
            return str(repo), digest

        def _fake_snap(repo_path: str | None = None, max_diff_chars: int = 24000) -> gitstate.GitSnapshot:
            root, fp = _fake_fp(repo_path)
            txt = auth_file.read_text(encoding="utf-8")
            return gitstate.GitSnapshot(
                repo_root=root,
                head="abc1234",
                fingerprint=fp,
                status_short=" M auth.py",
                diff_stat=" auth.py | 2 +-",
                diff_text=txt,
                truncated=False,
                has_changes=True,
            )

        llm = FakeLlm(
            [
                SimpleNamespace(
                    parsed={"verdict": "change", "summary": "Add constant-time compare", "findings": []},
                    model="OpenAI/gpt-6.2-sol",
                    provider="openai-codex",
                    usage={"total_tokens": 300},
                ),
                SimpleNamespace(
                    parsed={"verdict": "run", "summary": "Looks safe", "findings": [], "approved_scope": "auth.py"},
                    model="OpenAI/gpt-6.2-sol",
                    provider="openai-codex",
                    usage={"total_tokens": 310},
                ),
                SimpleNamespace(
                    parsed={"verdict": "release", "summary": "Clean diff and passing proof", "findings": []},
                    model="CommandCode/deepseek/deepseek-v4.1-flash",
                    provider="custom:command_code",
                    usage={"total_tokens": 420},
                ),
            ]
        )
        ctx = FakeCtx(config=self.config, llm=llm)
        runtime = OrchestrateRuntime(store=self.store, get_settings=lambda: self.settings, health=self.health)
        gates = GateHandlers(ctx=ctx, store=self.store, get_settings=lambda: self.settings)

        patch_ctx = (
            mock.patch.multiple(gitstate, compute_diff_fingerprint=_fake_fp, collect_snapshot=_fake_snap)
            if not has_git
            else mock.MagicMock(__enter__=lambda s: None, __exit__=lambda s, *a: None)
        )

        with patch_ctx:
            pre = runtime.on_pre_llm_call(conversation_id="c1", user_message="Refactor the auth token verification")
            self.assertIsNotNone(pre)
            self.assertIn("AUTO-RAISED lane to HIGH", pre["context"])
            self.assertEqual(self.store.get_conv("c1")["lane"], "high")

            self.assertIsNone(
                runtime.on_pre_llm_call(conversation_id="c1", parent_session_id="c1", user_message="child")
            )

            # The per-edit plan gate is gone: an edit is allowed in the high lane before any plan.
            self.assertIsNone(
                runtime.on_pre_tool_call(conversation_id="c1", tool_name="write_file", tool_args={"path": "auth.py"})
            )

            res1 = json.loads(
                gates.sol_plan({"gate": "plan", "goal": "Fix auth", "plan": "1. Edit auth.py"}, conversation_id="c1")
            )
            self.assertEqual(res1["verdict"], "change")
            self.assertFalse(res1["edits_unblocked"])
            self.assertEqual(res1["judge_tier"], "sol")
            # A 'change' verdict no longer blocks anything.
            self.assertIsNone(
                runtime.on_pre_tool_call(conversation_id="c1", tool_name="patch",
                                         tool_args={"path": "auth.py", "old_string": "a", "new_string": "b"})
            )

            res2 = json.loads(
                gates.sol_plan(
                    {"gate": "plan", "goal": "Fix auth", "plan": "1. Use hmac.compare_digest"},
                    conversation_id="c1",
                )
            )
            self.assertEqual(res2["verdict"], "run")
            # `edits_unblocked` is now informational: there is no per-edit plan gate.
            self.assertTrue(res2["edits_unblocked"])
            self.assertEqual(res2["budget"]["remaining_today"], 0)
            # An edit is allowed with no plan approval at all — the gate is gone by design.
            self.assertIsNone(
                runtime.on_pre_tool_call(
                    conversation_id="c1", tool_name="patch",
                    tool_args={"path": "auth.py", "old_string": "a", "new_string": "b"},
                )
            )

            auth_file.write_text(
                "import hmac\ndef verify(tok):\n    return hmac.compare_digest(tok, 'ok')\n",
                encoding="utf-8",
            )

            blk_commit = runtime.on_pre_tool_call(
                conversation_id="c1",
                tool_name="terminal",
                tool_args={"command": f'git.exe -C "{repo}" commit -m "harden auth"'},
            )
            self.assertEqual(blk_commit["action"], "block")

            res3 = json.loads(
                gates.sol_check(
                    {
                        "repo_path": str(repo),
                        "goal": "Constant-time auth check",
                        "test_command": "pytest",
                        "test_output": "1 passed",
                    },
                    conversation_id="c1",
                )
            )
            self.assertTrue(res3["ok"])
            self.assertEqual(res3["verdict"], "release")
            self.assertTrue(res3["fallback_used"])
            self.assertEqual(res3["fallback_reason"], "sol_budget_exhausted")
            self.assertEqual(res3["judge_tier"], "fallback_deepseek")
            released_fp = res3["fingerprint"]

            # THE REGRESSION THIS TEST USED TO MISS: staging the identical change must not void
            # the release. The old fingerprint hashed `git status` and the staged/unstaged split,
            # so `git add` alone changed it and every real commit was blocked.
            run_git(repo, "add", "-A")
            _, fp_after_add = gitstate.compute_diff_fingerprint(str(repo))
            self.assertEqual(
                fp_after_add[:16], released_fp,
                "staging a byte-identical change must not change the fingerprint",
            )

            # And the commit is therefore allowed WITHOUT any second sol_check call.
            self.assertIsNone(
                runtime.on_pre_tool_call(
                    conversation_id="c1",
                    tool_name="terminal",
                    tool_args={"command": f'git -C "{repo}" commit -m "harden auth"'},
                )
            )

            auth_file.write_text("# sneaky post-check edit\n", encoding="utf-8")
            blk_void = runtime.on_pre_tool_call(
                conversation_id="c1",
                tool_name="terminal",
                tool_args={"command": f'git -C "{repo}" commit -m "sneaky"'},
            )
            self.assertEqual(blk_void["action"], "block")
            self.assertIn("fingerprint mismatch", blk_void["message"])

    def test_escalation_counter_and_reset(self) -> None:
        runtime = OrchestrateRuntime(store=self.store, get_settings=lambda: self.settings, health=self.health)
        for _ in range(2):
            runtime.on_post_tool_call(
                conversation_id="c2",
                tool_name="terminal",
                tool_args={"command": "pytest tests/"},
                result=json.dumps({"exit_code": 1, "output": "FAILED"}),
            )
        ctx_2 = runtime.on_pre_llm_call(conversation_id="c2", user_message="keep going")["context"]
        self.assertIn("ESCALATION (2 consecutive", ctx_2)
        self.assertIn("agent_role=specialist", ctx_2)

        for _ in range(2):
            runtime.on_post_tool_call(
                conversation_id="c2",
                tool_name="terminal",
                tool_args={"command": "pytest tests/"},
                result="Exit code: 1\nAssertionError",
            )
        ctx_4 = runtime.on_pre_llm_call(conversation_id="c2", user_message="still failing")["context"]
        self.assertIn("DEADLOCK ESCALATION (4 consecutive", ctx_4)
        self.assertIn("sol_plan(gate='deadlock')", ctx_4)

        runtime.on_post_tool_call(
            conversation_id="c2",
            tool_name="terminal",
            tool_args={"command": "pytest tests/"},
            result=json.dumps({"exit_code": 0, "output": "12 passed"}),
        )
        self.assertEqual(self.store.get_conv("c2")["consecutive_failures"], 0)

    def test_slash_commands_probe_and_8_lane_concurrency(self) -> None:
        cmd = OrchestrateCommand(store=self.store, get_settings=lambda: self.settings, health=self.health)
        self.assertIn("ON", cmd.handle("status", conversation_id="c3"))
        self.assertIn("OFFLINE", cmd.handle("probe", conversation_id="c3"))
        self.assertIn("OFF", cmd.handle("off", conversation_id="c3"))
        self.assertFalse(self.store.is_enabled())
        self.assertIn("ON", cmd.handle("on", conversation_id="c3"))
        self.assertIn("UNLOCKED", cmd.handle("unlock", conversation_id="c3"))
        # Per-conversation now: unlocking c3 must not unlock c4.
        self.assertTrue(self.store.is_conv_unlocked("c3"))
        self.assertFalse(self.store.is_conv_unlocked("c4"))
        self.assertIn("ENFORCED", cmd.handle("lock", conversation_id="c3"))
        self.assertIn("monthly", cmd.handle("budget", conversation_id="c3").lower())

        errors: list[Exception] = []

        def worker(idx: int) -> None:
            try:
                for step in range(10):
                    self.store.record_tier_dispatch("flint" if idx % 2 == 0 else "beam", 1)
                    self.store.append_ledger("route", worker=idx, step=step, tier="local")
                    self.store.update_conv(f"conv-{idx}", last_failed_command=f"step-{step}")
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])
        counts = self.store.tier_request_counts()
        self.assertEqual(counts["flint"], 40)
        self.assertEqual(counts["beam"], 40)
        self.assertGreaterEqual(len(self.store.read_ledger(limit=100)), 80)



class OrchestrateV3TelemetryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="orchestrate_v3_test_"))
        self.cfg: dict[str, Any] = {
            "delegation": {
                "backends": {
                    "orchestrate": {
                        "basalt_health_url": "http://127.0.0.1:1/v1/models",
                        "basalt_probe_timeout_s": 0.1,
                        "telemetry": {
                            "data_dir": str(self.tmp / "telemetry_data"),
                            "cache_ttl_seconds": 300.0,
                            "soft_compact_ratio": 0.72,
                            "hard_compact_ratio": 0.88,
                            "loop_repeat_threshold": 3,
                            "loop_oscillation_window": 6,
                        },
                    }
                }
            }
        }
        self._handles: list[Any] = []

    def tearDown(self) -> None:
        for h in self._handles:
            try:
                h.ledger.close()
            except Exception:
                pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _register_ctx(self, cfg: dict[str, Any] | None = None) -> FakeCtx:
        ctx = FakeCtx(config=cfg or self.cfg)
        orchestrate.register(ctx)
        h = getattr(ctx, "_orchestrate_telemetry", None)
        if h is not None:
            self._handles.append(h)
        return ctx

    def test_v3_registration_routes_commands_engine_and_desktop_plugin(self) -> None:
        ctx = self._register_ctx()
        self.assertIn("tokens", ctx.commands)
        self.assertIn("orchestrate", ctx.commands)
        self.assertEqual([e.name for e in ctx.context_engines], ["orchestrate_cache_aware"])
        self.assertIn(("GET", "/telemetry"), ctx.routes)
        self.assertIn(("POST", "/reset"), ctx.routes)

        desktop_js = (PLUGIN_ROOT / "desktop" / "plugin.js").read_text(encoding="utf-8")
        self.assertIn("const PLUGIN_ID = 'orchestrate'", desktop_js)
        self.assertIn("STATUSBAR_AREAS.right", desktop_js)
        self.assertIn("/telemetry?window=", desktop_js)

    def test_ledger_normalization_subagent_rollup_and_cache_bust(self) -> None:
        from orchestrate.telemetry import TelemetryConfig, TelemetryLedger, normalize_usage

        oa = normalize_usage({
            "prompt_tokens": 10000,
            "completion_tokens": 500,
            "prompt_tokens_details": {"cached_tokens": 7000},
            "completion_tokens_details": {"reasoning_tokens": 200},
        })
        self.assertEqual((oa.in_new, oa.cache_read, oa.cache_write, oa.out, oa.reasoning), (3000, 7000, 0, 500, 200))

        anth = normalize_usage({
            "input_tokens": 1200,
            "cache_read_input_tokens": 8000,
            "cache_creation_input_tokens": 400,
            "output_tokens": 300,
        })
        self.assertEqual((anth.in_new, anth.cache_read, anth.cache_write, anth.out), (1200, 8000, 400, 300))

        ds = normalize_usage({
            "prompt_cache_hit_tokens": 9000,
            "prompt_cache_miss_tokens": 1000,
            "completion_tokens": 250,
        })
        self.assertEqual((ds.in_new, ds.cache_read, ds.out), (1000, 9000, 250))

        cfg = TelemetryConfig(data_dir=self.tmp / "ledger_test")
        ledger = TelemetryLedger(cfg)
        self._handles.append(SimpleNamespace(ledger=ledger))

        ledger.on_session_start("s1", conversation_id="conv-1")
        ledger.record_api_call(
            session_id="s1",
            conversation_id="conv-1",
            model="CommandCode/deepseek/deepseek-v4.1-flash",
            usage_raw={"prompt_cache_hit_tokens": 8000, "prompt_cache_miss_tokens": 2000, "completion_tokens": 500},
        )
        ledger.register_subagent_start(
            parent_session_id="s1",
            conversation_id="conv-1",
            child_session_id="child-1",
            child_subagent_id="task-1",
            route_label="flint:coder",
        )
        ledger.record_api_call(
            session_id="child-1",
            subagent_id="task-1",
            model="recursive/flint-v1.1:free",
            usage_raw={"prompt_tokens": 20000, "completion_tokens": 1000},
        )
        ledger.record_api_call(
            session_id="s1",
            conversation_id="conv-1",
            model="OpenAI/gpt-6.2-sol",
            usage_raw={"prompt_tokens": 2000, "completion_tokens": 500},
            kind="auxiliary",
            aux_task="orchestrate_sol",
        )

        ledger.mark_event("s1", "session:compress", conversation_id="conv-1")
        ledger.record_api_call(
            session_id="s1",
            conversation_id="conv-1",
            model="CommandCode/deepseek/deepseek-v4.1-flash",
            usage_raw={
                "input_tokens": 1000,
                "cache_read_input_tokens": 1000,
                "cache_creation_input_tokens": 5000,
                "output_tokens": 200,
            },
        )

        snap = ledger.snapshot(conversation_id="conv-1", window="session")
        self.assertGreater(snap["non_primary_pct"], 90.0)
        self.assertGreater(snap["non_paid_pct"], 45.0)
        self.assertIsNotNone(snap["last_cache_bust"])
        self.assertEqual(snap["last_cache_bust"]["culprit"], "session:compress")

        ledger.reset_session(conversation_id="conv-1")
        snap_after = ledger.snapshot(conversation_id="conv-1", window="session")
        snap_24h = ledger.snapshot(window="24h")
        self.assertEqual(snap_after["totals"]["total"], 0)
        self.assertGreater(snap_24h["totals"]["total"], 30000)

        ledger.flush()
        ledger.close()
        ledger2 = TelemetryLedger(cfg)
        self._handles.append(SimpleNamespace(ledger=ledger2))
        self.assertGreater(ledger2.snapshot(window="24h")["totals"]["total"], 30000)

    def test_loop_guard_blocks_repeat_and_oscillation_without_downgrade(self) -> None:
        from orchestrate.telemetry import TelemetryConfig, TelemetryLedger, ToolLoopGuard

        cfg = TelemetryConfig(data_dir=self.tmp / "loop_test", loop_repeat_threshold=3)
        ledger = TelemetryLedger(cfg)
        self._handles.append(SimpleNamespace(ledger=ledger))
        guard = ToolLoopGuard(cfg, ledger)

        for i in range(3):
            res = guard.on_pre_tool_call(
                conversation_id="c1",
                tool_name="terminal",
                tool_args={"command": "pytest"},
                tool_call_id=f"tc-{i}",
            )
            self.assertIsNone(res)
            guard.on_post_tool_call(
                conversation_id="c1",
                tool_name="terminal",
                tool_args={"command": "pytest"},
                tool_call_id=f"tc-{i}",
                result={"exit_code": 1},
            )

        blocked = guard.on_pre_tool_call(
            conversation_id="c1",
            tool_name="terminal",
            tool_args={"command": "pytest"},
            tool_call_id="tc-3",
        )
        self.assertIsNotNone(blocked)
        self.assertEqual(blocked["action"], "block")
        self.assertIn("repeated 3x", blocked["message"])

        seq = [
            ("patch", {"file": "a.py"}),
            ("terminal", {"command": "pytest a.py"}),
            ("patch", {"file": "a.py"}),
            ("terminal", {"command": "pytest a.py"}),
        ]
        for idx, (tname, targs) in enumerate(seq):
            self.assertIsNone(
                guard.on_pre_tool_call(
                    conversation_id="c2",
                    tool_name=tname,
                    tool_args=targs,
                    tool_call_id=f"osc-{idx}",
                )
            )
            guard.on_post_tool_call(
                conversation_id="c2",
                tool_name=tname,
                tool_args=targs,
                tool_call_id=f"osc-{idx}",
                status="error",
                error_message="boom",
            )

        osc_block = guard.on_pre_tool_call(
            conversation_id="c2",
            tool_name="patch",
            tool_args={"file": "a.py"},
            tool_call_id="osc-4",
        )
        self.assertIsNotNone(osc_block)
        self.assertEqual(osc_block["action"], "block")
        self.assertIn("oscillating", osc_block["message"])

        self.assertEqual(ledger.snapshot(conversation_id="c1")["loop_blocks"], 1)
        self.assertEqual(ledger.snapshot(conversation_id="c2")["loop_blocks"], 1)

    def test_cache_aware_compaction_defers_warm_and_compacts_hard_or_cold(self) -> None:
        from orchestrate.telemetry import CacheAwareContextEngine, TelemetryConfig, TelemetryLedger

        now = [1000.0]
        cfg = TelemetryConfig(
            data_dir=self.tmp / "compact_test",
            cache_ttl_seconds=300.0,
            soft_compact_ratio=0.72,
            hard_compact_ratio=0.88,
        )
        ledger = TelemetryLedger(cfg)
        self._handles.append(SimpleNamespace(ledger=ledger))
        engine = CacheAwareContextEngine(cfg, ledger, clock=lambda: now[0])
        engine.on_session_start(session_id="s-comp")

        engine.update_from_response(
            usage={"prompt_tokens": 780_000, "cache_read_input_tokens": 600_000}
        )
        should, reason = engine.should_compress_info(780_000)
        self.assertFalse(should)
        self.assertIn("deferred", str(reason))
        self.assertEqual(ledger.snapshot(session_id="s-comp")["compactions_deferred"], 1)

        should_hard, reason_hard = engine.should_compress_info(900_000)
        self.assertTrue(should_hard)
        self.assertIn("hard_ceiling", str(reason_hard))

        now[0] += 301.0
        should_cold, reason_cold = engine.should_compress_info(780_000)
        self.assertTrue(should_cold)
        self.assertEqual(reason_cold, "soft_ceiling_cold_cache")

        engine.compress([{"role": "user", "content": "hi"}], current_tokens=780_000)
        self.assertEqual(ledger.snapshot(session_id="s-comp")["compactions"], 1)

    def test_task_level_only_escalation_ladder_never_hits_sol(self) -> None:
        from orchestrate.telemetry import TaskEscalationTracker, TelemetryConfig, TelemetryLedger

        srv, _thread, basalt_url = _start_mock_basalt()
        try:
            cfg_dict = {
                "basalt_health_url": basalt_url,
                "basalt_probe_timeout_s": 1.0,
            }
            tcfg = TelemetryConfig(data_dir=self.tmp / "esc_test")
            ledger = TelemetryLedger(tcfg)
            self._handles.append(SimpleNamespace(ledger=ledger))
            tracker = TaskEscalationTracker(tcfg, ledger)
            provider = OrchestrateDelegationProvider(
                health=BasaltHealthMonitor(), escalation=tracker
            )

            r1 = provider.route_task(
                {"agent_role": "worker", "goal": "Fix parser bug", "conversation_id": "c-esc"},
                cfg_dict,
            )
            self.assertEqual(r1["model"], "swift15-iq3_xxs-np8-65k")

            tracker.on_subagent_start(
                conversation_id="c-esc",
                child_subagent_id="t1",
                agent_role="worker",
                label="local:worker",
                child_goal="Fix parser bug",
            )
            tracker.on_subagent_stop(
                conversation_id="c-esc",
                child_subagent_id="t1",
                status="failed",
                error="stuck",
                model="swift15-iq3_xxs-np8-65k",
            )
            r2 = provider.route_task(
                {"agent_role": "worker", "goal": "Fix parser bug", "conversation_id": "c-esc"},
                cfg_dict,
            )
            self.assertEqual(r2["model"], "recursive/flint-v1.1:free")
            self.assertIn("escalated", r2["label"])

            r3 = provider.route_task(
                {"agent_role": "coder", "goal": "Hard bug", "escalate_from": "flint", "conversation_id": "c-esc"},
                cfg_dict,
            )
            self.assertEqual(r3["model"], "reflection/beam-contributor:free")

            r4 = provider.route_task(
                {"agent_role": "thinker", "goal": "Harder bug", "escalate_from": "beam", "conversation_id": "c-esc"},
                cfg_dict,
            )
            self.assertEqual(r4["model"], "deepseek/deepseek-v4.1-flash")

            r5 = provider.route_task(
                {"agent_role": "specialist", "goal": "Hardest bug", "escalate_from": "deepseek", "conversation_id": "c-esc"},
                cfg_dict,
            )
            self.assertEqual(r5["model"], "deepseek/deepseek-v4.1-flash")
            self.assertGreaterEqual(ledger.snapshot(conversation_id="c-esc")["escalations"], 3)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_tokens_command_rest_routes_and_status_integration(self) -> None:
        ctx = self._register_ctx()

        for hook in ctx.hooks["post_api_request"]:
            hook(
                session_id="sess-9",
                conversation_id="conv-9",
                model="recursive/flint-v1.1:free",
                usage={"prompt_tokens": 12000, "completion_tokens": 800},
            )

        tok_out = ctx.commands["tokens"]["handler"]("", conversation_id="conv-9")
        self.assertIn("Session Token Spread", tok_out)
        self.assertIn("100% non-Sol", tok_out)
        self.assertIn("recursive/flint-v1.1:free", tok_out)

        orch_tok = ctx.commands["orchestrate"]["handler"]("tokens 24h", conversation_id="conv-9")
        self.assertIn("Rolling 24h Token Spread", orch_tok)
        orch_status = ctx.commands["orchestrate"]["handler"]("status", conversation_id="conv-9")
        self.assertIn("Telemetry: 100% non-Sol", orch_status)

        tool_out = json.loads(
            ctx.tools["orchestrate_status"]["handler"]({}, conversation_id="conv-9")
        )
        self.assertIn("telemetry", tool_out)
        self.assertEqual(tool_out["telemetry"]["non_primary_pct"], 100.0)

        snap = ctx.routes[("GET", "/telemetry")](window="session", session_id="conv-9")
        self.assertEqual(snap["totals"]["total"], 12800)
        reset_snap = ctx.routes[("POST", "/reset")](session_id="conv-9")
        self.assertEqual(reset_snap["totals"]["total"], 0)

    def test_vision_tasks_never_land_on_text_only_flint_or_beam(self) -> None:
        """Flint and Beam are text-only APIs, so an image task must reroute to a vision tier."""
        from orchestrate.health import ProbeResult

        cfg = {"delegation": {"backend": "orchestrate", "backends": {"orchestrate": {}}}}
        health = BasaltHealthMonitor()
        online = ProbeResult(
            url="x", online=True, status_code=200, latency_ms=1, checked_at=0.0
        )
        health.check = lambda *a, **k: online  # type: ignore[assignment]
        provider = OrchestrateDelegationProvider(health=health)
        seen: list[dict[str, Any]] = []
        provider._on_route = seen.append  # type: ignore[assignment]

        # flint (coder) -> deepseek
        r = provider.route_task(
            {"agent_role": "coder", "goal": "read screenshot", "vision_required": True}, cfg
        )
        self.assertEqual(r["model"], "deepseek/deepseek-v4.1-flash")
        self.assertIn("vision-rerouted", r["label"])
        self.assertTrue(seen[-1]["vision_rerouted"])
        self.assertEqual(seen[-1]["requested_tier"], "flint")

        # beam (thinker) -> deepseek, not the 65k local tier
        r = provider.route_task(
            {"agent_role": "thinker", "goal": "read diagram", "vision_required": True}, cfg
        )
        self.assertEqual(r["model"], "deepseek/deepseek-v4.1-flash")
        self.assertTrue(seen[-1]["vision_rerouted"])

        # explicit tier=flint cannot smuggle an image task onto a text-only model
        r = provider.route_task(
            {"tier": "flint", "goal": "ocr this", "vision_required": True}, cfg
        )
        self.assertNotIn(r["model"], {"recursive/flint-v1.1:free", "reflection/beam-contributor:free"})

        # already-vision-capable tiers: deepseek is trusted statically; local is probed, and with
        # no reachable Basalt it must NOT be assumed capable (that assumption sent an image to a
        # text-only quant and the child had to decode the PNG by hand).
        seen.clear()
        r = provider.route_task({"tier": "deepseek", "goal": "look", "vision_required": True}, cfg)
        self.assertFalse(seen[-1]["vision_rerouted"], "deepseek")
        seen.clear()
        r = provider.route_task({"tier": "local", "goal": "look", "vision_required": True}, cfg)
        self.assertTrue(seen[-1]["vision_rerouted"], "local must be probed, not assumed")
        self.assertEqual(r["model"], "deepseek/deepseek-v4.1-flash")

        # a text task still reaches flint
        r = provider.route_task({"agent_role": "coder", "goal": "fix lint"}, cfg)
        self.assertEqual(r["model"], "recursive/flint-v1.1:free")

    def test_tiers_use_providers_that_exist_on_this_host(self) -> None:
        """Guard the model/provider ids against the drift that broke routing."""
        cfg = {"delegation": {"backend": "orchestrate", "backends": {"orchestrate": {}}}}
        tiers = load_settings(cfg).tier_map()
        # Basalt takes bare ids; a `basalt/` prefix 404s on its /v1/chat/completions.
        self.assertEqual(tiers["local"]["model"], "swift15-iq3_xxs-np8-65k")
        self.assertFalse(tiers["local"]["model"].startswith("basalt/"))
        # Flint/Beam come from Command Code, not OpenRouter, and are text-only.
        for name in ("flint", "beam"):
            self.assertEqual(tiers[name]["provider"], "commandcode", name)
            self.assertFalse(tiers[name]["supports_vision"], name)
        # The vendor-prefixed DeepSeek id is rejected with 400 by the endpoint.
        self.assertEqual(tiers["deepseek"]["model"], "deepseek/deepseek-v4.1-flash")
        self.assertEqual(tiers["deepseek"]["provider"], "commandcode")
        self.assertTrue(tiers["deepseek"]["supports_vision"])

    def test_engine_reports_real_window_and_clones_without_deepcopy(self) -> None:
        """The wrapper must expose the inner compressor's window and clone without pickling locks."""
        from orchestrate.telemetry import CacheAwareContextEngine, TelemetryConfig, TelemetryLedger

        cfg = TelemetryConfig(data_dir=self.tmp / "clone_test")
        ledger = TelemetryLedger(cfg)
        self._handles.append(SimpleNamespace(ledger=ledger))
        engine = CacheAwareContextEngine(cfg, ledger)

        # Before the host calls update_model(), the configured default window applies (not 256k).
        self.assertEqual(engine.context_length, cfg.default_context_length)

        engine.update_model(model="deepseek/deepseek-v4.1-flash", context_length=1_000_000,
                            provider="commandcode")
        self.assertEqual(engine.context_length, 1_000_000)
        self.assertGreater(engine.threshold_tokens, 0)

        engine.update_from_response(usage={"prompt_tokens": 900_000, "completion_tokens": 5})
        self.assertEqual(engine.last_prompt_tokens, 900_000)
        status = engine.get_status()
        self.assertEqual(status["context_length"], 1_000_000)
        self.assertGreater(status["usage_percent"], 80)

        clone = engine.clone_for_agent()
        self.assertIsNot(clone, engine)
        self.assertEqual(clone.context_length, engine.context_length)
        self.assertIs(clone._ledger, ledger)


    def test_engine_passes_through_to_hermes_when_orchestrate_mode_is_off(self) -> None:
        """With orchestrate mode off, compaction timing must be Hermes's own, untouched."""
        from orchestrate.telemetry import CacheAwareContextEngine, TelemetryConfig, TelemetryLedger

        cfg = TelemetryConfig(data_dir=self.tmp / "passthrough")
        ledger = TelemetryLedger(cfg)
        self._handles.append(SimpleNamespace(ledger=ledger))
        engine = CacheAwareContextEngine(cfg, ledger, clock=lambda: 1000.0, active_check=lambda: False)

        engine.update_model(model="deepseek/deepseek-v4.1-flash", context_length=1_000_000)
        engine.on_session_start(session_id="s-off")
        engine.update_from_response(usage={"prompt_tokens": 780_000, "cache_read_input_tokens": 600_000})

        # Hermes's own threshold (50%) decides; nothing is deferred and no plugin reason is returned.
        should, reason = engine.should_compress_info(780_000)
        self.assertTrue(should)
        self.assertIsNone(reason)
        self.assertEqual(ledger.snapshot(session_id="s-off")["compactions_deferred"], 0)

        # Under the inherited threshold (50% of 1M = 500k) nothing fires, even though the plugin's
        # soft ratio (72%) would also not have fired here.
        should_low, _ = engine.should_compress_info(400_000)
        self.assertFalse(should_low)

        # Flip orchestrate mode on: the cache-aware policy takes over on the same engine.
        engine._active_check = lambda: True
        should_on, reason_on = engine.should_compress_info(780_000)
        self.assertFalse(should_on)
        self.assertIn("deferred", str(reason_on))
        self.assertEqual(ledger.snapshot(session_id="s-off")["compactions_deferred"], 1)


class TestAskUserRelay(unittest.TestCase):
    """Sol's questions must reach the user, never be answered by the orchestrator."""

    def _ctx(self, conv):
        from orchestrate.rules import build_turn_context
        from orchestrate.settings import load_settings

        settings = load_settings(
            {"delegation": {"backend": "orchestrate", "backends": {"orchestrate": {}}}}
        )
        budget = {"remaining_today": 6, "limit_day": 6, "remaining_week": 25, "limit_week": 25}
        return build_turn_context(conv=conv, budget=budget, settings=settings, unlocked=False)

    def test_ask_user_verdict_is_relayed_to_the_human(self) -> None:
        conv = {
            "lane": "high",
            "plan_approved": False,
            "plan_verdict": "ask_user",
            "plan_questions": [
                "Should the migration drop the legacy `users.email` column or keep it?",
                "Is a 15-minute maintenance window acceptable?",
            ],
            "release_verdict": None,
            "consecutive_failures": 0,
            "stop_count": 0,
        }
        ctx = self._ctx(conv)

        self.assertIn("SOL ASKED YOU A QUESTION", ctx)
        self.assertIn("drop the legacy", ctx)
        self.assertIn("maintenance window", ctx)
        self.assertIn("clarify tool", ctx)
        # It must NOT tell the model to keep building.
        self.assertNotIn("ACTION REQUIRED: File edits", ctx)

    def test_ask_user_without_questions_still_stops(self) -> None:
        conv = {
            "lane": "high",
            "plan_approved": False,
            "plan_verdict": "ask_user",
            "plan_questions": [],
            "release_verdict": None,
            "consecutive_failures": 0,
            "stop_count": 0,
        }
        ctx = self._ctx(conv)
        # No questions to relay, but the release gate must still be announced.
        self.assertIn("GATE ACTIVE", ctx)
        self.assertNotIn("SOL ASKED YOU A QUESTION", ctx)

    def test_change_and_run_verdicts_keep_the_old_guidance(self) -> None:
        base = {"lane": "high", "plan_approved": False, "release_verdict": None,
                "consecutive_failures": 0, "stop_count": 0, "plan_questions": []}
        # The per-edit plan gate is gone: a 'change' verdict no longer blocks edits, so the context
        # must not claim file edits are blocked. The release gate is what remains.
        change_ctx = self._ctx({**base, "plan_verdict": "change"})
        self.assertNotIn("ACTION REQUIRED: File edits", change_ctx)
        self.assertIn("GATE ACTIVE", change_ctx)
        self.assertIn("Commit it now", self._ctx({**base, "plan_verdict": "run",
                                                  "release_verdict": "release"}))


class TestSolGateQuotaReporting(unittest.TestCase):
    """A Sol 429 makes the aux ladder answer on the main provider; that must not read as Sol."""

    def setUp(self) -> None:
        import tempfile
        self.tmp = Path(tempfile.mkdtemp(prefix="orch_quota_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_sol_gate_reports_a_quota_fallback_as_not_sol(self) -> None:

        cfg = {"delegation": {"backend": "orchestrate", "backends": {"orchestrate": {}}}}
        settings = load_settings(cfg)
        store = OrchestrateStore(data_dir=self.tmp / "quota_gate")

        # The requested task is orchestrate_sol, but the response model is DeepSeek (the ladder's
        # fallback when Sol is rate limited).
        llm = FakeLlm([
            SimpleNamespace(
                parsed={"verdict": "run", "summary": "Fine", "findings": []},
                model="deepseek/deepseek-v4.1-flash",
                provider="commandcode",
                usage={"total_tokens": 100},
            )
        ])
        gates = GateHandlers(ctx=FakeCtx(llm=llm), store=store, get_settings=lambda: settings)
        out = json.loads(gates.sol_plan(
            {"gate": "plan", "goal": "g", "plan": "p", "files": [], "risks": "", "excerpts": ""}
        ))
        self.assertTrue(out["ok"])
        self.assertEqual(out["judge_tier"], "fallback_quota")
        self.assertTrue(out["fallback_used"])
        self.assertTrue(out["sol_unavailable"])
        self.assertIn("sol_unavailable", out["fallback_reason"])
        self.assertEqual(out["model"], "deepseek/deepseek-v4.1-flash")

        # A genuine Sol response model is still reported as Sol.
        llm2 = FakeLlm([
            SimpleNamespace(
                parsed={"verdict": "run", "summary": "Fine", "findings": []},
                model="gpt-6.2-sol",
                provider="openai-codex",
                usage={"total_tokens": 100},
            )
        ])
        gates2 = GateHandlers(
            ctx=FakeCtx(llm=llm2),
            store=OrchestrateStore(data_dir=self.tmp / "quota_gate2"),
            get_settings=lambda: settings,
        )
        out2 = json.loads(gates2.sol_plan(
            {"gate": "plan", "goal": "g", "plan": "p", "files": [], "risks": "", "excerpts": ""}
        ))
        self.assertEqual(out2["judge_tier"], "sol")
        self.assertFalse(out2["sol_unavailable"])
        self.assertFalse(out2["fallback_used"])


class TestSolBudgetUncapped(unittest.TestCase):
    """The plugin must not impose its own Sol spend ceiling by default."""

    def setUp(self) -> None:
        import tempfile
        self.tmp = Path(tempfile.mkdtemp(prefix="orch_budget_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_zero_limits_mean_uncapped(self) -> None:
        store = OrchestrateStore(data_dir=self.tmp / "b1")
        b = store.budget_status(0, 0)
        self.assertTrue(b["unlimited"])
        self.assertFalse(b["capped"])
        self.assertTrue(b["allowed"])
        self.assertIsNone(b["remaining_today"])
        self.assertIn("no plugin cap", b["summary"])

        # Even after many calls it stays allowed — the provider quota is the real ceiling.
        for _ in range(50):
            store.record_sol_spend(1)
        b2 = store.budget_status(0, 0)
        self.assertTrue(b2["allowed"])
        self.assertEqual(b2["used_today"], 50)
        self.assertIn("50 today", b2["summary"])

    def test_positive_limits_still_gate(self) -> None:
        store = OrchestrateStore(data_dir=self.tmp / "b2")
        for _ in range(6):
            store.record_sol_spend(1)
        b = store.budget_status(6, 25)
        self.assertFalse(b["unlimited"])
        self.assertTrue(b["capped"])
        self.assertFalse(b["allowed"])
        self.assertEqual(b["remaining_today"], 0)

    def test_gate_tries_sol_when_uncapped(self) -> None:
        from orchestrate.gates import GateHandlers

        cfg = {"delegation": {"backend": "orchestrate", "backends": {"orchestrate": {}}}}
        settings = load_settings(cfg)
        self.assertEqual(settings.sol_budget_per_day, 0, "defaults must ship uncapped")

        llm = FakeLlm([
            SimpleNamespace(parsed={"verdict": "run", "summary": "ok", "findings": []},
                            model="gpt-6.2-sol", provider="openai-codex",
                            usage={"total_tokens": 10}),
        ])
        store = OrchestrateStore(data_dir=self.tmp / "b3")
        for _ in range(3):  # burn past the old hardcoded 6/day? no — just prove no pre-refusal
            store.record_sol_spend(1)
        gates = GateHandlers(ctx=FakeCtx(llm=llm), store=store, get_settings=lambda: settings)
        out = json.loads(gates.sol_plan(
            {"gate": "plan", "goal": "g", "plan": "p", "files": [], "risks": "", "excerpts": ""}
        ))
        self.assertEqual(out["judge_tier"], "sol", "uncapped gate must actually call Sol")
        self.assertFalse(out["fallback_used"])
        self.assertEqual(out["fallback_reason"], "")


class TestOrchestratorMayAsk(unittest.TestCase):
    """The orchestrator must be told it owns asking, and children are noted as unable to ask."""

    def test_turn_context_grants_the_ask(self) -> None:
        from orchestrate.rules import build_turn_context
        from orchestrate.settings import load_settings

        settings = load_settings({"delegation": {"backend": "orchestrate", "backends": {"orchestrate": {}}}})
        store = OrchestrateStore()
        conv = store.get_conv("ask-grant")
        ctx = build_turn_context(
            conv=conv,
            budget=store.budget_status(0, 0),
            settings=settings,
            unlocked=False,
        )
        self.assertIn("ASKING THE USER", ctx)


class TestMonthlyAllowance(unittest.TestCase):
    """flint and beam each have 1000 requests/month; exhaustion overflows to paid DeepSeek."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="orch_quota_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _provider(self, store: OrchestrateStore) -> OrchestrateDelegationProvider:
        health = BasaltHealthMonitor()
        from orchestrate.health import ProbeResult
        health.check = lambda *a, **k: ProbeResult(  # type: ignore[assignment]
            url="x", online=True, status_code=200, latency_ms=1, checked_at=0.0
        )
        return OrchestrateDelegationProvider(health=health, quota=store)

    def test_atomic_reserve_never_exceeds_the_cap(self) -> None:
        """8 concurrent reserves against a cap of 3 must grant exactly 3."""
        store = OrchestrateStore(data_dir=self.tmp / "atomic")
        granted: list[bool] = []
        lock = threading.Lock()

        def worker() -> None:
            res = store.reserve_tier_slot("flint", 3)
            with lock:
                granted.append(bool(res["granted"]))

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sum(granted), 3, f"cap over-granted: {granted}")
        self.assertEqual(store.quota_status("flint", 3)["used"], 3)

    def test_cap_is_per_model_not_shared(self) -> None:
        store = OrchestrateStore(data_dir=self.tmp / "per_model")
        for _ in range(5):
            store.reserve_tier_slot("flint", 5)
        self.assertTrue(store.quota_status("flint", 5)["exhausted"])
        self.assertFalse(store.quota_status("beam", 5)["exhausted"],
                         "beam has its own 1000; flint's usage must not consume it")

    def test_month_rollover_resets_the_allowance(self) -> None:
        store = OrchestrateStore(data_dir=self.tmp / "rollover")
        store.reserve_tier_slot("flint", 2, month="2026-12")
        store.reserve_tier_slot("flint", 2, month="2026-12")
        self.assertTrue(store.quota_status("flint", 2, month="2026-12")["exhausted"])
        self.assertFalse(store.quota_status("flint", 2, month="2027-01")["exhausted"])

    def test_exhaustion_overflows_to_deepseek(self) -> None:
        store = OrchestrateStore(data_dir=self.tmp / "overflow")
        provider = self._provider(store)
        cfg = {"delegation": {"backends": {"orchestrate": {
            "free_tier_monthly_cap": {"flint": 1, "beam": 1},
            "free_tier_cap_overflow": "deepseek",
        }}}}
        first = provider.route_task({"agent_role": "coder", "goal": "a"}, cfg)
        self.assertEqual(first["model"], "recursive/flint-v1.1:free")
        second = provider.route_task({"agent_role": "coder", "goal": "b"}, cfg)
        self.assertEqual(second["model"], "deepseek/deepseek-v4.1-flash")
        self.assertIn("cap-overflow", second["label"])

    def test_exhaustion_refuses_when_overflow_disabled(self) -> None:
        store = OrchestrateStore(data_dir=self.tmp / "refuse")
        provider = self._provider(store)
        cfg = {"delegation": {"backends": {"orchestrate": {
            "free_tier_monthly_cap": {"flint": 1},
            "free_tier_cap_overflow": "refuse",
        }}}}
        provider.route_task({"agent_role": "coder", "goal": "a"}, cfg)
        with self.assertRaises(DelegationRouteError) as cm:
            provider.route_task({"agent_role": "coder", "goal": "b"}, cfg)
        self.assertIn("exhausted", str(cm.exception))

    def test_budget_command_shows_monthly_headroom(self) -> None:
        store = OrchestrateStore(data_dir=self.tmp / "cmd")
        cmd = OrchestrateCommand(store=store, get_settings=lambda: load_settings(
            {"delegation": {"backends": {"orchestrate": {
                "free_tier_monthly_cap": {"flint": 1000, "beam": 1000}}}}}
        ), health=BasaltHealthMonitor())
        out = cmd.handle("budget", conversation_id="c")
        self.assertIn("flint: 0/1000", out)
        self.assertIn("beam: 0/1000", out)


class TestGateScope(unittest.TestCase):
    """Gates must follow the governed conversation and fail closed, not text-match."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="orch_scope_"))
        self.store = OrchestrateStore(data_dir=self.tmp / "s")
        self.runtime = OrchestrateRuntime(
            store=self.store,
            get_settings=lambda: load_settings(
                {"delegation": {"backends": {"orchestrate": {}}}}),
            health=BasaltHealthMonitor(),
        )
        self.store.update_conv("parent", lane="high")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_unlock_is_per_conversation(self) -> None:
        self.store.set_conv_unlocked("other", True)
        blocked = self.runtime.on_pre_tool_call(
            conversation_id="parent", tool_name="execute_code", tool_args={"code": "1"}
        )
        self.assertEqual(blocked["action"], "block",
                         "another conversation's unlock must not disarm this one")

    def test_subagent_inherits_the_parent_lane(self) -> None:
        denied = self.runtime.on_pre_tool_call(
            conversation_id="child-conv", parent_session_id="parent",
            tool_name="write_file", tool_args={"path": "x.py"},
        )
        # write_file is allowed (no plan gate) but the code tool below proves inheritance.
        self.assertIsNone(denied)
        denied = self.runtime.on_pre_tool_call(
            conversation_id="child-conv", parent_session_id="parent",
            tool_name="execute_code", tool_args={"code": "open('x','w')"},
        )
        self.assertEqual(denied["action"], "block",
                         "a child of a gated parent must inherit the gate")
        # And a child whose parent is NOT gated is not blocked.
        self.store.update_conv("std-parent", lane="standard")
        self.assertIsNone(
            self.runtime.on_pre_tool_call(
                conversation_id="child2", parent_session_id="std-parent",
                tool_name="execute_code", tool_args={"code": "x"},
            )
        )

    def test_code_tools_are_blocked_in_the_high_lane(self) -> None:
        for tool in ("execute_code", "python_repl"):
            out = self.runtime.on_pre_tool_call(
                conversation_id="parent", tool_name=tool, tool_args={"code": "x"}
            )
            self.assertEqual(out["action"], "block", tool)

    def test_shell_is_gated_only_for_commit_and_push(self) -> None:
        """The lane gates git commit/push and nothing else about shell execution.

        A `pre_tool_call` string check cannot enforce read-only shell use, so none is claimed: a
        read-only allowlist was tried, rejected twice by review, and removed. What must hold is
        that ordinary commands run freely while the commit/push gate still fires.
        """
        # Ordinary reads and writes both run: no allowlist is pretended.
        for cmd in ("ls -la", "git status", "git -C repo log --oneline -5",
                    "python -m pytest -q", "echo x > f.py", "sed -i 's/a/b/' f.py"):
            self.assertIsNone(
                self.runtime.on_pre_tool_call(
                    conversation_id="parent", tool_name="terminal", tool_args={"command": cmd}
                ),
                cmd,
            )
        # The release gate is the real control and still fires without a release verdict.
        for cmd in ("git commit -m x", "git push origin main",
                    "git -C repo commit -a -m x", "bash -c 'git commit -m x'"):
            out = self.runtime.on_pre_tool_call(
                conversation_id="parent", tool_name="terminal", tool_args={"command": cmd}
            )
            self.assertIsNotNone(out, cmd)
            self.assertEqual(out["action"], "block", cmd)

    def test_code_tools_stay_blocked_even_without_a_shell_allowlist(self) -> None:
        """`execute_code` is still refused: arbitrary code cannot be inspected before it runs."""
        for tool in ("execute_code", "python_repl"):
            out = self.runtime.on_pre_tool_call(
                conversation_id="parent", tool_name=tool, tool_args={"code": "x"}
            )
            self.assertEqual(out["action"], "block", tool)

    def test_the_gate_is_command_string_scoped_by_design(self) -> None:
        """Documents the honest limit: an indirect git call is not seen by the hook.

        This is a REGRESSION GUARD ON THE CLAIM, not on enforcement. If someone later advertises
        the gate as a security boundary, this test is the reminder that it only reads the
        `terminal` command string.
        """
        # A read command runs freely.
        self.assertIsNone(
            self.runtime.on_pre_tool_call(
                conversation_id="parent", tool_name="terminal",
                tool_args={"command": "python build.py"},  # may commit internally
            )
        )
        # Only the literal form is caught.
        self.assertIsNotNone(
            self.runtime.on_pre_tool_call(
                conversation_id="parent", tool_name="terminal",
                tool_args={"command": "git commit -m x"},
            )
        )

    def test_legacy_readonly_commands_config_warns_instead_of_failing(self) -> None:
        """An existing config with the removed allowlist must still load, loudly."""
        with self.assertWarns(UserWarning):
            settings = load_settings({"delegation": {"backends": {"orchestrate": {
                "readonly_commands": [r"^\s*ls"],
            }}}})
        self.assertIsNotNone(settings)

    def test_commit_matcher_catches_wrappers_and_paths(self) -> None:
        from orchestrate.rules import is_commit_or_push
        pat = load_settings(None).commit_command_pattern
        wrapper = load_settings(None).shell_wrapper_pattern
        for cmd in ('git commit -m x', '  git commit -m x', "bash -c 'git commit -m x'",
                    '/usr/bin/git commit -m x', 'git ci -m x', 'git push origin main'):
            self.assertTrue(is_commit_or_push(cmd, pat, wrapper), cmd)


class TestEscalationRealPayloads(unittest.TestCase):
    """Escalation must read the keys Hermes actually sends."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="orch_esc_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_failure_is_recorded_from_child_status(self) -> None:
        from orchestrate.telemetry import TaskEscalationTracker, TelemetryConfig, TelemetryLedger

        cfg = TelemetryConfig(data_dir=self.tmp / "e")
        ledger = TelemetryLedger(cfg)
        self.addCleanup(ledger.close)
        tracker = TaskEscalationTracker(cfg, ledger)
        tracker.on_subagent_start(
            parent_session_id="p1", child_subagent_id="sa-1", child_session_id="c1",
            child_role="scout", child_goal="map files",
        )
        tracker.on_subagent_stop(
            parent_session_id="p1", child_subagent_id="sa-1", child_session_id="c1",
            child_role="scout", child_status="failed",
        )
        tier, escalated = tracker.resolve_route(
            session_id="p1", conversation_id="p1",
            task={"goal": "map files"}, requested_tier="local", role_hint="scout",
        )
        self.assertTrue(escalated, "a failed child must escalate its retry")
        # local -> flint is one rung; the old bug jumped local failures straight to deepseek.
        self.assertEqual(tier, "flint")

    def test_unknown_tier_does_not_jump_to_the_top(self) -> None:
        from orchestrate.telemetry import TaskEscalationTracker, TelemetryConfig, TelemetryLedger

        cfg = TelemetryConfig(data_dir=self.tmp / "j")
        ledger = TelemetryLedger(cfg)
        self.addCleanup(ledger.close)
        tracker = TaskEscalationTracker(cfg, ledger)
        # A bare role name must resolve through its default tier, never the ladder's end.
        self.assertEqual(tracker.next_tier("scout"), "flint")
        self.assertIsNone(tracker.next_tier("deepseek"))


class TestTelemetryHygiene(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="orch_hyg_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_24h_window_reads_rotated_backups(self) -> None:
        import time as _time
        from orchestrate.telemetry import TelemetryConfig, TelemetryLedger

        cfg = TelemetryConfig(data_dir=self.tmp / "rot", max_log_bytes=65536, log_backups=3)
        TelemetryLedger(cfg).close()
        base = Path(cfg.resolved_data_dir())
        now = _time.time()

        def ev(ts: float, n: int) -> str:
            return json.dumps({
                "type": "api_call", "ts": ts, "route_key": "r", "label": "Orchestrator",
                "model": "deepseek/deepseek-v4.1-flash", "kind": "orchestrator",
                "in_new": n, "cache_read": 0, "cache_write": 0, "out": 10, "reasoning": 0,
            }) + "\n"

        (base / "telemetry.jsonl.1").write_text(ev(now - 60, 1000), encoding="utf-8")
        (base / "telemetry.jsonl").write_text(ev(now - 30, 500), encoding="utf-8")
        ledger = TelemetryLedger(cfg)
        self.addCleanup(ledger.close)
        self.assertEqual(ledger.snapshot(window="24h")["totals"]["in_new"], 1500)

    def test_solar_mini_is_not_classified_as_sol(self) -> None:
        from orchestrate.telemetry import TelemetryConfig

        cfg = TelemetryConfig()
        self.assertFalse(cfg.is_primary_model("upstage/solar-mini4:free"))
        self.assertFalse(cfg.is_paid_model("upstage/solar-mini4:free"))
        self.assertTrue(cfg.is_primary_model("gpt-6.2-sol"))
        self.assertTrue(cfg.is_primary_model("openai/gpt-6.2-sol"))

    def test_unrelated_untracked_file_does_not_authorize_a_push(self) -> None:
        """A leftover diff must not release a push of a commit that was never reviewed."""
        repo = self.tmp / "pushrepo"
        repo.mkdir()
        for args in (("init", "-q", "-b", "main"), ("config", "user.email", "t@t.t"),
                     ("config", "user.name", "t")):
            subprocess.run(["git", *args], cwd=repo, capture_output=True)
        (repo / "a.py").write_text("1\n", encoding="utf-8")
        subprocess.run(["git", "add", "-A"], cwd=repo, capture_output=True)
        subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, capture_output=True)

        store = OrchestrateStore(data_dir=self.tmp / "ps")
        runtime = OrchestrateRuntime(
            store=store,
            get_settings=lambda: load_settings({"delegation": {"backends": {"orchestrate": {}}}}),
            health=BasaltHealthMonitor(),
        )
        store.update_conv("p", lane="high", release_repo_path=str(repo))
        out = runtime.on_pre_tool_call(
            conversation_id="p", tool_name="terminal",
            tool_args={"command": f'git -C "{repo}" push origin main'},
        )
        self.assertEqual(out["action"], "block")

    def test_risk_regex_ignores_quoted_scout_output(self) -> None:
        from orchestrate.rules import detect_high_risk
        from orchestrate.settings import load_settings as _ls

        pats = _ls(None).high_risk_patterns
        # Today's actual false positive: the word appeared in a quoted audit table.
        quoted = (
            "Here are the findings.\n\n"
            "| Sev | Issue |\n| --- | --- |\n| A | auth token handling |\n\n"
            "```python\nrotate the api_key secret\n```\n"
        )
        self.assertIsNone(detect_high_risk(quoted, pats))
        # A real request still raises.
        self.assertIsNotNone(detect_high_risk("rotate the production api key now", pats))
        self.assertIsNone(detect_high_risk("add a note about the authorization header", pats))
        self.assertIsNone(detect_high_risk("update the release notes", pats))


if __name__ == "__main__":
    unittest.main()
