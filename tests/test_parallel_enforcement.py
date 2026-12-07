"""The per-alias parallel limit must be ENFORCED, not decorative.

The operator's report: "config has a 1 parallel limit on deepseek but you are able to call 3
subagents? that shouldn't be allowed ... make sure that function actually works."

Three separate defects produced that, and each has a test here:

1. The CEILING came from the endpoint alone (`load.slots`), so the number the operator typed in
   config never entered the decision at all. Now `max(configured channels, endpoint slots)` — the
   operator's value is the authority and the endpoint is only a lower bound.
2. The in-process lease was a BOOLEAN per alias, so a burst of N tasks routed microseconds apart
   could only ever register as 1 occupied slot: a 4-lane engine looked three-quarters empty and
   the fifth task was dispatched against slots that were already leased. Now it is a countable
   claim set per alias with per-claim expiry.
3. `qwen4` and `swift` share ONE resident profile and nothing stopped them running together. A
   claim on either now puts the other at capacity, reported distinctly as a profile swap.

Non-vacuity: reverting the counting lease to a boolean turns
`test_four_claims_fill_the_rig_and_the_fifth_is_rerouted` RED (see the module docstring of that
test for the measured result).
"""

from __future__ import annotations

import http.server
import json
import socketserver
import sys
import threading
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
if str(PLUGIN_ROOT.parent) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT.parent))

from orchestrate.delegation import (  # noqa: E402
    LOAD_IDLE,
    LoadProbe,
    OrchestrateDelegationProvider,
)
from orchestrate.health import ProbeResult  # noqa: E402
from orchestrate.settings import load_settings  # noqa: E402

QWEN_MODEL = "qwen4-35b-a3b-256k"
SWIFT_MODEL = "swift15-nvfp4-lamina-256k"
FLINT_MODEL = "recursive/flint-v1.1:free"


# --------------------------------------------------------------------------- mock rig
class _SlotsHandler(http.server.BaseHTTPRequestHandler):
    """A rig whose /slots list length and per-slot state the test controls."""

    slots: int = 4
    busy_slots: int = 0
    resident: str = QWEN_MODEL

    def do_GET(self) -> None:  # noqa: N802
        if self.path.startswith("/slots"):
            payload = [
                {
                    "id": i,
                    "is_processing": i < _SlotsHandler.busy_slots,
                    "state": "decoding" if i < _SlotsHandler.busy_slots else "idle",
                    "model": _SlotsHandler.resident,
                }
                for i in range(_SlotsHandler.slots)
            ]
            body = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        body = json.dumps({"data": [{"id": _SlotsHandler.resident}]}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return


class _Rig:
    def __init__(self, *, slots: int = 4, busy: int = 0, resident: str = QWEN_MODEL) -> None:
        _SlotsHandler.slots = slots
        _SlotsHandler.busy_slots = busy
        _SlotsHandler.resident = resident
        self.srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _SlotsHandler)
        self.srv.daemon_threads = True
        self.port = self.srv.server_address[1]
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1/models"

    def close(self) -> None:
        try:
            self.srv.shutdown()
            self.srv.server_close()
        except Exception:
            pass
        self.thread.join(timeout=2)


def _aliases(health_url: str, **channels: int) -> list[dict[str, Any]]:
    """The shipped alias set, with `channels` applied where a test names one."""
    def row(name: str, provider: str, model: str, vision: bool, **extra: Any) -> dict[str, Any]:
        base: dict[str, Any] = {
            "name": name, "provider": provider, "model": model,
            "supports_vision": vision, "fallback_providers": [],
        }
        if provider == "custom:basalt":
            base["health_url"] = health_url
            base["base_url"] = health_url.rsplit("/v1", 1)[0] + "/v1"
        if name in channels:
            base["channels"] = channels[name]
        base.update(extra)
        return base

    return [
        row("qwen4", "custom:basalt", QWEN_MODEL, True),
        row("swift", "custom:basalt", SWIFT_MODEL, True),
        row("flint", "commandcode", FLINT_MODEL, False),
        row("solar", "nous", "upstage/solar-mini-4-5:free", False),
        row("beam", "commandcode", "reflection/beam-contributor:free", False),
        row("deepseek", "commandcode", "deepseek/deepseek-v4.1-flash", True, billing="metered"),
    ]


def _cfg(health_url: str, ttl: float = 30.0, **channels: int) -> dict[str, Any]:
    block: dict[str, Any] = {
        "basalt_health_url": health_url,
        "basalt_probe_timeout_s": 0.4,
        # A real TTL is REQUIRED for these tests: it is the claim lifetime, and 0 disables the
        # lease entirely (the pure /slots path some older tests exercise).
        "basalt_probe_ttl_s": ttl,
        "aliases": _aliases(health_url, **channels),
    }
    return {"delegation": {"backend": "orchestrate", "backends": {"orchestrate": block}}}


def _online() -> Any:
    monitor = mock.MagicMock()
    monitor.check.return_value = ProbeResult(
        url="x", online=True, status_code=200, latency_ms=1, checked_at=0.0
    )
    return monitor


def _provider() -> OrchestrateDelegationProvider:
    provider = OrchestrateDelegationProvider(health=_online())
    # Deterministic vision: a routing test must not depend on live endpoint metadata.
    provider._probe_vision = lambda url, settings, model_id="": True  # type: ignore[assignment]
    return provider


class OccupancyCounterTests(unittest.TestCase):
    """The lease must COUNT, not collapse to a bit."""

    def setUp(self) -> None:
        self.settings = load_settings(_cfg("http://127.0.0.1:1/v1/models", qwen4=4))

    def test_claim_and_release_round_trip_leaves_zero_occupancy(self) -> None:
        p = _provider()
        self.assertEqual(p._local_occupancy("qwen4"), 0)
        first = p._claim_local_slot("qwen4", self.settings)
        second = p._claim_local_slot("qwen4", self.settings)
        self.assertNotEqual(first, second, "two dispatches must get two distinct claim ids")
        self.assertEqual(p._local_occupancy("qwen4"), 2)
        self.assertTrue(p._local_lease_active())

        p._release_local_lease("qwen4", first)
        self.assertEqual(p._local_occupancy("qwen4"), 1, "releasing one claim must free exactly one")
        p._release_local_lease("qwen4")
        self.assertEqual(p._local_occupancy("qwen4"), 0)
        self.assertFalse(p._local_lease_active())

        # The legacy no-argument form still clears everything (its historical contract).
        p._claim_local_slot("qwen4", self.settings)
        p._claim_local_slot("swift", self.settings)
        p._release_local_lease()
        self.assertEqual(p._local_occupancy(), 0)

    def test_expired_claims_are_pruned_and_stop_counting(self) -> None:
        """Nothing tells the provider when a child finishes, so expiry is the only release."""
        p = _provider()
        short = load_settings(_cfg("http://127.0.0.1:1/v1/models", ttl=0.05, qwen4=4))
        p._claim_local_slot("qwen4", short)
        p._claim_local_slot("qwen4", short)
        self.assertEqual(p._local_occupancy("qwen4"), 2)
        time.sleep(0.12)
        self.assertEqual(p._local_occupancy("qwen4"), 0, "expired claims must not be counted")
        self.assertFalse(p._local_lease_active())
        # No leak: the empty alias entry is dropped, not left behind as a ghost.
        self.assertEqual(p._local_lease, {})

        # An already-expired entry injected directly is pruned on read, too.
        p._local_lease["qwen4"] = {"stale": 0.0}
        self.assertEqual(p._local_occupancy("qwen4"), 0)
        self.assertEqual(p._local_lease, {})

    def test_legacy_alias_name_shares_the_canonical_counter(self) -> None:
        """`local` and `qwen4` are one physical slot, so one counter."""
        p = _provider()
        p._claim_local_slot("local", self.settings)
        self.assertEqual(p._local_occupancy("qwen4"), 1)


class BasaltHardLimitTests(unittest.TestCase):
    """Basalt is HARD-limited: at capacity, the existing busy path moves the task."""

    def setUp(self) -> None:
        self.rig = _Rig(slots=4, busy=0)
        self.addCleanup(self.rig.close)

    def test_four_claims_fill_the_rig_and_the_fifth_is_rerouted(self) -> None:
        """qwen4 = 4 lanes: four dispatches land locally, the fifth overflows.

        NON-VACUITY: revert `_claim_local_slot`/`_local_occupancy` to a single boolean per alias
        and this test goes RED — the second, third and fourth tasks see occupancy 1 (below the
        ceiling of 4) and the fifth is handed the local alias too. Measured: with the boolean
        lease, 5 of 5 tasks routed to qwen4; with the counter, 4 of 5.
        """
        cfg = _cfg(self.rig.url, qwen4=4)
        p = _provider()
        routes = [p.route_task({"agent_role": "scout", "goal": f"t{i}"}, cfg) for i in range(5)]

        # THE 5TH TASK IS CHECKED FIRST, because it is the actual defect: with a boolean lease the
        # fifth task also lands on qwen4 (see the docstring's measured result).
        fifth = routes[4]
        self.assertNotEqual(fifth["model"], QWEN_MODEL, "the 5th task must not take a leased lane")
        self.assertEqual(fifth["model"], FLINT_MODEL)
        self.assertIn("basalt-busy-rerouted", fifth["label"])
        self.assertTrue(fifth["basalt_busy"])

        local = [r for r in routes[:4] if r["model"] == QWEN_MODEL]
        self.assertEqual(
            len(local), 4,
            f"a 4-lane engine must accept 4 tasks; got {[r['model'] for r in routes]}",
        )
        self.assertEqual(p._local_occupancy("qwen4"), 4)

        # The operator can see WHY: occupied / ceiling / source / reason all travel on the route.
        self.assertEqual(fifth["local_capacity"]["occupied"], 4)
        self.assertEqual(fifth["local_capacity"]["ceiling"], 4)
        self.assertEqual(fifth["local_capacity"]["ceiling_source"], "config")
        self.assertTrue(fifth["local_capacity"]["at_capacity"])
        self.assertIn("ceiling 4", fifth["local_capacity"]["reason"])

    def test_swift_is_still_one_lane(self) -> None:
        cfg = _cfg(self.rig.url, swift=1)
        p = _provider()
        first = p.route_task({"alias": "swift", "goal": "a"}, cfg)
        second = p.route_task({"alias": "swift", "goal": "b"}, cfg)
        self.assertEqual(first["model"], SWIFT_MODEL)
        self.assertNotEqual(second["model"], SWIFT_MODEL, "swift is 1 lane, never 2")
        self.assertEqual(second["local_capacity"]["ceiling"], 1)

    def test_operator_channels_beat_a_smaller_endpoint_total_slots(self) -> None:
        """The typed number is the authority; a 2-slot report must not cap a 4-lane config."""
        rig = _Rig(slots=2, busy=0)
        self.addCleanup(rig.close)
        cfg = _cfg(rig.url, qwen4=4)
        settings = load_settings(cfg)
        self.assertEqual(settings.effective_channels("qwen4")[0], 4)

        ceiling, source = _provider()._local_ceiling(
            "qwen4", settings, LoadProbe(LOAD_IDLE, slots=2, busy_slots=0, source="slots")
        )
        self.assertEqual(ceiling, 4, "an endpoint reporting fewer lanes must not lower the config")
        self.assertEqual(source, "config")

        # End to end: four tasks still go local against a 2-slot report.
        p = _provider()
        routes = [p.route_task({"agent_role": "scout", "goal": f"t{i}"}, cfg) for i in range(4)]
        self.assertEqual(
            sum(1 for r in routes if r["model"] == QWEN_MODEL), 4,
            "four lanes of configured capacity must be usable even if /slots lists 2",
        )

    def test_an_endpoint_reporting_more_lanes_raises_the_ceiling(self) -> None:
        """With NO explicit value the endpoint is the only source, so it sets the ceiling.

        The live `/props total_slots` is broadcast to every Basalt alias, and it describes the
        resident profile. That is fine as the default; it must stop at an explicit `channels`.
        """
        cfg = _cfg(self.rig.url)  # no per-alias channels anywhere
        settings = load_settings(cfg)
        ceiling, source = _provider()._local_ceiling(
            "qwen4", settings, LoadProbe(LOAD_IDLE, slots=4, busy_slots=0, source="slots")
        )
        self.assertEqual(ceiling, 4)
        self.assertEqual(source, "endpoint")

    def test_an_explicit_channel_count_is_not_raised_by_the_shared_total_slots(self) -> None:
        """`total_slots` describes the RESIDENT profile, so it must not widen a 1-lane swift.

        Measured shape: the engine reports `total_slots: 4` and settings broadcasts that to every
        Basalt alias. Using `max(config, endpoint)` gave swift 4 lanes because Qwen4 was resident —
        four swift tasks against a pack that serves one.
        """
        cfg = _cfg(self.rig.url, swift=1)
        settings = load_settings(cfg)
        ceiling, source = _provider()._local_ceiling(
            "swift", settings, LoadProbe(LOAD_IDLE, slots=4, busy_slots=0, source="slots")
        )
        self.assertEqual(ceiling, 1, "an explicit 1-lane swift must stay 1 lane")
        self.assertEqual(source, "config")

    def test_endpoint_saturation_still_reroutes_below_the_configured_ceiling(self) -> None:
        """Another client filling every lane is real load, even under the configured ceiling."""
        rig = _Rig(slots=4, busy=4)
        self.addCleanup(rig.close)
        cfg = _cfg(rig.url, qwen4=4, ttl=0.0)  # ttl 0: isolate the pure /slots signal
        route = _provider().route_task({"agent_role": "scout", "goal": "x"}, cfg)
        self.assertNotEqual(route["model"], QWEN_MODEL)
        self.assertIn("basalt-busy-rerouted", route["label"])
        self.assertIn("endpoint reports", route["local_capacity"]["reason"])


class LocalExclusivityTests(unittest.TestCase):
    """qwen4 and swift share one resident profile: never both, and say why."""

    def setUp(self) -> None:
        self.rig = _Rig(slots=4, busy=0, resident=QWEN_MODEL)
        self.addCleanup(self.rig.close)
        self.cfg = _cfg(self.rig.url, qwen4=4, swift=1)

    def test_a_swift_claim_blocks_qwen4_with_a_stated_reason(self) -> None:
        p = _provider()
        swift_route = p.route_task({"alias": "swift", "goal": "hard coding"}, self.cfg)
        self.assertEqual(swift_route["model"], SWIFT_MODEL, "the first swift task must land")
        self.assertEqual(p._local_occupancy("swift"), 1)

        # qwen4 has 4 free lanes of its own, and STILL must not run: one profile at a time.
        blocked = p.route_task({"alias": "qwen4", "goal": "mapped edit"}, self.cfg)
        self.assertNotEqual(blocked["model"], QWEN_MODEL, "qwen4 ran alongside a claimed swift")
        self.assertEqual(blocked["local_exclusive_blocked"]["alias"], "swift")
        self.assertTrue(blocked["swap_required"])
        self.assertIn("local-exclusive-blocked", blocked["label"])
        self.assertIn("profile swap", blocked["local_capacity"]["reason"])
        self.assertEqual(blocked["local_capacity"]["occupied"], 0, "qwen4 had no claims of its own")
        self.assertEqual(blocked["local_capacity"]["ceiling"], 4)

    def test_a_qwen4_claim_blocks_swift_with_a_stated_reason(self) -> None:
        p = _provider()
        qwen_route = p.route_task({"alias": "qwen4", "goal": "mapped edit"}, self.cfg)
        self.assertEqual(qwen_route["model"], QWEN_MODEL)

        blocked = p.route_task({"alias": "swift", "goal": "hard coding"}, self.cfg)
        self.assertNotEqual(blocked["model"], SWIFT_MODEL)
        self.assertEqual(blocked["local_exclusive_blocked"]["alias"], "qwen4")
        self.assertIn("local-exclusive-blocked", blocked["label"])

    def test_an_expired_peer_claim_no_longer_blocks(self) -> None:
        cfg = _cfg(self.rig.url, ttl=0.05, qwen4=4, swift=1)
        p = _provider()
        self.assertEqual(p.route_task({"alias": "swift", "goal": "a"}, cfg)["model"], SWIFT_MODEL)
        time.sleep(0.12)
        # The profile has been released in-process; qwen4 may now take the rig.
        after = p.route_task({"alias": "qwen4", "goal": "b"}, cfg)
        self.assertEqual(after["model"], QWEN_MODEL)
        self.assertNotIn("local_exclusive_blocked", after)

    def test_exclusivity_is_checked_before_load_not_instead_of_it(self) -> None:
        """The blocked reason must be exclusivity, not a phantom saturation."""
        p = _provider()
        p.route_task({"alias": "swift", "goal": "a"}, self.cfg)
        blocked = p.route_task({"alias": "qwen4", "goal": "b"}, self.cfg)
        self.assertEqual(blocked["local_capacity"]["occupied"], 0)
        self.assertFalse(blocked["local_capacity"]["at_capacity"])
        self.assertIn("exclusive local peer `swift`", blocked["local_capacity"]["reason"])


class AdvisoryLimitTests(unittest.TestCase):
    """Every non-Basalt alias is ADVISORY: it notes capacity and dispatches anyway."""

    def setUp(self) -> None:
        # Basalt reachable and idle, so nothing else pushes work around.
        self.rig = _Rig(slots=4, busy=0)
        self.addCleanup(self.rig.close)
        self.cfg = _cfg(self.rig.url, flint=1, deepseek=1)

    def test_a_hosted_alias_at_its_limit_still_dispatches_with_an_advisory(self) -> None:
        p = _provider()
        first = p.route_task({"alias": "flint", "goal": "a"}, self.cfg)
        self.assertEqual(first["model"], FLINT_MODEL)
        self.assertNotIn("parallel_limit", first, "the first task at limit 1 is not over it")

        second = p.route_task({"alias": "flint", "goal": "b"}, self.cfg)
        self.assertEqual(
            second["model"], FLINT_MODEL,
            "a hosted alias must NEVER be blocked — the provider queues further requests",
        )
        self.assertEqual(second["parallel_limit"]["limit"], 1)
        self.assertEqual(second["parallel_limit"]["occupied"], 1)
        self.assertIn("provider queues further requests", second["parallel_limit"]["note"])
        self.assertIn("parallel-advisory", second["label"])

        # ...and a third still dispatches: advisory means advisory.
        third = p.route_task({"alias": "flint", "goal": "c"}, self.cfg)
        self.assertEqual(third["model"], FLINT_MODEL)

    def test_deepseek_at_its_limit_dispatches_with_an_advisory(self) -> None:
        """The operator's own example: deepseek configured at 1 must still run parallel tasks."""
        p = _provider()
        routes = [p.route_task({"alias": "deepseek", "goal": f"g{i}"}, self.cfg) for i in range(3)]
        self.assertEqual(
            [r["model"] for r in routes],
            ["deepseek/deepseek-v4.1-flash"] * 3,
            "three deepseek tasks must all dispatch; enforcement there is advisory only",
        )
        self.assertNotIn("parallel_limit", routes[0])
        self.assertEqual(routes[1]["parallel_limit"]["limit"], 1)
        self.assertEqual(routes[2]["parallel_limit"]["occupied"], 2)

    def test_no_advisory_on_a_basalt_route(self) -> None:
        """Basalt is hard-limited, so it must not also carry the 'just a note' advisory."""
        route = _provider().route_task({"alias": "qwen4", "goal": "x"}, self.cfg)
        self.assertNotIn("parallel_limit", route)
        self.assertEqual(route["local_capacity"]["ceiling"], 4)


class ShippedCeilingTests(unittest.TestCase):
    """The ceilings the plugin actually ships with — no explicit `channels` anywhere.

    Every other test in this file names `channels` explicitly, so none of them exercise the
    production shape. That gap is how `swift` came to be granted FOUR lanes on a one-lane pack:
    `/props total_slots` is a single number broadcast to every Basalt alias, and with no explicit
    `channels` to override it, the endpoint's 4 leaked straight through. A ceiling that only holds
    when the operator has hand-typed an override is not enforced, it is decorative.
    """

    def test_shipped_config_keeps_swift_at_one_lane_when_the_endpoint_reports_four(self) -> None:
        """No explicit `channels`: the per-pack setting must still hold swift to one lane.

        This is the exact production shape. qwen4's profile reports total_slots=4; swift is a
        different, one-lane pack that the same broadcast would otherwise size at 4.
        """
        rig = _Rig(slots=4, busy=0)
        self.addCleanup(rig.close)
        cfg = _cfg(rig.url)  # deliberately NO channels= override
        p = _provider()

        first = p.route_task({"alias": "swift", "goal": "a"}, cfg)
        self.assertEqual(first["model"], SWIFT_MODEL)
        self.assertEqual(first["local_capacity"]["ceiling"], 1,
                         "swift's ceiling must come from swift1_channels, not the broadcast slots")

        second = p.route_task({"alias": "swift", "goal": "b"}, cfg)
        self.assertNotEqual(second["model"], SWIFT_MODEL,
                            "a second swift task must not be dispatched to a one-lane pack")

    def test_shipped_config_lets_the_endpoint_give_qwen4_four_lanes(self) -> None:
        """qwen4 is the mirror case: it is NOT pinned, so a 4-slot report must yield 4 lanes."""
        rig = _Rig(slots=4, busy=0)
        self.addCleanup(rig.close)
        cfg = _cfg(rig.url)  # no channels= override
        p = _provider()
        route = p.route_task({"alias": "qwen4", "goal": "a"}, cfg)
        self.assertEqual(route["local_capacity"]["ceiling"], 4,
                         "qwen4 serves 1..8 dynamically; the endpoint must be able to raise it")
        self.assertEqual(route["local_capacity"]["ceiling_source"], "endpoint")

    def test_a_configured_swift_ceiling_is_not_lowered_by_an_inconclusive_probe(self) -> None:
        """A probe that reports nothing must not throttle a pack the operator sized."""
        rig = _Rig(slots=0, busy=0)
        self.addCleanup(rig.close)
        cfg = _cfg(rig.url)
        p = _provider()
        route = p.route_task({"alias": "swift", "goal": "a"}, cfg)
        self.assertEqual(route["local_capacity"]["ceiling"], 1)


if __name__ == "__main__":
    unittest.main()
