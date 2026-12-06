"""Command Code billing. READ FROM THE PROVIDER, not computed.

THE ARITHMETIC HERE WAS WRONG REPEATEDLY, so it is no longer the primary source. It produced $9.35
and 4488 calls while /v1/usage/summary reported $6.49 and 6582 calls for the same billing period.
The provider already publishes the authoritative figures; `fetch_summary()` reads them and everything
else is a fallback for when the call fails.

The original (now false) premise, kept so the fallback can be judged:
it bills per token at a published rate
card and the plugin already records `in_new` / `cache_read` / `out` for every call. That combination
is enough to compute what a period actually cost, which is more useful than a credit balance anyway:
it answers "what have I spent this week" and "am I near the cap", not just "some number remains".

TWO THINGS MAKE THE ARITHMETIC NON-OBVIOUS, and getting either wrong misstates spend by up to 2.5x:

1. PEAK PRICING. DeepSeek models are billed at double the sticker rate during peak. Peak is
   01:00-04:00 and 06:00-10:00 UTC, Monday to Friday only (7h/day); the other 17 hours and the whole
   weekend are off-peak. Every advertised rate is the OFF-PEAK rate. So each call must be priced by
   its own timestamp, not at one flat rate.

2. THE MEMBER DISCOUNT. This account pays 40% of list (60% off), applied to the list rate *before*
   the peak multiplier, so a peak member call costs 2 x 0.4 = 0.8x the off-peak list rate.

   SCOPE, and why the provider's Usage page reads higher: this prices only the calls Command Code
   bills AND that Hermes recorded in its own telemetry. Work done outside a Hermes session (the
   `cmd` CLI directly, other tools) is invisible here, and the free tiers (flint, beam) bill at $0
   so they are not priced. The number is a floor on spend, not a reconciliation against the
   provider.

Rates are per 1M tokens and are off-peak list, straight off commandcode.ai's pricing page.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Mapping

# Off-peak LIST rates per 1M tokens, from commandcode.ai/docs/resources/pricing-limits.
# Peak is exactly 2x for the DeepSeek V4 family; kept as a multiplier so a model with a different
# ratio can override it rather than needing a second table.
LIST_RATES: dict[str, dict[str, float]] = {
    "deepseek/deepseek-v4.1-flash": {"in": 0.15, "out": 0.60, "cache": 0.003},
    "deepseek/deepseek-v4-pro": {"in": 0.66, "out": 1.98, "cache": 0.02},
    "deepseek/deepseek-v4-flash": {"in": 0.15, "out": 0.60, "cache": 0.003},
    "deepseek/deepseek-v4.1-flash-fast": {"in": 0.16, "out": 0.58, "cache": 0.02},
}

#: How the provider meters chain-of-thought. False = reasoning is billed on TOP of `out` (the
#: convention that reconciles with the provider's own Usage page here); True = it is already counted
#: inside completion tokens. The ledger cannot distinguish these, so this is a declared assumption.
REASONING_IN_OUTPUT = False

#: Peak charges double. Verified against the published peak table for the V4 family.
PEAK_MULTIPLIER = 2.0

#: GOAT / MOAT member rate: 60% off list. The user's plan.
MEMBER_DISCOUNT = 0.40  # multiplier on list -> what the member actually pays

#: Peak windows in UTC, Monday-Friday only. (start_hour_inclusive, end_hour_exclusive)
PEAK_WINDOWS_UTC: tuple[tuple[int, int], ...] = ((1, 4), (6, 10))

PER_MTOK = 1_000_000


def is_peak(when: datetime) -> bool:
    """True when *when* falls in a peak window.

    Peak is Mon-Fri only: the weekend is entirely off-peak regardless of hour, which is a large
    difference (48 of 168 hours) and the reason a blanket "is it 01:00-10:00" check overcharges.
    """
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    utc = when.astimezone(timezone.utc)
    if utc.weekday() >= 5:  # Saturday=5, Sunday=6
        return False
    return any(start <= utc.hour < end for start, end in PEAK_WINDOWS_UTC)


def call_cost(
    model: str,
    in_new: int,
    cache_read: int,
    out: int,
    *,
    when: datetime,
    member: bool = True,
    reasoning: int = 0,
    cache_write: int = 0,
    reasoning_in_output: bool = False,
) -> float:
    """USD for one call. Unknown models return 0.0 and are reported separately, never guessed.

    REASONING IS PRICED ON TOP OF `out`. This is a BELIEF ABOUT THE PROVIDER'S METER, not something
    the token ledger can prove: in this deployment `reasoning` never exceeds `out`, which is
    consistent both with reasoning being billed separately and with it already sitting inside
    `completion_tokens`. There is no output cap visible in the data to separate them.

    The reason for choosing "separate" is reconciliation: at published LIST rates this convention
    puts month-to-date usage at the percentage the provider's own Usage page reports, while treating
    reasoning as included lands visibly low. Pass `reasoning_in_output=True` to flip it — if a
    future month drifts against the provider, that flag is the thing to change, not the rates.

    CACHE WRITES are priced at the input rate when a provider reports them; this rate card
    publishes no separate cache-write rate for the DeepSeek V4 family.
    """
    rates = LIST_RATES.get(str(model or "").strip().lower())
    if not rates:
        return 0.0
    mult = PEAK_MULTIPLIER if is_peak(when) else 1.0
    if member:
        mult *= MEMBER_DISCOUNT
    return (
        (max(0, int(in_new or 0)) / PER_MTOK) * rates["in"] * mult
        + ((max(0, int(out or 0)) + (0 if reasoning_in_output else max(0, int(reasoning or 0))))
           / PER_MTOK) * rates["out"] * mult
        + (max(0, int(cache_read or 0)) / PER_MTOK) * rates["cache"] * mult
        + (max(0, int(cache_write or 0)) / PER_MTOK) * rates["in"] * mult
    )


def _ts_to_dt(value: Any) -> datetime | None:
    try:
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    except (TypeError, ValueError, OSError):
        return None


def _api_call_count(rows: Iterable[Mapping[str, Any]]) -> int:
    """Total api_call rows, so the priced and unpriced buckets sum to it by construction."""
    return sum(
        1 for r in rows
        if str(r.get("type") or "api_call") == "api_call"
        and _ts_to_dt(r.get("ts")) is not None
    )


def _list_only(rows: Iterable[Mapping[str, Any]], start: datetime, now: datetime,
               model_prefix: str) -> float:
    """Cost of the same calls at LIST price with no member discount, for reconciliation."""
    total = 0.0
    for row in rows:
        model = str(row.get("model") or "")
        if not model.lower().startswith(model_prefix):
            continue
        when = _ts_to_dt(row.get("ts"))
        if when is None or when < start or when > now:
            continue
        total += call_cost(
            model,
            int(row.get("in_new") or 0),
            int(row.get("cache_read") or 0),
            int(row.get("out") or 0),
            when=when,
            member=False,
            reasoning=int(row.get("reasoning") or 0),
            cache_write=int(row.get("cache_write") or 0),
        )
    return total


USAGE_PATH = "/v1/usage/summary"


def fetch_summary(
    model: str = "deepseek/deepseek-v4.1-flash",
    *,
    api_base: str = "https://api.commandcode.ai",
    api_key: str | None = None,
    timeout: float = 20.0,
) -> dict[str, Any] | None:
    """The provider's OWN usage figures for the current billing period, or None.

    Returns exactly what /v1/usage/summary reports, untouched: totalCount (requests), totalCost
    (USD), totalTokensIn/Out, periodStart, periodBasis. No unit conversion, no rate maths. That is
    the point — computed spend disagreed with this endpoint by 44% and the endpoint is right.
    """
    import json as _json
    import urllib.error
    import urllib.request
    if not api_key:
        try:
            from . import _noop  # type: ignore  # noqa: F401
        except Exception:
            pass
        return None
    url = api_base.rstrip("/") + USAGE_PATH + "?model=" + model
    req = urllib.request.Request(url, headers={
        "Authorization": f"Bearer {api_key}",
        "Accept": "application/json",
        "User-Agent": "hermes-agent",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = _json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError, _json.JSONDecodeError):
        return None
    if not isinstance(body, dict) or "totalCost" not in body:
        return None
    return body


def summarise_from_provider(summary: Mapping[str, Any]) -> dict[str, Any]:
    """Shape /v1/usage/summary into the dict the dashboard card expects."""
    def f(key: str) -> float:
        try:
            return float(summary.get(key) or 0)
        except (TypeError, ValueError):
        
            return 0.0
    return {
        "available": True,
        "source": "provider",
        "usd_month_list": round(f("totalCost"), 4),
        "usd_month_member": round(f("totalCost"), 4),
        "calls_month": int(f("totalCount")),
        "calls_5h": None,
        "tokens_in": int(f("totalTokensIn")),
        "tokens_out": int(f("totalTokensOut")),
        "period_start": summary.get("periodStart"),
        "period_basis": summary.get("periodBasis"),
        "success_rate": summary.get("successRate"),
        "failed_count": int(f("failedCount")),
    }



def summarise(
    rows: Iterable[Mapping[str, Any]],
    *,
    now: datetime | None = None,
    member: bool = True,
    model_prefix: str = "deepseek/",
) -> dict[str, Any]:
    """Cost rollup over telemetry rows for one model family.

    Returns the rolling 5-hour, rolling 24-hour and 7-day windows plus the calendar month, because
    Command Code enforces all of them and a single monthly figure would hide a window that is about
    to bite.
    """
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    five_h_start = now - timedelta(hours=5)
    week_start = now - timedelta(days=7)

    buckets = {
        "month": 0.0, "week": 0.0, "window_5h": 0.0, "last_24h": 0.0,
    }
    tokens = {"in_new": 0, "cache_read": 0, "out": 0}
    calls = 0
    peak_calls = 0
    unknown_models: set[str] = set()
    month_calls = 0

    for row in rows:
        model = str(row.get("model") or "")
        if not model.lower().startswith(model_prefix):
            continue
        when = _ts_to_dt(row.get("ts"))
        if when is None:
            continue
        cost = call_cost(
            model,
            int(row.get("in_new") or 0),
            int(row.get("cache_read") or 0),
            int(row.get("out") or 0),
            when=when,
            member=member,
            reasoning=int(row.get("reasoning") or 0),
            cache_write=int(row.get("cache_write") or 0),
        )
        if cost == 0.0 and model not in LIST_RATES:
            unknown_models.add(model)
            continue
        calls += 1
        if is_peak(when):
            peak_calls += 1
        if when >= week_start:
            buckets["week"] += cost
        if when >= five_h_start:
            buckets["window_5h"] += cost
        if when >= now - timedelta(hours=24):
            buckets["last_24h"] += cost
        if when >= month_start:
            buckets["month"] += cost
            month_calls += 1
            for key in tokens:
                tokens[key] += int(row.get(key) or 0)

    return {
        "member": member,
        # Same tokens at list price, no member discount. The gap between this and usd_month is the
        # GOAT discount, and the provider's Usage page is closer to this number.
        "usd_month_list": round(_list_only(rows, month_start, now, model_prefix), 4),
        "calls_total": calls,
        "calls_month": month_calls,
        "peak_calls_month": sum(
            1 for r in rows
            if str(r.get("model") or "").lower().startswith(model_prefix)
            and (_ts_to_dt(r.get("ts")) or now) >= month_start
            and is_peak(_ts_to_dt(r.get("ts")) or now)
        ),
        "usd_month": round(buckets["month"], 4),
        "usd_week": round(buckets["week"], 4),
        "usd_window_5h": round(buckets["window_5h"], 4),
        "usd_last_24h": round(buckets["last_24h"], 4),
        "tokens_month": tokens,
        "unknown_models": sorted(unknown_models),
        # Calls on models this module has no rate card for. Not a cost and not a defect: the free
        # tiers bill at zero and the local Basalt / Codex plan models are not Command Code spend at
        # all. Counted so the priced figure is not mistaken for the whole traffic.
        "calls_unpriced": max(0, _api_call_count(rows) - calls),
        "now": now.isoformat(),
    }
