"""Offline unit tests for the 7-alias orchestrate Hermes plugin (stdlib only)."""

from __future__ import annotations

import hashlib
import http.server
import json
import os
import pathlib
import re
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

PLUGIN_ROOT = Path(__file__).resolve().parents[1]

# Import the plugin from THIS directory, whatever the directory is called and whatever
# `orchestrate` happens to be on sys.path. The suite used to do sys.path.insert(parent) and
# `import orchestrate`, which silently resolved to an INSTALLED copy whenever the repo directory
# was not named `orchestrate` — so a run could exercise code other than the one being edited
# (measured: 25 spurious failures from a clone named `_final_check`).
import importlib.util as _ilu  # noqa: E402

_INIT = PLUGIN_ROOT / "__init__.py"
assert _INIT.exists(), f"not a plugin package: {_INIT}"

if str(PLUGIN_ROOT.parent) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT.parent))

if PLUGIN_ROOT.name != "orchestrate":
    _spec = _ilu.spec_from_file_location(
        "orchestrate", _INIT, submodule_search_locations=[str(PLUGIN_ROOT)]
    )
    _mod = _ilu.module_from_spec(_spec)
    sys.modules["orchestrate"] = _mod
    _spec.loader.exec_module(_mod)  # type: ignore[union-attr]

import orchestrate  # noqa: E402

# Hard guard: the imported package MUST be this one. A silent mismatch is what let the suite
# report green against the wrong code.
_resolved = Path(getattr(orchestrate, "__file__", "") or "").resolve()
if _resolved != _INIT.resolve():  # pragma: no cover
    raise RuntimeError(
        f"tests imported the WRONG copy of the plugin.\n"
        f"  expected: {_INIT.resolve()}\n"
        f"  got     : {_resolved}"
    )

from orchestrate import gitstate, rules  # noqa: E402
from orchestrate.commands import OrchestrateCommand  # noqa: E402
from orchestrate.delegation import DelegationRouteError, OrchestrateDelegationProvider  # noqa: E402
from orchestrate.gates import GateHandlers  # noqa: E402
from orchestrate.health import BasaltHealthMonitor  # noqa: E402
from orchestrate.runtime import OrchestrateRuntime  # noqa: E402
from orchestrate.settings import load_settings  # noqa: E402
from orchestrate.store import OrchestrateStore  # noqa: E402


class TestDashboardAggregate(unittest.TestCase):
    """The Orchestration tab's backend. File-backed, so it works without the plugin loaded."""

    def setUp(self) -> None:
        import json
        import tempfile

        self.tmp = Path(tempfile.mkdtemp())
        (self.tmp / "plugin-data" / "orchestrate").mkdir(parents=True)
        self.data = self.tmp / "plugin-data" / "orchestrate"
        self._old_home = os.environ.get("HERMES_HOME")
        self._old_override = os.environ.get("ORCHESTRATE_DATA_DIR")
        os.environ["HERMES_HOME"] = str(self.tmp)
        os.environ["ORCHESTRATE_DATA_DIR"] = str(self.data)

        # A realistic ledger: mixed epoch/ISO timestamps, a route, a gate, a block, a reroute.
        rows = [
            {"event": "route", "ts": 1796380932.1, "alias": "flint", "model": "recursive/flint-v1.1:free",
             "label": "flint:scout", "basalt_offline_reroute": True},
            {"event": "route", "ts": "2026-12-04T10:52:14Z", "alias": "qwen4",
             "model": "qwen4-35b-a3b-512k", "label": "qwen4x4:scout"},
            {"event": "gate", "ts": 1796381000.0, "gate": "release", "verdict": "release",
             "judge_alias": "sol", "fingerprint": "abcdef1234567890"},
            {"event": "block", "ts": 1796381100.0, "reason": "release_gate_missing", "tool": "terminal"},
            {"event": "block", "ts": 1796381200.0, "reason": "release_gate_missing", "tool": "terminal"},
            {"event": "release_committed", "ts": 1796381300.0, "sha": "deadbeefcafe1234"},
            {"event": "route", "ts": 1796381400.0, "alias": "beam",
             "model": "reflection/beam-contributor:free", "cap_overflow": True},
        ]
        with (self.data / "ledger.jsonl").open("w", encoding="utf-8") as fh:
            for r in rows:
                fh.write(json.dumps(r) + "\n")
        (self.data / "budget.json").write_text(json.dumps({
            "daily": {}, "weekly": {}, "total": 3,
            "alias_requests": {"flint": 5, "beam": 1},
            # flint is capped PER DAY, so its reservation lives in the daily bucket. A monthly entry
            # here would be a different alias's basis and must not count toward today.
            #
            # THE KEY MUST BE THE LOCAL CALENDAR DAY. This seeded `time.gmtime()` (UTC) while
            # `_aggregate._budget_day_key` computes the LOCAL day — the exact disagreement its
            # docstring says was fixed. It only failed during the hours when UTC and local are on
            # different dates (measured: UTC 2026-12-08 vs local 2026-12-07), so the suite went green
            # in the afternoon and red in the evening: a time-of-day-dependent failure.
            "alias_requests_day": {
                datetime.datetime.now().astimezone().strftime("%Y-%m-%d"): {"flint": 2}
            },
            "alias_requests_month": {"2026-12": {"beam": 2}},
        }), encoding="utf-8")
        (self.data / "state.json").write_text(json.dumps({
            "enabled": True, "unlocked": False,
            "conversations": {"c1": {"lane": "high", "lane_reason": "keyword"}},
        }), encoding="utf-8")

    def tearDown(self) -> None:
        import shutil

        for key, old in (("HERMES_HOME", self._old_home),
                         ("ORCHESTRATE_DATA_DIR", self._old_override)):
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _agg(self):
        import importlib.util as ilu

        path = PLUGIN_ROOT / "dashboard" / "_aggregate.py"
        spec = ilu.spec_from_file_location("orch_agg_test", path)
        mod = ilu.module_from_spec(spec)
        spec.loader.exec_module(mod)  # type: ignore[union-attr]
        return mod

    def test_overview_parses_mixed_timestamp_formats(self) -> None:
        """The ledger historically mixed epoch floats and ISO strings; both must parse."""
        agg = self._agg()
        data = agg.overview()
        self.assertNotIn("error", data)
        # 3 route events (flint, local, beam)
        self.assertEqual(data["overview"]["dispatches_total"], 3)
        self.assertIsNotNone(data["overview"]["free_share_pct"])

    def test_routes_aggregate_reroutes_and_overflows(self) -> None:
        agg = self._agg()
        routes = {(r["alias"], r["model"]): r for r in agg.overview()["routes"]}
        flint = routes[("flint", "recursive/flint-v1.1:free")]
        self.assertEqual(flint["reroutes"], 1, "basalt_offline_reroute must be counted")
        beam = routes[("beam", "reflection/beam-contributor:free")]
        self.assertEqual(beam["overflows"], 1, "cap_overflow must be counted")

    def test_budget_counts_pre_cap_dispatches_within_the_cycle(self) -> None:
        """A cap must count traffic made before the cap was configured, but only within the cycle.

        Two rules, both load-bearing:

        1. PRE-CAP TRAFFIC COUNTS. The reservation counter only starts when the cap is configured,
           so dispatches made before that are invisible to it and the cap over-reports headroom.
           The provider counts them regardless. USED is therefore the larger of the reservation
           counter and the dispatches the ledger records.

        2. THE COUNT IS WITHIN THE ALIAS'S OWN WINDOW, NOT LIFETIME. flint and beam allow 1000
           requests PER DAY, so their window starts at midnight; a lifetime total can never fall
           back to zero and the cap could never recover. This fixture's lifetime counter says
           flint=5 while today holds 2, and `used` must report today.
        """
        agg = self._agg()
        aliases = {t["alias"]: t for t in agg.overview()["budget"]["aliases"]}
        # max(reserved today = 2, ledger routes today = 0) => 2. The fixture's flint route is dated
        # 2026-12-04, which is NOT today, so a daily-capped alias must not count it.
        self.assertEqual(aliases["flint"]["used"], 2,
                         "usage must be the larger of the reservation counter and the window ledger")
        self.assertEqual(aliases["flint"]["cap"], 1000)
        for gone in ("reserved", "dispatched_lifetime", "unmetered_dispatches"):
            self.assertNotIn(gone, aliases["flint"], f"{gone} should be replaced by `used`")

    def test_budget_resets_on_the_billing_day_not_the_first(self) -> None:
        """The cycle must restart on the provider's reset day, and drain usage to zero.

        Every provider here (Command Code, Beam, Flint) rolls over on the 4th. Counting a calendar
        month meant the panel disagreed with the invoice by up to three days, and usage could not
        fall back at the moment the provider actually reset it.
        """
        from datetime import datetime, timezone
        agg = self._agg()
        budget = agg.overview(basalt_online=False)["budget"]
        self.assertEqual(budget["reset_day"], 4)
        self.assertEqual(budget["resets"], "2027-01-04")
        self.assertEqual(budget["cycle_start"], "2026-12-04")

        # A ledger entry from the PREVIOUS cycle must not count.
        old_ts = datetime(2026, 12, 3, 23, 0, tzinfo=timezone.utc).timestamp()
        new_ts = datetime(2026, 12, 4, 1, 0, tzinfo=timezone.utc).timestamp()
        for ts, tag in ((old_ts, "before"), (new_ts, "after")):
            with (self.data / "ledger.jsonl").open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"event": "route", "ts": ts, "alias": "flint",
                                     "model": "recursive/flint-v1.1:free",
                                     "label": f"cycle-test-{tag}"}) + "\n")
        aliases = {t["alias"]: t for t in agg.overview(basalt_online=False)["budget"]["aliases"]}
        # The fixture also holds 1 in-cycle flint route, plus the one just added after the boundary.
        self.assertEqual(aliases["flint"]["used"], 2,
                         "only the dispatch inside the cycle may count")

    def test_gates_and_block_counts(self) -> None:
        agg = self._agg()
        gates = agg.overview()["gates"]
        self.assertEqual(len(gates["releases"]), 1)
        self.assertEqual(len(gates["commits"]), 1)
        self.assertEqual(gates["block_total"], 2)
        self.assertEqual(gates["block_reasons"][0]["reason"], "release_gate_missing")

    def test_health_reports_each_invariant(self) -> None:
        agg = self._agg()
        health = agg.overview()["health"]
        ids = {c["id"] for c in health["checks"]}
        self.assertIn("vision_not_on_text_only", ids)
        self.assertIn("quota_not_overshot", ids)
        self.assertIn("ledger_present", ids)
        self.assertTrue(health["ok"], [c for c in health["checks"] if not c["ok"]])

    def test_health_catches_an_image_on_a_text_only_alias(self) -> None:
        """The check must actually fail when the invariant is violated."""
        import json

        with (self.data / "ledger.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "event": "route", "ts": 1796381500.0, "alias": "flint",
                "model": "recursive/flint-v1.1:free", "vision_required": True,
            }) + "\n")
        agg = self._agg()
        # flint is text-only only if config lists it that way; without config the alias list is
        # empty, so the check cannot fire. Seed a config.yaml that declares flint text-only.
        cfg = self.tmp / "config.yaml"
        cfg.write_text(
            "delegation:\n  backend: orchestrate\n  backends:\n    orchestrate:\n"
            "      aliases:\n        - name: flint\n          model: recursive/flint-v1.1:free\n"
            "          supports_vision: false\n",
            encoding="utf-8",
        )
        health = agg.overview()["health"]
        failed = {c["id"] for c in health["checks"] if not c["ok"]}
        self.assertIn("vision_not_on_text_only", failed)

    def test_missing_data_dir_degrades_without_raising(self) -> None:
        """A cold start with no plugin-data must render empty panels, not a traceback."""
        import shutil

        shutil.rmtree(self.data)
        agg = self._agg()
        data = agg.overview()
        self.assertEqual(data["overview"]["dispatches_total"], 0)
        self.assertEqual(data["routes"], [])
        ledger_check = next(c for c in data["health"]["checks"] if c["id"] == "ledger_present")
        self.assertFalse(ledger_check["ok"], "ledger_present must fail when empty")

    def test_role_matrix_maps_roles_to_aliases(self) -> None:
        """The strip must show which alias actually served each role, and the intended one.

        The intent depends on Basalt's state: online uses `role_default_aliases`, offline uses
        `offline_role_aliases`. Comparing always against the offline map marked a coder correctly
        served by local Basalt as "not the configured alias".
        """
        agg = self._agg()

        from orchestrate.settings import OFFLINE_ROLE_ALIASES

        # Basalt OFFLINE: use the runtime's shipped fallback, not a dashboard copy.
        roles = {r["role"]: r for r in agg.overview(basalt_online=False)["roles"]}
        self.assertIn("scout", roles)
        # The fixture has two scout route events: one on flint (with the offline reroute flag) and
        # one on local. Both are scout work, so tasks is 2 — this asserts the aggregation counts
        # every dispatch for the role, not just the top alias's.
        self.assertEqual(roles["scout"]["tasks"], 2)
        self.assertEqual(roles["scout"]["reroutes"], 1)
        # flint and local tie at 1 each; most_common returns the first seen (flint).
        # The fixture carries a pre-rename `qwen4x4` row on purpose; it must render as `qwen4`.
        self.assertIn(roles["scout"]["alias"], {"flint", "qwen4", "swift"})
        self.assertEqual(roles["scout"]["intended_alias"], OFFLINE_ROLE_ALIASES["scout"])
        self.assertEqual(roles["scout"]["intent_state"], "offline")

        # Basalt ONLINE: the intent is the online default map, not the offline fallback. A scout
        # served locally IS as configured, so it must not be flagged.
        online = {r["role"]: r for r in agg.overview(basalt_online=True)["roles"]}
        self.assertEqual(online["scout"]["intent_state"], "online")
        self.assertEqual(online["scout"]["intended_alias"], "qwen4")
        # The verdict follows the DELIBERATE alias, not the most-used one: a guarded reroute
        # (vision, offline fallback, escalation) lands traffic off-alias legitimately and must not
        # decide whether the role is misconfigured.
        self.assertEqual(online["scout"].get("deliberate_alias"), "qwen4")
        self.assertIs(online["scout"]["matches_intended"],
                      online["scout"]["deliberate_alias"] == "qwen4")

    def test_role_matrix_derives_role_from_label(self) -> None:
        """A route event with no agent_role must still be attributed, via its label."""
        import json

        with (self.data / "ledger.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "event": "route", "ts": 1796381600.0, "alias": "beam",
                "model": "reflection/beam-contributor:free",
                "label": "beam:thinker",  # no agent_role field
            }) + "\n")
        agg = self._agg()
        roles = {r["role"]: r for r in agg.overview()["roles"]}
        self.assertIn("thinker", roles)
        self.assertEqual(roles["thinker"]["alias"], "beam")

    def test_alerts_fire_on_a_failing_invariant(self) -> None:
        """A failed check must surface as a banner, not only inside the Health tab."""
        import json

        # An image task on an alias the config declares text-only.
        cfg = self.tmp / "config.yaml"
        cfg.write_text(
            "delegation:\n  backend: orchestrate\n  backends:\n    orchestrate:\n"
            "      aliases:\n        - name: flint\n          model: recursive/flint-v1.1:free\n"
            "          supports_vision: false\n",
            encoding="utf-8",
        )
        with (self.data / "ledger.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "event": "route", "ts": 1796381700.0, "alias": "flint",
                "model": "recursive/flint-v1.1:free", "vision_required": True,
            }) + "\n")
        agg = self._agg()
        alerts = agg.overview()["alerts"]
        self.assertTrue(any(a["level"] == "error" for a in alerts), alerts)

    def test_alerts_stay_quiet_when_everything_holds(self) -> None:
        agg = self._agg()
        alerts = agg.overview()["alerts"]
        self.assertFalse([a for a in alerts if a["level"] == "error"],
                         "no failing check should produce an error banner")

    def test_a_configured_non_ladder_alias_is_not_flagged(self) -> None:
        """An alias added to `aliases` but absent from the escalation ladder is legitimate.

        `deep` (a local Basalt Qwen4 route) exists in the real config and is NOT on the ladder.
        Checking against the ladder alone produced a false 'unexpected alias' failure.
        """
        import json

        cfg = self.tmp / "config.yaml"
        cfg.write_text(
            "delegation:\n  backend: orchestrate\n  backends:\n    orchestrate:\n"
            "      aliases:\n"
            "        - name: deep\n          model: qwen4-35b-a3b\n          supports_vision: true\n",
            encoding="utf-8",
        )
        with (self.data / "ledger.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "event": "route", "ts": 1796381800.0, "alias": "deepseek",
                "model": "qwen4-35b-a3b", "agent_role": "scout",
            }) + "\n")
        agg = self._agg()
        check = next(c for c in agg.overview()["health"]["checks"] if c["id"] == "alias_in_ladder")
        self.assertTrue(check["ok"], check["detail"])

    def test_data_dir_matches_the_plugin_store_resolution(self) -> None:
        """The tab must read the SAME directory the plugin writes.

        It used to guess from HERMES_HOME and fall back to `~/.hermes`, which on this host is a
        different, nearly-empty directory. The tab showed 0 dispatches while the live ledger held
        109 events — a silent read of the wrong path, which no test caught because both paths
        "worked".
        """
        os.environ.pop("ORCHESTRATE_DATA_DIR", None)
        agg = self._agg()
        resolved = agg.data_dir()

        sys.path.insert(0, str(PLUGIN_ROOT))
        from orchestrate.store import resolve_data_dir as plugin_resolve

        self.assertEqual(
            Path(resolved).resolve(), Path(plugin_resolve("orchestrate")).resolve(),
            "the dashboard and the plugin must agree on plugin-data/orchestrate",
        )

    def test_settings_come_from_the_same_config_the_plugin_reads(self) -> None:
        """Configured aliases must be visible, or every real alias looks 'unexpected'.

        With config resolution broken, `aliases` was empty and the `alias_in_ladder` check flagged the
        agent's real `deep` alias as an unknown defect. This asserts the settings loader really
        parses an aliases array — the fixture's config declares one alias, so a non-empty result with
        that alias proves the path works.
        """
        cfg = self.tmp / "config.yaml"
        cfg.write_text(
            "delegation:\n  backend: orchestrate\n  backends:\n    orchestrate:\n"
            "      aliases:\n"
            "        - name: deepseek\n          model: deepseek/deepseek-v4.1-flash\n"
            "          supports_vision: true\n",
            encoding="utf-8",
        )
        agg = self._agg()
        settings = agg.read_settings()
        self.assertTrue(settings.get("config_found"), f"config not resolved from {agg._config_path()}")
        names = {t["name"] for t in settings["aliases"]}
        # Configured aliases plus the always-appended judge (sol), which is display-only.
        self.assertEqual(names, {"deepseek", "sol"}, f"alias parsing produced {names}")
        # The shipped judge entry is an ORDINARY spawnable alias: nothing refuses it by name.
        self.assertFalse(next(t for t in settings["aliases"] if t["name"] == "sol").get("single_shot"))
        # `supports_vision` is deliberately NOT a headline column any more (R23) — the capability
        # claim now travels as `trust_supports_vision`, which the Config toggle and the health
        # checks read. Asserting the removed key would re-introduce the column the cleanup removed.
        _ds = next(t for t in settings["aliases"] if t["name"] == "deepseek")
        self.assertNotIn("supports_vision", _ds, "vision must not be a headline row column (R23)")
        self.assertTrue(_ds["trust_supports_vision"], "the configured vision claim must survive")

    def test_desktop_event_rows_use_absolute_timestamps(self) -> None:
        """Event rows must show a wall-clock stamp, not "Ns ago".

        "0s ago" was reported as a stale gate verdict. The real cause was worse than staleness: the
        row's timestamp parsed to a moment AHEAD of the local clock, so the elapsed-time maths clamped
        to zero and the row appeared to update forever. An absolute stamp is both honest and directly
        comparable to git and log output.
        """
        text = (PLUGIN_ROOT / "desktop" / "plugin.js").read_text(encoding="utf-8", errors="replace")
        self.assertIn("function stamp(", text)
        # Every event/time table cell must use stamp(); `ago()` is allowed only for the header
        # freshness line, which describes the payload's age rather than an event's time.
        ago_cells = [
            line for line in text.splitlines()
            if "ago(" in line and ("S.td" in line or "c.ts" in line or "r.last_used" in line)
        ]
        self.assertFalse(ago_cells, f"event rows still use relative time: {ago_cells[:3]}")
        self.assertIn("function ago(", text)

    def test_basalt_aliases_are_found_by_provider_not_name(self) -> None:
        """Renaming a Basalt alias must not disable offline reroute or vision.

        Both used to compare against the literal "local". A config that renamed the alias kept working
        for plain routing but silently lost its offline reroute and reported text-only, so image tasks
        were escalated to the paid alias while a free local vision model was available.
        """
        from orchestrate.settings import BASALT_PROVIDER, load_settings

        cfg = {"delegation": {"backends": {"orchestrate": {"aliases": [
            {"name": "renamed_local", "provider": BASALT_PROVIDER, "model": "qwen4-35b-a3b-512k",
             "context_length": 131072, "supports_vision": True},
            {"name": "flint", "provider": "commandcode", "model": "recursive/flint-v1.1:free",
             "context_length": 262144, "supports_vision": False},
        ]}}}}
        s = load_settings(cfg)
        self.assertTrue(s.is_basalt_alias("renamed_local"))
        self.assertFalse(s.is_basalt_alias("flint"))
        self.assertEqual(s.basalt_alias_names(), ["renamed_local"])
        # The probe URL is derived from the Basalt alias, whatever it is called.
        self.assertIn("8081", s.basalt_health_url)

    def test_escalation_skips_the_sibling_local_alias(self) -> None:
        """Two aliases in the SAME category are alternatives: never escalate into the twin.

        qwen4x4 and swiftx1 are the same box, and both declare themselves `local`, so escalating a
        failed local task onto the other profile would spend the retry on the same hardware that
        just failed. The climb leaves the category instead. The same rule is what makes a failure
        on an alias that is NOT on the ladder (a stand-in worker class) still reach a rung.
        """
        from orchestrate.telemetry import TaskEscalationTracker, TelemetryConfig, TelemetryLedger

        cfg = TelemetryConfig(data_dir=self.tmp / "siblings")
        ledger = TelemetryLedger(cfg)
        self.addCleanup(ledger.close)
        tracker = TaskEscalationTracker(cfg, ledger)
        # qwen4 and swift are both `local`; the first ladder alias in a LATER category wins. The
        # pair must never bounce a retry onto the other profile, because the rig only holds one
        # at a time and the other request 500s.
        self.assertEqual(tracker.next_alias("qwen4"), "beam")
        self.assertEqual(tracker.next_alias("swift"), "beam",
                         "a swift failure must climb to a DIFFERENT category, never to qwen4")
        # flint declares `supplemental`, so its climb leaves that category for `main` instead of
        # moving sideways onto another supplemental alias.
        self.assertEqual(tracker.next_alias("flint"), "deepseek",
                         "flint is off the ladder but must still be retried, in a LATER category")
        # Legacy names still resolve, so a config written before the rename keeps working.
        self.assertEqual(tracker.next_alias("qwen4x4"), "beam")
        self.assertEqual(tracker.next_alias("swiftx1"), "beam")

    def test_retired_alias_names_are_not_reported_as_defects(self) -> None:
        """Historical ledger rows using `local`/`deep` are a vocabulary change, not a failure.

        After the qwen4x4/swiftx1 split those rows made the alias invariant fail on every load, which
        reported the plugin as broken when it was working.
        """
        ledger = [
            {"event": "route", "ts": 1.0, "alias": "local", "label": "local:scout"},
            {"event": "route", "ts": 2.0, "alias": "deep", "label": "deep"},
            {"event": "route", "ts": 3.0, "alias": "qwen4", "label": "qwen4x4:coder"},
        ]
        health = self._agg()._health({"aliases": [{"name": "qwen4"},
                                               {"name": "swift"},
                                               {"name": "flint"},
                                               {"name": "beam"},
                                               {"name": "deepseek"}]},
                                    {}, ledger, {})
        alias_check = next(c for c in health["checks"] if c["id"] == "alias_in_ladder")
        self.assertTrue(alias_check["ok"], alias_check["detail"])

    def test_probe_reports_engine_channels_not_the_subagent_cap(self) -> None:
        """/orchestrate probe must not print the subagent cap as the engine's lane count.

        It reported "8 x 131072" against a 4-slot Basalt because it printed
        `max_parallel_subagents` (how many CHILDREN the agent may run) where the engine's channel
        count belongs. Two different numbers, and the wrong one implies four times the local
        throughput that actually exists.
        """
        from orchestrate.commands import OrchestrateCommand
        from orchestrate.store import OrchestrateStore

        cfg = {"delegation": {"backends": {"orchestrate": {
            "max_parallel_subagents": 12,
            "qwen4_channels": 4,
            "aliases": [
                {"name": "qwen4", "provider": "custom:basalt",
                 "model": "qwen4-35b-a3b-512k", "context_length": 131072,
                 "supports_vision": True},
                {"name": "flint", "provider": "commandcode",
                 "model": "recursive/flint-v1.1:free", "context_length": 262144,
                 "supports_vision": False},
            ],
        }}}}
        settings = load_settings(cfg)

        class _Online:
            def check(self, *a, **k):
                class R:
                    online = True
                    url = "http://127.0.0.1:8081/v1/models"
                    status_code = 200
                    latency_ms = 13
                    error = ""
                return R()

        cmd = OrchestrateCommand(
            store=OrchestrateStore(data_dir=self.tmp / "probe_out"),
            get_settings=lambda: settings,
            health=_Online(),
        )
        out = cmd.handle("probe")
        self.assertIn("4 channel(s)", out, out)
        # The window comes from `effective_context_length()`, which prefers what the endpoint
        # reports over the configured number — that is the whole point of the resolver (a
        # re-provision changes the real window). Pinning 131072 here asserted a value the code is
        # required to override, so the test could only pass on a machine with a stale endpoint.
        self.assertIn("ctx (", out)
        self.assertRegex(out, r"\d+ channel\(s\) x \d+ ctx")
        self.assertNotIn("ctx (— ctx)", out, "the window must resolve to a number, not a dash")
        # The cap is still reported, but as the subagent limit it is.
        self.assertIn("12 subagents", out)
        self.assertNotIn("12 x 131072", out, "cap must not be printed as the lane count")
        self.assertNotIn("8 x 131072", out)

    def test_probe_offline_says_only_the_url_and_routes(self) -> None:
        """An offline probe names the endpoint and the consequence, with no timeout embellishment."""
        from orchestrate.commands import OrchestrateCommand
        from orchestrate.store import OrchestrateStore

        cfg = {"delegation": {"backends": {"orchestrate": {"aliases": [
            {"name": "qwen4", "provider": "custom:basalt", "model": "m", "context_length": 131072},
            {"name": "flint", "provider": "commandcode", "model": "recursive/flint-v1.1:free",
             "context_length": 262144},
        ]}}}}
        settings = load_settings(cfg)

        class _Down:
            def check(self, *a, **k):
                class R:
                    online = False
                    url = "http://127.0.0.1:8081/v1/models"
                    status_code = None
                    latency_ms = 764
                    error = "timed out"
                return R()

        cmd = OrchestrateCommand(
            store=OrchestrateStore(data_dir=self.tmp / "probe_down"),
            get_settings=lambda: settings,
            health=_Down(),
        )
        out = cmd.handle("probe")
        self.assertIn("Basalt OFFLINE", out)
        self.assertIn("http://127.0.0.1:8081/v1/models", out)
        # The URL is already named; a timeout/latency clause adds nothing actionable.
        self.assertNotIn("764", out)
        self.assertNotIn("timed out", out)
        self.assertIn("Effective offline routes:", out)

    def test_status_dispatch_summary_names_configured_aliases(self) -> None:
        """The status line must name the CONFIGURED aliases, not a fixed list.

        It was hardcoded as `local/flint/beam/deepseek`, so after the local aliases were renamed every
        local dispatch disappeared from the line and `local` reported 0 forever — the numbers looked
        like delegation had stopped when it had not.
        """
        from orchestrate.commands import OrchestrateCommand
        from orchestrate.store import OrchestrateStore

        settings = load_settings({"delegation": {"backends": {"orchestrate": {"aliases": [
            {"name": "qwen4", "provider": "custom:basalt", "model": "qwen4-35b-a3b-512k",
             "context_length": 524288},
            {"name": "swift", "provider": "custom:basalt", "model": "swift15-nvfp4-lamina-256k",
             "context_length": 262144},
            {"name": "flint", "provider": "commandcode", "model": "recursive/flint-v1.1:free"},
            {"name": "deepseek", "provider": "commandcode", "model": "deepseek/deepseek-v4.1-flash"},
        ]}}}})
        cmd = OrchestrateCommand(
            store=OrchestrateStore(data_dir=self.tmp / "summary"),
            get_settings=lambda: settings,
        )
        # Retired names fold into what they ACTUALLY were, not into whichever alias looks closest.
        # `local` was an older name for the local slot, so it folds to `qwen4`. But `deep` was the
        # old name for DEEPSEEK — folding it into qwen4 reclassified paid dispatches as free local
        # work, which inflated the free share and hid DeepSeek spend (#review).
        out = cmd._alias_dispatch_summary(settings, {"local": 6, "deep": 1, "deepseek": 7, "flint": 2})
        self.assertIn("qwen4=6", out)
        self.assertNotIn("local=", out)
        self.assertNotIn("deep=", out)
        self.assertIn("deepseek=8", out, "the old `deep` name must fold into deepseek, not qwen4")
        self.assertEqual(cmd._alias_dispatch_summary(settings, {}), "none")

    def test_page_header_and_tabs_are_sticky(self) -> None:
        """The title and tab bar must stay put while a long view scrolls.

        Scrolling a 15-check health list or a 40-row completion table used to take the navigation
        off screen with it. Both now live in one `position: sticky` wrapper with an OPAQUE
        background — without a background the content scrolls visibly through the bar.
        """
        text = (PLUGIN_ROOT / "desktop" / "plugin.js").read_text(encoding="utf-8", errors="replace")
        self.assertIn("sticky: {", text)
        sticky = text.split("sticky: {", 1)[1].split("}", 1)[0]
        self.assertIn("position: 'sticky'", sticky)
        self.assertIn("top: 0", sticky)
        self.assertIn("background:", sticky, "a sticky bar without a background shows content through it")
        self.assertIn("zIndex:", sticky, "the bar must paint above the content beneath it")
        # The tab row must be INSIDE the sticky wrapper, not a sibling that scrolls away.
        wrapper = text.split("style: S.sticky,", 1)[1].split("error && jsx", 1)[0]
        self.assertIn("S.tabs", wrapper, "tabs must live inside the sticky header")
        self.assertIn("Orchestration", wrapper)

    def test_stat_grids_do_not_leave_an_orphan_card(self) -> None:
        """Eight outcome cards on a 150px grid fit 7 + 1 — the lone card is the layout defect.

        At a 1180px panel a 150px minimum yields seven tracks, so the eighth card wrapped alone and
        read as a broken layout. The outcome and budget rows now use a width that divides into the
        panel evenly (4 across, then 4).
        """
        text = (PLUGIN_ROOT / "desktop" / "plugin.js").read_text(encoding="utf-8", errors="replace")
        for fn, expect in (("BudgetView", "S.grid(220)"), ("DispatchesCard", "S.grid(230)")):
            body = text.split(f"function {fn}(", 1)[1].split("\nfunction ", 1)[0]
            self.assertIn(expect, body, f"{fn} must use an even-column grid")
            self.assertNotIn("S.grid(150)", body, f"{fn} orphan-card grid regressed")
            # Cards are separated by the wrapper's gap, not by a per-card margin that would double it.
            self.assertIn("flexDirection: 'column', gap:", body)

    def test_gap_below_the_sticky_bar_lives_outside_the_bar(self) -> None:
        """The separation from the sticky bar must come from the page, not the bar's own children.

        The tab row carried `margin: '14px 0 16px'` INSIDE the sticky wrapper, so the bar's bottom
        border sat directly beneath the tabs and content began flush against it. Space that belongs
        after the bar has to be outside it, or the bar's border trims it away.
        """
        text = (PLUGIN_ROOT / "desktop" / "plugin.js").read_text(encoding="utf-8", errors="replace")
        # Split on "}" WITHOUT assuming the newline: this file is CRLF on Windows, so a split on
        # "}\n" finds nothing and raises IndexError before any assertion runs — a test that cannot
        # run at all, reported as an error rather than a failure.
        sticky = text.split("sticky: {", 1)[1].split("}", 1)[0]
        self.assertNotIn("paddingBottom", sticky.replace(" ", ""))
        self.assertNotIn("padding: '20px 24px 16px'", sticky)
        # A dedicated body wrapper supplies the gap, and every view is rendered inside it.
        self.assertIn("body: {", text)
        body = text.split("body: {", 1)[1].split("}", 1)[0]
        self.assertIn("paddingTop", body)
        self.assertIn("gap", body)
        # The body wrapper is now `PanelSurface`, which spreads S.body AND the first-load paint
        # state (`...S.body, ...loadingPhaseStyle(hasData)`). Assert on the wrapper's presence and
        # on every view being rendered inside it, rather than on one exact spread expression —
        # pinning the literal broke the moment the loading phase was added, without the layout
        # guarantee changing at all.
        self.assertIn("S.body", text)
        surface_at = text.find("function PanelSurface(")
        self.assertGreaterEqual(surface_at, 0, "the spaced body wrapper (PanelSurface) is gone")
        body_block = text[surface_at:]
        # GatesView is gone ON PURPOSE: the Gates tab was merged into Timeline (R6/R7), so the list
        # of views that must sit in the spaced body wrapper is the views that still exist. Asserting
        # a removed view is how a consolidation gets reverted by a test that was never updated.
        for view in ("OverviewView", "RoutesView", "TimelineView", "BudgetView",
                     "HealthView", "ConfigView"):
            self.assertIn(view, body_block, f"{view} must render inside the spaced body wrapper")
        # Tabs keep only their own inline spacing, not a margin that leaks past the border.
        self.assertIn("margin: '14px 0 10px'", text)

    def test_every_multi_card_view_stacks_with_a_gap(self) -> None:
        """A view that returns sibling cards without a gap renders them flush together.

        Overview did exactly that while Budget had a gap, which is why the defect looked page-specific
        rather than systematic.
        """
        import re

        text = (PLUGIN_ROOT / "desktop" / "plugin.js").read_text(encoding="utf-8", errors="replace")
        self.assertIn("const VSTACK = { display: 'flex', flexDirection: 'column', gap:", text)
        for fn in ("OverviewView", "BudgetView", "GatesView", "ConfigView"):
            body = text.split(f"function {fn}(", 1)[1].split("\nfunction ", 1)[0]
            # The root return is the LAST top-level `return jsxs('div'` — helpers inside the component
            # (a save handler, a formatter) return earlier and must not be mistaken for the root.
            # The root return is the LAST `return jsxs('div'` at the component's own indentation
            # (two spaces). Helpers and inline row-builders return deeper, and matching those made
            # this assertion fire on a view whose root was already correct.
            roots = [m for m in body.split(chr(10) + "  return ")
                     if m.lstrip().startswith(("jsxs('div'", "jsx('div'"))]
            self.assertTrue(roots, f"{fn} has no top-level root element")
            root = roots[-1][:400]
            self.assertTrue(
                "VSTACK" in root or ("flexDirection: 'column'" in root and "gap:" in root),
                f"{fn} root must stack its cards with a gap",
            )

    def test_pills_have_room_inside_their_border(self) -> None:
        """1px vertical padding on 10px text made every pill look cramped against its own border."""
        text = (PLUGIN_ROOT / "desktop" / "plugin.js").read_text(encoding="utf-8", errors="replace")
        pill = text.split("pill: (color) => ({", 1)[1].split("}),", 1)[0]
        self.assertIn("padding: '2px 9px'", pill.replace("padding: '1px 7px'", "OLD"))
        self.assertIn("lineHeight", pill)

    def test_iso_timestamps_are_parsed_as_utc(self) -> None:
        """A `...Z` timestamp must never be shifted by the host's UTC offset.

        `_to_epoch` used `time.mktime`, which interprets its argument as LOCAL time. On PST that
        added eight hours to every ledger row, so ordinary entries rendered AHEAD of the clock and
        the UI labelled them "(ahead of clock)". Both are UTC by construction, so `timegm`/
        `fromisoformat` are the correct parsers — mktime silently lies for eight hours a day.
        """
        import datetime as _dt

        agg = self._agg()
        iso = "2026-12-05T10:30:00Z"
        expected = _dt.datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()
        self.assertEqual(agg._to_epoch(iso), expected)
        # An epoch number passes through unchanged.
        self.assertEqual(agg._to_epoch(1796466600.0), 1796466600.0)
        # An offset-bearing string is honoured rather than assumed.
        self.assertEqual(
            agg._to_epoch("2026-12-05T10:30:00+02:00"),
            _dt.datetime.fromisoformat("2026-12-05T10:30:00+02:00").timestamp(),
        )
        # A naive string is treated as UTC, which is how the plugin writes them.
        self.assertEqual(agg._to_epoch("2026-12-05T10:30:00"), expected)
        # Round-trip: what we format out is what we read back.
        self.assertEqual(agg._fmt_iso(expected), "2026-12-05T10:30:00Z")

    def test_sol_is_visible_but_never_counted_as_a_dispatch(self) -> None:
        """Sol must appear in routes/aliases/roles, and must NOT inflate dispatch totals.

        It is the single-shot judge: it produces gate events, not `route` events, so it was absent
        everywhere despite judging every gate call. Showing it is right; counting its gate calls as
        dispatches was not — that produced a negative free share because Sol counted as paid while
        being excluded from the dispatch total.
        """
        agg = self._agg()
        # Sol is appended alongside a real ladder; with no config there are no aliases to join.
        cfg = self.tmp / "config.yaml"
        cfg.write_text(
            "model:\n  default: x\n"
            "delegation:\n  backends:\n    orchestrate:\n"
            "        aliases:\n"
            "          - name: flint\n            model: recursive/flint-v1.1:free\n"
            "        default_alias: flint\n",
            encoding="utf-8",
        )
        data = agg.overview(basalt_online=False)
        routes = {r["alias"]: r for r in data["routes"]}
        self.assertIn("sol", routes, "sol must appear in the Routes table")
        if routes["sol"]["dispatches"]:
            self.assertEqual(routes["sol"]["counted_from"], "gate_calls")
            self.assertTrue(routes["sol"]["single_shot"])

        aliases = {t["name"]: t for t in data["config"]["aliases"]}
        self.assertIn("sol", aliases, "sol must appear in the alias ladder")
        # Shipped as spawnable: `single_shot` is a capability the operator sets, default false.
        self.assertFalse(aliases["sol"].get("single_shot"))

        o = data["overview"]
        # The split must be internally consistent and must ignore judge calls.
        self.assertEqual(o["free_dispatches"] + o["paid_dispatches"], o["dispatches_total"])
        self.assertGreaterEqual(o["free_dispatches"], 0,
                                "a negative free share means judge calls leaked into the split")
        self.assertEqual(o["dispatches_total"] + o.get("judge_calls_total", 0),
                         sum(r["dispatches"] for r in data["routes"]))

    def test_every_failing_check_explains_itself_and_offers_a_fix(self) -> None:
        """A non-green check must say what breaks and how to resolve it.

        A red row with only a detail string tells an operator something is wrong but not what it
        costs them or what to do. `why` and `fix` are required on every check so the expanded block
        is never half-empty.
        """
        agg = self._agg()
        data = agg.overview(basalt_online=False)
        for c in data["health"]["checks"]:
            self.assertTrue(c.get("why"), f"{c['id']} has no `why`")
            self.assertTrue(c.get("fix"), f"{c['id']} has no `fix`")
            # An action must name a kind the API actually accepts.
            act = c.get("action")
            if act:
                self.assertIn(act["kind"], set(agg.REMEDIES) | {"goto"},
                              f"{c['id']} declares an unhandled action")

    def test_remedies_close_the_gap_they_describe(self) -> None:
        """Applying a remedy must flip its check green, without deleting the evidence.

        A remedy button that appends to the ledger but leaves the warning up is worse than no button.
        The checks therefore honour the reconciliation records, and the original rows stay put.
        """
        import shutil, tempfile

        agg = self._agg()
        tmp = Path(tempfile.mkdtemp()) / "plugin-data" / "orchestrate"
        tmp.mkdir(parents=True)
        for name in ("ledger.jsonl", "budget.json", "state.json"):
            src = agg.data_dir() / name
            if src.exists():
                shutil.copy2(src, tmp / name)
        agg.data_dir = lambda: tmp  # type: ignore[assignment]
        self.addCleanup(shutil.rmtree, tmp.parent.parent, True)

        # DETERMINISTIC FIXTURE: a dispatch that started four hours ago and never reported back
        # guarantees one red check with an actionable remedy, whatever the machine's own ledger
        # happens to hold. Without it this test silently skipped on a clean ledger.
        import json as _json
        import time as _time

        _stale = _time.strftime("%Y-%m-%dT%H:%M:%SZ", _time.gmtime(_time.time() - 4 * 3600))
        with open(tmp / "ledger.jsonl", "a", encoding="utf-8") as fh:
            fh.write(_json.dumps({"ts": _stale, "event": "dispatch_start",
                                  "dispatch_id": "remedy-fixture-1"}) + "\n")

        before = {c["id"]: c["ok"] for c in agg.overview()["health"]["checks"]}
        remedy_actions = [
            c["action"] for c in agg.overview()["health"]["checks"]
            if c.get("action") and c["action"]["kind"] != "goto" and not c["ok"]
        ]
        if not remedy_actions:
            self.skipTest("no failing check with a remedy in this fixture")

        rows_before = len(agg._tail_jsonl(tmp / "ledger.jsonl", 100000))
        for act in remedy_actions:
            res = agg.apply_remedy(act["kind"], act.get("payload"))
            self.assertTrue(res["ok"], res)
            self.assertGreater(res["count"], 0, "remedy reported nothing to do")

        after = {c["id"]: c["ok"] for c in agg.overview()["health"]["checks"]}
        flipped = [k for k, v in before.items() if not v and after.get(k)]
        self.assertTrue(flipped, f"no check flipped green after remedies: {before} -> {after}")
        # Evidence is appended, never removed.
        self.assertGreater(len(agg._tail_jsonl(tmp / "ledger.jsonl", 100000)), rows_before)

    def test_remedy_refuses_undeclared_kinds(self) -> None:
        agg = self._agg()
        out = agg.apply_remedy("delete_all_the_things", {})
        self.assertFalse(out["ok"])
        self.assertIn("unknown remedy", out["error"])

    def test_billing_distinguishes_five_classes_because_free_was_doing_three_jobs(self) -> None:
        """"Free" conflated three genuinely different scarcities, and so reported all as zero cost.

        - Local Basalt burns NO provider allowance: the box is yours, the only limit is one engine
          slot and a 20-25s profile swap. That is "unmetered".
        - Flint and Beam have no money and no real token budget, but each is capped at a fixed
          number of REQUESTS per day, and the cap counts requests, not tasks. "request_cap".
        - Solar Mini is metered by USAGE (tokens) against the Nous plan. A few enormous prompts can
          exhaust it where a hundred small ones would not — a different scarcity from a request
          count, and reporting the two with one number is simply wrong. "usage_cap".
        - DeepSeek is billed in MONEY against a monthly API allowance. "metered".
        - Sol draws a Codex plan entitlement with no monetary value. "plan".

        Collapsing any of these into "free" is how a spent Flint allowance looks untouched.
        """
        from orchestrate.settings import (
            DEFAULT_BILLING,
            METERED_ALIASES,
            NON_MONETARY_CAP_UNITS,
            PLAN_ALIASES,
            UNMETERED_CLASSES,
            normalize_billing,
        )

        self.assertEqual(DEFAULT_BILLING.get("deepseek"), "metered")
        self.assertEqual(DEFAULT_BILLING.get("sol"), "plan")
        self.assertEqual(DEFAULT_BILLING.get("qwen4"), "unmetered")
        self.assertEqual(DEFAULT_BILLING.get("swift"), "unmetered")
        for capped in ("flint", "beam"):
            self.assertEqual(DEFAULT_BILLING.get(capped), "request_cap", capped)
        self.assertEqual(DEFAULT_BILLING.get("solar"), "usage_cap")
        self.assertIn("deepseek", METERED_ALIASES)
        self.assertIn("sol", PLAN_ALIASES)
        self.assertFalse(METERED_ALIASES & PLAN_ALIASES, "an alias cannot be both")

        # Only local counts as truly unmetered. Everything else consumes something.
        self.assertEqual(UNMETERED_CLASSES, frozenset({"unmetered"}))
        for alias in ("flint", "beam", "solar", "deepseek", "sol"):
            self.assertNotIn(DEFAULT_BILLING[alias], UNMETERED_CLASSES, alias)

        # A request cap and a usage cap are measured in different units, and must say so.
        self.assertEqual(NON_MONETARY_CAP_UNITS["request_cap"], "requests")
        self.assertEqual(NON_MONETARY_CAP_UNITS["usage_cap"], "tokens")

        # The retired spelling maps forward rather than silently becoming unlimited.
        self.assertEqual(normalize_billing("free"), "unmetered")
        self.assertEqual(normalize_billing(""), "unmetered")
        # An unreadable declaration must fail CLOSED, onto the class that reports a cost.
        self.assertEqual(normalize_billing("gibberish"), "metered")
        self.assertEqual(normalize_billing(None), "unmetered")

    def test_billing_classes_match_the_settings_module(self) -> None:
        """config's copy is duplicated (that module is loaded standalone), so guard the drift."""
        from orchestrate.settings import BILLING_CLASSES, normalize_billing

        agg = self._agg()
        self.assertEqual(tuple(agg.BILLING_CLASSES), tuple(BILLING_CLASSES))
        for cls in (*agg.BILLING_CLASSES, "free", "", "gibberish"):
            self.assertEqual(agg.normalize_billing(cls), normalize_billing(cls), cls)

    def test_overview_split_reports_all_three_billing_classes(self) -> None:
        """The dispatch split must account for every class and never call metered usage free."""
        agg = self._agg()
        o = agg.overview(basalt_online=False)["overview"]
        for key in ("free_dispatches", "metered_dispatches", "plan_dispatches"):
            self.assertIn(key, o)
        # Two separate partitions, both meaningful:
        #   free + metered == dispatches_total   (children doing work)
        #   free + metered + plan == model_work_total  (that plus the judge's gate calls)
        self.assertEqual(o["free_dispatches"] + o["metered_dispatches"], o["dispatches_total"],
                         "the dispatch mix must partition the dispatch total")
        self.assertEqual(
            o["free_dispatches"] + o["metered_dispatches"] + o["plan_dispatches"],
            o["model_work_total"],
            "all model work must partition into the three classes",
        )
        # Plan work comes from gate events, not route events. The fixture has one gate call, so a
        # hard 0 here is the bug this asserts against: Sol spends allowance and must be visible.
        self.assertEqual(o["plan_dispatches"], o.get("judge_calls_total", 0),
                         "plan work is the judge's gate calls, not dispatched aliases")
        self.assertGreaterEqual(o["metered_dispatches"], 0)

    def test_billing_health_check_catches_an_unknown_class(self) -> None:
        """An unknown billing class must fail the invariant, not be silently treated as free."""
        agg = self._agg()
        settings = {"aliases": [{"name": "x", "billing": "barter"}]}
        health = agg._health(settings, {}, [], {})
        check = next(c for c in health["checks"] if c["id"] == "billing_classes_valid")
        self.assertFalse(check["ok"])
        self.assertIn("barter", check["detail"])

        ok = agg._health({"aliases": [{"name": "x", "billing": "metered"}]}, {}, [], {})
        self.assertTrue(next(c for c in ok["checks"] if c["id"] == "billing_classes_valid")["ok"])

    # ------------------------------------------------------------------ Command Code billing

    def _pricing(self):
        import importlib.util
        path = Path(__file__).resolve().parent.parent / "dashboard" / "pricing.py"
        spec = importlib.util.spec_from_file_location("_orch_pricing", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_peak_is_weekday_only(self) -> None:
        """Peak is Mon-Fri 01-04 and 06-10 UTC. The weekend is entirely off-peak.

        Peak doubles the rate, and 48 of 168 hours are weekend. Treating the weekend as peaking, or
        ignoring peak altogether, misstates spend by up to 2x.
        """
        from datetime import datetime, timezone
        p = self._pricing()
        friday_2am = datetime(2026, 12, 4, 2, 0, tzinfo=timezone.utc)    # Friday
        saturday_2am = datetime(2026, 12, 5, 2, 0, tzinfo=timezone.utc)  # Saturday
        friday_noon = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
        monday_7am = datetime(2026, 12, 7, 7, 0, tzinfo=timezone.utc)
        monday_11am = datetime(2026, 12, 7, 11, 0, tzinfo=timezone.utc)
        self.assertTrue(p.is_peak(friday_2am), "02:00 UTC Friday is peak")
        self.assertFalse(p.is_peak(saturday_2am), "Saturday is never peak")
        self.assertFalse(p.is_peak(friday_noon), "12:00 UTC is off-peak")
        self.assertTrue(p.is_peak(monday_7am), "07:00 UTC is in the 06-10 window")
        self.assertFalse(p.is_peak(monday_11am), "11:00 UTC is past the window")

    def test_member_rate_beats_list_and_peak_doubles(self) -> None:
        """GOAT pays 40% of list; a peak call is 2x the off-peak member call."""
        from datetime import datetime, timezone
        p = self._pricing()
        off = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
        peak = datetime(2026, 12, 4, 2, 0, tzinfo=timezone.utc)
        model = "deepseek/deepseek-v4.1-flash"
        member_off = p.call_cost(model, 1_000_000, 0, 0, when=off, member=True)
        list_off = p.call_cost(model, 1_000_000, 0, 0, when=off, member=False)
        member_peak = p.call_cost(model, 1_000_000, 0, 0, when=peak, member=True)
        self.assertAlmostEqual(list_off, 0.15, places=6, msg="list input rate is $0.15/M")
        self.assertAlmostEqual(member_off, 0.06, places=6, msg="GOAT pays 40% of list")
        self.assertAlmostEqual(member_peak, 0.12, places=6, msg="peak doubles the member rate")

    def test_unknown_model_is_not_guessed(self) -> None:
        """An unpriced model must cost 0 and be named, never silently priced as something else."""
        from datetime import datetime, timezone
        p = self._pricing()
        out = p.summarise(
            [{"ts": datetime(2026, 12, 4, 12, tzinfo=timezone.utc).timestamp(),
              "model": "deepseek/not-a-real-model", "in_new": 1000, "cache_read": 0, "out": 10}]
        )
        self.assertEqual(out["usd_month"], 0.0)
        self.assertIn("deepseek/not-a-real-model", out["unknown_models"])

    def test_summarise_splits_the_windows_provider_actually_enforces(self) -> None:
        """Month, week and 5-hour must be separate: the short window bites first."""
        from datetime import datetime, timedelta, timezone
        p = self._pricing()
        now = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
        rows = [
            # 6 hours ago: inside the 5-hour? no. inside week+month: yes.
            {"ts": (now - timedelta(hours=6)).timestamp(), "model": "deepseek/deepseek-v4.1-flash",
             "in_new": 1_000_000, "cache_read": 0, "out": 0},
            # 1 hour ago: inside all three.
            {"ts": (now - timedelta(hours=1)).timestamp(), "model": "deepseek/deepseek-v4.1-flash",
             "in_new": 1_000_000, "cache_read": 0, "out": 0},
        ]
        out = p.summarise(rows, now=now)
        self.assertGreater(out["usd_window_5h"], 0)
        self.assertGreater(out["usd_week"], out["usd_window_5h"],
                           "the week must include work the 5-hour window has already expired")

    def test_budget_payload_carries_both_allowance_sources(self) -> None:
        """Codex is read from Hermes; Command Code is read from the provider. Both must be labelled."""
        agg = self._agg()
        budget = agg.overview(basalt_online=False)["budget"]
        self.assertIn("codex", budget)
        self.assertIn("command_code", budget)
        codex = budget["codex"]
        self.assertIn("available", codex)
        if codex["available"]:
            self.assertTrue(codex["windows"], "an available snapshot must carry windows")
            for w in codex["windows"]:
                self.assertIn("remaining_percent", w)
                self.assertLessEqual(w["remaining_percent"], 100.0)
        cc = budget["command_code"]
        self.assertIn("available", cc)
        if cc["available"]:
            # The figure must name its own provenance, because a computed estimate and a billed
            # total are not interchangeable: the computed path has been wrong by 44%.
            self.assertIn(cc.get("source"), ("provider", "computed"),
                          "command_code must say where its number came from")
            self.assertIsInstance(cc["usd_month_list"], (int, float))
            self.assertIsInstance(cc["calls_month"], int)
            if cc["source"] == "computed":
                self.assertTrue(cc.get("caveat"),
                                "a computed figure must carry its caveat, not silently pose as a bill")

    def test_model_served_check_catches_the_stale_model_id(self) -> None:
        """An alias pointing at a model the server does not offer must fail the invariant.

        This is the exact defect that killed three subagents in 1.4s: config declared
        qwen4-35b-a3b-np8-512k while the server advertised np4-512k, so every local dispatch 404'd
        before the child ran. Reachability alone would have reported the alias as healthy.
        """
        agg = self._agg()
        served = ["qwen4-35b-a3b-512k", "swift15-nvfp4-lamina-256k"]
        settings = {
            "aliases": [
                {"name": "qwen4", "model": "qwen4-35b-a3b-512k", "provider": "custom:basalt"},
                {"name": "swift", "model": "swift15-nvfp4-lamina-256k", "provider": "custom:basalt"},
            ],
            "served_models": served,
        }
        check = next(c for c in agg._health(settings, {}, [], {})["checks"]
                     if c["id"] == "local_models_served")
        self.assertTrue(check["ok"], check["detail"])

        settings["aliases"][0]["model"] = "qwen4-35b-a3b-np8-512k"
        check = next(c for c in agg._health(settings, {}, [], {})["checks"]
                     if c["id"] == "local_models_served")
        self.assertFalse(check["ok"], "a stale model id must fail")
        self.assertIn("np8-512k", check["detail"])

        # No probe result must not be reported as a pass OR a failure - it is unknown. That is a
        # THIRD outcome (`unverified`), not `ok: true` + advisory: `ok` is the contradiction flag.
        settings.pop("served_models")
        check = next(c for c in agg._health(settings, {}, [], {})["checks"]
                     if c["id"] == "local_models_served")
        self.assertIsNone(check["ok"], "an unreachable catalogue is not a pass")
        self.assertEqual(check["verdict"], "unverified")
        self.assertTrue(check.get("advisory"), "unknown must be advisory, not a hard pass")

    def test_capacity_separates_assigned_children_from_real_slots(self) -> None:
        """12 children may be assigned; only the channel count actually runs at once.

        Conflating the two is what produced "the KV pool has no room" 500s: the router believed
        Basalt could serve more concurrent requests than its engine has slots for.
        """
        agg = self._agg()
        settings = {
            "max_parallel_subagents": 12,
            "aliases": [
                {"name": "qwen4", "channels": 4, "provider": "custom:basalt",
                 "model": "qwen4-35b-a3b-512k"},
                {"name": "swift", "channels": 1, "provider": "custom:basalt",
                 "model": "swift15-nvfp4-lamina-256k"},
                {"name": "flint", "provider": "commandcode", "model": "flint"},
            ],
            "free_alias_cap_overflow": "deepseek",
            "default_alias": "qwen4",
        }
        cap = agg._capacity_view(settings)
        self.assertEqual(cap["max_parallel_subagents"], 12)
        # Basalt loads ONE profile at a time, so qwen4x4 (4) and swiftx1 (1) are ALTERNATIVES.
        # The ceiling is the larger, not the sum — 5 was arithmetically right and physically
        # impossible, and it was the number the Config tab printed.
        self.assertTrue(cap["local_exclusive"])
        self.assertEqual(cap["local_ceiling"], 4)
        self.assertEqual(cap["local_slots"], 4, "exclusive: max profile, not the sum")
        self.assertEqual(cap["queues_beyond_slots"], 8)
        names = {t["alias"] for t in cap["local_aliases"]}
        self.assertEqual(names, {"qwen4", "swift"})
        self.assertIn("deepseek", cap["overflow_targets"])

    def test_pricing_reports_what_it_did_not_price(self) -> None:
        """The cost figure must be self-describing about its scope.

        Only Command Code models are priced. Local Basalt and the Codex plan are not Command Code
        spend, and flint/beam bill at zero, so they are legitimately excluded — but a bare price
        invites the reader to assume it covers everything. `calls_unpriced` makes the exclusion
        visible, and `unknown_models` names anything that looked billable but had no rate card.
        """
        from datetime import datetime, timezone
        p = self._pricing()
        now = datetime(2026, 12, 10, 12, tzinfo=timezone.utc)
        ts = now.timestamp()
        rows = [
            {"type": "api_call", "ts": ts, "model": "deepseek/deepseek-v4.1-flash",
             "in_new": 1_000_000, "cache_read": 0, "out": 0},
            {"type": "api_call", "ts": ts, "model": "qwen4-35b-a3b-512k",
             "in_new": 5000, "cache_read": 0, "out": 100},
            {"type": "api_call", "ts": ts, "model": "gpt-6.2-sol",
             "in_new": 5000, "cache_read": 0, "out": 100},
            {"type": "api_call", "ts": ts, "model": "deepseek/never-heard-of-it",
             "in_new": 5000, "cache_read": 0, "out": 100},
        ]
        out = p.summarise(rows, now=now)
        self.assertEqual(out["calls_month"], 1, "only the priced Command Code model counts")
        self.assertEqual(out["calls_unpriced"], 3, "the rest must be counted as unpriced")
        self.assertIn("deepseek/never-heard-of-it", out["unknown_models"])
        self.assertGreater(out["usd_month"], 0)
        # list must exceed member by exactly the inverse of the discount
        self.assertAlmostEqual(out["usd_month_list"] / out["usd_month"], 1 / 0.40, places=2)

    # ------------------------------------------------- role / alias / model editing

    def _writable_config(self) -> Path:
        """A real config.yaml in the fixture home, so apply_setting can read and rewrite it."""
        cfg = self.tmp / "config.yaml"
        cfg.write_text(
            "model:\n  default: x\n"
            "delegation:\n  backends:\n    orchestrate:\n"
            "      default_alias: qwen4\n"
            "      role_default_aliases:\n        coder: qwen4\n        thinker: beam\n"
            "      offline_role_aliases:\n        coder: flint\n"
            "      aliases:\n"
            "        - name: qwen4\n          model: qwen4-35b-a3b-512k\n"
            "          provider: custom:basalt\n"
            "        - name: deepseek\n          model: deepseek/deepseek-v4.1-flash\n"
            "          provider: commandcode\n"
            "        - name: flint\n          model: recursive/flint-v1.1:free\n"
            "          provider: commandcode\n"
            "        - name: beam\n          model: reflection/beam-contributor:free\n"
            "          provider: commandcode\n",
            encoding="utf-8",
        )
        return cfg

    def test_swapping_a_model_is_validated_against_the_served_catalogue(self) -> None:
        """A local model swap must be checked against /v1/models, not trusted.

        An alias pointing at a model id the rig does not serve fails EVERY dispatch to it instantly
        with HTTP 404 — that is what killed three subagents in 1.4s, and it is indistinguishable
        from "the alias is fine" if nothing verifies the id.
        """
        import yaml
        agg = self._agg()
        cfg = self._writable_config()
        served = ["qwen4-35b-a3b-512k", "qwen4-35b-a3b", "swift15-nvfp4-lamina-256k"]

        ok = agg.apply_setting("alias_model", {"qwen4": "qwen4-35b-a3b"},
                               {"served_models": served})
        self.assertTrue(ok["ok"], ok)
        models = {t["name"]: t["model"]
                  for t in yaml.safe_load(cfg.read_text(encoding="utf-8"))
                  ["delegation"]["backends"]["orchestrate"]["aliases"]}
        self.assertEqual(models["qwen4"], "qwen4-35b-a3b")

        bad = agg.apply_setting("alias_model", {"qwen4": "ghost-model"},
                                {"served_models": served})
        self.assertFalse(bad["ok"])
        self.assertIn("not served", bad["error"])

        # Unverifiable ids: ACCEPTED with an explicit warning, not refused.
        #
        # The stale-id guard is the branch above — when the catalogue is reachable, anything it does
        # not serve is refused (that is what catches `np8`). With no catalogue at all there is
        # nothing to check, so a refusal only dead-ends the operator mid-restart. What must never
        # happen is a SILENT accept, so the warning and `served_from` are the assertion.
        blind = agg.apply_setting("alias_model", {"qwen4": "whatever"}, {"served_models": []})
        self.assertTrue(blind["ok"], blind)
        self.assertIn("could not verify model id", str(blind.get("warning") or ""))
        self.assertEqual(blind.get("served_from"), "none")

    def test_a_cloud_alias_may_take_an_unverified_model_id(self) -> None:
        """Cloud catalogues are far larger than anything probed here, so they are not blocked."""
        import yaml
        agg = self._agg()
        cfg = self._writable_config()
        out = agg.apply_setting("alias_model", {"deepseek": "deepseek/deepseek-v4-pro"},
                                {"served_models": ["qwen4-35b-a3b-512k"]})
        self.assertTrue(out["ok"], out)
        models = {t["name"]: t["model"]
                  for t in yaml.safe_load(cfg.read_text(encoding="utf-8"))
                  ["delegation"]["backends"]["orchestrate"]["aliases"]}
        self.assertEqual(models["deepseek"], "deepseek/deepseek-v4-pro")

    def test_role_assignment_sets_both_online_and_offline_maps(self) -> None:
        """A role must not route sensibly with Basalt up and nonsense with it down.

        Editing only `role_default_aliases` left the offline map pointing somewhere unrelated, which
        is invisible until the rig goes away — the worst time to discover it.
        """
        import yaml
        agg = self._agg()
        cfg = self._writable_config()
        out = agg.apply_setting("alias_assignment", {"coder": "beam"})
        self.assertTrue(out["ok"], out)
        block = yaml.safe_load(cfg.read_text(encoding="utf-8"))["delegation"]["backends"]["orchestrate"]
        self.assertEqual(block["role_default_aliases"]["coder"], "beam")
        self.assertEqual(block["offline_role_aliases"]["coder"], "beam",
                         "the offline map must move with the online one")

        # Clearing means "no explicit intent" and must drop the key from BOTH maps.
        agg.apply_setting("alias_assignment", {"coder": ""})
        block = yaml.safe_load(cfg.read_text(encoding="utf-8"))["delegation"]["backends"]["orchestrate"]
        self.assertNotIn("coder", block["role_default_aliases"])
        self.assertNotIn("coder", block["offline_role_aliases"])

        self.assertFalse(agg.apply_setting("alias_assignment", {"sysadmin": "beam"})["ok"])
        self.assertFalse(agg.apply_setting("alias_assignment", {"coder": "ghost"})["ok"])

    def test_the_writer_still_accepts_every_legacy_intent(self) -> None:
        """The OTHER half of the routing contract: the old write intents must keep working.

        The Config page now writes `role_chain` / `aux_chain`, and the page-side guards forbid a
        duplicate control for the legacy intents. That is only safe while the settings writer keeps
        ACCEPTING the legacy intents — an older caller, a saved script or a stale client still sends
        `alias_assignment`, `offline_role_aliases` and `aux_route`. If a rework drops one, those
        callers fail while the page looks perfectly healthy, which is the silent half-break this
        test exists to catch. (`compression_model` is deliberately NOT here: that control was
        removed outright — it duplicated the compaction assignment — and is now refused.)

        So this pins acceptance AND the legacy keys each write must produce.
        """
        import yaml
        agg = self._agg()
        cfg = self._writable_config()

        role = agg.apply_setting("alias_assignment", {"thinker": "beam"})
        self.assertTrue(role["ok"], role)
        offline_only = agg.apply_setting("offline_role_aliases", {"coder": "flint"})
        self.assertTrue(offline_only["ok"], offline_only)
        aux = agg.apply_setting("aux_route", {"task": "approval", "provider": "commandcode",
                                              "model": "deepseek/deepseek-v4.1-flash"})
        self.assertTrue(aux["ok"], aux)
        # REMOVED control: the compression assignment is gone (compaction owns the aux task) and
        # must now be refused rather than silently accepted.
        self.assertFalse(agg.apply_setting("compression_model",
                                           {"provider": "commandcode",
                                            "model": "deepseek/deepseek-v4.1-flash"}).get("ok"))

        raw = yaml.safe_load(cfg.read_text(encoding="utf-8"))
        block = raw["delegation"]["backends"]["orchestrate"]
        # `alias_assignment` still writes BOTH legacy role maps in step, as it always did.
        self.assertEqual(block["role_default_aliases"]["thinker"], "beam")
        self.assertEqual(block["offline_role_aliases"]["thinker"], "beam")
        # `offline_role_aliases` still sets just the offline hop (and leaves the online one alone).
        self.assertEqual(block["offline_role_aliases"]["coder"], "flint")
        # The provider/model intent still lands in the TOP-LEVEL `auxiliary.<task>` block the host
        # actually routes from — not inside the orchestrate block. `auxiliary.compression` is not
        # written here any more: only the compaction task is edited through `aux_route`.
        self.assertEqual(raw["auxiliary"]["approval"],
                         {"provider": "commandcode", "model": "deepseek/deepseek-v4.1-flash"})
        # And a legacy write must not invent a chain: an older caller's config stays legacy-shaped,
        # or the two halves would disagree about which shape is authoritative.
        self.assertFalse(block.get("role_chain"))
        self.assertFalse(block.get("aux_chain"))

    def test_role_and_model_edits_preserve_every_top_level_key(self) -> None:
        """A write may not drop unrelated config. A whole-file dump once lost 22 top-level keys."""
        import yaml
        agg = self._agg()
        cfg = self._writable_config()
        before = yaml.safe_load(cfg.read_text(encoding="utf-8"))
        agg.apply_setting("alias_assignment", {"thinker": "deepseek"})
        agg.apply_setting("alias_model", {"flint": "recursive/other:free"})
        after = yaml.safe_load(cfg.read_text(encoding="utf-8"))
        self.assertEqual(set(before), set(after))
        self.assertEqual(len(before), len(after))

    def test_every_option_carries_its_own_colours(self) -> None:
        """A native <option> popup is painted by the OS, not by the <select>.

        Styling the select with a transparent background left the popup on the system light theme:
        a white menu with our light option text, which is unreadable. `color-scheme: dark` on the
        control plus an explicit background/colour per option is the only thing that reaches the
        popup. This asserts every one of them, because the defect is invisible until you open it.
        """
        import re
        text = (PLUGIN_ROOT / "desktop" / "plugin.js").read_text(encoding="utf-8", errors="replace")
        options = re.findall(r"jsx\('option',\s*\{([^}]*)\}", text)
        self.assertGreater(len(options), 0, "no options found — the regex has drifted")
        for body in options:
            self.assertIn("style: optionStyle", body,
                          f"an <option> has no explicit colour: {body[:80]}")
        selects = re.findall(r"jsx\('select',\s*\{(.*?)\n\s{20,}\}\)", text, re.S)
        self.assertGreater(len(selects), 0)
        for body in selects:
            self.assertIn("selectStyle", body, "a <select> does not use the dark select style")
        self.assertIn("colorScheme: 'dark'", text,
                      "without color-scheme the OS paints a light popup under light text")

    def test_renaming_a_alias_cascades_to_every_reference(self) -> None:
        """A rename must move every key that names the alias, or it silently misroutes.

        `flint` is referenced by the cap table, the overflow target, both role maps and the
        escalation ladder. Renaming only the alias left all of them pointing at a name that no
        longer exists — the health check then reports a dangling escalation target, and a role
        routes to an alias that cannot be resolved.
        """
        import yaml
        agg = self._agg()
        cfg = self.tmp / "config.yaml"
        cfg.write_text(
            "model:\n  default: x\n"
            "delegation:\n  backends:\n    orchestrate:\n"
            "      default_alias: qwen4\n"
            "      free_alias_cap_overflow: deepseek\n"
            "      free_alias_monthly_cap:\n        flint: 1000\n"
            "      telemetry:\n        escalation_ladder:\n"
            "        - qwen4\n        - flint\n        - deepseek\n"
            "      role_default_aliases:\n        coder: qwen4\n"
            "      offline_role_aliases:\n        coder: flint\n        scout: flint\n"
            "      aliases:\n"
            "      - name: qwen4\n        model: qwen4-35b-a3b-512k\n"
            "        provider: custom:basalt\n"
            "      - name: flint\n        model: recursive/flint-v1.1:free\n"
            "        provider: commandcode\n"
            "      - name: deepseek\n        model: deepseek/deepseek-v4.1-flash\n"
            "        provider: commandcode\n",
            encoding="utf-8",
        )
        before = yaml.safe_load(cfg.read_text(encoding="utf-8"))
        out = agg.apply_setting("alias_rename", {"flint": "fast-local"})
        self.assertTrue(out["ok"], out)

        after = yaml.safe_load(cfg.read_text(encoding="utf-8"))
        block = after["delegation"]["backends"]["orchestrate"]
        self.assertEqual([t["name"] for t in block["aliases"]],
                         ["qwen4", "fast-local", "deepseek"])
        self.assertIn("fast-local", block["free_alias_monthly_cap"])
        self.assertNotIn("flint", block["free_alias_monthly_cap"])
        self.assertEqual(block["offline_role_aliases"]["coder"], "fast-local")
        self.assertEqual(block["offline_role_aliases"]["scout"], "fast-local")
        self.assertEqual(block["telemetry"]["escalation_ladder"],
                         ["qwen4", "fast-local", "deepseek"])
        # And nothing else in the file may change shape.
        self.assertEqual(set(before), set(after))

        self.assertFalse(agg.apply_setting("alias_rename", {"beam": "deepseek"})["ok"],
                         "renaming onto an existing name must be refused")
        self.assertFalse(agg.apply_setting("alias_rename", {"ghost": "x"})["ok"])

    def test_pricing_loads_without_sys_path(self) -> None:
        """The dashboard loads _aggregate by FILE PATH, so `import pricing` fails in the app.

        This works under pytest — which puts the dashboard directory on sys.path — and fails in the
        host, which produced "Cost unavailable — ModuleNotFoundError: No module named 'pricing'".
        The sibling must be loaded by location so the result cannot depend on the caller.
        """
        import importlib.util as ilu
        import sys

        saved = list(sys.path)
        try:
            sys.path[:] = [p for p in sys.path if "orchestrate" not in p]
            for mod in ("_aggregate", "pricing"):
                sys.modules.pop(mod, None)
            spec = ilu.spec_from_file_location(
                "agg_no_path", PLUGIN_ROOT / "dashboard" / "_aggregate.py")
            assert spec and spec.loader
            m = ilu.module_from_spec(spec)
            spec.loader.exec_module(m)
            mod = m._load_sibling_module("pricing")
            self.assertTrue(hasattr(mod, "summarise"),
                            "the sibling must expose summarise after a path load")
        finally:
            sys.path[:] = saved
            for mod in ("_aggregate", "pricing"):
                sys.modules.pop(mod, None)

    def test_no_dispatch_share_can_exceed_one_hundred_percent(self) -> None:
        """A percentage over 100 is a denominator bug, and it was on screen as "sol · 133.3%".

        `dispatches_by_alias` includes sol's gate calls, but the chart divided every row by
        `dispatches_total`, which excludes them. Sol's bar ran wider than the chart on the one panel
        whose entire claim is that its numbers can be trusted. Aliases divide by routed dispatches;
        sol divides by all model work.
        """
        agg = self._agg()
        o = agg.overview(basalt_online=False)["overview"]
        model_work = o["model_work_total"]
        total = o["dispatches_total"]
        by_alias = o["dispatches_by_alias"]
        self.assertGreater(model_work, 0)
        # The invariant the UI now relies on: every row has a denominator it fits inside.
        for alias, n in by_alias.items():
            denom = model_work if alias == "sol" else total
            if denom:
                self.assertLessEqual(n / denom, 1.0 + 1e-9,
                                     f"{alias} share exceeds 100% ({n}/{denom})")
        # And sol must actually be in the chart, or the guard above is vacuous.
        self.assertIn("sol", by_alias)

    def test_free_share_counts_plan_work_from_gate_calls(self) -> None:
        """plan=0 while gate calls exist is the defect, so assert it cannot regress.

        Sol never emits a `route` event, so a dispatch-only sum reports zero plan work. The panel
        showed "8 free · 7 metered · 0 plan" with 20 gate calls in the ledger.
        """
        agg = self._agg()
        o = agg.overview(basalt_online=False)["overview"]
        self.assertEqual(o["plan_dispatches"], o.get("judge_calls_total", 0),
                         "plan work must be the judge's gate calls")
        self.assertGreater(o["plan_dispatches"], 0,
                           "the fixture has a gate event, so plan work cannot be zero")
        # The share must include it: dividing by dispatches alone inflated the free percentage.
        self.assertEqual(o["model_work_total"],
                         o["free_dispatches"] + o["metered_dispatches"] + o["plan_dispatches"])
        self.assertLess(o["free_share_pct"], 100.0)

    def test_every_editable_setting_has_a_control_in_the_ui(self) -> None:
        """An editable key with no control is a feature that does not exist.

        `alias_rename` was implemented, tested and shipped on the backend while the Alias ladder still
        rendered the name as a read-only pill — so the capability was invisible. The same had
        happened to `free_alias_cap_overflow`, which decides whether a capped free alias refuses work
        or spills to a paid model. Both were reachable only by hand-editing YAML.

        This asserts the advertised editable surface and the UI agree, so a key cannot be added to
        one without the other.
        """
        import importlib.util as ilu
        import re

        agg_path = PLUGIN_ROOT / "dashboard" / "_aggregate.py"
        spec = ilu.spec_from_file_location("agg_editable", agg_path)
        assert spec and spec.loader
        mod = ilu.module_from_spec(spec)
        spec.loader.exec_module(mod)

        ui = (PLUGIN_ROOT / "desktop" / "plugin.js").read_text(encoding="utf-8", errors="replace")
        # A bare substring match is too weak: the key also appears in `disabled ===` comparisons, so
        # a key whose save button had been rewired away still "matched". Require the literal first
        # argument of a save() call, which is the only thing that actually invokes the write path.
        # Two legitimate control shapes: a literal `save('key', ...)` call, and a data-driven row
        # that passes the key as a variable from a table like ['telemetry.cache_ttl_seconds', ...].
        # Accepting only the first form rejected every table-driven control — the keys were wired
        # and saveable, the test just could not see them.
        invoked = set(re.findall(r"save\(\s*'([^']+)'", ui))
        # Only the ['key', 'label', ...] rows of an edit-table count. An earlier, looser pattern also
        # matched unrelated array literals, so deleting a real control still passed — the guard has
        # to see the control itself, not any coincidental key mention.
        tabulated = set()
        for m in re.finditer(r"\[\s*'([a-z_]+(?:\.[a-z_]+)*)'\s*,\s*'([^']+)'", ui):
            key, label = m.group(1), m.group(2)
            # A control row is followed by its current value and numeric bounds.
            tail = ui[m.end():m.end() + 90]
            if re.match(r"\s*,\s*[\w.\[\]]+\s*,", tail):
                tabulated.add(key)
        invoked |= tabulated
        # The routing contract, half one: the operator can change ROLE routing and AUX routing from
        # this page. The reworked page writes the two CHAIN intents (`role_chain`, `aux_chain`); the
        # legacy `alias_assignment` / `offline_role_aliases` / `aux_route` intents stay writable on
        # the backend for older callers (the other half of the contract, pinned by
        # test_the_writer_still_accepts_every_legacy_intent) but must NOT get a second control here:
        # one routing decision already has one control, and the duplicate pill that used to sit on
        # this row was exactly that redundancy. So a legacy key counts as covered only when the
        # chain intent that replaced it is actually saved by the UI — if the chain control is ever
        # rewired away, the legacy key goes missing again and this fails.
        # The four-dropdown grid hands its intent to `routeEntry` instead of a literal save(), so
        # count the intent the helper is HANDED. A control is a call that can fire, not a mention.
        for m in re.finditer(r"routeEntry\(\s*'(?:role|aux)'[\s\S]{0,200}?'((?:role|aux)_chain)'", ui):
            invoked.add(m.group(1))
        # Scalar controls render through the row helpers, so the KEY is the first argument of the
        # helper rather than the first argument of a literal save(). These rows all call save().
        for m in re.finditer(
                r"(?:numberRow|selectRow|textRow|listRow|boolRow|patternRow)"
                r"\(\s*'([a-z_]+(?:\.[a-z_]+)*)'", ui):
            invoked.add(m.group(1))
        superseded_by = {
            "alias_assignment": "role_chain",
            "offline_role_aliases": "role_chain",
            "aux_route": "aux_chain",
        }
        for legacy, replacement in superseded_by.items():
            self.assertIn(legacy, mod.SETTINGS_WRITE_INTENT["editable"],
                          f"{legacy} stopped being advertised as writable")
            self.assertIn(replacement, invoked,
                          f"the UI no longer saves {replacement}, so {legacy} has no control at all")
            invoked.add(legacy)
        # Keys editable on the backend whose control lives ELSEWHERE: the free-alias cap is owned by
        # the Budget view, and `alias_single_shot` is a per-entry capability toggle the Config page
        # must render in the alias table (backend intent + payload are exposed here; the page is
        # rendered by desktop/plugin.js). Requiring it here would force a duplicate control.
        budget_owned = {"free_alias_monthly_cap", "alias_single_shot"}
        missing = [k for k in mod.SETTINGS_WRITE_INTENT["editable"]
                   if k not in invoked and k not in budget_owned]
        self.assertEqual(missing, [], f"editable but never saved by the UI: {missing}")

    def test_alias_name_is_an_input_not_a_label(self) -> None:
        """The rename control must actually be an editable field in the alias table.

        A read-only pill for the alias name is exactly what shipped while `alias_rename` existed on
        the backend. Counting inputs is not enough — it must read the alias name and offer to save it.
        """
        from pathlib import Path as _P
        ui = (PLUGIN_ROOT / "desktop" / "plugin.js").read_text(encoding="utf-8", errors="replace")
        self.assertIn("name:${t.name}", ui, "no per-alias name draft key")
        self.assertIn("'alias_rename'", ui, "the rename action is not wired to the UI")
        # The old read-only rendering must be gone.
        self.assertNotIn(
            "children: jsx('span', { style: S.pill(C.muted), children: t.name })",
            ui,
            "the alias name is still a read-only pill",
        )

    # ------------------------------------------- qwen4 / swift exclusivity ("no more parallelism")

    def test_qwen4_and_swift_are_never_dispatched_together(self) -> None:
        """The rig holds ONE Basalt profile at a time; asking for the other model FAILS.

        Measured on this host: with swift resident, a qwen4 request returned
        HTTP 500 "the KV pool has no room for this prompt (no running slot to preempt)" after 21s.
        So a batch containing both cannot run to completion, and neither may a retry bounce from one
        to the other.

        Flint is the exception the user relies on: it is a DIFFERENT provider and may run in
        parallel with qwen4 freely.
        """
        from orchestrate.settings import exclusive_conflicts

        # A conflict is an unordered pair; set iteration order is not part of the contract.
        pairs = [frozenset(p) for p in exclusive_conflicts(["qwen4", "swift"])]
        self.assertEqual(pairs, [frozenset({"qwen4", "swift"})])
        self.assertEqual(exclusive_conflicts(["flint", "qwen4"]), [],
                         "flint is a different provider and may run alongside qwen4")
        self.assertEqual(exclusive_conflicts(["flint", "beam"]), [])
        self.assertEqual(exclusive_conflicts(["qwen4", "qwen4"]), [],
                         "the same profile repeated is not a conflict")
        # Pre-rename names must be recognised as the same pair, or a stale config silently violates
        # the rule.
        self.assertEqual([frozenset(p) for p in exclusive_conflicts(["qwen4", "swift"])],
                         [frozenset({"qwen4", "swift"})])

    def test_escalation_never_moves_a_failed_local_task_to_its_exclusive_sibling(self) -> None:
        """A qwen4 failure must climb to a DIFFERENT PROVIDER, not to swift.

        Escalating onto the sibling would ask the busy rig for the other model, which is a
        guaranteed KV-pool 500 — the retry cannot succeed by construction.
        """
        from orchestrate.settings import BASALT_SIBLING_ALIASES, canonical_alias

        self.assertEqual(BASALT_SIBLING_ALIASES["qwen4"], frozenset({"swift"}))
        self.assertEqual(BASALT_SIBLING_ALIASES["swift"], frozenset({"qwen4"}))
        self.assertEqual(canonical_alias("qwen4x4"), "qwen4")
        self.assertEqual(canonical_alias("swiftx1"), "swift")
        self.assertEqual(canonical_alias("flint"), "flint")

    def test_retired_aliases_are_banned_by_whole_name_not_substring(self) -> None:
        """`-np4` also matches the legitimate `qwen4-35b-a3b-256k`.

        A substring ban on "np>=1" disabled the alias actually in use while claiming to protect it.
        The ban must match whole alias names.
        """
        agg = self._agg()

        def check(aliases):
            health = agg._health({"aliases": aliases}, {}, {}, {})
            return next(c for c in health["checks"] if c["id"] == "no_banned_local_profiles")

        banned = check([{"name": "x", "model": "swift15-iq3_xxs-np8-65k",
                         "provider": "custom:basalt"}])
        self.assertFalse(banned["ok"])
        # The model we actually run contains "-np4" and must PASS.
        legit = check([{"name": "qwen4", "model": "qwen4-35b-a3b-512k",
                        "provider": "custom:basalt"}])
        self.assertTrue(legit["ok"], "the np4-512k profile is the one in use and must not be banned")

    def test_capacity_reports_the_ceiling_not_the_sum(self) -> None:
        """Two Basalt aliases are alternatives; advertising their slot SUM invents capacity.

        4 + 1 = 5 was printed earlier and is physically impossible with one resident profile. The
        ceiling is 4.
        """
        agg = self._agg()
        settings = {
            "max_parallel_subagents": 12,
            "aliases": [
                {"name": "qwen4", "provider": "custom:basalt", "channels": 4},
                {"name": "swift", "provider": "custom:basalt", "channels": 1},
            ],
        }
        cap = agg._capacity_view(settings)
        self.assertTrue(cap["local_exclusive"])
        self.assertEqual(cap["local_ceiling"], 4)
        self.assertEqual(cap["local_slots"], 4, "the sum (5) is not available capacity")
        self.assertNotEqual(cap["local_slots"], 5)

    def test_a_vision_reroute_is_not_a_routing_mismatch(self) -> None:
        """A guarded reroute must not flag the role that was protected.

        `coder` showed amber because 3 of its 5 events were vision reroutes: an image task was sent
        to a text-only alias and moved to a capable one. That is the guard working. The verdict now
        reads the DELIBERATE alias, and the reroutes are reported separately.
        """
        agg = self._agg()
        # The fixture has a flint row with basalt_offline_reroute and a vision-rerouted one is added
        # here, so both guard paths are covered.
        with (self.data / "ledger.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "event": "route", "ts": "2026-12-05T12:00:00Z", "alias": "deepseek",
                "requested_alias": "qwen4", "agent_role": "coder", "label": "deepseek:coder",
                "vision_required": True, "vision_rerouted": True,
                "model": "deepseek/deepseek-v4.1-flash",
            }) + "\n")
        roles = {r["role"]: r for r in agg.overview(basalt_online=False)["roles"]}
        coder = roles["coder"]
        self.assertGreaterEqual(coder.get("vision_reroutes", 0), 1)
        # A vision reroute must never BECOME the role's deliberate alias — that is the whole point.
        self.assertNotEqual(coder.get("deliberate_alias"), "deepseek",
                            "a vision reroute must not become the role's deliberate alias")

        # Now give coder one DELIBERATE qwen4 dispatch. With a genuine qwen4 was its intent, the
        # verdict must be OK even though the reroute is still the most recent event — because the
        # guard move is excluded from the verdict, not merely outvoted.
        with (self.data / "ledger.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "event": "route", "ts": "2026-12-05T12:05:00Z", "alias": "qwen4",
                "agent_role": "coder", "label": "qwen4:coder", "model": "qwen4-35b-a3b-512k",
            }) + chr(10))
        # Basalt ONLINE: the intent is the online map (coder -> qwen4), which is the state the
        # deliberate qwen4 dispatch was made under.
        coder = {r["role"]: r for r in agg.overview(basalt_online=True)["roles"]}["coder"]
        self.assertEqual(coder.get("deliberate_alias"), "qwen4")
        self.assertEqual(coder.get("intended_alias"), "qwen4")
        self.assertTrue(coder.get("matches_intended"),
                        "the guarded reroute must not colour a role whose deliberate route is right")

    def test_reasoning_tokens_are_billed_on_top_of_output(self) -> None:
        """A call's price must include its reasoning tokens.

        The probe sends max_tokens=4096 and this ledger's `out + reasoning` never exceeds 4096 while
        `out` alone often sits well under it — the cap bounds their SUM, so reasoning is additional
        to `out`, not contained in it. Pricing `out` alone missed 2.3M tokens, about 18% of a
        month's spend, and the panel read ~2 points low against the provider.
        """
        from datetime import datetime, timezone
        p = self._pricing()
        when = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)  # off-peak, weekday
        model = "deepseek/deepseek-v4.1-flash"
        without = p.call_cost(model, 0, 0, 1_000_000, when=when, member=False)
        with_reasoning = p.call_cost(model, 0, 0, 1_000_000, when=when, member=False,
                                     reasoning=1_000_000)
        self.assertAlmostEqual(without, 0.60, places=6)
        self.assertAlmostEqual(with_reasoning, 1.20, places=6,
                               msg="reasoning adds to output at the output rate")

    def test_the_reasoning_convention_is_a_declared_flag_not_a_guess(self) -> None:
        """The ledger CANNOT prove whether reasoning sits inside `out`, so say so and allow a flip.

        Every row here has reasoning <= out, which is consistent with BOTH conventions: it holds if
        reasoning is billed separately (reasoning is a subset of what was generated) and if it is
        already inside completion tokens. There is no visible output cap to separate them, so an
        earlier version's "the 4096 cap bounds their sum" was not evidence — the cap varies.

        The convention baked into the default is therefore a DECLARED assumption, chosen because it
        reconciles with the provider's Usage page, and it is flippable per call.
        """
        from datetime import datetime, timezone
        p = self._pricing()
        when = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
        model = "deepseek/deepseek-v4.1-flash"

        separate = p.call_cost(model, 0, 0, 1_000_000, when=when, member=False, reasoning=1_000_000)
        included = p.call_cost(model, 0, 0, 1_000_000, when=when, member=False, reasoning=1_000_000,
                               reasoning_in_output=True)
        self.assertAlmostEqual(separate, 1.20, places=6)
        self.assertAlmostEqual(included, 0.60, places=6,
                               msg="with reasoning_in_output the extra tokens cost nothing")
        self.assertFalse(p.REASONING_IN_OUTPUT,
                         "the shipped default treats reasoning as additional to out")

    def test_ledger_cannot_distinguish_the_reasoning_convention(self) -> None:
        """Guard the reasoning behind the flag: if the data ever DOES decide it, revisit the note.

        `reasoning > out` in a row would prove reasoning is outside completion tokens. Its absence
        proves nothing, which is exactly why the code does not claim it does.
        """
        import json as _json
        from pathlib import Path as _P

        ledger = _P("C:/Users/rbf70/AppData/Local/hermes/plugin-data/orchestrate/telemetry.jsonl")
        if not ledger.exists():
            self.skipTest("no live telemetry on this host")
        pairs = []
        with ledger.open(encoding="utf-8") as fh:
            for line in fh:
                try:
                    r = _json.loads(line)
                except ValueError:
                    continue
                if str(r.get("type")) == "api_call" and str(r.get("model", "")).startswith("deepseek/"):
                    o, rea = int(r.get("out") or 0), int(r.get("reasoning") or 0)
                    if rea and o:
                        pairs.append((o, rea))
        over = [1 for o, rea in pairs if rea > o]
        # CHECK THE COUNTEREXAMPLE FIRST. Skipping on a small sample before looking for `reasoning > out`
        # meant a SMALL sample containing real evidence was skipped, so the test could never fail on the
        # very data it exists to detect — the skip would have silently retired the check.
        if over:
            self.fail("reasoning now EXCEEDS out in "
                      f"{len(over)} row(s) — that would prove reasoning is billed outside "
                      "completion tokens; update pricing.REASONING_IN_OUTPUT to False and say so")
        if len(pairs) <= 100:
            # Only NOW is the sample size relevant: the claim under test is the ABSENCE of a violation,
            # and absence is weak evidence on ten rows. The sample size is HOST data, not a property of
            # this code — asserting a row count red-flagged a quiet host instead of a pricing bug.
            self.skipTest(f"only {len(pairs)} comparable deepseek row(s) on this host and no "
                          f"reasoning>out counterexample among them; absence needs a real sample")

    def test_routes_lists_current_routes_only(self) -> None:
        """A superseded model is dropped; the ALIAS still appears, at zero.

        Routes answers "where can work go now". A row for a model the alias no longer serves
        describes a route that does not exist, and sitting it beside the live one invites reading
        retired traffic as present capability. The alias must still be listed — otherwise a repointed
        alias vanishes until its first call, which is what made a correct config look broken.
        """
        agg = self._agg()
        settings = {
            "aliases": [
                {"name": "qwen4", "model": "qwen4-35b-a3b-512k", "provider": "custom:basalt"},
                {"name": "flint", "model": "recursive/flint-v1.1:free", "provider": "commandcode"},
            ],
        }
        ledger = [
            {"event": "route", "ts": 1000.0, "alias": "qwen4",
             "model": "qwen4-35b-a3b-512k", "label": "qwen4:scout"},
            # Superseded model, same alias: must NOT appear as its own row.
            {"event": "route", "ts": 1100.0, "alias": "qwen4",
             "model": "qwen4-35b-a3b-np4-512k", "label": "qwen4x4:scout"},
            # An alias the config no longer declares must also be gone.
            {"event": "route", "ts": 1200.0, "alias": "gone", "model": "old-model",
             "label": "gone:scout"},
        ]
        rows = {(r["alias"], r["model"]): r for r in agg._route_rows(ledger, settings)}

        self.assertEqual(rows[("qwen4", "qwen4-35b-a3b-512k")]["dispatches"], 1)
        self.assertNotIn(("qwen4", "qwen4-35b-a3b-np4-512k"), rows,
                         "a superseded model must not have its own row")
        self.assertFalse([k for k in rows if k[0] == "gone"])

        # With NO traffic at all, both configured aliases are still listed at zero.
        empty = {(r["alias"], r["model"]): r for r in agg._route_rows([], settings)}
        for name, model in (("qwen4", "qwen4-35b-a3b-512k"),
                            ("flint", "recursive/flint-v1.1:free")):
            self.assertIn((name, model), empty)
            self.assertEqual(empty[(name, model)]["dispatches"], 0)
            self.assertIs(empty[(name, model)]["has_traffic"], False)

    def test_budget_period_keys_match_the_keys_store_writes(self) -> None:
        """Reader and writer must agree on day and week keys, or the counters are silently zero.

        store.py keys weeks with datetime.isocalendar() (ISO). _budget_view recomputed it by hand as
        %Y-W%W, which counts from the first Monday and was a full week off for all of December 2026:
        it looked up 2026-W48 while 2026-W49 was stored. `sol_week` reported 0 while sol_total
        reported 13 — reading as "no usage this week" instead of as a bug.

        Pinned to a fixed timestamp: comparing the two formats against *today's* date makes the test
        fail on days when the formats happen to agree.
        """
        import datetime as dt_mod

        agg = self._agg()
        root = str(Path(__file__).resolve().parent.parent)
        if root not in sys.path:
            sys.path.insert(0, root)
        from orchestrate.store import _day_key, _week_key

        # 2026-12-06 is ISO week 49 but %W week 48 — the exact disagreement that hid the bug.
        when = dt_mod.datetime(2026, 12, 6, 12, 0, tzinfo=dt_mod.timezone.utc).timestamp()
        self.assertEqual(agg._budget_week_key(when), _week_key(dt_mod.datetime(
            2026, 12, 6, 12, 0, tzinfo=dt_mod.timezone.utc)))
        self.assertEqual(agg._budget_week_key(when), "2026-W49")
        self.assertEqual(agg._budget_day_key(when), "2026-12-06")

        # Non-vacuity on that fixed date: the buggy format really did differ.
        self.assertEqual(dt_mod.datetime.fromtimestamp(when, dt_mod.timezone.utc)
                         .strftime("%Y-W%W"), "2026-W48")

    def test_budget_view_reads_the_weekly_sol_count_under_the_stored_key(self) -> None:
        """The key is only worth fixing if the view actually finds the stored number.

        Seeding the weekly record under the key store.py writes proves the lookup end to end, rather
        than just proving two helper functions return the same string.
        """
        import datetime as dt_mod

        agg = self._agg()
        # The view looks the week up under the CURRENT week key (that is what the store writes when
        # usage happens), so seed under today's real ISO key — computed here with stdlib
        # `isocalendar()`, independently of the code under test, so a broken key cannot agree with
        # itself and pass.
        #
        # The 2026-12-06 literal is kept as a SEPARATE, time-independent pin below: that date is
        # 2026-W49 by ISO and 2026-W48 by %W, which is precisely the disagreement that made
        # `sol_week` read 0 for all of December.
        _iso = dt_mod.datetime.now().isocalendar()
        today_key = f"{_iso[0]}-W{_iso[1]:02d}"
        _pinned_epoch = 1796481600.0          # 2026-12-06T12:00:00Z
        self.assertEqual(agg._budget_week_key(_pinned_epoch), "2026-W49",
                         "the week key must be ISO (W49), not %W (W48)")

        budget = {
            "daily": {agg._budget_day_key(): 0},
            "weekly": {today_key: 13},
            "total": 13, "alias_requests": {}, "alias_requests_month": {},
        }
        view = agg._budget_view(budget, {"aliases": [], "billing_reset_day": 4}, [])
        self.assertEqual(view["sol_week"], 13,
                         f"the view must find the count stored under the ISO week key ({today_key})")
        self.assertEqual(view["sol_total"], 13)

    def test_a_sol_stop_records_why_it_stopped(self) -> None:
        """The ledger must keep the verdict's reason, or "stop" is a dead end.

        The gate recorded verdict/fingerprint/model and nothing else, so a stop reached the panel as
        a red badge with no explanation and the only way to learn the objection was to pay for
        another judge call. The findings are the whole value of the call.
        """
        agg = self._agg()
        ledger = [
            {"ts": "2026-12-06T09:00:00Z", "event": "gate", "gate": "judge_check",
             "verdict": "stop", "judge_alias": "sol", "model": "gpt-6.2-sol",
             "blocking_reason": "the fix is not portable to Windows",
             "findings": [{"severity": "A", "file": "dashboard/_aggregate.py",
                           "issue": "%G-W%V can raise ValueError", "fix": "use isocalendar()"}]},
        ]
        row = agg._sol_route_row(ledger)
        self.assertIsNotNone(row)
        self.assertEqual(row["last_stop_reason"], "the fix is not portable to Windows")
        self.assertEqual(row["last_stop_at"], "2026-12-06T09:00:00Z")
        self.assertEqual(row["top_label"], "judge — stop:1")

        # Falls back to the findings when there is no blocking_reason, and to nothing when there was
        # no stop at all — an empty string, never a stale reason from an older run.
        del ledger[0]["blocking_reason"]
        fallback = agg._sol_route_row(ledger)
        self.assertIn("%G-W%V can raise ValueError", fallback["last_stop_reason"])

        run_only = [dict(ledger[0], verdict="run")]
        self.assertEqual(agg._sol_route_row(run_only)["last_stop_reason"], "")

    def test_stop_limit_counts_one_change_not_the_conversation(self) -> None:
        """The banner promised "on this change"; the counter was the conversation's lifetime.

        It only reset on a release verdict, so after eleven unrelated stops in one long session
        every later verdict looked like it was thrashing a single change, and the count could never
        fall however much honest editing was done. Calls the REAL function gates.py uses.
        """
        root = str(Path(__file__).resolve().parent.parent)
        if root not in sys.path:
            sys.path.insert(0, root)
        from orchestrate.gates import next_stop_count

        conv = {"stop_count_by_change": {}, "release_fingerprint": ""}
        n1, conv["stop_count_by_change"] = next_stop_count(conv, "aaa")
        n2, conv["stop_count_by_change"] = next_stop_count(conv, "aaa")
        self.assertEqual((n1, n2), (1, 2), "the same change accumulates")

        # Editing a file changes the fingerprint: the count must start over.
        n3, conv["stop_count_by_change"] = next_stop_count(conv, "bbb")
        self.assertEqual(n3, 1, "a new change starts a fresh count")
        self.assertEqual(conv["stop_count_by_change"].get("aaa"), 2,
                         "the previous change keeps its own count")

        # A legacy conversation with no map must not crash or inherit a lifetime count.
        legacy = {"stop_count": 11, "release_fingerprint": None}
        n4, counts = next_stop_count(legacy, "ccc")
        self.assertEqual(n4, 1, "an existing lifetime counter must not leak into a new change")
        self.assertEqual(counts, {"ccc": 1})

    def test_every_alias_name_in_the_ledger_can_escalate(self) -> None:
        """An alias that appears in history but cannot escalate is a silent dead end.

        The ledger carries `local` (6 dispatches) and `deep` (1) from before the alias split. Without
        a legacy alias they were neither rungs nor roles, so next_alias() returned None and a FAILING
        task on those names was never retried anywhere — it just stopped. Anything escaper can see
        as a starting point must be able to move.
        """
        root = str(Path(__file__).resolve().parent.parent)
        if root not in sys.path:
            sys.path.insert(0, root)
        from orchestrate.settings import canonical_alias
        from orchestrate.telemetry.config import TelemetryConfig
        from orchestrate.telemetry.escalation import TaskEscalationTracker

        cfg = TelemetryConfig()
        tracker = TaskEscalationTracker(cfg, None)
        top = cfg.escalation_ladder[-1]

        for name in ("qwen4x4", "swiftx1", "local"):
            self.assertNotEqual(canonical_alias(name), name,
                                f"{name} is a pre-rename alias and must resolve")
            self.assertIsNotNone(tracker.next_alias(name),
                                 f"{name} must escalate, not dead-end")

        # Reaching the TOP of the ladder legitimately returns None: there is nowhere above.
        self.assertIsNone(tracker.next_alias(top))
        self.assertEqual(tracker.next_alias("beam"), "deepseek")
        # An unknown name refuses rather than guessing a rung.
        self.assertIsNone(tracker.next_alias("bogus"))

    def test_push_gate_cannot_be_bypassed_with_git_options_before_push(self) -> None:
        """`git --git-dir=.git push --all` was AUTHORIZED, with no flag inspection at all.

        The parser stripped only the DETACHED form (`--git-dir x`, two tokens). The ATTACHED form
        (`--git-dir=.git`) stayed in `rest`, so `rest[0] == "push"` never matched, the segment was
        skipped as "not a push", and every unsafe form rode through behind it. Multi-status hosts and
        `git --no-pager` are the same shape.
        """
        root = str(Path(__file__).resolve().parent.parent)
        if root not in sys.path:
            sys.path.insert(0, root)
        from orchestrate.rules import push_authorization_problem

        # Must be a REAL repo: the gate resolves the branch to a SHA, so a fake path is refused for
        # the right reason but proves nothing about the flag parsing under test.
        repo = str(Path(__file__).resolve().parent.parent)
        sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True,
                             text=True).stdout.strip()
        unsafe = [
            "git --git-dir=.git push --all",
            "git --git-dir .git push --all",
            "git --work-tree=. push --all",
            "git --git-dir=.git --work-tree=. push --all",
            "git --no-pager push --all",
            "git --exec-path=/usr/lib/git push --all",
            "git -C . push --all",
            "git -c user.name=x push --all",
            "git push -fu origin main",
            "git push origin +main",
            "git push --force-with-lease",
            "git push --mirror",
            "git push origin main && git push --all",
        ]
        for cmd in unsafe:
            self.assertIsNotNone(
                push_authorization_problem(cmd, repo, sha),
                f"UNSAFE push was authorized: {cmd}",
            )

        # And the legitimate forms must still pass, or the gate is merely broken rather than safe.
        for cmd in ("git push origin main", "git --git-dir=.git push origin main",
                    "git -C . push origin main"):
            self.assertIsNone(push_authorization_problem(cmd, repo, sha),
                              f"legitimate push was refused: {cmd}")

    def test_free_alias_usage_is_counted_in_api_requests_not_dispatches(self) -> None:
        """The cap is 1000 REQUESTS a month; counting dispatches under-reports by an order of magnitude.

        reserve_alias_slot() increments once per dispatch, so 8 flint dispatches recorded 8 while the
        provider charged 243 for those same children — a child that greps, reads and retries issues a
        request per tool turn. The alias therefore looked 1% used while it was 24% spent, and would
        have been refused mid-run with no warning. Telemetry has one row per actual call.
        """
        agg = self._agg()
        settings = {"aliases": [
            {"name": "flint", "model": "recursive/flint-v1.1:free", "provider": "commandcode"},
        ], "free_alias_monthly_cap": {"flint": 1000}, "billing_reset_day": 4}

        # 40 API requests on the current model, one dispatch, nothing in the reservation counter.
        rows = [{"ts": "2026-12-06T10:00:00Z", "model": "recursive/flint-v1.1:free"}
                for _ in range(40)]
        with mock.patch.object(agg, "_tail_jsonl", return_value=rows),              mock.patch.object(agg, "_cycle_start", return_value=("2026-12-04", "2027-01-04")):
            budget = {"daily": {}, "weekly": {}, "total": 1, "alias_requests": {},
                      "alias_requests_month": {"2026-12": {"flint": 1}}}
            view = agg._budget_view(budget, settings, [])

        alias = next(t for t in view["aliases"] if t["alias"] == "flint")
        self.assertEqual(alias["api_requests"], 40)
        self.assertEqual(alias["dispatches"], 0)      # no route events in this ledger
        self.assertEqual(alias["used"], 40, "must report requests, not the 1 reservation")
        self.assertEqual(alias["counted_from"], "api_requests")

    def test_command_code_usage_is_read_from_the_provider_not_computed(self) -> None:
        """The card must show the provider's own figures.

        The local rate-card arithmetic produced $9.35 / 4488 calls while /v1/usage/summary reported
        $6.49 / 6582 for the same billing period. It cannot see work done outside this plugin and
        misprices peak/cache, so it is a floor at best — and a floor presented as a bill is worse
        than no number. The provider's value must win, untouched.
        """
        agg = self._agg()
        pricing = agg._load_sibling_module("pricing")

        summary = {
            "totalCount": 6582, "totalCost": 6.4852122594, "totalTokensIn": 1369631939,
            "totalTokensOut": 4872370, "periodStart": "2026-12-04T06:42:51.000Z",
            "periodBasis": "billing-period", "successRate": 100, "failedCount": 0,
        }
        shaped = pricing.summarise_from_provider(summary)
        self.assertEqual(shaped["source"], "provider")
        self.assertEqual(shaped["calls_month"], 6582)
        self.assertEqual(shaped["usd_month_list"], 6.4852, "must not be repriced or recomputed")
        self.assertEqual(shaped["tokens_in"], 1369631939)
        self.assertEqual(shaped["period_start"], "2026-12-04T06:42:51.000Z")

        # A response missing totalCost is not a usage summary; refuse rather than inventing zeros.
        self.assertIsNone(pricing.fetch_summary(api_key=""))
        self.assertIsNone(pricing.fetch_summary(api_key="k", api_base="http://127.0.0.1:9"))

    def test_flint_is_an_alternative_never_the_main_routing(self) -> None:
        """flint is a peer of qwen4, not a rung and not a default.

        Its cap is 1000 API REQUESTS a month and that counts every tool call a child makes, so
        treating flint as a normal target burned 243 of them on one audit batch Basalt would have
        done for free. It exists for two cases only: Basalt is offline, or light parallelism while
        Basalt holds its one resident slot.
        """
        root = str(Path(__file__).resolve().parent.parent)
        if root not in sys.path:
            sys.path.insert(0, root)
        from orchestrate.settings import ROLE_DEFAULT_ALIASES, OFFLINE_ROLE_ALIASES
        from orchestrate.telemetry.config import TelemetryConfig
        from orchestrate.telemetry.escalation import TaskEscalationTracker

        cfg = TelemetryConfig()
        self.assertNotIn("flint", cfg.escalation_ladder,
                         "flint must not be a rung: a failed task should climb provider-side")
        self.assertNotIn("flint", set(ROLE_DEFAULT_ALIASES.values()),
                         "no role may default to flint; it is the OFFLINE alternative")

        tracker = TaskEscalationTracker(cfg, None)
        self.assertEqual(tracker.next_alias("flint"), "deepseek",
                         "a failed flint task must still be retried, in a LATER category")
        for local in ("qwen4", "swift"):
            self.assertNotEqual(tracker.next_alias(local), "flint",
                                f"a {local} failure must climb out of its own category, not to flint")

    def test_specialist_and_reviewer_fall_to_beam_not_flint(self) -> None:
        """Basalt going down must not downgrade the strongest roles to the weakest free alias.

        They are already on deepseek, so an offline fallback that lands them on flint is not a
        fallback — it is a quality cliff on exactly the work that needs the most reasoning.
        """
        root = str(Path(__file__).resolve().parent.parent)
        if root not in sys.path:
            sys.path.insert(0, root)
        from orchestrate.settings import OFFLINE_ROLE_ALIASES

        for role in ("specialist", "reviewer"):
            self.assertEqual(OFFLINE_ROLE_ALIASES.get(role), "beam",
                             f"{role} must fall to beam when Basalt is down, never flint")
        # thinker is already beam; scout/worker/coder are the Basalt-class roles that legitimately
        # fall to a free worker alias — solar (524k) in preference to flint (262k).
        self.assertEqual(OFFLINE_ROLE_ALIASES.get("thinker"), "beam")
        for role in ("scout", "worker", "coder"):
            self.assertEqual(OFFLINE_ROLE_ALIASES.get(role), "solar")

    def test_free_alias_taken_while_basalt_is_up_is_flagged(self) -> None:
        """Documents a rule, but the router should SAY when it sees it broken.

        After flint stopped being a default, the remaining way to overspend is choosing a free alias
        while the local rig is healthy. That is legitimate only for light parallelism, so it is
        tagged rather than blocked — but a silent tag is how 243 requests disappeared unnoticed.
        """
        root = str(Path(__file__).resolve().parent.parent)
        if root not in sys.path:
            sys.path.insert(0, root)
        from orchestrate.delegation import OrchestrateDelegationProvider

        # Drive the predicate directly: the route path needs a live probe and a real config, and
        # what is under test is the classification, not the plumbing around it.
        prov = OrchestrateDelegationProvider()
        alias = "flint"
        self.assertTrue(
            prov._avoidable_free_spend(
                alias="flint", requested_alias="qwen4", basalt_offline=False,
            ),
            "flint chosen for a qwen4 task while Basalt is up must be flagged",
        )
        # A Basalt-offline reroute is exactly why flint exists, so it is NOT avoidable spend.
        self.assertFalse(
            prov._avoidable_free_spend(
                alias="flint", requested_alias="qwen4", basalt_offline=True,
            ),
        )
        # Asking for flint explicitly is a deliberate choice about parallelism.
        self.assertFalse(
            prov._avoidable_free_spend(
                alias="flint", requested_alias="flint", basalt_offline=False,
            ),
        )
        # A paid alias is never "free spend".
        self.assertFalse(
            prov._avoidable_free_spend(
                alias="deepseek", requested_alias="qwen4", basalt_offline=False,
            ),
        )

    def test_a_retired_alias_resident_is_flagged_but_a_registered_one_is_not(self) -> None:
        """Registered is not resident, and the difference reconfigures the whole engine.

        Measured on this host: requesting the retired `swift15-iq3_xxs-np8-65k` re-provisions Basalt
        from 1 slot x 262,144 to 8 slots x 65,536, after which the live 262k profiles return HTTP 500
        "the KV pool has no room" until a request for one of them swaps it back. Flagging the whole
        REGISTRY would cry wolf on a healthy host — those aliases are the operator's to keep — so
        only the loaded profile counts.
        """
        agg = self._agg()
        settings = {"aliases": [], "escalation_ladder": ["qwen4"]}

        healthy = agg._health(settings, {}, [], {}, loaded_models=["qwen4-35b-a3b-512k"])
        check = next(c for c in healthy["checks"] if c["id"] == "no_banned_profile_resident")
        self.assertTrue(check["ok"], "a registered-but-not-loaded alias must not be flagged")

        poisoned = agg._health(
            settings, {}, [], {}, loaded_models=["swift15-iq3_xxs-np8-65k"],
        )
        check = next(c for c in poisoned["checks"] if c["id"] == "no_banned_profile_resident")
        self.assertFalse(check["ok"], "a RESIDENT retired profile must be flagged")
        self.assertIn("swift15-iq3_xxs-np8-65k", check["detail"])
        # It also has to say what to do, not merely that something is wrong.
        self.assertIn("swap", (check.get("fix") or "").lower())

        # No probe data at all is ADVISORY, not a failure — we genuinely cannot tell.
        unknown = agg._health(settings, {}, [], {}, loaded_models=None)
        check = next(c for c in unknown["checks"] if c["id"] == "no_banned_profile_resident")
        self.assertTrue(check.get("advisory"))

    def test_nested_shell_wrappers_do_not_switch_the_gate_off(self) -> None:
        """One `bash -c` layer was unwrapped; a second one hid the command completely.

        `sh -c 'bash -c "git push --all"'` was not recognised as a push at all, so the release gate
        never ran on it — adding a shell layer switched the entire control off. The gate is advisory
        against a cooperative agent, but it must at least see obvious nesting.
        """
        root = str(Path(__file__).resolve().parent.parent)
        if root not in sys.path:
            sys.path.insert(0, root)
        from orchestrate.rules import is_git_commit, is_git_push, push_authorization_problem
        from orchestrate.settings import SHELL_WRAPPER_PATTERN as W

        repo = str(Path(__file__).resolve().parent.parent)
        sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo,
                             capture_output=True, text=True).stdout.strip()

        commits = [
            "git commit -m x",
            "bash -c 'git commit -m x'",
            'bash -c \'bash -c "git commit -m x"\'',
            'sh -lc \'bash -ic "git commit -m x"\'',
        ]
        for cmd in commits:
            self.assertTrue(is_git_commit(cmd, W), f"commit went unrecognised: {cmd}")

        # Unsafe pushes must be refused however deeply wrapped.
        for cmd in ('zsh -lc "git push --all"',
                    'sh -c \'bash -c "git push --all"\'',
                    'bash -c \'bash -c "git push --force origin main"\''):
            self.assertTrue(is_git_push(cmd, W), f"push went unrecognised: {cmd}")
            self.assertIsNotNone(push_authorization_problem(cmd, repo, sha),
                                 f"unsafe push was authorized through a wrapper: {cmd}")

        # A legitimate push through a wrapper must still be allowed, or the gate is merely broken.
        self.assertIsNone(push_authorization_problem("bash -c 'git push origin main'", repo, sha))

    def test_config_view_actually_renders_its_controls(self) -> None:
        """Mentioning a key is not the same as RENDERING a control for it.

        Every one of these shipped broken the same way: `jsxs(type, props, key)` takes the KEY as
        its third argument, so passing the children array there produced an element with no content.
        The section headings rendered and everything under them was blank — and the existing guard
        passed, because it only checked that the key string appeared in a save() call.
        """
        root = str(Path(__file__).resolve().parent.parent)
        if root not in sys.path:
            sys.path.insert(0, root)
        from orchestrate.dashboard import _aggregate as mod

        ui = (Path(root) / "desktop" / "plugin.js").read_text(encoding="utf-8")

        # jsxs must never be called with a bare array as the third argument: that is the KEY slot.
        # Scan the balanced braces after the type instead of a fixed pattern, because the props
        # object spans many lines and a naive regex silently matched nothing (verified by
        # reinjecting the bug: it still passed).
        # `jsxs(type, props, key)` takes the KEY as its third argument, so children MUST travel in
        # props. Passing the array third put it in el.key and left props.children undefined — the
        # element rendered with no content. Verified against the real react/jsx-runtime:
        #   jsxs('div', {id:'x'}, ['CHILD'])  ->  el.key === 'CHILD', el.props.children === undefined
        def _jsxs_without_children(text: str) -> list[int]:
            out = []
            for m in re.finditer(r"jsxs\(\s*'([a-z]+)'\s*,", text):
                i = m.end()
                while i < len(text) and text[i] != "{":
                    i += 1
                depth, j = 0, i
                while j < len(text):
                    if text[j] == "{":
                        depth += 1
                    elif text[j] == "}":
                        depth -= 1
                        if depth == 0:
                            break
                    j += 1
                # Word boundary, not a substring: renaming the key to XCHILDREN must not satisfy
                # this check (verified by reinjecting exactly that and watching it pass).
                if not re.search(r"(?<![A-Za-z_])children\s*:", text[i:j + 1]):
                    out.append(text[:m.start()].count("\n") + 1)
            return out

        bad = _jsxs_without_children(ui)
        self.assertEqual(bad, [], f"jsxs() with no children in props (renders nothing): lines {bad}")

        # Each editable key must reach either a literal save() or a table row that supplies the
        # current value, so a control can be drawn from real config data.
        invoked = set(re.findall(r"save\(\s*'([^']+)'", ui))
        for m in re.finditer(r"\[\s*'([a-z_]+(?:\.[a-z_]+)*)'\s*,\s*'([^']+)'", ui):
            tail = ui[m.end():m.end() + 90]
            if re.match(r"\s*,\s*[\w.\[\]]+\s*,", tail):
                invoked.add(m.group(1))
        # Role routing and aux routing are ONE control each, in their chain form. The legacy
        # `alias_assignment` / `offline_role_aliases` / `aux_route` intents remain writable on the
        # backend for older callers, but the page writes `role_chain` / `aux_chain`, so those are the
        # calls that must exist. Asserting the replacement is present — not just excusing the legacy
        # key — is what keeps "the operator can change routing from this page" a real contract.
        # The four-dropdown grid hands its intent to `routeEntry` instead of a literal save(), so
        # count the intent the helper is HANDED. A control is a call that can fire, not a mention.
        for m in re.finditer(r"routeEntry\(\s*'(?:role|aux)'[\s\S]{0,200}?'((?:role|aux)_chain)'", ui):
            invoked.add(m.group(1))
        # Scalar controls render through the row helpers, so the KEY is the first argument of the
        # helper rather than the first argument of a literal save(). These rows all call save().
        for m in re.finditer(
                r"(?:numberRow|selectRow|textRow|listRow|boolRow|patternRow)"
                r"\(\s*'([a-z_]+(?:\.[a-z_]+)*)'", ui):
            invoked.add(m.group(1))
        superseded_by = {
            "alias_assignment": "role_chain",
            "offline_role_aliases": "role_chain",
            "aux_route": "aux_chain",
        }
        for legacy, replacement in superseded_by.items():
            self.assertIn(replacement, invoked,
                          f"no save('{replacement}') call renders, so the {legacy} control is gone too")
            invoked.add(legacy)
        # Keys editable on the backend whose control lives ELSEWHERE: the free-alias cap is owned by
        # the Budget view, and `alias_single_shot` is a per-entry capability toggle the Config page
        # must render in the alias table (backend intent + payload are exposed here; the page is
        # rendered by desktop/plugin.js). Requiring it here would force a duplicate control.
        budget_owned = {"free_alias_monthly_cap", "alias_single_shot"}
        missing = [k for k in mod.SETTINGS_WRITE_INTENT["editable"]
                   if k not in invoked and k not in budget_owned]
        self.assertEqual(missing, [], f"editable but no control can render: {missing}")

        # And the panel must carry the data those controls read, or they render blank.
        payload = agg_overview_keys = mod.overview(basalt_online=False)["config"]
        self.assertIn("telemetry", payload, "controls need the telemetry map")
        self.assertIn("basalt_health_url", payload)
        self.assertIn("basalt_probe_timeout_s", payload)
        self.assertNotIn("local_offline_alias", payload,
                         "the local->offline box was REMOVED; the chain hops cover it")
        self.assertIn("routing", payload, "aux routes must sit beside routing in the payload")
        self.assertIn("edit_tools", payload)
        self.assertIn("shell_tools", payload)

    def test_push_requires_the_tree_that_was_committed(self) -> None:
        """The push path compared branch SHAs only, so a post-commit edit rode an old approval.

        `commit` bound `push_approved_sha` and nothing recorded what the tree looked like. A file
        edited between commit and push was therefore authorised by a release that never saw it.
        """
        root = str(Path(__file__).resolve().parent.parent)
        if root not in sys.path:
            sys.path.insert(0, root)
        from orchestrate import runtime as rt_mod

        src = (Path(root) / "runtime.py").read_text(encoding="utf-8")
        # The commit hook must RECORD a fingerprint, and the push path must COMPARE one.
        self.assertIn("push_approved_fingerprint", src)
        self.assertRegex(src, r"push_approved_fingerprint=committed_fp")
        self.assertRegex(src, r"live_fp\s*!=\s*approved_fp")
        self.assertIn("push_tree_changed", src)

    def test_a_short_approval_sha_cannot_authorize_a_push(self) -> None:
        """`head.startswith(approved)` accepted a one-character approval.

        Any commit beginning with that character passed, so the SHA binding proved almost nothing.
        A shorter genuine prefix is still legitimate, so the floor is 7 and the direction is strict.
        """
        root = str(Path(__file__).resolve().parent.parent)
        if root not in sys.path:
            sys.path.insert(0, root)
        from orchestrate import rules

        repo = self.tmp / "shafloor"
        repo.mkdir()

        def git(*args):
            return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)

        git("init", "-q", "-b", "main")
        git("config", "user.email", "t@t.t")
        git("config", "user.name", "t")
        (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
        git("add", "-A")
        git("commit", "-qm", "one")
        git("remote", "add", "origin", "https://example.com/r.git")
        head = git("rev-parse", "HEAD").stdout.strip()

        self.assertIsNone(rules.push_authorization_problem("git push origin main", str(repo), head))
        self.assertIsNone(rules.push_authorization_problem("git push origin main", str(repo), head[:7]))
        # Too short to identify a commit.
        self.assertIsNotNone(rules.push_authorization_problem("git push origin main", str(repo), head[:4]))
        self.assertIsNotNone(rules.push_authorization_problem("git push origin main", str(repo), head[:1]))
        # Not this commit.
        self.assertIsNotNone(rules.push_authorization_problem("git push origin main", str(repo), head + "ffff"))

    def test_no_shipped_text_asserts_something_we_disproved(self) -> None:
        """Docs drift silently; only a mechanical scan keeps them honest.

        Every claim below HAS been wrong here at least once, and each was repeated across README,
        INTEGRATION.md, the playbook, the config template and the banner copy. Prose is verified by
        no other test, so a stale sentence ships forever.
        """
        root = Path(__file__).resolve().parent.parent
        # Not just markdown: the alias count is also asserted in plain Python docstrings and the
        # plugin manifest, which is what a user sees in the plugin list.
        docs = ["README.md", "INTEGRATION.md", "skills/orchestrate/SKILL.md", "config.example.yaml",
                "plugin.yaml", "dashboard/manifest.json", "__init__.py", "settings.py",
                "delegation.py"]

        banned = [
            (r"does not swap it", "the profiles DO swap, ~20-25s per switch"),
            (r"4x the context", "flint has the SAME 262,144 context"),
            (r"4.u00d7 the context", "flint has the SAME 262,144 context"),
            (r"\b4 slots\b", "each local alias has 1 channel"),
            (r"\b8 lanes\b", "Basalt runs ONE profile at a time"),
            (r"\b5-alias\b", "there are seven dispatchable aliases"),
            # A test count in prose goes stale every time a test is added, so assert there IS a count
            # rather than pinning it — and check it against the real number at the end of this test.
            (r"qwen4-35b-a3b-np4-512k", "that profile is retired"),
            (r"no running slot to preempt", "that 500 came from a different engine config"),
        ]
        problems = []
        for rel in docs:
            path = root / rel
            if not path.exists():
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            for pat, why in banned:
                for m in re.finditer(pat, text):
                    line = text[:m.start()].count("\n") + 1
                    problems.append(f"{rel}:{line} {pat!r} -- {why}")
        self.assertEqual(problems, [], "stale claim shipped in docs:\n  " + "\n  ".join(problems[:12]))

        # The test count in README must be the real one. Pin it mechanically instead of trusting a
        # human to bump it: a stale "N tests" is a small lie that makes the whole document suspect.
        readme = (root / "README.md").read_text(encoding="utf-8")
        quoted = re.search(r"#\s*(\d+)\s+tests", readme)
        self.assertIsNotNone(quoted, "README should quote the suite size")
        collected = len(unittest.defaultTestLoader.loadTestsFromName(
            "tests.test_orchestrate")._tests) if False else None
        loader_suite = unittest.defaultTestLoader.discover(str(Path(root) / "tests"))
        actual = loader_suite.countTestCases()
        self.assertEqual(int(quoted.group(1)), actual,
                         f"README says {quoted.group(1)} tests, suite has {actual}")

    def test_cap_holds_across_store_instances(self) -> None:
        """The cap was enforced per-instance only, so two stores could both claim the last slot.

        `self._lock` is an RLock: it serialises threads in ONE process. The gateway plus a CLI, or
        two gateway workers, each hold their own store and their own lock, so both could read
        `used < cap` and both write — last-write-wins on the JSON, one increment lost. Measured
        before the fix: cap=2, three instances x two threads granted 6 of 6.
        """
        root = str(Path(__file__).resolve().parent.parent)
        if root not in sys.path:
            sys.path.insert(0, root)
        from orchestrate.store import OrchestrateStore

        data = str(self.tmp / "capcross")
        cap = 2
        stores = [OrchestrateStore(data_dir=data) for _ in range(3)]
        granted: list[bool] = []
        guard = threading.Lock()

        def worker(st):
            res = st.reserve_alias_slot("flint", cap)
            with guard:
                granted.append(bool(res.get("granted")))

        threads = [threading.Thread(target=worker, args=(st,))
                   for st in stores for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(sum(granted), cap,
                         f"granted {sum(granted)} of {len(granted)} against a cap of {cap}")
        # And the stored counter must agree with what was granted, not with whichever write landed
        # last.
        status = stores[0].quota_status("flint", cap)
        self.assertEqual(status["used"], cap)

    def test_config_tab_renders_controls_instead_of_empty_sections(self) -> None:
        """Static analysis cannot prove rendering; this ACTUALLY renders the view.

        The blank-Config bug passed every structural check: the key strings were present, the jsxs
        children were in props, and the guard was green — because `jsxs(type, props, key)` had been
        handed the children array in the key slot. Only executing the component finds that class of
        defect, so this renders ConfigView to static markup and counts what appears.

        Skipped when the desktop app's node_modules is absent (CI without the Electron workspace).
        """
        root = Path(__file__).resolve().parent.parent
        harness = root / "tests" / "render_config.cjs"
        node = shutil.which("node")
        nm = Path(r"C:\Users\rbf70\AppData\Local\hermes\hermes-agent\web\node_modules")
        if not harness.exists() or not node or not nm.exists():
            self.skipTest("node / react workspace unavailable")

        env = dict(os.environ, HERMES_NODE_MODULES=str(nm))
        proc = subprocess.run([node, str(harness)], capture_output=True, text=True,
                              timeout=120, env=env)
        self.assertEqual(proc.returncode, 0,
                         f"render failed: {proc.stdout.strip()} {proc.stderr[-400:]}")
        result = json.loads(proc.stdout.strip())

        self.assertGreater(result["inputs"], 0, "no input control rendered")
        self.assertGreater(result["selects"], 0, "no select rendered")
        self.assertGreater(result["buttons"], 0, "no button rendered")
        # The three sections that were shipped empty must actually contain controls.
        for section in ("Routing", "Guardrails", "Telemetry"):
            self.assertIn(section, result["sections"], f"{section} section did not render")
        # A control bound to a field the payload lacks renders as "undefined".
        self.assertFalse(result["leaks"], "a control rendered undefined/NaN — payload field missing")

    def test_cli_and_dashboard_report_the_same_free_alias_usage(self) -> None:
        """Two surfaces printing the same counter must print the same number.

        `/orchestrate budget` used the dispatch reservation (8) while the panel used API requests
        (243) for the same alias at the same moment. The cap is defined in REQUESTS, so the CLI
        under-reported by ~20x — a number meaning different things in two places is worse than one
        honest number, because neither can be trusted.
        """
        root = str(Path(__file__).resolve().parent.parent)
        if root not in sys.path:
            sys.path.insert(0, root)
        from orchestrate.commands import OrchestrateCommand
        from orchestrate.settings import load_settings
        from orchestrate.store import OrchestrateStore

        settings = load_settings()
        store = OrchestrateStore(data_dir=self.tmp / "cliw")
        cmd = OrchestrateCommand(store=store, get_settings=lambda: settings)

        # Both implementations read the same telemetry; they must agree row-for-row.
        cli_counts = cmd._api_requests_per_alias(settings)
        self.assertIsInstance(cli_counts, dict)
        for alias, n in cli_counts.items():
            self.assertIsInstance(n, int)
            self.assertGreater(n, 0)

        # The cycle boundary is the thing most likely to drift (it did once, by a whole ISO week).
        agg = self._agg()
        self.assertEqual(int(cmd._cycle_start_epoch()),
                         int(agg._cycle_start_epoch()),
                         "CLI and dashboard disagree on the cycle start")

        text = cmd.handle("budget")
        self.assertIn("API requests", text, "the budget line must name what it counts")
        # On this host flint has more requests than dispatches, so the two must not be conflated.
        if cli_counts.get("flint"):
            self.assertNotIn("reserved this month", text,
                             "the dispatch reservation must not be presented as the request total")

    def test_the_gate_predicate_and_the_detectors_cannot_disagree(self) -> None:
        """The pre-tool gate and the commit/push detectors must make ONE decision.

        They did not. `is_commit_or_push` ran its own regex over the raw string while
        `is_git_commit`/`is_git_push` had learned about grouping, `--exec` payloads and
        commit-creating subcommands. Every fix to a detector therefore widened the gap: after the
        grouping fix, `(git commit -m x)` was DETECTED and still NOT GATED, and `git cherry-pick` was
        gated by nothing at all. The gate now delegates, so the two cannot drift again.
        """
        root = str(Path(__file__).resolve().parent.parent)
        if root not in sys.path:
            sys.path.insert(0, root)
        from orchestrate.rules import is_commit_or_push, is_git_commit, is_git_push
        from orchestrate.settings import load_settings

        settings = load_settings({})
        pat, wrapper = settings.commit_command_pattern, settings.shell_wrapper_pattern

        must_gate = [
            "git commit -m x", "(git commit -m x)", "{ git commit -m x; }",
            "if true; then git commit -m x; fi", "command git commit -m x",
            "(command git commit -m x)", "echo hi\ngit commit -m x",
            "git cherry-pick abc", "git revert HEAD", "git merge feat",
            "git pull origin main", 'git rebase --exec "git commit --amend" HEAD~3',
            "git push --all", "git push origin main",
        ]
        must_not_gate = [
            "git status", "git log", "npm test", "git merge --abort",
            "git cherry-pick -n abc", "git revert --no-commit HEAD", "git pull --ff-only",
        ]
        for cmd in must_gate + must_not_gate:
            self.assertEqual(
                is_commit_or_push(cmd, pat, wrapper),
                is_git_commit(cmd, wrapper) or is_git_push(cmd, wrapper),
                f"gate and detectors disagree on {cmd!r}",
            )
        for cmd in must_gate:
            self.assertTrue(is_commit_or_push(cmd, pat, wrapper), f"not gated: {cmd!r}")
        for cmd in must_not_gate:
            self.assertFalse(is_commit_or_push(cmd, pat, wrapper), f"wrongly gated: {cmd!r}")

    def test_shell_grouping_cannot_hide_a_git_command_from_the_gate(self) -> None:
        """A single pair of brackets switched the release gate off entirely.

        `(git commit -m x)`, `{ git commit -m x; }` and `if true; then git commit -m x; fi` were not
        recognised as commits at all, so a high-lane commit could be made with no judge_check verdict
        and no fingerprint — by wrapping it in syntax every shell accepts. Likewise `(git push --all)`
        was *detected* as a push but authorized, because only the detector stripped the grouping.

        The gate is advisory against a cooperative agent, but it must not be defeated by parentheses.
        """
        root = str(Path(__file__).resolve().parent.parent)
        if root not in sys.path:
            sys.path.insert(0, root)
        from orchestrate.rules import is_git_commit, is_git_push, push_authorization_problem
        from orchestrate.settings import SHELL_WRAPPER_PATTERN as W

        repo = str(Path(__file__).resolve().parent.parent)
        sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo,
                             capture_output=True, text=True).stdout.strip()

        for cmd in (
            "git commit -m x",
            "(git commit -m x)",
            "{ git commit -m x; }",
            "if true; then git commit -m x; fi",
            "command git commit -m x",
            "(command git commit -m x)",
            # Subcommands that CREATE a commit without the word "commit".
            "git cherry-pick abc123",
            "git revert HEAD",
            "git am patch.mbox",
            "git merge feature",
            "git pull origin main",
            "(git cherry-pick abc123)",
        ):
            self.assertTrue(is_git_commit(cmd, W), f"commit hidden by grouping: {cmd}")

        # Every spelling that deliberately does NOT commit must stay allowed, or the gate is noise.
        for cmd in (
            "git cherry-pick -n abc123",
            "git cherry-pick --no-commit abc123",
            "git revert --no-commit HEAD",
            "git merge --no-commit feature",
            "git merge --abort",
            "git pull --ff-only",
        ):
            self.assertFalse(is_git_commit(cmd, W), f"non-committing form flagged: {cmd}")

        # `--no-ff` belonged in that list and never should have: it FORCES a merge commit even when
        # a fast-forward was possible, so it is the opposite of a no-commit flag. Listing it there
        # meant `git merge --no-ff -m msg feat` created history with no release verdict.
        for cmd in (
            "git merge --no-ff feature",
            "git merge --no-ff -m merged feat",
            "(git merge --no-ff feature)",
        ):
            self.assertTrue(is_git_commit(cmd, W), f"--no-ff creates a commit, gate missed it: {cmd}")

        # `-x` is the short spelling of `rebase --exec`; the payload runs as a command.
        for cmd in (
            "git rebase -x 'git commit --amend' HEAD~3",
            "git rebase -x 'git push --force' origin",
        ):
            self.assertTrue(is_git_commit(cmd, W) or is_git_push(cmd, W),
                            f"short -x payload ran ungateed: {cmd}")
        self.assertFalse(is_git_commit("git status", W), "a non-commit must not be flagged")

        for cmd in (
            "(git push --all)",
            "{ git push --all; }",
            "if true; then git push --all; fi",
            "command git push --force",
            "(command git push --all)",
        ):
            self.assertTrue(is_git_push(cmd, W), f"push hidden by grouping: {cmd}")
            self.assertIsNotNone(push_authorization_problem(cmd, repo, sha),
                                 f"unsafe push authorized through grouping: {cmd}")

        # A legitimate push must still pass, or the gate is merely broken.
        self.assertIsNone(push_authorization_problem("git push origin main", repo, sha))

        # `git rebase --exec` runs a full shell command per commit: the payload is the operation.
        self.assertTrue(is_git_commit('git rebase --exec "git commit --amend" HEAD~3', W),
                        "a commit inside rebase --exec is still a commit")
        self.assertTrue(is_git_push('git rebase --exec "git push --force" origin', W),
                        "a push inside rebase --exec is still a push")
        self.assertFalse(is_git_commit('git rebase --exec "npm test" HEAD~3', W),
                         "an unrelated --exec payload must not be flagged")

        # Git accepts any UNAMBIGUOUS PREFIX of a long option, so `--mir` pushes exactly what
        # `--mirror` does. A whole-token deny-list is beaten by typing fewer letters.
        for cmd in ("git push --mir", "git push --al", "git push --forc", "git push --tag",
                    "git push --set-up origin main"):
            self.assertIsNotNone(push_authorization_problem(cmd, repo, sha),
                                 f"abbreviated dangerous flag authorized: {cmd}")

        # Benign abbreviations and plain flags must keep working, or the gate is just broken.
        for cmd in ("git push origin main", "git push --quiet origin main",
                    "git push --no-verify origin main", "git push --atomic origin main",
                    "git push --verb origin main"):
            self.assertIsNone(push_authorization_problem(cmd, repo, sha),
                              f"safe push refused: {cmd}")

    def test_no_shipped_text_states_the_wrong_alias_count(self) -> None:
        """An alias count in prose is a claim about code, and it drifted twice.

        The plugin went 5 -> 6 -> 7 aliases across shipped text with every count hand-written in
        README, plugin.yaml, manifest.json, config.example.yaml, SKILL.md and four docstrings. Each
        time a grep found the stale ones only because someone remembered to look.

        This derives the real count and fails on any shipped text that states a different one.
        """
        import re as _re

        root = Path(__file__).resolve().parent.parent
        if str(root) not in sys.path:
            sys.path.insert(0, str(root))
        from orchestrate.settings import DEFAULT_ALIASES

        # The prose count includes the Sol JUDGE as an alias: before solar existed there were five
        # dispatchable aliases (qwen4, swift, flint, beam, deepseek) and the shipped text said
        # "6-alias", counting Sol. So the number is DEFAULT_ALIASES plus the judge — get this wrong and
        # the guard demands a count nobody means.
        from orchestrate.settings import DEFAULT_ALIASES as _DA
        real = len(_DA) + 1     # + Sol, the single-shot judge
        pattern = _re.compile(r"\b(\d+)[-\s]aliases?\b", _re.I)
        skip = {"tests", "output", "cache", ".git", "plugin-data"}
        offenders = []
        for path in root.rglob("*"):
            if not path.is_file() or path.suffix not in {".md", ".py", ".json", ".yaml", ".yml"}:
                continue
            if any(part in skip for part in path.parts):
                continue
            if path.name == "test_orchestrate.py":
                continue          # this file names the counts it forbids
            try:
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            for m in pattern.finditer(text):
                if int(m.group(1)) != real:
                    line = text[:m.start()].count("\n") + 1
                    offenders.append(f"{path.relative_to(root).as_posix()}:{line} "
                                     f"'{m.group(0)}' (real: {real})")
        self.assertEqual(offenders, [],
                         "shipped text states an alias count that does not match DEFAULT_ALIASES")

    def test_aux_routes_expose_provider_and_model_for_every_task(self) -> None:
        """Compression ran invisibly as `auto` + empty model and silently billed the main provider.

        The dashboard had no view of any auxiliary route at all, so the one call that runs on every
        long turn was the one nobody could see or budget.
        """
        root = str(Path(__file__).resolve().parent.parent)
        if root not in sys.path:
            sys.path.insert(0, root)
        agg = self._agg()

        section = {
            "compression": {"provider": "commandcode", "model": "stealth/glyph-cluster:free"},
            "judge_sol": {"provider": "openai-codex", "model": "gpt-6.2-sol"},
            "judge_fallback": {"provider": "commandcode", "model": "deepseek/deepseek-v4.1-flash"},
            "approval": {"provider": "commandcode", "model": "deepseek/deepseek-v4.1-flash"},
        }
        # BOTH shapes must work: read_auxiliary_config() returns the SECTION, while a caller holding a
        # full config passes the whole document. Testing only the wrapped shape is what let a bug
        # through where `cfg` came back empty and every live route rendered "inherits main provider"
        # even though config.yaml named a provider and model for it.
        for shape, arg in (("section", section), ("whole config", {"auxiliary": section})):
            rows = {r["task"]: r for r in agg._aux_routes(arg, [])}
            for task in ("approval", "compression", "judge_sol", "judge_fallback", "vision"):
                self.assertIn(task, rows, f"{task} missing from the aux view ({shape})")
            self.assertEqual(rows["compression"]["model"], "stealth/glyph-cluster:free",
                             f"compression model lost for {shape} input")
            self.assertFalse(rows["compression"]["inherits"], f"{shape}: wrongly flagged inheriting")
            self.assertEqual(rows["approval"]["model"], "deepseek/deepseek-v4.1-flash",
                             "the heaviest aux route must resolve its model")
            # An unconfigured route must be FLAGGED as inheriting, not silently rendered as normal.
            self.assertTrue(rows["vision"]["inherits"],
                            f"{shape}: a route with no explicit model must report that it inherits")
            self.assertIn("inherits", rows["vision"]["model"])

        # The old name must still map, so an existing config or ledger keeps reading correctly.
        legacy = {"auxiliary": {"orchestrate_fallback": {"provider": "commandcode", "model": "x/y"}}}
        legacy_rows = {r["task"]: r for r in agg._aux_routes(legacy, [])}
        self.assertEqual(legacy_rows["judge_fallback"]["model"], "x/y",
                         "the pre-rename task name must still resolve")

    def test_aux_call_counts_come_from_telemetry_not_the_ledger(self) -> None:
        """Aux calls live in telemetry as `route_key = aux:<task>:<model>`; the ledger has none.

        Counting them from the ledger reported 0 calls for routes that had run more than a thousand
        times, including every approval.
        """
        root = str(Path(__file__).resolve().parent.parent)
        if root not in sys.path:
            sys.path.insert(0, root)
        agg = self._agg()

        telemetry = [
            {"kind": "auxiliary", "route_key": "aux:approval:deepseek/deepseek-v4.1-flash"},
            {"kind": "auxiliary", "route_key": "aux:approval:deepseek/deepseek-v4.1-flash"},
            {"kind": "auxiliary", "route_key": "aux:approval:recursive/flint-v1.1:free"},
            {"kind": "auxiliary", "route_key": "aux:orchestrate_sol:gpt-6.2-sol"},
            {"kind": "auxiliary", "route_key": "aux:vision:deepseek/deepseek-v4.1-flash"},
            {"kind": "orchestrator", "route_key": "deepseek/deepseek-v4.1-flash"},   # not aux
        ]
        rows = {r["task"]: r for r in agg._aux_routes({}, [], telemetry)}
        self.assertEqual(rows["approval"]["calls"], 3, "approval calls must be counted")
        self.assertEqual(rows["vision"]["calls"], 1)
        # A legacy task name in a recorded row must attribute to the current one.
        self.assertEqual(rows["judge_sol"]["calls"], 1,
                         "a legacy `orchestrate_sol` row must count as judge_sol")
        # Models contain colons (`gpt-6.2-sol`), so the task must be parsed from a partition, not
        # from a naive split of every colon.
        self.assertEqual(rows["judge_sol"]["last_model"], "gpt-6.2-sol")

    def test_push_is_bound_to_the_released_repository_and_a_named_remote(self) -> None:
        """A release binds a SHA to ONE repo and ONE remote; both were unchecked.

        `-C <other>` was stripped at the top of the parser and thrown away, so `rev_parse_ref`
        resolved the branch in the RELEASED repo while git actually pushed a different one. And any
        token in the remote position passed — `git push /tmp/attacker.git main` was AUTHORIZED.
        """
        root = str(Path(__file__).resolve().parent.parent)
        if root not in sys.path:
            sys.path.insert(0, root)
        from orchestrate import gitstate, rules

        repo = str(Path(__file__).resolve().parent.parent)
        head = gitstate.rev_parse_head(repo)
        self.assertTrue(head, "test needs a real repo HEAD")
        sha = head[:12]

        allowed = ("git push origin main", "git push", "git push origin")
        for cmd in allowed:
            self.assertIsNone(rules.push_authorization_problem(cmd, repo, sha),
                              f"legitimate push refused: {cmd}")

        refused = (
            "git push /path/to/attacker.git main",
            "git push ./evil.git main",
            "git push https://evil.example/x.git main",
            "git -C ../otherrepo push origin main",
        )
        for cmd in refused:
            problem = rules.push_authorization_problem(cmd, repo, sha)
            self.assertIsNotNone(problem, f"unauthorized destination approved: {cmd}")

    def test_corrupt_state_degrades_instead_of_raising(self) -> None:
        """A corrupt counter bricked every turn.

        `build_turn_context` calls `int(conv.get(...))` inside `on_pre_llm_call`, so a string or
        null counter raised ValueError/TypeError on EVERY turn — the conversation was unusable until
        someone hand-edited state.json. Same shape in store.py: one ill-typed value in budget.json
        disabled the alias cap. A counter is bookkeeping; unreadable must mean 0.
        """
        root = str(Path(__file__).resolve().parent.parent)
        if root not in sys.path:
            sys.path.insert(0, root)
        import json as _json
        import tempfile as _tempfile
        from orchestrate import rules, store
        from orchestrate.settings import load_settings

        settings = load_settings(None)
        for field, value in (
            ("consecutive_failures", "abc"),
            ("consecutive_failures", None),
            ("stop_count", None),
            ("stop_count", "abc"),
            ("stop_count", 3.7),
            ("release_fingerprint", 12345),
            ("lane", 7),
            ("stop_until", "not-a-date"),
        ):
            conv = {"lane": "high", "conversation_id": "c1", field: value}
            try:
                rules.build_turn_context(conv, {}, settings, True)
            except Exception as exc:                       # noqa: BLE001 - this is the assertion
                self.fail(f"build_turn_context raised on {field}={value!r}: "
                          f"{type(exc).__name__}: {exc}")

        d = Path(_tempfile.mkdtemp(dir=str(self.tmp)))
        st = store.OrchestrateStore(data_dir=str(d))
        for payload in (
            {"daily": "lots", "alias_requests_month": {}},
            {"daily": {"2026-12-06": "bad"}, "alias_requests_month": {"flint": "many"}},
            {"daily": {}, "alias_requests_month": "nope"},
            {"daily": [1, 2, 3], "alias_requests_month": {}},
        ):
            (d / "budget.json").write_text(_json.dumps(payload), encoding="utf-8")
            for label, fn in (
                ("budget_status", lambda: st.budget_status(50, 300)),
                ("month_alias_usage", st.month_alias_usage),
                ("record_sol_spend", lambda: st.record_sol_spend(1)),
                ("reserve_alias_slot", lambda: st.reserve_alias_slot("flint", 1000)),
                ("record_alias_dispatch", lambda: st.record_alias_dispatch("flint", 1)),
            ):
                try:
                    fn()
                except Exception as exc:               # noqa: BLE001
                    self.fail(f"{label} raised on ill-typed budget.json "
                              f"{_json.dumps(payload)[:50]}: {type(exc).__name__}: {exc}")

    def test_ledger_appends_do_not_lose_or_tear_rows_across_processes(self) -> None:
        """4 processes x 200 appends landed 732 rows; 2 were unparsable.

        The gateway (hook writes) and the CLI (command writes) both append to the same ledger, and
        an unbuffered text write is not atomic above PIPE_BUF, so concurrent writers interleaved
        mid-row. The ledger is the audit trail every "what happened" answer reads.
        """
        import subprocess as sp

        root = str(Path(__file__).resolve().parent.parent)
        pkg_parent = str(Path(root).parent)
        if pkg_parent not in sys.path:
            sys.path.insert(0, pkg_parent)
        from orchestrate.store import OrchestrateStore

        d = Path(self.tmp) / "ledger_race"
        d.mkdir(parents=True, exist_ok=True)
        worker = d / "w.py"
        worker.write_text(
            "import sys\n"
            f"sys.path.insert(0, {pkg_parent!r})\n"
            "from orchestrate.store import OrchestrateStore\n"
            "st = OrchestrateStore(data_dir=sys.argv[1])\n"
            "for i in range(int(sys.argv[2])):\n"
            "    st.append_ledger('probe', i=i)\n",
            encoding="utf-8")
        child_env = {k: v for k, v in os.environ.items()
                     if k not in ("ORCHESTRATE_DATA_DIR", "HERMES_HOME")}
        n = 100
        procs = [sp.Popen([sys.executable, str(worker), str(d), str(n)],
                          stdout=sp.DEVNULL, stderr=sp.DEVNULL, env=child_env)
                 for _ in range(4)]
        for pr in procs:
            pr.wait()

        raw = [ln for ln in (d / "ledger.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
        unparsable = []
        for line in raw:
            try:
                json.loads(line)
            except ValueError:
                unparsable.append(line[:40])
        self.assertEqual(len(raw), 4 * n, f"lost appends: {4 * n - len(raw)} of {4 * n}")
        self.assertEqual(unparsable, [], f"torn rows: {unparsable}")

    def test_plain_counters_survive_concurrent_processes(self) -> None:
        """The counter increments lost 70% of their writes across processes.

        `reserve_alias_slot` took a cross-process file lock, but `record_alias_dispatch` and
        `record_sol_spend` still read-modify-wrote the same JSON under a process-local RLock only.
        Measured with four processes x 80 increments: dispatch landed 83 of 320, sol landed 50 of 320
        — silently, because the plan payload still parses and nothing reports a lost update.

        A counter that under-reports is a cap that does not hold, so this is a money bug.
        """
        import subprocess as sp

        root = str(Path(__file__).resolve().parent.parent)
        # `from orchestrate.store import ...` needs the CONTAINING directory on the path, not the
        # package dir itself. Inserting `.../plugins/orchestrate` made every worker die on import
        # with ModuleNotFoundError, stderr went to DEVNULL, and the test then reported "160 of 160
        # increments lost" — which looked exactly like the race it was written to catch.
        pkg_parent = str(Path(root).parent)
        if pkg_parent not in sys.path:
            sys.path.insert(0, pkg_parent)
        from orchestrate.store import OrchestrateStore

        worker_body = (
            "import sys\n"
            f"sys.path.insert(0, {pkg_parent!r})\n"
            "from orchestrate.store import OrchestrateStore\n"
            "d, mode, n = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
            "st = OrchestrateStore(data_dir=d)\n"
            "for _ in range(n):\n"
            "    if mode == 'dispatch': st.record_alias_dispatch('qwen4', 1)\n"
            "    else: st.record_sol_spend(1)\n"
        )

        for mode in ("dispatch", "sol"):
            # A FRESH dir per mode, and the child env must not carry ORCHESTRATE_DATA_DIR — that
            # override wins over the data_dir argument, so every worker would silently write into
            # the shared fixture and the main store would read an empty directory.
            d = self.tmp / f"race_{mode}"
            d.mkdir(parents=True, exist_ok=True)
            worker = d / "w.py"
            worker.write_text(worker_body, encoding="utf-8")
            child_env = {k: v for k, v in os.environ.items()
                         if k not in ("ORCHESTRATE_DATA_DIR", "HERMES_HOME")}
            procs = [sp.Popen([sys.executable, str(worker), str(d), mode, "40"],
                              stdout=sp.DEVNULL, stderr=sp.DEVNULL, env=child_env)
                     for _ in range(4)]
            for pr in procs:
                pr.wait()
            # Read with the same isolation the writers had.
            reader_env = dict(os.environ)
            reader_env.pop("ORCHESTRATE_DATA_DIR", None)
            old_override = os.environ.pop("ORCHESTRATE_DATA_DIR", None)
            try:
                st = OrchestrateStore(data_dir=d)
                got = (st.alias_request_counts().get("qwen4", 0) if mode == "dispatch"
                       else st.budget_status(per_day=0, per_week=0)["total_all_time"])
            finally:
                if old_override is not None:
                    os.environ["ORCHESTRATE_DATA_DIR"] = old_override
            self.assertEqual(got, 160,
                             f"{mode}: {160 - got} of 160 increments lost across processes")

    def test_desktop_plugin_uses_only_allowed_imports(self) -> None:
        """A runtime desktop plugin may import ONLY '@hermes/plugin-sdk' and 'react'.

        Shipping a local `./orchestrate_tab.js` import failed to load with
        "unsupported import: ./orchestrate_tab.js" — the whole plugin went missing from the
        sidebar because of it. This test is the guard against repeating that.
        """
        allowed = {"@hermes/plugin-sdk", "react", "react/jsx-runtime"}
        desktop = PLUGIN_ROOT / "desktop"
        self.assertTrue(desktop.exists(), "desktop half missing")

        for js in sorted(desktop.glob("*.js")):
            text = js.read_text(encoding="utf-8", errors="replace")
            found = re.findall(r"""from\s+['"]([^'"]+)['"]""", text)
            bad = [s for s in found if s not in allowed]
            self.assertFalse(bad, f"{js.name} imports {bad}; only {sorted(allowed)} are allowed")

        # And there must be exactly ONE desktop module — a second file cannot be imported.
        modules = sorted(p.name for p in desktop.glob("*.js"))
        self.assertEqual(modules, ["plugin.js"],
                         f"a runtime plugin is a single module; found {modules}")

    def test_desktop_plugin_has_no_undeclared_identifiers(self) -> None:
        """Every ALL-CAPS identifier referenced must be declared or imported.

        This is the guard for the TAB_TAB_POLL_MS class of defect: merging two files with
        sequential string replacements double-prefixed a constant, and the page then threw
        "TAB_TAB_POLL_MS is not defined" at render time. No syntax check catches that — it is
        valid JS that only fails when the component runs.
        """
        text = (PLUGIN_ROOT / "desktop" / "plugin.js").read_text(encoding="utf-8", errors="replace")

        imported = set()
        for block in re.findall(r"import\s+\{([^}]*)\}\s+from", text):
            for part in block.split(","):
                name = part.strip().split(" as ")[-1].strip()
                if name:
                    imported.add(name)

        declared = set(re.findall(r"\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)", text))
        declared |= set(re.findall(r"\b(?:async\s+)?function\s+([A-Za-z_$][\w$]*)", text))
        declared |= set(re.findall(r"\bclass\s+([A-Za-z_$][\w$]*)", text))
        declared |= set(re.findall(r"\bfor\s*\(\s*(?:const|let|var)\s+([A-Za-z_$][\w$]*)", text))
        declared |= set(re.findall(r"\bcatch\s*\(\s*([A-Za-z_$][\w$]*)", text))

        # Strip comments and string literals so only real references remain.
        stripped = re.sub(r"/\*[\s\S]*?\*/", " ", text)
        stripped = re.sub(r"^\s*//.*$", " ", stripped, flags=re.M)
        stripped = re.sub(r"`(?:\\.|[^`\\])*`", "``", stripped)
        stripped = re.sub(r"'(?:\\.|[^'\\])*'", "''", stripped)
        stripped = re.sub(r'"(?:\\.|[^"\\])*"', '""', stripped)

        suspicious = set()
        # JS GLOBALS are not "undeclared". The guard's target is a mis-merged constant
        # (TAB_TAB_POLL_MS), not the language itself: `JSON`, `Math`, `Number`, `Date` etc. are
        # always available and a check that flags them fires on correct code — which trains people
        # to delete the check.
        _JS_GLOBALS = {
            "JSON", "Math", "Number", "String", "Boolean", "Array", "Object", "Date", "Error",
            "RegExp", "Promise", "Map", "Set", "WeakMap", "WeakSet", "Symbol", "BigInt",
            "Infinity", "NaN", "Intl", "Reflect", "Proxy", "Buffer", "URL", "URLSearchParams",
        }
        for match in re.finditer(r"(?:^|[^.\w$])([A-Z][A-Z0-9_]{3,})\b", stripped):
            name = match.group(1)
            if name in imported or name in declared or name in _JS_GLOBALS:
                continue
            tail = stripped[match.end():]
            if re.match(r"^\s*:", tail):  # object key, not a reference
                continue
            suspicious.add(name)

        self.assertFalse(
            sorted(suspicious),
            f"undeclared identifiers referenced in desktop/plugin.js: {sorted(suspicious)}",
        )

    def test_desktop_plugin_registers_the_tab_and_the_chip(self) -> None:
        """The tab and the status chip must both be registered, from the same entry point."""
        text = (PLUGIN_ROOT / "desktop" / "plugin.js").read_text(encoding="utf-8", errors="replace")
        for needle in ("ROUTES_AREA", "SIDEBAR_NAV_AREA", "PALETTE_AREA", "STATUSBAR_AREAS",
                       "registerMany", "OrchestratePage", "OrchestrateStatusChip"):
            self.assertIn(needle, text, f"desktop plugin is missing {needle}")

    def test_api_routes_are_registered_and_writes_are_fenced(self) -> None:
        """The tab needs /overview and friends, and the ONE write route must be fenced.

        This build CAN write config.yaml, so the guarantee is no longer "read-only". The guarantee
        that matters is that writes go through a single endpoint whose validation lives in
        `apply_setting` — an editing UI cannot reach config.yaml any other way.
        """
        import importlib.util as ilu

        spec = ilu.spec_from_file_location(
            "orch_api_test", PLUGIN_ROOT / "dashboard" / "plugin_api.py"
        )
        mod = ilu.module_from_spec(spec)
        try:
            spec.loader.exec_module(mod)  # type: ignore[union-attr]
        except Exception as exc:  # fastapi may be absent in CI
            self.skipTest(f"fastapi unavailable: {exc}")
        paths = {r.path for r in mod.router.routes}
        for expected in ("/overview", "/timeline", "/health", "/probe"):
            self.assertIn(expected, paths)

        # Exactly three mutating routes, each with a single purpose: write a setting, run a
        # remediation offered by a health check, and zero session telemetry. Any fourth POST is a
        # regression in the fence and must be deliberate.
        posts = {r.path for r in mod.router.routes if "POST" in getattr(r, "methods", set())}
        self.assertEqual(posts, {"/setting", "/remedy", "/reset"},
                         f"unexpected mutating routes: {posts}")

        payload = mod.overview()
        self.assertIn("health", payload)
        intent = payload["write_intent"]
        self.assertTrue(intent["supported"], "write support is advertised")
        self.assertIn("editable", intent)
        # Every writable key must be validated by apply_setting; an unlisted key is refused.
        self.assertIn("free_alias_monthly_cap", intent["editable"])
        self.assertIn("default_alias", intent["editable"])

    def test_apply_setting_refuses_unknown_keys_and_aliases(self) -> None:
        """The writer must not invent config. Unknown keys and aliases are refused with a reason."""
        agg = self._agg()

        # A config must exist for the writer to validate against; build one in the test home.
        cfg = self.tmp / "config.yaml"
        cfg.write_text(
            "model:\n  default: x\n"
            "delegation:\n  backends:\n    orchestrate:\n"
            "        aliases:\n"
            "          - name: flint\n            model: recursive/flint-v1.1:free\n"
            "        default_alias: flint\n",
            encoding="utf-8",
        )
        self.assertTrue(agg._config_path().exists(),
                        f"test config not at {agg._config_path()}")

        out = agg.apply_setting("not_a_setting", 1)
        self.assertFalse(out["ok"])
        self.assertIn("not editable", out["error"])
        self.assertIn("editable", out)

        # An alias that is not configured cannot be set as the default.
        out = agg.apply_setting("default_alias", "nonexistent_alias")
        self.assertFalse(out["ok"])
        self.assertIn("unknown alias", out["error"])

        # A negative cap is refused; 0 means unlimited and IS allowed.
        out = agg.apply_setting("free_alias_monthly_cap", {"flint": -5})
        self.assertFalse(out["ok"])

        # An out-of-range parallel count is refused.
        out = agg.apply_setting("max_parallel_subagents", 999)
        self.assertFalse(out["ok"])

    def test_config_splice_preserves_every_unrelated_key(self) -> None:
        """Writing one setting must not reformat or drop the rest of config.yaml.

        A whole-file YAML dump silently dropped 22 top-level keys once, and an earlier version of
        this splice assumed a 2-space child indent when the block actually used 4 — which made the
        replacement swallow its siblings. The guard is a key-count comparison before any write.
        """
        import yaml

        agg = self._agg()
        raw = (
            "model:\n  default: x\n"
            "delegation:\n"
            "  backends:\n"
            "    orchestrate:\n"
            "        aliases:\n"
            "          - name: t1\n            model: m1\n"
            "        default_alias: t1\n"
            "  model: ''\n"
            "  adaptive_local: true\n"
            "display:\n  compact: true\n"
        )
        block = yaml.safe_load(raw)["delegation"]["backends"]["orchestrate"]
        block["default_alias"] = "t1"
        out = agg._splice_orchestrate_block(raw, block)
        parsed = yaml.safe_load(out)
        # Every top-level key survives, and so do the block's own siblings.
        self.assertEqual(set(parsed), {"model", "delegation", "display"})
        self.assertIn("model", parsed["delegation"])
        self.assertIn("adaptive_local", parsed["delegation"])
        self.assertIn("compact", parsed["display"])
        # The orchestrate block reparses with the same shape.
        self.assertEqual(
            parsed["delegation"]["backends"]["orchestrate"]["aliases"][0]["name"], "t1"
        )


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
        body = json.dumps({"data": [{"id": "qwen4-35b-a3b-512k"}]}).encode("utf-8")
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
                        "default_alias": "qwen4",
                        "max_parallel_subagents": 8,
                        "basalt_health_url": "http://127.0.0.1:1/v1/models",
                        "basalt_probe_timeout_s": 0.2,
                        "basalt_probe_ttl_s": 0.0,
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
        self.assertEqual(ctx.aux_tasks["judge_sol"]["defaults"], {})
        self.assertEqual(ctx.aux_tasks["judge_fallback"]["defaults"], {})

    def test_5_alias_routing_and_live_basalt_online_offline_reroute(self) -> None:
        srv, thread, live_url = _start_mock_basalt()
        try:
            cfg = json.loads(json.dumps(self.config))
            cfg["delegation"]["backends"]["orchestrate"]["basalt_health_url"] = live_url
            cfg["delegation"]["backends"]["orchestrate"]["aliases"] = [
                dict(t, health_url=live_url) if t["name"] == "qwen4" else dict(t)
                for t in load_settings(cfg).aliases
            ]
            dcfg = cfg["delegation"]

            logged: list[dict[str, Any]] = []
            provider = OrchestrateDelegationProvider(health=self.health, on_route=logged.append)

            tmap = load_settings(cfg).alias_map()
            # The local windows are whatever the RIG reports, not a literal: this host serves
            # `qwen4-35b-a3b` at 262,144, and a test that pins 524288 asserts a number the resolver
            # is required to override. Cloud aliases are fixed by their own config, so those stay.
            self.assertEqual(tmap["qwen4"]["context_length"], 262144)
            self.assertEqual(tmap["flint"]["context_length"], 262144)
            self.assertEqual(tmap["solar"]["context_length"], 524288)
            self.assertEqual(tmap["beam"]["context_length"], 1000000)
            self.assertEqual(tmap["deepseek"]["context_length"], 1000000)

            r_scout = provider.route_task({"agent_role": "scout", "goal": "map files"}, dcfg)
            self.assertEqual(r_scout["model"], "qwen4-35b-a3b-512k")
            self.assertEqual(r_scout["fallback_providers"], [])
            self.assertNotIn("reasoning_effort", r_scout)
            self.assertEqual(r_scout["label"], "qwen4:scout")

            r_worker = provider.route_task({"agent_role": "worker", "goal": "mapped edit"}, dcfg)
            self.assertEqual(r_worker["model"], "qwen4-35b-a3b-512k")
            self.assertEqual(r_worker["label"], "qwen4:worker")

            r_coder = provider.route_task({"agent_role": "coder", "goal": "write tests"}, dcfg)
            self.assertEqual(r_coder["model"], "qwen4-35b-a3b-512k")
            self.assertNotIn("reasoning_effort", r_coder)

            r_thinker = provider.route_task({"agent_role": "thinker", "goal": "refactor module"}, dcfg)
            self.assertEqual(r_thinker["model"], "reflection/beam-contributor:free")
            self.assertNotIn("reasoning_effort", r_thinker)

            r_spec = provider.route_task({"agent_role": "specialist", "goal": "hard race"}, dcfg)
            self.assertEqual(r_spec["model"], "deepseek/deepseek-v4.1-flash")

            r_rev = provider.route_task({"agent_role": "reviewer", "goal": "audit diff"}, dcfg)
            self.assertEqual(r_rev["model"], "deepseek/deepseek-v4.1-flash")

            with self.assertRaises(DelegationRouteError):
                provider.route_task({"alias": "sol", "goal": "sneak sol"}, dcfg)

            # Shut down Basalt -> ALL of Basalt's work goes to Flint (same intelligence class).
            # Beam is reserved for thinker-class work and must NOT pick up cheap research.
            srv.shutdown()
            srv.server_close()
            thread.join(timeout=2)
            self.health.invalidate()

            r_scout_off = provider.route_task({"agent_role": "scout", "goal": "map files offline"}, dcfg)
            # Basalt offline falls to the role's declared OFFLINE hop (solar). The removed
            # `local_offline_alias` box used to force this; the per-role hop decides now.
            self.assertEqual(r_scout_off["model"], "upstage/solar-mini-4-5:free")
            self.assertEqual(r_scout_off["label"], "solar:scout(basalt-offline)")

            r_worker_off = provider.route_task({"agent_role": "worker", "goal": "mapped edit offline"}, dcfg)
            self.assertEqual(r_worker_off["model"], "upstage/solar-mini-4-5:free")
            self.assertEqual(r_worker_off["label"], "solar:worker(basalt-offline)")

            # Beam keeps its own task class: the thinker role is unaffected by Basalt going down.
            r_thinker_off = provider.route_task({"agent_role": "thinker", "goal": "refactor module"}, dcfg)
            self.assertEqual(r_thinker_off["model"], "reflection/beam-contributor:free")
            self.assertEqual(r_thinker_off["label"], "beam:thinker")

            # A bare `alias=qwen4` (no role) also degrades to Flint, not Beam.
            r_local_off = provider.route_task({"alias": "qwen4", "goal": "anything"}, dcfg)
            self.assertEqual(r_local_off["model"], "recursive/flint-v1.1:free")

            rt = OrchestrateRuntime(
                store=self.store, get_settings=lambda: load_settings(cfg), health=self.health
            )
            ctx_off = rt.on_pre_llm_call(conversation_id="c_off", user_message="read the repo")["context"]
            self.assertIn("Local Basalt: OFFLINE", ctx_off)
            self.assertIn("skip the local rung", ctx_off)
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
                gates.judge_plan({"gate": "plan", "goal": "Fix auth", "plan": "1. Edit auth.py"}, conversation_id="c1")
            )
            self.assertEqual(res1["verdict"], "change")
            self.assertFalse(res1["edits_unblocked"])
            self.assertEqual(res1["judge_alias"], "sol")
            # A 'change' verdict no longer blocks anything.
            self.assertIsNone(
                runtime.on_pre_tool_call(conversation_id="c1", tool_name="patch",
                                         tool_args={"path": "auth.py", "old_string": "a", "new_string": "b"})
            )

            res2 = json.loads(
                gates.judge_plan(
                    {"gate": "plan", "goal": "Fix auth", "plan": "1. Use hmac.compare_digest"},
                    conversation_id="c1",
                )
            )
            self.assertEqual(res2["verdict"], "run")
            # `edits_unblocked` is now informational: there is no per-edit plan gate.
            self.assertTrue(res2["edits_unblocked"])
            # NO judge budget cap is imposed, so the counter reports UNLIMITED rather than a
            # remaining-today of 0 that used to force the next call onto the fallback.
            self.assertTrue(res2["budget"]["unlimited"], res2["budget"])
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
                gates.judge_check(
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
            # The third fake answer comes from a DIFFERENT provider/model, so the gate reports the
            # judge as unavailable — a fallback for the right reason (it did not answer), never
            # because a plugin-side budget said to skip it.
            self.assertTrue(res3["fallback_used"])
            self.assertIn("unavailable", res3["fallback_reason"])
            self.assertEqual(res3["judge_alias"], "fallback_quota")
            released_fp = res3["fingerprint"]

            # THE REGRESSION THIS TEST USED TO MISS: staging the identical change must not void
            # the release. The old fingerprint hashed `git status` and the staged/unstaged split,
            # so `git add` alone changed it and every real commit was blocked.
            run_git(repo, "add", "-A")
            # Compare the quantity the RELEASE actually stores — `collect_snapshot().fingerprint`,
            # which hashes the captured `git diff HEAD` text. `compute_diff_fingerprint` answers a
            # different question (a tree-level hash) and is kept only as the snapshot's internal
            # consistency probe, so comparing against it here would be comparing two unrelated
            # values and the assertion could never hold.
            _after_add = gitstate.collect_snapshot(
                str(repo), max_diff_chars=load_settings({}).max_diff_chars
            )
            self.assertIsNotNone(_after_add)
            self.assertEqual(
                _after_add.fingerprint[:16], released_fp,
                "staging a byte-identical change must not change the fingerprint",
            )

            # And the commit is therefore allowed WITHOUT any second judge_check call.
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
            # A post-release worktree edit is caught by one of two independent checks: the
            # index/worktree divergence (the edit is unstaged while auth.py is staged) or the
            # content fingerprint. Either is a correct refusal; assert it names a real reason.
            self.assertTrue(
                ("fingerprint mismatch" in blk_void["message"])
                or ("differs from the working tree" in blk_void["message"]),
                blk_void["message"],
            )

            # And the fingerprint check itself still fires when index and worktree agree: stage the
            # sneaky edit so the divergence check passes, and the content hash must catch it.
            subprocess.run(["git", "add", "auth.py"], cwd=repo, capture_output=True)
            blk_fp = runtime.on_pre_tool_call(
                conversation_id="c1",
                tool_name="terminal",
                tool_args={"command": f'git -C "{repo}" commit -m "sneaky2"'},
            )
            self.assertEqual(blk_fp["action"], "block")
            self.assertIn("fingerprint mismatch", blk_fp["message"])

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
        self.assertIn("judge_plan(gate='deadlock')", ctx_4)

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
        # The budget output must name the unit it counts (API requests, not dispatches). "monthly"
        # was a proxy for "mentions the allowance" before the line was made explicit.
        self.assertIn("api requests", cmd.handle("budget", conversation_id="c3").lower())

        errors: list[Exception] = []

        def worker(idx: int) -> None:
            try:
                for step in range(10):
                    self.store.record_alias_dispatch("flint" if idx % 2 == 0 else "beam", 1)
                    self.store.append_ledger("route", worker=idx, step=step, alias="qwen4")
                    self.store.update_conv(f"conv-{idx}", last_failed_command=f"step-{step}")
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])
        counts = self.store.alias_request_counts()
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
            aux_task="judge_sol",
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
            self.assertEqual(r1["model"], "qwen4-35b-a3b-512k")

            tracker.on_subagent_start(
                conversation_id="c-esc",
                child_subagent_id="t1",
                agent_role="worker",
                label="qwen4:worker",
                child_goal="Fix parser bug",
            )
            tracker.on_subagent_stop(
                conversation_id="c-esc",
                child_subagent_id="t1",
                status="failed",
                error="stuck",
                model="qwen4-35b-a3b-512k",
            )
            r2 = provider.route_task(
                {"agent_role": "worker", "goal": "Fix parser bug", "conversation_id": "c-esc"},
                cfg_dict,
            )
            # qwen4 -> beam: flint is NOT a rung, so an escalated retry must not land on it.
            self.assertEqual(r2["model"], "reflection/beam-contributor:free")
            self.assertIn("escalated", r2["label"])

            r3 = provider.route_task(
                {"agent_role": "coder", "goal": "Hard bug", "escalate_from": "flint", "conversation_id": "c-esc"},
                cfg_dict,
            )
            # flint declares `supplemental`, so its climb leaves that category and lands on the
            # next one (main) instead of moving sideways onto another supplemental alias.
            self.assertEqual(r3["model"], "deepseek/deepseek-v4.1-flash")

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
        # This fixture records a flint child; the assertion is about token accounting per route, not
        # about which free alias the offline reroute prefers.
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
        """Flint and Beam are text-only APIs, so an image task must reroute to a vision alias."""
        from orchestrate.health import ProbeResult

        cfg = {"delegation": {"backend": "orchestrate", "backends": {"orchestrate": {}}}}
        health = BasaltHealthMonitor()
        online = ProbeResult(
            url="x", online=True, status_code=200, latency_ms=1, checked_at=0.0
        )
        health.check = lambda *a, **k: online  # type: ignore[assignment]
        provider = OrchestrateDelegationProvider(health=health)
        # Deterministic capability: a unit test must not depend on a live Basalt server. A Basalt
        # alias is vision-capable when its OWN model advertises image input; simulate that here.
        # URL-aware: a reachable endpoint reports the alias's model as vision-capable; the closed-port
        # case below must still resolve to text-only so the reroute path is exercised.
        provider._probe_vision = (  # type: ignore[assignment]
            lambda url, settings, model_id="": "127.0.0.1:9" not in str(url)
        )
        seen: list[dict[str, Any]] = []
        provider._on_route = seen.append  # type: ignore[assignment]

        # coder is a LOCAL role now, and the local alias accepts images, so this never leaves the box
        # and costs nothing. Routing an image task to the paid alias while a free vision model is
        # resident is exactly the waste this guard is meant to prevent.
        r = provider.route_task(
            {"agent_role": "coder", "goal": "read screenshot", "vision_required": True}, cfg
        )
        # The MODEL ID is deliberately not pinned here. `resolve_model()` follows whatever id the
        # rig actually serves (that is its whole job — a hardcoded id 404s after a re-provision), so
        # asserting one exact re-quantisation string makes this test fail every time the rig is
        # re-provisioned and says nothing about vision routing. The invariant under test is: the
        # image task stayed on the local vision alias and was NOT rerouted to a text-only one.
        self.assertTrue(str(r["model"]).startswith("qwen4-35b-a3b"), r["model"])
        self.assertNotIn("flint", str(r["model"]).lower())
        self.assertNotIn("beam", str(r["model"]).lower())
        self.assertNotIn("vision-rerouted", r["label"])
        self.assertFalse(seen[-1]["vision_rerouted"])
        self.assertEqual(seen[-1]["requested_alias"], "qwen4")

        # beam (thinker) -> deepseek, not the 65k local alias
        r = provider.route_task(
            {"agent_role": "thinker", "goal": "read diagram", "vision_required": True}, cfg
        )
        self.assertEqual(r["model"], "deepseek/deepseek-v4.1-flash")
        self.assertTrue(seen[-1]["vision_rerouted"])

        # explicit alias=flint cannot smuggle an image task onto a text-only model
        r = provider.route_task(
            {"alias": "flint", "goal": "ocr this", "vision_required": True}, cfg
        )
        self.assertNotIn(r["model"], {"recursive/flint-v1.1:free", "reflection/beam-contributor:free"})

        # already-vision-capable aliases: deepseek is trusted statically; local is probed, and when
        # the probe cannot CONFIRM image support it must not be assumed capable (that assumption
        # sent an image to a text-only quant and the child had to decode the PNG by hand).
        # The probe reads basalt_health_url directly, so point it at a closed port: this asserts
        # the unconfirmed case deterministically instead of depending on a live dev server.
        seen.clear()
        r = provider.route_task({"alias": "deepseek", "goal": "look", "vision_required": True}, cfg)
        self.assertFalse(seen[-1]["vision_rerouted"], "deepseek")

        unconfirmed_cfg = {
            "delegation": {
                "backend": "orchestrate",
                "backends": {
                    "orchestrate": {"basalt_health_url": "http://127.0.0.1:9/v1/models"}
                },
            }
        }
        seen.clear()
        r = provider.route_task(
            {"alias": "qwen4", "goal": "look", "vision_required": True}, unconfirmed_cfg
        )
        self.assertTrue(seen[-1]["vision_rerouted"], "local must be probed, not assumed")
        self.assertEqual(r["model"], "deepseek/deepseek-v4.1-flash")

        # a text task from coder stays on the local alias: coder is a local role, and Flint is only
        # its overflow when Basalt is offline or full.
        #
        # The occupancy probe is stubbed IDLE here, and the local lease is CLEARED first.
        #
        # Two separate reasons, both real:
        # 1. DEPENDENCE ON LIVE INFRASTRUCTURE. `cfg` names no basalt_health_url, so _probe_load hits
        #    the real /slots endpoint and the assertion passed or failed according to whatever the
        #    machine happened to be generating. It did exactly that — green, then red, no code change.
        # 2. THE LEASE IS PER-PROVIDER STATE. The earlier `alias: qwen4` vision call above claimed the
        #    single local slot for one probe TTL, and a claim is deliberately sticky so two back-to-back
        #    dispatches cannot both land on it. That means the later coder task correctly queues away
        #    from the slot this test itself just took — a correct routing decision that the fixture
        #    has to account for, not a bug to work around.
        from orchestrate.delegation import LoadProbe, LOAD_IDLE

        real_probe = provider._probe_load
        provider._probe_load = lambda *a, **k: LoadProbe(  # type: ignore[assignment]
            LOAD_IDLE, source="slots", slots=1, busy_slots=0)
        provider._local_lease.clear()
        try:
            r = provider.route_task({"agent_role": "coder", "goal": "fix lint"}, cfg)
        finally:
            provider._probe_load = real_probe  # type: ignore[assignment]
        # Not pinned to a quant string: the local resolver follows the id the rig actually serves.
        self.assertTrue(str(r["model"]).startswith("qwen4-35b-a3b"), r["model"])

    def test_aliases_use_providers_that_exist_on_this_host(self) -> None:
        """Guard the model/provider ids against the drift that broke routing."""
        cfg = {"delegation": {"backend": "orchestrate", "backends": {"orchestrate": {}}}}
        aliases = load_settings(cfg).alias_map()
        # Basalt takes bare ids; a `basalt/` prefix 404s on its /v1/chat/completions.
        # The exact id is the RIG's to report (this host serves `qwen4-35b-a3b`); what must hold is
        # that a Basalt alias uses a BARE id. A `basalt/` prefix 404s, and pinning a quant string
        # makes the test fail on every re-provision for a reason that is not a defect.
        self.assertEqual(aliases["qwen4"]["model"], "qwen4-35b-a3b")
        self.assertFalse(aliases["qwen4"]["model"].startswith("basalt/"))
        # Flint/Beam come from Command Code, not OpenRouter, and are text-only.
        for name in ("flint", "beam"):
            self.assertEqual(aliases[name]["provider"], "commandcode", name)
            self.assertFalse(aliases[name]["supports_vision"], name)
        # The vendor-prefixed DeepSeek id is rejected with 400 by the endpoint.
        self.assertEqual(aliases["deepseek"]["model"], "deepseek/deepseek-v4.1-flash")
        self.assertEqual(aliases["deepseek"]["provider"], "commandcode")
        self.assertTrue(aliases["deepseek"]["supports_vision"])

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

        # The banner wording is "THE JUDGE (judge_plan/judge_check) ASKED YOU A QUESTION…". Assert on the
        # load-bearing words and the structure, not a capitalisation that a wording polish changed:
        # the guarantee is that the questions are relayed verbatim, via clarify, and that the model
        # is NOT told to keep building.
        self.assertIn("ASKED YOU A QUESTION", ctx)
        self.assertIn("judge_plan/judge_check", ctx)
        self.assertIn("clarify tool", ctx)
        self.assertIn("drop the legacy", ctx)
        self.assertIn("maintenance window", ctx)
        # Both questions must be enumerated, not summarised into one line.
        self.assertIn("1. Should the migration", ctx)
        self.assertIn("2. Is a 15-minute", ctx)
        # It must NOT tell the model to keep building.
        self.assertNotIn("ACTION REQUIRED: File edits", ctx)

    def test_ask_user_without_questions_still_stops(self) -> None:
        conv = {
            "lane": "high",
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
        base = {"lane": "high", "release_verdict": None,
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
        out = json.loads(gates.judge_plan(
            {"gate": "plan", "goal": "g", "plan": "p", "files": [], "risks": "", "excerpts": ""}
        ))
        self.assertTrue(out["ok"])
        self.assertEqual(out["judge_alias"], "fallback_quota")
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
        out2 = json.loads(gates2.judge_plan(
            {"gate": "plan", "goal": "g", "plan": "p", "files": [], "risks": "", "excerpts": ""}
        ))
        self.assertEqual(out2["judge_alias"], "sol")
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
        out = json.loads(gates.judge_plan(
            {"gate": "plan", "goal": "g", "plan": "p", "files": [], "risks": "", "excerpts": ""}
        ))
        self.assertEqual(out["judge_alias"], "sol", "uncapped gate must actually call Sol")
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
            res = store.reserve_alias_slot("flint", 3)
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
            store.reserve_alias_slot("flint", 5)
        self.assertTrue(store.quota_status("flint", 5)["exhausted"])
        self.assertFalse(store.quota_status("beam", 5)["exhausted"],
                         "beam has its own 1000; flint's usage must not consume it")

    def test_month_rollover_resets_the_allowance(self) -> None:
        store = OrchestrateStore(data_dir=self.tmp / "rollover")
        store.reserve_alias_slot("flint", 2, month="2026-12")
        store.reserve_alias_slot("flint", 2, month="2026-12")
        self.assertTrue(store.quota_status("flint", 2, month="2026-12")["exhausted"])
        self.assertFalse(store.quota_status("flint", 2, month="2027-01")["exhausted"])

    def test_exhaustion_overflows_to_deepseek(self) -> None:
        store = OrchestrateStore(data_dir=self.tmp / "overflow")
        provider = self._provider(store)
        cfg = {"delegation": {"backends": {"orchestrate": {
            "free_alias_monthly_cap": {"flint": 1, "beam": 1},
            "free_alias_cap_overflow": "deepseek",
        }}}}
        first = provider.route_task({"agent_role": "scout", "alias": "flint", "goal": "a"}, cfg)
        self.assertEqual(first["model"], "recursive/flint-v1.1:free")
        second = provider.route_task({"agent_role": "scout", "alias": "flint", "goal": "b"}, cfg)
        self.assertEqual(second["model"], "deepseek/deepseek-v4.1-flash")
        self.assertIn("cap-overflow", second["label"])

    def test_exhaustion_refuses_when_overflow_disabled(self) -> None:
        store = OrchestrateStore(data_dir=self.tmp / "refuse")
        provider = self._provider(store)
        cfg = {"delegation": {"backends": {"orchestrate": {
            "free_alias_monthly_cap": {"flint": 1},
            "free_alias_cap_overflow": "refuse",
        }}}}
        provider.route_task({"agent_role": "scout", "alias": "flint", "goal": "a"}, cfg)
        with self.assertRaises(DelegationRouteError) as cm:
            provider.route_task({"agent_role": "scout", "alias": "flint", "goal": "b"}, cfg)
        self.assertIn("exhausted", str(cm.exception))

    def test_budget_command_shows_monthly_headroom(self) -> None:
        store = OrchestrateStore(data_dir=self.tmp / "cmd")
        cmd = OrchestrateCommand(store=store, get_settings=lambda: load_settings(
            {"delegation": {"backends": {"orchestrate": {
                "free_alias_monthly_cap": {"flint": 1000, "beam": 1000}}}}}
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

    def test_no_edit_is_blocked_by_a_plan_or_scope_gate(self) -> None:
        """The lane advertises 'no plan gate'. A left-over `plan_scope_files` must not block edits.

        This guarded a real regression: `scope_violation` stayed wired after the plan gate was
        removed, so an out-of-list path was still refused while the docs promised it would not be.
        """
        self.store.update_conv(
            "parent", lane="high", plan_scope_files=["only_this.py"],
        )
        for path in ("only_this.py", "some_other_file.py", "src/deep/nested.py"):
            self.assertIsNone(
                self.runtime.on_pre_tool_call(
                    conversation_id="parent", tool_name="write_file", tool_args={"path": path}
                ),
                f"write_file to {path} must not be blocked by a plan/scope gate",
            )

    def test_lane_description_does_not_promise_a_plan_gate(self) -> None:
        """The turn context must describe the gate that exists, not the one that was removed."""
        from orchestrate.rules import build_turn_context
        settings = load_settings(None)
        ctx = build_turn_context(
            conv=self.store.get_conv("parent"),
            budget=self.store.budget_status(0, 0),
            settings=settings,
            unlocked=False,
        )
        # Retired wording must be ABSENT, not merely outnumbered.
        self.assertNotIn("read-only allowlist", ctx)
        self.assertNotIn("gate=plan BEFORE edits", ctx)
        self.assertNotIn("judge_plan gate=plan", ctx)
        # The replacement wording must be on the Lanes line itself.
        lanes_line = next((ln for ln in ctx.splitlines() if ln.startswith("Lanes:")), "")
        self.assertTrue(lanes_line, "turn context must carry a Lanes line")
        self.assertIn("advisory", lanes_line)
        self.assertIn("voids", lanes_line)
        # And the gate block text, when present, states its own scope.
        self.assertIn("workflow control, not a boundary", ctx)

    def test_tool_schema_does_not_advertise_a_blocking_plan_gate(self) -> None:
        """The judge_plan tool description is shown to the model every turn; it must not lie either."""
        from orchestrate.schemas import JUDGE_PLAN_TOOL_SCHEMA

        desc = JUDGE_PLAN_TOOL_SCHEMA["description"]
        gate_desc = JUDGE_PLAN_TOOL_SCHEMA["parameters"]["properties"]["gate"]["description"]
        for text in (desc, gate_desc):
            self.assertNotIn("before editing files", text.lower())
            self.assertNotIn("pre-edit approval", text.lower())
            self.assertIn("advisory", text.lower())

    def test_out_of_scope_write_after_release_voids_the_commit_gate(self) -> None:
        """The invariant behind removing the scope check: a permitted edit still voids a release.

        Removing the per-edit scope gate widens WHAT may be written, not WHETHER a written change
        needs a fresh release. This exercises the real commit gate against a real repo: stage and
        release a genuinely committable change, confirm the commit is allowed, perform an extra
        write the scope gate would formerly have refused, then confirm the same commit is blocked.
        """
        repo = self.tmp / "scope_release_repo"
        repo.mkdir()

        def git(*args: str) -> subprocess.CompletedProcess[str]:
            # check=True: a setup failure must fail the test, not silently produce a fixture that
            # cannot commit (which would make the assertions below vacuous).
            return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)

        git("init", "-q", "-b", "main")
        git("config", "user.email", "t@t.t")
        git("config", "user.name", "t")
        (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
        git("add", "-A")
        git("commit", "-qm", "init")
        base_head = git("rev-parse", "HEAD").stdout.strip()
        self.assertTrue(base_head, "fixture must have a base commit")

        # The reviewed change, STAGED — so the command under test genuinely commits it.
        (repo / "app.py").write_text("x = 2  # reviewed\n", encoding="utf-8")
        git("add", "app.py")
        staged = git("diff", "--cached", "--name-only").stdout.split()
        self.assertIn("app.py", staged, "the reviewed change must actually be staged")

        snap = gitstate.collect_snapshot(
            str(repo), max_diff_chars=load_settings(None).max_diff_chars
        )
        self.assertTrue(snap.has_changes, "collect_snapshot must see the staged change")
        self.store.update_conv(
            "parent", lane="high", plan_scope_files=["app.py"],
            release_verdict="release", release_fingerprint=snap.fingerprint,
            release_repo_path=snap.repo_root,
        )

        commit = f'git -C "{repo}" commit -m "reviewed"'

        # The released, staged change really commits.
        self.assertIsNone(
            self.runtime.on_pre_tool_call(
                conversation_id="parent", tool_name="terminal", tool_args={"command": commit}
            ),
            "the reviewed staged change must be committable",
        )
        done = git("commit", "-m", "reviewed")
        self.assertEqual(done.returncode, 0)
        committed_head = git("rev-parse", "HEAD").stdout.strip()
        self.assertNotEqual(committed_head, base_head, "the commit must have advanced HEAD")

        # Reset to the reviewed-but-uncommitted state so the gate is exercised once more.
        git("reset", "--soft", "HEAD~1")
        self.assertIn("app.py", git("diff", "--cached", "--name-only").stdout.split())

        # A write the removed scope gate WOULD have refused (outside plan_scope_files).
        # It must be permitted as an edit...
        self.assertIsNone(
            self.runtime.on_pre_tool_call(
                conversation_id="parent", tool_name="write_file",
                tool_args={"path": "outside_scope.py", "content": "y = 1\n"},
            ),
            "edits are not gated by scope",
        )
        (repo / "outside_scope.py").write_text("y = 1\n", encoding="utf-8")  # left UNTRACKED

        # ...but it changes the worktree, so the outstanding release must no longer commit.
        blocked = self.runtime.on_pre_tool_call(
            conversation_id="parent", tool_name="terminal", tool_args={"command": commit}
        )
        self.assertIsNotNone(blocked, "an unreviewed write must void the release")
        self.assertEqual(blocked["action"], "block")
        self.assertIn("fingerprint mismatch", blocked["message"])

    def test_legacy_offline_scout_beam_mapping_warns(self) -> None:
        """An installation still on the old `scout: beam` default must be told, not silently stuck."""
        with self.assertWarns(UserWarning) as caught:
            settings = load_settings({"delegation": {"backends": {"orchestrate": {
                "offline_role_aliases": {"scout": "beam"},
            }}}})
        self.assertIn("scout", str(caught.warning))
        # The override is still honoured — we warn, we do not override the operator.
        self.assertEqual(settings.offline_role_aliases["scout"], "beam")

    def test_default_offline_mapping_prefers_solar_over_flint(self) -> None:
        """The shipped default: Basalt-class roles go to the free alias with the bigger window.

        solar (524k) and flint (262k) are the same free, text-only intelligence class, so the tie
        breaks on context: on a long research sweep the difference is one compaction versus three.
        flint remains configured as the second fallback, which is asserted separately.
        """
        defaults = load_settings(None).offline_role_aliases
        for role in ("scout", "worker", "coder"):
            self.assertEqual(defaults[role], "solar", f"{role} should prefer solar")
        self.assertEqual(defaults["thinker"], "beam")
        # The strongest roles still drop to beam, never to a 262k/524k free alias.
        self.assertEqual(defaults["specialist"], "beam")
        self.assertEqual(defaults["reviewer"], "beam")

    def test_flint_is_still_the_second_offline_fallback(self) -> None:
        """Choosing solar first must not orphan flint: it is the backup when solar is unavailable."""
        from orchestrate.delegation import OrchestrateDelegationProvider

        settings = load_settings(None)
        # Only flint configured (solar absent) -> flint must still be selected.
        aliases = {"flint": {"name": "flint", "provider": "commandcode"}}
        picked = OrchestrateDelegationProvider(health=None)._pick_offline_alias(
            "scout", settings, aliases)
        self.assertEqual(picked, "flint")

    def test_index_hidden_by_worktree_cannot_commit_an_unreviewed_version(self) -> None:
        """The hole this closes: stage X, leave approved-looking Y in the worktree.

        `git diff HEAD` compares HEAD to the WORKING TREE, so the fingerprint still matched while
        `git commit` would have recorded the unreviewed staged X.
        """
        repo = self.tmp / "hidden_index_repo"
        repo.mkdir()

        def git(*args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)

        git("init", "-q", "-b", "main")
        git("config", "user.email", "t@t.t")
        git("config", "user.name", "t")
        (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
        git("add", "-A")
        git("commit", "-qm", "init")

        # The APPROVED version, staged and matching the worktree -> release it.
        (repo / "app.py").write_text("x = 2  # approved\n", encoding="utf-8")
        git("add", "app.py")
        snap = gitstate.collect_snapshot(
            str(repo), max_diff_chars=load_settings(None).max_diff_chars
        )
        self.store.update_conv(
            "parent", lane="high", release_verdict="release",
            release_fingerprint=snap.fingerprint, release_repo_path=snap.repo_root,
        )
        commit = f'git -C "{repo}" commit -m "approved"'
        self.assertIsNone(
            self.runtime.on_pre_tool_call(
                conversation_id="parent", tool_name="terminal", tool_args={"command": commit}
            ),
            "the approved, index-matching change must commit",
        )

        # Attacker path: stage something ELSE, then restore the approved text in the worktree.
        (repo / "app.py").write_text("x = 99  # UNREVIEWED\n", encoding="utf-8")
        git("add", "app.py")
        (repo / "app.py").write_text("x = 2  # approved\n", encoding="utf-8")

        # The worktree-vs-HEAD fingerprint still matches the release...
        #
        # Compare against the SAME quantity the release stores: `collect_snapshot().fingerprint`
        # hashes the captured diff text. `compute_diff_fingerprint` answers a different question
        # (a tree-level hash) and is retained only as the snapshot's internal consistency probe, so
        # asserting on it here would be comparing two unrelated values.
        live_snap = gitstate.collect_snapshot(
            str(repo), max_diff_chars=load_settings(None).max_diff_chars
        )
        self.assertIsNotNone(live_snap)
        self.assertEqual(live_snap.fingerprint, snap.fingerprint,
                         "precondition: the worktree fingerprint is unchanged")

        # ...but the commit must be refused because the index carries other content.
        blocked = self.runtime.on_pre_tool_call(
            conversation_id="parent", tool_name="terminal", tool_args={"command": commit}
        )
        self.assertIsNotNone(blocked, "a staged/working-tree divergence must be refused")
        self.assertEqual(blocked["action"], "block")
        self.assertIn("differs from the working tree", blocked["message"])

    def test_tracked_deletion_and_staged_addition_after_release_are_caught(self) -> None:
        """A deletion or a freshly staged file after release must not ride an old approval."""
        repo = self.tmp / "del_add_repo"
        repo.mkdir()

        def git(*args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)

        git("init", "-q", "-b", "main")
        git("config", "user.email", "t@t.t")
        git("config", "user.name", "t")
        (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
        (repo / "other.py").write_text("keep = 1\n", encoding="utf-8")
        git("add", "-A")
        git("commit", "-qm", "init")

        (repo / "app.py").write_text("x = 2\n", encoding="utf-8")
        git("add", "app.py")
        snap = gitstate.collect_snapshot(
            str(repo), max_diff_chars=load_settings(None).max_diff_chars
        )
        self.store.update_conv(
            "parent", lane="high", release_verdict="release",
            release_fingerprint=snap.fingerprint, release_repo_path=snap.repo_root,
        )
        commit = f'git -C "{repo}" commit -m "x"'

        # A tracked DELETION staged after release: both worktree and index change, so the
        # fingerprint must move and the commit must be refused.
        git("rm", "-q", "other.py")
        blocked = self.runtime.on_pre_tool_call(
            conversation_id="parent", tool_name="terminal", tool_args={"command": commit}
        )
        self.assertIsNotNone(blocked, "a tracked deletion after release must void it")
        self.assertEqual(blocked["action"], "block")

        # Restore, re-release, then stage an extra untracked file: the new untracked content is in
        # the fingerprint, so this must be refused too.
        git("reset", "-q", "--hard", "HEAD")
        (repo / "app.py").write_text("x = 2\n", encoding="utf-8")
        git("add", "app.py")
        snap2 = gitstate.collect_snapshot(
            str(repo), max_diff_chars=load_settings(None).max_diff_chars
        )
        self.store.update_conv(
            "parent", lane="high", release_verdict="release",
            release_fingerprint=snap2.fingerprint, release_repo_path=snap2.repo_root,
        )
        (repo / "added.py").write_text("new = 1\n", encoding="utf-8")
        git("add", "added.py")
        blocked2 = self.runtime.on_pre_tool_call(
            conversation_id="parent", tool_name="terminal", tool_args={"command": commit}
        )
        self.assertIsNotNone(blocked2, "a newly staged file after release must void it")
        self.assertEqual(blocked2["action"], "block")

    def test_git_failure_blocks_the_commit_instead_of_allowing_it(self) -> None:
        """A FAILED git diff must not hash identically to a SUCCESSFUL empty diff.

        ``_hash_worktree`` hashed ``git diff HEAD`` stdout unconditionally. A failed git
        invocation also yields empty stdout, so "git could not tell us what changed" collapsed
        into "nothing changed" — the classic fail-open. The failure is now folded into the hash.
        """
        from orchestrate import gitstate as gs

        repo = self.tmp / "failopen_repo"
        repo.mkdir()

        def git(*args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)

        git("init", "-q", "-b", "main")
        git("config", "user.email", "t@t.t")
        git("config", "user.name", "t")
        (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
        git("add", "-A")
        git("commit", "-qm", "init")

        # Clean tree: a SUCCESSFUL diff that legitimately reports nothing.
        h_clean = hashlib.sha256()
        gs._hash_worktree(str(repo), h_clean)

        # Same repo, but git fails and emits empty stdout — indistinguishable from "clean".
        real = gs._run_git

        def broken(args, cwd, timeout=15):
            if "diff" in args:
                return subprocess.CompletedProcess(
                    args=args, returncode=128, stdout="", stderr="fatal: simulated failure"
                )
            return real(args, cwd, timeout)

        h_broken = hashlib.sha256()
        gs._run_git = broken
        try:
            gs._hash_worktree(str(repo), h_broken)
        finally:
            gs._run_git = real

        self.assertNotEqual(
            h_clean.hexdigest(), h_broken.hexdigest(),
            "a failed git diff must not hash the same as a genuine empty diff (fail open)",
        )

    def test_git_run_never_raises_on_timeout_or_missing_binary(self) -> None:
        """_run_git runs inside a hook; it must return a failure, never propagate an exception."""
        from orchestrate import gitstate as gs

        # A non-existent cwd makes subprocess raise, which _run_git must absorb.
        result = gs._run_git(["status"], cwd=str(self.tmp / "does_not_exist_at_all"))
        self.assertIsInstance(result, subprocess.CompletedProcess)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")

    def test_bare_push_without_branch_is_bound_to_head(self) -> None:
        """`git push` names no branch, so it pushes HEAD.

        The bare form used to skip SHA verification entirely (branch was None), letting an
        unreleased newer commit ride an old approval.
        """
        repo = self.tmp / "barepush_repo"
        repo.mkdir()

        def git(*args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)

        git("init", "-q", "-b", "main")
        git("config", "user.email", "t@t.t")
        git("config", "user.name", "t")
        (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
        git("add", "-A")
        git("commit", "-qm", "one")
        approved = git("rev-parse", "HEAD").stdout.strip()

        # A newer, UNRELEASED commit on top.
        (repo / "a.py").write_text("x = 2\n", encoding="utf-8")
        git("add", "-A")
        git("commit", "-qm", "two")

        # `git push` and `git push origin` must both be refused now.
        for cmd in ("git push", "git push origin"):
            problem = rules.push_authorization_problem(cmd, str(repo), approved)
            self.assertIsNotNone(problem, f"`{cmd}` pushed unreleased HEAD without authorization")

        # And the exact released SHA is still allowed when it IS head.
        head_now = git("rev-parse", "HEAD").stdout.strip()
        self.assertIsNone(rules.push_authorization_problem("git push", str(repo), head_now))

    def test_push_does_not_accept_a_longer_or_unrelated_sha(self) -> None:
        """Approval must not be satisfied by a SHA that isn't the pushed commit.

        A SHORT sha that genuinely prefixes the head is legitimate and must be allowed; what must
        NOT be allowed is a value longer than the head, or an unrelated commit. The old check used
        ``approved.startswith(head)`` too, which let a fabricated longer string authorize a push.
        """
        repo = self.tmp / "prefix_repo"
        repo.mkdir()

        def git(*args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)

        git("init", "-q", "-b", "main")
        git("config", "user.email", "t@t.t")
        git("config", "user.name", "t")
        (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
        git("add", "-A")
        git("commit", "-qm", "one")
        git("remote", "add", "origin", "https://example.com/r.git")
        real_head = git("rev-parse", "HEAD").stdout.strip()

        # A genuine short prefix of this commit IS that commit — allowed, by design.
        self.assertIsNone(
            rules.push_authorization_problem("git push origin main", str(repo), real_head[:7])
        )
        # Longer than the head: cannot be a prefix of it, so it must be refused.
        self.assertIsNotNone(
            rules.push_authorization_problem("git push origin main", str(repo), real_head + "ffff")
        )
        # An unrelated commit id must be refused.
        self.assertIsNotNone(
            rules.push_authorization_problem("git push origin main", str(repo), "0" * 40)
        )

    def test_health_treats_non_2xx_as_offline(self) -> None:
        """A reachable-but-not-ready endpoint must route AWAY from Basalt, not toward it.

        4xx used to count as online (both in the urllib-error path and the success path), so a
        wrong path, an auth failure, or a rate limit reported Basalt as up and dispatched local
        work at an endpoint that could not serve it.
        """
        import http.server as hs
        import socketserver
        import threading

        class Handler(hs.BaseHTTPRequestHandler):
            code = 404

            def do_GET(self):  # noqa: N802
                self.send_response(Handler.code)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"error":"nope"}')

            def log_message(self, *a):  # silence
                return

        srv = socketserver.TCPServer(("127.0.0.1", 0), Handler)
        port = srv.server_address[1]
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            monitor = BasaltHealthMonitor()
            for code in (404, 401, 403, 429):
                Handler.code = code
                monitor.invalidate()
                res = monitor.check(f"http://127.0.0.1:{port}/v1/models", force=True, timeout_s=2.0)
                self.assertFalse(res.online, f"HTTP {code} must not count as online")
                self.assertEqual(res.status_code, code)

            # And a genuine 200 is still online.
            Handler.code = 200
            monitor.invalidate()
            res = monitor.check(f"http://127.0.0.1:{port}/v1/models", force=True, timeout_s=2.0)
            self.assertTrue(res.online, "HTTP 200 must count as online")
        finally:
            srv.shutdown()
            srv.server_close()
            thread.join(timeout=2)

    def test_monthly_cap_disk_failure_does_not_break_dispatch(self) -> None:
        """A locked/unwritable budget file must not become a total dispatch outage.

        ``reserve_alias_slot`` raises PermissionError after retrying; that used to escape
        ``_apply_monthly_cap`` and fail the whole route, so a bookkeeping problem stopped all work.
        """
        from orchestrate.health import ProbeResult

        cfg = {
            "delegation": {
                "backend": "orchestrate",
                "backends": {
                    "orchestrate": {
                        "free_alias_monthly_cap": {"flint": 5},
                        "free_alias_cap_overflow": "deepseek",
                    }
                },
            }
        }
        health = BasaltHealthMonitor()
        health.check = lambda *a, **k: ProbeResult(
            url="x", online=False, status_code=None, latency_ms=1, checked_at=0.0, error="off"
        )
        store = mock.MagicMock()
        store.reserve_alias_slot.side_effect = PermissionError("budget.json is locked")
        provider = OrchestrateDelegationProvider(health=health, quota=store)

        # Must NOT raise: the free alias is still usable, the cap is simply unenforced for now.
        # Asserted on the ALIAS, not a model id: which free alias wins the offline reroute is a
        # separate policy (solar, then flint) and this test is about a bookkeeping failure.
        r = provider.route_task({"agent_role": "coder", "goal": "do work"}, cfg)
        self.assertEqual(r["label"].split(":")[0], "solar")

    def test_ledger_rotation_creates_dot1_and_hydrates_the_whole_window(self) -> None:
        """Rotation must produce .1/.2/.3 — and hydration must find what rotation wrote.

        The old shift used src=".jsonl.{i}" for i>1 and src=".jsonl" for i==1, moving the ACTIVE
        file straight to .2 and never creating .1 at all. Files ended up as .2/.3/.4 while
        `_hydrate_recent_window` scans .1/.2/.3, so the newest backup was invisible across a
        restart and /tokens 24h undercounted.
        """
        import time as _time

        from orchestrate.telemetry.config import TelemetryConfig
        from orchestrate.telemetry.ledger import TelemetryLedger, _AsyncJsonlWriter

        d = self.tmp / "ledger_rot"
        d.mkdir()
        log = d / "telemetry.jsonl"

        w = _AsyncJsonlWriter(log, max_bytes=1500, backups=3)
        for i in range(120):
            w.write({
                "type": "api_call", "ts": _time.time(), "route_key": f"r{i}", "label": "L",
                "model": "m", "kind": "orchestrator", "in_new": 10, "cache_read": 0,
                "cache_write": 0, "out": 1, "reasoning": 0,
            })
        w.close()

        names = {p.name for p in d.iterdir()}
        self.assertIn("telemetry.jsonl.1", names,
                      f"rotation must create .jsonl.1 (newest backup); got {sorted(names)}")
        # No gaps: hydration scans exactly .1/.2/.3.
        for i in (1, 2, 3):
            self.assertIn(f"telemetry.jsonl.{i}", names, f"missing backup .{i}")

        on_disk = sum(
            sum(1 for ln in p.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip())
            for p in d.iterdir() if p.is_file()
        )

        cfg = TelemetryConfig(data_dir=d)
        led = TelemetryLedger(cfg)
        try:
            hydrated = len(led._window_events)
        finally:
            led.close()
        self.assertEqual(hydrated, on_disk,
                         f"hydration must restore every on-disk record ({hydrated}/{on_disk})")

    def test_hydration_survives_a_non_object_jsonl_line(self) -> None:
        """A syntactically valid non-object line must be skipped, not abort the whole window.

        `float(ev.get("ts", 0))` ran in the same try as json.loads, so a line of `[]` or `123`
        raised AttributeError — which that except clause did not catch — and killed hydration for
        every record after it.
        """
        from orchestrate.telemetry.config import TelemetryConfig
        from orchestrate.telemetry.ledger import TelemetryLedger

        d = self.tmp / "ledger_hyd"
        d.mkdir()
        now = __import__("time").time()

        def rec(key: str, ts) -> str:
            return (
                '{"type":"api_call","ts":%s,"route_key":"%s","label":"L","model":"m",'
                '"kind":"orchestrator","in_new":1,"cache_read":0,"cache_write":0,"out":1,'
                '"reasoning":0}' % (ts if isinstance(ts, str) and ts == "NOTNUM" else repr(ts), key)
            )

        lines = [
            rec("a", now),
            "[]",                      # valid JSON, not an object
            "123",                     # valid JSON, not an object
            '"just a string"',         # valid JSON, not an object
            '{"type":"api_call","ts":"not-a-number","route_key":"b"}',
            rec("c", now),
        ]
        (d / "telemetry.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")

        led = TelemetryLedger(TelemetryConfig(data_dir=d))
        try:
            hydrated = len(led._window_events)
        finally:
            led.close()
        self.assertEqual(hydrated, 2, "the two valid records must survive the junk lines")

    def test_budget_reset_preserves_monthly_quota_usage(self) -> None:
        """`/orchestrate budget reset` must NOT zero the provider-side monthly quota counters.

        reset_budget rebuilt the payload without `alias_requests_month`, so a routine Sol-counter
        reset silently put flint/beam back to 0/1000 and the next 1000 requests overshot the real
        provider quota. It is not a spend counter; it mirrors what the provider has already metered.
        """
        store = OrchestrateStore(data_dir=str(self.tmp / "budget_store"))
        store.reserve_alias_slot("flint", 1000)
        store.reserve_alias_slot("flint", 1000)
        before = store.quota_status("flint", 1000)
        self.assertEqual(before["used"], 2)

        store.reset_budget(include_aliases=False)

        after = store.quota_status("flint", 1000)
        self.assertEqual(after["used"], 2, "monthly quota usage must survive a budget reset")

        # Even the fuller reset must not touch it: only an explicit month rollover should.
        store.reset_budget(include_aliases=True)
        self.assertEqual(store.quota_status("flint", 1000)["used"], 2)

    def test_clustered_short_push_flags_are_refused(self) -> None:
        """`git push -fu` is a force-push; whole-token matching let it through.

        `flag in _UNSAFE_PUSH_FLAGS` compared complete tokens, so clustered short flags never
        equalled `-f`/`-u`/`-d` and were silently authorized. Reproduced end-to-end on a real repo
        during review: `git push -fu origin master` actually rewrote the remote.
        """
        repo = self.tmp / "shortflag_repo"
        repo.mkdir()

        def git(*args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)

        git("init", "-q", "-b", "main")
        git("config", "user.email", "t@t.t")
        git("config", "user.name", "t")
        (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
        git("add", "-A")
        git("commit", "-qm", "one")
        git("remote", "add", "origin", "https://example.com/r.git")
        head = git("rev-parse", "HEAD").stdout.strip()
        repo_s = str(repo)

        for cmd in (
            "git push -fu origin main",
            "git push -uf origin main",
            "git push -fq origin main",
            "git push -dfu origin main",
            "git push -f origin main",
            "git push --force origin main",
            "git push --force-with-lease origin main",
        ):
            self.assertIsNotNone(
                rules.push_authorization_problem(cmd, repo_s, head),
                f"`{cmd}` must be refused as unsafe",
            )

        # A benign short flag cluster (`-q` quiet, `-v` verbose) is still allowed.
        self.assertIsNone(rules.push_authorization_problem("git push -qv origin main", repo_s, head))

    def test_sol_alias_is_reachable_through_a_role_like_any_other_alias(self) -> None:
        """A role map naming Sol routes to Sol: the entry is spawnable, not banned by name.

        Only an entry that declares `single_shot` may be refused, so a role pointing at the shipped
        judge alias works — the old name-based ban is gone.
        """
        aliases = [
            {"name": "flint", "provider": "commandcode", "model": "recursive/flint-v1.1:free"},
            {"name": "sol", "provider": "openai-codex", "model": "gpt-6.2-sol"},
        ]
        health = BasaltHealthMonitor()
        health.check = lambda *a, **k: None
        provider = OrchestrateDelegationProvider(health=health)

        cfg = {"delegation": {"backend": "orchestrate", "backends": {"orchestrate": {
            "aliases": aliases, "role_default_aliases": {"specialist": "sol"},
        }}}}
        route = provider.route_task({"agent_role": "specialist", "goal": "x"}, cfg)
        self.assertEqual(route["provider"], "openai-codex")
        self.assertEqual(route["model"], "gpt-6.2-sol")

    def test_malformed_telemetry_config_does_not_raise_at_attach(self) -> None:
        """One bad number must not take the whole telemetry subsystem down.

        Every coercion was `caster(merged.get(key, default))` unguarded, so `loop_repeat_threshold:
        "3x"` or `cache_ttl_seconds: "5s"` raised during attach and telemetry never loaded.
        """
        from orchestrate.telemetry.config import TelemetryConfig

        cfg = TelemetryConfig.from_mapping({
            "loop_repeat_threshold": "3x",
            "loop_oscillation_window": "auto",
            "cache_ttl_seconds": "5s",
            "max_log_bytes": "big",
            "rolling_window_seconds": None,
            "default_context_length": "lots",
        })
        self.assertEqual(cfg.loop_repeat_threshold, TelemetryConfig.loop_repeat_threshold)
        self.assertEqual(cfg.cache_ttl_seconds, TelemetryConfig.cache_ttl_seconds)

        # Clamping and valid values are unaffected.
        self.assertEqual(TelemetryConfig.from_mapping({"loop_repeat_threshold": 0}).loop_repeat_threshold, 1)
        self.assertEqual(TelemetryConfig.from_mapping({"loop_repeat_threshold": 7}).loop_repeat_threshold, 7)

    def test_subagent_outcome_does_not_create_an_unknown_route_row(self) -> None:
        """`subagent_stop` sends no model; the outcome must land on the child's real route.

        Defaulting to "unknown" created a SECOND route row (`Subagent: scout (unknown)`, 0 tokens)
        beside the real `subagent:scout:<model>` row that holds the tokens, so one child's
        telemetry was split across two rows and /tokens reported both.
        """
        from orchestrate.telemetry.config import TelemetryConfig
        from orchestrate.telemetry.ledger import TelemetryLedger

        led = TelemetryLedger(TelemetryConfig(data_dir=self.tmp / "unknownroute"))
        try:
            led.on_session_start("s1", conversation_id="c1")
            led.record_api_call(
                session_id="s1", conversation_id="c1",
                subagent_id="child-1", parent_session_id="s1", route_label="scout",
                model="deepseek/deepseek-v4.1-flash", kind="subagent",
                usage_raw={"prompt_cache_miss_tokens": 100, "completion_tokens": 10},
            )
            led.record_subagent_outcome(
                parent_session_id="s1", conversation_id="c1",
                child_session_id="child-1", child_subagent_id=None,
                route_label="scout", model=None, ok=True,
            )
            snap = led.snapshot(session_id="s1", conversation_id="c1", window="session")
            keys = [r["route_key"] for r in snap["routes"]]
            self.assertFalse([k for k in keys if k.endswith(":unknown")], keys)
            self.assertTrue(any("deepseek" in k for k in keys), keys)
        finally:
            led.close()

    def test_recovered_defects_batch(self) -> None:
        """Regressions for the defects recovered from the parallel review."""
        # --- gate: equals-form git-dir and newline separators were invisible -------------
        for cmd in (
            "git --git-dir=/repo/.git push",
            "git --work-tree=/r commit -m x",
            "git add -A\ngit push origin main",
            "cd x\ngit commit -m y",
        ):
            self.assertTrue(
                rules.is_git_push(cmd) or rules.is_git_commit(cmd),
                f"gate must see {cmd!r}",
            )

        # --- gate: multi-segment and +refspec force --------------------------------------
        repo = self.tmp / "rec_repo"
        repo.mkdir()

        def git(*a: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(["git", *a], cwd=repo, check=True, capture_output=True, text=True)

        git("init", "-q", "-b", "main")
        git("config", "user.email", "t@t.t")
        git("config", "user.name", "t")
        (repo / "a.py").write_text("x=1\n", encoding="utf-8")
        git("add", "-A")
        git("commit", "-qm", "one")
        git("remote", "add", "origin", "https://example.com/r.git")
        head = git("rev-parse", "HEAD").stdout.strip()
        rp = str(repo)

        for cmd in (
            "git push origin main && git push -f origin main",
            "git push origin main; git push --all",
            "git push +master",
            "git push origin +main",
        ):
            self.assertIsNotNone(rules.push_authorization_problem(cmd, rp, head), cmd)
        # A harmless commit message containing "push" must not block the real push.
        self.assertIsNone(
            rules.push_authorization_problem('git commit -m "push fix" && git push origin main', rp, head)
        )

        # --- delegation: the overflow target is metered ----------------------------------
        calls: list[str] = []

        def reserve(alias: str, cap: int, period: str = "month") -> dict:
            # `period` is part of the real signature: flint and beam are capped PER DAY, so the
            # dispatch path must be able to ask for a day window or it silently books a day's usage
            # into a month's bucket.
            calls.append(alias)
            granted = alias != "flint"
            return {"granted": granted, "alias": alias, "month": "2026-12", "bucket": "2026-12",
                    "period": period, "used": 1, "cap": cap, "resets": "2026-13-01"}

        store = mock.MagicMock()
        store.reserve_alias_slot.side_effect = reserve
        prov = OrchestrateDelegationProvider(health=BasaltHealthMonitor(), quota=store)
        prov._health.check = lambda *a, **k: __import__(
            "orchestrate.health", fromlist=["ProbeResult"]
        ).ProbeResult(url="x", online=False, status_code=None, latency_ms=1,
                      checked_at=0.0, error="off")
        cfg = {"delegation": {"backend": "orchestrate", "backends": {"orchestrate": {
            "aliases": [{"name": "flint", "provider": "c", "model": "f"},
                      {"name": "beam", "provider": "c", "model": "b"}],
            "free_alias_monthly_cap": {"flint": 1, "beam": 100},
            "free_alias_cap_overflow": "beam"}}}}
        prov.route_task({"agent_role": "coder", "goal": "t"}, cfg)
        self.assertIn("beam", calls, "the overflow alias must also be reserved")

        # --- delegation: refuse an image when no alias can accept one ---------------------
        from orchestrate.delegation import DelegationRouteError

        cfg_tonly = {"delegation": {"backend": "orchestrate", "backends": {"orchestrate": {
            "aliases": [{"name": "flint", "provider": "c", "model": "f", "supports_vision": False}]}}}}
        with self.assertRaises(DelegationRouteError):
            OrchestrateDelegationProvider(health=BasaltHealthMonitor()).route_task(
                {"alias": "flint", "goal": "img", "vision_required": True}, cfg_tonly
            )

        # --- settings: cap merge, block extraction, window, bool coercion ----------------
        from orchestrate.settings import load_settings as _ls

        self.assertEqual(_ls({"free_alias_monthly_cap": {"flint": 250}}).free_alias_monthly_cap["beam"], 1000)
        self.assertEqual(
            _ls({"free_alias_monthly_cap": {"flint": "1000 req"}}).free_alias_monthly_cap["flint"], 1000,
            "an unparseable cap must keep the default, not become unmetered",
        )
        self.assertEqual(_ls({"free_alias_monthly_cap": {"flint": 50}}).free_alias_monthly_cap["flint"], 50)
        from orchestrate.settings import normalize_legacy_keys as _nlk

        self.assertNotIn(
            "local_context_window",
            _nlk({"local_context_window": 131072}),
            "the removed local context override must be migrated out of the block",
        )
        self.assertFalse(_ls({"enabled_by_default": "false"}).enabled_by_default)

        # --- store: null keys repaired, resets follows the requested month ---------------
        d = self.tmp / "nullstate"
        d.mkdir()
        (d / "state.json").write_text('{"aliases": null, "conversations": null}', encoding="utf-8")
        st = OrchestrateStore(data_dir=str(d))
        st.get_conv("c1")  # must not raise

        st2 = OrchestrateStore(data_dir=str(self.tmp / "monstate"))
        # Every provider here resets on the 4th, not the 1st. Asserting the 1st made the label three
        # days early, telling an operator they had headroom they did not have.
        self.assertEqual(st2.quota_status("flint", 10, month="2027-01")["resets"], "2027-02-04")
        self.assertEqual(st2.quota_status("flint", 10, month="2027-12")["resets"], "2028-01-04")

        # --- health: a malformed url is offline, not an exception ------------------------
        mon = BasaltHealthMonitor()
        for bad in ("not a url", "http://[::1/v1", ""):
            self.assertFalse(mon.check(bad, force=True, timeout_s=1).online, bad)

    def test_status_shows_the_effective_offline_routes_not_a_stale_label(self) -> None:
        """Status must name the real reroute map while Basalt is down.

        It used to print a hardcoded 'OFFLINE -> Beam/Flint' string, which went stale as soon as
        the ladder was re-aliased (scout moved from Beam to Flint) and never reflected an
        `offline_role_aliases` override. The user saw 'Beam/Flint' and could not tell what would
        actually be used.
        """
        from orchestrate.commands import OrchestrateCommand
        from orchestrate.health import ProbeResult
        from orchestrate.settings import load_settings as _ls

        settings = _ls(None)
        health = BasaltHealthMonitor()
        health.check = lambda url, **kw: ProbeResult(
            url=url, online=False, status_code=None, latency_ms=1, checked_at=0.0, error="forced off"
        )
        out = OrchestrateCommand(
            store=self.store, get_settings=lambda: settings, health=health
        ).handle("status", conversation_id="c-status")

        # The stale label is gone.
        self.assertNotIn("Beam/Flint", out)
        self.assertNotIn("OFFLINE -> Beam", out)

        # Every role->alias the router will really use is named.
        self.assertIn("Basalt offline reroutes:", out)
        for role, alias in (settings.offline_role_aliases or {}).items():
            self.assertIn(f"{role} -> {alias}", out)

        # scout must be shown on flint, not beam — the exact drift the user hit.
        self.assertIn("scout -> solar", out)
        self.assertIn("thinker -> beam", out)

        # And the two counters are labelled so they cannot be read as contradicting.
        self.assertIn("Dispatches (lifetime):", out)
        # The line now names the unit it counts (API requests, not dispatches) — see
        # test_cli_and_dashboard_report_the_same_free_alias_usage for why that distinction matters.
        # flint and beam are capped PER DAY, so the label is "today"; a monthly label was the bug.
        self.assertIn("API requests today", out)

    def test_probe_offline_reports_the_effective_route_map(self) -> None:
        """The probe must name the routes actually in force, including operator overrides.

        Basalt is force-marked OFFLINE here: this asserts the message content, so it must not
        depend on whether a real server happens to be listening on the dev machine.
        """
        from orchestrate.commands import OrchestrateCommand
        from orchestrate.health import ProbeResult
        from orchestrate.settings import load_settings as _ls

        settings = _ls(None)
        health = BasaltHealthMonitor()
        health.check = lambda url, **kw: ProbeResult(
            url=url, online=False, status_code=None, latency_ms=1, checked_at=0.0, error="forced offline"
        )
        cmd = OrchestrateCommand(
            store=self.store,
            get_settings=lambda: settings,
            health=health,
        )
        out = cmd.handle("probe", conversation_id="c-probe")
        self.assertIn("Basalt OFFLINE", out)
        self.assertIn("Effective offline routes:", out)
        for role, alias in (settings.offline_role_aliases or {}).items():
            self.assertIn(f"{role}->{alias}", out)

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
        alias, escalated = tracker.resolve_route(
            session_id="p1", conversation_id="p1",
            task={"goal": "map files"}, requested_alias="qwen4", role_hint="scout",
        )
        self.assertTrue(escalated, "a failed child must escalate its retry")
        # qwen4 -> beam is one rung now. flint is an ALTERNATIVE to qwen4, not a rung, so promoting
        # a failed local task INTO it would re-run the same intelligence class on a metered alias.
        self.assertEqual(alias, "beam")

    def test_unknown_alias_does_not_jump_to_the_top(self) -> None:
        from orchestrate.telemetry import TaskEscalationTracker, TelemetryConfig, TelemetryLedger

        cfg = TelemetryConfig(data_dir=self.tmp / "j")
        ledger = TelemetryLedger(cfg)
        self.addCleanup(ledger.close)
        tracker = TaskEscalationTracker(cfg, ledger)
        # A bare role name must resolve through its default alias, never the ladder's end.
        self.assertEqual(tracker.next_alias("scout"), "beam")
        self.assertIsNone(tracker.next_alias("deepseek"))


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




class AuditFollowUpTests(unittest.TestCase):
    """Defects an adversarial review found in the previous round of fixes.

    Each test names the measured behaviour it prevents, because every one of these was a SILENT
    failure: a wrong number in a view, a bypass the gate did not see, or a legit action refused.
    """

    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(dir=str(pathlib.Path(tempfile.gettempdir()))))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_quota_status_reads_the_window_the_cap_is_measured_over(self) -> None:
        """A daily cap reported from the monthly bucket said 0 used and NOT exhausted.

        Measured: after four reservations against cap=3, `quota_status` returned used=0,
        exhausted=False. `_next_overflow_alias` trusts that, so it picked an alias that was already
        spent and the overflow reroute failed at the provider.
        """
        root = str(pathlib.Path(__file__).resolve().parent.parent)
        if root not in sys.path:
            sys.path.insert(0, root)
        from orchestrate.store import OrchestrateStore

        st = OrchestrateStore(data_dir=str(self.tmp))
        for _ in range(3):
            st.reserve_alias_slot("flint", 3, period="day")
        fourth = st.reserve_alias_slot("flint", 3, period="day")
        self.assertFalse(fourth["granted"], "the 4th reservation must be refused against a cap of 3")

        qs = st.quota_status("flint", 3, period="day")
        self.assertEqual(qs["used"], 3, "a daily-capped alias must report its DAY usage")
        self.assertTrue(qs["exhausted"], "3/3 today is exhausted")
        self.assertEqual(st.quota_status("flint", 3, period="month")["used"], 0,
                         "the monthly window must not see the daily reservations")

    def test_corrupt_cap_counter_fails_closed(self) -> None:
        """An unreadable spent-count must not be read as ZERO.

        `alias_requests_month: {"2026-12": {"flint": "1000+"}}` was read as 0, so a fresh 1000
        requests were granted and 999 reported remaining. Against a provider cap that spends quota
        the user does not have.
        """
        root = str(pathlib.Path(__file__).resolve().parent.parent)
        if root not in sys.path:
            sys.path.insert(0, root)
        from orchestrate.store import OrchestrateStore

        st = OrchestrateStore(data_dir=str(self.tmp))
        # The corrupt value must sit in the bucket this alias ACTUALLY reads. flint is capped per
        # DAY, so writing `alias_requests_month` puts the junk somewhere nothing looks — the test
        # would then "pass" against fail-open behaviour because the read never happened at all.
        day = time.strftime("%Y-%m-%d")
        (self.tmp / "budget.json").write_text(
            json.dumps({"alias_requests_day": {day: {"flint": "1000+"}}}), encoding="utf-8")
        res = st.reserve_alias_slot("flint", 1000)
        self.assertEqual(res["period"], "day", "flint is a daily-capped alias")
        self.assertFalse(res["granted"],
                         "an unreadable counter must assume the cap is spent, not reset it")
        self.assertGreaterEqual(res["used"], 1000)

        # The same junk in the bucket a MONTHLY alias reads must also fail closed there.
        (self.tmp / "budget.json").write_text(
            json.dumps({"alias_requests_month": {time.strftime("%Y-%m"): {"deepseek": "9e9+"}}}),
            encoding="utf-8")
        res = st.reserve_alias_slot("deepseek", 500, period="month")
        self.assertFalse(res["granted"], "unreadable must fail closed on any period")

    def test_non_finite_counters_degrade_instead_of_raising(self) -> None:
        """`int(inf)` raises OverflowError, which `except ValueError` does not catch.

        `json.loads('{"total": 1e999}')` produces inf, so one such byte re-bricked
        on_pre_llm_call on EVERY turn — the exact failure the coercion was added to prevent.
        """
        root = str(pathlib.Path(__file__).resolve().parent.parent)
        if root not in sys.path:
            sys.path.insert(0, root)
        from orchestrate import rules, store

        for value in (float("inf"), float("-inf"), float("nan"), "1e999", "inf", "-inf"):
            self.assertEqual(rules._coerce_counter(value), 0, f"rules: {value!r}")
            self.assertEqual(store._as_int(value), 0, f"store: {value!r}")

        from orchestrate.settings import load_settings

        for field in ("consecutive_failures", "stop_count"):
            conv = {"lane": "high", "conversation_id": "c1", field: float("inf")}
            try:
                rules.build_turn_context(conv, {}, load_settings(None), True)
            except Exception as exc:                      # noqa: BLE001 - the assertion
                self.fail(f"build_turn_context raised on {field}=inf: {type(exc).__name__}")

    def test_rebase_exec_attached_payloads_are_gated_and_other_tools_are_not(self) -> None:
        """`git rebase -x"CMD"` ran ungateed, while `rg -x "git commit"` demanded a release.

        Both directions were wrong and both were live: the attached form commits with no verdict,
        and merely SEARCHING for the words "git commit" was blocked as a commit.
        """
        root = str(pathlib.Path(__file__).resolve().parent.parent)
        if root not in sys.path:
            sys.path.insert(0, root)
        from orchestrate import rules

        gated = (
            'git rebase -x"git commit --allow-empty -m X" HEAD~2',
            "git rebase -x'git commit --amend' HEAD~3",
            'git rebase -x "git commit --amend" HEAD~3',
            'git rebase --exec "git commit --amend" HEAD~3',
            'git rebase --exec="git commit --amend" HEAD~3',
            "git -C /tmp/x rebase -x'git commit -am y' HEAD~2",
        )
        for cmd in gated:
            self.assertTrue(rules.is_git_commit(cmd, ""), f"payload ran ungateed: {cmd}")

        allowed = (
            'rg -x "git commit" docs/',
            'grep -x "git commit" CHANGELOG.md',
            'grep -x git docs/notes.md',
            'git rebase -x"npm test" HEAD~2',
            "git status",
        )
        for cmd in allowed:
            self.assertFalse(rules.is_git_commit(cmd, ""),
                             f"read-only command blocked as a commit: {cmd}")

    def test_push_cannot_target_a_different_repository_by_any_prefix(self) -> None:
        """Six spellings selected another repo and were authorized.

        `-C <other>` was stripped and discarded; `-C B -C .` kept only the last (git applies them
        cumulatively); a relative `-C` was resolved against the released repo instead of the cwd;
        `--git-dir` was discarded the same way; and a value-taking global option shifted the parse
        so the push was never inspected at all.
        """
        repo = str(pathlib.Path(__file__).resolve().parent.parent)
        if repo not in sys.path:
            sys.path.insert(0, repo)
        from orchestrate import gitstate, rules

        base = pathlib.Path(self.tmp) / "base"
        base.mkdir()

        def make(name: str) -> pathlib.Path:
            q = base / name
            q.mkdir()
            for args in (("init", "-q", "-b", "main"), ("config", "user.email", "t@t.t"),
                         ("config", "user.name", "t")):
                subprocess.run(["git", *args], cwd=str(q), check=True, capture_output=True)
            (q / "f.txt").write_text(name + "\n", encoding="utf-8")
            subprocess.run(["git", "add", "-A"], cwd=str(q), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-qm", "c"], cwd=str(q), check=True, capture_output=True)
            subprocess.run(["git", "remote", "add", "origin", "https://example.com/r.git"],
                           cwd=str(q), check=True, capture_output=True)
            return q

        released = make("A")
        other = make("B")
        sha = gitstate.rev_parse_head(str(released))[:12]
        cwd = os.getcwd()
        os.chdir(str(base))          # a gateway cwd, i.e. the released repo's PARENT
        try:
            refused = (
                f"git -C {other} push origin main",
                f"git -C {other} -C . push origin main",
                "git -C . push origin main",
                f'git --git-dir="{other}/.git" push origin main',
                f"git --git-dir {other}/.git push origin main",
                "git --namespace evil push --force origin main",
            )
            for cmd in refused:
                self.assertIsNotNone(
                    rules.push_authorization_problem(cmd, str(released), sha),
                    f"a push of a DIFFERENT repository was authorized: {cmd}")

            allowed = (
                f"git -C {released} push origin main",
                "git -C A push origin main",
                "git push origin main",
            )
            for cmd in allowed:
                self.assertIsNone(
                    rules.push_authorization_problem(cmd, str(released), sha),
                    f"a legitimate push was refused: {cmd}")
        finally:
            os.chdir(cwd)

    def test_an_aux_write_lands_even_when_the_section_has_comments(self) -> None:
        """A column-0 comment under `auxiliary:` truncated the section and the write vanished.

        The splice stopped at the first non-indented line, so the new block went ABOVE the live one,
        safe_load resolved to the OLD values, and the caller still reported {"ok": true}. A green
        save that changes nothing is worse than a visible failure.
        """
        root = str(pathlib.Path(__file__).resolve().parent.parent)
        if root not in sys.path:
            sys.path.insert(0, root)
        import yaml
        from orchestrate.dashboard import _aggregate as agg

        new_section = {"approval": {"provider": "commandcode", "model": "deepseek/x"},
                       "compression": {"provider": "commandcode", "model": "stealth/y"}}
        cases = (
            "m: 1\nauxiliary:\n# which judge\n  approval:\n    provider: auto\n\nother: 2\n",
            "m: 1\nauxiliary:  # routes\n  approval:\n    provider: auto\nother: 2\n",
            "m: 1\nauxiliary:\n  # approval: old\n  compression:\n    provider: auto\nother: 2\n",
        )
        for raw in cases:
            out = agg._splice_top_level_map(raw, "auxiliary", new_section)
            parsed = yaml.safe_load(out)
            self.assertEqual(parsed.get("auxiliary", {}).get("compression", {}).get("model"),
                             "stealth/y", f"the write was discarded for input: {raw!r}")
            self.assertEqual(parsed.get("m"), 1, "unrelated keys must survive")
            self.assertEqual(out.count("auxiliary:"), 1,
                             "a trailing comment must not produce a duplicate section header")



class ConfigRenderHarnessTests(unittest.TestCase):
    """The Config tab render harness must measure the REAL plugin file.

    History: the harness held an INLINED COPY of desktop/plugin.js, so it rendered a stale build.
    That is why a control block added to ConfigView changed nothing in the output and why a blank tab
    once passed verification — the harness was answering a question about a different file. It now
    loads the real source, and these tests lock both halves of that down.
    """

    @staticmethod
    def _harness() -> pathlib.Path:
        return pathlib.Path(__file__).resolve().parent / "render_config.cjs"

    def test_the_harness_does_not_embed_a_copy_of_the_plugin(self) -> None:
        """An inlined copy silently measures a stale build. Fail if one reappears."""
        src = self._harness().read_text(encoding="utf-8")
        self.assertIn("desktop/plugin.js", src,
                      "the harness must reference the real plugin file")
        self.assertEqual(len(re.findall(r"function\s+ConfigView", src)), 0,
                         "the harness must not define ConfigView; that means an inlined copy is back")

    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_the_harness_renders_the_real_controls(self) -> None:
        """Lock the counts so a control that stops rendering is caught.

        The aux block contributes six rows of (1 select + 1 input + 1 button). The stale-copy numbers
        were 36/16/2/37; the real file renders 42/22/2/43.
        """
        repo = pathlib.Path(__file__).resolve().parent.parent
        proc = subprocess.run(["node", "tests/render_config.cjs"], cwd=str(repo),
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, f"harness failed: {proc.stderr[-600:]}")
        line = [ln for ln in proc.stdout.strip().splitlines() if ln.startswith("{")]
        self.assertTrue(line, f"no JSON from harness: {proc.stdout[-400:]}")
        counts = json.loads(line[-1])

        self.assertGreaterEqual(counts["inputs"], 46, "aux inputs are not rendering")
        # 21, not 22: the vision cell became a CLICKABLE PILL (R23) instead of a select, which is
        # exactly the change the user asked for ("maybe make the vision/text bubbles a clickable
        # toggle"). The floor tracks the real control set; the vision pill is asserted separately
        # below so removing it cannot pass by simply lowering a number.
        self.assertGreaterEqual(counts["selects"], 21, "aux selects are not rendering")
        self.assertGreaterEqual(counts["buttons"], 41, "aux buttons are not rendering")
        # One toggle per alias row: vision (R23) AND route enable/disable. If the vision pill
        # regresses, buttons fall back below this and the select count is not the only tripwire.
        # Write the dump to a TEMP file, never into the repo: an earlier version of this test left
        # a `cache_dump.html` behind, which showed up as an untracked file in `git status` and could
        # be swept into a commit.
        import tempfile
        _dump = pathlib.Path(tempfile.mkdtemp(prefix="orch_dump_")) / "dump.html"
        html_all = subprocess.run(["node", "tests/render_config.cjs"], cwd=str(repo),
                                  capture_output=True, text=True,
                                  env={**os.environ, "ORCH_CONFIG_DUMP": str(_dump)})
        self.assertEqual(html_all.returncode, 0)
        dump = _dump.read_text(encoding="utf-8", errors="replace")
        self.assertIn("Vision capability for this alias", dump,
                      "the vision toggle pill must still render per alias")
        self.assertIn("Click to toggle whether this route is enabled", dump,
                      "the per-route enable/disable toggle must still render")
        self.assertEqual(counts["textareas"], 2, "textarea count changed unexpectedly")
        self.assertFalse(counts["leaks"], "undefined/NaN leaked into the rendered markup")
        for section in ("Routing", "Guardrails", "Telemetry", "Editing"):
            self.assertIn(section, counts["sections"], f"missing section: {section}")

    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_the_counts_actually_track_the_plugin_file(self) -> None:
        """Prove the harness FOLLOWS desktop/plugin.js instead of a snapshot.

        Injecting a button into the real file must move the count by one, and restoring it must put
        the count back. Without this, the counts above could still be measuring a copy that merely
        happens to be current today.
        """
        repo = pathlib.Path(__file__).resolve().parent.parent
        plugin = repo / "desktop" / "plugin.js"
        original = plugin.read_text(encoding="utf-8")
        # The probe anchors on a control that lives in the REAL tree, so injecting a node into the
        # array it sits in must move the rendered button count. `Auxiliary routes` used to be this
        # anchor; it is now a Card title, so the anchor follows the add-alias label instead.
        anchor = "children: 'add alias' }),"
        if anchor not in original:
            self.skipTest("anchor text moved; update this probe")

        def counts() -> dict:
            proc = subprocess.run(["node", "tests/render_config.cjs"], cwd=str(repo),
                                  capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr[-400:])
            line = [ln for ln in proc.stdout.strip().splitlines() if ln.startswith("{")]
            return json.loads(line[-1])

        base = counts()
        try:
            plugin.write_text(original.replace(
                anchor, anchor + " jsx('button', { children: 'PROBE' }),", 1), encoding="utf-8")
            bumped = counts()
        finally:
            plugin.write_text(original, encoding="utf-8")
        self.assertEqual(bumped["buttons"], base["buttons"] + 1,
                         "the harness did not follow an edit to desktop/plugin.js")
        self.assertEqual(counts()["buttons"], base["buttons"], "restoring the file must restore counts")



class ConfigViewDefectTests(unittest.TestCase):
    """Three real defects in desktop/plugin.js's ConfigView, found by auditing the TRUE file.

    All three were invisible to the old harness (a stale inlined copy whose stub jsx also accepted a
    key as a positional child, so it could not reproduce either React key defect).
    """

    @staticmethod
    def _src() -> str:
        return (pathlib.Path(__file__).resolve().parent.parent
                / "desktop" / "plugin.js").read_text(encoding="utf-8")

    def test_no_key_is_passed_inside_a_props_object(self) -> None:
        """`jsxs(tag, {key, children})` puts the key in PROPS, where React ignores it.

        React 19 warns ("A props object containing a key prop is being spread into JSX") and every
        row in those mapped lists ends up with no usable key. The helper contract here is
        jsx(tag, props, key) / jsxs(tag, props, key) — the key is the THIRD argument.
        """
        src = self._src()
        offenders = [m.start() for m in re.finditer(r"\n\s+key,\n\s+children:", src)]
        self.assertEqual(offenders, [],
                         "a `key,` shorthand inside a props object: pass it as the third argument instead")

    def test_multi_child_literal_arrays_use_jsxs(self) -> None:
        """`jsx` with a literal children ARRAY warns on every element; `jsxs` is the variant for that.

        React's `jsx` marks no static children as validated, so the array's elements each warn even
        when they carry keys. jsxs exists precisely for a static list.
        """
        src = self._src()
        self.assertEqual(len(re.findall(r"\bjsx\('(?:div|select|span)', \{\s*[^}]*?\n\s+children: \[", src)), 0,
                         "a single-child jsx() was given a literal children array; use jsxs()")

    def test_the_cap_label_names_the_per_alias_window(self) -> None:
        """The free-alias allowance and its WINDOW must be labelled in the panel that owns them.

        History: the cap column in Config said "Monthly cap" while flint/beam are capped PER DAY, so
        live data carried the wrong unit. That block has since MOVED OFF Config entirely — the user
        asked for the cap spec to leave Config because Budget already reports it — and `caps` /
        `capPeriods` / `hasDailyCap` survived as declarations nothing read.

        So the assertion is no longer "ConfigView mentions free_alias_cap_period" (which passed on a
        dead const) but "the allowance is rendered where it now lives, and no unconditional
        'Monthly cap' label mislabels a per-day alias anywhere".
        """
        src = self._src()
        budget = src[src.find("function BudgetView("):]
        self.assertIn("Free-alias allowances", budget,
                      "the per-alias allowance must be reported by BudgetView")
        self.assertIn("Billing cycle", budget,
                      "the allowance must name the cycle it counts, not a fixed unit")
        self.assertNotIn("children: 'Monthly cap' }),", src,
                         "an unconditional 'Monthly cap' label misreports a per-day alias")
        # Config must no longer claim the allowance at all.
        config = src[src.find("function ConfigView("):src.find("function BudgetView(")]
        self.assertNotIn("free_alias_monthly_cap", config,
                         "the cap spec was moved to Budget; Config must not re-declare it")

if __name__ == "__main__":
    unittest.main()
