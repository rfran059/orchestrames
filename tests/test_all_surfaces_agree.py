"""One seeded balance must give ONE answer across every surface that reports it.

`quota_status`, real admission, and `alias_window_totals` (what the Budget view shows) each grew their own
migration handling, so a live UTC-only legacy balance was visible to Status and refused admission while the
Budget view showed headroom. This drives the same fixture through all three and asserts they agree, for both
a daily window where the local and UTC dates disagree and a monthly window with a non-default reset day.
"""
from __future__ import annotations

import datetime as dt
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
PKG_PARENT = str(ROOT.parent)
if PKG_PARENT not in sys.path:
    sys.path.insert(0, PKG_PARENT)

from orchestrate.store import OrchestrateStore  # noqa: E402

UTC = dt.timezone.utc
CAP = 3


def _store(tmp: Path, reset_day: int, when: dt.datetime) -> OrchestrateStore:
    store = OrchestrateStore(data_dir=tmp)
    patcher = mock.patch.object(store, "_configured_reset_day", return_value=reset_day)
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)
    clock = mock.patch("orchestrate.store._utc_now", return_value=when)
    clock.start()
    unittest.addModuleCleanup(clock.stop)
    return store


class AllSurfacesAgree(unittest.TestCase):
    def _seed(self, tmp: Path, field: str, bucket: str, used: int) -> None:
        (tmp / "budget.json").write_text(json.dumps({
            "alias_requests": {}, "daily": {}, "weekly": {}, "total": 0,
            field: {bucket: {"flint": used}},
        }), encoding="utf-8")

    def test_a_DAILY_legacy_balance_is_seen_by_every_surface(self):
        when = dt.datetime(2026, 12, 9, 7, 30, tzinfo=UTC)     # 23:30 PST on the 8th
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            # The whole cap sits on the UTC day key; the local day key is empty.
            self._seed(tmp, "alias_requests_day", when.strftime("%Y-%m-%d"), CAP)
            store = _store(tmp, 4, when)
            status = store.quota_status("flint", CAP, period="day")
            shared = store.alias_window_totals({"flint": CAP}, {"flint": "day"})
            reserved = store.reserve_alias_slot("flint", CAP, period="day")
        self.assertEqual(status.get("used"), CAP,
                         f"Status must see the UTC-keyed spend: {status}")
        self.assertTrue(status.get("exhausted"), f"the cap is spent: {status}")
        self.assertEqual(int(shared["flint"]["used"]), CAP,
                         f"the Budget view must see the SAME spend Status does: {shared}")
        self.assertFalse(reserved.get("granted"),
                         f"admission must refuse what Status calls exhausted: {reserved}")

    def test_a_MONTHLY_balance_with_a_non_default_reset_day_agrees(self):
        when = dt.datetime(2026, 12, 20, 12, tzinfo=UTC)
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            # Reset day 11, so the live monthly key on Dec 20 is `2026-12`.
            self._seed(tmp, "alias_requests_month", "2026-12", CAP)
            store = _store(tmp, 11, when)
            status = store.quota_status("flint", CAP, period="month")
            shared = store.alias_window_totals({"flint": CAP}, {"flint": "month"})
            reserved = store.reserve_alias_slot("flint", CAP, period="month")
        self.assertEqual(status.get("used"), CAP, f"Status: {status}")
        self.assertEqual(int(shared["flint"]["used"]), CAP, f"Budget view: {shared}")
        self.assertFalse(reserved.get("granted"), f"admission: {reserved}")

    def test_explicit_and_implicit_STATUS_agree_on_a_monthly_balance(self):
        """Dec 5 under reset day 11: the configured key is `2026-11`, the default day-4 key is `2026-12`.

        The spend sits on the DEFAULT-day key, which an explicit read of the configured key never names.
        If the migration candidates are consulted only for an IMPLICIT read, the explicit one reports 0
        while the implicit one reports the whole cap — one window, two answers.
        """
        when = dt.datetime(2026, 12, 5, 12, tzinfo=UTC)
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            self._seed(tmp, "alias_requests_month", "2026-12", CAP)
            store = _store(tmp, 11, when)
            implicit = store.quota_status("flint", CAP, period="month")
            explicit = store.quota_status("flint", CAP, month="2026-11", period="month")
        self.assertEqual(implicit.get("used"), CAP,
                         f"the implicit read must find the default-day spend: {implicit}")
        self.assertEqual(implicit.get("used"), explicit.get("used"),
                         f"naming the live month must not change the count: "
                         f"implicit={implicit.get('used')} explicit={explicit.get('used')}")


if __name__ == "__main__":
    unittest.main()
