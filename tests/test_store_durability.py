"""Store durability pins: the fixes another agent made, verified and locked down.

Every case here was a SILENT loss — a counter that under-reports, a write that vanishes, a cap that
resets itself. None of them raised, so none of them would have been noticed from a stack trace.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PKG_PARENT = str(ROOT.parent)
if PKG_PARENT not in sys.path:
    sys.path.insert(0, PKG_PARENT)

from orchestrate.store import OrchestrateStore  # noqa: E402


class StoreDurabilityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(dir=str(Path(tempfile.gettempdir()))))

    def tearDown(self) -> None:
        import shutil

        shutil.rmtree(self.tmp, ignore_errors=True)

    # --- helpers ---------------------------------------------------------
    def _child(self, body: str, *args: str, env_clean: bool = True) -> subprocess.CompletedProcess:
        script = self.tmp / f"w_{abs(hash((body, args))) & 0xFFFFFFFF}.py"
        script.write_text(body, encoding="utf-8")
        env = ({k: v for k, v in os.environ.items()
                if k not in ("ORCHESTRATE_DATA_DIR", "HERMES_HOME")} if env_clean else dict(os.environ))
        return subprocess.run([sys.executable, str(script), *args],
                              capture_output=True, text=True, env=env)

    # --- the pins --------------------------------------------------------
    def test_reset_budget_does_not_restore_a_spent_daily_allowance(self) -> None:
        """`reset_budget` rebuilt the payload WITHOUT `alias_requests_day`.

        A routine rank reset therefore handed flint and beam a fresh 1000 for the day. This is the
        quiet version of the money bug: nothing raises, the cap simply stops holding.
        """
        st = OrchestrateStore(data_dir=str(self.tmp / "r"))
        for _ in range(3):
            st.reserve_alias_slot("flint", 3, period="day")
        self.assertFalse(st.reserve_alias_slot("flint", 3, period="day")["granted"])

        st.reset_budget()
        self.assertEqual(st.month_alias_usage(period="day").get("flint"), 3,
                         "reset_budget dropped the daily reservations")
        self.assertFalse(st.reserve_alias_slot("flint", 3, period="day")["granted"],
                         "the cap re-opened after a reset")

        st.reset_budget(include_aliases=True)
        self.assertEqual(st.month_alias_usage(period="day").get("flint"), 3,
                         "include_aliases=True also dropped the daily reservations")

    def test_conversation_writers_do_not_lose_updates_across_processes(self) -> None:
        """`update_conv` / `set_conv_unlocked` / `note_alias` used an in-process lock only.

        Measured with 4 processes: 25/100 conversations, 46/100 unlocks and 23/100 aliases landed.
        A lost state write is an unlocked gate, so this one is load-bearing.
        """
        st = OrchestrateStore(data_dir=str(self.tmp / "conv"))
        for i in range(40):
            st.get_conv(f"c{i}")

        body = (
            "import sys\n"
            f"sys.path.insert(0, {PKG_PARENT!r})\n"
            "from orchestrate.store import OrchestrateStore\n"
            "st = OrchestrateStore(data_dir=sys.argv[1])\n"
            "for i in range(40):\n"
            "    st.update_conv(f'c{i}', note='touched')\n"
        )
        # The script must be WRITTEN before it is spawned. Naming it inline in the Popen call meant
        # every worker died on a missing file, stderr went to DEVNULL, and the test reported
        # "40 of 40 writes lost" — a perfect-looking failure that proved nothing about the lock.
        script = self.tmp / "w_conv.py"
        script.write_text(body, encoding="utf-8")
        procs = [subprocess.Popen([sys.executable, str(script), str(self.tmp / "conv")],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                  env={k: v for k, v in os.environ.items()
                                       if k not in ("ORCHESTRATE_DATA_DIR", "HERMES_HOME")})
                 for _ in range(4)]
        for p in procs:
            p.wait()
        touched = sum(1 for i in range(40) if (st.get_conv(f"c{i}") or {}).get("note") == "touched")
        self.assertEqual(touched, 40, f"{40 - touched} conversation writes were lost")

    def test_budget_counters_keep_every_increment_across_processes(self) -> None:
        """The counters that gate spending must not lose writes.

        Measured before: record_alias_dispatch 77/320, record_sol_spend 79/320, reserve 50/200.
        """
        for mode, expected in (("dispatch", 160), ("sol", 160)):
            d = self.tmp / f"bud_{mode}"
            d.mkdir()
            body = (
                "import sys\n"
                f"sys.path.insert(0, {PKG_PARENT!r})\n"
                "from orchestrate.store import OrchestrateStore\n"
                "st = OrchestrateStore(data_dir=sys.argv[1])\n"
                "mode = sys.argv[2]\n"
                "for _ in range(40):\n"
                "    if mode == 'dispatch': st.record_alias_dispatch('qwen4', 1)\n"
                "    else: st.record_sol_spend(1)\n"
            )
            script = self.tmp / f"w_{mode}.py"
            script.write_text(body, encoding="utf-8")
            env = {k: v for k, v in os.environ.items()
                   if k not in ("ORCHESTRATE_DATA_DIR", "HERMES_HOME")}
            procs = [subprocess.Popen([sys.executable, str(script), str(d), mode],
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)
                     for _ in range(4)]
            for p in procs:
                p.wait()
            st = OrchestrateStore(data_dir=str(d))
            got = (st.alias_request_counts().get("qwen4", 0) if mode == "dispatch"
                   else st.budget_status(per_day=0, per_week=0)["total_all_time"])
            self.assertEqual(got, expected, f"{mode}: {expected - got} of {expected} increments lost")

    def test_ledger_and_state_survive_corrupt_bytes(self) -> None:
        """A corrupt persisted value must degrade, never disable the conversation.

        `build_turn_context` runs inside on_pre_llm_call, so a raise there fails EVERY turn.
        """
        d = self.tmp / "corrupt"
        d.mkdir()
        for payload in (
            '{"aliases": null, "conversations": null}',
            '{"conversations": []}',
            '{"conversations": {"c": {"lane": 7, "stop_count": null}}}',
            '{"conversations": {"c": {"consecutive_failures": "abc"}}}',
            '{"conversations": {"c": {"release_fingerprint": 12345}}}',
        ):
            (d / "state.json").write_text(payload, encoding="utf-8")
            st = OrchestrateStore(data_dir=str(d))
            try:
                st.get_conv("c")
            except Exception as exc:                        # noqa: BLE001 - the assertion
                self.fail(f"corrupt state raised {type(exc).__name__}: {exc} for {payload}")

        from orchestrate import rules
        from orchestrate.settings import load_settings

        settings = load_settings(None)
        for payload in ('{"exit_code": 0}', '{"exit_code": 1}'):
            conv = {"lane": "high", "conversation_id": "c", "stop_count": None,
                    "consecutive_failures": "abc", "release_fingerprint": 12345}
            try:
                rules.build_turn_context(conv, {}, settings, True)
            except Exception as exc:                        # noqa: BLE001
                self.fail(f"build_turn_context raised {type(exc).__name__} on corrupt counters")


if __name__ == "__main__":
    unittest.main()
