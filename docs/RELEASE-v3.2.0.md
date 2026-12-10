# Release notes — v3.2.0

Historical notes for this release. They describe behaviour, not a particular deployment: provider and
model ids are the operator's choice and are not part of the release.

## Themes

**1. The UI now actually ships.** The desktop plugin is copied to
`$HERMES_HOME/desktop-plugins/orchestrate/plugin.js` and evaluated by the generated Electron process.
A day of work was invisible because only the python gateway was being restarted. Added
`scripts/sync-desktop-plugin.cjs` (with `--check`) and made it step 4 of the verification protocol.

**2. Parallel limits are enforced, not advertised.** `max_parallel_subagents` previously only fed a
description string; the dispatch ceiling came from the endpoint's `/slots`; and the in-process lease
was a boolean, so a burst could register at most one occupied slot. Now per-alias occupancy is counted,
the configured `channels` is authoritative with the endpoint as a floor, co-resident aliases on one
engine are mutually exclusive (a swap is an expensive reload), and every other alias is
advisory-only.

**3. Per-route disable.** `disabled_aliases` removes a route from the candidate map before any guard
runs, so approval, offline reroute, cap overflow, cooldown and vision promotion all skip it. Refuses to
disable the last enabled route. The approval guard no longer offers a single-shot alias as a
correction — policy-allowed is not the same as dispatchable.

**4. Billing and budget truthfulness.** Five billing classes (unmetered / request cap / usage cap /
metered / plan). The day bucket rolls at LOCAL midnight (the UTC key named tomorrow for part of each
day, so a spent allowance read as fresh). Legacy UTC usage is honoured once on upgrade, then the
fallback expires.

**5. Requests counter in the toolbar.** New `Requests` column left of `Tasks`, reading `calls` — actual
API calls, not dispatches. One child task can burn dozens of requests, so dispatch counts understated
spend.

## Defects fixed (each proven non-vacuous)

- **`JSON.stringify(null)` printed the string `"null"`** — the save status line showed
  `null → null` for every operation whose response omitted `before`/`after` (`alias_vision`,
  `route_disable`). Replaced with `saveDelta()`, 8/8 cases.
- **Disabling the paid alias broke every approval** — the fallback offered a single-shot alias, which
  `route_task` refuses unconditionally, producing "cannot run as a delegated subagent" instead of a
  message naming the toggle. Added `APPROVAL_DISPATCHABLE_ALIASES`; fixed all three selection paths.
- **Cutover marker was silently erased** — stored inside `alias_requests_day`, where `_merge_counters`
  treats every key as a bucket; a bare float is not a Mapping, so it read as `{}` forever.
- **Rollback mirror was keyed to the local day while HEAD reads UTC** and was both an output and an
  input, so summing across buckets double-counted reservations. Now UTC-keyed and max-merged.
- **`alias_rename` moved counters but not the cap period**, so a renamed day-capped alias re-opened its
  cap through the monthly window.
- **Render harness passed children as `key`** — `jsx(type, props, key)` takes children inside props, so
  every `Button`/`Popover` rendered empty and assertions about them were vacuous.
- **Oldest cap of all: models the config named did not exist on the endpoint.** Config entries carried
  invented context suffixes that the endpoint does not serve. The operator typed the CORRECT id and was
  told it was wrong, because `read_settings()` never emitted `served_models` so the validator saw an
  empty list.

## New subsystem: the request ledger

`docs/REQUEST-LEDGER.md` — an append-only record, each entry with the operator's verbatim words,
status and spec. `BUILD` means implemented and synced but unseen; `DONE` requires the operator to have
confirmed it on screen. This exists because the recurring failure mode is drift: a green suite over
behaviour nobody could see.

## Commits in this release

Five slices, each independently reviewable and each under the 500k diff cap:

1. `feat(router)` — parallel limits enforced by counted occupancy; per-route disable; approval safety.
2. `feat(gate)` — plan file integral and judge-approved; diff cap 1.6M → 500k with actionable split guidance.
3. `feat(budget)` — local-midnight day keys; bounded UTC cutover; rename carries the cap period.
4. `feat(dashboard)` — five billing classes; config-derived route rows; no zero denominators.
5. `feat(desktop)` — consolidated timeline; requests counter; null save status fixed; ledger added.

Tests travel with the subsystem they cover. The cross-layer suite is in the final slice because its
assertions only hold once every layer has landed.

## Test suite

`python -m unittest discover -s tests` — green at release (2 skipped).
