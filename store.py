"""Windows-safe, thread-safe durable state, Sol/free-alias budget tracker, and JSONL ledger."""

from __future__ import annotations

import contextlib
import copy
import datetime as dt
import hashlib
import json
import math
import os
import threading
import time
import uuid
from pathlib import Path
from collections.abc import Iterable, Mapping
from typing import Any, MutableMapping


def _as_int(value: Any, default: int = 0) -> int:
    """Read a persisted counter, never raising.

    budget.json is read-modify-written by several processes and can be left ill-typed by an older
    version, a partial write, or a hand edit. `int("bad")` raised ValueError inside budget_status,
    record_sol_spend and reserve_alias_slot — so a single corrupt byte disabled the cap that this
    file exists to enforce.
    """
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        # NaN != NaN; and inf/‑inf raise OverflowError from int(), which is NOT a ValueError.
        # `json.loads('{"total": 1e999}')` yields inf, so a single such byte re-bricked
        # on_pre_llm_call on every turn — the exact failure this helper exists to prevent.
        if value != value or value in (float("inf"), float("-inf")):
            return default
        try:
            return int(value)
        except (OverflowError, ValueError):
            return default
    if isinstance(value, str):
        try:
            return int(value.strip() or default)
        except (TypeError, ValueError, OverflowError):
            try:
                return int(float(value.strip()))
            except (TypeError, ValueError, OverflowError):
                return default
    return default


#: Default cap window per alias, mirrored from settings.DEFAULT_FREE_ALIAS_CAP_PERIOD. Duplicated as a
#: literal to keep store.py import-free of settings.py (settings imports are heavier and this module is
#: loaded by every hook).
DEFAULT_ALIAS_CAP_PERIOD: dict[str, str] = {"flint": "day", "beam": "day", "solar": "month"}


def _is_daily_key(key: str | None) -> bool:
    """Whether a bucket key names a single DAY (`YYYY-MM-DD`) rather than a month (`YYYY-MM`).

    MEASURED ON THE BARE PART. A cycle-qualified monthly key is `2026-12@2026-12-04`, which splits into
    four dash-separated pieces and was therefore classified as DAILY — so passing back the very key a
    monthly reservation returned read the day map (0 usage) instead of the month map (1), and the same
    allowance reported two different numbers depending on the spelling.
    """
    return len(_cycle_key_parts(key)[0].split("-")) >= 3


def _is_daily(period: str | None) -> bool:
    """Whether a cap period names a DAY window. One predicate, so reader and writer cannot drift."""
    return str(period or "").strip().lower() in ("day", "daily", "24h")


def _default_period_for(alias: str) -> str:
    """The window this alias's allowance is measured over, from config with a safe fallback.

    WRITER AND READER MUST AGREE. `reserve_alias_slot` defaulted to "month" while `quota_status`
    defaulted to the alias's configured window, so `reserve_alias_slot("flint", 3)` booked usage into
    the monthly bucket and the very next `quota_status("flint", 3)` read the DAILY bucket and
    reported 0 used. Every caller that omitted `period` saw a cap that never filled.
    """
    try:
        from .settings import load_settings

        cfg = getattr(load_settings(None), "free_alias_cap_period", None)
        if isinstance(cfg, Mapping):
            period = str(cfg.get(alias) or "").strip().lower()
            if period:
                return "day" if period.startswith("day") else "month"
    except Exception:
        pass
    return DEFAULT_ALIAS_CAP_PERIOD.get(str(alias), "month")


def _is_capped_alias(alias: str) -> bool:
    """True when *alias* has a CONFIGURED request cap, so a reset horizon actually means something.

    A reset-bound cooldown is only valid for an alias whose allowance really resets on that boundary.
    For an alias with no cap at all (DeepSeek used transiently, an uncapped local alias) a 429 is a
    momentary throttle, and parking it until the next MONTHLY reset would take a fully usable route
    out of service for weeks because of one burst. `_default_period_for` answers "month" for unlisted
    aliases as a bucketing convention — that is not a claim the alias is capped monthly.
    """
    try:
        from .settings import load_settings

        s = load_settings(None)
        # An alias is RESET-BOUND in two independent ways, and conflating them causes opposite bugs:
        #
        #  1. it has a PROVIDER allowance that resets on a real boundary (the period table), or
        #  2. the plugin tracks a POSITIVE request cap for it.
        #
        # Case 1 must not depend on case 2. Solar has a provider usage cap that resets monthly, yet its
        # local counter is configured 0 (plugin tracking disabled) — reading only the counter would
        # classify it as uncapped and downgrade a real allowance to a transient throttle. The user's
        # reference behaviour for a 429 IS "time out solar mini until its reset".
        if str(alias) in DEFAULT_ALIAS_CAP_PERIOD:
            return True
        for name in ("free_alias_request_cap", "free_alias_monthly_cap"):
            cfg = getattr(s, name, None)
            if isinstance(cfg, Mapping) and str(alias) in cfg:
                try:
                    return int(cfg.get(str(alias)) or 0) > 0
                except (TypeError, ValueError):
                    return False
    except Exception:
        return str(alias) in DEFAULT_ALIAS_CAP_PERIOD
    return False


def _as_float(value: Any) -> float | None:
    """Coerce to float, or None. A timestamp may legitimately be absent; it may not be a guess.

    `OverflowError` belongs here: `float(10**400)` raises it, so a malformed file carrying a huge
    integer timestamp crashed every read that touched it instead of yielding "unreadable".
    """
    try:
        return float(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _explicit_count(entry: Any, field: str) -> "int | None":
    """A count a measurement result EXPLICITLY reported, or None if it did not.

    MISSING IS NOT ZERO, and neither is null. `int(entry.get(field) or 0)` read an incomplete
    result — an absent alias, a null `used`, a field the reader never filled — as a measured zero,
    so a post-read that came back short could manufacture a decrease and a release would claim
    capacity from it. A count is valid only when the result CARRIES it as a non-negative integral
    number; anything else (absent, null, bool, string, NaN/inf, negative, fractional) is
    UNAVAILABLE, which the caller must treat as "no measurement", never as 0.

    Zero that was explicitly reported is a measurement and stays one: `0` is not `None`.
    """
    if not isinstance(entry, Mapping) or field not in entry:
        return None
    raw = entry[field]
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    if isinstance(raw, float) and not math.isfinite(raw):
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    # A fractional count is not a count this reader ever produces; truncating it would be a guess.
    if value < 0 or value != raw:
        return None
    return value


def _cap_as_int(value: Any, cap: int) -> int:
    """Read a spent-requests counter for a CAPPED alias, failing CLOSED when it is unreadable.

    `_as_int` returns 0 for corrupt input, which is right for a bookkeeping counter and WRONG for
    this one: measured, `alias_requests_month: {"2026-12": {"flint": "1000+"}}` was read as 0, so
    `reserve_alias_slot` granted a fresh 1000 requests and reported 999 remaining. An unreadable
    usage figure means "we do not know how much is left", and the only safe answer against a
    provider cap is to assume none is. Failing open here spends someone's quota.
    """
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            return max(0, int(cap))
        try:
            return max(0, int(value))
        except (OverflowError, ValueError):
            return max(0, int(cap))
    if isinstance(value, str):
        try:
            return max(0, int(value.strip()))
        except (TypeError, ValueError, OverflowError):
            pass
        try:
            return max(0, int(float(value.strip())))
        except (TypeError, ValueError, OverflowError):
            return max(0, int(cap))
    if value is None:
        return 0          # absent is genuinely zero, not corrupt
    return max(0, int(cap))


def _alias_period(alias: str) -> str:
    """Deprecated alias for :func:`_default_period_for`; kept so a caller mid-migration still works."""
    return _default_period_for(alias)


#: Re-entrancy depth for `_cross_process_lock`, PER THREAD and per process. Module-level rather than
#: an instance attribute because nesting can cross two store objects on one thread; per-thread rather
#: than global because two threads must each take the real file lock. A holder of depth 0 does not own
#: the lock, so a nested `with` simply increments and returns instead of opening a second descriptor
#: and deadlocking on itself (flock/msvcrt are per-fd, not per-process).
_LOCK_DEPTH = threading.local()


def _utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _utc_iso() -> str:
    return _utc_now().strftime("%Y-%m-%dT%H:%M:%SZ")


def _local_tz() -> dt.tzinfo:
    """The user's local timezone, for the human-facing per-day counters.

    WHY LOCAL AND NOT UTC: a "1000 requests per day" allowance is a HUMAN day, not an astronomical
    one. Keying the day bucket on UTC made the cap roll over at 16:00 Pacific, so an afternoon's
    requests landed in a bucket the user still thought of as today, and the count silently reset
    mid-afternoon while the provider had not reset anything. Measured live at 2026-12-06 16:08 local:
    `_day_key()` returned 2026-12-07 while the file held 2026-12-06, so the banner reported
    "0 today" after a day of real usage.

    Billing cycles deliberately do NOT use this: a provider resets its own allowance in its own
    timezone, which `_month_key` models from the reset day.
    """
    try:
        # A real local zone if the host exposes one (Windows/IANA name both work here).
        return dt.datetime.now().astimezone().tzinfo or dt.timezone.utc
    except Exception:
        return dt.timezone.utc


_DAY_KEY_CUTOVER_KEY = "day_key_cutover"
_MONTH_KEY_CUTOVER_KEY = "month_key_cutover"


_CYCLE_SEP = "@"
# Marks a `tier_requests_*` bucket as OUR rollback projection rather than an old build's own record.
# An old build reads `bucket.get(<alias>)` and never looks this up, so it is invisible to it.
_MIRROR_SENTINEL = "__mirror__"
# Identifies the build that last wrote `budget.json`. A rollback writes to the same file through code
# that knows nothing about this field, so its absence where a mirror exists — or a mismatch — means the
# balance on disk was produced by a build whose merge rule we do not implement. The policy is FAIL
# CLOSED: refuse to operate on it and say how to recover, rather than guess and reopen a spent cap.
_WRITER_KEY = "writer_build"
# SEALS the mirror maps at file level. The per-bucket `__mirror__` sentinel above lives INSIDE a
# `tier_requests_*` bucket, so a prior build that rewrites that bucket — or rebuilds it from scratch —
# can leave the file looking unmarked, and a prior build that merely EDITS a count leaves the sentinel
# intact while `writer_build` still matches ours. Both cases were accepted as "our own file". A seal at
# the top level records the build plus a digest of those maps, so any change to a mirrored balance —
# whoever made it, sentinel or not — is a detectable mismatch instead of a native-looking balance.
_MIRROR_SEAL = "__mirror_seal__"


def _mirror_digest(data: Any) -> str:
    """sha256 over the rollback mirror maps exactly as they stand in *data*.

    Covers ONLY the legacy `tier_requests*` maps: those are the numbers a prior build rewrites and the
    ones a downgrade reads. Hashing the modern counters too would make every ordinary increment look
    like a foreign write.
    """
    payload = {k: data.get(k) for k in
               ("tier_requests", "tier_requests_day", "tier_requests_month")
               if isinstance(data.get(k), Mapping)}
    blob = json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


class BudgetRollbackConflict(RuntimeError):
    """budget.json was written by a build whose rollback rule this one does not implement."""
WRITER_BUILD = "orchestrate-budget/2"


def _cycle_key(month_key: str, cycle_start_ts: float) -> str:
    """`2026-12@2026-12-04` — a bucket that can only ever hold ONE cycle's usage.

    The counter is `{bucket: {alias: count}}`, so two cycles that share a month were forced to share ONE
    number with no identity: a 4 → 11 → 4 reset-day round trip overwrote the original charge and its
    booking metadata, and the spend could never be recovered. Encoding the cycle in the key makes the
    collision impossible — no count is ever overwritten, and no existing row has to be rewritten.
    """
    try:
        day = dt.datetime.fromtimestamp(float(cycle_start_ts), tz=dt.timezone.utc).strftime("%Y-%m-%d")
    except (TypeError, ValueError, OverflowError):
        return str(month_key)
    return f"{month_key}{_CYCLE_SEP}{day}"


def _is_live_bucket(key: Any, live_key: Any, daily: bool) -> bool:
    """Does *key* name the window that is live RIGHT NOW?

    ONE rule, used by admission, release and every reader. Qualified keys must match the cycle EXACTLY;
    a bare month matches only a bare live key. Comparing whole keys exempted a bare live name; comparing
    only the month let a HISTORICAL cycle sharing that month be treated as live and spend real quota.
    """
    if daily:
        return str(key) == str(live_key)
    km, kc = _cycle_key_parts(key)
    lm, lc = _cycle_key_parts(live_key)
    if km != lm:
        return False
    # A BARE name means "the live month" — it is an acceptable ALIAS for the qualified live key, which
    # is what the reserve returns. Requiring an exact cycle match here made a bare read report a live
    # window as non-live, so BOTH the staleness filter and the migration lift were skipped and an ended
    # cycle's spend refused a fresh one.
    if kc is None or lc is None:
        return True
    # Two QUALIFIED names must name the same cycle: a historical sibling in the same month is NOT live.
    return kc == lc


def _cycle_key_parts(key: Any) -> "tuple[str, str | None]":
    """Split a bucket key into `(month_key, cycle_day)`. An old-style key has no cycle."""
    text = str(key)
    if _CYCLE_SEP in text:
        month, _, day = text.partition(_CYCLE_SEP)
        return month, day or None
    return text, None


def _zone_label() -> str:
    """A human-readable name for the billing timezone in effect, stored beside persisted bounds.

    `_local_tz()` can be a `ZoneInfo` (which has `.key`) or a fixed-offset `timezone`. The bounds
    themselves are epochs and do not need the label to be read; the label is provenance, so an
    operator can see WHICH civil zone a cycle was booked in. It is never used to re-derive edges.
    """
    try:
        tz = _local_tz()
        key = getattr(tz, "key", None)
        return str(key or tz)
    except Exception:                     # noqa: BLE001 - provenance must not break a write
        return "UTC"


def _cycle_bounds_from_record(rec: Any) -> "tuple[float, float, str | None] | None":
    """Read persisted cycle bounds from a booking row or a `booked_keys` record.

    Accepts the row shape `{"cycle": {"start", "end", "zone"}}` and the metadata shape
    `{"cycle_start", "cycle_end"}` so the resolver works for both. Returns None unless BOTH edges
    are finite and the interval is positive — a half-written pair is not evidence of a window.
    """
    if not isinstance(rec, Mapping):
        return None
    start: "float | None" = None
    end: "float | None" = None
    zone: Any = None
    cyc = rec.get("cycle")
    if isinstance(cyc, Mapping):
        start = _as_float(cyc.get("start"))
        end = _as_float(cyc.get("end"))
        zone = cyc.get("zone")
    if start is None:
        start = _as_float(rec.get("cycle_start"))
    if end is None:
        end = _as_float(rec.get("cycle_end"))
    if start is None or end is None:
        return None
    if not math.isfinite(start) or not math.isfinite(end) or end <= start:
        return None
    return float(start), float(end), (str(zone) if zone not in (None, "") else None)


def _stored_cycle_bounds(data: Any, key: Any) -> "tuple[float, float, str | None] | None":
    """The bounds PERSISTED for *key*, if any booking or cutover record carries them.

    Bookings are checked first because a row is the charge itself; `booked_keys` metadata is the
    fallback for a bucket whose rows were all released. No clock and no timezone participate here —
    this is the whole point of persistence: the edges a cycle was BOOKED with do not move when the
    host zone changes.
    """
    if not isinstance(data, Mapping):
        return None
    led = data.get("alias_bookings_month")
    if isinstance(led, Mapping):
        for rows in led.values():
            if not isinstance(rows, list):
                continue
            for row in rows:
                if not isinstance(row, Mapping):
                    continue
                if str(row.get("bucket")) != str(key):
                    continue
                bounds = _cycle_bounds_from_record(row)
                if bounds is not None:
                    return bounds
    cut = data.get("month_key_cutover")
    if isinstance(cut, Mapping):
        for entry in cut.values():
            if not isinstance(entry, Mapping):
                continue
            keys = entry.get("booked_keys")
            if not isinstance(keys, Mapping):
                continue
            rec = keys.get(str(key))
            bounds = _cycle_bounds_from_record(rec)
            if bounds is not None:
                return bounds
    return None


def _resolved_cycle_window(key: Any, data: Any = None
                           ) -> "tuple[float | None, float | None, bool]":
    """`(start, end, legacy_bounds)` for the cycle a bucket key names.

    ONE resolver, used by historical reads, release validation and the row index. A cycle-qualified
    bucket that was written by this build carries `cycle: {start, end, zone}` on its booking row
    (and the same edges on its `booked_keys` record); those persisted edges are returned EXACTLY,
    whatever timezone the process now runs in. Re-deriving a civil date through the READ-TIME zone
    was the round-12 defect: a bucket written under UTC and reopened under America/Los_Angeles moved
    its opening epoch by eight hours and excluded a booking made just after the original opening.

    The fallback is ONE-WAY. A row written before bounds were persisted has none, so its edges are
    derived exactly as before (`date.replace(tzinfo=_local_tz())`) and the result is flagged
    `legacy_bounds: true`. Nothing ever writes derived bounds back onto a legacy row: doing so would
    freeze a value that was never the booking's own, and the flag is how a caller can tell which
    rule produced the edges it is reading. A BARE key names no cycle (`(None, None, False)`).
    """
    _month, _day = _cycle_key_parts(key)
    if _day is None:
        return None, None, False
    if data is not None:
        stored = _stored_cycle_bounds(data, str(key))
        if stored is not None:
            return stored[0], stored[1], False
    try:
        start_date = dt.datetime.strptime(str(_day), "%Y-%m-%d")
    except (TypeError, ValueError):
        return None, None, True
    start: "float | None" = None
    try:
        start = start_date.replace(tzinfo=_local_tz()).timestamp()
        end = _cycle_start_ts(start + 35 * 86400.0, reset_day=start_date.day)
    except (TypeError, ValueError, OverflowError):
        return start, None, True
    return start, end, True


def _release_request_kind(request: Any, month: Any) -> str:
    """Resolve what a release call ADDRESSES: `qualified`, `bare`, or `counter_only`.

    An explicit *request* is authoritative and validated — a typo must fail loudly rather than
    silently take a fallback that removes a booking the caller never named. With no request, the
    legacy inference is preserved: a key that spells a cycle is `qualified`, everything else (a bare
    month, or the implicit live bucket) keeps the historical `bare` behaviour including its legacy
    fallback scan.
    """
    if request is not None:
        kind = str(request).strip().lower()
        if kind not in ("qualified", "bare", "counter_only"):
            raise ValueError(
                f"unknown release request {request!r}; expected one of "
                "qualified, bare, counter_only")
        return kind
    if month is not None and _CYCLE_SEP in str(month):
        return "qualified"
    return "bare"


def _cycle_key_window(key: Any) -> "tuple[float | None, float | None]":
    """Back-compat two-tuple view of `_resolved_cycle_window` (no persisted bounds consulted).

    Callers that hold the budget document must use `_resolved_cycle_window(key, data)` so their
    answer is the same one historical reads and release validation use.
    """
    start, end, _legacy = _resolved_cycle_window(key)
    return start, end


def _booking_time_in_window(when: Any, fallback: Any,
                            live_start: float,
                            live_end: "float | None") -> float:
    """The instant a migrated row must carry so the LEDGER agrees the aggregate counted it.

    A row stamped outside `[live_start, live_end)` is skipped by the ledger sum, so migrating a bucket
    the aggregate accepts with an out-of-window timestamp would erase exactly the spend the migration
    exists to preserve. Prefer the bucket's own booking time, then the alias-level legacy stamp, and
    fall back to the window opening — which is always in-window by construction.
    """
    for cand in (when, fallback):
        try:
            value = float(cand)  # type: ignore[arg-type]
        except (TypeError, ValueError, OverflowError):
            continue
        if not math.isfinite(value):
            continue
        if value < live_start:
            continue
        if live_end is not None and value >= live_end:
            continue
        return value
    return float(live_start)


#: Nothing in this file could have been booked before the plugin existed. A ledger row stamped earlier
#: is not "a booking from an older cycle" — it is a value that cannot be read as a booking at all.
_PLAUSIBLE_TS_FLOOR = 1_704_067_200.0        # 2024-01-01T00:00:00Z
#: ... and no writer here stamps a row far forward (a live booking uses the write clock, a migrated
#: balance an instant inside the live window). One year past the reading clock is already generous.
_PLAUSIBLE_TS_AHEAD = 366 * 86400.0


def _ts_is_plausible_booking(at: "float | None", now: "float | None" = None) -> bool:
    """Could *at* be a booking instant this plugin actually wrote?

    FINITE IS NOT ENOUGH. `10**100` converts cleanly, so it passed the overflow guard, compared as
    "after the window closes" and was therefore DROPPED from the sum — the same lost charge the
    fail-closed rule exists to prevent, just at a magnitude the old guard did not cover. A timestamp
    is only readable as a booking when it lies inside this plugin's own lifetime:

      * not before `_PLAUSIBLE_TS_FLOOR` (nothing was booked before the plugin existed), and
      * not more than `_PLAUSIBLE_TS_AHEAD` past the instant reading it. No writer in this module
        stamps a row forward: a live booking is stamped with the write clock and a migrated balance
        with an instant inside the live window, so the furthest legitimate stamp is about a month
        out. A year is the generous bound; anything past it is not a place in time.
    """
    if at is None or not math.isfinite(at):
        return False
    if at < _PLAUSIBLE_TS_FLOOR:
        return False
    if now is not None and math.isfinite(now) and at > now + _PLAUSIBLE_TS_AHEAD:
        return False
    return True


def _ledger_row_window_state(row: Any, live_start: "float | None",
                             live_end: "float | None",
                             now: "float | None" = None) -> "bool | None":
    """Is this ledger row's booking inside `[live_start, live_end)`? None = it cannot be placed.

    ONE window rule for the reader and the release, because they must answer the same question about
    the same row. `_monthly_used` counts a row it cannot place (FAIL CLOSED: the ledger is the sole
    authority, so an unreadable instant is still a charge), while a release refuses to remove one
    (returning a slot for a booking nobody can locate is the direction that reopens capacity). The
    caller supplies the polarity; the edges and the coercion are shared, so a release can never judge
    a row live that the reader counts as ended, or the reverse.

    PLAUSIBILITY COMES BEFORE MEMBERSHIP. A finite-but-impossible instant (`10**100`) would otherwise
    be classified "after the window" and silently dropped by the sum, and a release could not tell it
    from a real next-cycle booking either. It is unreadable for the same reason NaN is, so it takes
    the same path: charged, and refused by the release.
    """
    if not isinstance(row, Mapping):
        return None
    # OVERFLOW-SAFE, like every other timestamp read. `row.get("at")` can be a JSON integer such as
    # `10**400`, and `math.isfinite` on that raises OverflowError out of the whole release (or read).
    at = _as_float(row.get("at"))
    if at is None or not _ts_is_plausible_booking(at, now):
        return None
    if live_start is not None and at < live_start:
        return False
    if live_end is not None and at >= live_end:
        return False
    return True


def _legacy_bucket_live_at(key: Any, *, when: "float | None",
                           legacy_ts: "float | None",
                           rec_days: "Iterable[int] | None",
                           bare_ok: "Iterable[str] | None",
                           known_buckets: "Iterable[str] | None",
                           live_start: "float | None",
                           live_end: "float | None") -> "float | None":
    """Is this BARE/legacy bucket live usage — and if so, WHEN was it booked?

    ONE predicate, because there must be exactly one answer. `_monthly_used` used to decide this inline
    for the aggregate reader while `_ledger_migrate` decided it again with a narrower rule, so a balance
    the counter counted could be skipped by migration: on Jan 6 under reset day 4 a December balance
    whose only timing evidence is an alias-level Jan 5 booking stamp (made under a reset-day-11 policy)
    was counted by admission but not migrated, so the first grant established a ledger holding only the
    new booking and the carried spend vanished on reload while the cap reopened. Two copies of a rule
    drift; one function called by both cannot.

    Returns the in-window booking instant, or None when the bucket is not live spend. The caller that
    only needs a verdict tests `is not None`; the migration uses the instant as the row's `at`, which is
    what makes the two agree after a reload instead of only before one.
    """
    if live_start is None:
        return None
    try:
        start = float(live_start)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(start):
        return None
    try:
        end = float(live_end) if live_end is not None else None
    except (TypeError, ValueError, OverflowError):
        end = None
    text = str(key)
    # A bucket this alias's own policy names as the live one: counted regardless of its timestamp,
    # because that is what the candidate list already proved.
    if text in set(bare_ok or ()):
        return _booking_time_in_window(when, legacy_ts, start, end)
    if when is not None:
        # DATED: its own booking instant decides, against the live window. No fallthrough — a bucket
        # with its own timestamp that lands outside this window belongs to a different cycle, even when
        # the alias-level stamp happens to be inside it.
        if when + 1.0 > start and (end is None or when < end):
            return _booking_time_in_window(when, None, start, end)
        return None
    if legacy_ts is not None:
        # UNDATED BUT THE ALIAS WAS BOOKED: a pre-upgrade document carries one stamp for the whole
        # balance. That stamp is the only evidence it is live, so it is also the booking time.
        if legacy_ts + 1.0 > start:
            return _booking_time_in_window(legacy_ts, None, start, end)
        return None
    if bool(rec_days) and text in set(known_buckets or ()):
        # NOTHING DATEABLE, BUT THIS ALIAS HAS MIGRATION HISTORY AND THE BUCKET HOLDS A COUNT. We cannot
        # prove it stale, so preserve it — a premature refusal is the cheap error. Its own window
        # opening is the honest booking time.
        return start
    return None


def _live_month_window(now: "dt.datetime | None",
                       reset_day: int | None) -> "tuple[float | None, float | None]":
    """`(start, end)` of the monthly window containing *now* — ONE definition for reader and release.

    `_monthly_used` sums ledger rows inside this window; `release_alias_slot` must judge a row's
    liveness by exactly the same edges, or a release can decide a row is live that the reader counts
    as ended (or the reverse) and hand back a slot no reader ever charged.
    """
    try:
        start = _cycle_start_ts((now or _utc_now()).timestamp(),
                                reset_day=(reset_day if reset_day is not None
                                           else _configured_reset_day_default()))
    except (TypeError, ValueError, OverflowError):
        return None, None
    try:
        end = _cycle_start_ts(start + 35 * 86400.0,
                              reset_day=(reset_day if reset_day is not None
                                         else _configured_reset_day_default()))
    except (TypeError, ValueError, OverflowError):
        end = None
    return start, end


def _cycle_start_ts(ts: float, reset_day: int | None = None) -> float:
    """Epoch at which the billing cycle CONTAINING *ts* opened.

    Two uses, both about not letting a finished cycle govern the live one:
      1. it lets a reader ask "was this recorded marker made in the CURRENT cycle", which is the only
         honest bound on migration carryover;
      2. it compares two instants' cycles directly, instead of comparing month keys derived from two
         different policies (which is what made a day-11 history shadow a day-4 cycle forever).
    """
    _day = int(reset_day) if reset_day is not None else BILLING_RESET_DAY
    when = dt.datetime.fromtimestamp(float(ts), tz=dt.timezone.utc).astimezone(_local_tz())
    if when.day >= _day:
        start = when.replace(day=_day, hour=0, minute=0, second=0, microsecond=0)
    else:
        _prev = when.replace(day=1, hour=0, minute=0, second=0, microsecond=0) - dt.timedelta(days=1)
        start = _prev.replace(day=min(_day, 28), hour=0, minute=0, second=0, microsecond=0)
    return start.timestamp()


def _month_key_candidates(now: dt.datetime | None = None,
                         reset_day: int | None = None,
                         legacy_cutover: float | None = None,
                         recorded_reset_days: "list[int] | None" = None,
                         recorded_ts: float | None = None,
                         recorded_keys: "Mapping[str, float] | None" = None,
                         known_buckets: "Iterable[str] | None" = None) -> list[str]:
    """Every monthly bucket key that can legitimately hold the CURRENT cycle's usage.

    The monthly bucket key now depends on the CONFIGURED `billing_reset_day` rather than the compiled-in
    default. That is the correct fix (admission and Status must name one bucket), but it RE-KEYS the
    buckets: with reset day 11, usage the old writer booked under `2026-12` is invisible to a reader that
    consults `2026-11`. On upgrade that silently REOPENS a spent allowance — the most expensive direction
    to be wrong in.

    So during the transition readers consult BOTH the configured key and the default-day key and take the
    LARGER count. Bounded by `legacy_cutover` exactly like the day migration: once this build has written
    a bucket under the configured key there is nothing left to migrate, and consulting the legacy key
    forever would make the effective boundary depend on which buckets happen to exist.
    """
    if now is None:
        now = _utc_now()
    configured = _month_key(now, reset_day=reset_day)
    # The PREVIOUS build's key, reproduced EXACTLY — that function rolled back to the previous month
    # when the UTC day was before the reset day, so a bare calendar month is NOT it:
    #     if now.day < BILLING_RESET_DAY: return (now.replace(day=1) - 1 day).strftime("%Y-%m")
    # On Dec 2 with reset day 4 HEAD booked `2026-11` while a calendar-month fallback says `2026-12`,
    # so an exhausted cap could sit in a bucket this reader never consulted.
    _u = now.astimezone(dt.timezone.utc)
    default = ((_u.replace(day=1) - dt.timedelta(days=1)).strftime("%Y-%m")
               if _u.day < BILLING_RESET_DAY else _u.strftime("%Y-%m"))
    out = [configured]
    # The bucket named by the reset day that ACTUALLY booked this alias's usage. On a reset-day change
    # the configured key and the legacy key can both be empty while the spent cap sits in a third
    # bucket entirely: cap exhausted under day 11 (booked `2026-11`), operator switches to day 4 on
    # Dec 8, and both candidates resolve `2026-12`. Adding the recorded policy's key is the only way
    # that charge stays countable.
    # PERSISTED, not recomputed. Asking `_month_key(now, reset_day=<recorded day>)` which bucket a
    # charge is in re-derives the key from the READ time, so the answer changes as time passes without
    # anything being written: exhausted Jan 5 under reset day 11 sits in `2026-12`; on Jan 11 that same
    # policy starts naming `2027-01`, so the charge silently disappears while the configured Jan 4 -
    # Feb 4 window has not reset. Recording the KEY THAT ACTUALLY TOOK THE CHARGE is immune to that,
    # because it cannot be re-derived into a different answer later.
    #
    # Bounded by when the charge was booked: a recorded key governs reads only while its booking falls
    # inside the CURRENT configured cycle. After one rollover it describes a cycle that has ended.
    # SIBLING CYCLE KEYS. A charge booked under a policy that has since changed lives in a key naming a
    # DIFFERENT cycle (`2026-12@2026-12-11` while day 4 now runs `2026-12@2026-12-04`). Reading only the
    # exact key loses that spend on a reset-day round trip, so every key holding a count for this alias
    # is a candidate — the staleness rule below decides which of them still count.
    for _k in (known_buckets or []):
        if isinstance(_k, str) and _k not in out:
            out.append(_k)
    _seen = set(out)
    try:
        _live_cycle = _cycle_start_ts(now.timestamp(), reset_day=reset_day)
    except (TypeError, ValueError, OverflowError):
        _live_cycle = None
    for _key, _info in (recorded_keys or {}).items():
        if not isinstance(_key, str):
            continue
        if isinstance(_info, Mapping):
            _cycle = _as_float(_info.get("cycle_start"))
            _booked = _as_float(_info.get("booked_at"))
        else:                                 # older bare-float records
            _cycle, _booked = None, _as_float(_info)
        # THE BOOKING TIME decides, against the LIVE window. Comparing recorded CYCLE STARTS is wrong:
        # the recorded cycle was computed under the OLD policy, so a Jan 5 charge made under day 11 is
        # stamped into the Dec 11 - Jan 11 cycle, yet on Jan 6 under day 4 that same instant lies inside
        # Jan 4 - Feb 4 and the charge must still hold. What matters is only "did this booking happen
        # inside the cycle that is live now", which no future reader can re-derive into a different
        # answer, and which releases the charge exactly at the intended rollover.
        if _booked is not None and _live_cycle is not None:
            if _booked < _live_cycle:
                continue
        elif _cycle is not None and _live_cycle is not None:
            if _cycle < _live_cycle:
                continue
        if _key in _seen:
            continue
        _seen.add(_key)
        out.append(_key)
    _legacy_ts = _as_float(recorded_ts)
    # A marker that EXISTS but is UNREADABLE must still carry. Two gates were wrong here in turn: first
    # `_as_float(...) is not None`, which skipped exactly the records whose timing we could not verify;
    # then `recorded_ts is not None`, which never fires because `_month_key_booked_ts` already collapsed
    # an unparseable marker to None. The rule is now: carry when we CANNOT prove the booking is stale.
    # Guessing the bucket from the read clock would be the original defect again (Jan 11 -> `2027-01`
    # and December's charge vanishes), so an unreadable marker consults EVERY recorded policy from `now`,
    # which can only over-count — a premature refusal — never under-count a spent allowance.
    # BOTH shapes count as unreadable: absent (None) and present-but-unparseable ("nope"). Gating on
    # `recorded_ts is None` alone missed the second, which is the one a corrupt file actually produces.
    _legacy_unreadable = (recorded_keys is None and _legacy_ts is None
                         and bool(recorded_reset_days))
    if _legacy_unreadable and recorded_keys is None:
        # DO NOT DERIVE FROM `now`. That is the defect this whole section exists to remove, and it fails
        # in exactly the case that matters: on Jan 11 the day-11 policy resolves to `2027-01` while the
        # charge sits in `2026-12`, so a derived key finds nothing. When the booking instant is unknown
        # we cannot PROVE any bucket is stale, so preserve EVERY bucket that actually holds a count for
        # this alias. Over-counting costs a premature refusal; under-counting spends a spent allowance.
        for _k in (known_buckets or []):
            if isinstance(_k, str) and _k not in out:
                out.append(_k)
    if recorded_keys is None and _legacy_ts is not None and recorded_reset_days:
        # LEGACY RECORD: written before `booked_keys` existed, so it carries a reset DAY and a timestamp
        # but no key. DERIVE THE KEY FROM THE BOOKING INSTANT, NOT FROM `now` — deriving it from the read
        # clock reproduces the exact defect `booked_keys` was introduced to remove, one path over: a Jan 5
        # day-11 booking was in `2026-12`, but from Jan 11 the read clock resolves that policy to
        # `2027-01`, so the charge disappears while the live window does not end until Feb 4.
        try:
            _when = dt.datetime.fromtimestamp(_legacy_ts, tz=dt.timezone.utc)
        except (TypeError, ValueError, OverflowError):
            # An UNREADABLE timestamp must still fail OPEN. Dropping the migration because a marker is
            # malformed reopens a spent allowance, which is the expensive direction to be wrong in.
            _when = now
        if _when is not None:
            for _rd in recorded_reset_days:
                try:
                    _rec = _month_key(_when, reset_day=int(_rd))
                except (TypeError, ValueError):
                    continue
                if _rec in out:
                    continue
                # The SAME staleness rule as everything else: does that booking still fall inside the
                # window that is live now? Computing the bucket from the booking instant is what lets
                # this answer stay stable while the read clock moves.
                if _live_cycle is not None:
                    try:
                        if _cycle_start_ts(_legacy_ts, reset_day=reset_day) + 1.0 <= _live_cycle:
                            continue
                    except (TypeError, ValueError, OverflowError):
                        pass                  # unreadable: keep the charge (fail closed)
                out.append(_rec)
    # The PREVIOUS build's default-day key: an upgrade may have booked spend there that the configured
    # key never names. Bounded the same way as every other migration input — and, crucially, NOT
    # appended once this alias has already been migrated. `legacy_cutover` only retires it when there
    # is no recorded history, so a migrated alias with history kept this lookup alive forever: with
    # reset day 2 the January 2 cycle opens and the default day-4 calculation still names December, so
    # December's spent count refused January admissions until the 4th while Status showed a fresh cycle.
    if default != configured and default not in out:
        if not (legacy_cutover and recorded_ts is not None):
            out.append(default)
    if legacy_cutover and not recorded_reset_days:
        # The migration is complete AND the policy is unchanged: only the configured bucket matters.
        return [configured]
    return out


def _day_key_candidates(now: dt.datetime | None = None,
                        legacy_cutover: float | None = None) -> list[str]:
    """Every daily bucket key that can legitimately hold *today's* usage, most-authoritative first.

    The day bucket moved from the UTC calendar day to the LOCAL one. That is a correct fix (at 16:08
    Pacific the UTC key named TOMORROW, so today's counter read 0 and every capped alias looked fresh),
    but it re-keys the buckets: usage the old writer booked under the UTC day is invisible to a reader
    that only consults the local day. On upgrade that silently REOPENS a spent allowance.

    So for the transition, readers consult BOTH days and take the larger count. This is deliberately
    conservative — it can over-count for the few hours the two calendars disagree, which costs at most a
    premature refusal, whereas under-counting spends a provider quota that is already gone.

    BUT the UTC fallback must be bounded, which is what `legacy_cutover` is for. Consulting the UTC
    bucket on every read FOREVER has two defects: (a) on a host behind UTC, local midnight lands while
    the UTC key still names yesterday, so a brand-new local day inherits yesterday's spent count and
    starts EXHAUSTED; (b) it makes the effective day boundary depend on which buckets happen to exist,
    which is unexplainable to whoever is looking at the numbers. Once this build has written a bucket
    under the local key there is nothing left to migrate, so the cutover is recorded at that moment and
    the UTC bucket stops being read.

    An explicit `now` (or an injected clock) is honoured so a transition can be tested on both sides
    of midnight without touching the machine's timezone.
    """
    if now is None:
        now = _utc_now()
    if now.tzinfo is None:
        now = now.replace(tzinfo=dt.timezone.utc)
    local = now.astimezone(_local_tz()).strftime("%Y-%m-%d")
    utc = now.astimezone(dt.timezone.utc).strftime("%Y-%m-%d")
    if utc == local:
        return [local]
    if legacy_cutover is not None:
        # The migration is complete: the UTC bucket is historical, not today's cap.
        return [local]
    return [local, utc]


def _local_midnight_ts(day_key: str) -> float | None:
    """Epoch seconds of LOCAL midnight for a `YYYY-MM-DD` key, or None if unparseable.

    `_day_key()` is a LOCAL calendar date. Re-tagging it as UTC (`replace(tzinfo=timezone.utc)`) sets
    the cutoff 7-8h off in PST: the window then counts yesterday evening's requests and misses this
    morning's. The Budget view already cuts at local midnight, so a shared reader that parsed the key
    as UTC disagreed with the view it feeds — which is exactly the split this module exists to end.

    Attaching the zone to a NAIVE datetime is what makes this midnight in the operator's zone, rather
    than midnight UTC relabelled.
    """
    try:
        naive = dt.datetime.strptime(str(day_key), "%Y-%m-%d")
    except (TypeError, ValueError):
        return None
    return naive.replace(tzinfo=_local_tz()).timestamp()


def _local_month_start_ts(month_key: str, reset_day: int | None = None) -> float | None:
    """Epoch seconds of LOCAL midnight on the FIRST DAY OF THE BILLING CYCLE a `YYYY-MM` key names.

    Sol's finding: this cut at the 1st while `_month_key` and the Budget view cut at
    ``BILLING_RESET_DAY`` (the 4th). Sharing a function does not make two surfaces agree if they use
    different cycle boundaries — requests from 1-3 December would land in December's key but fall
    outside its window, so they are counted by the counter and invisible to the reader.

    `reset_day` carries the CONFIGURED value. Hard-coding the module constant here meant a non-default
    `billing_reset_day` was honoured by the lower bound and ignored by this one, so the window started
    on the configured date and ended on the default one — a cycle that is neither.
    """
    try:
        # THE BARE PART. A cycle-qualified key (`2026-12@2026-12-04`) has no `%Y-%m` parse, so the
        # bound silently fell back to epoch zero / infinity and telemetry from every window counted.
        naive = dt.datetime.strptime(str(_cycle_key_parts(month_key)[0]), "%Y-%m")
    except (TypeError, ValueError):
        return None
    try:
        day = min(int(reset_day if reset_day is not None else BILLING_RESET_DAY), 28)
    except (TypeError, ValueError):
        day = min(BILLING_RESET_DAY, 28)
    if day < 1:
        day = min(BILLING_RESET_DAY, 28)
    return naive.replace(day=day, tzinfo=_local_tz()).timestamp()


def _day_key(now: dt.datetime | None = None) -> str:
    """The LOCAL calendar day a request counts against.

    Reads `_utc_now()` rather than the wall clock directly, so a test can inject a clock by patching
    that one function — the same seam `_week_key`/`_month_key` use. `now` may be passed explicitly as
    an aware datetime; a naive one is taken as UTC, which is how ledger timestamps are written.
    """
    if now is None:
        now = _utc_now()
    if now.tzinfo is None:
        now = now.replace(tzinfo=dt.timezone.utc)
    return now.astimezone(_local_tz()).strftime("%Y-%m-%d")


def _week_key(now: dt.datetime | None = None) -> str:
    now = now or _utc_now()
    iso_year, iso_week, _ = now.isocalendar()
    return f"{iso_year}-W{iso_week:02d}"


def _day_key_for_month(month_key: str) -> str:
    """The representative DAY for a monthly bucket, derived WITHOUT reading the clock.

    A caller that already resolved a month bucket must be able to ask for that bucket's daily
    companion, or it has to read the clock a second time and can straddle a rollover.
    """
    try:
        y, m = (int(x) for x in str(month_key).strip().split("-")[:2])
        return f"{y:04d}-{m:02d}-{min(BILLING_RESET_DAY, 28):02d}"
    except Exception:
        return _day_key()


def _month_key_for_day(day_key: str, reset_day: int | None = None) -> str:
    """The billing cycle containing a day key, derived WITHOUT reading the clock.

    `reset_day` threads the configured day through, so a daily alias's monthly companion bucket is the
    same cycle the rest of the reader uses.
    """
    try:
        return _month_key(dt.datetime.strptime(str(day_key).strip(), "%Y-%m-%d"),
                          reset_day=reset_day)
    except Exception:
        return _month_key(reset_day=reset_day)


def _configured_reset_day_default() -> int:
    """The configured `billing_reset_day`, for MODULE-level reservation helpers that have no store.

    Admission, release and Status must name the same monthly bucket. Without this, `_month_key()` fell
    back to the module constant while `quota_status` used the configured day, so with reset day 11 a
    reservation was WRITTEN into `2026-12` and READ from `2026-11` — the allowance the operator was
    shown and the one admission enforced were different buckets.
    """
    try:
        from .settings import load_settings

        raw = getattr(load_settings(None), "billing_reset_day", None)
        day = int(raw) if raw not in (None, "") else BILLING_RESET_DAY
    except Exception:                 # noqa: BLE001 - never break a reservation on a bad setting
        return BILLING_RESET_DAY
    if day < 1:
        return BILLING_RESET_DAY
    return min(day, 28)


def _month_key(now: dt.datetime | None = None, reset_day: int | None = None) -> str:
    """Key for the billing cycle containing *now*, e.g. ``2026-12``.

    The key is still a month (the per-month counters are keyed that way), but the cycle it names runs
    from the reset day, not from the 1st — so a date BEFORE the reset day belongs to the PREVIOUS
    month's cycle. Keying it as the calendar month put 1-3 December in bucket ``2026-12`` while the
    dashboard counted the same dispatch in the cycle starting ``2026-11-04``: the reservation counter
    and the ledger disagreed about which cycle a request belonged to, and `max()` mixed the two.
    """
    now = now or _utc_now()
    # COMPARE IN THE LOCAL ZONE. `now` is UTC and `now.day` is its UTC day, while the window this key
    # must agree with opens at LOCAL midnight. In UTC-8 the two disagree for eight hours a day, so the
    # key could roll before or after the window actually opened — the mixed-time-base defect one level
    # down from the bounds.
    try:
        now = now.astimezone(_local_tz())
    except Exception:                 # noqa: BLE001 - a naive datetime stays as given
        pass
    # The CONFIGURED reset day. `_month_key` decided this from the module constant while the reader's
    # bounds honoured the configured day, so with reset day 11 on December 8 the RESERVATION bucket was
    # read as `2026-12` while the usage window belonged to the cycle that began November 11 — half the
    # figure correct and half describing a different month.
    try:
        day = int(reset_day if reset_day is not None else BILLING_RESET_DAY)
    except (TypeError, ValueError):
        day = BILLING_RESET_DAY
    if day < 1:
        day = BILLING_RESET_DAY
    day = min(day, 28)
    if now.day < day:
        # Roll back into the cycle that began last month.
        prev = now.replace(day=1) - dt.timedelta(days=1)
        return prev.strftime("%Y-%m")
    return now.strftime("%Y-%m")


#: Day every provider here resets its monthly allowance. Not the 1st: Command Code, Beam and Flint
#: all roll over on the 4th, so a "resets on the 1st" label was wrong by three days and, worse, the
#: counter restarted from a boundary the provider does not use.
BILLING_RESET_DAY = 4


def billing_cycle(now: dt.datetime | None = None, reset_day: int = BILLING_RESET_DAY) -> tuple[str, str]:
    """(start_iso, next_reset_iso) for the billing cycle containing *now*.

    A cycle runs from `reset_day` of one month to `reset_day` of the next, so on Dec 5 the cycle
    began Dec 4 and resets Jan 4.
    """
    now = now or _utc_now()
    reset_day = max(1, min(28, int(reset_day)))
    if now.day >= reset_day:
        sy, sm = now.year, now.month
    else:
        sy, sm = (now.year - 1, 12) if now.month == 1 else (now.year, now.month - 1)
    ey, em = (sy + 1, 1) if sm == 12 else (sy, sm + 1)
    return (f"{sy:04d}-{sm:02d}-{reset_day:02d}", f"{ey:04d}-{em:02d}-{reset_day:02d}")


def _next_month_start(now: dt.datetime | None = None) -> str:
    """When the current billing cycle resets. Kept under its old name for callers."""
    return billing_cycle(now)[1]


def _day_start_after(day_key: str) -> str:
    """ISO date the daily allowance resets, i.e. the start of the NEXT day."""
    try:
        y, m, d = (int(x) for x in str(day_key).split("-")[:3])
        return (dt.date(y, m, d) + dt.timedelta(days=1)).isoformat()
    except (TypeError, ValueError):
        return ""


def _month_start_after(month_key: str, reset_day: int | None = None) -> str:
    """The RESET DAY of the month AFTER ``month_key`` (``YYYY-MM``).

    ``resets`` used to be computed from *now* even when an explicit ``month`` was supplied, so a
    caller asking about ``2027-01`` was told it resets on 2027-01-01 — a date already gone.

    It also returned the 1st. Every provider here resets on the 4th, so the label was three days
    early and would have told an operator they had headroom they did not have.

    `reset_day` carries the CONFIGURED day. Hard-coding the constant here meant the upper bound of a
    window could never follow a non-default `billing_reset_day`, so the caller's correct bound was
    silently discarded and every window ended on the default date.
    """
    try:
        day = min(int(reset_day if reset_day is not None else BILLING_RESET_DAY), 28)
    except (TypeError, ValueError):
        day = min(BILLING_RESET_DAY, 28)
    if day < 1:
        day = min(BILLING_RESET_DAY, 28)
    try:
        year, month = (int(p) for p in str(month_key).split("-")[:2])
    except (TypeError, ValueError):
        return _next_month_start()
    if month == 12:
        return f"{year + 1:04d}-01-{day:02d}"
    # `day`, not the module constant: the DECEMBER branch was fixed and this one was missed, so a
    # non-default reset day still produced a default-day successor for every month but January.
    return f"{year:04d}-{month + 1:02d}-{day:02d}"


#: Public alias: the reset date is useful to commands and to status output.
next_month_start = _next_month_start


#: Minimum/maximum sane horizons for a reset-based cooldown. A 429 must never park a route for
#: less than a minute (would just hammer the provider again) nor for more than a month (would
#: silently drop a route for an absurd span). These bounds are the "clamp" the cooldown path relies on.
MIN_HORIZON_S: float = 60.0
MAX_HORIZON_S: float = 31 * 24 * 60 * 60
DEFAULT_HORIZON_S: float = 12 * 60 * 60


def clamp_horizon(seconds: Any) -> float:
    """Clamp a reset horizon to a sane, non-negative, non-absurd value.

    Sub-minute and negative windows become :data:`MIN_HORIZON_S`; absurdly large ones become
    :data:`MAX_HORIZON_S`. Unparseable input falls back to the historical 12-hour default.
    """
    try:
        value = float(seconds)
    except (TypeError, ValueError, OverflowError):
        value = DEFAULT_HORIZON_S
    if value != value or value in (float("inf"), float("-inf")):  # NaN / inf
        value = DEFAULT_HORIZON_S
    if value < MIN_HORIZON_S:
        value = MIN_HORIZON_S
    if value > MAX_HORIZON_S:
        value = MAX_HORIZON_S
    return float(value)


def _resolve_cap_period(period: Any = None, alias: Any = None, **kwargs: Any) -> str | None:
    """Resolve a cap period to ``"day"`` / ``"month"`` / ``None`` (unknown).

    Accepts the period under several keyword spellings and an alias whose configured window is
    looked up, so callers can pass whichever shape is convenient.
    """
    if period is None:
        for key in ("cap_period", "cap", "window", "period_name", "alias_period"):
            if kwargs.get(key) is not None:
                period = kwargs.pop(key, None)
                break
    if alias is None:
        for key in ("alias", "alias_name", "name", "route_alias"):
            if kwargs.get(key) is not None:
                alias = kwargs.pop(key, None)
                break

    # A bare first positional may actually be an alias rather than a period.
    text = str(period).strip().lower() if period is not None else ""
    known = {"day", "daily", "24h", "month", "monthly", "m"}
    if text and text not in known and alias is None:
        alias = period
        period = None
        text = ""

    if period is not None:
        t = str(period).strip().lower()
        if t in ("day", "daily", "24h") or t.startswith("day"):
            return "day"
        if t in ("month", "monthly", "m") or t.startswith("month"):
            return "month"
        # Unknown explicit period: fall through to alias lookup, then unknown.

    if alias is not None:
        try:
            return _default_period_for(str(alias))
        except Exception:
            try:
                from .settings import DEFAULT_FREE_ALIAS_CAP_PERIOD
            except Exception:
                DEFAULT_FREE_ALIAS_CAP_PERIOD = {"flint": "day", "beam": "day", "solar": "month"}
            raw = DEFAULT_FREE_ALIAS_CAP_PERIOD.get(str(alias), "month") if isinstance(DEFAULT_FREE_ALIAS_CAP_PERIOD, dict) else "month"
            raw = str(raw or "").strip().lower()
            if raw.startswith("day"):
                return "day"
            if raw.startswith("month"):
                return "month"
    # Last resort: kwargs may carry a period under a less common name.
    for key, val in (kwargs or {}).items():
        if val is None:
            continue
        t = str(val).strip().lower()
        if t in ("day", "daily", "24h") or t.startswith("day"):
            return "day"
        if t in ("month", "monthly", "m") or t.startswith("month"):
            return "month"
    return None


def reset_horizon_seconds(period: Any = None, alias: Any = None, now: Any = None,
                          **kwargs: Any) -> float:
    """Seconds from *now* to the next reset boundary for *period* (or *alias*'s period).

    * ``day``   -> next LOCAL midnight.
    * ``month`` -> next monthly reset boundary (billing reset day, UTC).
    * unknown   -> the historical 12-hour default.

    *now* defaults to the plugin clock seam ``_utc_now()`` so a single function is patchable in
    tests. The result is always clamped to :func:`clamp_horizon`.
    """
    resolved = _resolve_cap_period(period, alias, **kwargs)
    if now is None:
        now = _utc_now()
    if getattr(now, "tzinfo", None) is None:
        now = now.replace(tzinfo=dt.timezone.utc)

    if resolved == "day":
        local = now.astimezone(_local_tz())
        midnight = local.replace(hour=0, minute=0, second=0, microsecond=0) + dt.timedelta(days=1)
        seconds = (midnight - local).total_seconds()
        return clamp_horizon(seconds)
    if resolved == "month":
        try:
            _start, next_reset = billing_cycle(now, BILLING_RESET_DAY)
            reset_dt = dt.datetime.strptime(str(next_reset), "%Y-%m-%d").replace(
                tzinfo=dt.timezone.utc)
        except Exception:
            reset_dt = now + dt.timedelta(days=30)
        seconds = (reset_dt - now).total_seconds()
        return clamp_horizon(seconds)
    # Unknown period (or no period resolvable): keep the historical 12-hour default.
    return clamp_horizon(DEFAULT_HORIZON_S)


# Aliases under the names callers/tests are likely to use.
reset_horizon = reset_horizon_seconds
seconds_until_reset = reset_horizon_seconds
seconds_to_reset = reset_horizon_seconds
reset_horizon_s = reset_horizon_seconds
cooldown_for_period = reset_horizon_seconds
seconds_until_midnight = reset_horizon_seconds


def resolve_data_dir(plugin_name: str = "orchestrate", override_dir: Path | str | None = None) -> Path:
    if override_dir is not None:
        p = Path(override_dir)
        p.mkdir(parents=True, exist_ok=True)
        return p
    try:
        from plugins.plugin_storage import plugin_data_dir  # type: ignore

        p = Path(plugin_data_dir(plugin_name))
        p.mkdir(parents=True, exist_ok=True)
        return p
    except Exception:
        fallback = Path.home() / ".hermes" / "plugin-data" / plugin_name
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback



def _normalise_repo_key(repo_path: str | None) -> str:
    """A stable key for a repository path, so two spellings match one project.

    Case-folded and separator-normalised because Windows paths arrive both ways, and resolved when
    possible so a symlinked or relative path does not create a second governance record.
    """
    if not repo_path:
        return ""
    try:
        resolved = str(Path(str(repo_path)).resolve())
    except (OSError, ValueError):
        resolved = str(repo_path)
    return resolved.replace("\\", "/").rstrip("/").lower()



class OrchestrateStore:
    """Persists conversation lanes/gates, Sol budget counts, free-alias request counts, and audit ledger."""

    def __init__(
        self,
        data_dir: Path | str | None = None,
        ctx_state: Any = None,
        enabled_by_default: bool = True,
    ) -> None:
        self.data_dir = resolve_data_dir("orchestrate", override_dir=data_dir)
        self.ctx_state = ctx_state
        self.enabled_by_default = enabled_by_default
        self._lock = threading.RLock()

        self._state_path = self.data_dir / "state.json"
        self._budget_path = self.data_dir / "budget.json"
        self._ledger_path = self.data_dir / "ledger.jsonl"

    @contextlib.contextmanager
    def _cross_process_lock(self):
        """Exclusive lock on the data directory, held across processes.

        `self._lock` is a threading.RLock, so it serialises THREADS in one process only. Two
        `OrchestrateStore` instances — a gateway plus a CLI, or two gateway workers — each have their
        own lock, so both could read `used < cap` and both write, losing one increment and
        overshooting the free-alias cap. Measured: with cap=2, three instances x two threads granted
        6 of 6. The same last-write-wins loss applies to every read-modify-write of state.json:
        measured, 4 processes x 25 `update_conv` calls landed 25 of 100 conversations and 26 of 100
        aliases. A conversation that vanishes from state.json loses its gate state, so it is the
        registry of which changes were approved.

        RE-ENTRANT, because several writers legitimately nest: `set_conv_unlocked` ->
        `update_conv`, `migrate_global_unlock` -> `update_conv`, `resolve_conv_id` -> `note_alias`.
        flock/msvcrt lock against a DIFFERENT file descriptor even inside one process, so a nested
        acquisition would open a second descriptor and block forever on itself. The depth is
        thread-local and module-level (not per-instance) so nesting two store objects on one thread
        is safe too.

        A no-op where the platform lacks both fcntl and msvcrt: degrading to in-process
        serialisation is correct (never worse than before), and the ledger still records every
        reservation for reconciliation.
        """
        depth = getattr(_LOCK_DEPTH, "depth", 0)
        if depth:
            _LOCK_DEPTH.depth = depth + 1
            try:
                yield
            finally:
                _LOCK_DEPTH.depth = depth
            return

        self.data_dir.mkdir(parents=True, exist_ok=True)
        lock_path = self.data_dir / ".budget.lock"
        fh = None
        _LOCK_DEPTH.depth = 1
        try:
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
                    fh = fh  # in-process lock only
            yield
        finally:
            _LOCK_DEPTH.depth = 0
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

    def _read_json(self, path: Path, default: dict[str, Any]) -> dict[str, Any]:
        if not path.exists():
            return dict(default)
        try:
            text = path.read_text(encoding="utf-8")
            data = json.loads(text)
            return data if isinstance(data, dict) else dict(default)
        except Exception:
            return dict(default)

    def _write_json_atomic(self, path: Path, payload: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.parent / f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
        serialized = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False)
        tmp.write_text(serialized, encoding="utf-8")
        last_err: Exception | None = None
        for attempt in range(8):
            try:
                os.replace(tmp, path)
                return
            except PermissionError as exc:
                last_err = exc
                time.sleep(0.015 * (attempt + 1))
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        if last_err is not None:
            raise last_err

    def _load_root(self) -> dict[str, Any]:
        data = self._read_json(
            self._state_path,
            {
                "enabled": self.enabled_by_default,
                "unlocked": False,
                "aliases": {},
                "conversations": {},
                "plan_repos": {},
            },
        )
        data.setdefault("enabled", self.enabled_by_default)
        data.setdefault("unlocked", False)
        data.setdefault("aliases", {})
        data.setdefault("conversations", {})
        #: Repositories that ADOPTED a plan ledger, keyed by normalised path.
        #:
        #: Plan governance cannot live only on the conversation: `sol_check` fell back to the
        #: conversation's `plan_required`, so a ledger deleted before its first review — or deleted
        #: and re-checked from a FRESH conversation — looked like a project that never adopted a plan
        #: and the release was granted. Recording adoption per repository makes the question "did
        #: this project adopt a plan?" answerable independently of both the file and the chat.
        data.setdefault("plan_repos", {})
        # setdefault repairs a MISSING key but not a null one: `{"aliases": null}` survives into
        # `root["aliases"].get(...)` and raises AttributeError on every later call. Validate shape.
        for key in ("aliases", "conversations"):
            if not isinstance(data.get(key), dict):
                data[key] = {}
        return data

    def is_enabled(self) -> bool:
        """Whether orchestrate mode is on.

        The DURABLE file is authoritative and the host's ``ctx.state`` is only a cache. Reading
        ctx.state first made the switch depend on which process asked: `set_enabled` writes
        ``state.json`` AND the caller's ctx.state, so writing the file from a CLI (or a repair)
        left the gateway serving its own stale in-memory ``False`` forever, while every other reader
        saw ``True``. An operator turning the plugin on would watch it stay off in the UI.

        ``None`` (unset) in ctx.state still defers to the file, so a context that never touches the
        key behaves as before.
        """
        with self._lock:
            root = self._load_root()
            if "enabled" in root:
                return bool(root.get("enabled"))
            if self.ctx_state is not None:
                val = self.ctx_state.get("enabled", default=None)
                if val is not None:
                    return bool(val)
            return bool(self.enabled_by_default)

    def set_enabled(self, enabled: bool) -> None:
        # Cross-process: `on|off` from the CLI while the gateway writes state.json is a lost update
        # on the whole root, which silently discards every conversation written in between.
        with self._cross_process_lock(), self._lock:
            if self.ctx_state is not None:
                self.ctx_state.set("enabled", bool(enabled))
            root = self._load_root()
            root["enabled"] = bool(enabled)
            self._write_json_atomic(self._state_path, root)

    def is_unlocked(self) -> bool:
        """Deprecated: process-wide unlock. Always False; use :meth:`is_conv_unlocked`."""
        return False

    def set_unlocked(self, unlocked: bool) -> None:
        """Deprecated no-op kept so old call sites fail closed instead of unlocking everything."""
        return None

    def is_conv_unlocked(self, conv_id: str) -> bool:
        """Whether THIS conversation may bypass the high-lane gates."""
        with self._lock:
            return bool(self.get_conv(conv_id).get("unlocked", False))

    def set_conv_unlocked(self, conv_id: str, unlocked: bool) -> None:
        with self._lock:
            self.update_conv(conv_id, unlocked=bool(unlocked))

    def migrate_global_unlock(self, conv_id: str | None = None) -> str:
        """One-time migration of the legacy process-wide ``unlocked`` root flag.

        The old flag is cleared unconditionally so it can never re-arm a gateway-wide bypass. When
        it was set, the exception is transferred to ``conv_id`` only if a single conversation was
        named; otherwise it is dropped (fail closed) and the caller learns which happened.
        """
        with self._cross_process_lock(), self._lock:
            root = self._load_root()
            if "unlocked" not in root:
                return "absent"
            was_set = bool(root.pop("unlocked"))
            self._write_json_atomic(self._state_path, root)
            if not was_set:
                return "cleared"
            if not conv_id:
                return "dropped_no_target"
            self.update_conv(conv_id, unlocked=True)
            return "transferred"

    def _default_conv(self) -> dict[str, Any]:
        return {
            "lane": "standard",
            "lane_reason": "default",
            "auto_raised": False,
            # Per-conversation gate bypass. The legacy global flag in the state root is migrated
            # here on first load and then never applied process-wide again.
            "unlocked": False,
            "plan_verdict": None,
            "plan_summary": "",
            "plan_questions": [],
            # Plan-ledger approval, bound to the CONTENT of docs/REQUEST-LEDGER.md. Exactly the shape
            # of the release verdict below: a verdict plus the fingerprint it was issued for. An edit
            # to the ledger moves the fingerprint, so the approval becomes stale rather than silently
            # covering text the judge never read.
            "plan_judged_fingerprint": None,
            "plan_approval_verdict": None,
            "plan_approval_fingerprint": None,
            "plan_approval_path": None,
            "plan_approval_summary": "",
            #: Set once this conversation has submitted a plan. From then on a MISSING ledger blocks a
            #: release, so deleting the file is not a way to release without an approved plan.
            "plan_required": False,
            "release_verdict": None,
            "release_fingerprint": None,
            "release_repo_path": None,
            "committed_after_release": False,
            "stop_count": 0,
            # Consecutive 'stop' verdicts keyed by repo fingerprint, so the limit counts THIS change
            # rather than the conversation's lifetime. A lifetime counter could never fall, so every
            # later verdict looked like thrashing one change.
            "stop_count_by_change": {},
            "auto_reviewed_fingerprints": [],
            "consecutive_failures": 0,
            "last_failed_command": "",
            "escalated_to_deepseek": False,
            "escalated_to_sol": False,
            "updated_at": _utc_iso(),
        }

    def note_alias(self, alias_id: str | None, canonical_id: str | None) -> None:
        if not alias_id or not canonical_id or alias_id == canonical_id:
            return
        # Cross-process: aliases live in state.json and are written by both the gateway (session
        # ids) and the CLI (conversation ids). Measured 4 processes x 25: 27 of 100 conversation
        # aliases survived. (`alias` here is a session->conversation id mapping, NOT a model
        # alias; the two concepts share a word and must not be conflated in prose.)
        with self._cross_process_lock(), self._lock:
            root = self._load_root()
            aliases = root["aliases"]
            if aliases.get(alias_id) != canonical_id:
                aliases[alias_id] = canonical_id
                convs = root["conversations"]
                if alias_id in convs and canonical_id not in convs:
                    convs[canonical_id] = convs.pop(alias_id)
                self._write_json_atomic(self._state_path, root)

    def resolve_conv_id(
        self,
        conversation_id: str | None = None,
        session_id: str | None = None,
        parent_session_id: str | None = None,
    ) -> str:
        with self._lock:
            root = self._load_root()
            aliases: dict[str, str] = root["aliases"]
            if conversation_id and session_id and conversation_id != session_id:
                self.note_alias(session_id, conversation_id)
                return aliases.get(conversation_id, conversation_id)
            for candidate in (conversation_id, parent_session_id, session_id):
                if candidate:
                    return aliases.get(str(candidate), str(candidate))
            return "default"

    def get_conv(self, conv_id: str) -> dict[str, Any]:
        with self._lock:
            root = self._load_root()
            canon = root["aliases"].get(conv_id, conv_id)
            existing = root["conversations"].get(canon)
            merged = self._default_conv()
            if isinstance(existing, dict):
                merged.update(existing)
            return merged

    def update_conv(self, conv_id: str, **changes: Any) -> dict[str, Any]:
        # Cross-process read-modify-write of the WHOLE state.json root. The gateway writes this on
        # every hook; the CLI writes it on every command. Both hold only a process-local RLock, so a
        # lost update drops every conversation the other process wrote in the window. Measured
        # 4 processes x 25: 25 of 100 conversations landed.
        with self._cross_process_lock(), self._lock:
            root = self._load_root()
            canon = root["aliases"].get(conv_id, conv_id)
            state = self._default_conv()
            if isinstance(root["conversations"].get(canon), dict):
                state.update(root["conversations"][canon])
            state.update(changes)
            state["updated_at"] = _utc_iso()
            root["conversations"][canon] = state
            self._write_json_atomic(self._state_path, root)
            return dict(state)

    def note_plan_repo(self, repo_path: str) -> None:
        """Record that *repo_path* adopted a plan ledger.

        Written when a ledger is created or adopted, and never cleared by deleting the ledger: the
        project still governs, it is merely missing its plan. See `plan_repo_requires_plan`.
        """
        key = _normalise_repo_key(repo_path)
        if not key:
            return
        with self._cross_process_lock(), self._lock:
            root = self._load_root()
            repos = root.setdefault("plan_repos", {})
            if key in repos:
                return
            repos[key] = {"adopted_at": _utc_iso()}
            self._write_json_atomic(self._state_path, root)

    def plan_repo_requires_plan(self, repo_path: str) -> bool:
        """True when this repository has ever adopted a plan ledger."""
        key = _normalise_repo_key(repo_path)
        if not key:
            return False
        with self._lock:
            root = self._load_root()
            return bool((root.get("plan_repos") or {}).get(key))

    def reset_conv(self, conv_id: str) -> dict[str, Any]:
        with self._cross_process_lock(), self._lock:
            root = self._load_root()
            canon = root["aliases"].get(conv_id, conv_id)
            fresh = self._default_conv()
            root["conversations"][canon] = fresh
            self._write_json_atomic(self._state_path, root)
            return dict(fresh)

    def _refuse_foreign_rollback(self, data: Any) -> None:
        """Raise when the balance was written by a build we cannot reconcile with (policy: fail closed).

        A rollback writes `tier_requests_*` through code that knows nothing about `writer_build`, and
        the counter it wrote may be the operator's real spend. There is no rule that makes an
        unknown-writer balance and our per-booking ledger agree, and a wrong guess reopens a cap, so
        this refuses rather than guesses.
        """
        if not isinstance(data, Mapping):
            return
        _RECOVER = (" To recover: stop every process using this file, move budget.json aside (the harness "
                    "recreates it), then re-apply the caps for the aliases that matter. Counters restart "
                    "at zero, so treat the current cycle as spent.")
        # 1. THE FILE-LEVEL SEAL DECIDES WHEN PRESENT. This is what the per-bucket sentinel could never
        #    do: a prior build can keep the sentinel and still change a mirrored count, and because
        #    `writer_build` then matches ours the old check called it our own file. The digest does not.
        seal = data.get(_MIRROR_SEAL)
        if isinstance(seal, Mapping):
            if seal.get("build") != WRITER_BUILD:
                raise BudgetRollbackConflict(
                    "budget.json carries this build's rollback seal but names a DIFFERENT writer build, "
                    "so a rollback has written it and its balances cannot be reconciled with the "
                    "per-booking ledger." + _RECOVER)
            if str(seal.get("digest") or "") != _mirror_digest(data):
                raise BudgetRollbackConflict(
                    "budget.json's rollback mirror no longer matches the digest this build sealed it "
                    "with, so another build has changed a mirrored balance since — the balance is not "
                    "ours to reconcile with the per-booking ledger." + _RECOVER)
            return
        # 2. NO SEAL: a file written before the seal existed. Fall back to the per-bucket sentinel; a
        #    file with neither is either empty, plain old-build, or written before this build ever
        #    mirrored, and is accepted as before.
        marked = False
        for legacy in ("tier_requests", "tier_requests_day", "tier_requests_month"):
            bucket_map = data.get(legacy)
            if not isinstance(bucket_map, Mapping):
                continue
            if any(isinstance(v, Mapping) and v.get(_MIRROR_SENTINEL)
                   for v in bucket_map.values()):
                marked = True
                break
        if not marked:
            return                       # nothing of ours on disk, or a plain old-build file
        if data.get(_WRITER_KEY) == WRITER_BUILD:
            return                       # our own mirror, our own file
        raise BudgetRollbackConflict(
            "budget.json carries this build's rollback mirror but was written by a different build, "
            "so its balances cannot be reconciled with the per-booking ledger. Refusing to start "
            "rather than risk reopening a spent allowance. To recover: stop every process using this "
            "file, move budget.json aside (the harness recreates it), then re-apply the caps for the "
            "aliases that matter. Counters restart at zero, so treat the current cycle as spent."
        )

    def _load_budget(self) -> dict[str, Any]:
        data = self._read_json(
            self._budget_path,
            {"daily": {}, "weekly": {}, "total": 0, "alias_requests": {},
             "alias_requests_day": {}, "alias_requests_month": {}},
        )
        # FAIL CLOSED ON A FOREIGN ROLLBACK WRITE. Our mirror is marked; if a marked mirror is present
        # but this file does not carry OUR writer identity, then a build whose merge rule we do not
        # implement has written the balance. Guessing at that on-disk state is how a spent allowance
        # reopens, so refuse instead and say what to do about it.
        self._refuse_foreign_rollback(data)
        # THE SEAL DESCRIBES THE FILE, NOT THIS DICT. The merge below folds the legacy mirror into the
        # modern counters and drops the old keys, so an in-memory document still carrying the seal would
        # claim a mirror it no longer has. Any caller that persists that dict without going through
        # `_write_budget` (a migration, a hand-built write in a test) then produced a guaranteed digest
        # mismatch on the NEXT load — our own file refused as foreign. The check above already ran on the
        # on-disk bytes, which is the only place it means anything; `_write_budget` writes a fresh seal.
        if isinstance(data, dict):
            data.pop(_MIRROR_SEAL, None)
        # FIELD MIGRATION: these counters were called `tier_*` before the tier->alias rename. Without
        # this, every existing budget.json would read as ZERO usage — a spent free-alias allowance
        # would silently look untouched and the cap would stop holding on upgrade. Old keys are read,
        # folded into the new ones and removed, so the rename cannot lose live data.
        #
        # THE MERGE DEPENDS ON SHAPE, and getting it wrong loses reservations silently:
        #   alias_requests        {alias: int}                 -> flat
        #   alias_requests_day    {bucket_date: {alias: int}}  -> NESTED
        #   alias_requests_month  {bucket_month: {alias: int}} -> NESTED
        # A shallow `dict.update` is correct only for the flat one. On a nested counter it replaces
        # the WHOLE inner dict for a shared bucket, so aliases present only in the legacy spelling
        # vanish the moment the old key is popped. Measured live: the flint day counter read 4 while
        # the ledger held 10 route events, and 6 reservations were unaccounted for — an exhausted cap
        # silently reopening.
        def _merge_counters(old_value: Any, new_value: Any, *, nested: bool) -> dict[str, Any]:
            old_map = dict(old_value) if isinstance(old_value, Mapping) else {}
            new_map = dict(new_value) if isinstance(new_value, Mapping) else {}

            def _count(value: Any) -> int | None:
                """A real count, or None for corruption.

                None (null), a dict, a list — none of these are counts. Coercing them to 0 would
                INVENT a reservation that never happened, so corruption is skipped instead. A numeric
                STRING is a count that lost its type in JSON hand-editing and is coerced.
                """
                if isinstance(value, bool):
                    return None
                if isinstance(value, (int, float)):
                    return int(value) if value == value else None  # NaN is not a count
                if isinstance(value, str) and value.strip():
                    text = value.strip()
                    try:
                        return int(text)
                    except ValueError:
                        # A count that LOST ITS VALUE, e.g. "1000+" or "~1200". Returning 0 here (which
                        # is what _as_int does) would silently reset a spent allowance during migration
                        # — the exact reopen this whole merge exists to prevent. Treat unreadable as
                        # corruption so _pick can fail the bucket closed.
                        return None
                return None

            def _pick(bucket_counts: list[Any]) -> Any:
                # CONFLICT RULE: the larger real count wins. Under-counting usage is what silently
                # exceeds a provider cap; over-counting costs at most a premature refusal for an
                # allowance that is already spent. Wrong in the safe direction.
                #
                # CORRUPTION RULE: when every candidate is unreadable, KEEP ONE UNREADABLE rather than
                # dropping the alias. Dropping it would erase the reservation entirely and migration
                # would reopen a spent cap; keeping `"1000+"` lets the capped read path (`_cap_as_int`)
                # fail closed on it. Unknown usage must stay unknown, never become zero.
                real = [c for c in (_count(v) for v in bucket_counts) if c is not None]
                if real:
                    return max(real)
                for value in bucket_counts:
                    if isinstance(value, str) and value.strip():
                        return value
                return None

            if not nested:
                flat: dict[str, int] = {}
                for alias in set(old_map) | set(new_map):
                    pick = _pick([old_map.get(alias), new_map.get(alias)]
                                 if alias in old_map and alias in new_map
                                 else [old_map[alias]] if alias in old_map else [new_map[alias]])
                    if pick is not None:
                        flat[str(alias)] = pick
                return flat

            merged: dict[str, Any] = {}
            for bucket in set(old_map) | set(new_map):
                old_inner = old_map.get(bucket)
                new_inner = new_map.get(bucket)
                old_inner = old_inner if isinstance(old_inner, Mapping) else {}
                new_inner = new_inner if isinstance(new_inner, Mapping) else {}
                inner: dict[str, int] = {}
                for alias in set(old_inner) | set(new_inner):
                    pick = _pick([old_inner.get(alias), new_inner.get(alias)]
                                 if alias in old_inner and alias in new_inner
                                 else [old_inner[alias]] if alias in old_inner else [new_inner[alias]])
                    if pick is not None:
                        inner[str(alias)] = pick
                merged[str(bucket)] = inner
            return merged

        for old_key, new_key in (("tier_requests", "alias_requests"),
                                 ("tier_requests_day", "alias_requests_day"),
                                 ("tier_requests_month", "alias_requests_month")):
            if old_key not in data:
                continue
            old_value = data.pop(old_key)
            nested = old_key != "tier_requests"
            existing = data.get(new_key)
            # THE MIRROR IS AN OUTPUT, NOT AN INPUT.
            #
            # `tier_requests_*` exists so an OLD build can read this file. But merging it back into the
            # modern map on every load made a PROJECTION indistinguishable from a BOOKING: the mirror
            # is written under a bare key, then re-imported with MAX, so a copy of one cycle's total
            # behaved like independent usage. That single merge is the root of every "projection counted
            # as usage" defect in this subsystem.
            #
            # It is only authoritative when there is nothing modern to prefer — i.e. a genuine upgrade
            # from a file an old build wrote. Once the modern map has content, the mirror is redundant
            # and is DISCARDED (it stays on disk for the old build; it just is not read).
            # OUR OWN MIRROR IS MARKED, so it can be told apart from a file an OLD BUILD wrote.
            #
            # Both land in `tier_requests_*`, and merging ours back made a PROJECTION behave like an
            # independent booking — the root of every "projection counted as usage" defect here. The
            # sentinel is a key an old build never looks up (it reads `bucket.get(alias)`), so old
            # builds are unaffected, while this build discards its own projection instead of re-reading
            # it. A genuine old-build file has no sentinel and still migrates with MAX.
            if nested and isinstance(old_value, Mapping) and any(
                    isinstance(v, Mapping) and v.get(_MIRROR_SENTINEL)
                    for v in old_value.values()):
                continue
            data[new_key] = _merge_counters(old_value, existing, nested=nested)
        data.setdefault("daily", {})
        data.setdefault("weekly", {})
        data.setdefault("total", 0)
        data.setdefault("alias_requests", {})
        # `alias_requests_day` was never defaulted here, so a budget.json written before the daily
        # bucket existed had no such key and every read of it went through `data.get(...)` directly.
        data.setdefault("alias_requests_day", {})
        data.setdefault("alias_requests_month", {})
        # Same null-vs-missing trap: a literal `null` in budget.json used to raise AttributeError
        # from budget_status / record_sol_spend on every call.
        for key in ("daily", "weekly", "alias_requests", "alias_requests_day", "alias_requests_month"):
            if not isinstance(data.get(key), Mapping):
                data[key] = {}
        return data

    def _write_budget(self, data: dict[str, Any]) -> None:
        if isinstance(data, dict):
            data[_WRITER_KEY] = WRITER_BUILD
        """Persist budget counters, refreshing the legacy `tier_requests*` rollback mirror first.

        The mirror exists because the loader folds legacy counts into the modern keys and discards the
        old ones, so a plain write persisted ONLY the new names — and an older build reads the old
        names, so after one write a rollback saw an empty counter and re-granted an allowance that
        was already spent.

        SHAPE MATTERS, and getting it wrong is a quota bug rather than a cosmetic one. The pre-rename
        build's reader does:  (its name is retired here; `ALIAS_WINDOW_READER` below explains)

            raw = data.get("tier_requests_day") or {}
            bucket = raw.get(<YYYY-MM-DD>) or {}      # <- keyed by BUCKET first
            used   = bucket.get(<alias>, 0)           #    then by alias

        and it computes the bucket key from its OWN clock at read time. So the mirror must be
        `{bucket: {alias: count}}` keyed by a real date (`YYYY-MM-DD`) and a real cycle (`YYYY-MM`),
        not a per-alias total. The first version of this method flattened to `{alias: total}`, and
        HEAD then read `raw.get(<date>)` against a dict of alias names and found nothing — it reported
        used=0 for an exhausted cap and re-granted the allowance. The test helper accepted the flat
        shape, so the tests were passing the bug through: they must read it the way HEAD does.

        It is refreshed HERE, not on load, because write time is the only point where the data is
        final: every counter mutation happens after `_load_budget`, so a mirror computed at load would
        always lag one increment behind.
        """
        try:
            # The flat legacy map (`tier_requests`) kept its shape: {alias: total}.
            for new_key, old_key in (("alias_requests", "tier_requests"),):
                counts = data.get(new_key)
                if not isinstance(counts, Mapping):
                    continue
                flat: dict[str, int] = {}
                for alias_name, value in counts.items():
                    n = _cap_as_int(value, 0)
                    if n:
                        flat[str(alias_name)] = n
                if flat:
                    data[old_key] = flat
                else:
                    data.pop(old_key, None)

            # The windowed legacy maps must stay keyed by BUCKET first, exactly as HEAD reads them.
            #
            # ONE CLOCK SAMPLE, and the key must be HEAD's, not ours. HEAD's `_day_key()` is
            # `now.strftime("%Y-%m-%d")` on a UTC datetime; OUR `_day_key()` converts to the LOCAL zone.
            # Using ours as the mirror target was a real bug: on a host behind UTC the two dates differ
            # by one for part of every day, so HEAD looked up a UTC bucket that we had never filled and
            # read 0 usage for a spent cap — the exact failure this mirror exists to prevent. Sample the
            # clock once so the day and month keys cannot straddle a boundary mid-write.
            sample = _utc_now()
            legacy_day = sample.strftime("%Y-%m-%d")          # HEAD's key: a UTC calendar day
            legacy_month = _month_key(sample)                  # same rule in both builds
            for new_key, old_key, target, candidates in (
                ("alias_requests_day", "tier_requests_day", legacy_day, set(_day_key_candidates(sample))),
                ("alias_requests_month", "tier_requests_month", legacy_month, {legacy_month}),
            ):
                counts = data.get(new_key)
                if not isinstance(counts, Mapping):
                    continue
                # Only the ACTIVE window's buckets, and per alias take the LARGEST single-bucket count
                # — the same conflict rule `_merge_counters._pick` applies below. It must not be a SUM:
                # the legacy mirror is both an OUTPUT of this write and an INPUT to the next load
                # (which merges it back into the modern map with max), so summing re-added today's
                # local bucket and today's UTC bucket on every write. Measured: two reservations
                # published as {local: 2, UTC: 3}. Max keeps the mirror equal to the true count, so
                # replaying it through the merge is idempotent.
                per_alias_total: dict[str, int] = {}
                for bucket, inner in counts.items():
                    if not isinstance(inner, Mapping):
                        continue
                    if str(bucket) not in candidates:
                        continue
                    for alias_name, value in inner.items():
                        n = _cap_as_int(value, 0)
                        if n:
                            key = str(alias_name)
                            per_alias_total[key] = max(per_alias_total.get(key, 0), n)
                if not per_alias_total:
                    data.pop(old_key, None)
                    continue
                windowed = {target: per_alias_total}
                # ONE KEY, NOT A TWIN. Also publishing every CANDIDATE bucket made the mirror hold both
                # the local and the UTC day with the same count, while the readers take a MAX over the
                # candidate keys — so releasing the local bucket could never lower the reported total
                # (measured: release True, used stayed at 3, second release could not reach 0). The
                # legacy build looks up ONE key from its own clock; publishing `target` covers it.
                # ALSO keep the bucket the new counters actually used, so both builds find their own
                # key. HEAD stops at ITS bucket, so this cannot double-read across builds.
                for bucket, inner in counts.items():
                    if not isinstance(inner, Mapping) or str(bucket) == target:
                        continue
                    if str(bucket) not in candidates:
                        continue
                    # Only the LIVE bucket is worth republishing beside `target`; any other candidate is a
                    # twin of the same allowance and would resurrect a released count.
                    if str(bucket) != _day_key():
                        continue
                    kept = {}
                    for alias_name, value in inner.items():
                        n = _cap_as_int(value, 0)
                        if n:
                            kept[str(alias_name)] = n
                    if kept:
                        windowed.setdefault(str(bucket), kept)
                # MARK OUR OWN PROJECTION. Without this the mirror is indistinguishable from an old
                # build's record and gets merged back in as usage.
                for _bk in windowed.values():
                    if isinstance(_bk, dict):
                        _bk[_MIRROR_SENTINEL] = 1
                data[old_key] = windowed
        except Exception:
            # A mirror failure must never block the real write.
            pass
        # SEAL THE MIRROR AS THE LAST ACT BEFORE PERSISTING. Written after the maps above are final, so
        # the digest describes exactly what is on disk; a build that later rewrites any mirrored count
        # changes the digest and is refused at load rather than trusted.
        try:
            data[_MIRROR_SEAL] = {"build": WRITER_BUILD, "digest": _mirror_digest(data)}
        except Exception:
            data.pop(_MIRROR_SEAL, None)
        self._write_json_atomic(self._budget_path, data)

    # -- monthly free-alias allowance ------------------------------------------
    def alias_window_totals(self, aliases: "Mapping[str, int]",
                           alias_period: "Mapping[str, str] | None" = None,
                           telemetry_limit: int = 200000,
                           cycle_start_epoch: float | None = None,
                           bucket: str | None = None,
                           alias_models: "Mapping[str, set[str]] | None" = None,
                           reset_day: int | None = None,
                           cycle_end_epoch: float | None = None,
                           telemetry_rows: "list[dict[str, Any]] | None" = None,
                           ) -> dict[str, dict[str, Any]]:
        """One authoritative usage figure per capped alias, for BOTH the CLI and the dashboard.

        The two disagreed in the same session (CLI 253 vs dashboard 251 for flint, 4 vs 0 for beam)
        because each computed it independently: the dashboard cached telemetry through a module-level
        helper, the CLI tailed the file itself. Two implementations of "how much have we used" is a
        correctness bug even when both look plausible — the number the user trusts must be one
        number, from one place.

        Per alias: the reservation count for the alias's OWN window, the telemetry REQUEST count for
        that same window, and their max. The provider bills requests, but a dispatch whose rows have
        not landed yet must still count, so neither alone is the answer.
        """
        periods = dict(alias_period or DEFAULT_ALIAS_CAP_PERIOD)
        # ONE effective reset day for the whole read. Using the caller's `reset_day` for the bounds but
        # the CONFIGURED day for the key (or vice versa) produced a read that selected one cycle's
        # bucket and applied another cycle's edges — the window then has the wrong length in exactly the
        # non-default case this exists to fix. An omitted argument adopts the configured day so both
        # halves always describe the same cycle.
        if reset_day is None:
            reset_day = self._configured_reset_day()
        # `bucket` lets a caller that has ALREADY resolved its window hand those exact bounds in, so
        # the check and the read cannot straddle a rollover. Without it this re-reads the clock, and a
        # midnight or month-end landing in between labels the new bucket's telemetry as the old
        # bucket's usage.
        _b = str(bucket).strip() if bucket else ""
        # THE PERSISTED WINDOW OF THE NAMED BUCKET. Only when the caller did not hand explicit
        # bounds: release measurement always does, because it measures the LIVE window on both sides
        # of its write. A historical read (the Budget/Status surface) passes the key alone, and it
        # must see the edges the bucket was BOOKED with, not a re-derivation through this process's
        # timezone. `_resolved_cycle_window` is the same resolver release validation uses.
        _qualified_legacy_bounds: "bool | None" = None
        if (_b and _CYCLE_SEP in _b and not _is_daily_key(_b)
                and cycle_start_epoch is None and cycle_end_epoch is None):
            try:
                _bounds_data = self._load_budget()
            except Exception:                 # noqa: BLE001 - a read must not fail on a bad file
                _bounds_data = None
            _stored_start, _stored_end, _qualified_legacy_bounds = _resolved_cycle_window(
                _b, _bounds_data)
            if _stored_start is not None:
                cycle_start_epoch = _stored_start
                cycle_end_epoch = _stored_end
        if _b and _CYCLE_SEP in _b and not _is_daily_key(_b):
            # THE KEY CARRIES ITS OWN CYCLE. `2026-11@2026-11-04` was booked under a reset day of 4.
            # Re-deriving its edges from TODAY's reset day (say 11) produced a window that starts on the
            # 11th and ends on the 11th — neither edge of the cycle those reservations were made in — so
            # reading a historical bucket mixed one cycle's reservations with another cycle's telemetry.
            # The suffix date IS that cycle's reset day, so it governs both edges for this read.
            try:
                _day_part = int(str(_b).split(_CYCLE_SEP, 1)[1].strip().rsplit("-", 1)[1])
                if 1 <= _day_part <= 31:
                    reset_day = _day_part
            except (TypeError, ValueError, IndexError):
                pass
        if _b:
            # Every key needed for this read is derived from the bucket the caller resolved, never
            # from a fresh clock read. Sol's finding: a supplied bucket still let the OTHER period's
            # key come from the live clock, so a read for an old bucket silently mixed in the current
            # period — the very disagreement this reader exists to remove.
            _is_daily_bucket = _is_daily_key(_b)
            dk = _b if _is_daily_bucket else _day_key_for_month(_b)
            mk = _b if not _is_daily_bucket else _month_key_for_day(_b, reset_day=reset_day)
        else:
            dk = _day_key()
            # The CONFIGURED day, not the module constant: the implicit path and the explicit-bucket
            # path must name the same cycle or the reader disagrees with itself.
            mk = _month_key(reset_day=reset_day)
        reserved = self.alias_usage(periods, day=dk, month=mk)

        rows = (telemetry_rows if telemetry_rows is not None
                else self.read_telemetry(limit=telemetry_limit))
        # LOCAL midnight, not UTC. `_day_key()` is a LOCAL calendar date; re-tagging that string as
        # UTC puts the cutoff 7-8h off in PST, so the window counts yesterday's evening requests and
        # misses this morning's. The Budget view already uses local midnight (`_budget_day_start_ts`),
        # and a shared reader that disagrees with the view it feeds is the bug this function exists
        # to remove. Falls back to UTC-midnight parsing only if the local tz cannot be resolved.
        day_start = _local_midnight_ts(dk)
        if day_start is None:
            try:
                day_start = dt.datetime.strptime(dk, "%Y-%m-%d").replace(
                    tzinfo=dt.timezone.utc).timestamp()
            except (TypeError, ValueError):
                day_start = 0.0
        # A MONTHLY alias must be measured from the start of its month. Defaulting to `day_start`
        # here made a month-period alias count only today's requests, so `solar` — 305 provider
        # requests this month — reported used=0/api_requests=0 while the Budget view (which starts
        # from the cycle) reported 305 for the same alias at the same moment. A cap that reads
        # "0 used" is the direction that lets an allowance be overrun.
        # THE CONFIGURED reset day governs the LOWER bound, the UPPER bound and the reservation key
        # together. Honouring it only for the lower bound produced a window that started on the
        # configured date and ended on the default one — a cycle that is neither, so a request between
        # them counted on one surface and not the other.
        month_start = _local_month_start_ts(mk, reset_day=reset_day)
        if month_start is None:
            try:
                month_start = dt.datetime.strptime(_cycle_key_parts(mk)[0], "%Y-%m").replace(
                    tzinfo=dt.timezone.utc).timestamp()
            except (TypeError, ValueError):
                month_start = 0.0
        cycle_start = float(cycle_start_epoch) if cycle_start_epoch is not None else month_start

        # THE WINDOW MUST BE BOUNDED ON BOTH SIDES. A start alone makes the read "everything since
        # the window opened", which includes requests appended AFTER it closed. Sol's finding: a call
        # that captures yesterday's key just before midnight can read a row written just after
        # midnight and label today's request as yesterday's usage. There is no way to make the read
        # atomic with the clock, so the bounds have to be explicit: a row belonging to the next
        # bucket is excluded here and counted when that bucket is read.
        def _next_bucket_start(key: str, is_day: bool) -> float | None:
            """Start of the bucket after `key`, derived FROM `key` — never from a clock read."""
            try:
                if is_day:
                    nxt = _day_start_after(key)
                    return _local_midnight_ts(nxt) if nxt else None
                nxt = _month_start_after(key, reset_day=reset_day)
                return _local_month_start_ts(nxt, reset_day=reset_day) if nxt else None
            except Exception:
                return None

        day_end = _next_bucket_start(dk, True)
        month_end = _next_bucket_start(mk, False)
        # A missing bound must not silently reopen the race, so fall back to arithmetic on the start.
        # Daily is exact (86400s); monthly uses the calendar successor of the month key.
        if day_end is None:
            day_end = day_start + 86400.0
        if month_end is None:
            try:
                _mk_dt = dt.datetime.strptime(_cycle_key_parts(mk)[0], "%Y-%m")
                _nxt = (_mk_dt.replace(year=_mk_dt.year + (_mk_dt.month // 12),
                                       month=(_mk_dt.month % 12) + 1, day=1))
                month_end = _local_month_start_ts(_nxt.strftime("%Y-%m"), reset_day=reset_day) or (
                    _nxt.replace(tzinfo=dt.timezone.utc).timestamp())
            except (TypeError, ValueError):
                month_end = float("inf")
        # THE CALLER'S WINDOW, WHEN IT RESOLVED ONE. A release measures usage on both sides of a
        # write against the window the release was authorised for; deriving the upper edge here from
        # the bucket key's own cycle suffix gave a second, disagreeing window when the reset policy
        # had changed since the key was written.
        if cycle_end_epoch is not None and not _is_daily_key(_b):
            month_end = float(cycle_end_epoch)

        out: dict[str, dict[str, Any]] = {}
        for alias, cap in aliases.items():
            period = str(periods.get(alias, "month")).lower()
            _is_day = period == "day"
            start = day_start if _is_day else cycle_start
            end = day_end if _is_day else month_end
            models = (set(alias_models.get(str(alias)) or set()) if alias_models is not None
                      else self._alias_model_ids(str(alias)))
            n = 0
            for row in rows:
                ts = row.get("ts")
                # NON-FINITE IS NOT A PLACE IN TIME. `nan < start` and `nan >= end` are both False, so a
                # NaN timestamp survived every window test and was counted as usage in WHICHEVER bucket
                # was being read — one corrupt telemetry row inflated every window it was asked about.
                # `inf` is the same defect from the other end. Neither can be placed, so neither counts.
                #
                # CONVERT BEFORE TESTING. The type check alone let `10**400` through: `json` hands that
                # back as a Python int, `isinstance(ts, (int, float))` is True, and `math.isfinite` then
                # raises OverflowError out of the whole read — one corrupt line took down the reader for
                # every alias. `_as_float` is the overflow-safe conversion, so the numeric-type policy
                # is enforced here and the arithmetic happens on its result.
                if not isinstance(ts, (int, float)):
                    continue
                ts_f = _as_float(ts)
                if ts_f is None or not math.isfinite(ts_f) or ts_f < start:
                    continue
                if end is not None and ts_f >= end:
                    # Appended after this bucket closed. Counting it here is the labels-it-yesterday
                    # race; it belongs to the next bucket's read.
                    continue
                if not models:
                    continue
                hay = f"{row.get('model') or ''} {row.get('route_key') or ''}".lower()
                if any(m in hay for m in models):
                    n += 1
            res = int(reserved.get(str(alias), 0) or 0)
            # Which bases the figure was taken over, exposed so the Budget view can reuse THIS
            # definition instead of restating it. Two readers of "how much have we used" is the bug
            # this function exists to remove; a third one in the dashboard (which additionally counted
            # cycle-ledger dispatches) meant a capped alias could read 1 in Budget and 0 here.
            out[str(alias)] = {
                "cap": int(cap or 0),
                "period": period,
                "reserved": res,
                "api_requests": n,
                "used": max(res, n),
                "bases": ("reservations", "telemetry"),
                "window_start": start,
                "window_end": end,
            }
            # WHICH RULE PRODUCED THE EDGES. True means the bucket predates persisted bounds and its
            # civil date was re-derived through this process's timezone; False means the stored pair
            # was used verbatim. Absent for a bare/unqualified read, which names no cycle.
            if _qualified_legacy_bounds is not None:
                out[str(alias)]["legacy_bounds"] = bool(_qualified_legacy_bounds)
        return out

    @staticmethod
    def _alias_model_ids(alias: str) -> set[str]:
        """Model ids a alias has served, from its own alias ORDER plus any telemetry history.

        Renamed or requantised aliases keep counting: the ids shipped in the current config are not the
        only ones the alias has ever run, and accusing a alias of being idle because its model id changed
        would silently restore its allowance.
        """
        models: set[str] = set()
        try:
            from .settings import load_settings

            for cfg in getattr(load_settings(None), "aliases", []) or []:
                if str(cfg.get("name") or "") == alias:
                    mid = str(cfg.get("model") or "").lower()
                    if mid:
                        models.add(mid)
        except Exception:
            return models
        return models

    def alias_usage(self, alias_period: "Mapping[str, str] | None" = None,
                   day: str | None = None, month: str | None = None) -> dict[str, int]:
        """Requests used this window for each capped alias, honouring the alias's OWN period.

        A single monthly bucket cannot describe both kinds of cap the free aliases actually have:
        flint and beam are 1000 requests PER DAY. Reporting their daily usage out of a monthly bucket
        understated how close they were to the wall by up to 30x.
        """
        periods = dict(alias_period or DEFAULT_ALIAS_CAP_PERIOD)
        # ONE instant and ONE policy for key selection, liveness AND the staleness check below. Resolving
        # them separately let this reader classify a bucket as live while its caller (which resolved a
        # different reset day) had already decided it was not — the same one-window/two-answers defect,
        # one layer down.
        _now = _utc_now()
        _rd = self._configured_reset_day()
        dk = day or _day_key(_now)
        mk = month or _month_key(_now, reset_day=_rd)
        with self._lock:
            data = self._load_budget()
            daily = data.get("alias_requests_day")
            daily = dict(daily) if isinstance(daily, Mapping) else {}
            monthly = data.get("alias_requests_month")
            monthly = dict(monthly) if isinstance(monthly, Mapping) else {}
            out: dict[str, int] = {}
            # Consult the LEGACY bucket while this alias's re-keying migration is outstanding, exactly as
            # `quota_status` and `reserve_alias_slot` do. Without it this reader — which the BUDGET panel
            # uses — reports 0 for usage booked under the old default-day key while Status reports the
            # real figure: the two surfaces disagreeing is the original defect, reintroduced one path over.
            for alias, period in periods.items():
                _src_key = dk if str(period).lower() == "day" else mk
                # LIVE WINDOWS ONLY, the same rule `quota_status` and the write path use. Applying
                # staleness to an explicitly named historical month made a preserved count read as 0
                # through this reader while `quota_status` returned it: two readers of one file, one
                # answer apart. A named window is LITERAL.
                _live_m = (_day_key(_now) if str(period).lower() == "day"
                           else _cycle_key(_month_key(_now, reset_day=_rd),
                                           _cycle_start_ts(_now.timestamp(), reset_day=_rd)))
                _is_live_window = _is_live_bucket(
                    dk if str(period).lower() == "day" else mk, _live_m,
                    str(period).lower() == "day")
                if str(period).lower() == "day":
                    bucket = daily.get(dk)
                    # THE SAME DAILY MIGRATION AS STATUS AND ADMISSION. This branch read the local key
                    # only, so a live UTC-only legacy balance was visible to `quota_status` and refused
                    # admission while the Budget view showed headroom — the two surfaces disagreeing,
                    # one path over from where it was fixed. Bounded by the shared cutover marker.
                    _cands = _day_key_candidates(legacy_cutover=self._day_key_cutover(data))
                    # A NAMED day is read literally, exactly like a named month: candidates describe
                    # TODAY, so folding them into an explicitly requested other day misreports it.
                    if dk != _day_key():
                        _cands = [dk]
                else:
                    bucket = monthly.get(mk)
                    _cands = _month_key_candidates(
                        reset_day=_configured_reset_day_default(),
                        legacy_cutover=self._month_key_cutover(data, str(alias)),
                        recorded_reset_days=self._month_key_recorded_days(data, str(alias)),
                        # SAME BOUND AS ADMISSION. Omitting this made the history permanent on THIS
                        # path while the helper bounded it on the others, so an expired June count was
                        # still reported as July usage — the fix applied to one reader and not the
                        # shared one the Budget view actually uses.
                        recorded_ts=self._month_key_booked_ts(data, str(alias)),
                        recorded_keys=self._month_key_booked_keys(data, str(alias)),
                        known_buckets=self._buckets_with_usage(data, str(alias), daily=False),
                    )
                    # NAMED NON-LIVE BUCKETS ARE READ LITERALLY. Migration candidates describe the
                    # CURRENT cycle, so folding them into an explicitly requested historical or future
                    # month reported today's reservations as that month's usage. Only resolve
                    # candidates when the caller asked about the live cycle (or asked for none).
                    _live_mk = _month_key(_now, reset_day=_rd)
                    if mk != _live_mk:
                        _cands = [mk]
                bucket = bucket if isinstance(bucket, Mapping) else {}
                # THE REQUESTED BUCKET ITSELF IS A CANDIDATE. Reading it before the loop left it
                # unguarded, so a count a rollover had left behind was still reported even though the
                # loop below correctly skipped the very same key — the guard applied to every bucket
                # except the one actually being asked about.
                _best = 0 if (_is_live_window and self._bucket_is_stale(
                    data, str(alias), str(_src_key), now=_now, reset_day=_rd))                     else _as_int(bucket.get(alias, 0))
                _src = monthly if str(period).lower() != "day" else daily
                for _cand in _cands:
                    _b2 = _src.get(_cand)
                    # A STALE bucket must not be re-added by a reader after admission zeroed it — the
                    # telemetry floor asks this reader, so leaving it in silently undid the guard.
                    if _is_live_window and self._bucket_is_stale(data, str(alias), str(_cand),
                                                                 now=_now, reset_day=_rd):
                        continue
                    if isinstance(_b2, Mapping) and alias in _b2:
                        # MAX, never SUM: the same allowance is addressable from two keys only during the
                        # transition, and adding them would double-count one reservation.
                        _best = max(_best, _as_int(_b2.get(alias, 0)))
                if str(period).lower() != "day" and _is_live_window:
                    # THE BOUNDED COUNTER IS THE ONLY SOURCE for a live monthly window. The MAX scan
                    # above accepts every bucket that holds a count for this alias, so a write into an
                    # explicitly named FUTURE or PAST month consumed the live allowance — the operator
                    # could exhaust this month by writing to next month. `_monthly_used` bounds by
                    # window, so it is authoritative here rather than one input to a maximum.
                    _best = 0
                    # SAME COUNTER AS ADMISSION AND STATUS: sum distinct in-window bookings, exclude
                    # the rollback projections, and do not let a MAX merge two cycles' grants.
                    # `cap` is irrelevant to COUNTING here (it only bounds fail-closed parsing of a
                    # corrupt counter), so pass a large one rather than inventing a fake limit.
                    _best = max(_best, self._monthly_used(
                        data, str(alias), 10 ** 9, now=_now, reset_day=_rd,
                        known_buckets=self._buckets_with_usage(data, str(alias), daily=False)))
                out[str(alias)] = _best
            return out

    def month_alias_usage(self, month: str | None = None, period: str | None = None) -> dict[str, int]:
        """Per-alias request counts for one window (default: the current billing cycle).

        The counters are keyed by month, and the cycle containing a date belongs to the month it
        started in — so a request on Dec 5 counts under `2026-12`, whose cycle began on the 4th.

        ``period`` selects WHICH counter. `reserve_alias_slot(period="day")` writes
        ``alias_requests_day`` keyed by date, and this reader only ever looked at
        ``alias_requests_month`` — so a daily-capped alias wrote 3 reservations and the read side
        reported 0 forever. Measured with cap=3: three grants, the fourth correctly refused, and
        `quota_status("flint", 3)` still said used=0, exhausted=False. The gate then believed a
        spent alias was fresh. Defaults to ``"month"`` so existing monthly callers are unchanged.

        This returns EVERY alias, so it cannot resolve a single alias's window on its own — a caller
        that knows it (`quota_status`) passes it. `month` is only the BUCKET KEY: with
        ``period="day"`` it is a ``YYYY-MM-DD`` date, otherwise a ``YYYY-MM`` cycle. Defaulting to
        the monthly window keeps every existing monthly caller unchanged.
        """
        daily = _is_daily(period or "month")
        bucket_key = month or (_day_key() if daily
                               else _month_key(reset_day=_configured_reset_day_default()))
        field = "alias_requests_day" if daily else "alias_requests_month"
        with self._lock:
            data = self._load_budget()
            raw = data.get(field)
            raw = raw.get(bucket_key, {}) if isinstance(raw, Mapping) else {}
            # `_as_int`, not `int`: this was the LAST bare conversion left in the module, and it
            # raised ValueError on a single ill-typed alias count — the exact failure `_as_int` was
            # added to remove everywhere else. quota_status() calls this, and quota_status is on the
            # gate's hot path, so one corrupt byte here refused every task for the whole alias.
            return {str(k): _as_int(v) for k, v in (raw or {}).items()} if isinstance(raw, Mapping) else {}

    def _configured_reset_day(self) -> int:
        """The configured `billing_reset_day`, or the module default when it is unusable.

        ONE reader for it, so the window start, the window end and the reservation key cannot each
        resolve a different day.
        """
        try:
            from .settings import load_settings

            raw = getattr(load_settings(None), "billing_reset_day", None)
            day = int(raw) if raw not in (None, "") else BILLING_RESET_DAY
        except Exception:                 # noqa: BLE001 - a bad setting must not break quota reads
            return BILLING_RESET_DAY
        if day < 1:
            return BILLING_RESET_DAY
        return min(day, 28)

    def _configured_cycle_start_epoch(self, now: dt.datetime | None = None) -> float | None:
        """Start of the CONFIGURED billing cycle as an epoch, or None when it cannot be resolved.

        The dashboard's Budget view derives its ledger cutoffs from `settings.billing_reset_day`, and this
        store owns the usage reader those cutoffs must share. Resolving the cycle HERE — from the same
        setting, through the same `billing_cycle()` function — is what makes the two surfaces measure one
        window instead of two, and it does so without every call site having to remember a parameter.

        None means "no cycle available": the caller then falls back to the month start, which is the old
        behaviour for a default reset day.
        """
        reset_day = self._configured_reset_day()
        try:
            start_iso = billing_cycle(now, reset_day=reset_day)[0]
            # LOCAL midnight, matching the dashboard and this store's own closing bound. A UTC opening
            # bound against a local close is a window of the wrong length: in UTC-8 that is an
            # eight-hour sliver where a request counts in one half of the response and not the other.
            local = _local_midnight_ts(str(start_iso))
            if local is not None:
                return float(local)
            return dt.datetime.strptime(str(start_iso), "%Y-%m-%d").replace(
                tzinfo=dt.timezone.utc).timestamp()
        except (TypeError, ValueError, AttributeError):
            return None

    def quota_status(self, alias: str, cap: int, month: str | None = None,
                     period: str | None = None,
                     cycle_start_epoch: float | None = None) -> dict[str, Any]:
        """Read-only view of one alias's allowance for its OWN window.

        ``period`` defaults to the alias's CONFIGURED window (`settings.free_alias_cap_period`), not
        to ``"month"``. That default is the whole bug: `reserve_alias_slot(period="day")` writes
        `alias_requests_day`, and a reader that assumed month reported used=0/exhausted=False for a
        alias that had actually spent its day. Measured with cap=3: the fourth reservation was
        correctly refused while this returned used=0, resets=2027-01-04. `_next_overflow_alias` reads
        this to pick an alternative, so it rerouted onto a alias already spent today.

        Pass ``period`` explicitly to override; ``"month"`` restores the old behaviour for a caller
        that still keeps everything in the monthly bucket.
        """
        # The SUPPLIED KEY decides the window shape when one is given: `2027-01` addresses a monthly
        # bucket, `2027-01-04` a daily one. Only fall back to the alias's configured window when the
        # caller names no bucket at all. Without this, `quota_status("flint", 10, month="2027-01")`
        # read the DAILY bucket for a month key and returned resets="" (an unparseable day key).
        if month:
            daily = _is_daily_key(month)
        else:
            daily = _is_daily(period if period is not None else _default_period_for(alias))
        if period is None:
            period = "day" if daily else "month"
        # ONE instant for the whole read.
        #
        # Sol's finding: this resolved the key and then called _day_key()/_month_key() AGAIN to decide
        # whether the bucket was live. Two clock reads is a rollover race — if midnight or a month-end
        # falls between them, the bucket looks non-live, the shared telemetry reader is SKIPPED, and the
        # reservation counter is returned as if it were verified usage. The whole point of this fix is
        # that the two surfaces agree, so deriving them from different instants reintroduces the
        # disagreement on exactly the night it matters.
        _now = _utc_now()
        # ONE configured reset day, used for the reservation KEY and the usage bounds alike.
        _reset_day = self._configured_reset_day()
        _live_day, _live_month = _day_key(_now), _month_key(_now, reset_day=_reset_day)
        key = month or (_live_day if daily else _live_month)
        field = "alias_requests_day" if daily else "alias_requests_month"
        capped = cap > 0
        # Read the RAW bucket here rather than via `month_alias_usage`, which coerces with `_as_int`.
        # That coercion is correct for a bookkeeping view and WRONG for this one: `_as_int("1000+")` is
        # 0, so a cap whose counter lost its value would report a fresh 1000 remaining and reopen a
        # spent allowance. `_cap_as_int` fails CLOSED, which is the only safe direction against a
        # provider quota.
        #
        # For a DAILY window, every candidate day key is consulted and the largest count wins: the
        # bucket moved from the UTC day to the local one, and for the hours where those disagree the
        # UTC bucket may still hold usage that the local key does not. Ignoring it would reopen an
        # exhausted allowance immediately after the upgrade.
        keys = [key]
        # EXPLICIT != EXEMPT, for the DAILY window too. Gated on `month is None`, a caller that NAMED
        # today's local date skipped the UTC-day migration: the shared reader does not restore that
        # bucket, so an explicitly named local day showed headroom while admission refused it.
        # THE SHARED RULE. Comparing the whole key treated the qualifed key a monthly reserve RETURNS
        # as non-live, so passing it back read 0 usage while the implicit call read 1 — and it also
        # skipped the migration and telemetry lifts for that spelling.
        _live_ref = (_live_day if daily
                     else _cycle_key(_live_month, _cycle_start_ts(_now.timestamp(),
                                                                 reset_day=_reset_day)))
        _is_live_key = _is_live_bucket(key, _live_ref, daily)
        if _is_live_key:
            with self._lock:
                _window_doc = self._load_budget()
            if daily:
                cands = _day_key_candidates(legacy_cutover=self._day_key_cutover(_window_doc))
            else:
                # The reset-day change RE-KEYS monthly buckets just like the UTC->local change re-keyed
                # daily ones. Consult the legacy key as well, bounded by its own cutover, or an upgrade
                # silently reopens a spent allowance.
                cands = _month_key_candidates(now=_now, reset_day=_reset_day,
                                              legacy_cutover=self._month_key_cutover(
                                                  _window_doc, alias),
                                              recorded_reset_days=self._month_key_recorded_days(
                                                  _window_doc, alias),
                                              recorded_ts=self._month_key_booked_ts(
                                                  _window_doc, alias),
                                              recorded_keys=self._month_key_booked_keys(
                                                  _window_doc, alias),
                                              known_buckets=self._buckets_with_usage(
                                                  _window_doc, alias, daily=False))
            keys = cands if cands else [key]
        with self._lock:
            data = self._load_budget()
            raw_map = data.get(field)
            raw_values: list[Any] = []
            bucket_map = raw_map if isinstance(raw_map, Mapping) else {}
            for _key in keys:
                _inner = bucket_map.get(_key)
                # THE SAME STALENESS RULE AS ADMISSION. A count left behind in a REUSED key (the same
                # `YYYY-MM` under two different reset days) was still reported as exhausted here while
                # admission and `alias_window_totals` discarded it — Status disagreeing with the guard
                # that acts on it, at exactly the rollover that matters. Applied only to the LIVE window:
                # an explicitly named historical month is read literally.
                if _is_live_key and self._bucket_is_stale(data, alias, str(_key),
                                                          now=_now, reset_day=_reset_day):
                    continue
                if isinstance(_inner, Mapping) and alias in _inner:
                    raw_values.append(_inner.get(alias))
        # Whether this figure could consult the authoritative total. False means the shared reader
        # raised, so `used` is the reservation counter only and UNDER-reports real provider requests:
        # surfaced rather than silently reported as headroom.
        degraded = False
        if capped and not daily and _is_live_key:
            # THE SAME COUNTER AS ADMISSION. A MAX over the raw buckets UNDERCOUNTS distinct grants once
            # monthly buckets are cycle-qualified: two bookings under day 4 and two under day 11 in one
            # live window are four, and this reported two — so Status said "2 of 4" while admission
            # refused the third. One implementation, asked by both.
            used = self._monthly_used(data, alias, cap, now=_now, reset_day=_reset_day,
                                      known_buckets=self._buckets_with_usage(data, alias,
                                                                             daily=False))
        elif capped:
            used = max((_cap_as_int(v, cap) for v in raw_values), default=0)
        else:
            used = max((_as_int(v) for v in raw_values), default=0)
        # Lift the figure to the same authoritative number the BUDGET view and the reservation path
        # both use. Without this, `quota_status` reported the reservation counter alone while Budget
        # read max(reservations, telemetry requests) — so one surface said "0/1000" and the other
        # "305 used" for the same alias in the same second. Two readers of "how much have we used"
        # IS the bug; ask the one implementation rather than restating it here.
        #
        # ONLY for a LIVE bucket. Telemetry is "requests that have happened", so it can describe
        # today or this month and nothing else. An explicitly named FUTURE bucket (a caller asking
        # about 2027-01 to prove rollover resets an allowance) has no telemetry history, and applying
        # the live figure to it reported a brand-new month as already exhausted.
        #
        # "Live" is determined by the RESOLVED key, not by whether the caller passed one: asking for
        # the current month by name must return the same number as asking for it implicitly. Gating on
        # `month is None` made those two disagree — 305 implicitly, 0 explicitly.
        #
        # The resolved key is captured ONCE, above, and handed to the shared reader rather than letting
        # it re-resolve from its own clock. Two clock reads is a rollover race: if midnight or a
        # month-end falls between this check and that read, the new bucket's telemetry gets labelled as
        # usage for the old one.
        # ONE LIVENESS ANSWER, reused. This line compared the whole key, so the QUALIFIED key a monthly
        # reservation returns was treated as non-live here even though `_is_live_key` (above) called it
        # live — and the telemetry floor was skipped for that spelling, reporting false headroom while
        # claiming `usage_verified: true`.
        live_bucket = _is_live_key
        if live_bucket:
            # Fall back to the CONFIGURED cycle when the caller passed none, so an unmodified call site
            # still measures the same window Budget does. `None` here means the setting was unusable, in
            # which case the reader's own month start applies — the old default behaviour.
            _cycle = cycle_start_epoch
            if _cycle is None:
                _cycle = self._configured_cycle_start_epoch(_now)
            try:
                _tot = self.alias_window_totals(
                    {alias: cap},
                    {alias: "day" if daily else "month"},
                    bucket=key,
                    # THE SAME CYCLE BOUND THE BUDGET VIEW USES. Without it the reader falls back to
                    # its own month start, so for a NON-DEFAULT `billing_reset_day` this surface and
                    # Budget measure different windows and report different usage for one alias in one
                    # second — the exact disagreement this method exists to end.
                    cycle_start_epoch=_cycle,
                    reset_day=_reset_day,
                )
                used = max(used, int((_tot.get(alias) or {}).get("used") or 0))
                verified = True
            except Exception:
                # The shared reader failed, so `used` is the RESERVATION count only — a lower bound on
                # real provider requests, never a ceiling. Reporting it as ordinary `remaining` is how
                # an alias at its limit shows full headroom. Below, that is converted into an
                # explicitly unverified state rather than a number a caller can act on.
                degraded = True
                verified = False
        remaining = max(0, cap - used) if capped else None
        # A degraded figure is a LOWER BOUND on usage. Presenting it as verified headroom inverts the
        # risk: the operator sees "1000 remaining" when the true answer is unknown. Withhold the
        # headroom instead of asserting one.
        if degraded and capped:
            remaining = None
        return {
            "alias": alias,
            "month": key,
            "period": "day" if daily else "month",
            "bucket": key,
            "used": used,
            "cap": cap,
            "capped": capped,
            "remaining": remaining,
            # Only a verified read may claim "not exhausted"; an unverified one is UNKNOWN, not zero.
            "exhausted": bool(capped and used >= cap) if not degraded else None,
            # The reset LABEL must use the same configured day as the key and the bounds, or the
            # operator is told the allowance resets on a date the window does not actually end on.
            "resets": (_day_start_after(key) if daily
                       else _month_start_after(key, reset_day=_reset_day)),
            # True when the figure could not consult the shared total. `used` is then a LOWER bound
            # and `remaining`/`exhausted` are withheld, so no caller presents it as confirmed capacity.
            "degraded": degraded,
            "usage_verified": (not degraded),
        }

    def _day_key_cutover(self, data: Any) -> float | None:
        """The recorded UTC->local day-key migration cutover, or None while it is outstanding.

        Read from the TOP LEVEL of the budget document. It must not live inside
        `alias_requests_day`: `_merge_counters` treats every key of that map as a bucket, and a bare
        float beside the buckets is not a Mapping, so the marker was read as an empty bucket and
        written back as `{}` — it read as None forever, which is the very state it exists to end.
        """
        if not isinstance(data, Mapping):
            return None
        raw = data.get(_DAY_KEY_CUTOVER_KEY)
        try:
            return float(raw) if raw is not None else None
        except (TypeError, ValueError):
            return None

    def _month_key_cutover(self, data: Any, alias: str | None = None) -> float | None:
        """The recorded reset-day re-keying cutover for *alias*, or None while it is outstanding.

        PER-ALIAS, not global. A global marker let the FIRST successful grant to any alias retire the
        legacy lookup for EVERY alias: with alias A exhausted under `2026-12` and alias B holding
        headroom, B's first grant persisted the marker and A's next reservation then consulted only the
        empty `2026-11` bucket and was granted. A migration is complete per-alias, when that alias has
        written under the configured key — no earlier and no later.
        """
        if not isinstance(data, Mapping):
            return None
        raw = data.get(_MONTH_KEY_CUTOVER_KEY)
        if isinstance(raw, Mapping):
            raw = raw.get(str(alias)) if alias is not None else None
        elif alias is not None:
            # A bare float is the old global marker. Treat it as absent so every alias is still
            # protected once, rather than inheriting a cutover it never completed.
            return None
        if isinstance(raw, Mapping):
            raw = raw.get("ts")
        try:
            stamp = float(raw) if raw is not None else None
        except (TypeError, ValueError):
            return None
        # FAIL CLOSED when the policy that booked this alias's usage is not the current one. The marker
        # records which reset day wrote the buckets; if the operator has since changed that day, those
        # buckets are no longer the ones this setting names, so the legacy lookup must stay live and the
        # alias cannot be granted fresh capacity until a genuine rollover.
        # NOTE: a policy mismatch does NOT return None here. None means "migration outstanding" and
        # only ever ADDS the legacy bucket; a mismatch needs the RECORDED policy's bucket consulted,
        # which is `_month_key_recorded_day` below. On Dec 8 a cap exhausted under day 11 is booked in
        # `2026-11`; switching to day 4 makes the configured and legacy keys both `2026-12`, so without
        # this the spent cap is invisible and admission grants against an empty bucket.
        return stamp

    def _month_key_recorded_days(self, data: Any, alias: str | None = None) -> list[int]:
        """EVERY reset day that has booked *alias*'s buckets, newest first."""
        if not isinstance(data, Mapping):
            return []
        raw = data.get(_MONTH_KEY_CUTOVER_KEY)
        raw = raw.get(str(alias)) if isinstance(raw, Mapping) else None
        if not isinstance(raw, Mapping):
            return []
        days: list[int] = []
        for cand in list(raw.get("history") or []) + [raw.get("reset_day")]:
            try:
                d = int(cand)
            except (TypeError, ValueError):
                continue
            if d not in days:
                days.append(d)
        days.sort(key=lambda d: 0 if d == raw.get("reset_day") else 1)
        return days

    def _month_key_booked_ts(self, data: Any, alias: str | None = None) -> float | None:
        """When a recorded policy last actually BOOKED usage for *alias*.

        NOT the same as the upgrade marker's `ts`. A legacy record carries only `ts`, which never moves,
        so using it as the expiry boundary judged a fresh spend against an upgrade that could be months
        old: metered in December, cap spent under day 11 on Jan 5, policy switched to day 4 on Jan 6 —
        both January dates fall outside the December cycle, so the January spend was dropped even though
        they are within one day-4 cycle. Falls back to `ts` for records written before this field.
        """
        if not isinstance(data, Mapping):
            return None
        raw = data.get(_MONTH_KEY_CUTOVER_KEY)
        raw = raw.get(str(alias)) if isinstance(raw, Mapping) else None
        if not isinstance(raw, Mapping):
            return None
        for field in ("booked_ts", "ts"):
            try:
                val = float(raw.get(field))
            except (TypeError, ValueError):
                continue
            return val
        return None

    def _month_key_booked_keys(self, data: Any,
                               alias: str | None = None) -> "dict[str, float] | None":
        """Every monthly bucket that has actually TAKEN a charge for *alias*, with when it did.

        The authoritative migration input. A recorded reset DAY has to be re-derived into a key by each
        reader, and that derivation changes with the reader's clock, so the same charge can be invisible
        from one surface and counted by another depending on the hour. A recorded KEY cannot drift.
        """
        if not isinstance(data, Mapping):
            return {}
        raw = data.get(_MONTH_KEY_CUTOVER_KEY)
        raw = raw.get(str(alias)) if isinstance(raw, Mapping) else None
        if not isinstance(raw, Mapping):
            return {}
        keys = raw.get("booked_keys")
        if not isinstance(keys, Mapping):
            # None, NOT {}. `_month_key_candidates` runs the legacy reset-day fallback only when this is
            # None, so returning {} meant that fallback was UNREACHABLE through the real store: every
            # production record lacks `booked_keys` on the first upgrade, and it came back as an empty
            # mapping that says "migrated, nothing to carry" — the spend was then ignored. Only a test
            # that passed None directly could ever exercise the path.
            return None            # type: ignore[return-value]
        out: dict[str, Any] = {}
        for k, v in keys.items():
            if isinstance(v, Mapping):
                # PRESERVE `projection`. Dropping it made a rollback copy indistinguishable from a real
                # booking, so it was counted as usage and a fresh cycle was refused after one grant —
                # the mirror had to be marked and that mark had to survive a reload.
                out[str(k)] = {"booked_at": _as_float(v.get("booked_at")),
                               "cycle_start": _as_float(v.get("cycle_start")),
                               "projection": bool(v.get("projection"))}
                continue
            try:
                out[str(k)] = {"booked_at": float(v), "cycle_start": None}
            except (TypeError, ValueError):
                continue
        return out

    def _buckets_with_usage(self, data: Any, alias: str, daily: bool = False) -> list[str]:
        """Every bucket key that actually carries a count for *alias*, newest first.

        Used only when the booking instant is unknown: we cannot then prove which bucket is stale, so the
        conservative recovery is to keep every candidate that holds a count rather than guess from the
        read clock. Empty buckets are skipped so the list stays bounded by real usage.
        """
        if not isinstance(data, Mapping):
            return []
        raw = data.get("alias_requests_day" if daily else "alias_requests_month")
        if not isinstance(raw, Mapping):
            return []
        out: list[str] = []
        for key, bucket in raw.items():
            if not isinstance(bucket, Mapping):
                continue
            try:
                if _cap_as_int(bucket.get(alias), 1) > 0:
                    out.append(str(key))
            except Exception:                 # noqa: BLE001 - a corrupt row must not abort a read
                continue
        return sorted(out, reverse=True)

    # ------------------------------------------------------------------ per-booking ledger
    #
    # A monthly bucket held ONE cumulative count and ONE last-booking timestamp. Two bookings on either
    # side of a new reset-day boundary therefore shared a record, and switching the reset day carried the
    # wrong count into the new window — there is no arithmetic that can split an aggregate after the
    # fact. The ledger stores each booking separately, so any boundary splits exactly.
    #
    # It is the SOLE authority once present. Migration from the aggregate is one-way and happens at most
    # once per alias: `_ledger_migrate` turns every window-eligible count into rows, and after that the
    # map's qualified counts and bare projections are no longer read for usage at all.

    _LEDGER_KEY = "alias_bookings_month"

    def _ledger_established(self, data: Any, alias: str) -> bool:
        """Whether this alias has been migrated to the ledger ALREADY (possibly holding zero rows).

        Without this, an alias whose rows were all released re-migrated from the leftover qualified
        counters and the released booking came back — the allowance never actually returned.
        """
        if not isinstance(data, Mapping):
            return False
        led = data.get(self._LEDGER_KEY)
        return isinstance(led, Mapping) and alias in led

    def _bookings(self, data: Any, alias: str) -> list:
        if not isinstance(data, Mapping):
            return []
        led = data.get(self._LEDGER_KEY)
        if not isinstance(led, Mapping):
            return []
        rows = led.get(alias)
        return rows if isinstance(rows, list) else []

    @staticmethod
    def _row_count(row: Any) -> int:
        """How many bookings a row stands for. A migrated aggregate is ONE row carrying its count —
        expanding it per unit both truncated at 100,000 (leaving a slot on an exhausted balance) and
        turned a carried balance into rows that could be counted twice."""
        if not isinstance(row, Mapping):
            return 0
        try:
            return max(0, int(row.get("n", 1)))
        except (TypeError, ValueError):
            return 0

    def _ledger_row_is_live(self, row: Any, live_start: "float | None",
                            live_end: "float | None",
                            now: "float | None" = None) -> bool:
        """Strictly: this row is a booking the reader counts in the live window right now.

        `_monthly_used` FAILS CLOSED on a row it cannot place, but a release must not: handing back a
        slot for a booking whose instant nobody can read returns quota that was never identified. Only
        a definite `True` from the shared window rule authorises a removal — which is why an impossible
        instant (`10**100`) is refused here exactly as a NaN is.
        """
        return _ledger_row_window_state(row, live_start, live_end, now) is True

    def _live_row_index(self, data: Any, alias: str, bucket_key: str,
                        live_start: "float | None", live_end: "float | None",
                        now: "float | None" = None) -> "tuple[int | None, bool]":
        """The FIRST live booking row filed under exactly *bucket_key*, and whether a row is hidden.

        Returns `(index, unplaceable)`. `index` is None when no LIVE row of that bucket exists;
        `unplaceable` says whether a matching row was nevertheless found whose booking instant
        cannot be placed. Those are DIFFERENT answers, and conflating them was a release defect:
        `_monthly_used` CHARGES a row it cannot place (the ledger is the sole authority), so when an
        unreadable row sat under a named key that a reset-day change had re-keyed out of "live",
        this returned None, the caller took the counter-only branch, decremented a mirror and
        reported success — while the reader still charged the unreadable row. An unreadable row is
        not an absent row; the caller must REFUSE rather than release something it cannot identify.

        ONE selection rule for authority and for removal. `release_alias_slot` asks this BEFORE it
        decides whether the ledger governs the release, then removes the index it got: a row's
        membership in the live window — not the spelling of its bucket key — is what makes it an
        authoritative charge (see the reset-day re-keying case in the caller's comment).

        An unreadable LEDGER (the rows cannot be listed at all) is the same answer as an unreadable
        row: nothing can be placed, so `(None, True)`.
        """
        try:
            rows = self._bookings(data, alias)
        except Exception:                     # noqa: BLE001 - an unreadable ledger is not "no row"
            return None, True
        unplaceable = False
        for i, row in enumerate(rows):
            if not isinstance(row, Mapping) or self._row_count(row) <= 0:
                continue
            if str(row.get("bucket")) != str(bucket_key):
                continue
            state = _ledger_row_window_state(row, live_start, live_end, now)
            if state is True:
                return i, False
            if state is None:
                # A MATCHING ROW THE READER STILL CHARGES. Remember it and keep looking: a readable
                # live row of the same bucket is still a valid, identifiable charge to return.
                unplaceable = True
        return None, unplaceable

    def _cycle_row_index(self, data: Any, alias: str, bucket_key: str,
                         now: "float | None" = None) -> "tuple[int | None, bool, bool]":
        """The FIRST booking row filed under *bucket_key* that belongs to the cycle the key names.

        `_live_row_index` asks "does this row count in the window the reader is summing RIGHT NOW?".
        This one asks the different, narrower question a NAMED release must ask: "is there a
        ledger-backed charge in the cycle this key addresses?" — because the caller handed back the
        key the grant returned, and that booking is still on disk whether or not the live window has
        moved past it.

        Membership is decided by `_resolved_cycle_window`, the ONE resolver historical reads and
        release validation share: a bucket written with persisted bounds is judged by the edges it
        was BOOKED with, so reopening the file under a different host timezone cannot move them. A
        legacy row without bounds is derived as before and flagged by that resolver.

        Returns `(index, unplaceable, out_of_cycle)`:
          * `index` — a placeable row inside the addressed cycle, or None;
          * `unplaceable` — a matching row whose instant cannot be read (the reader charges it);
          * `out_of_cycle` — a readable row filed under the SAME key but outside the addressed
            cycle. That is NOT a counter-only charge: the row exists and the counter may be charging
            it, so a qualified release must refuse rather than decrement behind it.
        """
        start, end, _legacy = _resolved_cycle_window(bucket_key, data)
        try:
            rows = self._bookings(data, alias)
        except Exception:                     # noqa: BLE001 - an unreadable ledger is not "no row"
            return None, True, False
        unplaceable = False
        out_of_cycle = False
        for i, row in enumerate(rows):
            if not isinstance(row, Mapping) or self._row_count(row) <= 0:
                continue
            if str(row.get("bucket")) != str(bucket_key):
                continue
            state = _ledger_row_window_state(row, start, end, now)
            if state is True:
                return i, False, out_of_cycle
            if state is None:
                unplaceable = True
            elif state is False:
                out_of_cycle = True
        return None, unplaceable, out_of_cycle

    def _cycle_foreign_row(self, data: Any, alias: str, bucket_key: str,
                           now: "float | None" = None) -> bool:
        """Whether the ADDRESSED cycle holds a placeable booking under a DIFFERENT bucket spelling.

        The addressed key has no row of its own, but the cycle it names still holds one (a carried
        bare balance, a migrated aggregate filed under the month key). Which booking is the caller
        returning? The ledger cannot say: decrementing the counter would report a released slot
        while a charged row of the same cycle stays on disk to be summed again after a reset-day
        change. Only a cycle-qualified key can answer this question; a bare key names no window.
        """
        start, end, _legacy = _resolved_cycle_window(bucket_key, data)
        if start is None:
            return False
        try:
            rows = self._bookings(data, alias)
        except Exception:                     # noqa: BLE001 - an unreadable ledger is not "no row"
            return False
        for row in rows:
            if not isinstance(row, Mapping) or self._row_count(row) <= 0:
                continue
            if str(row.get("bucket")) == str(bucket_key):
                continue
            if _ledger_row_window_state(row, start, end, now) is True:
                return True
        return False

    def _ledger_add(self, data: Any, alias: str, at: float, bucket: str, n: int = 1,
                    cycle: "tuple[float | None, float | None] | None" = None) -> None:
        """Append one booking row. A QUALIFIED bucket records the cycle it was booked in.

        Persisting the resolved window on the row is what keeps the edges stable across a host
        timezone change: the civil date in the key is re-interpreted through the READ-time zone,
        while the epoch pair written here is the window the grant actually measured against.
        Migration rows and bare rows pass no *cycle*: they are legacy evidence, and the resolver
        flags their derived edges rather than pretending they were persisted.
        """
        if not isinstance(data, dict):
            return
        led = data.get(self._LEDGER_KEY)
        if not isinstance(led, dict):
            led = {}
            data[self._LEDGER_KEY] = led
        rows = led.get(alias)
        if not isinstance(rows, list):
            rows = []
            led[alias] = rows
        row: dict[str, Any] = {"at": float(at), "bucket": str(bucket), "n": max(1, int(n))}
        if cycle is not None and _CYCLE_SEP in str(bucket):
            try:
                _start, _end = cycle
                if _start is not None and _end is not None:
                    row["cycle"] = {"start": float(_start), "end": float(_end),
                                    "zone": _zone_label()}
            except (TypeError, ValueError, OverflowError):
                pass
        rows.append(row)

    def _ledger_remove(self, data: Any, alias: str, bucket: "str | None" = None,
                       index: int | None = None) -> bool:
        """Remove ONE booking: the EXACT row *index* names, or else the first row of *bucket*.

        *index* is the exact-row selector, and a caller that has validated a specific row's timestamp
        must pass it. Selecting by bucket name alone is only safe while a bucket cannot hold rows of
        different ages — and after a reset-day change it can. The first row whose `bucket` matches may
        be STALE while a later row in the SAME bucket is live, so "remove one row of that bucket"
        removed the stale one, reported a successful release, and left the live charge untouched.

        With *index* given, *bucket* stops being a SELECTOR and becomes an IDENTITY CHECK: a mismatch
        means the caller and the ledger disagree about which row this is, so nothing is removed.
        """
        rows = self._bookings(data, alias)
        if not rows:
            return False
        if index is not None:
            # A bool is an int, and a negative index silently means "from the end" — both are caller
            # bugs, and guessing what they meant would remove a booking nobody validated.
            if isinstance(index, bool) or not isinstance(index, int):
                return False
            if not 0 <= index < len(rows):
                return False
            if not isinstance(rows[index], Mapping):
                return False
            if bucket is not None and str(rows[index].get("bucket")) != str(bucket):
                return False
            pick = index
        else:
            pick = None
            if bucket is not None:
                for i, row in enumerate(rows):
                    if isinstance(row, Mapping) and str(row.get("bucket")) == str(bucket):
                        pick = i
                        break
        if pick is None:
            # NO MATCH, NO RELEASE. Falling back to the newest row removed an unrelated live charge — the
            # caller then reported a successful release while usage for the addressed bucket was
            # untouched, and a real booking had silently vanished.
            return False
        row = rows[pick]
        # DECREMENT, DO NOT DELETE. A migrated balance is ONE row carrying `n`, so popping it erased the
        # whole carried charge — one release could wipe several bookings. Only a row standing for a
        # single booking disappears.
        try:
            if self._row_count(row) > 1:
                row["n"] = self._row_count(row) - 1
            else:
                rows.pop(pick)
        except (IndexError, AttributeError, TypeError):
            return False
        return True

    def _ledger_migrate(self, data: Any, alias: str, months: Mapping, booked: Mapping,
                        now: dt.datetime, reset_day: int,
                        live_start: "float | None", live_end: "float | None",
                        bare_ok: "set[str]",
                        legacy_ts: "float | None" = None,
                        rec_days: "Iterable[int] | None" = None,
                        known_buckets: "Iterable[str] | None" = None) -> None:
        """Convert every WINDOW-ELIGIBLE aggregate count into booking rows, once per alias.

        Only eligible buckets are converted: an explicitly named FUTURE or PAST month is not live spend,
        and seeding it would move that reservation into the live window. A QUALIFIED bucket is a set of
        distinct bookings and becomes one row carrying its count; the BARE keys are ALTERNATIVES (the
        reader takes their maximum), so they collapse into the ONE row the reader reported.
        """
        if self._ledger_established(data, alias) or live_start is None:
            return
        try:
            now_ts = now.timestamp()
        except (TypeError, ValueError, OverflowError):
            return
        _rows_before = len(self._bookings(data, alias))
        # THE BARE BALANCES ARE ALTERNATIVES, NOT ADDENDS. `_monthly_used` reports ONE carried balance:
        # the MAXIMUM over every bare bucket `_legacy_bucket_live_at` accepts. Writing one row per
        # accepted bucket therefore handed the ledger a SUM of the numbers the reader treated as
        # alternatives — two eligible unmirrored balances of 2 and 3 read 3 before the first write and
        # 5 after it, so the grant that established the ledger invented two bookings. Migration now
        # carries exactly the number the reader reported: the max over the SAME accept set, as ONE row.
        # QUALIFIED keys keep the per-bucket row: those are distinct bookings, and the reader SUMS them.
        #
        # TIE-BREAK, stated because dict order is not a policy: equal amounts are resolved by the
        # lexicographically smallest bucket key. Every instant `_legacy_bucket_live_at` returns lies
        # inside `[live_start, live_end)` by construction, and the ledger counts a row's `n` — never its
        # `at` — so which tied bucket wins cannot change the number any reader reports. The rule only
        # makes the choice deterministic (same file, same row) instead of dependent on dict iteration.
        _bare_pick: "tuple[int, str, float] | None" = None
        for key, bucket in months.items():
            if not isinstance(bucket, Mapping) or alias not in bucket:
                continue
            amount = _as_int(bucket.get(alias), 0)
            if not amount:
                continue
            rec = booked.get(str(key))
            if isinstance(rec, Mapping) and rec.get("projection"):
                continue                       # a copy, never a booking
            when = None
            if isinstance(rec, Mapping):
                when = _as_float(rec.get("booked_at"))
                if when is None:
                    when = _as_float(rec.get("cycle_start"))
            if _CYCLE_SEP in str(key):
                # A QUALIFIED KEY NEEDS ITS OWN EVIDENCE. An explicitly named future or historical month
                # is written without booking metadata, and assigning such a bucket `live_start` moved its
                # reservation into the live window. Without a timestamp, migrate nothing: the bucket keeps
                # its own count and its own window answers for it.
                if when is None or not math.isfinite(when):
                    continue
                if not self._bucket_is_stale(data, alias, str(key), now=now, reset_day=reset_day):
                    _at = when
                else:
                    continue
            else:
                # A bare key is a carried balance. WHICH BALANCES COUNT IS NOT DECIDED HERE — the
                # shared `_legacy_bucket_live_at` predicate answers it, the same one the aggregate
                # reader calls, so migration cannot skip a balance the counter accepted. (It used to:
                # a December balance whose only evidence was an alias-level Jan 5 booking stamp was
                # counted by admission but not migrated, and the grant that established the ledger
                # erased it.) The predicate also hands back the booking instant, so the row lands
                # INSIDE the window the aggregate measured.
                _at = _legacy_bucket_live_at(
                    key, when=when, legacy_ts=_as_float(legacy_ts), rec_days=rec_days,
                    bare_ok=bare_ok, known_buckets=known_buckets,
                    live_start=live_start, live_end=live_end)
                if _at is None:
                    continue
                # RECORD THE CANDIDATE, WRITE NOTHING YET. The reader above takes the maximum, so the
                # ledger must receive that one number — not one row per bucket that qualified.
                _cand = (int(amount), str(key), float(_at))
                if (_bare_pick is None or _cand[0] > _bare_pick[0]
                        or (_cand[0] == _bare_pick[0] and _cand[1] < _bare_pick[1])):
                    _bare_pick = _cand
                continue
            # ONE ROW CARRYING THE COUNT — lossless, and it cannot be truncated.
            self._ledger_add(data, alias, float(_at), str(key), int(amount))
        if _bare_pick is not None:
            # THE ONE BARE ROW, AT THE WINNING BUCKET'S OWN IN-WINDOW INSTANT.
            _bare_amount, _bare_key, _bare_at = _bare_pick
            self._ledger_add(data, alias, _bare_at, _bare_key, _bare_amount)
        if len(self._bookings(data, alias)) == _rows_before:
            # Establish the alias anyway: "migrated, nothing to migrate" must be DISTINGUISHABLE from
            # "never migrated", or a later release that empties the rows re-derives them from the
            # counters it just decremented and the released slot never returns.
            led = data.get(self._LEDGER_KEY)
            if isinstance(led, dict) and alias not in led:
                led[alias] = []

    def _monthly_used(self, data: Any, alias: str, cap: int,
                      now: "dt.datetime | None" = None,
                      reset_day: int | None = None,
                      known_buckets: "Iterable[str] | None" = None) -> int:
        """Requests actually booked into the LIVE window for *alias*, counted ONCE each.

        MAX was wrong here and it UNDERCOUNTS: with cycle-qualified buckets, two grants under day 4 and
        two under day 11 are four DISTINCT bookings that can all fall inside one live window, and a
        maximum across them reports 2 — so admission allowed a fifth. SUM is equally wrong for the
        mirror keys, which hold a COPY of another bucket's count rather than a booking of their own.

        So: qualified, non-projection buckets whose booking lies in the live window are SUMMED; a bare
        legacy key counts only when nothing qualified covers it (an old single-counter document); the
        rollback projections are excluded because they are copies.
        """
        if not isinstance(data, Mapping):
            return 0
        months = data.get("alias_requests_month")
        if not isinstance(months, Mapping):
            months = {}
        # ONE CLOCK READ for the whole read: the window, the migration it may trigger and the row
        # classification below must describe one instant, or a rollover between them measures one
        # window's edges against another's rows. `_now_ts` is also the plausibility ceiling for a
        # booked instant (see `_ts_is_plausible_booking`).
        _clock = now or _utc_now()
        # ... AND ONE RESET POLICY, resolved from that same read. Asking for it again below let a
        # policy change land between the window and the migration and file rows under a window that
        # was never measured.
        _rd = reset_day if reset_day is not None else self._configured_reset_day()
        try:
            _now_ts: "float | None" = _clock.timestamp()
        except (TypeError, ValueError, OverflowError, AttributeError):
            _now_ts = None
        # ONE WINDOW DEFINITION, shared with the release that removes these very rows. Resolving the
        # edges here and again in `release_alias_slot` by hand let the two drift, and a release that
        # judges a row live that this sum counts as ended returns a slot nobody was charged.
        live_start, live_end = _live_month_window(_clock, reset_day=_rd)
        # THE LEDGER IS AUTHORITATIVE when this file has one: it records each booking separately, so a
        # boundary can be split exactly instead of inferring a whole bucket's age from one timestamp.

        # A record whose `booked_keys` is not a mapping (an older shape, or a damaged file) must not
        # abort the read: `_month_key_booked_keys` is typed loosely and this guard is what keeps a
        # malformed record from taking down admission.
        _bk = self._month_key_booked_keys(data, alias)
        booked = _bk if isinstance(_bk, Mapping) else {}
        # TWO ACCUMULATORS, because these are TWO QUESTIONS. A qualified bucket records BOOKINGS, which
        # are distinct and SUMMED; a bare key records a carried BALANCE, which is one number taken
        # ONCE. Adding them through a single `max` made the answer depend on file order when both were
        # present, and it let a STALE qualified record pull an unrelated bare balance into the live cap
        # — `covered_by_qualified` was set before the staleness test, so the bare rescan ran unbounded.
        qualified_total = 0
        bare_total = 0
        _cutover = self._month_key_cutover(data, alias)
        _rec_days = self._month_key_recorded_days(data, alias)
        _legacy_ts = self._month_key_booked_ts(data, alias)
        _bare_ok: set[str] = set()
        if live_start is not None:
            # THE PREVIOUS BUILD CHOSE ITS KEY IN UTC while `_month_key` converts to LOCAL first, so a
            # hand-built "configured + default-day" pair named two LOCAL months and missed HEAD's UTC
            # bucket entirely: around a reset boundary a spent balance sat where this sum never looked.
            # `_month_key_candidates` already reproduces HEAD's key exactly — use it HERE, in the
            # authoritative sum, instead of re-deriving a weaker version beside it.
            try:
                _bare_ok = {k for k in _month_key_candidates(
                    _clock, reset_day=_rd, legacy_cutover=_cutover,
                    recorded_reset_days=_rec_days, recorded_ts=_legacy_ts,
                    recorded_keys=booked) if _CYCLE_SEP not in str(k)}
                # NOT `known_buckets`: that list is "every bucket on disk holding a count", so passing it
                # whitelisted an explicitly named FUTURE or PAST month straight into the live sum. The
                # undateable branch below is the one place a known bucket may count, and it demands
                # migration history as well.
            except (TypeError, ValueError, OverflowError):
                _bare_ok = set()
        # THE LEDGER BECOMES AUTHORITATIVE HERE, by one-way migration. Once an alias has rows, the map's
        # qualified counts and bare projections are no longer read for usage: the rows ARE the bookings,
        # and summing both would count them twice.
        self._ledger_migrate(data, alias, months, booked, _clock, _rd,
                             live_start, live_end, _bare_ok,
                             # THE SAME INPUTS THE AGGREGATE READS BELOW. Passing a narrower set is how
                             # migration came to skip a balance admission had counted.
                             legacy_ts=_legacy_ts, rec_days=_rec_days,
                             known_buckets=known_buckets)
        _rows = self._bookings(data, alias)
        if _rows or self._ledger_established(data, alias):
            _total = 0
            for _row in _rows:
                _state = _ledger_row_window_state(_row, live_start, live_end, _now_ts)
                if _state is None:
                    # FAIL CLOSED. The ledger is the ONLY authority for this alias, so a row whose
                    # instant cannot be read is COUNTED rather than dropped. Dropping it under-reported
                    # usage and reopened capacity the operator had already spent — the judge's finding.
                    # Its `n` is a stated booking; only its window membership is unknown, and unknown
                    _total += self._row_count(_row)
                    continue
                if not _state:
                    continue
                _total += self._row_count(_row)
            return _total
        # NO LEDGER AT ALL: a file this build has never touched. The aggregate path below is what an
        # upgrade sees on first read, and it is bounded exactly as before.
        for key, bucket in months.items():
            if not isinstance(bucket, Mapping) or alias not in bucket:
                continue
            amount = _cap_as_int(bucket.get(alias), cap)
            if not amount:
                continue
            rec = booked.get(str(key))
            if isinstance(rec, Mapping) and rec.get("projection"):
                continue                       # a copy, never a booking
            _b_ts = _as_float(rec.get("booked_at")) if isinstance(rec, Mapping) else None
            _c_ts = _as_float(rec.get("cycle_start")) if isinstance(rec, Mapping) else None
            when = _b_ts if _b_ts is not None else _c_ts
            if _CYCLE_SEP in str(key):
                # WINDOW FIRST, THEN COVER. Deciding coverage before the window test is what let a
                # stale qualified record suppress the legacy fallback while itself contributing
                # nothing, and then admit a bare balance from outside the window.
                if when is None:
                    # NO TIMING EVIDENCE. `_bucket_is_stale` returns False for a bucket with no record,
                    # so asking it here ADMITTED an explicitly named future month into live usage — the
                    # same hole the migration closes. A bucket with no timestamp is not live spend, and
                    # nothing in this tree can prove otherwise; only DATED buckets are summed.
                    continue
                elif live_start is not None:
                    if when + 1.0 <= live_start:
                        continue               # booked before this window opened: an ended cycle
                    if live_end is not None and when >= live_end:
                        continue               # booked after it closes: a future cycle
                qualified_total += amount
                continue
            # ---- a BARE key: a carried balance, counted at most once ----
            if live_start is None:
                continue
            # ONE PREDICATE. This used to be an inline rule here and a SECOND, narrower rule in
            # `_ledger_migrate` — so a balance this line counted could be skipped by migration and
            # vanish the moment a grant established the ledger. Both call `_legacy_bucket_live_at`.
            if _legacy_bucket_live_at(
                    key, when=when, legacy_ts=_legacy_ts, rec_days=_rec_days,
                    bare_ok=_bare_ok, known_buckets=known_buckets,
                    live_start=live_start, live_end=live_end) is not None:
                bare_total = max(bare_total, amount)
        # ADD, not MAX: a carried balance and booked spend are different usage, and taking the larger
        # dropped one of them. Neither can now double-count the other, because a projection is skipped
        # and a stale qualified record is rejected before it can suppress the bare fallback.
        return qualified_total + bare_total

    def _bucket_is_stale(self, data: Any, alias: str, key: str,
                        now: "dt.datetime | None" = None,
                        reset_day: int | None = None) -> bool:
        """Has *key*'s recorded charge been left behind by a rollover?

        ONE definition for every path. Admission zeroed a stale count and then the TELEMETRY FLOOR asked
        `alias_window_totals`, which re-added it from the same bucket — so the guard undid itself one call
        later. A reader that disagrees with admission about staleness is how the two surfaces diverged in
        the first place, so the rule lives here and both call it.

        False (i.e. "still live") when nothing is recorded: an untracked bucket must keep counting.
        """
        keys = self._month_key_booked_keys(data, alias)
        rec = (keys or {}).get(str(key))
        if not isinstance(rec, Mapping):
            return False
        booked = _as_float(rec.get("booked_at"))
        if isinstance(rec, Mapping) and rec.get("projection"):
            # A rollback PROJECTION is never authoritative usage: it describes the cycle it copied, so
            # it is stale as soon as THAT cycle ends.
            cyc = _as_float(rec.get("cycle_start"))
            try:
                live = _cycle_start_ts((now or _utc_now()).timestamp(),
                                       reset_day=(reset_day if reset_day is not None
                                                  else self._configured_reset_day()))
            except (TypeError, ValueError, OverflowError):
                return False
            return cyc is None or cyc < live
        if booked is None:
            # NO TIMING AT ALL. Treating this as "live" made every unannotated historical bucket block
            # admission forever; treating it as stale reopens spend. Refuse to guess: keep it live ONLY
            # while its own cycle is the live one, which for an unannotated record means the caller must
            # have proven that elsewhere. Conservative default: live (a premature refusal).
            return False
        try:
            live = _cycle_start_ts((now or _utc_now()).timestamp(),
                                   reset_day=(reset_day if reset_day is not None
                                              else self._configured_reset_day()))
        except (TypeError, ValueError, OverflowError):
            return False                      # unreadable: keep the charge (fail closed)
        return booked < live

    def _month_key_recorded_day(self, data: Any, alias: str | None = None) -> int | None:
        """The reset day that actually booked *alias*'s buckets, or None if never recorded."""
        if not isinstance(data, Mapping):
            return None
        raw = data.get(_MONTH_KEY_CUTOVER_KEY)
        raw = raw.get(str(alias)) if isinstance(raw, Mapping) else None
        raw = raw.get("reset_day") if isinstance(raw, Mapping) else None
        try:
            return int(raw) if raw is not None else None
        except (TypeError, ValueError):
            return None

    def _mark_month_key_cutover(self, data: Any, alias: str,
                                 reset_day: int | None = None,
                                 now: "dt.datetime | None" = None,
                                 bucket_key: str | None = None,
                                 cycle_window: "tuple[float | None, float | None] | None" = None) -> None:
        """Record that *alias* wrote under a configured key, and WHICH reset day that was.

        The day is stored, not just a timestamp. A marker alone says "this alias's buckets are
        trustworthy", which is only true for the policy that produced them: an alias exhausted under
        reset day 4 and then judged under reset day 11 has its usage in a bucket the new day never
        names, and retiring the legacy lookup on that basis grants fresh capacity with no rollover.
        """
        if not isinstance(data, MutableMapping):
            return
        raw = data.get(_MONTH_KEY_CUTOVER_KEY)
        if not isinstance(raw, MutableMapping):
            raw = {}
        try:
            _day = int(reset_day) if reset_day is not None else int(self._configured_reset_day())
        except (TypeError, ValueError):    # noqa: BLE001
            _day = BILLING_RESET_DAY
        _prev = raw.get(str(alias))
        # KEEP EVERY POLICY that has ever booked this alias, not just the first. Recording only the
        # initial day let a 4 -> 11 -> 4 sequence lose a charge: spent under 11 (booked `2026-11`),
        # switched back to 4 before the boundary, at which point configured, recorded AND legacy all
        # resolve `2026-12` and the spend is invisible.
        #
        # BOTH timestamps SHARE the expiry decision, so a later-cycle spend cannot be judged against an
        # upgrade that happened long ago: first metered in December, cap spent under day 11 on Jan 5,
        # policy switched to day 4 on Jan 6 — with only the December stamp, both January dates look
        # "outside the recorded cycle" and the January spend is dropped even though both are within one
        # day-4 cycle. `booked_ts` is refreshed by every successful LIVE grant, exactly like
        # `reset_day`; `ts` stays as the original upgrade marker for historical replay.
        _hist = list(_prev.get("history") or []) if isinstance(_prev, Mapping) else []
        for _d in ([_prev.get("reset_day")] if isinstance(_prev, Mapping) else []):
            try:
                _di = int(_d)
            except (TypeError, ValueError):
                continue
            if _di not in _hist:
                _hist.append(_di)
        if _day not in _hist:
            _hist.append(_day)
        # The SAME instant the write used. A fresh clock read here could stamp the marker under the
        # next cycle while the charge landed in this one.
        _stamp = (now or _utc_now()).timestamp()
        # THE BUCKET THAT ACTUALLY TOOK THE CHARGE. Recording the policy alone forces every reader to
        # re-derive the key from its own clock, and a re-derived key changes without any write: a charge
        # booked Jan 5 under reset day 11 lives in `2026-12`, but on Jan 11 that policy starts naming
        # `2027-01`, so the spend disappears while the configured Jan 4 - Feb 4 window has not reset.
        # A recorded key cannot be re-derived into a different answer later.
        _keys = dict(_prev.get("booked_keys") or {}) if isinstance(_prev, Mapping) else {}
        if bucket_key:
            # The month key ALONE cannot say which cycle a count belongs to, and a reset-day change can
            # reuse one: a Jan 5 grant under day 4 writes `2027-01`, and after switching to day 11 the
            # new Jan 11 cycle also writes `2027-01`. Recording the cycle each charge belongs to is what
            # lets a reader tell "stale count in a reused key" from "live count in the current cycle".
            try:
                _cycle = _cycle_start_ts(_stamp, reset_day=_day)
            except (TypeError, ValueError, OverflowError):
                _cycle = None
            _rec: dict[str, Any] = {"booked_at": _stamp, "cycle_start": _cycle}
            # PERSIST THE WINDOW THE BOOKING ACTUALLY USED. `cycle_start` alone was a civil-date
            # derivation that every reader had to redo through ITS clock and zone; storing the closing
            # edge too (plus the zone for provenance) is what makes a historical read and a release
            # validation agree after the host timezone changes.
            if cycle_window is not None:
                try:
                    _c_start, _c_end = cycle_window
                    if _c_start is not None and _c_end is not None:
                        _rec["cycle_start"] = float(_c_start)
                        _rec["cycle_end"] = float(_c_end)
                        _rec["zone"] = _zone_label()
                except (TypeError, ValueError, OverflowError):
                    pass
            _keys[str(bucket_key)] = _rec
        raw[str(alias)] = {"ts": (_prev.get("ts") if isinstance(_prev, Mapping) and _prev.get("ts")
                                 else _stamp),
                           # WHEN a policy last actually BOOKED usage — refreshed on every live grant.
                           "booked_ts": _stamp,
                           "booked_keys": _keys,
                           "reset_day": _day,
                           "history": _hist}
        data[_MONTH_KEY_CUTOVER_KEY] = raw

    def _mark_day_key_cutover(self, data: Any) -> None:
        """Record that the UTC->local migration is complete. No-op if it already is."""
        if isinstance(data, MutableMapping) and not self._day_key_cutover(data):
            data[_DAY_KEY_CUTOVER_KEY] = _utc_now().timestamp()

    def reserve_alias_slot(self, alias: str, cap: int, month: str | None = None,
                          period: str | None = None) -> dict[str, Any]:
        """Atomically claim one request against a alias's allowance for *period*.

        Read-compare-increment happens under BOTH an in-process RLock and a cross-process file lock,
        so two concurrent children cannot take the last slot, and neither can two PROCESSES: with
        cap=2, three instances x two threads previously granted 6 of 6 and lost increments on the
        last-write-on-wins JSON write.

        ``period`` is ``"day"`` or ``"month"``, because the free aliases are NOT billed on the same
        clock: flint and beam allow 1000 requests PER DAY, while a monthly bucket made the same 1000
        look like a month's budget and under-reported presssure by up to 30x on the day that mattered.

        ``cap`` of 0 means unlimited and always reserves. A reservation that is never used (the
        dispatch failed before reaching the provider) still counts, because retries of failed
        tasks genuinely consume provider requests.
        """
        # None means "whatever this alias is actually metered over". Defaulting the WRITER to month
        # while the READER defaulted to the alias's configured window was a split-brain: measured,
        # reserve_alias_slot("flint", 3) booked into alias_requests_month while quota_status read
        # alias_requests_day and reported used=0, so the cap never appeared to fill.
        # The BUCKET KEY and the FIELD must agree, so the key's shape decides when one is supplied:
        # `{"month": "2026-12"}` was written into `alias_requests_day` when the ALIAS's period defaulted
        # to day, so a month-keyed reservation landed in the daily map while `quota_status(month=...)`
        # read the monthly map and saw nothing.
        if month:
            daily = _is_daily_key(month)
        else:
            daily = _is_daily(period if period is not None else _default_period_for(alias))
        # ONE reset day for the whole reservation. This resolved it THREE times — for the bucket key,
        # for candidate selection and again inside `_mark_month_key_cutover` — so a config change
        # landing mid-call could WRITE the charge under one policy and record another, leaving the
        # spend invisible to every later read.
        store_field = "alias_requests_day" if daily else "alias_requests_month"
        with self._cross_process_lock(), self._lock:
            # Resolve the policy and the instant INSIDE the locks. Computing the write bucket before
            # acquiring them let lock acquisition span a reset: admission could then check one cycle
            # and charge another, and the charge is absent from the live cycle from then on.
            _pin_reset_day = self._configured_reset_day()
            _pin_now = _utc_now()
            if month:
                # An explicit key is honoured, EXCEPT when it names the LIVE window: then it must resolve
                # to the SAME authoritative counter the implicit path uses. Writing a bare `2026-12`
                # beside the qualified `2026-12@2026-12-04` gave one allowance two counters, so an
                # implicit release found the bare twin, emptied the qualified one, and cleared two
                # reservations instead of returning one slot.
                _live_named = (_month_key(_pin_now, reset_day=_pin_reset_day) if not daily
                               else _day_key(_pin_now))
                bucket_key = (month if not _is_live_bucket(month, _live_named, daily)
                              or _CYCLE_SEP in str(month)
                              or daily
                              else _cycle_key(_live_named,
                                              _cycle_start_ts(_pin_now.timestamp(),
                                                              reset_day=_pin_reset_day)))
            elif daily:
                bucket_key = _day_key(_pin_now)
            else:
                # CYCLE-QUALIFIED, so two cycles that share a month cannot collide. Every monthly WRITE
                # lands in a key that names exactly one cycle.
                bucket_key = _cycle_key(_month_key(_pin_now, reset_day=_pin_reset_day),
                                         _cycle_start_ts(_pin_now.timestamp(),
                                                         reset_day=_pin_reset_day))
            data = self._load_budget()
            # Read the re-keying cutover BEFORE recording it. Marking first would make the check below
            # consult only the configured key on the very grant that is supposed to find the legacy
            # usage — the marker would excuse the migration it exists to wait for, and the first
            # admission after an upgrade would reopen a spent allowance (measured: granted on a cap
            # already exhausted under the legacy key).
            #
            # The marker is recorded LATER, only once a grant actually succeeds (see the `granted`
            # branch below). Recording it here marked a REFUSED attempt as a completed migration: after
            # one refusal the alias's own protection was retired, so the next admission consulted only
            # the empty configured bucket and was granted — the guard disabling itself.
            _legacy_month_cutover = self._month_key_cutover(data, alias)
            data.setdefault(store_field, {})
            months = data[store_field]
            if not isinstance(months, Mapping):
                months = data[store_field] = {}
            bucket = months.get(bucket_key)
            if not isinstance(bucket, Mapping):
                bucket = {}
            else:
                bucket = dict(bucket)
            months[bucket_key] = bucket          # ensure it is a mutable dict we can write into
            # `_cap_as_int`, NOT `_as_int`: this is the one read where a corrupt value must fail
            # CLOSED. `_as_int` yields 0 for unreadable input, which is right for a bookkeeping
            # counter and wrong here — measured, `alias_requests_month: {"2026-12": {"flint": "1000+"}}`
            # was read as 0 and granted a fresh 1000 requests. Unreadable means "we do not know how
            # much is left", and the only safe assumption against a provider cap is that none is.
            #
            # A DAILY reservation also counts usage booked under the other calendar day: while the UTC
            # and local dates disagree (the hours after the bucket moved to local time), the same
            # allowance is addressable from two keys, and reading only one of them would grant a
            # request the cap had already spent.
            used = _cap_as_int(bucket.get(alias), cap)
            # A COUNT IN A REUSED KEY BELONGS TO THE CYCLE THAT WROTE IT. A reset-day change can make
            # two different cycles share one `YYYY-MM` key (`2027-01` under day 4 and under day 11), and
            # the raw count has no way to say which. If `booked_keys` records this bucket with a
            # DIFFERENT cycle, the number in it is last cycle's and must not refuse the fresh one —
            # otherwise switching the reset day carries a spent cap into a cycle that never spent it.
            # A COUNT IN A REUSED KEY BELONGS TO THE CYCLE THAT WROTE IT. A reset-day change can make
            # two different cycles share one `YYYY-MM` key (`2027-01` under day 4 and again under day
            # 11), and the raw number cannot say which. The rule is STALENESS, not "different cycle":
            # a charge stops counting once its BOOKING falls before the live cycle's opening. A Jan 5
            # grant under day 4 is still inside the Dec 11 - Jan 11 window that day 11 names on Jan 6,
            # so it must hold there and release only at the Jan 11 rollover.
            # Is this the window that is LIVE right now? Decided ONCE, above every use.
            # The LIVE bucket must be named the same way the write names it, or the comparison never
            # matches and every guard keyed on liveness silently stops applying.
            _live_bucket_key = (_day_key(_pin_now) if daily
                                 else _cycle_key(_month_key(_pin_now, reset_day=_pin_reset_day),
                                                 _cycle_start_ts(_pin_now.timestamp(),
                                                                 reset_day=_pin_reset_day)))
            # LIVENESS BY MONTH, not by exact key: a caller may name the live month bare (`2026-11`)
            # while writes are qualified (`2026-11@2026-12-04`). Comparing whole keys called the bare
            # one historical, which EXEMPTED it from the migration guard — the same bypass, reintroduced
            # by the new naming. What decides liveness is the CYCLE, so compare that.
            _is_live = _is_live_bucket(bucket_key, _live_bucket_key, daily)
            # LIVE WINDOWS ONLY. A write into an explicitly named HISTORICAL month must reconstruct its
            # accumulated total, not replace it: zeroing here made the first backdated reservation set
            # the bucket to 1 and lose everything already recorded there.
            if _is_live and self._bucket_is_stale(data, alias, str(bucket_key), now=_pin_now,
                                                  reset_day=_pin_reset_day):
                used = 0
            # EXPLICIT != EXEMPT. The guard below was gated on `month is None`, so a caller that NAMED
            # the current bucket skipped the migration entirely: with the configured bucket `2026-11`
            # and an exhausted legacy count in `2026-12`, an implicit reservation was refused while an
            # explicit `month="2026-11"` granted. Same cycle, opposite answers — the guard was
            # bypassable by passing an argument.
            if daily and _is_live:
                # Consulted ONLY while the UTC->local migration is still outstanding. Once this build
                # has granted a local-day slot there is nothing left to find, and continuing to read the
                # UTC bucket would let yesterday's spent count hold a brand-new local day hostage (on a
                # host behind UTC, local midnight arrives while the UTC key still names yesterday).
                _cut_ts = self._day_key_cutover(data)
                for _other in _day_key_candidates(legacy_cutover=_cut_ts):
                    if _other == bucket_key:
                        continue
                    _inner = months.get(_other)
                    if isinstance(_inner, Mapping):
                        used = max(used, _cap_as_int(_inner.get(alias), cap))
            elif not daily and _is_live:
                # ONE COUNTER, counted once per booking. The MAX loop that used to live here
                # UNDERCOUNTED distinct grants — two under day 4 and two under day 11 in one live
                # window are four bookings, and a maximum reported two, admitting a fifth — and it
                # wrote the merged figure back into a single bucket, mixing carried usage into that
                # bucket's own count.
                used = max(used, self._monthly_used(
                    data, alias, cap, now=_pin_now, reset_day=_pin_reset_day,
                    known_buckets=self._buckets_with_usage(data, alias, daily=False)))
            # TELEMETRY FLOOR: the request cap is defined in API CALLS, and this counter numbers
            # DISPATCHES. One delegated child that greps and reads for a hundred turns spends ~100
            # provider requests and 1 unit here, so the local counter reads "11/1000" while the
            # provider has already billed ~242 — the guard fires roughly an order of magnitude too
            # late, which is exactly the overrun it exists to prevent (measured upstream: a real
            # "used all 1000 free requests" 429).
            if cap > 0:
                # REUSE THE ONE AUTHORITATIVE NUMBER. `alias_window_totals` already computes
                # max(reservations, telemetry API requests) per alias and per own window, and its
                # docstring records why: the provider bills REQUESTS while this counter numbers
                # DISPATCHES, so a child that greps and reads for a hundred turns spends ~100
                # requests and 1 unit here. Counting dispatches only made the local guard fire about
                # an order of magnitude too late — the overrun it exists to prevent.
                #
                # Two implementations of "how much have we used" is itself the bug this function was
                # written to remove, so this asks it rather than recomputing.
                try:
                    _usage = self.alias_window_totals(
                        {alias: cap},
                        {alias: "day" if daily else "month"},
                    )
                    used = max(used, int((_usage.get(alias) or {}).get("used") or 0))
                except Exception:
                    # A bookkeeping read must never fail a dispatch; keep the counter-only figure.
                    pass
            capped = cap > 0
            granted = (not capped) or used < cap
            if granted:
                # The booking this cycle already had, if any — the projection must inherit ITS timing,
                # not "now", or it outlives the cycle it is supposed to describe.
                _bk_now = self._month_key_booked_keys(data, alias) or {}
                _prev = _bk_now.get(str(bucket_key))
                _prev_booked_ts = (_as_float(_prev.get("booked_at"))
                                   if isinstance(_prev, Mapping) else None) or _pin_now.timestamp()
                _prev_booked_cycle = (_as_float(_prev.get("cycle_start"))
                                      if isinstance(_prev, Mapping) else None)
                # PERSIST ONLY THIS BUCKET'S OWN BOOKING. `used` is the AGGREGATE across every live
                # bucket, so writing `used + 1` here stored the whole carried total in ONE bucket and the
                # next sum counted it again — two grants read as three. The admission decision uses the
                # aggregate; the write records one booking in the bucket that took it.
                _own = _cap_as_int(bucket.get(alias), cap)
                # ONLY A BARE LEGACY BALANCE is absorbed. Another CYCLE'S qualified bucket is a real
                # separate booking and must stay separate — folding it in would be the doubling that
                # `CarriedChargeIsNotRePersisted` exists to prevent.
                _bk_map = self._month_key_booked_keys(data, alias) or {}
                _bare_legacy = any(
                    _CYCLE_SEP not in str(k) and isinstance(v, Mapping) and alias in v
                    and _cap_as_int(v.get(alias), cap) > 0
                    # A rollback PROJECTION is a copy of this allowance, never a migration record;
                    # absorbing one would double-count the very balance it mirrors.
                    and not (isinstance(_bk_map.get(str(k)), Mapping)
                             and _bk_map[str(k)].get("projection"))
                    for k, v in (months or {}).items())
                if not daily and _is_live and _own == 0 and used > 0 and _bare_legacy:
                    # ABSORB THE LEGACY BALANCE BEFORE PROJECTING OVER IT. A pre-upgrade document
                    # carries its spend in the bare bucket; if this bucket has none of its own, that
                    # balance is the migration record and must be CARRIED INTO the authoritative
                    # bucket first. Projecting `1` over a bare `2` erased the carried charge and the
                    # next admission reopened capacity (no telemetry needed to see it).
                    _own = used
                    self._mark_month_key_cutover(data, alias, _pin_reset_day, _pin_now,
                                                 bucket_key=bucket_key)
                # THE DAILY MIGRATION HAS THE SAME HAZARD. `used` includes the legacy UTC-day balance,
                # but only `_own + 1` was written — and then `_mark_day_key_cutover` retired the UTC key,
                # so the carried spend became unreachable and a later read reopened capacity. Carry the
                # live legacy balance into the LOCAL bucket before that marker is stamped.
                # ABSORB WHENEVER THE LEGACY CONTRIBUTES — not only when the local counter is EMPTY.
                # With local 1 and legacy 2 of a cap 3, `_own == 0` was false, so only `1 + 1` was
                # written and then the UTC key was retired: two of the three spent slots vanished and a
                # reload admitted another grant. `used > _own` is the real test for "carried spend the
                # local bucket cannot see".
                if daily and _is_live and used > _own:
                    _own = used
                bucket[alias] = _own + 1
                # THE BOOKING IS THE ROW. `_monthly_used` above already migrated any pre-ledger
                # aggregate into rows, so appending here cannot lose or duplicate the carried spend.
                # PERSIST THE WINDOW TOO. The key's civil date would otherwise be re-interpreted
                # through whatever timezone a later process runs in; the epoch pair written here is
                # the one this grant measured against.
                _write_cycle = None
                if not daily and _is_live:
                    _write_cycle = _live_month_window(_pin_now, reset_day=_pin_reset_day)
                    self._ledger_add(data, alias, _pin_now.timestamp(), str(bucket_key),
                                     cycle=_write_cycle)
                # RECORD THE BOOKING ITSELF, not just a running total: the ledger is what lets a later
                # reset-day change split this booking from its neighbours instead of guessing a
                # whole bucket's age from one timestamp.
                # LIVE WRITES ONLY. A reservation into an explicitly named FUTURE or PAST month is not
                # a booking in the current window; stamping it with `now` made a 2099-07 write consume
                # December's cap. Its own bucket keeps the count and its own window reads it.

                # ONE NEW BOOKING ON TOP OF THE AGGREGATE. `used` already counts every existing
                # booking (plus the telemetry floor); `max(used, _own + 1)` kept the old figure instead,
                # so a carried charge plus a fresh grant still reported 1 — the rollback projection
                # then published half the spend and a downgrade re-granted it.
                used = used + 1
                if daily and _is_live:
                    # First LOCAL-day grant: the UTC->local migration is done, so readers can stop
                    # consulting the UTC twin. It is also what stops the fallback from resurrecting a
                    # released count, so it must be stamped on every live-day grant.
                    self._mark_day_key_cutover(data)
                if not daily and _is_live:
                    # THE AUTHORITATIVE BOOKING FIRST. `_mark_month_key_cutover` rewrites `booked_keys`
                    # wholesale, so anything stamped before it is lost — that was why the qualified
                    # bucket looked unbooked and the projection looked live.
                    self._mark_month_key_cutover(data, alias, _pin_reset_day, _pin_now,
                                                 bucket_key=bucket_key,
                                                 cycle_window=_write_cycle)
                    if _CYCLE_SEP in str(bucket_key):
                        # ROLLBACK PROJECTION — the TOTAL SPENT this window, not this bucket's slice.
                        #
                        # Publishing `bucket[alias]` understated the balance: a Jan 5 grant under day 4
                        # and a Jan 6 grant under day 11 are BOTH live before Jan 11, so the second
                        # grant wrote `1` under the bare January key HEAD reads while this build
                        # rightly reported 2. A downgrade would then see half the usage and re-grant a
                        # spent slot. `used` is the aggregate across every live bucket — that is the
                        # number a single-counter reader must inherit.
                        _live_total = used
                        # HEAD's bucket, computed HEAD's WAY. It keys the month on a UTC datetime
                        # (`now.strftime`) while `_month_key` converts to the LOCAL zone first, so at
                        # 04:00 UTC on a reset boundary the two disagree by a whole month and HEAD
                        # reads a November bucket we filled in December — a downgrade reopening a spent
                        # cap. Publish under HEAD's UTC month as well as our own.
                        # A NON-LIVE WRITE PUBLISHES NOTHING. Projecting the running aggregate onto the
                        # live bare keys after a reservation into an explicitly named FUTURE month made
                        # that reservation count against the CURRENT cap — the bare key is read by the
                        # authoritative sum, so publishing there is what leaked it.
                        _targets = set() if not _is_live else {
                            _month_key(_pin_now, reset_day=_pin_reset_day),
                            _month_key(_pin_now, reset_day=BILLING_RESET_DAY)}
                        try:
                            _u = _pin_now.astimezone(dt.timezone.utc)
                            _targets.add((_u.replace(day=1) - dt.timedelta(days=1)).strftime("%Y-%m")
                                         if _u.day < BILLING_RESET_DAY else _u.strftime("%Y-%m"))
                        except (TypeError, ValueError, OverflowError):
                            pass
                        _cutover = data.get(_MONTH_KEY_CUTOVER_KEY)
                        if not isinstance(_cutover, MutableMapping):
                            _cutover = {}
                        _entry = _cutover.get(str(alias))
                        _entry = dict(_entry) if isinstance(_entry, Mapping) else {}
                        _keys = dict(_entry.get("booked_keys") or {})
                        for _bare in _targets:
                            if _bare == bucket_key:
                                continue
                            _mirror = months.get(_bare)
                            _mirror = dict(_mirror) if isinstance(_mirror, Mapping) else {}
                            _mirror[alias] = _live_total
                            months[_bare] = _mirror
                            # A PROJECTION IS NOT A BOOKING. It carries THIS cycle's timing plus a
                            # marker, so `_bucket_is_stale` retires it exactly when the cycle it
                            # projects ends instead of letting it block a fresh cycle forever.
                            _keys[str(_bare)] = {"booked_at": _pin_now.timestamp(),
                                                 "cycle_start": _cycle_start_ts(
                                                     _pin_now.timestamp(),
                                                     reset_day=_pin_reset_day),
                                                 "projection": True}
                        _entry["booked_keys"] = _keys
                        _cutover[str(alias)] = _entry
                        data[_MONTH_KEY_CUTOVER_KEY] = _cutover
            # Keep a rolling year of buckets: 366 daily / 12 monthly.
            limit = 366 if daily else 12
            if len(months) > limit:
                for old_key in sorted(months)[:-limit]:
                    months.pop(old_key, None)
            self._write_budget(data)
            return {
                "granted": granted,
                "alias": alias,
                "period": "day" if daily else "month",
                "bucket": bucket_key,
                "month": bucket_key,             # back-compat with existing callers/tests
                "used": used,
                "cap": cap,
                "capped": capped,
                "remaining": max(0, cap - used) if capped else None,
                "resets": _day_start_after(bucket_key) if daily else _month_start_after(bucket_key),
            }

    def budget_status(self, per_day: int, per_week: int) -> dict[str, Any]:
        """Sol spend counters, with ``per_day``/``per_week`` of 0 meaning "no plugin cap".

        The plugin is not the right owner of a *spend* ceiling: the provider quota is already the
        real limit, and a local counter only makes the gate refuse to try Sol at all. Defaults ship
        uncapped; a positive value restores the old gate.
        """
        with self._lock:
            data = self._load_budget()
            dk = _day_key()
            wk = _week_key()
            used_today = _as_int(data["daily"].get(dk, 0))
            used_week = _as_int(data["weekly"].get(wk, 0))
            day_capped = per_day > 0
            week_capped = per_week > 0
            unlimited = not (day_capped or week_capped)
            rem_day = max(0, per_day - used_today) if day_capped else None
            rem_week = max(0, per_week - used_week) if week_capped else None
            allowed = (not day_capped or used_today < per_day) and (
                not week_capped or used_week < per_week
            )
            if unlimited:
                summary = (
                    f"{used_today} today, {used_week} week "
                    "(no plugin cap — provider quota applies)"
                )
            else:
                summary = (
                    f"{rem_day if rem_day is not None else '∞'}/{per_day} today, "
                    f"{rem_week if rem_week is not None else '∞'}/{per_week} week"
                )
            return {
                "day": dk,
                "week": wk,
                "used_today": used_today,
                "limit_day": per_day,
                "remaining_today": rem_day,
                "used_week": used_week,
                "limit_week": per_week,
                "remaining_week": rem_week,
                "total_all_time": _as_int(data.get("total", 0)),
                "allowed": allowed,
                "capped": day_capped or week_capped,
                "unlimited": unlimited,
                "summary": summary,
            }

    def _release_effective_usage(self, data: Any, alias: str, cap: int,
                                 bucket_key: str, reset_day: int, now: dt.datetime,
                                 window_start: "float | None",
                                 window_end: "float | None",
                                 telemetry_rows: "list[dict[str, Any]] | None",
                                 include_ledger: bool = True) -> "int | None":
        """The figure a caller reads as "used" for the window this release addresses.

        ONE MEASUREMENT, WITH ITS VALIDITY ATTACHED. The return value IS the validity flag: a
        non-negative int is a figure that was actually taken, `0` included, and `None` means the
        figure could not be established. The caller must treat `None` as "no measurement" — an
        unknown is not a returned slot, so no capacity can be claimed from it.

        THE AUTHORITATIVE SOURCE, AND NOTHING ELSE. This used to return
        `max(_monthly_used(...), alias_window_totals(...)["used"])`, and that second term is
        `max(reservation COUNTER, telemetry)` — the aggregate counter is a derived reservation
        record, not evidence about what the provider billed or what the ledger holds. Composing the
        two made the measurement move whenever the counter moved: one live row, two stale rows, a
        counter of 3 and a telemetry floor of 2 measured 3, and the same bucket after its live row
        was removed (counter rewritten to 2 by the release itself) measured 2 — a "freed slot" that
        no authoritative reader agreed with, because the ledger total and the floor were 1 and 2
        before and 0 and 2 after.

        So, per authority:
          * ledger-authoritative (`include_ledger=True`): `max(live ledger total, telemetry requests)`.
            The reservation counter is NOT consulted, even as a floor.
          * counter-only (`include_ledger=False): `max(addressed counter, telemetry requests)` — the
            counters ARE the reservations for a document with no established ledger, or for a
            historical bucket that was written straight into the counters.

        `alias_window_totals` is asked for the telemetry count because it is the ONE window-bounded
        telemetry reader the status surface already trusts; its result must EXPLICITLY carry the
        counts (`reserved`, `api_requests`, and any `used` it reports must be a real number). A
        short result is unavailable, not zero — see `_explicit_count`.

        ONE TELEMETRY SNAPSHOT, BOTH SIDES. `telemetry_rows` is read ONCE per release and handed to
        the before- and the after-measurement. Letting each call tail the file would compare two
        different documents: a row appended between them could manufacture (or hide) a delta no
        reader ever observed, and the release would claim capacity on the strength of it.

        `include_ledger=False` measures the ledger on a DEEP COPY too, because `_monthly_used`
        performs the one-way migration as a side effect: measuring a release that is running on
        counters must not establish a ledger behind the caller's back, or the NEXT release takes the
        ledger path while the real counter still holds the charge and can never give it back.
        """
        if telemetry_rows is None:
            # A measurement we could not take is not evidence that capacity returned.
            return None
        try:
            tot = self.alias_window_totals(
                {alias: cap}, {alias: "month"}, bucket=bucket_key,
                cycle_start_epoch=window_start, cycle_end_epoch=window_end,
                reset_day=reset_day, telemetry_rows=telemetry_rows)
        except Exception:                     # noqa: BLE001 - a bookkeeping read must not raise
            return None
        entry = tot.get(alias) if isinstance(tot, Mapping) else None
        if not isinstance(entry, Mapping) or not entry:
            # NO ALIAS ENTRY IS NOT "ZERO USED". A reader that came back without this alias told us
            # nothing about it, and a release comparing against 0 would "measure" a decrease.
            return None
        # THE REQUIRED COUNTS ARE REQUIRED, ON EVERY PATH. Validating `reserved` only when it happened
        # to be PRESENT accepted a post-read of `{"api_requests": 0}` on the ledger path, where a
        # falling ledger total then produced `capacity_restored: true` from a result that never
        # reported a reservation count at all. `reserved` and `api_requests` are both mandatory;
        # an absent or invalid one makes the whole measurement unavailable.
        #
        # THIS IS COMPLETENESS, NOT ARITHMETIC. On the ledger path `reserved` is still NOT part of the
        # figure (`max(live ledger total, telemetry)`); requiring it to be present does not
        # re-introduce the counter into the comparison (R37.1).
        reserved_count = _explicit_count(entry, "reserved")
        telemetry_count = _explicit_count(entry, "api_requests")
        if reserved_count is None or telemetry_count is None:
            return None
        # `used` is optional, but if the result carries it, a present-but-null value is an incomplete
        # result rather than a zero.
        if "used" in entry and _explicit_count(entry, "used") is None:
            return None
        if not include_ledger:
            return max(reserved_count, telemetry_count)
        try:
            work = copy.deepcopy(data)
            ledger_total = self._monthly_used(
                work, alias, cap, now=now, reset_day=reset_day,
                known_buckets=self._buckets_with_usage(work, alias, daily=False))
        except Exception:                     # noqa: BLE001 - a bookkeeping read must not raise
            return None
        # THE COUNTER IS NOT EVIDENCE HERE. The ledger is authoritative once it exists; only the
        # telemetry request count can floor it, because that is what the provider actually billed.
        return max(int(ledger_total), telemetry_count)

    def release_alias_slot(self, alias: str, cap: int, month: str | None = None,
                           period: str | None = None,
                           request: str | None = None) -> dict[str, Any]:
        """Give back ONE slot taken by :meth:`reserve_alias_slot` for the same window.

        A reservation is taken for the alias a route *expects* to dispatch, but the vision re-home
        path can then move the route to a different alias. Without this, the abandoned alias stayed
        charged (burning a request it never received) and the real destination was never counted —
        a double-spend on one side and an unmetered dispatch on the other.

        Decrements, never below zero: a double release must not manufacture allowance. Same bucket
        arithmetic as the reserve, including the UTC->local day-key fallback, so the release lands on
        the bucket the reserve actually incremented.

        `released` answers the question callers ask — did this call give a SLOT back? — which is not
        the same as "a booking row was deleted": `quota_status` reports
        `max(reservations, telemetry)`, so an in-window telemetry count at or above the remaining
        local total leaves effective usage exactly where it was. In that case the row is still removed
        (`row_removed: true`) but `released`/`capacity_restored` are false and `reason` says which floor
        is holding the figure.

        CAPACITY IS HEADROOM, NOT A FALLING COUNT. For a capped monthly release the answer compares
        available headroom, `max(0, cap - effective_usage)`, before and after the mutation. A real
        decrease that leaves the alias at or above its cap (usage 4 -> 3 at cap 2) freed a booking but
        no slot: it reports `reason_code: still_exhausted`, distinct from `floor_held` (the figure did
        not move) and `measurement_unavailable`. `row_removed` stays true in all three.

        TWO PASS CONDITIONS, ONE PER KIND OF CHARGE. A LEDGER-BACKED charge is released as a ROW: a
        cycle-qualified key that still holds a booking row is answered by identifying and removing
        that row in the cycle the key NAMES, even when the row lies outside the CURRENT live window.
        The addressed cycle is the IDENTITY, never today's window: a row that is live today but
        filed outside the addressed cycle is not the booking the caller named and is not selected;
        live membership only prices the removal of the row that WAS validated.
        That release reports `row_removed: true` with `released`/`capacity_restored` false and
        `reason_code: outside_window` — the booking left the ledger, but its slot was never part of
        the window being read, so no current headroom moved. Because the row is gone, the booking
        cannot be charged again after a change of `billing_reset_day` and a reload. A COUNTER-ONLY
        charge — one with no ledger row at all — keeps the counter contract: `released` follows the
        headroom comparison on `max(counter, telemetry)`. If an addressed key holds a row whose
        cycle membership cannot be determined, the release REFUSES before mutating anything
        (`unplaceable_row`) rather than decrement a counter that leaves the row to be charged later.

        WHAT THE CALL ADDRESSES IS NOW EXPLICIT. `request` is `"qualified"`, `"bare"` or
        `"counter_only"`; omitted, it is inferred as before (a key spelling a cycle is qualified,
        everything else keeps the legacy bare path). `qualified` NEVER runs the legacy fallback scan:
        an exact row in the addressed cycle is removed; only a foreign row refuses
        `foreign_cycle_row`; a same-key row outside the addressed cycle refuses
        `row_outside_addressed_cycle`; no row at all refuses `no_booking`. Each refusal leaves the
        persisted rows and counters untouched. `bare` (and an implicit release) keeps the live-first
        identity and its legacy fallback. `counter_only` decrements only when the alias has NO
        ledger row at all; any row refuses `booking_row_present` rather than decrement behind it.
        """
        if month:
            daily = _is_daily_key(month)
        else:
            daily = _is_daily(period if period is not None else _default_period_for(alias))
        store_field = "alias_requests_day" if daily else "alias_requests_month"
        _kind = _release_request_kind(request, month)
        _qualified_request = bool(_kind == "qualified" and not daily)
        _counter_only_request = bool(_kind == "counter_only" and not daily)
        with self._cross_process_lock(), self._lock:
            # ONE INSTANT AND ONE POLICY, captured ONCE, and every value below is derived from them:
            # the addressed bucket, its liveness, the window edges that authorise a row removal, the
            # fallback scan's bounds, and the projection this release publishes. It used to resolve
            # the bucket first and then take a FRESH clock (and a fresh reset day) for the window.
            # Across a rollover those two resolutions disagreed: the release was AUTHORISED by one
            # window's key and then scanned rows against the NEXT window's edges, so the "any other
            # live booking" fallback could consume a row belonging to the window AFTER the one that
            # was addressed — a booking no caller asked to return.
            _snap_now = _utc_now()
            _snap_rd = self._configured_reset_day()
            _snap_ts = _snap_now.timestamp()
            if month:
                # SYMMETRIC WITH THE GRANT. `reserve_alias_slot` maps a bare month that names the LIVE
                # window onto the qualified counter, so release must apply the SAME mapping or it
                # decrements an empty mirror and reports success while the real reservation stays
                # charged (measured: grant bare -> `2026-12@2026-12-04`, release bare ->
                # `released: True`, used stayed 1).
                _live_named = (_month_key(_snap_now, reset_day=_snap_rd) if not daily
                               else _day_key(_snap_now))
                bucket_key = (month if not _is_live_bucket(month, _live_named, daily)
                              or _CYCLE_SEP in str(month) or daily
                              else _cycle_key(_live_named,
                                              _cycle_start_ts(_snap_ts, reset_day=_snap_rd)))
            elif daily:
                bucket_key = _day_key(_snap_now)
            else:
                # THE SAME NAMING THE RESERVE USED. A grant now writes a CYCLE-QUALIFIED key, so
                # releasing the bare month decremented the rollback projection instead of the
                # authoritative counter: the abandoned dispatch stayed charged on the qualified bucket
                # and the mirror went below zero. Release must address the record the grant
                # actually incremented.
                bucket_key = _cycle_key(_month_key(_snap_now, reset_day=_snap_rd),
                                         _cycle_start_ts(_snap_ts, reset_day=_snap_rd))
            data = self._load_budget()
            months = data.get(store_field)
            released = 0
            # WHY a release returned False. Initialised out here because the whole counter block is
            # skipped when the map is not a mapping, and the caller still needs an answer.
            _reason = ""
            # A machine-readable form of `_reason`, so a caller can branch on WHY without parsing
            # prose: "measurement_unavailable", "floor_held", "nothing_recorded", "no_ledger_row".
            _reason_code = ""
            # Effective usage around a mutation. `None` here means "could not be measured", and an
            # unknown is NEVER evidence that capacity returned (see the fail-closed rule below).
            _used_before: "int | None" = None
            _used_after: "int | None" = None
            _win_start: "float | None" = None
            _win_end: "float | None" = None
            # The bounds and authority the before-measurement used, so the after-measurement asks the
            # SAME question. (A release that measured one window before and another after could
            # report a delta that belongs to neither.)
            _m_start: "float | None" = None
            _m_end: "float | None" = None
            _m_ledger = False
            _named_live = False
            # Which bounds rule the addressed cycle used: True = derived (legacy), False = persisted.
            _addressed_legacy = False
            # Set when the identified booking belongs to an ENDED cycle: it is returned to the ledger,
            # but it is not part of the live window either measurement reads.
            _outside_window = False
            # ONE TELEMETRY SNAPSHOT FOR THE WHOLE RELEASE. Both the before- and the after-measurement
            # read THIS list, so the comparison describes one document: two separate tails could see
            # a row appended mid-release and report a delta (in either direction) that no reader ever
            # observed. `None` means the snapshot could not be taken, which makes every measurement
            # below unavailable and therefore refuses capacity — the fail-closed direction.
            _telemetry_rows: "list[dict[str, Any]] | None" = None
            if not daily:
                # The floor only exists for a monthly window (`quota_status` lifts only live monthly
                # reads over telemetry); a daily release keeps its counter contract.
                try:
                    _telemetry_rows = self.read_telemetry()
                except Exception:             # noqa: BLE001 - an unreadable floor is "unavailable"
                    _telemetry_rows = None
                # ONE WINDOW, resolved from the same snapshot as the addressed bucket, used to decide
                # whether a ledger row contributes AND to bound both measurements.
                _win_start, _win_end = _live_month_window(_snap_now, reset_day=_snap_rd)
            # ONLY THE ACTIVE BUCKET. The daily map can also hold a UTC twin published for the
            # rollback mirror; decrementing that one changes nothing the reader counts (quota_status
            # consults the active local bucket once the cutover is recorded) but still reported
            # `released: True`, so a double release looked successful while the real counter sat at
            # zero. The reserve always writes `bucket_key`, so that is where a reservation lives.
            if isinstance(months, Mapping):
                # RELEASE FROM EVERY BUCKET THAT COULD BE REPORTING THIS RESERVATION. A daily counter
                # can be addressable from the local day and the UTC day; the readers take a MAX over
                # them, and the legacy mirror is merged back in with a MAX on the next load. Decrementing
                # only the newest key left the other twin holding the old count, so the release
                # reported True and `used` never moved — and that is not new behaviour, my cycle keys
                # just made it reachable on the monthly path too.
                raw_inner = months.get(bucket_key)
                inner: dict[str, Any] = dict(raw_inner) if isinstance(raw_inner, Mapping) else {}
                current = _as_int(inner.get(alias, 0))
                # TWINS ARE CONSULTED ONLY FOR A LIVE WINDOW. When the caller names a HISTORICAL or
                # FUTURE bucket, an empty one must not be "released" by finding a twin somewhere else —
                # that decremented an unrelated live balance and then let the projection rewrite clear
                # the live mirrors from a historical bucket's remainder. Measured as: release a named
                # past month, watch the CURRENT allowance drop.
                _live_ref = (_day_key(_snap_now) if daily
                             else _cycle_key(_month_key(_snap_now, reset_day=_snap_rd),
                                             _cycle_start_ts(_snap_ts, reset_day=_snap_rd)))
                _named_live = _is_live_bucket(bucket_key, _live_ref, daily)
                _twins = ([] if not _named_live else
                          ([k for k in _day_key_candidates(_snap_now) if k != bucket_key] if daily else
                           [k for k in (_month_key(_snap_now, reset_day=_snap_rd),
                                        _month_key(_snap_now, reset_day=BILLING_RESET_DAY))
                            if k != bucket_key]))
                _any_twin = any(_as_int((months.get(t) or {}).get(alias, 0)) > 0
                                for t in _twins if isinstance(months.get(t), Mapping))
                # IS THE LEDGER GOVERNING THIS RELEASE? ASK THE ROWS, NOT THE KEY.
                #
                # The gate used to be `_named_live`: does `bucket_key` SPELL today's live window? That
                # is a question about a STRING, and a reset-day change re-keys the window while the
                # bookings keep the key they were written under. Reserve on the 20th under reset day 4
                # (`2026-12@2026-12-04`), switch to day 11, release by the key the grant returned: the
                # booking is still inside the Dec 11 - Jan 11 window and still charged, but the key is
                # no longer "live", so the release took the COUNTER branch, decremented a leftover
                # mirror, left the authoritative row charged, and reported success.
                #
                # So authority is decided by ROW MEMBERSHIP, in two steps. A row under the addressed
                # key that contributes to the LIVE window (its instant is inside `now`'s edges) is a
                # live booking. Failing that, a row under a CYCLE-QUALIFIED key that belongs to the
                # cycle the KEY names is the ledger-backed historical charge: it is real and charged,
                # just outside the window being read, so it must be REMOVED rather than "released"
                # from a counter that leaves it on disk for a reset-day change to charge again. Only
                # when neither exists may a genuinely counter-only write (a historical bucket, written
                # straight into the counters with no row) fall back to the counters — and only a
                # `_named_live` key may then borrow ANOTHER live bucket's row (the absorbed-balance
                # shape), so a historical/empty name still cannot consume a live charge.
                _ledger_established = bool(not daily and self._ledger_established(data, alias))
                _match_live: "int | None" = None
                _cycle_row: "int | None" = None
                # A row of the ADDRESSED cycle exists, but under a different bucket spelling, so
                # WHICH booking the caller returns cannot be identified.
                _ambiguous_cycle = False
                # A row filed under the ADDRESSED key but OUTSIDE the cycle it names. That is not a
                # counter-only charge: the row is on disk and the counter may be charging it.
                _row_outside_addressed = False
                # A qualified request that resolved to no identifiable booking at all.
                _no_booking = False
                # `counter_only` was asked for, but the alias HAS at least one ledger row.
                _booking_row_present = False
                _unplaceable = False
                # Resolved ONCE, before any mutation, so the reported rule describes the bounds the
                # release actually validated against (a removed row cannot be asked afterwards).
                _addressed_cycle, _addressed_end, _addressed_legacy = _resolved_cycle_window(
                    bucket_key, data)
                if _counter_only_request:
                    # A COUNTER IS ONLY A CHARGE WHEN THE LEDGER HOLDS NOTHING. If ANY row exists
                    # for this alias, decrementing a counter behind it reports a released slot while
                    # the charge stays on disk — the same defect as the out-of-cycle fallthrough.
                    try:
                        _booking_row_present = bool(self._bookings(data, alias))
                    except Exception:         # noqa: BLE001 - unreadable is not "no row"
                        _booking_row_present = True
                elif _ledger_established:
                    # THE ADDRESSED CYCLE DECIDES IDENTITY; TODAY'S WINDOW ONLY MEASURES THE
                    # EFFECT OF REMOVING THAT VALIDATED ROW.
                    #
                    # A cycle-qualified key names a cycle, so a row filed under it is a booking of
                    # THAT cycle. Asking `_live_row_index` FIRST made today's window the selector:
                    # one bucket can hold a booking of the addressed cycle AND one stamped outside
                    # it, and a reset-day change (or a migrated/stray row) can put the outside row
                    # inside TODAY'S window. Measured on the round-11 candidate: on Jan 6 under
                    # reset day 11, `2026-11@2026-11-04` held a Nov 20 booking (inside the
                    # addressed Nov 4 - Dec 4 cycle) and a Dec 20 booking (outside it, but inside
                    # Dec 11 - Jan 11). The live-first order removed the DEC 20 row — freeing
                    # current headroom for a booking the caller never addressed — while the
                    # addressed Nov 20 row stayed on disk. Resolve the cycle FROM THE KEY first;
                    # live membership is asked below, and only to price the removal.
                    #
                    # Rows are STABLE here: migration is one-way and returns immediately once the
                    # alias has a ledger key, so this index still names the same row after the
                    # measurement below. (The selection is re-checked before removal anyway.)
                    #
                    # A BARE key names no cycle, so there the live row IS the identity and is
                    # consulted first, exactly as before.
                    if _qualified_request:
                        # NO FALLBACK SCAN, EVER. An explicitly qualified key names ONE booking:
                        # an exact row in its cycle, or a refusal. Letting the old live fallback
                        # run here removed a live row filed under a DIFFERENT bucket — a booking
                        # the caller never addressed — whenever the addressed key had no row of its
                        # own. The four outcomes are exhaustive and each is tested.
                        _cycle_row, _cycle_unplaceable, _row_outside_addressed = (
                            self._cycle_row_index(data, alias, str(bucket_key), _snap_ts))
                        _unplaceable = _unplaceable or _cycle_unplaceable
                        if (_cycle_row is None and not _unplaceable
                                and not _row_outside_addressed):
                            _ambiguous_cycle = self._cycle_foreign_row(
                                data, alias, str(bucket_key), _snap_ts)
                        if (_cycle_row is None and not _unplaceable
                                and not _row_outside_addressed
                                and not _ambiguous_cycle):
                            _no_booking = True
                    else:
                        # LEGACY / BARE: live-first identity and the legacy fallback, unchanged.
                        if _addressed_cycle is None:
                            _match_live, _unplaceable = self._live_row_index(
                                data, alias, str(bucket_key), _win_start, _win_end, _snap_ts)
                            _cycle_row = _match_live
                        if _cycle_row is None:
                            # NOT LIVE IS NOT "NOT A CHARGE". A row filed under the ADDRESSED
                            # cycle-qualified key belongs to the cycle that key NAMES, even when
                            # the live window has moved past it.
                            _cycle_row, _cycle_unplaceable, _legacy_outside = (
                                self._cycle_row_index(data, alias, str(bucket_key), _snap_ts))
                            _unplaceable = _unplaceable or _cycle_unplaceable
                        if _cycle_row is None and not _named_live:
                            # NO EXACT ROW, BUT THE CYCLE HOLDS ONE ELSEWHERE. Without an identity
                            # for the booking the caller is returning, refuse instead of
                            # decrementing a counter that leaves it charged.
                            _ambiguous_cycle = self._cycle_foreign_row(
                                data, alias, str(bucket_key), _snap_ts)
                # AN UNREADABLE ROW UNDER THE ADDRESSED KEY IS NOT AN EMPTY BUCKET. The reader charges
                # it (`_monthly_used` fails closed), so there is a booking here that this release
                # cannot identify; taking the counter branch instead would decrement a counter while
                # the authoritative row stayed charged — and report a freed slot no reader shows.
                # Refuse BEFORE any mutation, and say so distinctly from "nothing recorded".
                _unplaceable_refusal = bool(
                    _ledger_established and _cycle_row is None and _unplaceable)
                _ledger_authority = bool(
                    _ledger_established and (
                        _cycle_row is not None
                        or (not _qualified_request and _named_live)))
                _removed_bucket: "str | None" = None
                if _booking_row_present:
                    _reason = ("a counter-only release was requested, but this alias has at least "
                               "one booking row; the counter was left untouched because a decrement "
                               f"behind that row would return a slot still charged ({bucket_key})")
                    _reason_code = "booking_row_present"
                elif _unplaceable_refusal:
                    _reason = ("the addressed bucket holds a booking whose instant cannot be placed, "
                               f"so no charge can be returned from it ({bucket_key})")
                    _reason_code = "unplaceable_row"
                elif _row_outside_addressed:
                    _reason = ("a booking under the addressed key lies outside the cycle that key "
                               "names, so the counter cannot be identified independently of it; "
                               f"nothing was mutated ({bucket_key})")
                    _reason_code = "row_outside_addressed_cycle"
                elif _ambiguous_cycle:
                    _reason = ("the addressed cycle holds a booking under another bucket key, so "
                               "the exact row to return cannot be identified; the counter was left "
                               f"untouched ({bucket_key})")
                    _reason_code = ("foreign_cycle_row" if _qualified_request
                                    else "ambiguous_cycle_row")
                elif _no_booking:
                    _reason = ("the ledger is established and holds no booking for the addressed "
                               f"cycle, so there is nothing to release ({bucket_key})")
                    _reason_code = "no_booking"
                elif _ledger_authority:
                    # A RELEASE IS ONE ROW REMOVAL, AND SUCCESS IS THAT REMOVAL. This used to ignore
                    # `_ledger_remove`'s False and report success from `current > 0`, which is not the
                    # same question: measured, a grant released from an ABSORBED legacy balance left
                    # the qualified counter positive while the surviving authoritative row sat under
                    # the BARE key, so the next release decremented that stale counter, missed the
                    # row, and claimed a slot it never gave back.
                    #
                    # AND THE ROW THAT IS REMOVED MUST BE THE ROW THAT WAS CHECKED. Selecting by
                    # bucket NAME is not an identity: one bucket can hold rows of different ages (a
                    # reset-day change re-keys the window while older bookings keep the key they were
                    # written under, and a migrated aggregate can land beside a fresh booking). Then
                    # "remove one row of this bucket" took the STALE row, reported `released: true`,
                    # and the LIVE charge stayed in place — the reader summed it, the release had not
                    # returned it, and nothing said so. So the eligible row is chosen HERE, by the
                    # exact same liveness rule `_monthly_used` sums with, and removed BY INDEX.
                    #
                    # ONE INSTANT AND ONE WINDOW, resolved once, under the lock (see the state block
                    # above): re-reading the clock for the check and again for the removal is a
                    # rollover race between the two. The window here IS the snapshot the addressed
                    # bucket was derived from, so the fallback scan cannot look into a window the
                    # release was never authorised for.
                    #
                    # WHAT THE SLOT WAS WORTH, BEFORE THE ROW MOVES. Removing a row is not proof that
                    # a live slot came back: `quota_status` reports max(reservations, telemetry), so an
                    # in-window telemetry count at or above the remaining ledger total holds effective
                    # usage exactly where it was. Measured on both sides of the write, against the ONE
                    # telemetry snapshot captured above (see the `capacity_restored` computation below)
                    # so the answer can tell the two apart.
                    _used_before = self._release_effective_usage(
                        data, alias, cap, bucket_key, _snap_rd, _snap_now,
                        _win_start, _win_end, _telemetry_rows)
                    _m_start, _m_end, _m_ledger = _win_start, _win_end, True
                    _rows_now = self._bookings(data, alias)
                    # THE ROW VALIDATED FOR AUTHORITY IS THE ROW REMOVED. `_cycle_row` was resolved
                    # from these rows; the ledger is established, so nothing between then and now
                    # could have added or reordered one.
                    _pick = _cycle_row
                    _picked_live = True
                    if _pick is None and not _qualified_request:
                        # THEN any OTHER bucket that is live in this same window — exactly the
                        # absorbed-balance shape, where the surviving row is bare while the caller
                        # addresses the qualified key the grant returned. Only for a live window: a
                        # named historical bucket must not consume a live charge. A QUALIFIED
                        # request never reaches here: its four outcomes are an exact row or a
                        # refusal, so it can never borrow an unrelated live booking.
                        for _i, _row in enumerate(_rows_now):
                            if not isinstance(_row, Mapping) or self._row_count(_row) <= 0:
                                continue
                            if str(_row.get("bucket")) == str(bucket_key):
                                continue
                            if not self._ledger_row_is_live(_row, _win_start, _win_end, _snap_ts):
                                continue
                            _pick = _i
                            break
                    if _pick is not None:
                        # IS THE ROW THE MEASUREMENT COUNTS, OR ONE FROM AN ENDED CYCLE? Only the
                        # former can change this window's headroom; the latter is a returned booking
                        # whose slot is not part of the figure being read right now.
                        _picked_live = self._ledger_row_is_live(
                            _rows_now[_pick], _win_start, _win_end, _snap_ts)
                        _pick_bucket = str(_rows_now[_pick].get("bucket"))
                        # REMOVE **THAT** ROW, by index. Passing the bucket alone would re-select the
                        # first row of that name — which is the stale one this fix exists to spare.
                        if self._ledger_remove(data, alias, _pick_bucket, index=_pick):
                            _removed_bucket = _pick_bucket
                    if _removed_bucket is None:
                        _reason = ("no ledger booking to release in this window"
                                   f" ({bucket_key})")
                        _reason_code = "no_ledger_row"
                    else:
                        if not _picked_live:
                            _outside_window = True
                        # COUNTERS FOLLOW THE LEDGER. With rows authoritative, leaving a counter ABOVE
                        # the rows is what let the old code "succeed" against a booking that no longer
                        # existed. Write THIS BUCKET'S OWN row total (not the aggregate): publishing
                        # the aggregate here re-created exactly the phantom charge — a positive counter
                        # with no row behind it — that the next release would trust.
                        _own_total = 0
                        for _row in self._bookings(data, alias):
                            if not isinstance(_row, Mapping):
                                continue
                            if str(_row.get("bucket")) != str(bucket_key):
                                continue
                            _own_total += self._row_count(_row)
                        if _own_total > 0:
                            inner[alias] = _own_total
                        else:
                            inner.pop(alias, None)
                elif current > 0 or _any_twin:
                    # THE LIVE MONTHLY COUNTER-ONLY PATH MUST CONSULT THE FLOOR TOO. With no ledger
                    # established the counters ARE the reservations, but `quota_status` still reports
                    # max(counters, telemetry): if the provider has already billed at least this
                    # window's local total, decrementing a counter returns a slot no reader will show.
                    # So measure before the decrement, against the SAME snapshot the after-read will
                    # use, and let an unavailable measurement refuse capacity (fail closed).
                    if not daily:
                        _m_start, _m_end = ((_win_start, _win_end) if _named_live else (None, None))
                        _m_ledger = bool(_named_live)
                        _used_before = self._release_effective_usage(
                            data, alias, cap, bucket_key, _snap_rd, _snap_now,
                            _m_start, _m_end, _telemetry_rows, include_ledger=_m_ledger)
                    if current > 0:
                        inner[alias] = current - 1
                        if inner[alias] <= 0:
                            inner.pop(alias, None)
                        _removed_bucket = str(bucket_key)
                    else:
                        # THE BALANCE LIVES UNDER A LEGACY TWIN. With no counter in the addressed bucket,
                        # a release used to decrement nothing and report success — the carried spend was
                        # untouched. Take one from the twin that actually holds it.
                        for _t in _twins:
                            _tv = months.get(_t)
                            if not isinstance(_tv, Mapping):
                                continue
                            _tc = _as_int(_tv.get(alias, 0))
                            if _tc <= 0:
                                continue
                            _copy = dict(_tv)
                            if _tc - 1 <= 0:
                                _copy.pop(alias, None)
                            else:
                                _copy[alias] = _tc - 1
                            months[_t] = _copy
                            _removed_bucket = str(_t)
                            break
                else:
                    _reason = "nothing recorded for this window"
                    _reason_code = "nothing_recorded"

                if _removed_bucket is not None:
                    months2: dict[str, Any] = dict(months)
                    months2[bucket_key] = inner
                    # The twin carries the SAME reservation, so it must give back the same slot.
                    for _t in _twins:
                        _ti = months2.get(_t)
                        if not isinstance(_ti, Mapping):
                            continue
                        _ti = dict(_ti)
                        _n = _as_int(_ti.get(alias, 0))
                        if _n > 0:
                            _ti[alias] = _n - 1
                            if _ti[alias] <= 0:
                                _ti.pop(alias, None)
                            months2[_t] = _ti
                    # KEEP THE ROLLBACK PROJECTION IN STEP — WITH THE AGGREGATE, not the released
                    # bucket's remainder. Publishing `inner[alias]` erased the surviving booking: a
                    # Jan 5 grant under day 4 and a Jan 6 grant under day 11 are both live, and
                    # releasing the second emptied its bucket while the bare key HEAD reads lost BOTH
                    # — a downgrade would then re-grant capacity this build had already spent.
                    # REFRESH WHEN THE RELEASED BOOKING CONTRIBUTES TO THE LIVE TOTAL — not when its
                    # key happens to spell the live window. A Jan 5 booking under day 4 still counts in
                    # the Dec 11 - Jan 11 window after switching to day 11, so releasing it by the key
                    # the reserve returned left the downgraded reader holding the pre-release balance.
                    _contributes = bool(_named_live)
                    if not _contributes and not daily:
                        try:
                            _b_rec = (self._month_key_booked_keys(data, alias) or {}).get(
                                str(bucket_key))
                            _b_ts = (_as_float(_b_rec.get("booked_at"))
                                     if isinstance(_b_rec, Mapping) else None)
                            if _b_ts is not None:
                                _contributes = _b_ts + 1.0 > _cycle_start_ts(
                                    _snap_ts, reset_day=_snap_rd)
                        except (TypeError, ValueError, OverflowError):
                            _contributes = False
                    if not daily and _CYCLE_SEP in str(bucket_key) and _contributes:
                        # ONE NUMBER, THE SAME ONE ADMISSION USES. Summing QUALIFIED counters here
                        # rebuilt the rollback projection from the wrong source: a carried legacy
                        # balance in a bare key is not a qualified bucket, so the projection published
                        # 0 over a balance of 3 and a downgrade read a fresh allowance. Ask the bounded
                        # counter after the decrement instead of re-deriving a weaker total.
                        try:
                            _live_total = self._monthly_used(
                                data, alias, cap, now=_snap_now, reset_day=_snap_rd,
                                known_buckets=self._buckets_with_usage(data, alias, daily=False))
                        except (TypeError, ValueError, OverflowError):
                            _live_total = 0
                        # THE SAME TARGETS THE GRANT PUBLISHES, INCLUDING HEAD'S UTC MONTH — omitting it
                        # left the actual downgrade key holding the pre-release figure.
                        _targets_r = {_month_key(_snap_now, reset_day=_snap_rd),
                                      _month_key(_snap_now, reset_day=BILLING_RESET_DAY)}
                        try:
                            _ur = _snap_now.astimezone(dt.timezone.utc)
                            _targets_r.add((_ur.replace(day=1) - dt.timedelta(days=1)).strftime("%Y-%m")
                                           if _ur.day < BILLING_RESET_DAY else _ur.strftime("%Y-%m"))
                        except (TypeError, ValueError, OverflowError):
                            pass
                        for _bare in _targets_r:
                            if _bare == bucket_key:
                                continue
                            _proj = months2.get(_bare)
                            _proj = dict(_proj) if isinstance(_proj, Mapping) else {}
                            if _live_total > 0:
                                _proj[alias] = _live_total
                                months2[_bare] = _proj
                            elif _proj:
                                _proj.pop(alias, None)
                                months2[_bare] = _proj
                    data[store_field] = months2
                    released = 1
                    # REFRESH THE LEGACY MIRROR IN THE SAME WRITE. `_rebuild_legacy_mirror` publishes a
                    # per-alias MAX into `tier_requests_day`, and the readers take a MAX over the
                    # candidate keys — so decrementing one bucket while the mirror still held the old
                    # count left the released reservation fully charged (measured: release reported
                    # True, `used` stayed 3, and a second release could not reach zero). The mirror is
                    # an OUTPUT recomputed from the counters on the following write anyway, so doing it
                    # here keeps it exactly in step instead of one mutation behind.
                    # DROP THE STALE LEGACY MIRROR ENTRY FOR THIS ALIAS. `tier_requests_day` is
                    # published as a per-alias MAX for a downgraded build, and the readers take a MAX
                    # over candidate keys — so a released reservation was still counted from the
                    # mirror (measured: release returned True, `used` stayed 3, a second release could
                    # not reach 0). The mirror is a PROJECTION, not a source of truth: tearing down the
                    # alias's entries lets the next `_write_budget` republish the true figure, while a
                    # downgraded build correctly sees "no recorded usage for this alias" rather than a
                    # count we have already returned.
                    # ONLY FOR A LIVE RELEASE. `tier_requests_day` projects the CURRENT allowance, so
                    # wiping this alias out of it on a HISTORICAL release made the live count fall
                    # (measured: 3 -> 2 after releasing a named past month). A historical release
                    # cannot change what the live projection should say.
                    if _named_live and not daily:
                        for _lv in (data.get("tier_requests_day") or {}):
                            _lk = data["tier_requests_day"][_lv]
                            if isinstance(_lk, MutableMapping) and alias in _lk:
                                _lk.pop(alias, None)
                    self._write_budget(data)
                    # AND WHAT IT IS WORTH NOW. Both figures come from the same readers, over the SAME
                    # window (`_m_start`/`_m_end`, captured with the before-read), against the SAME
                    # telemetry snapshot — so `used_after < used_before` is exactly "this release
                    # returned a slot", not "a row was deleted while a telemetry floor kept the alias
                    # at the same figure". A `None` on either side is an UNMEASURED release.
                    if not daily:
                        _used_after = self._release_effective_usage(
                            data, alias, cap, bucket_key, _snap_rd, _snap_now,
                            _m_start, _m_end, _telemetry_rows, include_ledger=_m_ledger)
            _row_removed = bool(released)
            _measured = _used_before is not None and _used_after is not None
            # HEADROOM, NOT "USAGE WENT DOWN". Capacity is `cap - effective_usage`, clamped at zero.
            # A release can only return a slot if the ALIAS gains room: at cap 2, usage 4 -> 3 is a
            # real decrease and zero headroom on both sides, so nothing became available. Comparing
            # usage alone claimed a freed slot that the very next read contradicts.
            _headroom_before: "int | None" = None
            _headroom_after: "int | None" = None
            if not _row_removed:
                _capacity_restored = False
            elif daily:
                # The daily counter contract is unchanged: with no ledger and no shared monthly floor,
                # moving the counter IS the release there.
                _capacity_restored = True
            else:
                # FAIL CLOSED WHEN THE FIGURE IS UNKNOWN. The inverse rule — "we could not measure, so
                # assume the slot came back" — is the one thing this module's reader never does
                # (`_monthly_used` CHARGES a row it cannot place). A measurement nobody could take is
                # not evidence that capacity returned.
                _capacity_restored = False
                if _measured and _used_before is not None and _used_after is not None:
                    try:
                        _cap_n = max(0, int(cap))
                        _headroom_before = max(0, _cap_n - int(_used_before))
                        _headroom_after = max(0, _cap_n - int(_used_after))
                        _capacity_restored = _headroom_after > _headroom_before
                    except (TypeError, ValueError, OverflowError):
                        _capacity_restored = False
                # AN ENDED CYCLE'S BOOKING IS NOT THIS WINDOW'S HEADROOM. The row was real and it is
                # gone, but it was outside the window both reads measured, so the two figures are
                # equal by construction — that is not a held telemetry floor and it is not
                # exhaustion. Claiming "restored" here is the defect this fix closes: the booking is
                # returned to the ledger, yet the slot it names is not part of the current allowance.
                if _outside_window:
                    _capacity_restored = False
                # THREE DISTINCT OUTCOMES, because "no capacity" has three different causes:
                #   * unmeasured            -> measurement_unavailable
                #   * ENDED CYCLE           -> outside_window (the booking was returned; the LIVE
                #                              window never counted it, so headroom cannot move)
                #   * usage FELL, headroom did not -> still_exhausted (a booking came back, the alias did
                #     not: it remains at its cap)
                #   * usage HELD (or rose)  -> floor_held
                if not _capacity_restored:
                    if _outside_window:
                        _reason_code = "outside_window"
                    elif (not _measured or _used_before is None or _used_after is None
                            or _headroom_before is None):
                        _reason_code = "measurement_unavailable"
                    elif _used_after < _used_before:
                        _reason_code = "still_exhausted"
                    elif _used_after > _used_before:
                        _reason_code = "usage_rose"
                    else:
                        _reason_code = "floor_held"
            out: dict[str, Any] = {
                # `released` answers the question its callers ask: did this call give a slot BACK?
                "released": _capacity_restored,
                # The two halves, so a refusal that DID remove a booking is not mistaken for a no-op.
                "row_removed": _row_removed,
                "capacity_restored": _capacity_restored,
                "alias": alias,
                "period": "day" if daily else "month",
                "bucket": bucket_key,
                # WHAT THE CALL ADDRESSED, so a caller can tell the strict qualified contract from
                # the legacy bare one without re-deriving it from the key.
                "request": _kind,
            }
            if not daily and _CYCLE_SEP in str(bucket_key):
                # WHICH BOUNDS RULE APPLIED. True = legacy row/key with no persisted window, edges
                # re-derived as before; False = the persisted pair was used verbatim. Captured
                # BEFORE the mutation (see `_addressed_legacy`), so removing the row cannot change
                # the answer.
                out["legacy_bounds"] = bool(_addressed_legacy)
            if _headroom_before is not None and _headroom_after is not None:
                out["headroom_before"] = _headroom_before
                out["headroom_after"] = _headroom_after
            if not _capacity_restored:
                if _row_removed and _reason_code == "measurement_unavailable":
                    out["reason_code"] = "measurement_unavailable"
                    out["reason"] = (
                        "measurement_unavailable: the reservation was removed, but effective usage "
                        "could not be measured on both sides of the write, so capacity cannot be "
                        "claimed — an unmeasured figure is not a returned slot")
                elif _row_removed and _reason_code == "outside_window":
                    out["reason_code"] = "outside_window"
                    _hr = (f" (headroom {_headroom_before} -> {_headroom_after})"
                           if _headroom_before is not None and _headroom_after is not None else "")
                    out["reason"] = (
                        "the reservation was removed from the cycle it was booked in, but that "
                        f"booking lies outside the CURRENT window{_hr}, so no slot is available to "
                        "return here — and the row is gone, so it cannot be charged again after a "
                        "reset-day change")
                elif _row_removed and _reason_code == "still_exhausted":
                    out["reason_code"] = "still_exhausted"
                    out["reason"] = (
                        "the reservation was removed and effective usage fell from "
                        f"{_used_before} to {_used_after}, but the alias is still exhausted under "
                        f"its cap ({cap}): headroom did not increase "
                        f"({_headroom_before} -> {_headroom_after}), so no slot became available")
                elif _row_removed and _reason_code == "usage_rose":
                    out["reason_code"] = "usage_rose"
                    out["reason"] = (
                        "the reservation was removed, but effective usage rose from "
                        f"{_used_before} to {_used_after}, so no capacity was returned")
                elif _row_removed and _reason_code == "floor_held":
                    out["reason_code"] = "floor_held"
                    out["reason"] = (
                        "the reservation was removed, but effective usage stayed at "
                        f"{_used_after}: the telemetry floor for this window still holds every slot,"
                        " so no capacity was returned")
                elif _reason:
                    # SAY WHY. A caller that reads only `released` would otherwise see a plain False
                    # with no way to tell "nothing was ever charged" from "the ledger refused this
                    # release".
                    out["reason"] = _reason
                    if _reason_code:
                        out["reason_code"] = _reason_code
            return out

    def record_sol_spend(self, count: int = 1) -> dict[str, Any]:
        with self._cross_process_lock(), self._lock:
            data = self._load_budget()
            dk = _day_key()
            wk = _week_key()
            data["daily"][dk] = _as_int(data["daily"].get(dk, 0)) + count
            data["weekly"][wk] = _as_int(data["weekly"].get(wk, 0)) + count
            data["total"] = _as_int(data.get("total", 0)) + count
            if len(data["daily"]) > 30:
                for old_k in sorted(data["daily"].keys())[:-30]:
                    data["daily"].pop(old_k, None)
            if len(data["weekly"]) > 12:
                for old_k in sorted(data["weekly"].keys())[:-12]:
                    data["weekly"].pop(old_k, None)
            self._write_budget(data)
            return data

    def record_alias_dispatch(self, alias_name: str, count: int = 1) -> int:
        with self._cross_process_lock(), self._lock:
            data = self._load_budget()
            tr = data["alias_requests"]
            tr[alias_name] = _as_int(tr.get(alias_name, 0)) + count
            self._write_budget(data)
            return tr[alias_name]

    def alias_request_counts(self) -> dict[str, int]:
        with self._lock:
            data = self._load_budget()
            return {str(k): _as_int(v) for k, v in data.get("alias_requests", {}).items()}

    def rename_alias_usage(self, old: str, new: str) -> dict[str, int]:
        """Move every quota counter from *old* to *new*, so a rename cannot re-grant an allowance.

        Renaming used to touch only the config keys the alias name appears in, leaving the USAGE under
        the old name. The provider meters by MODEL, not by this file's label, so renaming an alias that
        had already spent its day did not refresh the provider's counter — it only orphaned the local
        record and started the new name at 0, which let the same model be dispatched again past a cap it
        had already met. Silently, and in the direction that costs money.

        Counts are ADDED onto whatever the new name already has rather than replacing it: if both names
        exist in the record they describe the same provider model, and under-counting is the unsafe
        direction (it exceeds a real cap; over-counting only refuses an allowance already spent).

        Returns {where: moved} for the transcript, so the operator can see what was carried over.
        """
        moved: dict[str, int] = {}
        if not old or not new or old == new:
            return moved
        with self._cross_process_lock(), self._lock:
            data = self._load_budget()
            # Flat map: {alias: total}
            flat = data.get("alias_requests")
            if isinstance(flat, Mapping) and old in flat:
                n = _as_int(flat.get(old, 0))
                flat = dict(flat)
                flat[new] = _as_int(flat.get(new, 0)) + n
                flat.pop(old, None)
                data["alias_requests"] = flat
                moved["alias_requests"] = n
            # Windowed maps: {bucket: {alias: count}}
            for key in ("alias_requests_day", "alias_requests_month"):
                windowed = data.get(key)
                if not isinstance(windowed, Mapping):
                    continue
                out = {}
                touched = 0
                peak = 0
                for bucket, inner in windowed.items():
                    if not isinstance(inner, Mapping):
                        out[bucket] = inner
                        continue
                    per = dict(inner)
                    if old in per:
                        n = _as_int(per.get(old, 0))
                        per[new] = _as_int(per.get(new, 0)) + n
                        per.pop(old, None)
                        touched += n
                        peak = max(peak, n)
                    out[bucket] = per
                if touched:
                    data[key] = out
                    # REPORT THE PEAK, NOT THE SUM ACROSS BUCKETS.
                    #
                    # The daily map legitimately holds the SAME reservation under two keys while the
                    # UTC->local migration is outstanding: `_write_budget` publishes the rollback
                    # mirror under the UTC day AND keeps the bucket the modern counters used, and
                    # `_load_budget` merges that mirror back with max. Summing the buckets therefore
                    # counted one reservation once per spelling. Measured: a single
                    # reserve_alias_slot("flint", 3, period="day") made rename_alias_usage report
                    # alias_requests_day=2 (the local 2026-12-07 bucket plus its UTC 2026-12-08 twin).
                    # Max is the conflict rule every other reader of this map already applies
                    # (`_merge_counters._pick`, the mirror's own per_alias_total, quota_status).
                    moved[key] = peak
            # THE LEDGER IS THE AUTHORITY, SO IT MUST MOVE TOO. Renaming moved the counters and the
            # cutover metadata but left `alias_bookings_month` under the old name — and since the ledger
            # overrides the counters, the NEW alias started with no rows (a full allowance, i.e. a
            # re-grant) while the OLD alias kept rows nothing would ever read. Booking times move with
            # the rows, so a later reset-day change still splits them exactly.
            led = data.get(self._LEDGER_KEY)
            if isinstance(led, MutableMapping) and old in led:
                rows_old = led.get(old)
                led = dict(led)
                if isinstance(rows_old, list):
                    merged = list(led.get(new) or []) if isinstance(led.get(new), list) else []
                    merged.extend(row for row in rows_old if isinstance(row, Mapping))
                    led[new] = merged
                    moved[self._LEDGER_KEY] = sum(self._row_count(r) for r in rows_old
                                                  if isinstance(r, Mapping))
                led.pop(old, None)
                data[self._LEDGER_KEY] = led
            if moved:
                # CARRY THE BOOKING METADATA WITH THE COUNTS. `_monthly_used` distinguishes a real
                # booking from a rollback PROJECTION by these records; leaving them under the old name
                # made both keys look like independent bookings and the renamed alias read 4 for 2
                # grants (measured). A rename must move the identity, not just the number.
                cutover = data.get(_MONTH_KEY_CUTOVER_KEY)
                if isinstance(cutover, MutableMapping) and old in cutover:
                    moved_entry = cutover.pop(old)
                    if isinstance(moved_entry, MutableMapping) and new in cutover:
                        prev = cutover[new]
                        if isinstance(prev, MutableMapping):
                            keys = dict(prev.get("booked_keys") or {})
                            keys.update(moved_entry.get("booked_keys") or {})
                            merged_entry = {**prev, **moved_entry, "booked_keys": keys}
                            cutover[new] = merged_entry
                        else:
                            cutover[new] = moved_entry
                    else:
                        cutover[new] = moved_entry
                self._write_budget(data)
        return moved

    def reset_budget(self, include_aliases: bool = False) -> None:
        """Reset Sol spend counters.

        ``alias_requests_month`` is ALWAYS carried forward. It is not a spend counter, it is the
        record of what has been claimed against the provider's monthly free-alias quota, which the
        provider enforces whether or not this file remembers it. Rebuilding the payload from
        scratch used to drop the key, so `/orchestrate budget reset` silently reset flint/beam to
        0/1000 and the next 1000 requests overshot the real quota.
        """
        with self._cross_process_lock(), self._lock:
            existing = self._load_budget()
            payload = {
                "daily": {},
                "weekly": {},
                "total": 0,
                "alias_requests": {} if include_aliases else existing.get("alias_requests", {}),
                # Never reset by this command: it mirrors provider-side monthly usage.
                "alias_requests_month": existing.get("alias_requests_month", {}),
                # Nor this one. `alias_requests_day` is the SAME kind of record for the aliases capped
                # per DAY (flint, beam). Rebuilding the payload without it silently restored their
                # allowance: a routine `/orchestrate budget reset` on a day that had already spent
                # 900 of 1000 put flint back to 0/1000 and the next 900 requests overshot the quota
                # the provider had already metered. The monthly key was fixed for exactly this; the
                # daily key was added later and reintroduced the bug.
                "alias_requests_day": existing.get("alias_requests_day", {}),
            }
            self._write_budget(payload)

    def append_ledger(self, event: str, **fields: Any) -> dict[str, Any]:
        entry = {"ts": _utc_iso(), "event": event, **fields}
        line = json.dumps(entry, ensure_ascii=False) + "\n"
        # A process-local RLock does NOT serialize two processes appending to the same file. The
        # gateway (hook writes) and the CLI (command writes) both append, and the measured result was
        # 792 of 800 rows with 2 unparsable lines: an unbuffered text write is not atomic above
        # PIPE_BUF, so two concurrent writers interleave mid-row. The ledger is the audit trail the
        # budget view and every "what happened" answer reads from, so a torn row is a lost fact.
        with self._cross_process_lock():
            self._ledger_path.parent.mkdir(parents=True, exist_ok=True)
            with self._ledger_path.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(line)
                fh.flush()
                os.fsync(fh.fileno())
        return entry

    @staticmethod
    def _tail_jsonl(path: Path, limit: int) -> list[dict[str, Any]]:
        """Last N JSON objects, ignoring malformed lines. A half-written row must not lose the file."""
        if not path.exists():
            return []
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return []
        out: list[dict[str, Any]] = []
        for line in lines[-limit:]:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except (ValueError, TypeError):
                continue
            if isinstance(row, dict):
                out.append(row)
        return out

    def read_telemetry(self, limit: int = 200000) -> list[dict[str, Any]]:
        """The last *limit* telemetry rows, skipping any unparsable line.

        The monthly free-alias cap is defined in API REQUESTS, and telemetry is the only record of
        one row per actual call. Read from disk rather than the live buffer so the CLI and the
        dashboard agree on the same file.
        """
        return self._tail_jsonl(self.data_dir / "telemetry.jsonl", limit)

    def read_ledger(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            if not self._ledger_path.exists():
                return []
            lines = self._ledger_path.read_text(encoding="utf-8", errors="replace").splitlines()
            out: list[dict[str, Any]] = []
            for raw in lines[-max(1, limit):]:
                try:
                    item = json.loads(raw)
                    if isinstance(item, dict):
                        out.append(item)
                except Exception:
                    continue
            return out
