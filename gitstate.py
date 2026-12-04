"""Windows-safe git repository inspection and diff fingerprinting."""

from __future__ import annotations

import hashlib
import os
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
    env = dict(os.environ)
    env.setdefault("GIT_OPTIONAL_LOCKS", "0")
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
                    chunk = fh.read(2 * 1024 * 1024)
                    hasher.update(chunk)
                    hasher.update(str(full.stat().st_size).encode("ascii"))
        except OSError:
            hasher.update(b"<unreadable>")


def compute_diff_fingerprint(repo_path: str | None = None) -> tuple[str | None, str | None]:
    """Return (repo_root, sha256_hex) over HEAD + status + staged/unstaged diffs + untracked files."""
    repo_root = resolve_repo_root(repo_path)
    if not repo_root:
        return None, None

    h = hashlib.sha256()
    head_proc = _run_git(["rev-parse", "HEAD"], cwd=repo_root)
    head = head_proc.stdout.strip() if head_proc.returncode == 0 else "UNBORN"
    h.update(b"HEAD\0")
    h.update(head.encode("utf-8"))

    status_proc = _run_git(["status", "--porcelain=v1", "-uall"], cwd=repo_root)
    h.update(b"\0STATUS\0")
    h.update(status_proc.stdout.encode("utf-8", errors="replace"))

    staged_proc = _run_git(["diff", "--cached", "--no-color", "--binary"], cwd=repo_root)
    h.update(b"\0STAGED\0")
    h.update(staged_proc.stdout.encode("utf-8", errors="replace"))

    unstaged_proc = _run_git(["diff", "--no-color", "--binary"], cwd=repo_root)
    h.update(b"\0UNSTAGED\0")
    h.update(unstaged_proc.stdout.encode("utf-8", errors="replace"))

    _hash_untracked_files(repo_root, h)
    return repo_root, h.hexdigest()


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
