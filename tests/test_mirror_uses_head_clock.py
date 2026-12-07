"""The rollback mirror must key by HEAD's UTC day, even when OUR local day differs.

Sol (A): "`_write_budget` uses `_day_key()`, which returns the local date, as the mirror target even
though HEAD reads the UTC date. When those dates differ and only the current local bucket holds the
spent count, HEAD can still see zero. The real-reader tests do not force the two dates to differ."

Correct. HEAD's `_day_key()` is `now.strftime("%Y-%m-%d")` on a UTC datetime; ours converts to the
LOCAL zone. On this host (UTC-08:00) that is a 16:00-24:00 UTC disagreement every single day, so this
is not a corner case — it is the normal evening.

These tests inject a clock that FORCES the disagreement and run HEAD's real reader against the result.
"""
from __future__ import annotations

import importlib.util
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

import orchestrate.store as store_mod  # noqa: E402
from orchestrate.store import OrchestrateStore  # noqa: E402


def _head_module(tmpdir: Path):
    out = subprocess.run(["git", "show", "8590bd0:store.py"], cwd=str(ROOT),
                         capture_output=True, text=True)
    src_text = out.stdout if out.returncode == 0 and out.stdout.strip() else ""
    if not src_text:
        out = subprocess.run(["git", "show", "HEAD:store.py"], cwd=str(ROOT),
                             capture_output=True, text=True)
        src_text = out.stdout
    if not src_text.strip():
        return None
    src = tmpdir / "head_store_mod.py"
    src.write_text(src_text, encoding="utf-8")
    spec = importlib.util.spec_from_file_location("head_store_mod", src)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["head_store_mod"] = mod
    spec.loader.exec_module(mod)
    return mod


class MirrorUsesHeadsClockTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="utcday-"))
        self.store = OrchestrateStore(data_dir=self.tmp / "data")
        self._real_now = store_mod._utc_now
        self._head_now = None
        self._head_now_module = None

    def tearDown(self) -> None:
        store_mod._utc_now = self._real_now  # type: ignore[assignment]
        if self._head_now is not None:
            self._head_now_module._utc_now = self._head_now  # type: ignore[assignment]

    def _freeze(self, when: datetime, head_mod=None) -> None:
        store_mod._utc_now = lambda: when  # type: ignore[assignment]
        if head_mod is not None:
            # HEAD's module has its OWN `_utc_now`; freezing only ours left HEAD reading the wall
            # clock, which is how the first version of this test read 0.
            self._head_now_module = head_mod
            self._head_now = head_mod._utc_now
            head_mod._utc_now = lambda: when  # type: ignore[assignment]

    def test_a_spent_cap_is_visible_to_head_when_the_local_day_is_ahead(self) -> None:
        """UTC 2026-12-07 02:00 is still 2026-12-06 in UTC-08:00: the two keys MUST disagree."""
        mod = _head_module(self.tmp)
        if mod is None:
            self.skipTest("could not extract HEAD's store")
        # 02:00 UTC on the 7th == 18:00 local on the 6th.
        frozen = datetime(2026, 12, 7, 2, 0, tzinfo=timezone.utc)
        self._freeze(frozen, mod)
        self.assertNotEqual(store_mod._day_key(), frozen.strftime("%Y-%m-%d"),
                            "this test is only meaningful when the local and UTC days differ")

        for _ in range(2):
            self.assertTrue(self.store.reserve_alias_slot("flint", 3, period="day").get("granted"))
        self._freeze(frozen, mod)
        head = getattr(mod, "OrchestrateStore")(data_dir=self.tmp / "data")
        used = head.month_tier_usage(period="day").get("flint", 0)
        self.assertEqual(
            used, 2,
            "HEAD reads 0 because the mirror was keyed by OUR local day while HEAD looks up its UTC "
            "day. A rollback would re-grant an allowance already spent.",
        )

    def test_a_spent_cap_is_visible_to_head_when_the_local_day_is_behind(self) -> None:
        """The other direction: a zone AHEAD of UTC already sees the next calendar day."""
        mod = _head_module(self.tmp)
        if mod is None:
            self.skipTest("could not extract HEAD's store")
        frozen = datetime(2026, 12, 6, 23, 0, tzinfo=timezone.utc)
        self._freeze(frozen, mod)
        for _ in range(3):
            self.store.reserve_alias_slot("beam", 3, period="day")
        self._freeze(frozen, mod)
        head = getattr(mod, "OrchestrateStore")(data_dir=self.tmp / "data")
        status = head.quota_status("beam", 3, period="day")
        self.assertEqual(status.get("used"), 3, status)
        self.assertTrue(status.get("exhausted"), status)

    def test_the_day_and_month_keys_come_from_one_clock_sample(self) -> None:
        """A write that straddles midnight must not key the day from one instant and the month from
        another — that would publish usage under a bucket HEAD never computes."""
        mod = _head_module(self.tmp)
        if mod is None:
            self.skipTest("could not extract HEAD's store")
        # 2026-12-31 23:59:59.9 UTC -> the next read is a different YEAR.
        self._freeze(datetime(2026, 12, 31, 23, 59, 59, 900000, tzinfo=timezone.utc))
        self.store.reserve_alias_slot("flint", 5, period="month")
        head = getattr(mod, "OrchestrateStore")(data_dir=self.tmp / "data")
        self.assertEqual(head.month_tier_usage(period="month").get("flint", 0), 1)


if __name__ == "__main__":
    unittest.main()
