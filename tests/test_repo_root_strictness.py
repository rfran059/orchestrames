"""An explicit path that is not a worktree must fail CLOSED, never wander to another checkout.

Sol's finding (B): `resolve_repo_root` fell back to the process/agent cwd when an existing explicit
path was not inside a repository. That is the same escape `-C <other>` already closes — a release made
in repo A must not be judged against repo B — and it made the gate's answer depend on ambient state:
the identical command was refused mid-suite (agent cwd not a repo) and authorized in isolation.

Two checkouts are set up here: one real (the plugin) and one that is a plain directory with no `.git`.
"""
from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

from orchestrate import gitstate  # noqa: E402


class ExplicitPathMustBeStrictTests(unittest.TestCase):
    def test_an_explicit_non_repo_path_resolves_to_no_repo(self) -> None:
        with tempfile.TemporaryDirectory(prefix="not-a-repo-") as tmp:
            self.assertIsNone(
                gitstate.resolve_repo_root(tmp),
                "an explicit non-repo path resolved to some OTHER checkout; a push there would be "
                "judged against a repository the caller never named",
            )

    def test_a_non_repo_path_inside_a_repo_still_resolves_to_that_repo(self) -> None:
        """The opposite direction: a real subdirectory must still find its worktree."""
        sub = ROOT / "tests"
        self.assertEqual(
            Path(gitstate.resolve_repo_root(str(sub))).resolve(), ROOT.resolve(),
            "a genuine subdirectory of the plugin no longer resolves to the plugin",
        )

    def test_an_invalid_explicit_path_cannot_be_judged_by_the_agent_cwd(self) -> None:
        """Point the agent cwd at a real repo and confirm an invalid path does NOT inherit it."""
        other = Path(tempfile.mkdtemp(prefix="other-checkout-"))
        try:
            subprocess.run(["git", "init", "-q"], cwd=other, check=False,
                           capture_output=True)
            real = gitstate.resolve_cwd
            gitstate.resolve_cwd = lambda p=None: (  # type: ignore[assignment]
                str(other) if p is None else real(p))
            try:
                with tempfile.TemporaryDirectory(prefix="not-a-repo2-") as tmp:
                    self.assertIsNone(
                        gitstate.resolve_repo_root(tmp),
                        "an invalid explicit path inherited the AGENT cwd's repository; the answer "
                        "now depends on what else is running, which cannot be audited",
                    )
                    # And the implicit case still uses the agent cwd, which is correct for hooks.
                    self.assertEqual(Path(gitstate.resolve_repo_root(None)).resolve(),
                                     other.resolve(),
                                     "the implicit (hook) case must still use the agent cwd")
            finally:
                gitstate.resolve_cwd = real  # type: ignore[assignment]
        finally:
            import shutil
            shutil.rmtree(other, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
