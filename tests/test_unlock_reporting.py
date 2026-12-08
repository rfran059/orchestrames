"""`orchestrate_status` and the `/orchestrate` line must report THIS conversation's unlock.

`store.is_unlocked()` is a deprecated compatibility shim hard-wired to return False. Reading it in
the status output printed "Gates: ENFORCED" and `"unlocked": false` even for a conversation the
operator had explicitly unlocked, so the reported state contradicted the gate that was actually being
applied. The functional reader in `runtime` was already migrated to `is_conv_unlocked`; these two
display sites were not.
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

from orchestrate.store import OrchestrateStore  # noqa: E402


class UnlockReportingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="unlock-report-"))
        self.store = OrchestrateStore(data_dir=self.tmp / "data")

    def tearDown(self) -> None:
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_the_process_wide_shim_is_still_false(self) -> None:
        """The deprecation is intentional: it must fail closed, not track anything."""
        self.store.set_unlocked(True)
        self.assertFalse(self.store.is_unlocked(),
                         "the process-wide shim must never report unlocked")

    def test_the_per_conversation_flag_is_what_actually_unlocks(self) -> None:
        conv = self.store.get_conv("c1")
        self.assertFalse(conv.get("unlocked", False))

        self.store.update_conv("c1", unlocked=True)
        self.assertTrue(self.store.is_conv_unlocked("c1"),
                        "the per-conversation unlock is the one the gate honours")

    def test_unlocking_one_conversation_does_not_unlock_another(self) -> None:
        self.store.get_conv("a")
        self.store.get_conv("b")
        self.store.update_conv("a", unlocked=True)
        self.assertTrue(self.store.is_conv_unlocked("a"))
        self.assertFalse(self.store.is_conv_unlocked("b"),
                         "a process-wide read would have leaked the unlock across conversations")

    def test_the_status_payload_source_is_per_conversation(self) -> None:
        """Guard the display sites against a regression back to the deprecated shim."""
        runtime_src = (ROOT / "runtime.py").read_text(encoding="utf-8")
        commands_src = (ROOT / "commands.py").read_text(encoding="utf-8")
        self.assertNotIn('"unlocked": self.store.is_unlocked()', runtime_src,
                         "orchestrate_status reports the always-False shim again")
        self.assertNotIn("'UNLOCKED' if self.store.is_unlocked()", commands_src,
                         "the /orchestrate line reports the always-False shim again")


if __name__ == "__main__":
    unittest.main()
