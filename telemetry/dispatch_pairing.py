"""Pair a routing DECISION with the child that actually ran, and keep every unpaired row visible.

THE DEFECT THIS REPLACES (measured on the live ledger, 2026-12-09)
    ``dispatch_matches_stop`` was computed as ``route_rows - stop_rows - acknowledged``: a
    subtraction of two LIFETIME TOTALS. It reported "75 routed with no stop event", and read the
    other way ~113 stop rows could not be attributed to any routing decision. Neither number was a
    pairing, and neither could be, because the two writers never wrote a common id:

    * a ``route`` row is a DECISION. ``OrchestrateDelegationProvider.route_task`` writes it before
      any child exists, and the host's route payload is ``{"goal", "context", "index", **params}``
      — it carries no per-dispatch id, so ``dispatch_id`` is null on every live route row
      (measured: 176 routes, 116 current-format + 60 pre-rename ``tier`` rows, 0 with an id).
    * a ``subagent_stop`` row is keyed by the CHILD's own session id (``child_session_id``), which
      the host assigns when it spawns the child — i.e. strictly AFTER the route row was written.
      Measured: 123 of 128 live stop rows carry no id at all (older builds), 5 carry one.

    So the join was impossible by construction: the metric was meaningless rather than miscounted.
    It also counted children still in flight as losses, and could not see an orphan at all, since
    a subtraction has no notion of a stop that belongs to nothing.

WHAT MAKES A JOIN POSSIBLE NOW
    ``OrchestrateRuntime.on_pre_llm_call`` runs INSIDE the child on its first turn and writes a
    ``dispatch_start`` row whose ``dispatch_id`` is that child's own session id — the same value
    ``subagent_stop`` carries. start<->stop therefore pairs by exact id, one to one, and both
    rows are written by the same plugin from the same identity.

WHAT IS DELIBERATELY NOT PAIRED
    A route row still has no id: the id does not exist when it is written. Route rows are reported
    as ``decisions`` — a separate, larger population — and ``decisions_without_dispatch`` is
    reported beside them as INFORMATION, never as a failure. A decision that produced no child is
    indistinguishable from a child that began before ids existed, so attributing one to the other
    would be a guess. For the same reason a stop row with no id stays in its own
    ``unattributed_stops`` bucket instead of being matched by arrival order: arriving next does not
    mean belonging together.

    This module never mutates a row and never drops one. Every bucket it returns is a count of
    rows that are still in the ledger.

    ACKNOWLEDGEMENTS BIND TO IDS, NEVER TO A COUNT. An operator can close a gap only by naming the
    dispatches they were shown (``dispatch_ids``); the named ids are intersected with the losses
    recomputed RIGHT NOW, so a stale action closes nothing new. The older ``silent_count`` rows are
    retained as HISTORICAL TELEMETRY and are reported separately (``legacy_acknowledged``): a count
    says how many were approved, never which, so subtracting it from the open set let an old
    acknowledgement retire a later, never-approved dispatch — and could report zero open losses
    while naming open ids, suppressing the remedy for a live gap.

    ONE KNOWN SOURCE OF NOISE, stated rather than papered over: if a child's own session is
    ROTATED mid-run (a compression), its stop arrives with the rotated id, so the pre-rotation start
    reads as lost and the stop reads as an orphan. Both rows are real and both stay visible; the
    host reports the rotation to no hook this plugin can see, so re-linking them would mean pairing
    by order, which is the guess this module exists to avoid.
"""

from __future__ import annotations

import datetime as dt
import json
import math
import os
import time
from typing import Any, Iterable, Mapping

#: The routing decision. Written before a child exists; carries no per-dispatch id.
DECISION_EVENT = "route"
#: The child's first turn. Written from inside the child; carries the child's own session id.
START_EVENT = "dispatch_start"
#: The child reporting back. Carries the same session id as START_EVENT.
STOP_EVENT = "subagent_stop"
#: An operator acknowledgement of dispatches that never reported back.
ACK_EVENT = "dispatch_reconciled"

#: A dispatch younger than this may still be running, so it is IN FLIGHT, not lost. Ninety minutes
#: is the same legacy pairing grace the health check documented; it is a reporting window, not a
#: fact about the child.
DEFAULT_GRACE_S = 90 * 60

#: Below this many identified dispatches the result is ADVISORY only: a percentage over three
#: children is noise, and the check must not turn a fresh install amber on its first delegation.
ADVISORY_BELOW = 20

#: The values a writer may have used for "no id". ``str(None)`` is how a broken normalizer wrote a
#: LITERAL "None" into the ledger, which used to look like one shared child for every dispatch.
_NOT_AN_ID = frozenset({"", "none", "null", "nan"})


def dispatch_id(row: Mapping[str, Any]) -> str:
    """The per-dispatch id a row carries, or "" when it carries none.

    Only the literal ``dispatch_id`` field is accepted. ``session_id`` is deliberately NOT a
    fallback: on a route row it names the parent conversation, shared by every sibling dispatch, so
    reading it as an identity would pair a stop with an unrelated route.
    """
    raw = row.get("dispatch_id")
    if raw is None or isinstance(raw, bool):
        return ""
    text = str(raw).strip()
    return "" if text.lower() in _NOT_AN_ID else text


def epoch_ts(value: Any) -> float | None:
    """Seconds since the epoch from an ISO-8601 string or a number, or None when unreadable.

    The ledger mixes both spellings (``ts`` is epoch float on rows written by the token telemetry,
    ISO ``...Z`` on rows written by ``append_ledger``), so both must parse or a grace window would
    silently apply to half the file.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) if math.isfinite(float(value)) else None
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return float(text)
    except (TypeError, ValueError):
        pass
    try:
        return dt.datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def _grace(value: Any) -> float:
    """A usable grace window, falling back to the default on anything malformed.

    A negative, zero or non-finite window would classify every in-flight child as lost (or raise),
    which is exactly the kind of bad input that made the old check fire on healthy data.
    """
    try:
        window = float(value)
    except (TypeError, ValueError):
        return float(DEFAULT_GRACE_S)
    if not math.isfinite(window) or window <= 0:
        return float(DEFAULT_GRACE_S)
    return window


def pair_dispatches(
    rows: Iterable[Mapping[str, Any]],
    *,
    now: float | None = None,
    grace_s: Any = DEFAULT_GRACE_S,
) -> dict[str, Any]:
    """Account for dispatches against the stops that reported back, by exact id.

    Returns a dict whose ``denominator`` states, in words, what ``ok`` is judged over. The buckets
    are independent and none is hidden: a row lands in exactly one of matched / in flight / lost /
    orphan / unattributed.

    One-to-one is enforced: each stop consumes at most one start with the same id, so a duplicate
    stop cannot silently absorb a second dispatch and a duplicate start cannot inflate the count.
    """
    reference = float(now) if isinstance(now, (int, float)) and math.isfinite(float(now)) else time.time()
    grace = _grace(grace_s)

    decisions = 0
    starts: dict[str, float | None] = {}      # id -> first ts, so a resumed child counts once
    unidentified_starts = 0
    stops: list[tuple[str, int]] = []         # (id or "", ordinal) in ledger order
    ack_ids: set[str] = set()
    legacy_acked = 0                          # HISTORICAL ONLY — never closes a dispatch

    for index, row in enumerate(rows):
        if not isinstance(row, Mapping):
            continue
        event = str(row.get("event") or "")
        if event == DECISION_EVENT:
            decisions += 1
        elif event == START_EVENT:
            identifier = dispatch_id(row)
            if not identifier:
                unidentified_starts += 1
                continue
            ts = epoch_ts(row.get("ts"))
            if identifier not in starts:
                starts[identifier] = ts
            elif starts[identifier] is None:
                starts[identifier] = ts
        elif event == STOP_EVENT:
            stops.append((dispatch_id(row), index))
        elif event == ACK_EVENT:
            # ID-BOUND acks are the only form that can be revalidated: replaying the ids against
            # the CURRENT pairing closes exactly the dispatches the operator saw, and a dispatch
            # that reported back since then is not in `lost` at all, so a stale action cannot
            # acknowledge a different, newer loss.
            #
            # A legacy `silent_count` row is HISTORICAL TELEMETRY ONLY. It names no dispatch, so it
            # can never close one: subtracting it from the open set let an old count retire a
            # later, never-approved loss and left `open_lost` at zero while `open_lost_ids` was
            # still non-empty, which suppressed the remedy for a live gap. The count is reported
            # beside the open set, never folded into it.
            raw_ids = row.get("dispatch_ids")
            if isinstance(raw_ids, str):
                raw_ids = [raw_ids]
            if isinstance(raw_ids, (list, tuple)):
                for raw in raw_ids:
                    identifier = dispatch_id({"dispatch_id": raw})
                    if identifier:
                        ack_ids.add(identifier)
            else:
                try:
                    legacy_acked += max(0, int(row.get("silent_count") or 0))
                except (TypeError, ValueError):
                    continue

    matched = 0
    orphan_stops = 0
    unattributed_stops = 0
    consumed: set[str] = set()

    for identifier, _index in stops:
        if not identifier:
            # No id: it cannot be matched to anything, so it stays visible as UNATTRIBUTED rather
            # than being paired by arrival order.
            unattributed_stops += 1
            continue
        if identifier in starts and identifier not in consumed:
            consumed.add(identifier)
            matched += 1
        else:
            # Either no start was ever recorded for this id, or its start is already spoken for by
            # an earlier stop with the same id. Both are orphaned completions.
            orphan_stops += 1

    in_flight = 0
    lost_ids: set[str] = set()
    for identifier, ts in starts.items():
        if identifier in consumed:
            continue
        if ts is not None and (reference - ts) <= grace:
            in_flight += 1
        else:
            # An unreadable ts is NOT assumed young: a row we cannot date cannot be called in
            # flight, and calling it in flight is how a genuinely lost child hides.
            lost_ids.add(identifier)

    lost = len(lost_ids)
    # BOTH the count and the ids come from ONE set: the dispatches that started a turn, are past
    # the grace window, and were not explicitly acknowledged BY ID. A legacy count-only ack cannot
    # appear here — it identifies nothing, so it can retire nothing — which is what keeps
    # `open_lost` and `open_lost_ids` in agreement and the remedy offered for every open id.
    acknowledged_ids = sorted(lost_ids & ack_ids)
    open_ids = lost_ids - ack_ids
    open_lost = len(open_ids)
    acked = len(acknowledged_ids)
    identified = len(starts)
    result: dict[str, Any] = {
        "basis": ("dispatch_start.dispatch_id == subagent_stop.dispatch_id "
                  "(the child's own session id, written by the plugin on both sides)"),
        "denominator": f"{identified} dispatched child(ren) that started a turn",
        "denominator_n": identified,
        "judged": identified > 0,
        "advisory": identified < ADVISORY_BELOW,
        "grace_s": grace,
        "decisions": decisions,
        "dispatches": identified,
        "stops": len(stops),
        "matched": matched,
        "in_flight": in_flight,
        "lost": lost,
        # The exact ids, not only a count. The remedy needs them to bind an acknowledgement to the
        # dispatches the operator was shown, and to revalidate each one at write time.
        "lost_ids": sorted(lost_ids),
        "acknowledged_ids": acknowledged_ids,
        "open_lost_ids": sorted(open_ids),
        "open_lost": open_lost,
        # Dispatches closed by an ack that NAMED them, and — separately — the number of
        # pre-id-bound, count-only acknowledgements found in the ledger. The second number is
        # history: it is reported so an operator can see it, and it is deliberately not subtracted
        # from anything, because it cannot say WHICH dispatch it approved.
        "acked": acked,
        "legacy_acknowledged": legacy_acked,
        "orphan_stops": orphan_stops,
        "unattributed_stops": unattributed_stops,
        "unidentified_starts": unidentified_starts,
        "decisions_without_dispatch": max(0, decisions - identified),
        # `ok` requires a NON-EMPTY denominator: a ledger nobody could pair (no ids at all) must
        # report "not judged", never a green board produced by measuring nothing.
        "ok": open_lost == 0 and identified > 0,
    }
    result["detail"] = describe(result)
    return result


def describe(result: Mapping[str, Any]) -> str:
    """One line stating the denominator FIRST, then every bucket that holds rows.

    Written as a second function so a caller that computed a report some other way can render it
    through the same wording; two renderings of one number is how "all accounted for" and "3
    orphaned" end up on the same screen.
    """
    denominator_n = int(result.get("denominator_n") or 0)
    head = (f"denominator: {result.get('denominator') or f'{denominator_n} dispatched child(ren)'}"
            f" — {int(result.get('matched') or 0)} matched, "
            f"{int(result.get('open_lost') or 0)} never reported back")
    if not denominator_n:
        head = (f"denominator: 0 dispatched children — nothing judged. "
                f"{int(result.get('decisions') or 0)} routing decision(s) recorded, none "
                f"delivered by a child with an id")
    extra: list[str] = []
    if int(result.get("in_flight") or 0):
        extra.append(f"{int(result['in_flight'])} still in flight")
    if int(result.get("acked") or 0):
        extra.append(f"{int(result['acked'])} acknowledged")
    if int(result.get("legacy_acknowledged") or 0):
        # Said in the same breath as the open count so it cannot be read as a credit: these rows
        # acknowledge a NUMBER, not any dispatch, and retire nothing.
        extra.append(f"{int(result['legacy_acknowledged'])} historical count-only acknowledgement(s) "
                     f"(no dispatch named, nothing closed)")
    if int(result.get("orphan_stops") or 0):
        extra.append(f"{int(result['orphan_stops'])} stop(s) with no dispatch")
    if int(result.get("unattributed_stops") or 0):
        extra.append(f"{int(result['unattributed_stops'])} stop(s) with no id (unattributed)")
    if int(result.get("unidentified_starts") or 0):
        extra.append(f"{int(result['unidentified_starts'])} start(s) with no id")
    if int(result.get("decisions_without_dispatch") or 0):
        extra.append(f"{int(result['decisions_without_dispatch'])} decision(s) with no dispatch "
                     f"recorded")
    return head + ("; " + "; ".join(extra) if extra else "")


def health_row(result: Mapping[str, Any], *, check_id: str = "dispatch_matches_stop") -> dict[str, Any]:
    """The health payload for this accounting, in the shape the dashboard's checks use.

    Kept here (rather than in the reader) so the wording and the numbers come from ONE function:
    the previous split let the check say "every routed dispatch has a completion event" while the
    detail counted something else entirely.
    """
    return {
        "id": check_id,
        "label": "Every dispatch that started reports back",
        "ok": bool(result.get("ok")),
        # Advisory whenever the sample is small OR nothing could be paired: a check that judged no
        # dispatch must not present itself as a passing gate on delegation health.
        "advisory": bool(result.get("advisory")) or not bool(result.get("judged")),
        "judged": bool(result.get("judged")),
        "detail": str(result.get("detail") or ""),
        "counts": {
            key: result.get(key) for key in (
                "denominator_n", "matched", "in_flight", "open_lost", "acked",
                "legacy_acknowledged", "orphan_stops",
                "unattributed_stops", "decisions", "decisions_without_dispatch",
            )
        },
        "open_lost_ids": list(result.get("open_lost_ids") or []),
    }


def pair_ledger_file(path: Any, **kwargs: Any) -> dict[str, Any]:
    """Pair the rows of one ``ledger.jsonl``. A missing or unreadable file is an EMPTY ledger.

    An empty result reports ``judged: False`` rather than ``ok: True`` on data nobody could read:
    "we could not look" must never render as "we looked and it was fine".
    """
    rows: list[Mapping[str, Any]] = []
    try:
        if path and os.path.exists(str(path)):
            with open(str(path), "r", encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        row = json.loads(line)
                    except (TypeError, ValueError):
                        continue
                    if isinstance(row, dict):
                        rows.append(row)
    except OSError:
        rows = []
    return pair_dispatches(rows, **kwargs)
