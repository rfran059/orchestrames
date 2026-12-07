"""An oversized diff must not merely be REPORTED as truncated — it must be DENIED a release.

The original failure was a gate that reported `diff_truncated: true` and still issued `release`,
so an unreviewed suffix could ship. A warning on a gate that opens anyway is not a gate. These tests
drive the real verdict path with a real oversized snapshot and a judge that answers `release`.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

from orchestrate import gates  # noqa: E402
from orchestrate.gitstate import GitSnapshot  # noqa: E402


class _Store:
    """Minimal conversation store: just enough for _apply_verdict to persist a verdict."""

    def __init__(self) -> None:
        self.conv: dict[str, object] = {}
        self.ledger: list[tuple[str, dict]] = []

    def get_conv(self, conv_id: str):
        return self.conv.get(conv_id) or {
            "stop_count": 0, "stop_count_by_change": {}, "release_verdict": None,
        }

    def update_conv(self, conv_id: str, **kw):
        self.conv.update(kw)

    def append_ledger(self, kind: str, **kw):
        self.ledger.append((kind, kw))


def _snap(*, total: int, shown: int, truncated: bool, stat: str = "M  a.py\n") -> GitSnapshot:
    """A REAL GitSnapshot — the gate reads attributes, so a dict would not exercise it.

    These are the dataclass's own field names. An earlier draft invented `changed_count` /
    `untracked_count` (which do not exist) and passed `diff_truncated` (a read-only property), so
    every test errored during construction instead of testing the gate.
    """
    return GitSnapshot(
        repo_root=str(ROOT),
        head="abc1234",
        fingerprint="fp-under-test",
        status_short=stat,
        diff_stat=stat,
        diff_text="x" * min(shown, 200),
        truncated=truncated,
        has_changes=True,
        diff_total_chars=total,
        diff_seen_chars=shown,
        max_diff_chars=500_000,
    )


class OversizedDiffVetoTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store = _Store()
        # _apply_verdict is what turns a judge response into persisted permission; drive it directly
        # so the assertion is about the VERDICT, not about prompt formatting.
        self.gate = gates.GateHandlers.__new__(gates.GateHandlers)
        self.gate.store = self.store
        self.outcome = {"raw": "", "model": "gpt-6.2-sol", "provider": "openai-codex"}

    def _apply(self, snap, parsed, allow_release=True):
        return self.gate._apply_verdict(
            "t", snap, parsed, self.outcome, allow_release=allow_release,
        )

    def test_a_release_over_a_truncated_diff_is_downgraded_to_stop(self) -> None:
        """THE load-bearing case: judge says release, diff was cut off, verdict must become stop."""
        snap = _snap(total=1_250_620, shown=500_000, truncated=True)
        verdict, _stop, summary, incomplete = self._apply(
            snap, {"verdict": "release", "summary": "looks good"}  # findings omitted: none claimed
        )
        self.assertEqual(verdict, "stop",
                         "a release verdict over a TRUNCATED diff must be downgraded to stop")
        self.assertTrue(incomplete)
        # The amount never seen must be stated, not merely the fact of truncation.
        self.assertIn("750,620", summary)
        self.assertIsNone(self.store.conv.get("release_fingerprint"),
                          "no release fingerprint may be persisted for a partial review")

    def test_a_release_over_a_complete_diff_stands(self) -> None:
        """Non-vacuity partner: the SAME release must survive when the judge saw everything."""
        snap = _snap(total=120_000, shown=120_000, truncated=False)
        verdict, _stop, _summary, incomplete = self._apply(
            snap, {"verdict": "release", "summary": "looks good"}
        )
        self.assertEqual(verdict, "release", "a complete, clean review must still be releasable")
        self.assertFalse(incomplete)
        self.assertEqual(self.store.conv.get("release_fingerprint"), "fp-under-test")

    def test_an_a_finding_vetoes_release_even_when_complete(self) -> None:
        """The other veto: a full review that lists a blocker is still not a release."""
        snap = _snap(total=1000, shown=1000, truncated=False)
        verdict, _s, summary, _i = self._apply(snap, {
            "verdict": "release",
            "findings": [{"severity": "A", "file": "x.py", "issue": "breaks", "fix": "fix"}],
        })
        self.assertEqual(verdict, "stop")
        self.assertIn("blocking", summary.lower())

    def test_review_only_cannot_release_even_a_clean_diff(self) -> None:
        """`allow_release=False` is how auto-review reports without unlocking a commit."""
        snap = _snap(total=1000, shown=1000, truncated=False)
        verdict, _s, _sum, _i = self._apply(
            snap, {"verdict": "release", "summary": "fine"}, allow_release=False
        )
        self.assertNotEqual(verdict, "release")
        self.assertIsNone(self.store.conv.get("release_fingerprint"))

    def test_an_unreadable_diff_vetoes_release(self) -> None:
        """A FAILED `git diff` is not a clean tree.

        `_run_git` turns a timeout or OS error into stdout="" so a hook never raises. Reading only
        `.stdout` therefore made an UNREADABLE change indistinguishable from NO change: the judge got
        an empty diff and a release could be granted over a change nobody read. Reporting `truncated`
        would be wrong too — truncation at least reviewed a prefix.
        """
        snap = _snap(total=0, shown=0, truncated=False)
        snap.diff_unverifiable = True
        snap.diff_error = "git invocation failed: TimeoutExpired"
        verdict, _s, summary, incomplete = self._apply(
            snap, {"verdict": "release", "summary": "no changes, looks clean"}
        )
        self.assertEqual(verdict, "stop", "a release over an UNREADABLE diff must be refused")
        self.assertTrue(incomplete)
        self.assertIn("could not be READ", summary)
        self.assertNotIn("0 of 0 diff characters", summary,
                         "must not describe an unread diff with truncation wording")
        self.assertIsNone(self.store.conv.get("release_fingerprint"))


class SplitGuidanceTests(unittest.TestCase):
    def test_guidance_always_warns_against_line_and_hunk_slicing(self) -> None:
        """Even when the stat cannot be grouped, the instruction must survive."""
        snap = SimpleNamespace(
            diff_total_chars=900_000, max_diff_chars=500_000, status_short="", diff_stat="",
        )
        self.assertIn("do not slice by line or by hunk", gates._split_guidance(snap).lower())

    def test_a_rename_contributes_a_subsystem_group(self) -> None:
        """A rename line is `old -> new`; it used to be dropped, leaving no groups at all."""
        snap = SimpleNamespace(
            diff_total_chars=900_000,
            max_diff_chars=500_000,
            status_short="M  old/thing.py -> new/thing.py\n",
            diff_stat="",
        )
        text = gates._split_guidance(snap).lower()
        self.assertIn("group by subsystem", text,
                      "a rename must still be attributed to a subsystem")
        self.assertIn("new", text)

    def test_the_guidance_names_the_real_commit_count(self) -> None:
        snap = SimpleNamespace(
            diff_total_chars=1_250_620, max_diff_chars=500_000,
            status_short="M  a.py\n", diff_stat="",
        )
        self.assertIn("3 commits", gates._split_guidance(snap))


if __name__ == "__main__":
    unittest.main()
