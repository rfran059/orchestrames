"""Offline tests for config-derived route rows (R10, R27, R29)."""

from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parents[1]


class TestRouteRows(unittest.TestCase):
    def _agg(self):
        path = PLUGIN_ROOT / "dashboard" / "_aggregate.py"
        spec = importlib.util.spec_from_file_location("orch_agg_route_rows", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)  # type: ignore[union-attr]
        return mod

    def test_configured_uncalled_alias_appears_with_zeros(self) -> None:
        """(a) a configured alias with no ledger rows appears with zeros."""
        agg = self._agg()
        settings = {
            "aliases": [
                {"name": "qwen4", "model": "qwen4-model", "provider": "custom:basalt"},
            ],
        }
        rows = agg._route_rows([], settings)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["alias"], "qwen4")
        self.assertEqual(row["model"], "qwen4-model")
        self.assertEqual(row["dispatches"], 0)
        self.assertEqual(row["reroutes"], 0)
        self.assertEqual(row["vision_reroutes"], 0)
        self.assertEqual(row["overflows"], 0)
        self.assertEqual(row["escalations"], 0)
        self.assertIs(row["has_traffic"], False)

    def test_retired_model_row_absent(self) -> None:
        """(b) a ledger row whose model the config no longer declares is absent."""
        agg = self._agg()
        settings = {
            "aliases": [
                {"name": "qwen4", "model": "qwen4-new", "provider": "custom:basalt"},
            ],
        }
        ledger = [
            {"event": "route", "ts": 1000.0, "alias": "qwen4", "model": "qwen4-old"},
            {"event": "route", "ts": 1100.0, "alias": "gone", "model": "old-model"},
        ]
        rows = agg._route_rows(ledger, settings)
        keys = {(r["alias"], r["model"]) for r in rows}
        self.assertNotIn(("qwen4", "qwen4-old"), keys)
        self.assertFalse(any(r["alias"] == "gone" for r in rows))
        self.assertIn(("qwen4", "qwen4-new"), keys)

    def test_configured_alias_with_ledger_rows_reports_real_counts(self) -> None:
        """(c) a configured alias WITH ledger rows reports the real counts."""
        agg = self._agg()
        settings = {
            "aliases": [
                {"name": "flint", "model": "flint-model", "provider": "commandcode"},
            ],
        }
        ledger = [
            {
                "event": "route", "ts": 1000.0, "alias": "flint",
                "model": "flint-model", "label": "flint:scout",
                "basalt_offline_reroute": True,
            },
            {
                "event": "route", "ts": 1100.0, "alias": "flint",
                "model": "flint-model", "cap_overflow": True,
            },
        ]
        rows = agg._route_rows(ledger, settings)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["dispatches"], 2)
        self.assertEqual(row["reroutes"], 1)
        self.assertEqual(row["overflows"], 1)
        self.assertTrue(row["has_traffic"])
        self.assertEqual(row["top_label"], "flint:scout")

    def test_ordering_is_deterministic_config_order(self) -> None:
        """(d) ordering is deterministic (config order)."""
        agg = self._agg()
        settings = {
            "aliases": [
                {"name": "zeta", "model": "z-model"},
                {"name": "alpha", "model": "a-model"},
            ],
        }
        rows = agg._route_rows([], settings)
        self.assertEqual([r["alias"] for r in rows], ["zeta", "alpha"])


if __name__ == "__main__":
    unittest.main()
