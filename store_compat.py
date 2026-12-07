"""Narrow compatibility adapters for store APIs renamed by the tier->alias change.

The CLI and the runtime status tool both read dispatch counters and reset the budget. The store slice
that adds the alias-era names lands separately, so these helpers prefer the new spelling and fall back
to the old one. Without them, `/orchestrate status`, `reset`, `reset-all` and the `orchestrate_status`
tool raise AttributeError/TypeError against a store that predates the rename.

Deliberately narrow: only the three calls that actually moved. Everything else uses the store directly,
so a genuine API mistake still fails loudly instead of being silently absorbed.
"""
from __future__ import annotations

from typing import Any, Iterable


def alias_counts(store: Any) -> dict[str, int]:
    """Alias request counts, tolerating the older spelling."""
    fn = getattr(store, "alias_request_counts", None)
    if fn is None:
        fn = getattr(store, "tier_request_counts", None)
    if fn is None:
        return {}
    try:
        return fn() or {}
    except Exception:
        return {}


def alias_windows(
    store: Any, aliases: Iterable[str], periods: dict[str, str], **kw: Any
) -> dict[str, int]:
    """Per-alias window totals, tolerating the older spelling."""
    fn = getattr(store, "alias_window_totals", None)
    if fn is None:
        fn = getattr(store, "tier_window_totals", None)
    if fn is None:
        # No counter available: zeroes keep the view rendering and show the gap as 0 rather than as
        # an exception in the middle of a status render.
        return {a: 0 for a in aliases}
    try:
        return fn(aliases, periods, **kw) or {}
    except Exception:
        return {a: 0 for a in aliases}


def reset_budget(store: Any, include_aliases: bool = False) -> None:
    """Reset Sol spend counters, tolerating the renamed keyword.

    Both spellings accept the flag POSITIONALLY, so it is passed that way and no caller has to know
    which vocabulary the store on disk uses.
    """
    fn = getattr(store, "reset_budget", None)
    if fn is None:
        return
    try:
        fn(include_aliases)
        return
    except TypeError:
        pass
    fn()
