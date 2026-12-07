"""Route rows must never hide real history when the config is missing or declares no aliases.

R10 and R29 pull in opposite directions on purpose:
  * R10 "the current routes should show even if they havent been called. 0s or -'s are fine" — the
    table is keyed on CONFIG, so an uncalled alias still gets a row.
  * R29 "routes have old routes. i want it to only show current routes that exist" — a model the
    config no longer declares must vanish.

Keying on config satisfies both, but it introduces a worse failure than either: with no aliases
parsed, `configured` is empty and EVERY row disappears — real dispatch history silently blanked. A
missing or unparsable config must degrade to showing history, not to an empty table.
"""
from __future__ import annotations

import importlib.util as ilu
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PLUGIN_ROOT = ROOT


def _load_agg():
    path = PLUGIN_ROOT / "dashboard" / "_aggregate.py"
    spec = ilu.spec_from_file_location("orch_agg_route_fb", path)
    mod = ilu.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


class RouteRowsHistoryFallbackTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        (self.tmp / "plugin-data" / "orchestrate").mkdir(parents=True)
        self.data = self.tmp / "plugin-data" / "orchestrate"
        self._old_home = os.environ.get("HERMES_HOME")
        self._old_data = os.environ.get("ORCHESTRATE_DATA_DIR")
        os.environ["HERMES_HOME"] = str(self.tmp)
        os.environ["ORCHESTRATE_DATA_DIR"] = str(self.data)
        # Deliberately NO config.yaml: this is the missing-config case.
        self.ledger = [
            {"event": "route", "ts": 1796380932.1, "alias": "flint",
             "model": "recursive/flint-v1.1:free", "label": "flint:scout"},
            {"event": "route", "ts": 1796380933.2, "alias": "qwen4",
             "model": "qwen4-35b-a3b", "label": "qwen4:worker"},
        ]

    def tearDown(self) -> None:
        for k, v in (("HERMES_HOME", self._old_home),
                     ("ORCHESTRATE_DATA_DIR", self._old_data)):
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_missing_config_still_shows_recorded_routes(self) -> None:
        agg = _load_agg()
        settings = {"aliases": []}  # config resolved but declares nothing
        rows = agg._route_rows(self.ledger, settings)
        pairs = {(r["alias"], r["model"]) for r in rows}
        self.assertIn(("flint", "recursive/flint-v1.1:free"), pairs,
                      "a missing/empty alias list must not blank real dispatch history")
        self.assertIn(("qwen4", "qwen4-35b-a3b"), pairs)

    def test_configured_routes_show_even_with_no_traffic(self) -> None:
        """R10: an uncalled configured route appears with zeros."""
        agg = _load_agg()
        settings = {"aliases": [
            {"name": "beam", "model": "reflection/beam-contributor:free"},
        ]}
        rows = agg._route_rows(self.ledger, settings)
        beam = next(r for r in rows if r["alias"] == "beam")
        self.assertEqual(beam["dispatches"], 0)
        self.assertFalse(beam["has_traffic"])
        # And the ledger-only history is gone, because the config does not declare it.
        self.assertNotIn("flint", {r["alias"] for r in rows},
                         "R29: a model the config no longer declares must vanish")

    def test_configured_route_with_traffic_reports_it(self) -> None:
        agg = _load_agg()
        settings = {"aliases": [
            {"name": "flint", "model": "recursive/flint-v1.1:free"},
            {"name": "beam", "model": "reflection/beam-contributor:free"},
        ]}
        rows = agg._route_rows(self.ledger, settings)
        flint = next(r for r in rows if r["alias"] == "flint")
        self.assertEqual(flint["dispatches"], 1)
        self.assertTrue(flint["has_traffic"])

    def test_order_is_config_order_and_deterministic(self) -> None:
        agg = _load_agg()
        settings = {"aliases": [
            {"name": "beam", "model": "b"},
            {"name": "flint", "model": "f"},
            {"name": "qwen4", "model": "q"},
        ]}
        rows = agg._route_rows(self.ledger, settings)
        self.assertEqual([r["alias"] for r in rows], ["beam", "flint", "qwen4"],
                         "route order must follow the config, so a new alias keeps its position")

    def test_raw_history_mode_still_returns_everything(self) -> None:
        """settings=None is the explicit history mode and must stay unchanged."""
        agg = _load_agg()
        rows = agg._route_rows(self.ledger, None)
        self.assertEqual(len(rows), 2)


if __name__ == "__main__":
    unittest.main()
