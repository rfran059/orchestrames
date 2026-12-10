"""The save response must say what changed, in the units the operator is looking at.

The status line read "Saved qwen4 vision: null -> null" and, after a partial fix, a bare "Saved qwen4
vision" — both for the same reason: the generic response carries `before = block.get(key)`, and
`alias_vision` is not a config key, so both sides were None. `route_disable` was worse: the value is a
LIST, so even a populated diff is unreadable in one line.

These exercise the real config writer against a temp config.yaml rather than asserting on a stub.
"""
from __future__ import annotations

import sys
import os
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

import yaml  # noqa: E402

from orchestrate.dashboard import _aggregate as A  # noqa: E402

CONFIG = {
    "delegation": {
        "backends": {
            "orchestrate": {
                "aliases": [
                    {"name": "qwen4", "provider": "custom:basalt", "model": "qwen4-35b-a3b",
                     "supports_vision": True, "trust_supports_vision": True},
                    {"name": "flint", "provider": "commandcode",
                     "model": "recursive/flint-v1.1:free", "supports_vision": False},
                ],
                "disabled_aliases": [],
            }
        }
    }
}


class SaveResponseReportsTransitionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.home = Path(tempfile.mkdtemp(prefix="xfer_"))
        (self.home / "config.yaml").write_text(yaml.safe_dump(CONFIG), encoding="utf-8")
        self._prev_home = os.environ.get("HERMES_HOME")
        os.environ["HERMES_HOME"] = str(self.home)

    def tearDown(self) -> None:
        if self._prev_home is None:
            os.environ.pop("HERMES_HOME", None)
        else:
            os.environ["HERMES_HOME"] = self._prev_home

    def _edit(self, key, value):
        # The writer resolves $HERMES_HOME/config.yaml, the same path the gateway uses.
        return A.apply_setting(key, value)

    def test_vision_toggle_reports_before_and_after(self) -> None:
        res = self._edit("alias_vision", {"alias": "qwen4", "vision": False})
        self.assertTrue(res.get("ok"), f"save failed: {res}")
        self.assertIs(res.get("before"), True,
                      f"before must be the PREVIOUS state, not the block: {res}")
        self.assertIs(res.get("after"), False,
                      f"after must be the new state, not the block: {res}")

    def test_vision_toggle_reports_no_change_when_already_set(self) -> None:
        res = self._edit("alias_vision", {"alias": "qwen4", "vision": True})
        self.assertTrue(res.get("ok"), f"save failed: {res}")
        self.assertIs(res.get("before"), True, res)
        self.assertIs(res.get("after"), True, res)
        self.assertTrue(res.get("unchanged"), f"a no-op must say so: {res}")

    def test_route_disable_reports_before_and_after(self) -> None:
        res = self._edit("route_disable", {"alias": "flint", "disabled": True})
        self.assertTrue(res.get("ok"), f"save failed: {res}")
        self.assertIs(res.get("before"), False, f"flint was enabled: {res}")
        self.assertIs(res.get("after"), True, f"flint should now be disabled: {res}")

    def test_route_disable_still_refuses_the_last_enabled_route(self) -> None:
        self._edit("route_disable", {"alias": "flint", "disabled": True})
        # `sol` is an ordinary shipped route now, so qwen4 is not the last enabled alias.
        qwen4 = self._edit("route_disable", {"alias": "qwen4", "disabled": True})
        self.assertTrue(qwen4.get("ok"), f"qwen4 is not the last route while sol is enabled: {qwen4}")
        res = self._edit("route_disable", {"alias": "sol", "disabled": True})
        self.assertFalse(res.get("ok"), f"must refuse to empty the ladder: {res}")
        self.assertIn("zero enabled", str(res.get("error") or ""), res)


if __name__ == "__main__":
    unittest.main()
