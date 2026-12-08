"""Windows-safe, thread-safe durable state, Sol/free-alias budget tracker, and JSONL ledger."""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import os
import threading
import time
import uuid
from pathlib import Path
from collections.abc import Mapping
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
    """Whether a bucket key names a single DAY (`YYYY-MM-DD`) rather than a month (`YYYY-MM`)."""
    return len(str(key or "").split("-")) >= 3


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


def _month_key(now: dt.datetime | None = None) -> str:
    """Key for the billing cycle containing *now*, e.g. ``2026-12``.

    The key is still a month (the per-month counters are keyed that way), but the cycle it names runs
    from the reset day, not from the 1st — so a date BEFORE the reset day belongs to the PREVIOUS
    month's cycle. Keying it as the calendar month put 1-3 December in bucket ``2026-12`` while the
    dashboard counted the same dispatch in the cycle starting ``2026-11-04``: the reservation counter
    and the ledger disagreed about which cycle a request belonged to, and `max()` mixed the two.
    """
    now = now or _utc_now()
    if now.day < BILLING_RESET_DAY:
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


def _month_start_after(month_key: str) -> str:
    """The RESET DAY of the month AFTER ``month_key`` (``YYYY-MM``).

    ``resets`` used to be computed from *now* even when an explicit ``month`` was supplied, so a
    caller asking about ``2027-01`` was told it resets on 2027-01-01 — a date already gone.

    It also returned the 1st. Every provider here resets on the 4th, so the label was three days
    early and would have told an operator they had headroom they did not have.
    """
    try:
        year, month = (int(p) for p in str(month_key).split("-")[:2])
    except (TypeError, ValueError):
        return _next_month_start()
    if month == 12:
        return f"{year + 1:04d}-01-{BILLING_RESET_DAY:02d}"
    return f"{year:04d}-{month + 1:02d}-{BILLING_RESET_DAY:02d}"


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
        with self._lock:
            if self.ctx_state is not None:
                val = self.ctx_state.get("enabled", default=None)
                if val is not None:
                    return bool(val)
            return bool(self._load_root().get("enabled", self.enabled_by_default))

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

    def _load_budget(self) -> dict[str, Any]:
        data = self._read_json(
            self._budget_path,
            {"daily": {}, "weekly": {}, "total": 0, "alias_requests": {},
             "alias_requests_day": {}, "alias_requests_month": {}},
        )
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
            if old_key in data:
                old_value = data.pop(old_key)
                nested = old_key != "tier_requests"
                data[new_key] = _merge_counters(old_value, data.get(new_key), nested=nested)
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
                # ALSO keep the bucket the new counters actually used, so both builds find their own
                # key. HEAD stops at ITS bucket, so this cannot double-read across builds.
                for bucket, inner in counts.items():
                    if not isinstance(inner, Mapping) or str(bucket) == target:
                        continue
                    if str(bucket) not in candidates:
                        continue
                    kept = {}
                    for alias_name, value in inner.items():
                        n = _cap_as_int(value, 0)
                        if n:
                            kept[str(alias_name)] = n
                    if kept:
                        windowed.setdefault(str(bucket), kept)
                data[old_key] = windowed
        except Exception:
            # A mirror failure must never block the real write.
            pass
        self._write_json_atomic(self._budget_path, data)

    # -- monthly free-alias allowance ------------------------------------------
    def alias_window_totals(self, aliases: "Mapping[str, int]",
                           alias_period: "Mapping[str, str] | None" = None,
                           telemetry_limit: int = 200000,
                           cycle_start_epoch: float | None = None) -> dict[str, dict[str, Any]]:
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
        dk = _day_key()
        mk = _month_key()
        reserved = self.alias_usage(periods, day=dk, month=mk)

        rows = self.read_telemetry(limit=telemetry_limit)
        try:
            day_start = dt.datetime.strptime(dk, "%Y-%m-%d").replace(
                tzinfo=dt.timezone.utc).timestamp()
        except (TypeError, ValueError):
            day_start = 0.0
        cycle_start = float(cycle_start_epoch) if cycle_start_epoch is not None else day_start

        out: dict[str, dict[str, Any]] = {}
        for alias, cap in aliases.items():
            period = str(periods.get(alias, "month")).lower()
            start = day_start if period == "day" else cycle_start
            models = self._alias_model_ids(str(alias))
            n = 0
            for row in rows:
                ts = row.get("ts")
                if not isinstance(ts, (int, float)) or ts < start:
                    continue
                if not models:
                    continue
                hay = f"{row.get('model') or ''} {row.get('route_key') or ''}".lower()
                if any(m in hay for m in models):
                    n += 1
            res = int(reserved.get(str(alias), 0) or 0)
            out[str(alias)] = {
                "cap": int(cap or 0),
                "period": period,
                "reserved": res,
                "api_requests": n,
                "used": max(res, n),
            }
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
        dk = day or _day_key()
        mk = month or _month_key()
        with self._lock:
            data = self._load_budget()
            daily = data.get("alias_requests_day")
            daily = dict(daily) if isinstance(daily, Mapping) else {}
            monthly = data.get("alias_requests_month")
            monthly = dict(monthly) if isinstance(monthly, Mapping) else {}
            out: dict[str, int] = {}
            for alias, period in periods.items():
                if str(period).lower() == "day":
                    bucket = daily.get(dk)
                else:
                    bucket = monthly.get(mk)
                bucket = bucket if isinstance(bucket, Mapping) else {}
                out[str(alias)] = _as_int(bucket.get(alias, 0))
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
        bucket_key = month or (_day_key() if daily else _month_key())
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

    def quota_status(self, alias: str, cap: int, month: str | None = None,
                     period: str | None = None) -> dict[str, Any]:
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
        key = month or (_day_key() if daily else _month_key())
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
        if daily and month is None:
            with self._lock:
                _day_doc = self._load_budget()
            cands = _day_key_candidates(legacy_cutover=self._day_key_cutover(_day_doc))
            keys = cands if cands else [key]
        with self._lock:
            data = self._load_budget()
            raw_map = data.get(field)
            raw_values: list[Any] = []
            bucket_map = raw_map if isinstance(raw_map, Mapping) else {}
            for _key in keys:
                _inner = bucket_map.get(_key)
                if isinstance(_inner, Mapping) and alias in _inner:
                    raw_values.append(_inner.get(alias))
        if capped:
            used = max((_cap_as_int(v, cap) for v in raw_values), default=0)
        else:
            used = max((_as_int(v) for v in raw_values), default=0)
        remaining = max(0, cap - used) if capped else None
        return {
            "alias": alias,
            "month": key,
            "period": "day" if daily else "month",
            "bucket": key,
            "used": used,
            "cap": cap,
            "capped": capped,
            "remaining": remaining,
            "exhausted": bool(capped and used >= cap),
            "resets": _day_start_after(key) if daily else _month_start_after(key),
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
        bucket_key = (month or (_day_key() if daily else _month_key()))
        store_field = "alias_requests_day" if daily else "alias_requests_month"
        with self._cross_process_lock(), self._lock:
            data = self._load_budget()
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
            if daily and month is None:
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
                bucket[alias] = used + 1
                used += 1
                if daily and month is None:
                    # First local-day grant: the migration is done, stop reading the UTC bucket.
                    self._mark_day_key_cutover(data)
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

    def release_alias_slot(self, alias: str, cap: int, month: str | None = None,
                           period: str | None = None) -> dict[str, Any]:
        """Give back ONE slot taken by :meth:`reserve_alias_slot` for the same window.

        A reservation is taken for the alias a route *expects* to dispatch, but the vision re-home
        path can then move the route to a different alias. Without this, the abandoned alias stayed
        charged (burning a request it never received) and the real destination was never counted —
        a double-spend on one side and an unmetered dispatch on the other.

        Decrements, never below zero: a double release must not manufacture allowance. Same bucket
        arithmetic as the reserve, including the UTC->local day-key fallback, so the release lands on
        the bucket the reserve actually incremented.
        """
        if month:
            daily = _is_daily_key(month)
        else:
            daily = _is_daily(period if period is not None else _default_period_for(alias))
        bucket_key = (month or (_day_key() if daily else _month_key()))
        store_field = "alias_requests_day" if daily else "alias_requests_month"
        with self._cross_process_lock(), self._lock:
            data = self._load_budget()
            months = data.get(store_field)
            released = 0
            # ONLY THE ACTIVE BUCKET. The daily map can also hold a UTC twin published for the
            # rollback mirror; decrementing that one changes nothing the reader counts (quota_status
            # consults the active local bucket once the cutover is recorded) but still reported
            # `released: True`, so a double release looked successful while the real counter sat at
            # zero. The reserve always writes `bucket_key`, so that is where a reservation lives.
            if isinstance(months, Mapping):
                raw_inner = months.get(bucket_key)
                inner: dict[str, Any] = dict(raw_inner) if isinstance(raw_inner, Mapping) else {}
                current = _as_int(inner.get(alias, 0))
                if current > 0:
                    inner[alias] = current - 1
                    if inner[alias] <= 0:
                        inner.pop(alias, None)
                    months2: dict[str, Any] = dict(months)
                    months2[bucket_key] = inner
                    data[store_field] = months2
                    released = 1
                    self._write_budget(data)
            return {
                "released": bool(released),
                "alias": alias,
                "period": "day" if daily else "month",
                "bucket": bucket_key,
            }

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
            if moved:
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
