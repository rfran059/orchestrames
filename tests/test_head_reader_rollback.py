"""Run HEAD's REAL quota reader against budget.json written by the NEW build.

Sol's blocking reason: "The rollback writer serializes daily and monthly quota counters in a shape
HEAD cannot read, so rolling back can reopen an exhausted cap. The passing rollback tests do not
exercise HEAD's actual reader."

Correct. So do exactly that: check out HEAD's `store.py`, import it in isolation, point it at the file
the new build just wrote, and ask it what it thinks the usage is. This is the only test that can
settle the question, because it uses HEAD's own code and HEAD's own bucket-key logic.
"""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

from orchestrate.store import OrchestrateStore  # noqa: E402


# THE ROLLBACK TARGET IS PINNED, NOT `HEAD`.
#
# This test asks "can the version an operator would roll back TO still read what we wrote?". `HEAD`
# was a stand-in for "the previous build", and it silently stopped meaning that the moment the
# rename landed: HEAD now IS the new build, so `HEAD:store.py` has `month_alias_usage`, and asking
# it for `month_tier_usage` raises AttributeError — the test could never pass again. Pinning the last
# pre-rename commit keeps the question answering itself.
ROLLBACK_SHA = "8590bd0cc10c737d25acb0b7ef8226e6eb2f80be"


def _head_store_module(tmpdir: Path):
    """Load the rollback target's store.py as a stand-alone module."""
    out = subprocess.run(["git", "show", f"{ROLLBACK_SHA}:store.py"], cwd=str(ROOT),
                         capture_output=True, text=True)
    if out.returncode != 0 or not out.stdout.strip():
        return None
    src = tmpdir / "orchestrate_store_head.py"
    src.write_text(out.stdout, encoding="utf-8")
    spec = importlib.util.spec_from_file_location("orchestrate_store_head", src)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules["orchestrate_store_head"] = mod
    spec.loader.exec_module(mod)
    return mod


class HeadReaderCanSeeOurCountersTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="headreader-"))
        self.store = OrchestrateStore(data_dir=self.tmp / "data")
        self.budget = self.store._budget_path

    def test_head_reports_the_daily_usage_we_wrote(self) -> None:
        mod = _head_store_module(self.tmp)
        if mod is None:
            self.skipTest("could not extract HEAD:store.py")

        r = self.store.reserve_alias_slot("flint", 3, period="day")
        self.assertTrue(r.get("granted"), r)
        r2 = self.store.reserve_alias_slot("flint", 3, period="day")
        self.assertTrue(r2.get("granted"), r2)

        # Instantiate HEAD's store over the SAME data dir and ask it, in its own terms.
        head_cls = getattr(mod, "OrchestrateStore")
        head = head_cls(data_dir=self.tmp / "data")
        used = head.month_tier_usage(period="day").get("flint", 0)
        self.assertEqual(
            used, 2,
            "HEAD's own reader sees a different daily count than we wrote. A rollback would read 0 "
            "and re-grant an exhausted allowance.",
        )
        status = head.quota_status("flint", 3, period="day")
        self.assertEqual(status.get("used"), 2, status)
        self.assertFalse(status.get("exhausted"), status)

    def test_head_sees_an_exhausted_cap_as_exhausted(self) -> None:
        mod = _head_store_module(self.tmp)
        if mod is None:
            self.skipTest("could not extract HEAD:store.py")

        for _ in range(3):
            self.store.reserve_alias_slot("flint", 3, period="day")
        head = getattr(mod, "OrchestrateStore")(data_dir=self.tmp / "data")
        status = head.quota_status("flint", 3, period="day")
        self.assertEqual(status.get("used"), 3, status)
        self.assertTrue(status.get("exhausted"),
                        f"HEAD does not see the cap as exhausted, so a rollback re-grants it: {status}")

    def test_head_reports_monthly_usage_we_wrote(self) -> None:
        mod = _head_store_module(self.tmp)
        if mod is None:
            self.skipTest("could not extract HEAD:store.py")

        self.store.reserve_alias_slot("beam", 5, period="month")
        head = getattr(mod, "OrchestrateStore")(data_dir=self.tmp / "data")
        self.assertEqual(head.month_tier_usage(period="month").get("beam", 0), 1)


if __name__ == "__main__":
    unittest.main()
