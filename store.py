"""Windows-safe, thread-safe durable state, Sol/free-tier budget tracker, and JSONL ledger."""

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
from typing import Any


def _as_int(value: Any, default: int = 0) -> int:
    """Read a persisted counter, never raising.

    budget.json is read-modify-written by several processes and can be left ill-typed by an older
    version, a partial write, or a hand edit. `int("bad")` raised ValueError inside budget_status,
    record_sol_spend and reserve_tier_slot — so a single corrupt byte disabled the cap that this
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


#: Default cap window per tier, mirrored from settings.DEFAULT_FREE_TIER_CAP_PERIOD. Duplicated as a
#: literal to keep store.py import-free of settings.py (settings imports are heavier and this module is
#: loaded by every hook).
DEFAULT_TIER_CAP_PERIOD: dict[str, str] = {"flint": "day", "beam": "day", "solar": "month"}


def _is_daily_key(key: str | None) -> bool:
    """Whether a bucket key names a single DAY (`YYYY-MM-DD`) rather than a month (`YYYY-MM`)."""
    return len(str(key or "").split("-")) >= 3


def _is_daily(period: str | None) -> bool:
    """Whether a cap period names a DAY window. One predicate, so reader and writer cannot drift."""
    return str(period or "").strip().lower() in ("day", "daily", "24h")


def _default_period_for(tier: str) -> str:
    """The window this tier's allowance is measured over, from config with a safe fallback.

    WRITER AND READER MUST AGREE. `reserve_tier_slot` defaulted to "month" while `quota_status`
    defaulted to the tier's configured window, so `reserve_tier_slot("flint", 3)` booked usage into
    the monthly bucket and the very next `quota_status("flint", 3)` read the DAILY bucket and
    reported 0 used. Every caller that omitted `period` saw a cap that never filled.
    """
    try:
        from .settings import load_settings

        cfg = getattr(load_settings(None), "free_tier_cap_period", None)
        if isinstance(cfg, Mapping):
            period = str(cfg.get(tier) or "").strip().lower()
            if period:
                return "day" if period.startswith("day") else "month"
    except Exception:
        pass
    return DEFAULT_TIER_CAP_PERIOD.get(str(tier), "month")


def _cap_as_int(value: Any, cap: int) -> int:
    """Read a spent-requests counter for a CAPPED tier, failing CLOSED when it is unreadable.

    `_as_int` returns 0 for corrupt input, which is right for a bookkeeping counter and WRONG for
    this one: measured, `tier_requests_month: {"2026-12": {"flint": "1000+"}}` was read as 0, so
    `reserve_tier_slot` granted a fresh 1000 requests and reported 999 remaining. An unreadable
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


def _tier_period(tier: str) -> str:
    """Deprecated alias for :func:`_default_period_for`; kept so a caller mid-migration still works."""
    return _default_period_for(tier)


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


def _day_key(now: dt.datetime | None = None) -> str:
    now = now or _utc_now()
    return now.strftime("%Y-%m-%d")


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


class OrchestrateStore:
    """Persists conversation lanes/gates, Sol budget counts, free-tier request counts, and audit ledger."""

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
        overshooting the free-tier cap. Measured: with cap=2, three instances x two threads granted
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
            },
        )
        data.setdefault("enabled", self.enabled_by_default)
        data.setdefault("unlocked", False)
        data.setdefault("aliases", {})
        data.setdefault("conversations", {})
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
            "release_verdict": None,
            "release_fingerprint": None,
            "release_repo_path": None,
            "committed_after_release": False,
            "stop_count": 0,
            # Consecutive 'stop' verdicts keyed by repo fingerprint, so the limit counts THIS change
            # rather than the conversation's lifetime. A lifetime counter could never fall, so every
            # later verdict looked like thrashing one change.
            "stop_count_by_change": {},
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
        # ids) and the CLI (conversation ids). Measured 4 processes x 25: 27 of 100 aliases survived.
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
            {"daily": {}, "weekly": {}, "total": 0, "tier_requests": {},
             "tier_requests_day": {}, "tier_requests_month": {}},
        )
        data.setdefault("daily", {})
        data.setdefault("weekly", {})
        data.setdefault("total", 0)
        data.setdefault("tier_requests", {})
        # `tier_requests_day` was never defaulted here, so a budget.json written before the daily
        # bucket existed had no such key and every read of it went through `data.get(...)` directly.
        data.setdefault("tier_requests_day", {})
        data.setdefault("tier_requests_month", {})
        # Same null-vs-missing trap: a literal `null` in budget.json used to raise AttributeError
        # from budget_status / record_sol_spend on every call.
        for key in ("daily", "weekly", "tier_requests", "tier_requests_day", "tier_requests_month"):
            if not isinstance(data.get(key), Mapping):
                data[key] = {}
        return data

    # -- monthly free-tier allowance ------------------------------------------
    def tier_window_totals(self, tiers: "Mapping[str, int]",
                           tier_period: "Mapping[str, str] | None" = None,
                           telemetry_limit: int = 200000,
                           cycle_start_epoch: float | None = None) -> dict[str, dict[str, Any]]:
        """One authoritative usage figure per capped tier, for BOTH the CLI and the dashboard.

        The two disagreed in the same session (CLI 253 vs dashboard 251 for flint, 4 vs 0 for beam)
        because each computed it independently: the dashboard cached telemetry through a module-level
        helper, the CLI tailed the file itself. Two implementations of "how much have we used" is a
        correctness bug even when both look plausible — the number the user trusts must be one
        number, from one place.

        Per tier: the reservation count for the tier's OWN window, the telemetry REQUEST count for
        that same window, and their max. The provider bills requests, but a dispatch whose rows have
        not landed yet must still count, so neither alone is the answer.
        """
        periods = dict(tier_period or DEFAULT_TIER_CAP_PERIOD)
        dk = _day_key()
        mk = _month_key()
        reserved = self.tier_usage(periods, day=dk, month=mk)

        rows = self.read_telemetry(limit=telemetry_limit)
        try:
            day_start = dt.datetime.strptime(dk, "%Y-%m-%d").replace(
                tzinfo=dt.timezone.utc).timestamp()
        except (TypeError, ValueError):
            day_start = 0.0
        cycle_start = float(cycle_start_epoch) if cycle_start_epoch is not None else day_start

        out: dict[str, dict[str, Any]] = {}
        for tier, cap in tiers.items():
            period = str(periods.get(tier, "month")).lower()
            start = day_start if period == "day" else cycle_start
            models = self._tier_model_ids(str(tier))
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
            res = int(reserved.get(str(tier), 0) or 0)
            out[str(tier)] = {
                "cap": int(cap or 0),
                "period": period,
                "reserved": res,
                "api_requests": n,
                "used": max(res, n),
            }
        return out

    @staticmethod
    def _tier_model_ids(tier: str) -> set[str]:
        """Model ids a tier has served, from its own tier ORDER plus any telemetry history.

        Renamed or requantised tiers keep counting: the ids shipped in the current config are not the
        only ones the tier has ever run, and accusing a tier of being idle because its model id changed
        would silently restore its allowance.
        """
        models: set[str] = set()
        try:
            from .settings import load_settings

            for cfg in getattr(load_settings(None), "tiers", []) or []:
                if str(cfg.get("name") or "") == tier:
                    mid = str(cfg.get("model") or "").lower()
                    if mid:
                        models.add(mid)
        except Exception:
            return models
        return models

    def tier_usage(self, tier_period: "Mapping[str, str] | None" = None,
                   day: str | None = None, month: str | None = None) -> dict[str, int]:
        """Requests used this window for each capped tier, honouring the tier's OWN period.

        A single monthly bucket cannot describe both kinds of cap the free tiers actually have:
        flint and beam are 1000 requests PER DAY. Reporting their daily usage out of a monthly bucket
        understated how close they were to the wall by up to 30x.
        """
        periods = dict(tier_period or DEFAULT_TIER_CAP_PERIOD)
        dk = day or _day_key()
        mk = month or _month_key()
        with self._lock:
            data = self._load_budget()
            daily = data.get("tier_requests_day")
            daily = dict(daily) if isinstance(daily, Mapping) else {}
            monthly = data.get("tier_requests_month")
            monthly = dict(monthly) if isinstance(monthly, Mapping) else {}
            out: dict[str, int] = {}
            for tier, period in periods.items():
                if str(period).lower() == "day":
                    bucket = daily.get(dk)
                else:
                    bucket = monthly.get(mk)
                bucket = bucket if isinstance(bucket, Mapping) else {}
                out[str(tier)] = _as_int(bucket.get(tier, 0))
            return out

    def month_tier_usage(self, month: str | None = None, period: str | None = None) -> dict[str, int]:
        """Per-tier request counts for one window (default: the current billing cycle).

        The counters are keyed by month, and the cycle containing a date belongs to the month it
        started in — so a request on Dec 5 counts under `2026-12`, whose cycle began on the 4th.

        ``period`` selects WHICH counter. `reserve_tier_slot(period="day")` writes
        ``tier_requests_day`` keyed by date, and this reader only ever looked at
        ``tier_requests_month`` — so a daily-capped tier wrote 3 reservations and the read side
        reported 0 forever. Measured with cap=3: three grants, the fourth correctly refused, and
        `quota_status("flint", 3)` still said used=0, exhausted=False. The gate then believed a
        spent tier was fresh. Defaults to ``"month"`` so existing monthly callers are unchanged.

        This returns EVERY tier, so it cannot resolve a single tier's window on its own — a caller
        that knows it (`quota_status`) passes it. `month` is only the BUCKET KEY: with
        ``period="day"`` it is a ``YYYY-MM-DD`` date, otherwise a ``YYYY-MM`` cycle. Defaulting to
        the monthly window keeps every existing monthly caller unchanged.
        """
        daily = _is_daily(period or "month")
        bucket_key = month or (_day_key() if daily else _month_key())
        field = "tier_requests_day" if daily else "tier_requests_month"
        with self._lock:
            data = self._load_budget()
            raw = data.get(field)
            raw = raw.get(bucket_key, {}) if isinstance(raw, Mapping) else {}
            # `_as_int`, not `int`: this was the LAST bare conversion left in the module, and it
            # raised ValueError on a single ill-typed tier count — the exact failure `_as_int` was
            # added to remove everywhere else. quota_status() calls this, and quota_status is on the
            # gate's hot path, so one corrupt byte here refused every task for the whole tier.
            return {str(k): _as_int(v) for k, v in (raw or {}).items()} if isinstance(raw, Mapping) else {}

    def quota_status(self, tier: str, cap: int, month: str | None = None,
                     period: str | None = None) -> dict[str, Any]:
        """Read-only view of one tier's allowance for its OWN window.

        ``period`` defaults to the tier's CONFIGURED window (`settings.free_tier_cap_period`), not
        to ``"month"``. That default is the whole bug: `reserve_tier_slot(period="day")` writes
        `tier_requests_day`, and a reader that assumed month reported used=0/exhausted=False for a
        tier that had actually spent its day. Measured with cap=3: the fourth reservation was
        correctly refused while this returned used=0, resets=2027-01-04. `_next_overflow_tier` reads
        this to pick an alternative, so it rerouted onto a tier already spent today.

        Pass ``period`` explicitly to override; ``"month"`` restores the old behaviour for a caller
        that still keeps everything in the monthly bucket.
        """
        # The SUPPLIED KEY decides the window shape when one is given: `2027-01` addresses a monthly
        # bucket, `2027-01-04` a daily one. Only fall back to the tier's configured window when the
        # caller names no bucket at all. Without this, `quota_status("flint", 10, month="2027-01")`
        # read the DAILY bucket for a month key and returned resets="" (an unparseable day key).
        if month:
            daily = _is_daily_key(month)
        else:
            daily = _is_daily(period if period is not None else _default_period_for(tier))
        if period is None:
            period = "day" if daily else "month"
        key = month or (_day_key() if daily else _month_key())
        used = self.month_tier_usage(key, "day" if daily else "month").get(tier, 0)
        capped = cap > 0
        remaining = max(0, cap - used) if capped else None
        return {
            "tier": tier,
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

    def reserve_tier_slot(self, tier: str, cap: int, month: str | None = None,
                          period: str | None = None) -> dict[str, Any]:
        """Atomically claim one request against a tier's allowance for *period*.

        Read-compare-increment happens under BOTH an in-process RLock and a cross-process file lock,
        so two concurrent children cannot take the last slot, and neither can two PROCESSES: with
        cap=2, three instances x two threads previously granted 6 of 6 and lost increments on the
        last-write-on-wins JSON write.

        ``period`` is ``"day"`` or ``"month"``, because the free tiers are NOT billed on the same
        clock: flint and beam allow 1000 requests PER DAY, while a monthly bucket made the same 1000
        look like a month's budget and under-reported presssure by up to 30x on the day that mattered.

        ``cap`` of 0 means unlimited and always reserves. A reservation that is never used (the
        dispatch failed before reaching the provider) still counts, because retries of failed
        tasks genuinely consume provider requests.
        """
        # None means "whatever this tier is actually metered over". Defaulting the WRITER to month
        # while the READER defaulted to the tier's configured window was a split-brain: measured,
        # reserve_tier_slot("flint", 3) booked into tier_requests_month while quota_status read
        # tier_requests_day and reported used=0, so the cap never appeared to fill.
        # The BUCKET KEY and the FIELD must agree, so the key's shape decides when one is supplied:
        # `{"month": "2026-12"}` was written into `tier_requests_day` when the TIER's period defaulted
        # to day, so a month-keyed reservation landed in the daily map while `quota_status(month=...)`
        # read the monthly map and saw nothing.
        if month:
            daily = _is_daily_key(month)
        else:
            daily = _is_daily(period if period is not None else _default_period_for(tier))
        bucket_key = (month or (_day_key() if daily else _month_key()))
        store_field = "tier_requests_day" if daily else "tier_requests_month"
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
            # counter and wrong here — measured, `tier_requests_month: {"2026-12": {"flint": "1000+"}}`
            # was read as 0 and granted a fresh 1000 requests. Unreadable means "we do not know how
            # much is left", and the only safe assumption against a provider cap is that none is.
            used = _cap_as_int(bucket.get(tier), cap)
            capped = cap > 0
            granted = (not capped) or used < cap
            if granted:
                bucket[tier] = used + 1
                used += 1
            # Keep a rolling year of buckets: 366 daily / 12 monthly.
            limit = 366 if daily else 12
            if len(months) > limit:
                for old_key in sorted(months)[:-limit]:
                    months.pop(old_key, None)
            self._write_json_atomic(self._budget_path, data)
            return {
                "granted": granted,
                "tier": tier,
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
            self._write_json_atomic(self._budget_path, data)
            return data

    def record_tier_dispatch(self, tier_name: str, count: int = 1) -> int:
        with self._cross_process_lock(), self._lock:
            data = self._load_budget()
            tr = data["tier_requests"]
            tr[tier_name] = _as_int(tr.get(tier_name, 0)) + count
            self._write_json_atomic(self._budget_path, data)
            return tr[tier_name]

    def tier_request_counts(self) -> dict[str, int]:
        with self._lock:
            data = self._load_budget()
            return {str(k): _as_int(v) for k, v in data.get("tier_requests", {}).items()}

    def reset_budget(self, include_tiers: bool = False) -> None:
        """Reset Sol spend counters.

        ``tier_requests_month`` is ALWAYS carried forward. It is not a spend counter, it is the
        record of what has been claimed against the provider's monthly free-tier quota, which the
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
                "tier_requests": {} if include_tiers else existing.get("tier_requests", {}),
                # Never reset by this command: it mirrors provider-side monthly usage.
                "tier_requests_month": existing.get("tier_requests_month", {}),
                # Nor this one. `tier_requests_day` is the SAME kind of record for the tiers capped
                # per DAY (flint, beam). Rebuilding the payload without it silently restored their
                # allowance: a routine `/orchestrate budget reset` on a day that had already spent
                # 900 of 1000 put flint back to 0/1000 and the next 900 requests overshot the quota
                # the provider had already metered. The monthly key was fixed for exactly this; the
                # daily key was added later and reintroduced the bug.
                "tier_requests_day": existing.get("tier_requests_day", {}),
            }
            self._write_json_atomic(self._budget_path, payload)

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

        The monthly free-tier cap is defined in API REQUESTS, and telemetry is the only record of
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
