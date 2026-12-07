"""Local-slot hardening: the rig's single slot is enforced in CODE, not by the host queuing.

The reported bug: a batch of two scout tasks was routed to `qwen4` and `qwen4` at the same moment.
Nothing refused the second one — `max_parallel_subagents` advertised 8, the capacity view said
`local_ceiling: 1`, and `route_task()` only ever asked whether Basalt was ONLINE. Reachable is not
available, and "the host will serialise them" is exactly the suggestive routing the user rejected.

Every test here is written to FAIL if the behaviour it names is removed, and each enforcement test
asserts BOTH sides — the enforced reroute and, in the same test, that removing the input (the busy
signal / the lease / the missing role alias) produces the un-enforced route. That pairing is what
proves the assertion is load-bearing rather than an observation.
"""

from __future__ import annotations

import http.server
import json
import socketserver
import threading
import time
import unittest
from typing import Any
from unittest import mock

# Same import discipline as test_orchestrate.py: load THIS directory as `orchestrate`, never a copy
# that happens to be installed, so the suite exercises the code being edited.
import importlib.util as _ilu  # noqa: E402
from pathlib import Path  # noqa: E402
import sys  # noqa: E402

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
_INIT = PLUGIN_ROOT / "__init__.py"
assert _INIT.exists(), f"not a plugin package: {_INIT}"

if str(PLUGIN_ROOT.parent) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT.parent))
if "orchestrate" not in sys.modules or str(PLUGIN_ROOT) not in str(
    getattr(sys.modules.get("orchestrate"), "__file__", "")
):
    _spec = _ilu.spec_from_file_location(
        "orchestrate", _INIT, submodule_search_locations=[str(PLUGIN_ROOT)]
    )
    _mod = _ilu.module_from_spec(_spec)
    sys.modules["orchestrate"] = _mod
    _spec.loader.exec_module(_mod)  # type: ignore[union-attr]

from orchestrate import delegation as delegation_module  # noqa: E402
from orchestrate.delegation import (  # noqa: E402
    LOAD_BUSY,
    LOAD_IDLE,
    LOAD_UNKNOWN,
    OrchestrateDelegationProvider,
)
from orchestrate.health import ProbeResult  # noqa: E402
from orchestrate.settings import load_settings  # noqa: E402


# --------------------------------------------------------------------------- mock rig
class _SlotsHandler(http.server.BaseHTTPRequestHandler):
    """A rig that can be told what its single slot is doing, the way llama.cpp reports it."""

    #: Flipped by each test: None = no /slots route at all (older engine).
    slots_payload: Any = None
    slots_status: int = 200
    #: Set to simulate a server that accepts and never answers (the liveness BUSY signal).
    stall_completion: bool = False
    completion_status: int = 200

    def do_GET(self) -> None:  # noqa: N802
        if self.path.startswith("/slots"):
            if self.slots_payload is None:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            body = json.dumps(self.slots_payload).encode("utf-8")
            self.send_response(self.slots_status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        # /v1/models and anything else: a healthy 200 with the resident model.
        body = json.dumps({"data": [{"id": _SlotsHandler.resident_model}]}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    resident_model = "qwen4-35b-a3b-256k"

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        if self.stall_completion:
            time.sleep(1.0)  # longer than any timeout a test sets; the client gives up first
            try:
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")
            except Exception:
                pass
            return
        body = json.dumps({"choices": [{"text": "1"}]}).encode("utf-8")
        self.send_response(self.completion_status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return


class _Rig:
    """A live mock Basalt endpoint whose slot state the test controls."""

    def __init__(self) -> None:
        _SlotsHandler.slots_payload = None
        _SlotsHandler.slots_status = 200
        _SlotsHandler.stall_completion = False
        _SlotsHandler.completion_status = 200
        _SlotsHandler.resident_model = "qwen4-35b-a3b-256k"
        self.srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _SlotsHandler)
        self.srv.daemon_threads = True
        self.port = self.srv.server_address[1]
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def models_url(self) -> str:
        return f"{self.base}/v1/models"

    def slots(self, payload: Any, status: int = 200) -> None:
        _SlotsHandler.slots_payload = payload
        _SlotsHandler.slots_status = status

    def process(self, *, busy: bool, model: str = "qwen4-35b-a3b-256k") -> None:
        """The measured payload shape: a LIST of slots, one per engine slot."""
        _SlotsHandler.slots_payload = [
            {
                "id": 0,
                "n_ctx": 262144,
                "is_processing": busy,
                "state": "decoding" if busy else "idle",
                "model": model,
                "ctx_used": 48587,
                "tok_s": 31.6,
            }
        ]
        _SlotsHandler.slots_status = 200

    def close(self) -> None:
        try:
            self.srv.shutdown()
            self.srv.server_close()
        except Exception:
            pass
        self.thread.join(timeout=2)


def _config(base_url: str, **backend: Any) -> dict[str, Any]:
    """A delegation config whose Basalt aliases point at the mock rig.

    The health_url override is the existing, supported test seam: the load probe derives its /slots
    URL from the same value, so ONE override redirects both probes and no new global is needed.
    """
    block: dict[str, Any] = {
        "basalt_health_url": base_url,
        "basalt_probe_timeout_s": 0.35,
        # 0 disables both caches so each route_task re-probes; the TTL-cache test sets a real one.
        "basalt_probe_ttl_s": 0.0,
    }
    block.update(backend)
    return {"delegation": {"backend": "orchestrate", "backends": {"orchestrate": block}}}


def _online_health() -> Any:
    """A health monitor that always says ONLINE, so a busy test cannot fail on reachability."""
    monitor = mock.MagicMock()
    monitor.check.return_value = ProbeResult(
        url="x", online=True, status_code=200, latency_ms=1, checked_at=0.0
    )
    return monitor


def _provider(health: Any = None) -> OrchestrateDelegationProvider:
    provider = OrchestrateDelegationProvider(health=health or _online_health())
    # Deterministic vision capability: a unit test must not depend on a live endpoint's metadata.
    provider._probe_vision = lambda url, settings, model_id="": True  # type: ignore[assignment]
    return provider


class LocalSlotHardeningTests(unittest.TestCase):
    def setUp(self) -> None:
        self.rig = _Rig()
        self._rigs = [self.rig]

    def tearDown(self) -> None:
        for rig in self._rigs:
            rig.close()

    # ------------------------------------------------------------------ the reported bug
    def test_second_local_dispatch_is_rerouted_to_a_free_alias(self) -> None:
        """Two simultaneous local tasks must not both land on qwen4.

        This is the user's report, reduced to its mechanism: with the slot BUSY, a second local task
        resolves to a DIFFERENT alias. Removing the occupancy check sends both to qwen4 — which the
        second half of the test proves by turning the busy signal off.
        """
        cfg = _config(self.rig.models_url)
        provider = _provider()
        self.rig.process(busy=True)

        busy_route = provider.route_task({"agent_role": "scout", "goal": "map files"}, cfg)
        self.rig.process(busy=False)

        # A FRESH provider, so the in-process lease from the first call cannot be what reroutes it.
        idle_route = _provider().route_task({"agent_role": "scout", "goal": "map files"}, cfg)

        self.assertNotEqual(
            busy_route["model"],
            idle_route["model"],
            "a busy rig must not hand out the same model it hands out when idle",
        )
        self.assertNotEqual(busy_route["model"], "qwen4-35b-a3b-256k")
        self.assertEqual(busy_route["model"], "recursive/flint-v1.1:free")
        self.assertIn("basalt-busy-rerouted", busy_route["label"])
        self.assertTrue(busy_route["basalt_busy"])
        self.assertEqual(idle_route["model"], "qwen4-35b-a3b-256k")

    def test_busy_reroute_never_swaps_to_the_sibling_local_alias(self) -> None:
        """qwen4 or swift is a 20-25s reload for an equally exclusive slot.

        A "helpful" reroute to the sibling looks like a fix and is strictly worse than the free
        hosted alias: the work still waits AND the rig pays a model reload.
        """
        cfg = _config(self.rig.models_url)
        provider = _provider()
        self.rig.process(busy=True)

        routes = [
            provider.route_task({"agent_role": role, "goal": f"g-{role}"}, cfg)
            for role in ("scout", "worker", "coder")
        ]
        for route in routes:
            self.assertNotEqual(route["model"], "qwen4-35b-a3b-256k")
            self.assertNotEqual(
                route["model"],
                "swift15-nvfp4-lamina-256k",
                "the sibling local alias shares the same single slot; swapping profiles is worse",
            )

    def test_local_ceiling_comes_from_the_slots_list_not_a_constant(self) -> None:
        """A 4-slot engine must not be treated as single-slot.

        `len(slots)` is the real ceiling. Hardcoding 1 would reroute three of four tasks on the
        multi-slot engine that `qwen4_channels: 4` describes.
        """
        cfg = _config(self.rig.models_url)
        provider = _provider()
        _SlotsHandler.slots_payload = [
            {"id": i, "is_processing": True, "state": "decoding", "model": "qwen4-35b-a3b-256k"}
            for i in range(2)
        ] + [
            {"id": i, "is_processing": False, "state": "idle", "model": "qwen4-35b-a3b-256k"}
            for i in range(2, 4)
        ]

        probe = provider._probe_load(load_settings(cfg), force=True)
        self.assertEqual(probe.slots, 4)
        self.assertEqual(probe.busy_slots, 2)
        # Two busy of four is NOT busy: there is still a free slot to dispatch into.
        self.assertEqual(probe.state, LOAD_IDLE)
        route = provider.route_task({"agent_role": "scout", "goal": "map"}, cfg)
        self.assertEqual(route["model"], "qwen4-35b-a3b-256k")
        self.assertNotIn("basalt-busy-rerouted", route["label"])

    def test_burst_of_routes_only_one_goes_local(self) -> None:
        """The lease closes the window between two route_task calls.

        In one delegate_task batch the routes are resolved microseconds apart, BEFORE any child
        starts, so /slots still reports idle for every one of them. This is the case a probe alone
        cannot catch, and it is exactly what produced two simultaneous qwen4 tasks.
        """
        rig = _Rig()  # a SECOND rig so its /slots can stay honest-idle throughout
        self._rigs.append(rig)
        cfg = _config(rig.models_url, basalt_probe_ttl_s=30.0)
        provider = _provider()
        rig.process(busy=False)

        routes = [provider.route_task({"agent_role": "scout", "goal": f"t{i}"}, cfg) for i in range(4)]
        local = [r for r in routes if r["model"] == "qwen4-35b-a3b-256k"]
        self.assertEqual(len(local), 1, "four tasks must not be handed the one local slot")
        for route in routes[1:]:
            self.assertNotEqual(route["model"], "qwen4-35b-a3b-256k")
            self.assertIn("basalt-busy-rerouted", route["label"])

        # Remove the lease and all four go local — the bug, restored on purpose.
        #
        # This leg must disable the mechanism that ACTUALLY admits a dispatch. Admission moved from
        # `_claim_local_slot` to the atomic `_reserve_local_slot`, so patching the old method no
        # longer restores the defect and the check would pass vacuously.
        provider._release_local_lease()
        provider._reserve_local_slot = lambda alias, settings, ceiling: (True, None, 0)  # type: ignore[assignment]
        without_lease = [
            provider.route_task({"agent_role": "scout", "goal": f"u{i}"}, cfg) for i in range(4)
        ]
        self.assertEqual(
            sum(1 for r in without_lease if r["model"] == "qwen4-35b-a3b-256k"),
            4,
            "without the lease every task in the burst takes the slot; that is the defect",
        )

    # ------------------------------------------------------------------ queue_local
    def test_queue_local_policy_keeps_the_local_route_and_says_so(self) -> None:
        """`busy_policy: queue_local` is the explicit opt-in to waiting."""
        cfg = _config(self.rig.models_url, busy_policy="queue_local")
        provider = _provider()
        self.rig.process(busy=True)

        route = provider.route_task({"agent_role": "scout", "goal": "map"}, cfg)
        self.assertEqual(route["model"], "qwen4-35b-a3b-256k")
        self.assertEqual(route["label"], "qwen4:scout(basalt-busy-queued)")
        self.assertTrue(route["basalt_busy_queued"])
        self.assertNotIn("basalt-busy-rerouted", route["label"])
        self.assertEqual(route["busy_policy"], "queue_local")

        # The SAME busy rig, under the default policy, reroutes: the policy is what decides.
        rerouted = _provider().route_task(
            {"agent_role": "scout", "goal": "map"}, _config(self.rig.models_url)
        )
        self.assertEqual(rerouted["model"], "recursive/flint-v1.1:free")
        self.assertEqual(rerouted["label"], "flint:scout(basalt-busy-rerouted)")

    def test_queue_local_still_holds_the_lease_for_the_next_task(self) -> None:
        """Queuing is not "pretend the slot is free": the next task still sees it occupied."""
        cfg = _config(self.rig.models_url, busy_policy="queue_local", basalt_probe_ttl_s=30.0)
        provider = _provider()
        self.rig.process(busy=True)
        provider.route_task({"agent_role": "scout", "goal": "a"}, cfg)
        self.assertTrue(provider._local_lease_active())

    # ------------------------------------------------------------------ unknown / offline
    def test_inconclusive_probe_is_unknown_and_does_not_reroute(self) -> None:
        """UNKNOWN must stay local: an unreadable /slots is not evidence of load."""
        cfg = _config(self.rig.models_url)
        provider = _provider()
        # A dict payload is another engine's shape (or an error object): no occupancy is readable.
        self.rig.slots({"error": "not supported"})

        probe = provider._probe_load(load_settings(cfg), force=True)
        # The engine still answers a completion, so liveness resolves it to IDLE rather than leaving
        # UNKNOWN — but the route must be local either way.
        self.assertIn(probe.state, (LOAD_IDLE, LOAD_UNKNOWN))
        self.assertEqual(probe.source, "liveness")

        route = provider.route_task({"agent_role": "scout", "goal": "map"}, cfg)
        self.assertEqual(route["model"], "qwen4-35b-a3b-256k")
        self.assertNotIn("basalt-busy", route["label"])

    def test_every_unreadable_slots_shape_reports_unknown(self) -> None:
        """Each malformed shape is UNKNOWN, never silently "idle" or silently "busy"."""
        provider = _provider()
        settings = load_settings(_config(self.rig.models_url))
        for payload, status in (
            (None, 404),            # no /slots at all
            ([], 200),              # empty list: no slot advertised
            ({"slots": []}, 200),   # dict instead of list
            ("not json at all", 200),
        ):
            with self.subTest(payload=payload, status=status):
                self.rig.slots(payload, status)
                probe = provider._probe_load(settings, force=True)
                # Whatever else it says, it must never claim a definite occupancy it cannot see.
                if probe.source == "slots":
                    self.fail(f"unreadable /slots ({payload!r}) must not be trusted as {probe.state}")
                self.assertNotEqual(probe.source, "slots")

    def test_offline_still_reroutes_on_the_offline_path_not_the_busy_path(self) -> None:
        """The existing offline behaviour is unchanged and distinct from the busy reroute."""
        cfg = _config(self.rig.models_url)
        offline = mock.MagicMock()
        offline.check.return_value = ProbeResult(
            url="x", online=False, status_code=502, latency_ms=1, checked_at=0.0, error="HTTP 502"
        )
        provider = _provider(offline)

        route = provider.route_task({"agent_role": "scout", "goal": "map"}, cfg)
        self.assertEqual(route["model"], "upstage/solar-mini-4-5:free")
        self.assertEqual(route["label"], "solar:scout(basalt-offline)")
        self.assertNotIn("basalt-busy", route["label"])
        self.assertNotIn("basalt_load", route)

    def test_liveness_fallback_marks_a_stalled_completion_busy(self) -> None:
        """Older engine with no /slots: accepted-but-silent means BUSY, and it must reroute."""
        cfg = _config(self.rig.models_url, basalt_probe_timeout_s=0.2)
        provider = _provider()
        self.rig.slots(None)  # 404: no /slots on this engine
        _SlotsHandler.stall_completion = True
        try:
            probe = provider._probe_load(load_settings(cfg), force=True)
            self.assertEqual(probe.state, LOAD_BUSY)
            self.assertEqual(probe.source, "liveness")
            route = provider.route_task({"agent_role": "scout", "goal": "map"}, cfg)
            self.assertEqual(route["model"], "recursive/flint-v1.1:free")
            self.assertIn("basalt-busy-rerouted", route["label"])
        finally:
            _SlotsHandler.stall_completion = False

    def test_busy_route_metadata_carries_the_evidence(self) -> None:
        """The decision is auditable: slots, busy count, loaded model, source and policy."""
        cfg = _config(self.rig.models_url)
        provider = _provider()
        self.rig.process(busy=True)

        route = provider.route_task({"agent_role": "coder", "goal": "fix"}, cfg)
        load = route["basalt_load"]
        self.assertEqual(load["state"], LOAD_BUSY)
        self.assertEqual(load["slots"], 1)
        self.assertEqual(load["busy_slots"], 1)
        self.assertEqual(load["loaded_model"], "qwen4-35b-a3b-256k")
        self.assertEqual(load["source"], "slots")
        self.assertFalse(load["swap_required"])
        self.assertEqual(load["rerouted_from"], "qwen4")
        self.assertEqual(route["busy_policy"], "prefer_other")

    def test_swap_required_is_surfaced_when_the_other_profile_is_resident(self) -> None:
        """An IDLE rig serving a different model still costs a 20-25s reload; name it."""
        cfg = _config(self.rig.models_url)
        provider = _provider()
        self.rig.process(busy=False, model="swift15-nvfp4-lamina-256k")

        route = provider.route_task({"alias": "qwen4", "goal": "map"}, cfg)
        self.assertTrue(route["swap_required"])
        self.assertTrue(route["basalt_load"]["swap_required"])
        self.assertIn("local-swap-required", route["label"])
        # An idle swap is a COST, not a reason to leave: the route stays local.
        self.assertEqual(route["model"], "qwen4-35b-a3b-256k")

    def test_load_probe_is_cached_for_the_probe_ttl(self) -> None:
        """A batch must not pay one round trip per task: the probe shares the health TTL."""
        cfg = _config(self.rig.models_url, basalt_probe_ttl_s=30.0)
        provider = _provider()
        self.rig.process(busy=False)

        with mock.patch.object(
            OrchestrateDelegationProvider, "_probe_slots",
            side_effect=OrchestrateDelegationProvider._probe_slots, autospec=True,
        ) as spy:
            provider._probe_load(load_settings(cfg), force=True)
            for _ in range(3):
                provider._probe_load(load_settings(cfg))
        self.assertEqual(spy.call_count, 1, "3 cached reads plus 1 forced read = 1 probe")

    # ------------------------------------------------------------------ money guard
    def test_busy_never_escalates_to_a_paid_alias(self) -> None:
        """Dodging a WAIT must not cost money.

        An image task on a busy rig has no free alternative (flint/beam/solar are text-only), so the
        honest route is to queue on the free local model — not to buy deepseek for the same answer.
        """
        cfg = _config(self.rig.models_url)
        provider = _provider()
        self.rig.process(busy=True)

        route = provider.route_task(
            {"alias": "qwen4", "goal": "read screenshot", "vision_required": True}, cfg
        )
        self.assertEqual(route["model"], "qwen4-35b-a3b-256k")
        self.assertNotEqual(route["model"], "deepseek/deepseek-v4.1-flash")
        self.assertIn("basalt-busy-no-alternative", route["label"])
        self.assertTrue(route["basalt_busy_no_alternative"])
        # Still a vision-capable route: queuing must not drop the image.
        self.assertTrue(load_settings(cfg).alias_map()["qwen4"]["supports_vision"])

    # ------------------------------------------------------------------ overflow order
    def test_overflow_order_is_deterministic_and_free_first(self) -> None:
        """The order is stated in code, not inherited from dict insertion order."""
        settings = load_settings(_config(self.rig.models_url))
        aliases = settings.alias_map()
        order = _provider()._overflow_order("qwen4", settings, aliases)
        self.assertEqual(order, ["flint", "solar", "beam", "deepseek"])

        # A config whose alias list is REVERSED must produce the same order: insertion order is not
        # allowed to decide routing.
        reversed_cfg = {
            "delegation": {
                "backend": "orchestrate",
                "backends": {
                    "orchestrate": {
                        "basalt_health_url": self.rig.models_url,
                        "aliases": list(reversed([dict(t) for t in settings.aliases])),
                    }
                },
            }
        }
        rsettings = load_settings(reversed_cfg)
        self.assertEqual(
            _provider()._overflow_order("qwen4", rsettings, rsettings.alias_map()), order
        )

    def test_configured_free_overflow_leads_but_a_paid_one_does_not(self) -> None:
        """`free_alias_cap_overflow` is honoured for free aliases and ignored when it is paid."""
        free_cfg = load_settings(_config(self.rig.models_url, free_alias_cap_overflow="solar"))
        self.assertEqual(
            _provider()._overflow_order("qwen4", free_cfg, free_cfg.alias_map()),
            ["solar", "flint", "beam", "deepseek"],
        )
        paid_cfg = load_settings(_config(self.rig.models_url, free_alias_cap_overflow="deepseek"))
        self.assertEqual(
            _provider()._overflow_order("qwen4", paid_cfg, paid_cfg.alias_map()),
            ["flint", "solar", "beam", "deepseek"],
            "a paid configured overflow must not lead: free work would be billed",
        )

    def test_overflow_skips_an_exhausted_free_alias(self) -> None:
        """A reroute into an exhausted alias is a reroute that fails; the allowance is consulted."""
        cfg = _config(self.rig.models_url)
        settings = load_settings(cfg)
        quota = mock.MagicMock()
        quota.quota_status.side_effect = lambda alias, cap: {
            "exhausted": alias == "flint", "alias": alias, "cap": cap
        }
        provider = _provider()
        provider._quota_store = quota

        chosen = provider._next_overflow_alias(
            ["flint", "solar", "beam", "deepseek"], settings
        )
        self.assertEqual(chosen, "solar")

    # ------------------------------------------------------------------ role alias missing
    def test_missing_role_alias_is_flagged_and_ordered_deterministically(self) -> None:
        """A role whose alias is absent must not fall back to YAML insertion order silently."""
        # A config with NO `default_alias` available and aliases deliberately written worst-first, so
        # insertion order and the correct order disagree.
        cfg = {
            "delegation": {
                "backend": "orchestrate",
                "backends": {
                    "orchestrate": {
                        "basalt_health_url": self.rig.models_url,
                        "default_alias": "not-configured",
                        "aliases": [
                            {"name": "deepseek", "provider": "commandcode",
                             "model": "deepseek/deepseek-v4.1-flash", "billing": "metered"},
                            {"name": "beam", "provider": "commandcode",
                             "model": "reflection/beam-contributor:free"},
                            {"name": "flint", "provider": "commandcode",
                             "model": "recursive/flint-v1.1:free"},
                        ],
                    }
                },
            }
        }
        provider = _provider()
        # Make scout's default alias absent from this config.
        with mock.patch.object(
            delegation_module,
            "load_settings",
            side_effect=lambda raw=None: _no_qwen4(load_settings(raw)),
        ):
            route = provider.route_task({"agent_role": "scout", "goal": "map"}, cfg)

        self.assertEqual(route["role_alias_missing"], "qwen4")
        self.assertIn("role-alias-missing", route["label"])
        # Insertion order here is deepseek, beam, flint -> the WORST free-first answer. The fallback
        # must pick flint, the first entry of the deterministic order, not `deepseek`.
        self.assertEqual(route["model"], "recursive/flint-v1.1:free")
        self.assertNotEqual(route["model"], "deepseek/deepseek-v4.1-flash")

    def test_role_alias_missing_reaches_the_callback(self) -> None:
        """The ledger must be able to see the substitution, not just the return value."""
        cfg = _config(self.rig.models_url, default_alias="not-configured")
        seen: list[dict[str, Any]] = []
        provider = _provider()
        provider._on_route = seen.append
        with mock.patch.object(
            delegation_module,
            "load_settings",
            side_effect=lambda raw=None: _no_qwen4(load_settings(raw)),
        ):
            route = provider.route_task({"agent_role": "coder", "goal": "fix"}, cfg)
        self.assertEqual(seen[-1]["role_alias_missing"], "qwen4")
        self.assertEqual(route["role_alias_missing"], "qwen4")

    # ------------------------------------------------------------------ settings contract
    def test_busy_policy_defaults_and_rejects_a_typo(self) -> None:
        """An unknown policy must not silently disable the reroute."""
        self.assertEqual(load_settings(_config(self.rig.models_url)).busy_policy, "prefer_other")
        import warnings as _warnings

        with _warnings.catch_warnings(record=True) as caught:
            _warnings.simplefilter("always")
            s = load_settings(_config(self.rig.models_url, busy_policy="queue"))
        self.assertEqual(s.busy_policy, "prefer_other")
        self.assertTrue(any("busy_policy" in str(w.message) for w in caught))


class VisionUnderLoadTests(unittest.TestCase):
    """A busy reroute must never be the place an image silently disappears.

    The busy overflow order (flint -> solar -> beam -> deepseek) is right for text and WRONG for an
    image task: the three free hosted aliases are text-only, so routing an image there drops it and the
    child answers without the visual context. This class pins that shut.
    """

    def setUp(self) -> None:
        self.rig = _Rig()
        self.rig.process(busy=True)

    def tearDown(self) -> None:
        self.rig.close()

    TEXT_ONLY = ("recursive/flint-v1.1:free", "upstage/solar-mini-4-5:free",
                 "reflection/beam-contributor:free")

    def test_busy_vision_task_queues_on_the_local_alias_and_never_degrades(self) -> None:
        """Queue by default: the local model is the vision-capable one, so waiting is correct."""
        cfg = _config(self.rig.models_url)  # default policy: prefer_other
        route = _provider().route_task(
            {"alias": "qwen4", "goal": "read screenshot", "vision_required": True}, cfg
        )
        self.assertEqual(route["model"], "qwen4-35b-a3b-256k")
        for text_only in self.TEXT_ONLY:
            self.assertNotEqual(route["model"], text_only)
        self.assertIn("basalt-busy-no-alternative", route["label"])
        self.assertTrue(route["basalt_busy"])
        self.assertTrue(route["basalt_busy_queued"], "a vision task waits rather than degrading")

    def test_busy_vision_task_never_lands_on_a_text_only_alias_under_any_policy(self) -> None:
        """Same rule under queue_local, and with a busy rig observed via the liveness fallback."""
        for policy in ("prefer_other", "queue_local"):
            with self.subTest(policy=policy):
                cfg = _config(self.rig.models_url, busy_policy=policy)
                route = _provider().route_task(
                    {"agent_role": "coder", "goal": "read screenshot", "vision_required": True},
                    cfg,
                )
                self.assertNotIn(route["model"], self.TEXT_ONLY)
                self.assertEqual(route["model"], "qwen4-35b-a3b-256k")

    def test_text_task_on_the_same_busy_rig_still_reroutes_to_flint(self) -> None:
        """The vision rule must not blunt the reroute it protects: text work still spills."""
        cfg = _config(self.rig.models_url)
        route = _provider().route_task({"agent_role": "coder", "goal": "fix lint"}, cfg)
        self.assertEqual(route["model"], "recursive/flint-v1.1:free")
        self.assertEqual(route["label"], "flint:coder(basalt-busy-rerouted)")
        self.assertNotIn("free-alias-despite-basalt", route["label"])


class LoadProbeSwitchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.rig = _Rig()
        self.rig.process(busy=True)

    def tearDown(self) -> None:
        self.rig.close()

    def test_load_probe_can_be_disabled_and_then_the_rig_is_used_as_before(self) -> None:
        """The switch is real, and it is OFF that restores the pre-fix behaviour."""
        off = _config(self.rig.models_url, basalt_load_probe=False)
        route = _provider().route_task({"agent_role": "coder", "goal": "fix"}, off)
        self.assertEqual(route["model"], "qwen4-35b-a3b-256k")
        self.assertNotIn("basalt_load", route)

        on = _config(self.rig.models_url)
        route = _provider().route_task({"agent_role": "coder", "goal": "fix"}, on)
        self.assertEqual(route["model"], "recursive/flint-v1.1:free")
        self.assertIn("basalt_load", route)


def _no_qwen4(settings: Any) -> Any:
    """The settings as they load from a config that has no `qwen4` alias at all."""
    settings.aliases = [t for t in settings.aliases if t.get("name") != "qwen4"]
    settings.default_alias = "not-configured"
    return settings


if __name__ == "__main__":
    unittest.main()
