"""A `release` verdict must not survive the judge's own blocking findings.

Sol surfaced this by returning `stop` while pointing out that nothing in the gate stops a response
from saying `release` and listing severity-A defects in the same breath. Persisting that fingerprint
unlocks `git commit` for a diff the judge just flagged — silently, and it looks like approval.

Rule: trust the FINDINGS over the LABEL. A defect the judge wrote down is evidence; the verdict string
is the model's opinion about its own evidence.
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

from orchestrate import settings as _S  # noqa: E402
from orchestrate.gates import GateHandlers  # noqa: E402
from orchestrate.gitstate import GitSnapshot  # noqa: E402
from orchestrate.store import OrchestrateStore  # noqa: E402


def snapshot(truncated: bool = False) -> GitSnapshot:
    return GitSnapshot(
        repo_root="C:/repo",
        head="abc123",
        fingerprint="fp-" + ("t" if truncated else "n"),
        status_short=" M a.py",
        diff_stat=" a.py | 10 ++",
        diff_text="diff --git a/a.py b/a.py",
        truncated=truncated,
        has_changes=True,
        diff_total_chars=1000,
        diff_seen_chars=200 if truncated else 1000,
    )


class ReleaseVetoTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="veto-"))
        self.store = OrchestrateStore(data_dir=self.tmp)
        self.conv = "c-veto"
        self.store.update_conv(self.conv, lane="high")
        self.gates = GateHandlers(ctx=None, store=self.store,
                                  get_settings=lambda: _S.load_settings({}))

    def _apply(self, verdict: str, findings, truncated: bool = False):
        parsed = {"verdict": verdict, "summary": "s", "findings": findings}
        return self.gates._apply_verdict(self.conv, snapshot(truncated), parsed, {})

    def test_release_with_a_severity_a_finding_is_downgraded(self) -> None:
        self._apply("release", [{"severity": "A", "issue": "auth bypass"}])
        conv = self.store.get_conv(self.conv)
        self.assertEqual(conv.get("release_verdict"), "stop",
                         "a severity-A finding was released anyway — the gate is void")
        self.assertIsNone(conv.get("release_fingerprint"),
                          "a rejected release must not leave a usable fingerprint")

    def test_release_with_a_severity_b_finding_is_downgraded(self) -> None:
        self._apply("release", [{"severity": "B", "issue": "quota bypass"}])
        self.assertEqual(self.store.get_conv(self.conv).get("release_verdict"), "stop")

    def test_release_with_only_c_and_d_findings_still_releases(self) -> None:
        """Non-vacuity: the veto must not block every release, only blocking severities."""
        self._apply("release", [{"severity": "C", "issue": "nit"},
                                {"severity": "D", "issue": "style"}])
        conv = self.store.get_conv(self.conv)
        self.assertEqual(conv.get("release_verdict"), "release")
        self.assertEqual(conv.get("release_fingerprint"), "fp-n")

    def test_release_with_no_findings_releases(self) -> None:
        self._apply("release", [])
        self.assertEqual(self.store.get_conv(self.conv).get("release_verdict"), "release")

    def test_lowercase_severity_is_still_blocking(self) -> None:
        """A model may emit lowercase; case must not defeat the veto."""
        self._apply("release", [{"severity": "a", "issue": "lowercase defect"}])
        self.assertEqual(self.store.get_conv(self.conv).get("release_verdict"), "stop")

    def test_truncated_review_still_fails_closed(self) -> None:
        """The pre-existing incomplete-review rule must survive the new veto."""
        self._apply("release", [], truncated=True)
        self.assertEqual(self.store.get_conv(self.conv).get("release_verdict"), "stop")

    def test_stop_stays_stop(self) -> None:
        self._apply("stop", [{"severity": "A", "issue": "x"}])
        self.assertEqual(self.store.get_conv(self.conv).get("release_verdict"), "stop")


if __name__ == "__main__":
    unittest.main()
