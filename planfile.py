"""Per-project plan / request ledger: locate, create, append, and gate on judge approval.

Every orchestrated project keeps one file — by default ``docs/REQUEST-LEDGER.md`` — that records what
the operator asked for, in the order they asked for it. It is APPEND-ONLY: a new request adds the next
numbered entry (``R13``, ``R14``, ...) and never rewrites what came before, so a request that arrives
mid-work cannot be lost by a later rewrite. ``docs/REQUEST-LEDGER.md`` in this repository is the first
instance of the format; this module is the machinery that creates, validates and gates it.

Why this is a control and not a note: the failure this plugin keeps producing is DRIFT — a green test
suite while the requested behaviour is absent. A judge-blessed plan is the artifact that says what
"done" means, independently of whatever the agent believes it built. The approval is bound to a
fingerprint of the plan's content, exactly as the release gate binds its verdict to a diff
fingerprint (see ``gates.GateHandlers._apply_verdict`` and ``runtime._check_release_gate``), so an
edit after approval makes the approval STALE instead of silently transferring to different text.

Nothing in this module calls a model. The judge is invoked through ``gates.judge_check`` /
``gates.judge_plan`` and records its verdict here.
"""

from __future__ import annotations

import hashlib
import contextlib
import os
import re
import threading
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import gitstate

#: Per-ledger write locks, keyed by resolved path.
#:
#: `append_request` and `set_status` both read the WHOLE file and write it back. Without a lock two
#: writers interleave: an append that lands between `set_status`'s read and its write is erased, and
#: two concurrent appends can allocate the SAME request id because both compute `_next_id` from the
#: same snapshot. Losing a request is the exact failure this module exists to prevent, and a
#: duplicated id makes every later status update ambiguous, so the write path is serialised.
_LEDGER_LOCKS: dict[str, threading.RLock] = {}
_LEDGER_LOCKS_GUARD = threading.Lock()


def _ledger_lock(path: Path) -> threading.RLock:
    """The re-entrant lock for one ledger file (process-local)."""
    try:
        key = str(path.resolve()).lower()
    except OSError:
        key = str(path).lower()
    with _LEDGER_LOCKS_GUARD:
        lock = _LEDGER_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _LEDGER_LOCKS[key] = lock
        return lock


#: Depth is THREAD-local and module-level, exactly like `store._LOCK_DEPTH`. flock/msvcrt lock
#: against a file DESCRIPTOR, so a nested acquisition on the same thread would open a second
#: descriptor and block forever on itself. Tracking depth per thread makes the lock re-entrant for the
#: nesting this module actually does (`ensure_plan` -> `append_request` -> `_write_ledger`).
_LEDGER_LOCK_DEPTH = threading.local()


@contextlib.contextmanager
def _ledger_file_lock(path: Path):
    """Exclusive lock on one ledger file, held ACROSS PROCESSES.

    `_ledger_lock` is a `threading.RLock`, so it serialises threads inside ONE process. The gateway and
    a CLI are separate processes with their own RLocks: both can read the ledger, both can grant the
    next `R<n>`, and the second write overwrites the first — a request the operator filed silently
    disappears. The same lost-update applies to `set_status`, whose read-modify-write can drop a
    status change made by the other process.

    This mirrors `OrchestrateStore._cross_process_lock`, which already closes the identical hole for
    `budget.json`/`state.json` (measured there: 4 processes x 25 updates landed 25 of 100). A no-op
    where the platform has neither fcntl nor msvcrt: degrading to in-process serialisation is never
    worse than before.
    """
    depth = getattr(_LEDGER_LOCK_DEPTH, "depth", 0)
    if depth:
        _LEDGER_LOCK_DEPTH.depth = depth + 1
        try:
            yield
        finally:
            _LEDGER_LOCK_DEPTH.depth = depth
        return

    fh = None
    _LEDGER_LOCK_DEPTH.depth = 1
    try:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            # A sibling of the ledger, not the ledger itself: locking the file we are about to replace
            # would drop the lock at the moment `os.replace` swaps the inode.
            lock_path = path.with_name(f".{path.name}.lock")
            fh = open(lock_path, "a+", encoding="utf-8")
            try:
                import fcntl  # POSIX
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            except ImportError:
                try:
                    import msvcrt  # Windows
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
                except (ImportError, OSError):
                    pass  # in-process lock only
        except OSError:
            fh = None
        yield
    finally:
        _LEDGER_LOCK_DEPTH.depth = 0
        if fh is not None:
            try:
                try:
                    import fcntl
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except ImportError:
                    import msvcrt
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            except Exception:
                pass
            fh.close()


def _atomic_replace(target: Path, text: str) -> None:
    """Replace *target* with *text* so a failure cannot leave it half-written.

    `Path.write_text` truncates first, so an error (or a crash) between truncate and write destroys
    the file — and for a plan ledger that means the user's accepted requests are gone. Writing a
    sibling temp file in the same directory and renaming means the original is either untouched or
    wholly superseded.
    """
    # A UNIQUE temp name, matching store._write_json_atomic. `.{name}.{pid}.tmp` collides for two
    # writes in the same process: one writer's os.replace moves the file out from under the other, and
    # the loser either fails or interleaves its payload through the same path. The lock masks this
    # today, but a temp name that is only safe *because* of a caller's lock is a trap for the next
    # call site. The uuid makes the collision impossible regardless of who calls this.
    tmp = target.with_name(f".{target.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    with tmp.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, target)

#: Where the ledger lives inside a project. One name, so `find_plan`, `ensure_plan` and the gate
#: cannot disagree about which file they are enforcing.
PLAN_RELATIVE_PATH = "docs/REQUEST-LEDGER.md"

#: The status vocabulary. `?` is not a failure state: it means the interpretation of a request is
#: unconfirmed and the operator has to say what they meant.
STATUSES = ("DONE", "BUILD", "TODO", "?")

#: The transitions that do not manufacture a claim.
#:
#: `TODO -> DONE` is deliberately ABSENT. Skipping BUILD would assert the request was implemented
#: without ever being represented as in-progress, and the whole point of this file is that a status
#: is a statement about reality. `DONE -> BUILD` is legal because the honest regression (shipped,
#: then broken) must be recordable.
LEGAL_TRANSITIONS: dict[str, set[str]] = {
    "?": {"TODO", "BUILD", "DONE"},
    "TODO": {"BUILD", "?"},
    "BUILD": {"DONE", "?"},
    "DONE": {"BUILD"},
}

#: Statuses that assert work was finished, and therefore need evidence recorded with them.
EVIDENCE_REQUIRED = {"DONE"}

_STATUS_LINE = re.compile(r"^\*\*Status:\*\*\s*(.*)$")
_ENTRY_HEADING = re.compile(r"^###\s+(R\d+)\s*[—–-]\s*(.+?)\s*$")
_FIELD_LINE = re.compile(r"^\*\*([A-Za-z][^*:]*):\*\*\s*(.*)$")
_SECTION_END = re.compile(r"^(?:##\s|---\s*$)")

PLAN_HEADER = """# Orchestrate — Request Ledger & Build Plan

**Purpose.** This file is the single source of truth for everything the operator has asked for in
this project. Every request gets an entry. New requests are APPENDED, never lost. Status is one of:

| Status | Meaning |
|---|---|
| `DONE` | Implemented AND verified in the deployed artifact (not just in source, not just green tests) |
| `BUILD` | Implemented in source, not yet verified in the deployed artifact |
| `TODO` | Requested, not started |
| `?` | Interpretation unclear — needs the operator to confirm |

**This file is APPEND-ONLY.** A new request adds an entry with the next free id; existing entries are
never rewritten, so nothing is lost when requests arrive mid-work. `orchestrate_plan` owns the
writes — do not hand-edit history into shape.

**Status honesty.** `DONE` means verified, and the status line must carry the evidence that proves
it. A green test suite is not evidence that a request shipped.

**Judge approval.** The judge reviews this file for quality: are the requirements concrete, testable
and complete, and are the statuses honest? Its approval is bound to a sha256 fingerprint of the
entries below, so ANY edit to an entry after approval makes the approval STALE — and an unapproved,
stale, or missing plan blocks `git commit` in the high-risk lane. Re-run `judge_check` after editing.

---

## Requests
"""


@dataclass
class PlanEntry:
    """One numbered request, with the byte range it occupies in the file."""

    id: str
    number: int
    title: str
    status: str = "TODO"
    status_note: str = ""
    fields: dict[str, str] = field(default_factory=dict)
    body: str = ""
    start: int = 0  #: 0-based index of the `### R<n>` line
    end: int = 0  #: 0-based index one past the entry's last line
    status_line: int | None = None

    def field(self, name: str) -> str:
        """A field by case-insensitive, suffix-insensitive name ('Asked', 'Asked (earlier)')."""
        want = name.strip().lower()
        for key, value in self.fields.items():
            norm = key.strip().lower()
            if norm == want or norm.startswith(want + " ") or norm.startswith(want + "("):
                return value
        return ""


@dataclass
class Plan:
    path: Path
    entries: list[PlanEntry]
    fingerprint: str
    text: str = ""

    def entry(self, entry_id: str) -> PlanEntry | None:
        want = str(entry_id or "").strip().upper()
        for item in self.entries:
            if item.id.upper() == want:
                return item
        return None

    def counts(self) -> dict[str, int]:
        out = {status: 0 for status in STATUSES}
        for item in self.entries:
            out[item.status] = out.get(item.status, 0) + 1
        return out


def _read_text(path: Path) -> str:
    raw = path.read_bytes().decode("utf-8", errors="replace")
    return raw.replace("\r\n", "\n").replace("\r", "\n")


def _normalise_block(text: str) -> str:
    """Collapse cosmetic whitespace so a fingerprint tracks CONTENT, not trailing spaces."""
    lines = [line.rstrip() for line in str(text or "").split("\n")]
    while lines and not lines[-1].strip():
        lines.pop()
    return "\n".join(lines)


def fingerprint_entries(entries: list[PlanEntry], body: str = "") -> str:
    """sha256 over the plan's entries AND the whole body they were parsed from.

    The entries alone are not enough, and the earlier version of this function was wrong for that
    reason. Hashing only recognised `### R<n>` entries means substantive prose in any other position —
    a preamble that states the actual requirement, a paragraph between sections, trailing caveats —
    is invisible to the fingerprint. Rewriting that text kept an approval alive for content the judge
    never saw, which defeats the point of binding a verdict to content.

    The body is hashed in NORMALISED form (trailing whitespace stripped, blank-line runs collapsed) so
    a cosmetic re-render still does not void an approval — that property was the original intent and
    it is preserved. What changes is that real prose is no longer excluded.

    The entry serialisation is kept as well: it is stable under reformatting of the entry headings, so
    a fancy-arrow change in a title alone does not churn the fingerprint beyond the body's own delta.
    """
    parts: list[str] = ["PLANFILE/2"]
    normalised = _normalise_block(body)
    if normalised:
        parts.append("BODY")
        parts.append(_collapse_blank_runs(normalised))
    for item in entries:
        parts.append(f"@@{item.id}|{_normalise_block(item.title)}")
        for key in sorted(item.fields):
            parts.append(f"{key.strip().lower()}= {_normalise_block(item.fields[key])}")
        parts.append(f"status= {item.status}")
        parts.append(f"note= {_normalise_block(item.status_note)}")
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()


def _collapse_blank_runs(text: str) -> str:
    """Collapse runs of blank lines so only a CONTENT change moves the fingerprint."""
    return re.sub(r"\n{2,}", "\n\n", text)


def parse_plan_text(text: str) -> tuple[list[PlanEntry], str]:
    """Parse ledger text into entries. Returns (entries, fingerprint)."""
    lines = _normalise_block(text).split("\n")
    entries: list[PlanEntry] = []
    current: PlanEntry | None = None
    field_key: str | None = None

    def close(end: int) -> None:
        nonlocal current, field_key
        if current is not None:
            current.end = end
            current.body = "\n".join(lines[current.start:end])
            entries.append(current)
        current = None
        field_key = None

    for idx, line in enumerate(lines):
        heading = _ENTRY_HEADING.match(line)
        if heading:
            close(idx)
            current = PlanEntry(
                id=heading.group(1),
                number=int(heading.group(1)[1:]),
                title=heading.group(2),
                start=idx,
            )
            continue
        if _SECTION_END.match(line) and (line.startswith("##") or line.strip() == "---"):
            # An entry ends at the next `##` section or horizontal rule.
            close(idx)
            continue
        if current is None:
            continue
        status = _STATUS_LINE.match(line)
        if status:
            raw = status.group(1).strip()
            token = re.search(r"`([^`]+)`", raw)
            value = token.group(1).strip() if token else raw.split()[0] if raw else ""
            current.status = value.upper()
            close_tick = raw.find("`", 1)
            note = raw[close_tick + 1:] if close_tick >= 0 else ""
            current.status_note = note.strip().strip("`").strip().lstrip("—-").strip()
            current.status_line = idx
            field_key = "Status"
            current.fields["Status"] = raw
            continue
        fieldline = _FIELD_LINE.match(line)
        if fieldline:
            key = fieldline.group(1).strip()
            field_key = key
            current.fields[key] = fieldline.group(2).strip()
            continue
        if field_key and line.strip():
            # Continuation of a multi-line field value (the ledger's Asked/Spec blocks wrap).
            current.fields[field_key] = (current.fields[field_key] + " " + line.strip()).strip()
    close(len(lines))
    return entries, fingerprint_entries(entries, text)


def parse_plan(path: str | os.PathLike[str]) -> dict[str, Any]:
    """Parse a plan file into a JSON-shaped dict with a content fingerprint.

    Never raises for a malformed body: a ledger missing an entry is a smaller problem than a gate
    that crashes, and the fingerprint still binds to whatever text is actually there.
    """
    target = Path(path)
    if not target.exists():
        return {"path": str(target), "exists": False, "entries": [], "fingerprint": "",
                "counts": {status: 0 for status in STATUSES}}
    text = _read_text(target)
    entries, fingerprint = parse_plan_text(text)
    plan = Plan(path=target, entries=entries, fingerprint=fingerprint, text=text)
    return {
        "path": str(target),
        "exists": True,
        "entries": [
            {
                "id": item.id,
                "number": item.number,
                "title": item.title,
                "status": item.status,
                "status_note": item.status_note,
                "asked": item.field("Asked"),
                "spec": item.field("Spec"),
                "fields": dict(item.fields),
            }
            for item in entries
        ],
        "fingerprint": fingerprint,
        "counts": plan.counts(),
    }


def _load(path: Path) -> Plan:
    text = _read_text(path)
    entries, fingerprint = parse_plan_text(text)
    return Plan(path=path, entries=entries, fingerprint=fingerprint, text=text)


def _resolve_base(cwd: str | os.PathLike[str] | None) -> tuple[Path, str | None]:
    """(directory the plan is relative to, repo root or None) for an explicit *cwd*.

    The repo root comes from ``gitstate.resolve_repo_root``, which resolves ``git rev-parse
    --show-toplevel`` against the EXPLICIT path and never falls back to the ambient process cwd. That
    matters here for the same reason it matters in the release gate: the plan this gate reads must be
    the plan of the checkout the caller named, not of whatever directory the process happened to be
    in. A second resolver would be free to disagree with the first.
    """
    base = Path(cwd).expanduser() if cwd else Path(gitstate.resolve_cwd())
    try:
        base = base.resolve()
    except OSError:
        pass
    root = gitstate.resolve_repo_root(str(base))
    if root:
        return Path(root), root
    return base, None


def _explicit_path(override: str, base: Path) -> Path:
    candidate = Path(override).expanduser()
    if not candidate.is_absolute():
        candidate = base / candidate
    if candidate.is_dir() or str(override).endswith(("/", "\\")):
        candidate = candidate / PLAN_RELATIVE_PATH
    return candidate


def find_plan(
    cwd: str | os.PathLike[str] | None = None, *, override: str | None = None
) -> Path | None:
    """The plan file for *cwd*, or None when the project has none yet.

    Resolution order: an explicit ``plan_file`` config override, else ``<repo-root>/docs/
    REQUEST-LEDGER.md`` when *cwd* is inside a git worktree, else ``<cwd>/docs/REQUEST-LEDGER.md``.
    """
    base, root = _resolve_base(cwd)
    if override:
        candidate = _explicit_path(str(override), Path(root) if root else base)
        return candidate if candidate.is_file() else None
    candidate = (Path(root) if root else base) / PLAN_RELATIVE_PATH
    return candidate if candidate.is_file() else None


def ensure_plan(
    cwd: str | os.PathLike[str] | None = None, *, override: str | None = None
) -> Path:
    """The project's plan file, created with the canonical header when absent."""
    existing = find_plan(cwd, override=override)
    if existing is not None:
        return existing
    base, root = _resolve_base(cwd)
    target = (
        _explicit_path(str(override), Path(root) if root else base)
        if override
        else (Path(root) if root else base) / PLAN_RELATIVE_PATH
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    # SERIALISED AND EXCLUSIVE. `ensure_plan` runs BEFORE `append_request`, which takes the ledger
    # lock, so an unserialised creator could pass its own `exists()` check, be overtaken by a writer
    # that populates the ledger, and then TRUNCATE it back to the header. Creating under the same
    # lock and using exclusive creation ('x') makes the create-once guarantee real.
    # BOTH locks: the RLock serialises threads here, the file lock serialises PROCESSES (gateway
    # + CLI). Without the second, two processes both read the ledger, both grant the next id, and
    # the later write erases the earlier request.
    with _ledger_lock(target), _ledger_file_lock(target):
        try:
            with target.open("x", encoding="utf-8", newline="\n") as fh:
                fh.write(PLAN_HEADER)
        except FileExistsError:
            # Someone else created it between the check and here; keep THEIR bytes.
            pass
    return target


def _next_id(entries: list[PlanEntry]) -> str:
    highest = max((item.number for item in entries), default=0)
    return f"R{highest + 1}"


def append_request(
    path: str | os.PathLike[str],
    title: str,
    body: str,
    *,
    source: str = "operator",
    status: str = "TODO",
) -> str:
    """APPEND one numbered request and return its id.

    Existing entries are never rewritten: the new block is written in append mode, so everything
    already in the file stays byte-identical. Idempotent on an identical (title, body) pair, because a
    retried tool call must not duplicate a request — losing a request is the bug this file exists to
    prevent, and inventing a duplicate of one is the same failure from the other side.
    """
    target = Path(path)
    # Serialised: this reads the WHOLE ledger and writes it back, so an interleaved writer
    # could be erased mid-flight and two appends could take the same id.
    # BOTH locks: the RLock serialises threads here, the file lock serialises PROCESSES (gateway
    # + CLI). Without the second, two processes both read the ledger, both grant the next id, and
    # the later write erases the earlier request.
    with _ledger_lock(target), _ledger_file_lock(target):
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(PLAN_HEADER, encoding="utf-8", newline="\n")
        plan = _load(target)
        want_title = _normalise_block(title)
        want_body = _normalise_block(body)
        for item in plan.entries:
            if (_normalise_block(item.title) == want_title
                    and _normalise_block(item.field("Asked")) == want_body):
                return item.id

        entry_id = _next_id(plan.entries)
        status_value = status.strip().upper() if status else "TODO"
        if status_value not in STATUSES:
            status_value = "TODO"
        block = (
            f"\n### {entry_id} — {title.strip()}\n\n"
            f"**Asked:** {body.strip()}\n"
            f"**Status:** `{status_value}`\n"
            f"**Source:** {source.strip() or 'operator'}\n"
        )
        text = plan.text
        if text and not text.endswith("\n"):
            text += "\n"
        # Append-only: open in append mode so the bytes already on disk are never re-encoded.
        with target.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(block)
        return entry_id


def transition_problem(current: str, target: str) -> str | None:
    """Why *current -> target* is not a legal status transition, or None when it is."""
    cur = str(current or "").strip().upper()
    want = str(target or "").strip().upper()
    if want not in STATUSES:
        return f"{want or '(empty)'} is not one of {', '.join(STATUSES)}"
    if cur == want:
        return None
    if cur not in LEGAL_TRANSITIONS:
        return f"the entry's current status {cur!r} is not recognised, so no transition is legal"
    if want in LEGAL_TRANSITIONS.get(cur, set()):
        return None
    allowed = ", ".join(sorted(LEGAL_TRANSITIONS.get(cur, set()))) or "nothing"
    extra = ""
    if want == "DONE" and cur == "TODO":
        extra = " — a request that was never BUILD cannot be DONE: implemented-and-verified is being skipped"
    return f"{cur} -> {want} is not a legal transition (from {cur} you may move to: {allowed}){extra}"


def set_status(
    path: str | os.PathLike[str],
    entry_id: str,
    status: str,
    *,
    evidence: str | None = None,
) -> bool:
    """Move ONE entry to *status*. Returns False when the transition is refused.

    Only the entry's ``Status`` field is rewritten; every other byte of the file is preserved. A
    ``DONE`` transition additionally requires *evidence*, because 'implemented and verified' is a
    claim about the world and this file is only useful if its claims are backed.
    """
    target = Path(path)
    # Serialised: this reads the WHOLE ledger and writes it back, so an interleaved writer
    # could be erased mid-flight and two appends could take the same id.
    # BOTH locks: the RLock serialises threads here, the file lock serialises PROCESSES (gateway
    # + CLI). Without the second, two processes both read the ledger, both grant the next id, and
    # the later write erases the earlier request.
    with _ledger_lock(target), _ledger_file_lock(target):
        if not target.exists():
            return False
        plan = _load(target)
        item = plan.entry(entry_id)
        if item is None:
            return False
        want = str(status or "").strip().upper()
        if transition_problem(item.status, want) is not None:
            return False
        note = _normalise_block(evidence or "").replace("\n", " ")
        if want in EVIDENCE_REQUIRED and not note:
            return False

        lines = plan.text.split("\n")
        if item.status_line is not None:
            # Replace the Status field's line and any continuation of its value: leaving a stale
            # continuation behind would keep an old claim next to the new status.
            stop = item.status_line + 1
            while stop < item.end and lines[stop].strip() and not _FIELD_LINE.match(lines[stop]) \
                    and not lines[stop].startswith("#"):
                stop += 1
            replacement = [f"**Status:** `{want}`" + (f" ({note})" if note else "")]
            lines[item.status_line:stop] = replacement
        else:
            insert_at = item.start + 1
            if insert_at < len(lines) and not lines[insert_at].strip():
                insert_at += 1
            lines.insert(insert_at, f"**Status:** `{want}`" + (f" ({note})" if note else ""))
        # ATOMIC REPLACEMENT. `write_text` truncates the live file and then writes, so an I/O
        # failure — or a crash — between the two leaves a DESTROYED ledger with the user's accepted
        # requests gone. Writing a sibling temp file and replacing by rename means the original is
        # either untouched or wholly superseded, never half-written.
        _atomic_replace(target, "\n".join(lines))
        return True


def plan_text_for_review(path: str | os.PathLike[str], limit: int) -> str:
    """The plan as text to hand the judge, truncated with an explicit marker."""
    target = Path(path)
    try:
        text = _read_text(target).strip()
    except OSError:
        return ""
    if limit <= 0 or len(text) <= limit:
        return text
    return text[:limit] + f"\n[... plan truncated at {limit:,} chars ...]"


def plan_review_payload(
    path: str | os.PathLike[str], limit: int
) -> tuple[str, bool, str]:
    """Everything a plan review needs, from ONE read: (body, truncated, fingerprint).

    Reading these separately was a real defect. The text was captured, the judge was called, and the
    FINGERPRINT came from a SECOND read — so a plan edited in between could bind an approval to content
    nobody reviewed. Worse, the truncation flag was not carried at all on the `judge_plan` path, so a
    plan longer than the review budget could be approved on the strength of a prefix. That matters
    because the plan IS the instruction the work follows: approving the first N characters of it is
    approving a document that was never read.

    `truncated` must BLOCK approval, and an unreadable plan reports truncated too, so no caller can
    mistake a failed read for a short-but-fine plan.
    """
    target = Path(path)
    try:
        text = _read_text(target)
    except OSError:
        return "", True, ""
    stripped = text.strip()
    # The fingerprint is derived from the SAME in-memory text that produced the body. Calling
    # `parse_plan(path)` here would re-read the file, so an edit landing between the two reads would
    # pair the reviewed body with the NEW fingerprint — and the later equality check would then bind
    # an approval to content the judge never saw. That is the exact race this function exists to close.
    try:
        _entries, fingerprint = parse_plan_text(text)
    except Exception:
        fingerprint = ""
    if limit <= 0 or len(stripped) <= limit:
        return stripped, False, fingerprint
    body = stripped[:limit] + f"\n[... plan truncated at {limit:,} chars ...]"
    return body, True, fingerprint


def plan_gate(
    conv: dict[str, Any],
    *,
    cwd: str | os.PathLike[str] | None = None,
    override: str | None = None,
    enabled: bool = True,
    require_when_missing: bool | None = None,
) -> dict[str, Any]:
    """Whether the conversation may release its change with respect to the plan.

    States, in the order they are checked:

    ``inactive``  the gate is off, or this project has no plan and never adopted one. A project that
                  was never orchestrated has nothing to enforce; nothing here invents a plan for it.
    ``missing``   the project IS plan-governed and the file is gone. Deleting the ledger must not be
                  a way to release without an approved plan.
    ``never_submitted``  a plan exists and has never been judged.
    ``stale``     a plan was judged, and this is not that plan any more.
    ``rejected``  the judge read THIS plan and refused it.
    ``approved``  the judge read THIS plan and approved it.
    """
    conv = conv or {}
    recorded_path = str(conv.get("plan_approval_path") or "").strip()
    governed = bool(conv.get("plan_required")) or bool(recorded_path)
    if require_when_missing is not None:
        governed = bool(require_when_missing)

    path = find_plan(cwd, override=override)
    if path is None and governed and not cwd and recorded_path:
        # The conversation remembers which plan it was governed by; look there before declaring it
        # missing, so a later turn in another cwd does not read as 'deleted'.
        remembered = Path(recorded_path)
        path = remembered if remembered.is_file() else None
        if path is not None:
            cwd = str(path.parent)

    if not enabled:
        return {"state": "inactive", "ok": True, "path": str(path) if path else recorded_path or None,
                "fingerprint": None, "approved_fingerprint": conv.get("plan_approval_fingerprint"),
                "reason": "plan gating is disabled in config (plan_gate_enabled: false)"}
    if path is None:
        if not governed:
            return {"state": "inactive", "ok": True, "path": None, "fingerprint": None,
                    "approved_fingerprint": None,
                    "reason": "this project has no plan ledger and never adopted one"}
        expected = _expected_path(cwd, override)
        return {"state": "missing", "ok": False, "path": str(expected), "fingerprint": None,
                "approved_fingerprint": conv.get("plan_approval_fingerprint"),
                "reason": "missing"}

    parsed = parse_plan(path)
    approved_fp = str(conv.get("plan_approval_fingerprint") or "")
    judged_fp = str(conv.get("plan_judged_fingerprint") or "")
    verdict = str(conv.get("plan_approval_verdict") or "")
    live_fp = str(parsed.get("fingerprint") or "")

    # AN APPROVAL IS BOUND TO A PATH, NOT JUST TO CONTENT.
    #
    # `PLAN_HEADER` is canonical, so two freshly created ledgers are BYTE-IDENTICAL and hash equal.
    # With a content-only comparison, project A's approval for its own empty ledger also certified
    # project B's empty ledger — and B's plan was never submitted to the judge at all. Measured: A
    # approved at 4602c0ec..., a brand-new B ledger also hashed 4602c0ec..., and
    # plan_gate_problem(conv, cwd=B) returned None, so B could release on A's verdict.
    #
    # Same rule as the diff fingerprint: approving one artifact must not approve a different one that
    # happens to look the same. A conversation that recorded no path predates this binding, so the
    # content comparison stands for it rather than retroactively invalidating every open approval.
    same_plan = True
    if approved_fp and recorded_path:
        try:
            same_plan = Path(recorded_path).resolve() == Path(path).resolve()
        except OSError:
            same_plan = False

    # Order matters. An approval that still matches is `approved`; anything the judge READ and
    # refused is `rejected` (re-submitting is not what is missing — the plan needs work); anything
    # whose judged content no longer matches is `stale`; nothing judged at all is `never_submitted`.
    if approved_fp and approved_fp == live_fp and verdict == "approved" and same_plan:
        state = "approved"
    elif approved_fp and (approved_fp != live_fp or not same_plan):
        # A DIFFERENT PLAN, not a stale one: the judged artifact is not this file, so this file has
        # never been judged. Reporting `stale` would imply the operator only needs to re-run, but no
        # verdict was ever issued for this path.
        state = "never_submitted" if not same_plan else "stale"
    elif judged_fp and judged_fp != live_fp:
        state = "stale"
    elif judged_fp and verdict and verdict != "approved":
        state = "rejected"
    else:
        state = "never_submitted"
    return {
        "state": state,
        "ok": state == "approved",
        "path": str(path),
        "fingerprint": live_fp,
        "approved_fingerprint": approved_fp or None,
        "judged_fingerprint": judged_fp or None,
        "verdict": verdict or None,
        "entries": len(parsed.get("entries") or []),
        "counts": parsed.get("counts") or {},
        "reason": state,
    }


def _expected_path(cwd: str | os.PathLike[str] | None, override: str | None) -> Path:
    base, root = _resolve_base(cwd)
    if override:
        return _explicit_path(str(override), Path(root) if root else base)
    return (Path(root) if root else base) / PLAN_RELATIVE_PATH


def plan_gate_problem(
    conv: dict[str, Any],
    *,
    cwd: str | os.PathLike[str] | None = None,
    override: str | None = None,
    enabled: bool = True,
) -> str | None:
    """The refusal message for the release gate, or None when the plan permits release.

    Every message names the file, says which of missing / never judged / stale / rejected applies,
    and gives the exact next step. A gate that only says 'no' gets routed around; a gate that says
    what to do gets used.
    """
    state = plan_gate(conv, cwd=cwd, override=override, enabled=enabled)
    kind = state["state"]
    if kind == "inactive" or kind == "approved":
        return None
    path = state.get("path") or "(unknown path)"

    def _next_step() -> str:
        return (
            "Next step: run judge_check(...) with the current proof output — the judge reviews the plan "
            "file together with the diff and records a plan verdict bound to its content. To record a "
            "newly arrived request first, call orchestrate_plan(action='append', title=..., body=...)."
        )

    if kind == "missing":
        return (
            f"Blocked by orchestrate plan gate: this project is plan-governed but its plan file is "
            f"missing at {path}. Deleting the ledger is not a way to release without an approved "
            f"plan. Next step: call orchestrate_plan(action='ensure') to recreate it, record the "
            f"outstanding requests, then run judge_check."
        )
    if kind == "never_submitted":
        return (
            f"Blocked by orchestrate plan gate: the plan at {path} has never been submitted to the "
            f"judge, so nothing vouches for its quality or for the honesty of its statuses. "
            + _next_step()
        )
    if kind == "stale":
        approved = str(state.get("approved_fingerprint") or "")[:12]
        live = str(state.get("fingerprint") or "")[:12]
        return (
            f"Blocked by orchestrate plan gate: the plan at {path} changed after it was approved "
            f"(approved fingerprint {approved}, current {live}), so the approval no longer covers "
            f"its contents. " + _next_step()
        )
    reason = str(state.get("reason") or "rejected")
    return (
        f"Blocked by orchestrate plan gate: the judge reviewed the plan at {path} and refused it "
        f"({reason}). " + _next_step()
    )
