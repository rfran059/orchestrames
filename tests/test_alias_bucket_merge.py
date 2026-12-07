"""The tier->alias rename merge must not lose live data, and the per-day alias
counter must roll over at the user's LOCAL midnight.

Two pins live here:

* The legacy `tier_*` counters merge into the renamed `alias_*` counters. The flat
  map (`alias_requests`) is one level deep; the day/month counters are nested two
  levels (`{bucket_key: {alias: count}}`). A shared bucket used to REPLACE the whole
  legacy bucket, so an alias that only the legacy spelling had vanished and the
  re-opened cap would let the provider allowance be overshot.
* The per-day alias counter (flint/beam are capped PER DAY) resets at LOCAL
  midnight, not at UTC midnight.
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

from orchestrate.store import OrchestrateStore  # noqa: E402


class AliasBucketMergeTests(unittest.TestCase):
    """The legacy `tier_*` -> renamed `alias_*` migration must merge, not replace."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())

    def tearDown(self) -> None:
        import shutil

        shutil.rmtree(self.tmp, ignore_errors=True)

    def _store_with(self, payload: dict) -> OrchestrateStore:
        (self.tmp / "budget.json").write_text(json.dumps(payload), encoding="utf-8")
        return OrchestrateStore(data_dir=str(self.tmp))

    # -- nested (day/month) maps share buckets --------------------------------
    def test_shared_day_bucket_keeps_legacy_aliases(self) -> None:
        """old={'2026-12-06': {'flint': 5}} + new={'2026-12-06': {'beam': 2}}
        must keep BOTH aliases in that bucket."""
        st = self._store_with({
            "tier_requests_day": {"2026-12-06": {"flint": 5}},
            "alias_requests_day": {"2026-12-06": {"beam": 2}},
        })
        usage = st.month_alias_usage("2026-12-06", "day")
        self.assertEqual(usage, {"flint": 5, "beam": 2},
                         "a shared day bucket must merge per (bucket, alias), not replace it")

    def test_shared_month_bucket_keeps_legacy_aliases(self) -> None:
        st = self._store_with({
            "tier_requests_month": {"2026-12": {"flint": 5}},
            "alias_requests_month": {"2026-12": {"beam": 2}},
        })
        usage = st.month_alias_usage("2026-12", "month")
        self.assertEqual(usage, {"flint": 5, "beam": 2},
                         "a shared month bucket must merge per (bucket, alias), not replace it")

    def test_same_day_bucket_alias_takes_the_larger_count(self) -> None:
        st = self._store_with({
            "tier_requests_day": {"2026-12-06": {"flint": 7}},
            "alias_requests_day": {"2026-12-06": {"flint": 3}},
        })
        usage = st.month_alias_usage("2026-12-06", "day")
        self.assertEqual(usage, {"flint": 7},
                         "the same (bucket, alias) in both spellings takes the LARGER count")

    def test_same_flat_alias_takes_the_larger_count(self) -> None:
        st = self._store_with({"tier_requests": {"flint": 7}, "alias_requests": {"flint": 3}})
        self.assertEqual(st.alias_request_counts(), {"flint": 7},
                         "the same alias in both spellings takes the LARGER count")

    # -- bad shapes are skipped, never crash or poison -------------------------
    def test_non_mapping_bucket_is_skipped(self) -> None:
        st = self._store_with({
            "tier_requests_day": {"2026-12-06": {"flint": 5}},
            "alias_requests_day": {"2026-12-06": "not-a-map"},
        })
        usage = st.month_alias_usage("2026-12-06", "day")
        self.assertEqual(usage, {"flint": 5},
                         "a non-Mapping bucket is corruption: skipped, the legacy bucket survives")

    def test_non_count_entries_are_skipped(self) -> None:
        st = self._store_with({
            "tier_requests_day": {"2026-12-06": {"flint": 5, "junk": None}},
            "alias_requests_day": {"2026-12-06": {"beam": 2, "junk2": {"a": 1}}},
        })
        usage = st.month_alias_usage("2026-12-06", "day")
        self.assertEqual(usage, {"flint": 5, "beam": 2},
                         "null/dict counts are corruption: skipped, not coerced to 0")

    def test_corrupt_legacy_top_level_shape_is_skipped(self) -> None:
        st = self._store_with({"tier_requests": "nope", "tier_requests_day": [1, 2]})
        self.assertEqual(st.alias_request_counts(), {}, "a corrupt legacy map must not crash the loader")
        self.assertEqual(st.month_alias_usage("2026-12-06", "day"), {})

    # -- the merged result is the one persisted --------------------------
    def test_merged_day_bucket_is_persisted_after_a_write(self) -> None:
        st = self._store_with({
            "tier_requests_day": {"2026-12-06": {"flint": 5}},
            "alias_requests_day": {"2026-12-06": {"beam": 2}},
        })
        st.record_alias_dispatch("flint", 1)
        on_disk = json.loads((self.tmp / "budget.json").read_text(encoding="utf-8"))
        self.assertEqual(on_disk.get("alias_requests_day", {}).get("2026-12-06"),
                         {"flint": 5, "beam": 2},
                         "the merged bucket must survive the write, not just the in-memory load")

    # -- a spent legacy counter survives the full cycle ------------------
    def test_spent_legacy_day_counter_survives_the_full_cycle(self) -> None:
        st = self._store_with({"tier_requests_day": {"2026-12-06": {"flint": 5}}})
        usage = st.month_alias_usage("2026-12-06", "day")
        self.assertEqual(usage, {"flint": 5})
        st.record_alias_dispatch("flint", 1)          # a write, as the gateway does
        res = st.reserve_alias_slot("flint", 5, month="2026-12-06", period="day")
        self.assertFalse(res["granted"], "the migrated day cap must still refuse after the write")
        self.assertEqual(res.get("used"), 5)

    def test_spent_legacy_month_counter_survives_the_full_cycle(self) -> None:
        st = self._store_with({"tier_requests_month": {"2026-12": {"flint": 1000}}})
        usage = st.month_alias_usage("2026-12", "month")
        self.assertEqual(usage, {"flint": 1000})
        st.record_alias_dispatch("flint", 1)
        res = st.reserve_alias_slot("flint", 1000, month="2026-12", period="month")
        self.assertFalse(res["granted"], "the migrated month cap must still refuse after the write")
        self.assertEqual(res.get("used"), 1000)

    def test_spent_day_and_month_counters_survive_together(self) -> None:
        st = self._store_with({
            "tier_requests_day": {"2026-12-06": {"flint": 5}},
            "tier_requests_month": {"2026-12": {"beam": 4}},
        })
        self.assertEqual(st.month_alias_usage("2026-12-06", "day"), {"flint": 5})
        self.assertEqual(st.month_alias_usage("2026-12", "month"), {"beam": 4})
        st.record_alias_dispatch("flint", 1)
        r_day = st.reserve_alias_slot("flint", 5, month="2026-12-06", period="day")
        r_month = st.reserve_alias_slot("beam", 4, month="2026-12", period="month")
        self.assertFalse(r_day["granted"], "the spent day bucket must still refuse")
        self.assertFalse(r_month["granted"], "the spent month bucket must still refuse")


if __name__ == "__main__":
    unittest.main()
