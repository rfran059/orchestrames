"""Fast, thread-safe, TTL-cached HTTP health probe for the local Basalt endpoint."""

from __future__ import annotations

import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass


@dataclass(frozen=True)
class ProbeResult:
    url: str
    online: bool
    status_code: int | None
    latency_ms: int
    checked_at: float
    error: str = ""


class BasaltHealthMonitor:
    """Checks whether local Basalt is responding before handing off tasks."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._cache: dict[str, ProbeResult] = {}

    def invalidate(self, url: str | None = None) -> None:
        with self._lock:
            if url is None:
                self._cache.clear()
            else:
                self._cache.pop(url, None)

    def check(
        self,
        url: str,
        *,
        timeout_s: float = 0.75,
        ttl_s: float = 15.0,
        force: bool = False,
    ) -> ProbeResult:
        now = time.monotonic()
        with self._lock:
            cached = self._cache.get(url)
            if not force and cached is not None and ttl_s > 0 and (now - cached.checked_at) < ttl_s:
                return cached

        result = self._probe_once(url, timeout_s=timeout_s)
        with self._lock:
            self._cache[url] = result
        return result

    def _probe_once(self, url: str, *, timeout_s: float) -> ProbeResult:
        start = time.monotonic()
        try:
            # Request() itself parses the URL and raises ValueError/InvalidURL on a malformed
            # basalt_health_url. It used to sit OUTSIDE the try, so a bad config value escaped from
            # check() and crashed the caller instead of reporting "offline".
            req = urllib.request.Request(
                url,
                method="GET",
                headers={"Accept": "application/json", "User-Agent": "hermes-orchestrate-probe/2.0"},
            )
        except Exception as exc:
            return ProbeResult(
                url=url,
                online=False,
                status_code=None,
                latency_ms=int((time.monotonic() - start) * 1000),
                checked_at=time.monotonic(),
                error=f"{type(exc).__name__}: {exc}",
            )
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                code = getattr(resp, "status", None) or resp.getcode()
                resp.read(256)
                elapsed = int((time.monotonic() - start) * 1000)
                # ONLY 2xx counts as ready. A 4xx previously counted as online, so a wrong path
                # (404), a bad/missing key (401/403), or a busy server (429) all caused "basalt is
                # up" to be reported and 8 subagents to be dispatched at an endpoint that could not
                # serve them. A 5xx is equally unusable. Anything else degrades to the offline
                # reroute (Flint), which is cheap and correct.
                try:
                    code_int = int(code) if code is not None else 0
                except (TypeError, ValueError):
                    code_int = 0
                online = 200 <= code_int < 300
                return ProbeResult(
                    url=url,
                    online=online,
                    status_code=code_int or None,
                    latency_ms=elapsed,
                    checked_at=time.monotonic(),
                    error="" if online else f"HTTP {code}",
                )
        except urllib.error.HTTPError as exc:
            elapsed = int((time.monotonic() - start) * 1000)
            # An HTTPError means the server answered with a non-2xx status: reachable, but not
            # ready to accept tasks. Treat it as offline so routing fails over instead of failing.
            return ProbeResult(
                url=url,
                online=False,
                status_code=int(exc.code),
                latency_ms=elapsed,
                checked_at=time.monotonic(),
                error=f"HTTP {exc.code}",
            )
        except Exception as exc:
            elapsed = int((time.monotonic() - start) * 1000)
            # Distinguish the two failures that look alike to an operator. A closed port on
            # loopback is REFUSED in microseconds; a socket that accepts nothing for the whole
            # timeout means the process is listening/accepting but not answering (wedged). Both
            # printed as "urlopen error timed out" before, which sent the investigation in the
            # wrong direction.
            reason = f"{type(exc).__name__}: {exc}"
            low = str(exc).lower()
            if isinstance(exc, TimeoutError) or "timed out" in low:
                reason = (
                    f"{reason} — the port did not answer within {timeout_s}s "
                    f"(process may be wedged, or firewalled)"
                )
            elif "refused" in low:
                reason = f"{reason} — nothing is listening on that port"
            return ProbeResult(
                url=url,
                online=False,
                status_code=None,
                latency_ms=elapsed,
                checked_at=time.monotonic(),
                error=reason,
            )
