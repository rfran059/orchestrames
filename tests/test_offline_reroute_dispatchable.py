"""The Basalt-offline reroute must never pick a judge/non-dispatchable alias.

Found by adversarial review: `_pick_offline_alias` returned `local_offline_alias` and
`offline_role_aliases[role]` without screening them, so configuring the judge there produced a route
`route_task` cannot dispatch — a dead end at dispatch time instead of a degrade to a real worker.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

from orchestrate.delegation import OrchestrateDelegationProvider  # noqa: E402
from orchestrate.settings import load_settings  # noqa: E402


def _provider() -> OrchestrateDelegationProvider:
    p = OrchestrateDelegationProvider.__new__(OrchestrateDelegationProvider)
    p._local_lease = {}
    import threading
    p._lease_lock = threading.RLock()
    return p


ALIASES = {
    "qwen4": {"name": "qwen4", "provider": "custom:basalt", "model": "qwen4-35b-a3b"},
    "flint": {"name": "flint", "provider": "commandcode", "model": "flint-1.1"},
    "solar": {"name": "solar", "provider": "nous", "model": "solar-mini"},
    "beam": {"name": "beam", "provider": "commandcode", "model": "beam"},
    "sol": {"name": "sol", "provider": "openai-codex", "model": "gpt-6.2-sol",
            "single_shot": True},
}


class OfflineRerouteDispatchableTests(unittest.TestCase):
    def test_a_sol_fallback_hop_is_refused_and_a_worker_is_chosen(self) -> None:
        """A chain hop naming the judge must not become a delegated route.

        The `local -> offline` box is gone; the chain's later hops carry the fallback now, so the
        guard is exercised through a declared chain hop instead.
        """
        st = load_settings({"delegation": {"backends": {"orchestrate": {
            "aliases": list(ALIASES.values()),
            "role_chain": {"worker": ["qwen4", "sol"]},
        }}}})
        chosen = _provider()._pick_offline_alias("worker", st, ALIASES)
        self.assertNotEqual(chosen, "sol", "the judge can never be a delegated worker")
        self.assertIn(chosen, ("solar", "flint", "beam"))

    def test_a_sol_offline_role_alias_is_refused(self) -> None:
        """A role explicitly rerouted to the judge must still land on a real worker."""
        st = load_settings({"delegation": {"backends": {"orchestrate": {
            "aliases": list(ALIASES.values()),
            "offline_role_aliases": {"worker": "sol"},
        }}}})
        chosen = _provider()._pick_offline_alias("worker", st, ALIASES)
        self.assertNotEqual(chosen, "sol",
                            "an offline_role_aliases entry naming the judge must be ignored")

    def test_a_normal_fallback_hop_still_works(self) -> None:
        """The guard must not overfire: a legitimate configured hop is still honoured."""
        st = load_settings({"delegation": {"backends": {"orchestrate": {
            "aliases": list(ALIASES.values()),
            "role_chain": {"worker": ["qwen4", "beam"]},
        }}}})
        self.assertEqual(_provider()._pick_offline_alias("worker", st, ALIASES), "beam")


if __name__ == "__main__":
    unittest.main()
