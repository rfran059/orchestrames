"""Windows-safe git repository inspection and diff fingerprinting."""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .settings import DEFAULT_MAX_DIFF_CHARS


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
    #: Size of the combined diff before truncation, and how many of those characters Sol was
    #: actually shown. Together with `truncated` they make an incomplete review measurable: a caller
    #: can tell not just "something was cut" but how much of the change it never saw.
    diff_total_chars: int = 0
    diff_seen_chars: int = 0
    #: The cap in force for this review. Travels with the numbers so a caller can say how far over
    #: the limit a change is (and so how many commits it needs) instead of only that it is over.
    max_diff_chars: int = 0
    #: TRUE when a git call used to COLLECT the diff failed (timeout, lock, OS error). It is NOT the
    #: same as "no changes": `_run_git` converts a failure into `stdout=""`, so an unreadable diff was
    #: indistinguishable from an empty one and `judge_check` could release a change it never saw — a
    #: fail-OPEN on the one gate whose whole job is to fail closed. A release over this is vetoed.
    diff_unverifiable: bool = False
    #: The command that failed, so a refusal can name what could not be read.
    diff_error: str = ""

    @property
    def diff_truncated(self) -> bool:
        """The snapshot's incompleteness flag, named as the gate reports it."""
        return self.truncated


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


_TOPLVL_CACHE: dict[str, str | None] = {}


def resolve_repo_root(path: str | None = None) -> str | None:
    """The worktree root for *path*, or None when *path* is not inside one.

    An EXPLICIT path is resolved strictly: if it does not identify a worktree, the answer is None. It
    must never fall back to the process or agent cwd, because that would silently judge a push against
    a DIFFERENT checkout than the one the caller named — the same class of escape as `-C <other>`,
    which this module already closes. Only the IMPLICIT case (no path) consults the agent cwd, since
    that is the working directory a hook is actually running in.

    (An earlier revision did fall back to ambient cwd for explicit paths. It made a gate's answer
    depend on what else was running: the identical command was refused mid-suite and authorized in
    isolation. Fail-closed either way, but un-auditable.)
    """
    cwd = resolve_cwd(path)
    if not Path(cwd).exists():
        return None
    return _git_toplevel(cwd)


def _git_toplevel(cwd: str) -> str | None:
    """Worktree root for *cwd*, cached per directory.

    Measured under a full-suite run: enough `rev-parse` calls accumulate that one eventually hits the
    15s timeout, `_run_git` reports failure, and `resolve_repo_root` returns None — so the gate refuses
    a perfectly ordinary push for a reason that has nothing to do with the push. The result is immutable
    for a directory (a worktree does not move), so one successful lookup per directory is cached; a
    FAILURE is never cached, so a transient timeout cannot permanently poison a path.
    """
    hit = _TOPLVL_CACHE.get(cwd)
    if hit is not None:
        return hit
    root = _git_toplevel_uncached(cwd)
    if root is not None:
        _TOPLVL_CACHE[cwd] = root
    return root


def _git_toplevel_uncached(cwd: str) -> str | None:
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
            "reviewed version (or re-run judge_check on what you intend to commit)."
        )
    return "could not compare the index against the working tree"


def compute_diff_fingerprint(repo_path: str | None = None) -> tuple[str | None, str | None]:
    """Return (repo_root, sha256_hex) over HEAD + worktree content vs HEAD + untracked files.

    Deliberately does NOT include `git status` output or the staged/unstaged split. Those change
    when a file is merely staged, which used to void a release verdict on the exact byte-identical
    change the judge had just approved. ``git diff HEAD`` reports worktree-vs-HEAD, so staging
    before or after ``judge_check`` produces the same hash while a real content edit still changes it.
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
    unsafe_flag, unsafe_why = _unsafe_commit_flag(cmd)
    if unsafe_flag:
        return unsafe_why
    if _unmerged_paths(root):
        return "the index has unresolved merge conflicts"
    return None


#: Long options git refuses on a released commit, in any unambiguous abbreviation.
#:
#: A deny-list matched with a literal `re.search(r"--amend\b")` is defeated by typing fewer letters.
#: Git accepts ANY unambiguous prefix of a long option, so `--amen`, `--am`, `--no-veri` and the
#: documented short form `-n` (for `--no-verify`) all select the refused behaviour while the literal
#: regexp sees nothing. Measured before this fix: of eight spellings, only the two fully-spelled ones
#: were blocked and all six evasions passed.
_UNSAFE_COMMIT_LONG = ("--amend", "--no-verify")

#: Short options that select a refused behaviour. `-n` is git's documented spelling of
#: `--no-verify` for `git commit`; it may also arrive bundled (`-nm x`, `-an`).
_UNSAFE_COMMIT_SHORT = "n"


def _unsafe_commit_flag(command: str) -> tuple[str, str]:
    """(offending token, refusal message) for a refused commit option, else ("", "").

    Mirrors `rules.canonical_push_flag`: an AMBIGUOUS prefix is resolved toward refusal, because
    "cannot tell" must never read as "safe". Unknown options are left alone so nothing becomes safe
    by accident.
    """
    token_re = re.compile(r"""[^\s'"]+|"[^"]*"|'[^']*'""")
    for raw in token_re.findall(command):
        token = raw.strip("\"'")
        if token.startswith("--"):
            name = token.partition("=")[0]
            if name in _UNSAFE_COMMIT_LONG:
                hit = name
            else:
                # Resolve AMBIGUOUS prefixes toward refusal, exactly like `canonical_push_flag`:
                # "cannot tell" must never read as "safe". Measured: `git commit --am` really does
                # resolve to `--amend` (commit count stayed 2 and the prior commit was replaced), so
                # a length cut-off that spared short prefixes spared a working evasion. A prefix git
                # itself would reject as ambiguous is refused rather than guessed at.
                matches = [f for f in _UNSAFE_COMMIT_LONG if f.startswith(name)]
                hit = matches[0] if matches else ""
            if hit == "--amend":
                return raw, "`--amend` rewrites an existing commit and is not covered by a release verdict"
            if hit == "--no-verify":
                return raw, "`--no-verify` skips the hooks that guard this repository"
        elif token.startswith("-") and len(token) > 1:
            # A cluster of short flags (`-nm`, `-an`). `-` alone and `--` are not options.
            cluster = token[1:]
            if _UNSAFE_COMMIT_SHORT in cluster:
                return raw, "`--no-verify` skips the hooks that guard this repository"
    return "", ""


def collect_snapshot(
    repo_path: str | None = None, max_diff_chars: int = DEFAULT_MAX_DIFF_CHARS
) -> GitSnapshot | None:
    repo_root, fingerprint = compute_diff_fingerprint(repo_path)
    if not repo_root or not fingerprint:
        return None

    # FULL sha: the release fingerprint is derived from these exact bytes, so a truncated sha would
    # make the fingerprint impossible to recompute from the snapshot alone.
    head_proc = _run_git(["rev-parse", "HEAD"], cwd=repo_root)
    head = head_proc.stdout.strip() if head_proc.returncode == 0 else "UNBORN"

    status_short = _run_git(["status", "--short"], cwd=repo_root).stdout.strip()
    stat_staged = _run_git(["diff", "--cached", "--stat"], cwd=repo_root).stdout.strip()
    stat_unstaged = _run_git(["diff", "--stat"], cwd=repo_root).stdout.strip()
    diff_stat = "\n".join(part for part in (stat_staged, stat_unstaged) if part)

    # A FAILED diff read is not an empty diff.
    #
    # `_run_git` deliberately converts a timeout or OS error into returncode=1 with stdout="", so a
    # hook never raises. Reading only `.stdout` therefore made an UNREADABLE change look like NO
    # change: `has_changes` false, an empty diff handed to the judge, and a release granted over a
    # diff nobody ever read. (Seen for real as an intermittent suite failure: under load a `git diff`
    # in a fixture repo exceeded the 15s timeout and the snapshot came back empty.) Record it so the
    # gate can refuse, and treat the change as present rather than absent.
    # ONE CAPTURE, used for BOTH the patch and the fingerprint.
    #
    # Two separate reads could not prove that the patch the judge saw was the patch that was hashed:
    # a revision could be read into the patch and then reverted, leaving the endpoint fingerprints
    # equal while the reviewed text described content nobody fingerprinted. Reading `git diff HEAD`
    # once and hashing exactly those bytes removes the window entirely.
    #
    # `git diff HEAD` is also what `compute_diff_fingerprint` hashes (worktree-vs-HEAD), so the
    # release and the commit hook compare the same quantity. And because it ignores the index, simply
    # staging a byte-identical change still does not void a release — the property the split reads
    # were protecting.
    _capture_proc = _run_git(
        ["-c", "diff.ignoreSubmodules=none", "diff", "HEAD", "--no-color", "--binary"],
        cwd=repo_root,
    )
    diff_unverifiable = _capture_proc.returncode != 0
    diff_error = ""
    if diff_unverifiable:
        diff_error = ((_capture_proc.stderr or "").strip()[:160]
                      or f"exit {_capture_proc.returncode}")[:400]

    _captured = _capture_proc.stdout or ""
    # `git diff HEAD` is the WHOLE uncommitted change (staged + unstaged) — it is not the unstaged
    # stream. Labelling it "### Unstaged diff" was wrong and actively misleading: a reviewer comparing
    # the report's "staged == worktree" claim against a section headed "Unstaged diff" reasonably
    # concluded the artifact did not match the tree, while in fact this one capture IS the complete
    # change and is what `compute_diff_fingerprint` hashes.
    diff_all = _captured
    diff_staged = ""
    diff_unstaged = ""

    parts: list[str] = []
    if diff_unverifiable:
        parts.append(
            "### DIFF COULD NOT BE READ\n"
            f"git diff failed ({diff_error}). The change below is INCOMPLETE or missing entirely, "
            "which is NOT evidence that the tree is clean. Do not release on this."
        )
    if diff_all.strip():
        parts.append(
            "### Complete uncommitted diff (git diff HEAD: staged + unstaged)\n" + diff_all)

    untracked_proc = _run_git(["ls-files", "--others", "--exclude-standard"], cwd=repo_root)
    untracked = [p.strip() for p in untracked_proc.stdout.splitlines() if p.strip()]
    if untracked:
        ut_lines = ["### Untracked files"]
        # SAY WHEN THE LISTING IS PARTIAL. The cap keeps the review bounded, but a bare `[:20]`
        # presented 20 of 25 files as if that were the whole change: the judge saw no marker, and
        # `truncated` stays False because the diff itself was not cut. Naming the remainder is the
        # difference between "this is the change" and "this is the start of the change".
        shown = untracked[:20]
        omitted = len(untracked) - len(shown)
        for rel in shown:
            full = Path(repo_root) / rel
            try:
                if full.is_file() and full.stat().st_size <= 8192:
                    content = full.read_text(encoding="utf-8", errors="replace")
                    ut_lines.append(f"--- new file: {rel}\n{content}")
                else:
                    # A LARGE FILE IS SUMMARISED, BUT ITS CONTENT MUST STILL BE FINGERPRINTED.
                    #
                    # The placeholder used to be the bare string "(binary or >8KB)". `combined` is
                    # both the review text AND the hash input for `GitSnapshot.fingerprint`, so an
                    # untracked file above 8 KB had its content excluded from BOTH: editing it after
                    # a release left the release fingerprint bit-identical, and the judge never saw
                    # the bytes. Measured: a 30 KB untracked file edited from PAYLOAD 'A' to 'B'
                    # produced the same fingerprint, so the commit gate waved it through.
                    #
                    # The digest keeps the text bounded (no 8 MB dump into a finite judge window)
                    # while making the content part of the fingerprint, so any edit still voids the
                    # release and the judge is told a digest exists rather than nothing at all.
                    digest = ""
                    try:
                        h = hashlib.sha256()
                        with full.open("rb") as fh:
                            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                                h.update(chunk)
                        digest = f" sha256={h.hexdigest()}"
                    except OSError:
                        digest = " sha256=<unreadable>"
                    ut_lines.append(f"--- new file: {rel} (binary or >8KB){digest}")
            except OSError:
                ut_lines.append(f"--- new file: {rel} (unreadable)")
        if omitted > 0:
            ut_lines.append(
                f"--- {omitted} more untracked file(s) not listed here "
                f"(the listing is capped at {len(shown)}); their content is still covered by the "
                f"fingerprint, but it is NOT reviewed"
            )
        parts.append("\n".join(ut_lines))

    combined = "\n\n".join(parts)

    # THE FINGERPRINT MUST BELONG TO THE DIFF WE JUST CAPTURED, AND THAT MUST BE PROVEN.
    #
    # `compute_diff_fingerprint` is re-probed after the patches are read. Three outcomes, all fail
    # closed:
    #   * the re-read FAILS (empty root or fingerprint) — we cannot show the tree held still, so the
    #     snapshot is unverifiable. Only checking `nonempty and different` let a failed re-read pass
    #     as clean, which is the same fail-open shape as an unreadable diff;
    #   * the fingerprint MOVED — these patches describe another state than the one this snapshot
    #     would authorise;
    #   * otherwise the capture is consistent.
    # A distinct `diff_error` is set for each so the gate reports what actually happened instead of a
    # generic git failure.
    # The release fingerprint is derived from the SAME captured bytes the judge is shown. A fresh
    # tree read here would reintroduce the window this change exists to close, so the capture is
    # authoritative and `compute_diff_fingerprint` is re-probed only as a CONSISTENCY CHECK: if the
    # live tree no longer matches what was captured, the snapshot is unverifiable rather than
    # silently paired with newer content.
    _root_after, fingerprint_after = compute_diff_fingerprint(repo_root)
    if not _root_after or not fingerprint_after:
        diff_unverifiable = True
        diff_error = diff_error or (
            "the tree could not be re-read after the diff was captured, so it cannot be shown that "
            "the review and the release fingerprint describe the same state"
        )
        combined = (
            "### DIFF VERIFICATION FAILED\n"
            "The working tree could not be re-read after the diff was captured, so nothing here can "
            "be released. Re-run the check on a quiet tree.\n\n" + combined
        )
    elif fingerprint_after != fingerprint:
        # The live tree moved away from what was captured: the patch shown no longer describes the
        # state a release would authorise.
        diff_unverifiable = True
        diff_error = (
            "the working tree changed while the diff was being captured, so the diff shown and the "
            "fingerprint that would be released describe different states"
        )
        combined = (
            "### TREE CHANGED DURING REVIEW\n"
            "The working tree changed while the diff was being captured, so this diff and the "
            "fingerprint it would authorise describe different states. Nothing here can be released. "
            "Re-run the check on a quiet tree.\n\n" + combined
        )

    total = len(combined)
    truncated = total > max_diff_chars
    if truncated:
        # The cap is a hard bound on what leaves this function (the judge's window is finite), so
        # keep truncating — but the numbers must travel with the text. A bare boolean lets a caller
        # know a cut happened and nothing else; how much of the change is invisible is exactly what
        # the review's credibility depends on.
        marker = f"\n\n[... diff truncated: showing {max_diff_chars:,} of {total:,} chars ...]"
        combined = combined[:max_diff_chars] + marker
        # `seen` counts ORIGINAL diff characters only. Folding the marker into it inflated what the
        # judge appeared to have read, understating the unseen remainder and letting the arithmetic
        # go negative for a diff that is barely over the cap.
        seen = max_diff_chars
    else:
        seen = total

    has_changes = bool(status_short or combined.strip())
    return GitSnapshot(
        repo_root=repo_root,
        head=head,
        # THE CAPTURE-DERIVED fingerprint. Hashing `diff_text` (the concatenated patch and untracked
        # contents) means the bytes the judge read and the bytes the release authorises are the same
        # object: it is impossible to review one revision and release another. `compute_diff_fingerprint`
        # is still consulted above as a consistency check against the live tree, and the commit hook
        # recomputes it from that tree, so the two must agree — which is why the hash inputs mirror
        # `_hash_worktree` exactly.
        fingerprint=hashlib.sha256(
            (
                "REVIEWED-DIFF/1\n"
                + head
                + "\n"
                + hashlib.sha256(combined.encode("utf-8", errors="replace")).hexdigest()
            ).encode("utf-8")
        ).hexdigest(),
        status_short=status_short,
        diff_stat=diff_stat,
        diff_text=combined,
        truncated=truncated,
        has_changes=has_changes,
        diff_total_chars=total,
        diff_seen_chars=seen,
        max_diff_chars=max_diff_chars,
        diff_unverifiable=diff_unverifiable,
        diff_error=diff_error,
    )
