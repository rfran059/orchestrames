"""No shipped text may quote a STORED local context window as if it were the endpoint's.

Twice now a re-provision (256k -> 512k) left prose telling the operator to plan for half the context
they actually had, because the banner interpolated `settings.local_context_window` instead of asking
the endpoint. This pins the rule at the source: the banner and ladder must derive the figure from
`effective_context_length`, so a future re-provision cannot make shipped copy wrong again.
"""
from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

from orchestrate import rules  # noqa: E402
from orchestrate.settings import load_settings  # noqa: E402


class LiveWindowCopyTests(unittest.TestCase):
    def _settings(self):
        s = load_settings(None)
        s.aliases = [
            {"name": "qwen4", "provider": "custom:basalt", "model": "qwen4-35b-a3b-256k",
             "context_length": 262144, "channels": 4},
            {"name": "swift", "provider": "custom:basalt", "model": "swift15-nvfp4-lamina-256k",
             "context_length": 262144, "channels": 1},
        ]
        s.local_context_window = 262144
        # The endpoint reports a DIFFERENT window than config stored — the re-provision case.
        s.served_context = {"qwen4": 524288, "swift": 262144}
        s.served_models = ["qwen4-35b-a3b-512k", "swift15-nvfp4-lamina-256k"]
        return s

    def test_ladder_quotes_the_endpoint_window_not_the_stored_one(self) -> None:
        s = self._settings()
        label = rules._local_window_label(s)
        self.assertEqual(label, "512k", f"ladder quoted {label!r}; config said 256k, endpoint 512k")

    def test_ladder_falls_back_to_config_when_the_endpoint_is_silent(self) -> None:
        s = self._settings()
        s.served_context = {}
        self.assertEqual(rules._local_window_label(s), "256k")

    def test_banner_states_the_live_window_per_local_alias(self) -> None:
        from orchestrate.health import ProbeResult

        s = self._settings()
        probe = ProbeResult(url="x", online=True, status_code=200, latency_ms=1, checked_at=0.0)
        text = rules.build_turn_context({"lane": "high"}, {}, s, False, probe)
        self.assertIn("qwen4=512k", text,
                      "the banner must report the endpoint's window for qwen4")
        self.assertNotIn("(262144 ctx", text,
                         "the banner must not quote the raw stored window")

    def test_no_shipped_source_interpolates_the_raw_stored_window(self) -> None:
        """A literal `local_context_window` inside user-facing copy is the bug this replaces.

        `_local_window_label` is exempt: its whole job is the documented fallback when the endpoint
        reports nothing, and it is the one place allowed to read the stored value.
        """
        offenders: list[str] = []
        for path in ROOT.glob("*.py"):
            lines = path.read_text(encoding="utf-8").splitlines()
            in_helper = False
            for idx, line in enumerate(lines, 1):
                if line.startswith("def _local_window_label"):
                    in_helper = True
                    continue
                if in_helper and line and not line[0].isspace():
                    in_helper = False
                if in_helper:
                    continue
                stripped = line.strip()
                if stripped.startswith("#"):
                    continue
                # An f-string that interpolates the stored window into copy is the defect.
                if "local_context_window" in line and "{" in line and (
                        "'" in line or '"' in line):
                    offenders.append(f"{path.name}:{idx} {stripped[:88]}")
        self.assertEqual(offenders, [],
                         "user-facing copy quotes the stored window instead of the endpoint's:\n"
                         + "\n".join(offenders))


if __name__ == "__main__":
    unittest.main()
