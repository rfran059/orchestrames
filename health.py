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
        req = urllib.request.Request(
            url,
            method="GET",
            headers={"Accept": "application/json", "User-Agent": "hermes-orchestrate-probe/2.0"},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                code = getattr(resp, "status", None) or resp.getcode()
                resp.read(256)
                elapsed = int((time.monotonic() - start) * 1000)
                online = 200 <= int(code) < 500
                return ProbeResult(
                    url=url,
                    online=online,
                    status_code=int(code),
                    latency_ms=elapsed,
                    checked_at=time.monotonic(),
                    error="" if online else f"HTTP {code}",
                )
        except urllib.error.HTTPError as exc:
            elapsed = int((time.monotonic() - start) * 1000)
            online = 400 <= int(exc.code) < 500
            return ProbeResult(
                url=url,
                online=online,
                status_code=int(exc.code),
                latency_ms=elapsed,
                checked_at=time.monotonic(),
                error="" if online else f"HTTP {exc.code}",
            )
        except Exception as exc:
            elapsed = int((time.monotonic() - start) * 1000)
            return ProbeResult(
                url=url,
                online=False,
                status_code=None,
                latency_ms=elapsed,
                checked_at=time.monotonic(),
                error=f"{type(exc).__name__}: {exc}",
            )
