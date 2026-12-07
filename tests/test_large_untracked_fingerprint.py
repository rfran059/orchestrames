"""An untracked file over 8 KB must still be part of the release fingerprint.

The bug this pins: `combined` is both the review text AND the sha256 input for
`GitSnapshot.fingerprint`. For an untracked file above the 8 KB inline limit, `combined` contained
only the literal `(binary or >8KB)`, so the file's CONTENT was in neither the review nor the hash.
Editing such a file after a `release` verdict left the fingerprint bit-identical, and the commit
gate compared equal — an unreviewed large file could ride a released commit.

That is a different defect from `_hash_untracked_files` (which streams full content correctly):
that function feeds `compute_diff_fingerprint`, while the RELEASE uses the capture-derived
fingerprint over `combined`. The two hashes are separate, and only one of them saw the content.
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

from orchestrate import gitstate  # noqa: E402


class LargeUntrackedFileFingerprintTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="orch_bigfile_"))
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        for cmd in (["git", "init", "-q"],
                    ["git", "config", "user.email", "t@example.com"],
                    ["git", "config", "user.name", "t"]):
            subprocess.run(cmd, cwd=self.repo, check=True)
        (self.repo / "a.py").write_text("x = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-qm", "base"], cwd=self.repo, check=True)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _snap(self):
        return gitstate.collect_snapshot(str(self.repo), max_diff_chars=5_000_000)

    def test_editing_a_large_untracked_file_changes_the_fingerprint(self) -> None:
        big = self.repo / "big.py"
        big.write_text("PAYLOAD = 'A'\n" * 2000, encoding="utf-8")   # 30 KB, over the 8 KB limit
        first = self._snap()
        self.assertIsNotNone(first)
        fp1 = first.fingerprint
        self.assertNotIn("PAYLOAD", first.diff_text,
                         "precondition: a >8KB file must not be dumped inline")

        big.write_text("PAYLOAD = 'B'\n" * 2000, encoding="utf-8")
        fp2 = self._snap().fingerprint

        self.assertNotEqual(
            fp1, fp2,
            "a >8KB untracked file's content must be part of the release fingerprint; if it is "
            "not, an edit to it does not void the release that authorized it")

    def test_the_review_text_names_a_digest_rather_than_nothing(self) -> None:
        """The judge must be told the file exists and has identifiable content."""
        (self.repo / "big.py").write_text("PAYLOAD = 'A'\n" * 2000, encoding="utf-8")
        snap = self._snap()
        self.assertIn("big.py", snap.diff_text)
        self.assertIn("sha256=", snap.diff_text,
                      "the placeholder must carry a digest so the content is identifiable")

    def test_a_small_untracked_file_is_still_inlined(self) -> None:
        """The guard must not overfire: a small file is still reviewed in full."""
        (self.repo / "small.py").write_text("value = 42\n", encoding="utf-8")
        snap = self._snap()
        self.assertIn("value = 42", snap.diff_text,
                      "files under the inline limit must still be shown to the judge")

    def test_more_than_twenty_untracked_files_says_so(self) -> None:
        """A capped listing must announce the remainder instead of looking complete.

        `truncated` stays False for this case — the DIFF was not cut, only the untracked listing —
        so the marker is the judge's only signal that files are missing from the review.
        """
        for i in range(25):
            (self.repo / f"f{i:02d}.py").write_text(f"v = {i}\n", encoding="utf-8")
        snap = self._snap()
        self.assertIn("f00.py", snap.diff_text)
        self.assertNotIn("f24.py", snap.diff_text,
                         "precondition: the listing is capped at 20 files")
        self.assertIn("more untracked file", snap.diff_text,
                      "an omitted remainder must be named, not silently dropped")
        self.assertIn("5 more", snap.diff_text, "the count of omitted files must be exact")


if __name__ == "__main__":
    unittest.main()
