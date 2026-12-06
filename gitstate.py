"""Windows-safe git repository inspection and diff fingerprinting."""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path


@dataclass
class GitSnapshot:
    repo_root: str
    head: str
    fingerprint: str
    status_short: str
    diff_stat: str
    diff_text: str
    truncated: bool
    has_changes: bool


def resolve_cwd(fallback: str | None = None) -> str:
    if fallback:
        return str(Path(fallback).expanduser().resolve())
    try:
        from agent.runtime_cwd import resolve_agent_cwd  # type: ignore

        cwd = resolve_agent_cwd()
        if cwd:
            return str(Path(cwd).resolve())
    except Exception:
        pass
    return str(Path.cwd().resolve())


def _run_git(args: list[str], cwd: str, timeout: int = 15) -> subprocess.CompletedProcess[str]:
    """Run git, converting timeout/OS errors into a failed result instead of raising.

    These helpers run inside pre_tool_call hooks. An escaping TimeoutExpired or FileNotFoundError
    would surface as a hook exception rather than a decision, so a failure is returned as a
    non-zero CompletedProcess: callers that compare output treat it as 'cannot verify', which
    makes the release gate BLOCK (fail closed) rather than crash or quietly allow.
    """
    env = dict(os.environ)
    env.setdefault("GIT_OPTIONAL_LOCKS", "0")
    try:
        return subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        # subprocess.CompletedProcess still carries the fields callers read (returncode/stdout).
        return subprocess.CompletedProcess(
            args=["git", *args], returncode=1, stdout="", stderr=f"git invocation failed: {exc}"
        )


def rev_parse_head(repo_path: str | None = None) -> str | None:
    """Full SHA of HEAD, or None."""
    root = resolve_repo_root(repo_path)
    if not root:
        return None
    proc = _run_git(["rev-parse", "HEAD"], cwd=root)
    sha = proc.stdout.strip()
    return sha if proc.returncode == 0 and sha else None


def remote_exists(name: str, repo_path: str | None = None) -> bool:
    """Is *name* a remote configured in this repository?

    The release gate must distinguish a remote NAME (`origin`) from a destination invented in the
    command (`/tmp/attacker.git`, `https://evil/x.git`, `C:\\repo`). The SHA proves which commit
    moves, never where it lands. Pattern-matching the string was both incomplete — it missed Windows
    drive paths and any relative path without a leading dot — and prone to refusing a legitimate
    remote whose name merely looks odd. git itself is the authority on what is configured.
    """
    root = resolve_repo_root(repo_path)
    if not root or not name:
        return False
    proc = _run_git(["remote", "get-url", name], cwd=root)
    return proc.returncode == 0 and bool(proc.stdout.strip())


def rev_parse_ref(ref: str, repo_path: str | None = None) -> str | None:
    """Full SHA a branch/ref currently points at, or None."""
    root = resolve_repo_root(repo_path)
    if not root or not ref:
        return None
    proc = _run_git(["rev-parse", "--verify", f"{ref}^{{commit}}"], cwd=root)
    sha = proc.stdout.strip()
    return sha if proc.returncode == 0 and sha else None


def resolve_repo_root(path: str | None = None) -> str | None:
    cwd = resolve_cwd(path)
    if not Path(cwd).exists():
        return None
    try:
        proc = _run_git(["rev-parse", "--show-toplevel"], cwd=cwd)
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    root = proc.stdout.strip()
    return str(Path(root).resolve()) if root else None


def _hash_untracked_files(repo_root: str, hasher: "hashlib._Hash") -> None:
    """Hash the FULL content of every untracked file.

    Previously only the first 2 MB of each file was read, so an edit past that offset never voided
    a release. Files are streamed in 1 MiB chunks now; there is no sampling.
    """
    proc = _run_git(["ls-files", "--others", "--exclude-standard", "-z"], cwd=repo_root)
    if proc.returncode != 0 or not proc.stdout:
        return
    for rel in sorted(p for p in proc.stdout.split("\0") if p):
        hasher.update(b"UNTRACKED\0")
        hasher.update(rel.encode("utf-8", errors="replace"))
        hasher.update(b"\0")
        full = Path(repo_root) / rel
        try:
            if full.is_file():
                with full.open("rb") as fh:
                    while True:
                        chunk = fh.read(1024 * 1024)
                        if not chunk:
                            break
                        hasher.update(chunk)
                hasher.update(str(full.stat().st_size).encode("ascii"))
        except OSError:
            hasher.update(b"<unreadable>")


def _hash_worktree(repo_root: str, hasher: "hashlib._Hash") -> None:
    """Hash tracked file content as it exists in the WORKTREE, not as staged.

    ``git diff --binary`` is a diff against HEAD, so it is identical whether the change is staged or
    not — that is what makes the fingerprint independent of `git add`. Untracked files are hashed
    separately because no git command reports them.
    """
    proc = _run_git(
        ["-c", "diff.ignoreSubmodules=none", "diff", "HEAD", "--no-color", "--binary"],
        cwd=repo_root,
    )
    hasher.update(b"\0WORKTREE-VS-HEAD\0")
    # A FAILED git invocation also produces empty stdout. Hashing empty output would make a broken
    # repo look like a clean one and could match a release taken while git was still working, so a
    # non-zero exit is folded into the hash instead of silently contributing nothing.
    if proc.returncode != 0:
        hasher.update(b"<GIT-DIFF-FAILED>")
        hasher.update(str(proc.returncode).encode("ascii"))
    hasher.update(proc.stdout.encode("utf-8", errors="replace"))
    _hash_untracked_files(repo_root, hasher)


def staged_index_problem(repo_root: str) -> str | None:
    """Why the INDEX differs from the working tree, or None.

    This closes a real hole in the worktree-vs-HEAD fingerprint. That hash compares HEAD to the
    WORKING TREE, so a caller could stage one version of a file and leave a different, approved-
    looking version in the worktree: the fingerprint would still match while `git commit` recorded
    the unreviewed staged content. A release authorizes exactly what will be committed, so a
    commit is refused unless the index and the worktree agree.

    ``git diff --quiet`` (no ``--cached``) is exactly that comparison: "" (empty) means every
    staged path matches its worktree copy.
    """
    # Submodule ignoring would let a staged gitlink differ from the worktree while `git diff`
    # still exits 0, so the equality this helper claims would not hold. Diff explicitly always.
    proc = _run_git(
        ["-c", "diff.ignoreSubmodules=none", "diff", "--quiet", "--no-ext-diff"], cwd=repo_root
    )
    if proc.returncode == 0:
        return None
    if proc.returncode == 1:
        changed = _run_git(
            ["-c", "diff.ignoreSubmodules=none", "diff", "--name-only"], cwd=repo_root
        ).stdout.split()
        listed = ", ".join(changed[:5]) or "unknown paths"
        return (
            "the staged content differs from the working tree "
            f"({listed}). A release authorizes exactly what will be committed, so stage the "
            "reviewed version (or re-run sol_check on what you intend to commit)."
        )
    return "could not compare the index against the working tree"


def compute_diff_fingerprint(repo_path: str | None = None) -> tuple[str | None, str | None]:
    """Return (repo_root, sha256_hex) over HEAD + worktree content vs HEAD + untracked files.

    Deliberately does NOT include `git status` output or the staged/unstaged split. Those change
    when a file is merely staged, which used to void a release verdict on the exact byte-identical
    change the judge had just approved. ``git diff HEAD`` reports worktree-vs-HEAD, so staging
    before or after ``sol_check`` produces the same hash while a real content edit still changes it.
    """
    repo_root = resolve_repo_root(repo_path)
    if not repo_root:
        return None, None

    h = hashlib.sha256()
    head_proc = _run_git(["rev-parse", "HEAD"], cwd=repo_root)
    head = head_proc.stdout.strip() if head_proc.returncode == 0 else "UNBORN"
    h.update(b"HEAD\0")
    h.update(head.encode("utf-8"))
    _hash_worktree(repo_root, h)
    return repo_root, h.hexdigest()


def _unmerged_paths(repo_root: str) -> list[str]:
    """Paths with unresolved merge conflicts: a commit would record something unreviewed."""
    proc = _run_git(["diff", "--name-only", "--diff-filter=U"], cwd=repo_root)
    return [p.strip() for p in proc.stdout.splitlines() if p.strip()]


def commit_problem(repo_path: str | None, command: str) -> str | None:
    """Why this commit cannot be verified against a release, or None.

    A released verdict covers ONE new commit on top of the reviewed base. History rewrites,
    hook-skipping, and staged content that differs from the reviewed worktree are refused rather
    than trusted, because the pre-commit check cannot see what `git commit --amend` or `-a` will
    actually record.
    """
    root = resolve_repo_root(repo_path)
    if not root:
        return "no released git repository is recorded for this conversation"
    cmd = command or ""
    if re.search(r"(?i)(?:^|\s)--amend\b", cmd):
        return "`--amend` rewrites an existing commit and is not covered by a release verdict"
    if re.search(r"(?i)(?:^|\s)--no-verify\b", cmd):
        return "`--no-verify` skips the hooks that guard this repository"
    if _unmerged_paths(root):
        return "the index has unresolved merge conflicts"
    return None


def collect_snapshot(repo_path: str | None = None, max_diff_chars: int = 24000) -> GitSnapshot | None:
    repo_root, fingerprint = compute_diff_fingerprint(repo_path)
    if not repo_root or not fingerprint:
        return None

    head_proc = _run_git(["rev-parse", "--short", "HEAD"], cwd=repo_root)
    head = head_proc.stdout.strip() if head_proc.returncode == 0 else "UNBORN"

    status_short = _run_git(["status", "--short"], cwd=repo_root).stdout.strip()
    stat_staged = _run_git(["diff", "--cached", "--stat"], cwd=repo_root).stdout.strip()
    stat_unstaged = _run_git(["diff", "--stat"], cwd=repo_root).stdout.strip()
    diff_stat = "\n".join(part for part in (stat_staged, stat_unstaged) if part)

    diff_staged = _run_git(["diff", "--cached", "--no-color"], cwd=repo_root).stdout
    diff_unstaged = _run_git(["diff", "--no-color"], cwd=repo_root).stdout

    parts: list[str] = []
    if diff_staged.strip():
        parts.append("### Staged diff\n" + diff_staged)
    if diff_unstaged.strip():
        parts.append("### Unstaged diff\n" + diff_unstaged)

    untracked_proc = _run_git(["ls-files", "--others", "--exclude-standard"], cwd=repo_root)
    untracked = [p.strip() for p in untracked_proc.stdout.splitlines() if p.strip()]
    if untracked:
        ut_lines = ["### Untracked files"]
        for rel in untracked[:20]:
            full = Path(repo_root) / rel
            try:
                if full.is_file() and full.stat().st_size <= 8192:
                    content = full.read_text(encoding="utf-8", errors="replace")
                    ut_lines.append(f"--- new file: {rel}\n{content}")
                else:
                    ut_lines.append(f"--- new file: {rel} (binary or >8KB)")
            except OSError:
                ut_lines.append(f"--- new file: {rel} (unreadable)")
        parts.append("\n".join(ut_lines))

    combined = "\n\n".join(parts)
    truncated = False
    if len(combined) > max_diff_chars:
        combined = combined[:max_diff_chars] + f"\n\n[... diff truncated at {max_diff_chars} chars ...]"
        truncated = True

    has_changes = bool(status_short or combined.strip())
    return GitSnapshot(
        repo_root=repo_root,
        head=head,
        fingerprint=fingerprint,
        status_short=status_short,
        diff_stat=diff_stat,
        diff_text=combined,
        truncated=truncated,
        has_changes=has_changes,
    )
