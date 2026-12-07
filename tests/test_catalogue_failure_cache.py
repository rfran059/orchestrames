"""A downed engine must not make every settings load pay the probe timeout.

`load_settings()` runs once per route, so an uncached failure was paid by every route, every subagent
and every test. With Basalt offline this was measurable: FIVE sequential loads averaged 3035 ms each.
That made the plugin slowest exactly when it was degraded, and it is why the suite blew past a
10-minute limit here while each call had historically been cheap.

The old comment stated the intent -- "a FAILED read is not cached, so the next call retries instead of
pinning unknown for a TTL" -- and that intent is reasonable in isolation. What it missed is that a
retry COSTS the full timeout. A short negative cache keeps the intent (recovery is noticed within
seconds) without the cost.
"""
from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

from orchestrate import settings as _S  # noqa: E402

#: A port nothing listens on. Connections are refused immediately, but the catalogue reader also
#: tries a second endpoint, and the failure path is what we are counting -- so assert on CALLS, not
#: wall time, to stay fast and machine-independent.
DEAD_URL = "http://127.0.0.1:9/v1/models"


class CatalogueFailureCachingTests(unittest.TestCase):
    def setUp(self) -> None:
        _S._CATALOGUE_CACHE.pop(DEAD_URL, None)
        _S._CATALOGUE_MISS.pop(DEAD_URL, None)
        self._real = _S.served_catalogue_from_url
        self.calls = 0

        def counting(url, timeout_s=1.5):  # noqa: ANN001, ANN202
            self.calls += 1
            return [], {}

        _S.served_catalogue_from_url = counting

    def tearDown(self) -> None:
        _S.served_catalogue_from_url = self._real
        _S._CATALOGUE_CACHE.pop(DEAD_URL, None)
        _S._CATALOGUE_MISS.pop(DEAD_URL, None)

    def test_repeated_failures_probe_once(self) -> None:
        """The whole point: a burst of loads must not re-probe a known-dead endpoint."""
        for _ in range(8):
            ids, windows = _S._catalogue(DEAD_URL)
            self.assertEqual(ids, [])
            self.assertEqual(windows, {})
        self.assertEqual(self.calls, 1,
                         f"a dead endpoint was probed {self.calls} times for 8 loads; each probe"
                         " costs the full timeout on the hot path")

    def test_an_empty_result_still_reports_nothing_served(self) -> None:
        """Negative caching must not fabricate truth: callers still fall back to config."""
        self.assertEqual(_S._catalogue(DEAD_URL), ([], {}))

    def test_recovery_is_noticed_after_the_window(self) -> None:
        """The failure window must EXPIRE, or a restarted engine stays invisible forever."""
        _S._catalogue(DEAD_URL)
        self.assertEqual(self.calls, 1)

        # Age the recorded failure past the window instead of sleeping.
        _S._CATALOGUE_MISS[DEAD_URL] = time.monotonic() - (_S._CATALOGUE_MISS_TTL_S + 1.0)

        def now_up(url, timeout_s=1.5):  # noqa: ANN001, ANN202
            self.calls += 1
            return ["qwen4-35b-a3b-512k"], {"qwen4-35b-a3b-512k": 524288}

        _S.served_catalogue_from_url = now_up
        ids, windows = _S._catalogue(DEAD_URL)
        self.assertEqual(self.calls, 2, "an expired failure window must retry")
        self.assertEqual(ids, ["qwen4-35b-a3b-512k"])
        self.assertEqual(windows["qwen4-35b-a3b-512k"], 524288)

    def test_success_clears_the_recorded_failure(self) -> None:
        """A stale miss must not shadow a fresh success."""
        _S._CATALOGUE_MISS[DEAD_URL] = time.monotonic()
        _S._CATALOGUE_CACHE[DEAD_URL] = (time.monotonic(), ["m"], {"m": 1024})
        ids, _ = _S._catalogue(DEAD_URL)
        self.assertEqual(ids, ["m"], "a cached success must win over a recorded miss")

    def test_an_offline_load_is_not_pathologically_slow(self) -> None:
        """End-to-end guard: a real (refused) endpoint must not cost seconds per load."""
        deal = self._real
        _S.served_catalogue_from_url = deal
        try:
            _S._catalogue(DEAD_URL)  # one real attempt, then cached miss
            t0 = time.perf_counter()
            for _ in range(5):
                _S._catalogue(DEAD_URL)
            elapsed = time.perf_counter() - t0
        finally:
            _S.served_catalogue_from_url = deal
        self.assertLess(elapsed, 0.5,
                        f"5 offline lookups took {elapsed * 1000:.0f} ms; the miss is not cached")


class PropsMissIndependenceTests(unittest.TestCase):
    """`/props` and `/v1/models` are independent endpoints; their misses must not be shared.

    Sharing one miss dict is an easy and damaging regression: an engine that serves `/v1/models`
    normally but 404s `/props` (an older llama.cpp build, or a proxy that strips it) would suppress a
    HEALTHY catalogue read, and the plugin would report "nothing served" for a working engine.
    """

    URL = "http://127.0.0.1:9/v1/models"

    def setUp(self) -> None:
        for cache in (_S._CATALOGUE_CACHE, _S._PROPS_CACHE):
            cache.pop(self.URL, None)
        for miss in (_S._CATALOGUE_MISS, _S._PROPS_MISS):
            miss.pop(self.URL, None)
        self._real_props = _S.served_props_from_url
        self._real_cat = _S.served_catalogue_from_url

    def tearDown(self) -> None:
        _S.served_props_from_url = self._real_props
        _S.served_catalogue_from_url = self._real_cat
        for cache in (_S._CATALOGUE_CACHE, _S._PROPS_CACHE):
            cache.pop(self.URL, None)
        for miss in (_S._CATALOGUE_MISS, _S._PROPS_MISS):
            miss.pop(self.URL, None)

    def test_a_props_failure_does_not_suppress_the_catalogue(self) -> None:
        _S.served_props_from_url = lambda url, timeout_s=0.75: {}  # /props 404s
        self.assertEqual(_S._props_cached(self.URL), {})
        self.assertIn(self.URL, _S._PROPS_MISS)

        _S.served_catalogue_from_url = lambda url, timeout_s=1.5: (
            ["qwen4-35b-a3b-512k"], {"qwen4-35b-a3b-512k": 524288}
        )
        ids, windows = _S._catalogue(self.URL)
        self.assertEqual(ids, ["qwen4-35b-a3b-512k"],
                         "a /props miss suppressed a healthy /v1/models read")
        self.assertEqual(windows["qwen4-35b-a3b-512k"], 524288)
        self.assertNotIn(self.URL, _S._CATALOGUE_MISS)

    def test_a_catalogue_failure_does_not_suppress_props(self) -> None:
        _S.served_catalogue_from_url = lambda url, timeout_s=1.5: ([], {})
        self.assertEqual(_S._catalogue(self.URL), ([], {}))
        self.assertIn(self.URL, _S._CATALOGUE_MISS)

        _S.served_props_from_url = lambda url, timeout_s=0.75: {"total_slots": 4}
        self.assertEqual(_S._props_cached(self.URL), {"total_slots": 4},
                         "a /v1/models miss suppressed a working /props read")
        self.assertNotIn(self.URL, _S._PROPS_MISS)


if __name__ == "__main__":
    unittest.main()
