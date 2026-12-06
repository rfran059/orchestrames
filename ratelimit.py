"""Route-level cooldowns for provider rate limits that the provider does not report up front.

The problem this exists for: Solar Mini 4.5 on the Nous free plan exposes NO usage counter. There is
no remaining-requests header, no quota endpoint, no dashboard — the only signal that the allowance is
gone is an `HTTP 429` on a real call. Without a memory of that response, the router keeps choosing
solar because it is free and "should" work, burns a request discovering the same 429, and repeats on
every subsequent dispatch. Each retry is pure cost: latency, a wasted turn for the child, and for a
free tier it can extend the block.

So a 429 is treated as a statement about the ROUTE for a window of time, not about one request.
12 hours is the shipped default: long enough that an hourly retry cannot hammer a exhausted plan,
short enough that an allowance which refills before the published reset is not lost for a whole day.

Only 429 is recorded. A 500, a timeout, or a connection refusal is a transient fault — suppressing a
route for 12 hours because the network blipped would silently downgrade every task to a paid tier.
"""
from __future__ import annotations

import contextlib
import json
import os
import time
from pathlib import Path
from typing import Any

#: How long a route stays out of rotation after a 429. 12 hours, per the operating requirement.
DEFAULT_COOLDOWN_S = 12 * 60 * 60

#: A 429 is the only status that means "this route's allowance is exhausted". Everything else is a
#: transient fault and must NOT trigger a cooldown.
RATE_LIMIT_STATUSES = frozenset({429})

_COOLDOWN_FILE = "route_cooldowns.json"


def _data_dir() -> Path:
    """Directory the cooldowns live in: the plugin's data dir, same place as budget.json."""
    override = os.environ.get("ORCHESTRATE_DATA_DIR")
    if override:
        return Path(override)
    home = os.environ.get("HERMES_HOME")
    if home:
        return Path(home) / "plugin-data" / "orchestrate"
    return Path.home() / ".hermes" / "plugin-data" / "orchestrate"


def normalise_route(provider: str | None, model: str | None) -> str:
    """Stable key for a route, tolerant of case and surrounding space.

    Keyed by BOTH provider and model: the same model id served by two providers is two different
    allowances, and cooling down one must not disable the other.
    """
    p = str(provider or "").strip().lower()
    m = str(model or "").strip().lower()
    return f"{p}/{m}" if p else m


class RouteCooldowns:
    """Persisted per-route cooldowns, safe to share between the gateway and the CLI.

    Two processes write this file (the hook that sees a 429, and a command that clears one), so the
    read-modify-write cycle takes the same cross-process file lock the budget counters use. A torn or
    lost write here means a route silently returns to rotation while still exhausted.
    """

    def __init__(self, data_dir: str | Path | None = None) -> None:
        self.data_dir = Path(data_dir) if data_dir is not None else _data_dir()
        self.path = self.data_dir / _COOLDOWN_FILE

    # ----- locking -------------------------------------------------------
    @contextlib.contextmanager
    def _lock(self):
        """Cross-process advisory lock via a sibling .lock file.

        Uses a separate lock file rather than locking the JSON itself, so a reader never blocks a
        writer for longer than the replace, and the lock survives the target being replaced.
        """
        self.data_dir.mkdir(parents=True, exist_ok=True)
        lock_path = self.path.with_suffix(".lock")
        fh = open(lock_path, "a+b")
        try:
            try:
                if os.name == "nt":
                    import msvcrt

                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            except OSError:
                pass          # lock unavailable: proceed, the write is still atomic
            yield
        finally:
            try:
                if os.name == "nt":
                    import msvcrt

                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            fh.close()

    # ----- storage -------------------------------------------------------
    def _read(self) -> dict[str, Any]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(raw, dict):
            return {}
        routes = raw.get("routes")
        return dict(routes) if isinstance(routes, dict) else {}

    def _write(self, routes: dict[str, Any]) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        payload = json.dumps({"routes": routes}, indent=2, sort_keys=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(payload, encoding="utf-8")
        os.replace(tmp, self.path)

    # ----- api -----------------------------------------------------------
    def note_rate_limited(self, provider: str | None, model: str | None,
                          cooldown_s: float = DEFAULT_COOLDOWN_S,
                          reason: str = "HTTP 429") -> dict[str, Any]:
        """Record a 429 against a route and return the cooldown that is now in force."""
        key = normalise_route(provider, model)
        if not key:
            return {}
        now = time.time()
        entry = {
            "route": key,
            "provider": str(provider or ""),
            "model": str(model or ""),
            "reason": reason,
            "until": now + float(cooldown_s),
            "recorded_at": now,
            "cooldown_s": float(cooldown_s),
        }
        with self._lock():
            routes = self._read()
            routes[key] = entry
            self._write(routes)
        return entry

    def active(self, provider: str | None, model: str | None,
               now: float | None = None) -> dict[str, Any] | None:
        """The cooldown in force for this route, or None.

        This method does NOT delete expired entries. It used to, and that was a bug: `now` exists so
        a caller can ask "is this route still cooling at time T", and a probe passing T=+13h then
        silently DELETED the record — so the very next question ("is it cooling at +11h?") answered
        False against a file the previous call had emptied. A read must not mutate. Expired entries
        are cleaned by `prune()`, which says so in its name.
        """
        key = normalise_route(provider, model)
        if not key:
            return None
        now = time.time() if now is None else float(now)
        routes = self._read()
        entry = routes.get(key)
        if not isinstance(entry, dict):
            return None
        try:
            until = float(entry.get("until") or 0)
        except (TypeError, ValueError):
            until = 0.0
        if until <= now:
            return None
        entry = dict(entry)
        entry["remaining_s"] = max(0.0, until - now)
        return entry

    def is_cooling(self, provider: str | None, model: str | None,
                   now: float | None = None) -> bool:
        return self.active(provider, model, now=now) is not None

    def prune(self, now: float | None = None) -> int:
        """Delete expired cooldowns. Returns how many were removed.

        Separate from `active` deliberately: the only place that should ever forget a cooldown is a
        call whose whole job is forgetting, so no read path can lose one by accident.
        """
        now = time.time() if now is None else float(now)
        removed = 0
        with self._lock():
            routes = self._read()
            for key in list(routes):
                try:
                    until = float((routes.get(key) or {}).get("until") or 0)
                except (TypeError, ValueError, AttributeError):
                    until = 0.0
                if until <= now:
                    routes.pop(key, None)
                    removed += 1
            if removed:
                self._write(routes)
        return removed

    def clear(self, provider: str | None = None, model: str | None = None) -> int:
        """Drop one route's cooldown, or every cooldown when both are None. Returns how many went."""
        with self._lock():
            routes = self._read()
            if provider is None and model is None:
                n = len(routes)
                self._write({})
                return n
            key = normalise_route(provider, model)
            if key in routes:
                routes.pop(key, None)
                self._write(routes)
                return 1
            return 0

    def all_active(self, now: float | None = None) -> list[dict[str, Any]]:
        """Every cooldown currently in force, newest first. For the status view."""
        now = time.time() if now is None else float(now)
        out = []
        for key in list(self._read()):
            entry = self.active(*_split_route(key), now=now)
            if entry:
                out.append(entry)
        out.sort(key=lambda e: e.get("until", 0), reverse=True)
        return out


def _split_route(key: str) -> tuple[str, str]:
    """Inverse of normalise_route for entries stored only as a key."""
    if "/" in key:
        provider, _, model = key.partition("/")
        return provider, model
    return "", key


def note_from_http_status(status: int | None, provider: str | None, model: str | None,
                          data_dir: str | Path | None = None,
                          cooldown_s: float = DEFAULT_COOLDOWN_S) -> dict[str, Any] | None:
    """Apply a cooldown when *status* is a rate limit. No-op for every other status.

    This is the single entry point a hook should call: it encodes the decision that ONLY 429 cools a
    route down, so no caller has to re-implement that rule and get it wrong for a 503.
    """
    try:
        code = int(status) if status is not None else 0
    except (TypeError, ValueError):
        return None
    if code not in RATE_LIMIT_STATUSES:
        return None
    return RouteCooldowns(data_dir).note_rate_limited(
        provider, model, cooldown_s=cooldown_s, reason=f"HTTP {code}")
