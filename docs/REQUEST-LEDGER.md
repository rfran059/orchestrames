# Orchestrate — Request Ledger & Build Plan

## Current status index

**Read this screen first.** It is an INDEX, not history: every line below restates what an entry further
down says and introduces no new claim. It is deliberately NOT the per-request status table — that one lives
in `## Requests`.

| Item | Now |
|---|---|
| **Current candidate** | **ONE**: commit `1217728` **plus its pending uncommitted fix**. Nothing earlier is a candidate. R40's 835-test tree, R41's tree, the 881/823/741 trees and `7c23cca` are HISTORICAL and bound to their own trees (R43.1) |
| **Release state** | **No release verdict exists for this candidate.** `origin/main` is at `7c23cca`; `1217728` is local. **Nine commits (`6100a92`..`7c23cca`) were pushed before any release verdict, on operator instruction** — recorded, not approved (R42.3, R43.1) |
| **Open findings — round 14** | (1) `INTEGRATION.md` §5's preflight overclaimed -> three steps (PRELIMINARY / EFFECTIVE / CONTROL PAIR) with the evidence actually run, and the claim narrowed to `terminal` + `execute_code` (R43.2, `INTEGRATION.md` §5.1–§5.2). (2) This ledger's index was stale and its dispatch statements disagreed with the wiring -> **R43.3 is the ONE dispatch acceptance contract**. (3) A truncated ledger cannot be reviewed -> this block, plus R43.4's tree-bound proof rule |
| **Slice policy** | One root cause per slice (R42.2). The `1217728` slice is a recorded EXCEPTION carrying five fixes, with its reason stated in R43.1 |
| **Dispatch contract** | exact `dispatch_id` pairs only; legacy id-less rows are `unverified` — no remedy, counting as neither pass nor contradiction; acknowledgements bind exact ids and are revalidated at write time. One contract: **R43.3** |
| **Verification status of the pending fix** | `BUILD` at most. The fix is uncommitted and its tree was under edit while this was written; nothing in round 14 is `VERIFIED-LIVE`, and O1–O4 remain OPEN |

---

**Purpose.** This file is the single source of truth for everything the operator has asked for.
Every request gets an entry. New requests are APPENDED, never lost. Status is one of:

| Status | Claim scope | Evidence required |
|---|---|---|
| `TODO` | Requested, not started | — |
| `BUILD` | Implemented in source only | Code exists. No verification of any kind. **Never** a claim that it works |
| `VERIFIED-MARKUP` | Rendered UI says the right thing | The deployed copy (`desktop-plugins/orchestrate/plugin.js`) renders it. Proves text/structure, NOT backend behaviour |
| `VERIFIED-TEST` | The rule is encoded and pinned | A named unit test that passes. Mutation-checking is REQUIRED only where this ledger's mutation table records one; otherwise the row says `test-only` and does not claim non-vacuity |
| `VERIFIED-LIVE` | The RUNNING system did it | Read from the running gateway or real plugin data. Required for any backend behaviour claim |
| `DONE` | Implemented AND operator-confirmed | Deployed artifact + the operator has seen it work. The only status that closes a request |

**One status per claim, and the lowest applicable wins.** A row that has both markup and a test is
`VERIFIED-TEST`; a row whose backend behaviour was observed through the gateway is `VERIFIED-LIVE` even
if nobody clicked the button. Do not upgrade a row on the strength of a different kind of evidence than
its claim requires, and never write `VERIFIED-LIVE` for something only rendered.

**A `VERIFIED-MARKUP` row covers the RENDER ONLY.** Several rows below describe backend effects in the
same sentence — a save being refused, a validator accepting a model, an endpoint being probed, settings
persisting, an alias being dispatchable, a cap being enforced. **None of those are covered by markup.**
Unless a row also carries `VERIFIED-LIVE` or `VERIFIED-TEST`, treat its backend half as `BUILD` (open).
This applies to R1, R4, R14, R15, R17, R20 and R30, not only to R1.

**Operator confirmations already on record are preserved below** (R2, R3), and each states exactly what
was confirmed — not a blanket "it works".

**Rule (learned the hard way):** a green test suite is NOT evidence a request shipped. The desktop
UI runs `plugin.js` inside the **Electron process**, which is separate from the python gateway.
Restarting the gateway does NOT reload the UI. Verify against `desktop-plugins/orchestrate/plugin.js`
and the running Electron start time, or the change is invisible to the operator no matter how green
the tests are.

---

## Deployment reality (read this before claiming anything works)

| Layer | Path | Loaded when |
|---|---|---|
| Desktop UI | `desktop-plugins/orchestrate/plugin.js` (copied from `plugins/orchestrate/desktop/plugin.js`) | **Hermes Desktop app start** — NOT on gateway restart |
| Dashboard API | `dashboard/plugin_api.py` | Gateway start |
| Python hooks/tools | `__init__.py`, `delegation.py`, `settings.py`, ... | Gateway start |

---

## Requests
**Requests are append-only; corrections are recorded, never rewritten in place.** There are THREE
records and only two are authoritative — stating which is which is the point of this section:

| Record | Authoritative for | NOT authoritative for |
|---|---|---|
| `git show 2ff31e1:docs/REQUEST-LEDGER.md` | the ORIGINAL wording of R1–R30 | current status, current criteria |
| the live index below | CURRENT status, criteria and evidence pointers | original wording |
| `docs/REQUEST-LEDGER-ARCHIVE.md` | nothing | anything — it is a revised derivative, and its own header says its inventory is incomplete |

A request text is never edited to reflect a later decision; the correction is added as a new statement
in the index or in a judge-review round (R31–R33 are the append-only record of those corrections).

**The canonical original is a git revision, not a rewritten file.** Before the index was extracted, the
verbatim R1–R30 text lived in `docs/REQUEST-LEDGER.md` at commit `2ff31e1`, which is reachable and
unchanged. That commit — not `REQUEST-LEDGER-ARCHIVE.md` — is the immutable pre-move record:

    git show 2ff31e1:docs/REQUEST-LEDGER.md

`REQUEST-LEDGER-ARCHIVE.md` is a DERIVATIVE, revised and non-exhaustively inventoried; the archive's own
header says so. It is therefore historical colour, never the authoritative source for a request's
original wording. The index above is the authoritative view of CURRENT status; the commit is the
authoritative record of what was ORIGINALLY asked. A check that the referenced revision still resolves
and is unchanged is the honest form of the append-only requirement — a rewritten copy cannot satisfy it,
which is why this is stated as a git-pinned baseline rather than claimed as byte-preservation in-file.

| Request | Subject | Status |
|---|---|---|
| R1 | Config page: route disable toggle | `VERIFIED-MARKUP` (backend open) |
| R2 | Toolbar: request counter left of Tasks | `VERIFIED-MARKUP`, operator confirmed "requests show" |
| R3 | Remove underscores from labels / tags | `VERIFIED-MARKUP`, operator confirmed |
| R4 | Vision toggle shows broken text | `VERIFIED-MARKUP` (backend open) |
| R5 | Remove `(sol)` from the judge label | `VERIFIED-MARKUP` |
| R6 | Combine Timeline and Gates | `VERIFIED-MARKUP` |
| R7 | Blurred loading phase on first display | `VERIFIED-MARKUP` |
| R8 | Config layout is clunky / redundant settings | `VERIFIED-MARKUP` — PASS CONDITION: the role/fallback lanes render as ONE horizontal chain with arrows (routing left-to-right, plus a Basalt-offline arrow), provider AND model are editable per row, vision/text is a clickable toggle, and the monthly-cap field is gone from Config (it lives in Budget). No per-row cap duplication remains |
| R9 | Thin divider between Sol and DeepSeek usage | `VERIFIED-MARKUP` |
| R10 | Routes must show even if never called | `VERIFIED-MARKUP` |
| R11 | Billing must distinguish whose cap is whose | `VERIFIED-MARKUP` |
| R12 | Endpoint owns context/model/parallelism | `VERIFIED-LIVE` **for the CONTEXT claim only** — `effective_context_length('qwen4') -> (262144,'endpoint')` read from the gateway. Model-ownership and parallelism are `BUILD` (not separately observed) |
| R13 | Plan file is integral, judge-approved | `VERIFIED-TEST` — approval binds to path + fingerprint (content-only for legacy pathless rows). Tests: a plan whose body changed after approval is NOT accepted; a DELETED governed plan is a VETO, not a silent skip; a truncated plan cannot be approved. Named proof: `tests/` plan-approval cases listed in R33/R31 |
| R14 | Status line printed `null -> null` | `VERIFIED-MARKUP` (backend open) |
| R15 | Cannot change a local alias model via Config | `VERIFIED-MARKUP` (backend open) |
| R16a | Parallel ceiling for the LOCAL aliases (qwen4, swift) | `VERIFIED-TEST` — `tests/test_parallel_limit_enforced.py` proves the per-alias ceiling on the real admission path and qwen4/swift mutual exclusion. SCOPE: local aliases only — it says nothing about beam, flint, solar or deepseek |
| R16b | A FIFTH direct deepseek dispatch is refused | `TODO` — NOT implemented. No source, no test, no live observation, so it is not `BUILD` and not `VERIFIED-TEST` |
| R17 | Context must be dynamic per model | `VERIFIED-MARKUP` (backend open) |
| R18 | Solar cap renders as "273/0" | `VERIFIED-TEST` — an uncapped alias renders `no cap`, never `273/0`. Test: the R18 no-cap aggregate case in `tests/test_orchestrate.py` (TestDashboardAggregate) |
| R19 | Glyph named in overview but absent from Config | `VERIFIED-MARKUP` |
| R20 | Compression provider/model user-settable | `VERIFIED-MARKUP` (backend open) |
| R21 | No separate fallback-judge listing | `VERIFIED-MARKUP` |
| R22 | Overview: aux routes and roles interleaved | `VERIFIED-MARKUP` |
| R23 | Vision should not be a column | `VERIFIED-MARKUP` |
| R24 | Daily cap resets at LOCAL midnight, not UTC | `VERIFIED-TEST` — `test_the_daily_cutoff_is_local_midnight_not_utc_midnight` and `test_the_daily_window_counts_exactly_the_rows_at_or_after_local_midnight` in `tests/test_one_usage_number.py`. Scope: both tests PIN the zone; the two day-key tests that compare live local vs UTC are skipped when those agree, so the upgrade path is pinned only when the host's dates diverge |
| R25 | Budget counts pre-cap dispatches in the cycle | `VERIFIED-TEST` — `test_budget_counts_pre_cap_dispatches_within_the_cycle` in `tests/test_orchestrate.py` |
| R26 | Failed/completed dispatches section | `VERIFIED-MARKUP` |
| R27 | Spacing and persistent header/button bar | `VERIFIED-MARKUP` — PASS CONDITION: the header/button bar stays visible while the panel body scrolls, and inter-section spacing uses one scale with no doubled gaps. Proves the RENDER only; nothing here observes scroll behaviour in a live browser |
| R28 | More health checks | `BUILD` — see the check contract below |
| R29 | Routes must show current routes only | `VERIFIED-MARKUP` |
| R30a | A draft over the diff cap is REFUSED | `VERIFIED-TEST` — threshold `DEFAULT_MAX_DIFF_CHARS = 500_000` (minimum 40_000), enforced in the release gate; an oversized draft is refused with an instruction to split by subsystem. Test: the release-gate size test asserts refusal at the threshold |
| R30b | The work is DELIVERED as several smaller reviewed commits | `TODO` — NOT delivered. Every `Ran ...` figure this row ever described is HISTORICAL and bound to its own tree; NONE of them is the current candidate: SLICE 1 ran `Ran 741 tests, OK` on the round-5 tree; the round-8 tree ran 823 and the round-9 tree ran 881. The 881 tree still contained the Config-page rework, which is NOT in this candidate (those tests were shelved before the accounting-only tree was measured), so 881 is not comparable with it. The 835-test run belongs to the round-11 accounting-only tree recorded in **R40**, which is HISTORICAL. **The CURRENT candidate is `1217728` plus its pending fix — R43.1, not R40** — and commits HAVE been made since: `1217728` is local, `origin/main` is `7c23cca`, and nine commits were pushed before any release verdict on operator instruction (R42.3, R43.1). SLICE 2 remains dashboard/commands/desktop-UI + cross-layer tests + README |

**Required checks — the ACTUAL 23 registered ids** (read from `dashboard/_aggregate.py`, so this list is
verifiable rather than asserted). Pass/fail uses one rule everywhere: **pass = the invariant is
demonstrated**, **fail = it is contradicted**, and evidence that cannot be read is reported as
**unverified** in the detail suffix, never counted as a pass. `advisory` rows are reported but block
nothing.

| Check | Asserts |
|---|---|
| `ledger_present` | the ledger file exists and parses; without it every counter is fiction |
| `data_dir_writable` | the plugin can write its own state |
| `aliases_have_models` | every alias resolves to a model id |
| `alias_in_ladder` | every alias is reachable somewhere in the ladder |
| `ladder_aliases_exist` | the ladder names only configured aliases |
| `ladder_unique` | no alias appears twice in the ladder |
| `roles_resolve` | every role (scout/worker/coder/thinker/specialist/reviewer) maps to a live alias |
| `routes_fully_described` | each route carries provider, model, context and vision facts |
| `disabled_routes` | a disabled route is skipped, not silently attempted |
| `vision_not_on_text_only` | an image task is never dispatched to a text-only alias |
| `local_aliases_are_exclusive` | qwen4 and swift are never held simultaneously |
| `no_banned_local_profiles` | no banned local profile is served |
| `no_banned_profile_resident` | a banned profile is not resident on the rig |
| `local_models_served` | the endpoint serves the models the config claims |
| `free_aliases_metered` | a free alias's usage is actually counted |
| `billing_classes_valid` | every alias maps to a known billing class |
| `quota_not_overshot` | no capped alias exceeded its window |
| `cap_counter_advancing` | a capped alias with in-window routes has an in-window counter |
| `dispatch_matches_stop` | every displayed dispatch has a completion event. **SUPERSEDED IN PART by R43.3 — that entry is the ONE contract.** Pairing is now exact `dispatch_id` only; the order-based sentence in this cell describes a build that is not this one. Kept verbatim as the record of what was claimed then. PAIRING GRACE: staleness uses `min(LEGACY_PAIRING_GRACE_MIN, configured)`, so the fixed 90-minute heuristic is never LOOSER than the panel. OPEN, reason stated: when the configured grace is SHORTER than 90m, a candidate fresh at the stop's instant may already be a displayed gap and FIFO would credit its stop to an older route. A current-clock guard broke four ordinary completion cases, so
code and ledger state the limit rather than claim one. Order-based pairings disclose `paired by order` |
| `subagent_status_recorded` | a dispatched child recorded a terminal status |
| `lane_reason_recorded` | each dispatch recorded why it took its lane |
| `commit_after_release` | no commit happened without a release verdict |
| `evidence_sufficient` | a SAMPLE-SIZE check only: at least 20 routed dispatches. It reports THAT the sample is small; it does not make any other check's result meaningless, and it validates no status claim itself |

**Pass / fail / unverified — per outcome, because "completions >= displayed" does not describe what
the implementation actually does.** **SUPERSEDED IN PART by R43.3, which is the ONE dispatch contract:** the
order-based fallback and the acknowledgement-by-count described in this subsection are not what the current
wiring does, and the table below is kept as the record of the earlier contract. `dispatch_matches_stop` pairs
by EXACT `dispatch_id` (R43.3); the three-verdict vocabulary this subsection defines still holds and is what
R43.3 restates as the acceptance rule.

- `verdict: "demonstrated"` — the invariant is ESTABLISHED.
- `verdict: "contradicted"` — the invariant is VIOLATED.
- `verdict: "unverified"` — the check could not establish the invariant (no sample, no in-window
  traffic). **Neither a pass nor a failure.**

**`verdict` is the authoritative outcome.** The two compatibility flags are separate and must not be
read as outcomes:

- `ok` answers only "is this a DEFECT?" — `false` exactly when `verdict == "contradicted"`. An
  unverified row is `ok: true` because nothing is broken; the distinction is in `verdict`.
- `advisory` says the row does not BLOCK top-level health. It can accompany any verdict, so
  `advisory: true` never implies "passed" and an advisory contradiction is visible in the totals
  without flipping the board.

**Aggregate behaviour.** `failed` counts only NON-ADVISORY contradictions (they drive `ok`/`status`);
`contradicted_total` counts every contradiction including advisory ones; `passed` counts only
`demonstrated`; `unverified` counts only unverified. `verdict_totals` reports all three. `status` is
`ok` with no non-advisory contradiction, `warn` with one or two, `fail` above that.

The sample-floor rule: below 20 routed dispatches, `evidence_sufficient` is `unverified` — it asserts
only that the sample is too small to support any status claim, and does not certify the statuses.

| Situation | Verdict | Why |
|---|---|---|
| Every displayed route has its own completion, paired by id | `demonstrated` | exact, nothing inferred |
| Routes paired by arrival order, none left over | `demonstrated`, detail says `paired by order` | pairings are inferences and the detail says so |
| A displayed route has no completion, past the grace window | `contradicted` | genuine loss |
| A displayed route is inside the grace window | `demonstrated` with `N in flight` | running work is evidence, not a defect |
| A completion's route is outside the displayed cohort | `demonstrated`, detail says `N on routes no page displays` | named, not hidden |
| A completion could belong to more than one route | `contradicted` if that ambiguity LEFT a displayed gap; the detail always reports the count | an unresolved gap must not read as resolved |
| A route or stop has an undateable/oversized timestamp | `contradicted` | unverifiable evidence is not a pass |
| An acknowledgement retires a route that existed at its timestamp | `demonstrated` for those routes | bounded to routes existing then |
| No dispatches recorded yet | `unverified` | nothing to demonstrate |

`cap_counter_advancing` follows the same three-verdict shape: `ok: true` when a capped alias with
in-window routes has a non-zero counter for that SAME window; `ok: false` when the counter is zero there
(never counted, or advanced before and stopped); `advisory: true` with `no in-window traffic to judge`
when there are no routes in the window — NO EVIDENCE, explicitly not a pass. Each row above has a named
case in `tests/test_invariant_checks_are_honest.py`.

Coverage, stated so one check cannot appear in both groups. WITH a named individual test, and nothing
else: `dispatch_matches_stop`, `cap_counter_advancing`, `subagent_status_recorded`. Those are the only
checks pinned by a dedicated test in `tests/test_invariant_checks_are_honest.py` /
`tests/test_one_usage_number.py`. Everything else — including `quota_not_overshot` and
`billing_classes_valid`, which HAVE a stated fixture below but no individual test — is WITHOUT one. Each
row below states the fixture and the expected verdict for each branch, so "open" is actionable rather
than a vague admission:

| Check | Needed fixture | Expected verdicts | Blocks? |
|---|---|---|---|
| `ledger_present` | MISSING ledger file; UNREADABLE file (permission denied); file with one malformed JSON line | missing -> `contradicted`; unreadable -> `contradicted`; malformed line skipped with the count reported -> `demonstrated` | yes |
| `data_dir_writable` | MISSING directory (cannot be resolved); UNREADABLE directory (permission denied); UNWRITABLE directory (read-only) | missing -> `contradicted`; unreadable -> `contradicted`; unwritable -> `contradicted` | yes |
| `aliases_have_models` | alias with an empty `model`; alias with a malformed model string | both `contradicted` | yes |
| `alias_in_ladder` | alias configured but absent from every rung | `contradicted` | yes |
| `ladder_aliases_exist` | a rung naming an unconfigured alias | `contradicted` | yes |
| `ladder_unique` | the same alias on two rungs | `contradicted` | yes |
| `roles_resolve` | a role mapped to a disabled alias; a role with no mapping | disabled -> `contradicted`; unset -> `unverified` | yes |
| `routes_fully_described` | a route missing provider; missing context; missing vision fact | each `contradicted` | yes |
| `disabled_routes` | one disabled route; all routes disabled | one -> `demonstrated`; all -> `contradicted` with the refusal reason | yes |
| `vision_not_on_text_only` | an image task aimed at a text-only alias | rerouted -> `demonstrated` carrying `vision_rerouted`; dispatched anyway -> `contradicted` | yes |
| `local_aliases_are_exclusive` | qwen4 and swift both leased at once | `contradicted` | yes |
| `no_banned_local_profiles` / `no_banned_profile_resident` | a banned profile named; a banned profile resident | each `contradicted` | yes |
| `local_models_served` | endpoint serving a model the config does not declare | `contradicted` | yes |
| `free_aliases_metered` | a free alias with dispatches and no counter movement | `contradicted` | yes |
| `billing_classes_valid` | an alias with no billing class; an unknown class | each `contradicted` | yes |
| `quota_not_overshot` | one request past the cap; a degraded usage read | over -> `contradicted`; degraded -> `unverified` | yes |
| `commit_after_release` | a commit with no release verdict; a matching verdict | absent -> `contradicted`; present -> `demonstrated` | yes |
| `lane_reason_recorded` | a dispatch whose lane is recorded with NO reason; one with a reason | missing -> `contradicted`; present -> `demonstrated` | yes |

**Three kinds of check, and the exceptions belong to the RULES, not to prose elsewhere.** Conflating
them is how "I could not read the evidence" became either a pass or a false defect:

| Kind | Checks | Unreadable / missing input -> | Why |
|---|---|---|---|
| READABILITY of a resource | `ledger_present`, `data_dir_writable` | `contradicted` | the missing, unreadable or unwritable resource IS the defect. These are the ONLY checks where unreadable evidence is a contradiction, and each of the three conditions has its own fixture above (missing / unreadable / unwritable), not one read-only fixture standing in for all three. |
| LEDGER-dependent | the route/stop/usage checks | `unverified` when the LEDGER ITSELF cannot be read | the subject is unknown: an unreadable ledger is never a pass and never a contradiction for these rows. A row that IS read and is unusable (an undateable or oversized route/stop timestamp) is a `contradicted` datum, not an unreadable source — see the pairing table above. |
| SETTINGS- or ENDPOINT-only | `aliases_have_models`, `alias_in_ladder`, `ladder_*`, `roles_resolve`, `routes_fully_described`, `disabled_routes`, `local_*`, `billing_classes_valid` | judged from their OWN evidence | an unreadable LEDGER does not make a settings check unverified, and a settings defect is still a contradiction. |

So the verdict vocabulary is exactly: `demonstrated` (established), `contradicted` (violated),
`unverified` (could not be established). `ok: false` iff `verdict == "contradicted"`; `unverified`
is `ok: true` and `advisory: true`. The distinction is between an UNREADABLE SOURCE and UNUSABLE
EVIDENCE: for `ledger_present` / `data_dir_writable` the missing, unreadable or unwritable resource
is itself the defect (`contradicted`); for a LEDGER-dependent check an unreadable ledger is
`unverified`; but a datum that was read and cannot be placed (an undateable route/stop timestamp) is
`contradicted`. These exceptions live in this rules table, not in prose elsewhere.

**Sample-size-sensitive checks — the verdict AND the advisory flag, at 19 and 20 displayed routes.**
The two are independent: `advisory` is forced TRUE for any `unverified` row regardless of sample size,
so "at or above 20" does not by itself mean non-advisory.

| Check | Verdict | 19 routes | 20 routes |
|---|---|---|---|
| `evidence_sufficient` | `unverified` below 20, `demonstrated` at/above | `unverified` | `demonstrated` |
| (its `advisory` flag) | always `advisory: true`, at BOTH sizes — the implementation passes `advisory=True` unconditionally | `advisory: true` | `advisory: true` |
| `dispatch_matches_stop` | `unverified` when nothing routed; otherwise per evidence | any verdict advisory | `contradicted` NON-advisory and BLOCKS; `unverified` still advisory and does not block |
| `cap_counter_advancing` | `unverified` when there is no capped in-window traffic; otherwise per evidence | any verdict advisory | `contradicted` NON-advisory and BLOCKS; `unverified` still advisory and does not block |

So: unverified stays advisory at BOTH sizes, and only a CONTRADICTION at or above 20 blocks for these two
checks. Every other check in the table above is independent of sample size and blocks whenever
contradicted. (An earlier version of this paragraph said the advisory flag was simply false at 20+, and
that `evidence_sufficient` was the only sample-sensitive row; both were wrong.)

## R31/R32 — Judge review rounds (historical)

Full text for these two rounds: `git show 2ff31e1:docs/REQUEST-LEDGER.md` (committed, so this pointer never dangles regardless of build). R33 below is the CURRENT record and re-states those defects with their present status — some resolved, some still open and marked so. Nothing is claimed resolved merely because it appeared in a past round.

## R34 — Monthly accounting: what this slice fixes, and what it deliberately does NOT (2026-12-08)

Scope marker, because earlier rounds mixed present tense with slice labels: everything below is **Slice 1**.

**Implemented in this slice (VERIFIED-TEST, 734 tests):**

| Area | Status |
|---|---|
| The rollback mirror (`step_requests_*`) is an OUTPUT, not an INPUT | `VERIFIED-TEST` — marked with `__mirror__`; a marked mirror is discarded on load, an unmarked old-build file still migrates with MAX. `MirrorIsAnOutputNotAnInput` uses a projection LARGER than the truth, so a reintroduced MAX merge fails |
| A file written by a different build while marked | `VERIFIED-TEST` — FAIL CLOSED: `BudgetRollbackConflict` with recovery instructions. Not reconciled, by operator decision |
| Non-live named writes | `VERIFIED-TEST` — a reservation into a named FUTURE (2099-07) or PAST (2020-03) month consumes no live capacity |
| Qualified key `YYYY-MM@cycle` | `VERIFIED-TEST` — classified monthly, not daily (it split into four dash pieces and read the DAY map as 0); bounds parse the bare month instead of falling back to epoch zero |
| Release publishes the live aggregate | `VERIFIED-TEST` — releasing one of two live bookings leaves the other intact and reaches the downgrade target set including HEAD's UTC month |
| Daily legacy balance before the cutover | `VERIFIED-TEST` — carried whenever the legacy contributes (`used > _own`), not only when the local counter is empty |

**Status of the remaining monthly-accounting gaps** (an item below is a claim only when it says so):

1. **Per-booking ledger — IMPLEMENTED in this slice.** `alias_bookings_month` records each booking as
   `{at, bucket}`, and it is the SOLE authority for monthly usage once present: `_ledger_migrate` turns
   every window-eligible aggregate bucket into rows one-way, after which the map's qualified counts and
   bare projections are no longer read for usage. A reset-day change therefore splits bookings exactly
   instead of inheriting one bucket's last timestamp.
   - Proof: `StraddlingBookingsSplitExactly` books TWICE INTO ONE BUCKET (asserted: exactly one bucket,
     count 2), then opens the window between them and requires `used == 1`. With the ledger disabled the
     same test reports `2 != 1` — the aggregate genuinely cannot answer it. An earlier version of this
     test used two DIFFERENT buckets and passed with the ledger off, i.e. it proved nothing; the shared
     bucket is the point.
   - Rename moves the ledger (`rename_alias_usage`), proven by `RenameCarriesTheLedger` — with the move
     removed the new alias reports 0 and re-grants.
   - Migration is LOSSLESS: one row carries the count, so a balance above the old 100,000 per-unit
     truncation still reads as spent (`MigrationIsLosslessAboveOneHundredThousand` proves it).
   - Release now takes ONE booking from a count-bearing row instead of deleting it, decrements a legacy
     twin when the addressed bucket is empty, and REBUILDS the rollback projection from the bounded
     counter rather than from qualified counters only — the latter published 0 over a carried balance of
     3, handing a downgrade a fresh allowance.
   - Migration happens ONCE per alias: `_ledger_established` records "migrated, nothing to migrate"
     distinctly from "never migrated", because re-migrating after a release re-derived the row from the
     counter it had just decremented and the released slot never returned. Proven: with the marker forced
     off, four release tests fail.
   - **Release identity is fixed AND proven.** `_ledger_remove` takes an optional `index` that names the
     exact row, and a caller that has validated a row's timestamp passes it: with `index`, the bucket
     argument becomes an identity check, and a `bool`, negative, or out-of-range index is refused. The
     ledger-authoritative release resolves ONE instant and ONE window under the lock, picks the eligible
     row by index — addressed bucket first, then any other bucket live in that same window — and removes
     THAT row. It never re-selects by bucket name, which is what allowed a bucket holding both a stale and
     a live row to give up the stale one while reporting success.
     - Proof: `tests/test_release_identity_and_oversized_ts.py` books a stale row FIRST in the same bucket
       as two live rows; release must move usage 2->1 and leave the stale row in place, and a second test
       drives two releases to 0, then requires a third (stale-only) release to return `released: false`
       with usage unmoved. Dropping `index=_pick` reproduces the defect exactly (`AssertionError: 2 != 1`,
       stale row gone, live usage unmoved).
     - `_ledger_row_is_live` is strict on purpose: `_monthly_used` FAILS CLOSED on a row it cannot place,
       but a release must not — returning a slot for a booking whose instant nobody can read hands back
       quota that was never identified. Only a definite `True` authorises removal. Reader and release
       share `_live_month_window`, so the edges cannot drift.
   - Corrected with it: `test_a_DECEMBER_spend_falls_out_of_the_January_window_exactly` previously
     asserted that a Dec 20 booking must exhaust a window opening Jan 4. It cannot — that cycle has
     ended — so the test pinned the defect. It now asserts exact attribution, and a companion test
     (`..._under_the_same_policy_is_still_refused`) keeps the guard itself covered.
2. **Non-finite timestamps — IMPLEMENTED in this slice.** `_as_float` and `_booking_instant` catch
   `OverflowError` as well as `TypeError`/`ValueError`, so a JSON value such as `10**400` cannot crash a
   reader. `_monthly_used` fails CLOSED on a ledger row whose instant is unreadable or non-finite — it
   charges the row and continues rather than skipping it — and `alias_window_totals` converts with
   `_as_float` BEFORE any `math.isfinite`/window test, because `math.isfinite(10**400)` itself raises
   `OverflowError` and would otherwise bypass the guard entirely. A non-finite telemetry timestamp is not
   counted.
   - Proof: `tests/test_nonfinite_and_historical_window.py` (a huge-int instant does not crash; a NaN/inf
     ledger row is still charged; a non-finite telemetry timestamp is not counted) and
     `tests/test_release_identity_and_oversized_ts.py` (an on-disk `10**400` alongside a valid row: the
     read succeeds and counts exactly 1). Reverting to raw `math.isfinite(ts)` fails with
     `OverflowError: int too large to convert to float` at the old call site.
3. **Undateable legacy records.** A balance with no booking metadata and no migration history cannot be proven stale, so it is counted conservatively rather than dropped — the safe direction, but it can hold a spent allowance open.
4. **Budget / health / remedy integrations** described elsewhere are **Slice 2** and are not verified by
   this tree. One part is materially worse than "unverified": the R33 remedy/attribution path is NOT in
   this tree at all. `apply_remedy` takes no settings, no grace resolver exists anywhere, and an
   acknowledgement is a blind count subtraction (`_aggregate.py`) that can close gaps the panel never
   reported. The implementation and its 70-test specification exist only in dangling tree `8192e970`
   (`dashboard/_aggregate.py` 5112 lines vs this tree's 3802; `dashboard/plugin_api.py`;
   `tests/test_invariant_checks_are_honest.py`, 1816 lines) and were extracted to
   `cache/scratch/recover/`. Restoring them is a merge, not a copy, and is now ported on branch
   `remedy-r33` (worktree `C:/tmp/remedy-r33`): the 70 recovered tests pass (parent re-ran them
   independently), the whole suite there is 825 with zero regressions against its 755 baseline, and it is
   **not merged into this tree** — it lands as its own change after this one. Two judged conflicts are
   carried with it: R33's `_budget_view` shared-authoritative usage read stays at HEAD (R33's version
   turns `test_free_alias_usage_is_counted_in_api_requests_not_dispatches` red), and R33's local-midnight
   cycle opening stays at UTC in the dashboard until `store.py` and `commands.py` move together — which is
   exactly what this tree's pending `store.py` change starts, so that pair needs a coordinated bump.

## R33 — Judge review round 4: four "two readers, one question" defects (2026-12-08)

**STATUS, 2026-12-09 — read this before the table below.** This section describes behaviour that is
implemented in dangling tree `8192e970`, **not in the candidate under review**. Its `VERIFIED-TEST`
markers are that tree's own suite, re-run on branch `remedy-r33` (70/70 pass, whole suite 825). They are
evidence about the recovered implementation, **not current-candidate evidence**. The shipped tree still
has the naive pre-R33 remedy path (no settings, no grace, count-only acknowledgement), as R35 item 4
states. Judge round 5 flagged this section for reading in the present tense with a blanket status; this
paragraph is the correction, and the table below stands as a record of the recovered tree only.

**Context.** The operator reported that after restarting the desktop app and reloading desktop
plugins, "lots of stuff still isn't correct". Screenshotting the Orchestrate tab and then querying the
live backend found the plugin switched OFF and three separate pairs of surfaces disagreeing about a
single number.

| id | Defect | Cause | Status |
|---|---|---|---|
| R33.1 | The plugin was **off**; nothing was enforcing | `state.json` held `enabled: false`, and `is_enabled()` read the host's `ctx.state` BEFORE the durable file, so turning it on from a CLI left the gateway serving its own stale in-memory value | `VERIFIED-LIVE` — read back from the running gateway: `enabled: true`. Operator has not restarted the app since |
| R33.2 | `solar` read `0/1000` in the status payload and `305 used` in Budget, same second | `quota_status` counted reservations only; Budget took max(reservations, telemetry requests) | `VERIFIED-LIVE` — both surfaces re-read against the live gateway report `solar 305 used`. Cross-surface equality also pinned by test |
| R33.3 | A monthly alias's window started at **today's** midnight | `alias_window_totals` used `day_start` for every period | `VERIFIED-TEST` — unit test pins the cycle-start boundary (4th, not 1st) on both `end`s; no live rollover observed |
| R33.4 | Two health checks fired on healthy data | `dispatch_matches_stop` compared lifetime routes against only stops that still carried a status (archiving one CREATED the next gap); `cap_counter_advancing` compared a lifetime total against the current bucket, so every capped alias read "stalled" at each rollover | `VERIFIED-TEST` — arithmetic pinned by 12 tests and re-run against the real ledger; a real rollover has not been watched |

**Acceptance criteria.** `VERIFIED-TEST` in the table above describes the COMBINED change across both slices; THIS candidate contains only slice 1. Each criterion below therefore carries its own slice label, and a criterion labeled SLICE 2 is NOT verified by the tree under review.


1. **Cross-surface equality (the central one).** `quota_status(alias, cap)` and the Budget view must report the same `used` for the same capped alias and the same billing window → `tests/test_one_usage_number.py::test_status_and_budget_report_the_same_used_for_one_alias`. **SLICE 2** — this candidate does not contain that test or the Budget view.
2. (**SLICE 2**) `is_enabled()` returns the durable file's value even when `ctx.state` disagrees → `tests/test_one_usage_number.py::TheDurableFileWins` (5 cases).
3. An explicitly named CURRENT bucket equals the implicit one; a named FUTURE bucket reads 0, and a non-current write does not stamp the live migration → **SLICE 1, VERIFIED here**: `tests/test_explicit_bucket_not_exempt.py` (4 cases; two mutations each fail it).
4. (**SLICE 2**, Budget side) The daily cutoff is LOCAL midnight: proven under a pinned -08:00 zone AND under UTC, so the result does not depend on the host → `test_the_daily_cutoff_is_local_midnight_not_utc_midnight`.
5. A reader-failure contract: when the shared reader raises, `used` is a LOWER bound, `remaining` and `exhausted` are WITHHELD (`None`), and `usage_verified` is False — never full headroom → `test_a_failed_reader_does_not_report_full_headroom`. **SLICE 2.**
6. (**SLICE 2**) A month-period alias counts rows from earlier in the month; a day-period alias still ignores them, with rows placed either side of LOCAL midnight and either side of UTC midnight → `test_a_monthly_alias_counts_the_whole_month_not_just_today`, `test_a_daily_alias_still_ignores_yesterdays_rows`.
7. (**SLICE 2**) Cap `0` means uncapped and never reports "stalled", while a positive cap that never counted still does → `tests/test_invariant_checks_are_honest.py::CapCounterAdvancing` (4 cases).
8. (**SLICE 2**) A statusless-but-recorded stop still counts as a dispatch that came back → `test_a_stop_with_no_status_still_counts_as_a_stop`.
9. (**SLICE 2**) **Legacy reconciliation compatibility.** A reconciliation written against an old phantom gap must not excuse a LATER dispatch that never reported back → `test_a_legacy_reconciliation_cannot_mask_a_LATER_missing_stop`, `test_a_statusless_stop_plus_an_old_reconciliation_still_finds_a_real_gap`.
10. (**SLICE 2**) **Dispatch identity.** A stop carrying id `B` may never close a route carrying id `A`; it may close its own id or a LEGACY route with no id at all. An id-less stop cannot close an identified route, and a duplicate stop cannot consume a second route → `DispatchIdentity` (5 cases), `DuplicateStops` (2 cases).
11. **Inferred pairings are visible** (**SLICE 2**): a route closed by arrival order is reported as `; N paired by order`, so a green board never means "every match was exact".
12. **Grace boundaries and robustness** (**SLICE 2**): 5 minutes old is in flight; 4 hours old is lost; a malformed / negative / non-finite grace falls back to the default instead of aborting the payload.
13. **A late completion cannot free a credit.** An acknowledged route that later reports back closes nothing, so it cannot clear an unrelated pending route; the guard is mutation-proven RED when removed → `test_an_acknowledged_route_stopping_late_does_not_consume_an_idless_pending_route` (verified non-vacuous: neutralising `_resolved_ids` turns it red).
14. **Malformed events are reported, not forgiven.** An undateable route fails the check; an undateable acknowledgement retires nothing; a garbage-timestamp stop cannot clear a live route; an oversized numeric timestamp does not abort the payload → `InvalidEvents` (5 cases).
15. **The identity survives the real writer.** Only a genuine per-dispatch id is written — never `session_id` (the parent conversation), never the literal `"None"`, never truncated → `WriterToHealth` (3 cases). Reader delegates to the same normalizer (`delegation._usable_id`), so the two cannot disagree.

**Status of these criteria.** `VERIFIED-TEST`, and each row is either mutation-checked or `test-only`:

- Criteria 1, 3, 4, 5, 6, 7, 8, 9, 10, 11, 13, 14 have NAMED TESTS. Of these, the ones listed in the
  mutation table above are mutation-checked; the rest are `test-only`.
- Criterion 2 (durable state precedes the in-memory value) and criterion 12 (grace handling) are both
  `test-only` — they have named tests but NO recorded mutation. An earlier version of this paragraph
  mislabelled them as "retired-route rejection" and "retirement not counted as a failure"; those are
  criteria 9 and 10, and that mapping was wrong.
- Criterion 15 (writer identity) is mutation-checked for the private-list divergence. The `task_id`
  sub-case is NOT individually isolatable (one shared extractor), and the READER side is only
  `test-only`: `_ids` now delegates to the same normaliser, but no mutation proves the reader would
  diverge, because it cannot while it calls the shared function.

**Open criteria with no closure yet** (recorded as work, not as satisfied):

- **Route-side dispatch IDs.** Acceptance: a real host dispatch/stop pair persists the SAME `dispatch_id`
  on both rows, read back off disk, and `dispatch_matches_stop` pairs them WITHOUT "paired by order" in
  the detail. Currently 0 of 116 live routes carry an id, so this cannot pass.
- **One attribution shared by Overview and Health.** Acceptance: a stop that Health reports as
  unattributable is also absent from Overview's outcome counters, and a stop that Health pairs by id
  appears in exactly one outcome bucket. Today they share a predicate, not a result object; Overview
  still drops an alias-less exact-ID match that Health would accept.
- **A shared billing window — PARTIAL. Cross-surface READ equality is unproven; the WRITE path is open.**
  Established per surface: `_cycle_start_epoch`, `_configured_cycle_start_epoch` and `commands._cycle_start_epoch`
  open at LOCAL midnight; `_month_key`/`_month_key_for_day` take the configured day; `alias_window_totals`
  resolves ONE effective day for the key and both bounds.
  What is NOT established, and is why the criterion is not closed:
  * **No single test drives Budget AND Status together at a non-default reset.** The existing test calls
    only `quota_status`, and asserts `used >= 7` — which cannot verify telemetry filtering at the edges.
  * **No non-UTC zone is exercised end to end.** The local-midnight change is verified per function, not
    through a pinned non-UTC patch of both readers.
  * **Reservation WRITE/RELEASE is unchanged by this diff.** Seeding 7 into `2026-11` proves the reader
    finds data there; it proves nothing about the admission path writing it there.
  * **No cutover rule for spent allowance.** Changing the reset day moves bucket membership and nothing
    carries already-spent usage across, so an exhausted allowance could reopen. `_cycle_start_epoch` takes the configured reset day, Budget passes
  that bound into the shared read, and `quota_status` resolves the same bound through
  `_configured_cycle_start_epoch()` when no caller supplies one. `cap_counter_advancing` already derived
  its floor from `_cycle_start(reset_day=<configured>)`, so it was never on the wrong boundary; that part
  of the original finding was narrower than stated. `test_a_non_default_reset_day_keeps_budget_and_status_in_one_window`
  pins reset day 11 with a row between the configured cycle start and the calendar month start, and was
  proven non-vacuous: with the store's resolver disabled it reports `budget=2 status=1`.
  `test_the_real_window_bounds_follow_the_configured_reset_day` exercises the REAL resolver (no mock of
  `billing_cycle`) and was proven non-vacuous in BOTH directions: reverting the upper-bound path yields
  `{11: 0, 4: 0}` instead of `{11: 1, 4: 0}`.
  `_month_key` now takes `reset_day`, so the RESERVATION bucket rolls back by the CONFIGURED day;
  `_month_start_after` honours it on BOTH the December and non-December branches; `quota_status` resolves
  one `_reset_day` and uses it for the key, the bounds and the `resets` label; Budget passes `reset_day`
  into the shared read. Proven non-vacuously:
  `test_real_callers_agree_across_a_non_default_reset_with_RESERVATIONS` seeds DISTINCT reservation
  counts in adjacent buckets (7 in `2026-11`, 3 in `2026-12`) and drives the REAL `quota_status` — the
  calendar-key mutation reports `2026-12` instead of `2026-11`.
  SCOPE: proves Status READS a seeded configured bucket only; edge filtering is unverified.
  STILL OPEN, and deliberately NOT claimed:
  * **RESERVATION WRITES: fixed and proven.** `reserve_alias_slot` and the other
    reservation sites called `_month_key()` with no reset day, so admission WROTE the default-day bucket
    while Status READ the configured one — with reset day 11 on Dec 8, admission charged `2026-12` and
    the operator was shown `2026-11`. A module-level `_configured_reset_day_default()` now feeds every
    bucket-key site. `test_admission_and_Status_name_the_SAME_bucket_at_a_non_default_reset` drives the
    REAL `reserve_alias_slot` three times and then `quota_status` on the same store; the mutation
    restores the bare `_month_key()` and yields `['2026-12'] != ['2026-11']`.
  * **ONE policy and instant per reservation.** `reserve_alias_slot` resolved the day three times
    (key, candidates, marker); it is now pinned once, INSIDE the locks, and `_budget_view` derives its
    key, bounds and reader window from one captured instant.
  * **Cutover is IMPLEMENTED and proven PER-ALIAS for the upgrade direction.** The key change re-keys
    buckets by itself (no setting changed), so `_month_key_candidates` makes readers AND admission consult
    the legacy default-day key and take the larger count, bounded by a `month_key_cutover` marker that is
    keyed BY ALIAS and written only when a grant SUCCEEDS. Both details are load-bearing:
    - Global marker (whole ledger): a grant to alias B retired the legacy lookup for alias A, so A's next
      reservation read the empty configured bucket and was granted. MUTATION: reading the marker globally
      -> `granted: True, remaining: 999` for an alias spent to its cap. Covered by
      `test_one_alias_completing_the_migration_does_not_reopen_ANOTHER_aliass_cap`, which grants B,
      RELOADS the store, then requires A still refused.
    - Marker on ATTEMPT not success: one REFUSAL completed the "migration", so the refusal retired the
      alias's own protection and the next admission was granted.
    - `test_a_spent_allowance_booked_under_the_LEGACY_month_key_stays_exhausted` covers the single-alias
      first-refusal case: read reports `used >= 1000` + `exhausted`, admission returns
      `granted: False, remaining: 0`. MUTATION: legacy consult disabled -> `remaining: 999`.
    - The LEGACY key reproduces HEAD's calculation EXACTLY, including its ROLLBACK: HEAD returned the
      previous month when the UTC day was before `BILLING_RESET_DAY`, so a bare calendar month is not
      it (Dec 2 under reset day 4 booked `2026-11`, not `2026-12`). Tested on that exact date.
    - EVERY policy that has ever booked the alias is kept (`history`), not just the first, because a
      write-once marker lost a 4 -> 11 -> 4 round trip: spent under 11 (booked `2026-11`), switched back
      to 4 before the boundary, and configured/recorded/legacy all then resolve `2026-12`.
      `test_a_4_then_11_then_4_policy_sequence_keeps_the_charge` drives REAL grants, reloading
      between steps. MUTATION: restoring the write-once marker reads `used: 400` instead of 1000 —
      the day-11 charge is simply gone.
    - The RECORDED policy's bucket is consulted too: a spend can sit in a third bucket while the
      configured and legacy keys are both empty. `test_switching_TO_the_default_reset_day_also_keeps_the_charge`
      covers that direction. MUTATION: without it the read returns `used: 0` and grants the whole cap.
  * **A carried charge now names the BUCKET it was booked into — not the policy that booked it.** Every
    earlier attempt recorded a reset DAY and re-derived its key per reader. That derivation moves with the
    reader's clock: exhausted Jan 5 under reset day 11 sits in `2026-12`, but from Jan 11 that policy names
    `2027-01`, so the charge vanished while the configured Jan 4 - Feb 4 window had not reset. `booked_keys`
    persists `<bucket, booked_at>` per alias; the bound compares the BOOKING's cycle with the live one, so
    it cannot be re-derived into a different answer later. `test_carried_charge_names_bucket.py` drives real
    grants + reloads and asserts refusal on Jan 6, STILL refused on Jan 11 (the boundary the previous fix
    walked past), and capacity restored on Feb 5. MUTATION: ignoring persisted keys fails 2 of its 7 tests.
  * **The pre-upgrade default-day lookup EXPIRES per alias, and a legacy reset-day-only record still
    carries.** The default-day key was appended unconditionally (retired only when there is no recorded
    history), so with reset day 2 the opened Jan 2 cycle was still refused by December's count until the
    4th. Both directions are pinned: a migrated alias does not consult it, an unmigrated one still does.
    MUTATION: making the append unconditional fails the migrated case.
  * **A count in a REUSED month key belongs to the cycle that wrote it.** A reset-day change can make
    two cycles share one `YYYY-MM` key (`2027-01` under day 4, and again under day 11). The raw count
    cannot say which cycle it came from, so `booked_keys` records `<bucket, booked_at, cycle_start>` and
    `_bucket_is_stale()` gives ONE definition of staleness — a charge stops counting once its booking
    falls before the live window's opening. Admission zeroed a stale count and then the TELEMETRY FLOOR
    re-added it from the same bucket, so the guard undid itself one call later; the shared reader now
    applies the same rule, including to the bucket it was ASKED for. `test_reused_key_and_legacy_record.py`
    drives real grants, a policy switch and reloads: held on Jan 6 (same Dec 11 - Jan 11 window),
    released at the Jan 11 rollover. MUTATION: ignoring staleness fails it.
  * **A LEGACY record without `booked_keys` must not read as "migrated".** `_month_key_booked_keys`
    returned `{}` when the field was absent, but the reset-day fallback runs only when it is None — so that
    fallback was UNREACHABLE through the real store, and every pre-upgrade install silently dropped its
    spend. It returns None now, and only a test passing None directly could exercise the old path. The
    regression seeds a legacy `budget.json` and asserts admission refuses and Status agrees.
    MUTATION: returning `{}` fails it.
  * **MONTHLY BUCKETS ARE CYCLE-QUALIFIED (`2026-12@2026-12-04`).** The counter is
    `{bucket: {alias: count}}`, so two cycles sharing a month were forced to share ONE number with no
    identity: a 4 -> 11 -> 4 reset-day round trip overwrote the original charge and its booking metadata,
    and the spend could never be recovered. Encoding the cycle in the key makes that collision
    impossible — no count is overwritten and no existing row is rewritten. Old bare keys stay readable,
    and every write also publishes a ROLLBACK MIRROR under the bare month (with its own booking
    metadata) so an older build still sees monthly usage instead of reopening a spent cap.
    `test_reused_key_and_legacy_record.ResetDayRoundTripKeepsTheCharge` drives 4 -> 11 -> 4 with no
    telemetry: the Jan 5 charge still holds on Jan 13 and releases on Feb 5. MUTATION: reverting to flat
    keys grants against the spent cap.
  * **One seeded balance, one answer across every surface.** `quota_status`, real admission and
    `alias_window_totals` each grew their own migration handling; the shared reader's DAILY branch read the
    local key only, so a live UTC-only legacy balance refused admission while the Budget view showed
    headroom. `test_all_surfaces_agree.py` drives one fixture through all three (daily with the calendars
    disagreeing, and monthly with reset day 11) and compares. MUTATIONS: the shared reader's daily
    `_cands = [dk]` fails 1; the explicit-month gate fails with `implicit=3, explicit=0`.

  * **An explicitly NAMED bucket is not exempt from the migration check.** Gated on `month is None`, so
    with the configured key `2026-11` and an exhausted count in `2026-12`, an implicit reservation was
    refused while `month="2026-11"` GRANTED — one cycle, opposite answers, decided by an argument. Now
    gated on `bucket_key ==` the live key, and a historical/future write no longer stamps the live
    cutover marker. `test_explicit_bucket_not_exempt.py` neutralises the telemetry floor deliberately:
    that second guard MASKED the bypass. MUTATIONS: restoring `month is None` fails 2 of its 4 tests;
    dropping the `_is_live` gate on the marker write fails 1.
  * **An explicitly NAMED bucket is not exempt from the migration check.** The guard was gated on
    `month is None`, so with the configured key `2026-11` and an exhausted count in `2026-12` an implicit
    reservation was refused while `month="2026-11"` GRANTED — the same cycle, opposite answers, decided
    by whether the caller passed an argument. It is now gated on `bucket_key ==` the live key, and a
    write into a historical/future bucket no longer stamps the live cutover marker (a backdated write
    proves nothing about the live cycle). `tests/test_explicit_bucket_not_exempt.py` neutralises the
    telemetry floor on purpose, because that second guard MASKED the bypass. MUTATIONS: restoring
    `month is None` fails 2 of its 4 tests; removing the `_is_live` gate on the marker write fails 1. `test_changing_the_reset_day_after_cutover_does_not_reopen_an_exhausted_cap`
    spends 1000/1000 under day 4, records that policy, then changes only the reset day to 11 and reloads:
    both readers still report the charge and admission returns `granted: False`. MUTATION: dropping the
    policy comparison reads `used: 0, remaining: 1000` — the whole cap, reopened out of nothing.
    Not implemented: ATTRIBUTING old usage to a different cycle (indefensible, so it fails closed).
  * **Upgrade safety for existing monthly counts is unproven.** Changing the reset day moves which bucket
    a date belongs to; no rule is shown for carrying already-spent allowance across that change, so a
    spent allowance could reopen.
  * **Bounds are now consistent in time base** (both local midnight) but no test pins a NON-UTC zone end
    to end through Budget and Status together.
  * `cap_counter_advancing` at a non-default reset day has no regression test.

No criterion in this section claims `VERIFIED-LIVE`.

**Open limitations, recorded rather than implied** (as of the tree this was written):

- **The dispatch-gap check is RED on live data**, and honestly so. Dated observation (2026-12-08,
  gateway PID 42896, billing bucket 2026-12): `75 routed with no stop event; 40 on routes no page
  displays; 113 stop(s) could not be attributed to a single route`. An EARLIER observation on the same
  day read `72 routed`; the count rose to 75 because retired-model stops no longer clear retained
  routes, so the later number is the stricter one and supersedes it. The cause is data, not logic —
  route events carry no per-dispatch id at dispatch time (0 of 116), so pairing a completion to its
  route is an inference. The stop side now writes `dispatch_id` from `child_session_id`, so future
  pairs can be exact; until the host passes an id at dispatch time the row stays red and says why.
- **Cross-surface equality** (`quota_status` vs `_budget_view`) is pinned by tests that disagree on
  purpose: one fixture gives Budget a route the shared reader cannot see, and the row must still agree.
  A real rollover between the two reads has not been watched live.
- **The writer path** (`WriterToHealth`) is covered by tests that drive the REAL route and stop writers
  against a temp-dir store, read the persisted rows back off disk, and feed them to the real check.
  Host integration — the gateway actually emitting ids in production traffic — is still unverified, and
  the live ledger shows 0 identified routes, which is why the gap row is red.

**Non-vacuity — criterion to mutation record.** Each row names the mutation that was actually applied
and the test that turned red, so "mutation-verified" is checkable rather than asserted:

| Mutation applied | Test that failed | Observed failure |
|---|---|---|
| retired routes filtered out of the pairing cohort | `RetiredRoutes::…does_not_clear_a_retained_gap` | `'2 routed' not found in '1 routed'` |
| alias filter removed from the legacy fallback | `…DIFFERENT_alias_cannot_clear_this_route`, `…removed_alias_does_not_fall_through` | 2 failures |
| upper telemetry bound neutralised (`if False:`) | `…after_the_bucket_closed_is_not_labelled_into_it` | `api_requests 2 != 1` |
| cycle-ledger basis restored to Budget's max | `…agree_when_a_pre_cap_route_exists` | `budget=1, quota=0, shared=0` |
| `api_requests` set back to `used` | `…used_and_api_requests_distinct` | `12 != 3` |
| stop writer back to preferring `child_session_id` | `…conflicting_ids…one_identity` | `'ROUTE-ID' != 'CHILD-ID'` |
| both writers keeping private lists (task_id divergence) | `…task_id_alone_is_one_identity…` | `'CHILD-ID' != 'TASK-ID'` |
| acknowledgement guard removed | `…blocks_a_late_stop…` (same lane) | `ok:True "2 routed, all accounted for"` where a gap was required |
| reverse-wildcard compatibility removed | `…ALIASLESS_acknowledged_route_blocks_a_NAMED_late_stop` | `ok:True "1 routed, all accounted for"` where a gap was required |
| legacy count-only acknowledgement restored | `…legacy_count_cannot_be_spent…` | `ok:True "2 routed, all accounted for"` masking an overdue route |
| reconcile writer reverted to naive oldest-first, raw ts | `…reconcile_button_closes_the_gaps…` | `target_ts must be epochs: ['2026-12-08T08:04:43Z']` |
| `_resolved_ids` guard removed | `LateCompletion` | FAIL |

**Reconciliation contract (R33) — ONE attribution pass, and what it proves.** `attribute_dispatch_gaps`
is now the single pairing implementation: `_health` renders its result and `apply_remedy` writes
acknowledgements from it, with the SAME settings mapping the panel was rendered from (a remedy that
re-read config from disk could acknowledge a different cohort, or none). Requirements it enforces:

| Requirement | How | Mutation observed |
|---|---|---|
| targets must be OVERDUE at the acknowledgement's own instant | eligibility filtered against `_t_recon - _recon_grace(ev)` | guard removed -> `ok:True "1 routed, all accounted for"` with a live child erased |
| a target must match EXACTLY ONE pending route | ambiguity retires nothing and is reported | retire-every-match -> `ok:True "2 routed, all accounted for"` |
| the BUTTON must not claim a target the reader rejects | writer keeps unique keys only, returns `ambiguous` | filter removed -> `count: 2, ambiguous: 0` for routes the reader retires none of |
| a legacy count-only record retires NOTHING | unbound records cannot be spent | restored -> `ok:True "2 routed, all accounted for"` |
| the writer emits numeric epochs and stable keys | `_gap_targets` + `_route_key` | naive writer -> `target_ts must be epochs: ['…Z']` |
| a late completion cannot consume another route | `_resolved_ids` | guard disabled -> `ok:True "2 routed, all accounted for"` |
| one grace resolver, no disk fallback | `resolve_grace(settings)`, called by BOTH sides | remedy ignores panel grace -> in-flight route acknowledged, `count: 1` |
| replay uses the grace recorded WITH the record | `grace_min` persisted; `_recon_grace` replays it | replay uses CURRENT grace -> `ok:True "1 routed, all accounted for"` |
| in-flight work is never acknowledged | `t < now - grace` | covered by the endpoint-to-ledger test |
| uniqueness is measured over the FULL pending cohort, not just displayed rows | `_gap_targets` counts every eligible pending key | displayed-only uniqueness -> `count: 1` for a key the reader refuses |
| selection and the persisted stamp share ONE instant | `_instant` quantized BEFORE selection, persisted as `ts_epoch` | fractional selection + whole-second stamp -> `count: 1` while replay reports the gap red |
| historical stop attribution does not depend on the replay clock | staleness judged at the STOP's own instant | replay-clock classification -> `1 routed` (A erased, B blamed) instead of `2 routed` ambiguous |
| `undateable` evidence cannot be laundered into `unverified` | `unverified=(routed_n == 0 and _invalid_ts == 0)` | override restored -> `verdict: unverified` for corrupt data |
| an undateable route is not in-window traffic | `routed_undateable` tracked apart | counted as traffic -> `verdict: demonstrated` with no dated route |
| the ENDPOINT forwards the settings IT read | `plugin_api.remedy` -> `apply_remedy(settings=...)` | settings dropped -> `count: 0 "nothing to reconcile"` for a real gap |
| **RECONCILIATION — SLICE 2, not in this candidate** | planned: `action=None` on the check AND `apply_remedy` refuses the kind | the mutations were run against the COMBINED tree (8192e970), not this slice, which contains neither file. Recorded as HISTORICAL evidence only; re-verified when slice 2 is submitted |
| (OPEN) the endpoint's settings == the operator's BROWSER snapshot — the reason it is disabled |
| admission and Status name the SAME monthly bucket | `_configured_reset_day_default()` on every bucket-key site | bare `_month_key()` -> `['2026-12'] != ['2026-11']` |
| an EXISTING spent monthly cap survives the re-keying upgrade | `_month_key_candidates` consulted by both `quota_status` and `reserve_alias_slot` | consult disabled -> `granted: True, remaining: 999` on a cap already spent |

**One billing window, resolved from the CONFIGURED reset day.** `_cycle_start_epoch(reset_day=...)` no
longer ignores settings, Budget passes that bound into the shared read, and `quota_status` falls back to
`_configured_cycle_start_epoch()` when a caller passes none. With a reset day of 11, a request between the
configured cycle start and the calendar month start now counts on BOTH surfaces or neither; before the
fix Budget counted it and Status did not (`budget=2 status=1`), which is the disagreement this pins shut.

**Historical policy for legacy records is genuinely unknown.** A `dispatch_reconciled` row written before
`grace_min` existed carries no policy, so it replays against the CURRENT grace — which means changing the
setting can still change what those rows cover. That cannot be reconstructed after the fact and is stated
rather than hidden; every NEW record is immune because it carries its own policy.

**One parser.** `ledger_instant(ev, now_ts)` is the only date parser: `ts` OR `timestamp`, with
plausibility bounds from 2017-01-01 to now+1 day. `_health._route_ts` and the remedy both delegate to it,
so the panel and the button cannot disagree about which events are dateable.

What this does NOT prove: that Overview's outcome counters derive from the same attribution result. They
still count stops independently, so a duplicate identified stop or an alias-less exact match can differ
between Overview and Health. That is an OPEN criterion with an acceptance test, not a delivered claim.

Rows without a recorded mutation are `test-only`, not mutation-verified.

**Live verification after gateway reload:** `enabled: true`, `solar: used 305`, `max_parallel_subagents: 8` read back from the running gateway via `orchestrate_status` (not from a source import).

**Honest status.** Derived from the entries, not asserted: run `python scripts/ledger-status.py` to
regenerate. **No entry claims `DONE`**, because the ledger's bar is operator-observed behaviour in the
deployed app and that has not been recorded for any of them. The statuses distinguish WHAT the evidence
is: `VERIFIED-LIVE` (read from the running gateway or real plugin data), `VERIFIED-TEST` (a unit test
pins the rule where a live observation is impractical), `VERIFIED-MARKUP` (rendered UI only) and
`BUILD` (source only). Backend behaviour — a probe, gate enforcement, admission, rollover — can never
be `VERIFIED-MARKUP`, because markup proves text rather than a rule. A backend RULE may be
`VERIFIED-TEST` (its logic is pinned) even before a live run; only a claim that the RUNNING system did
something requires `VERIFIED-LIVE`. That is the difference between "the rule is implemented and tested"
and "the deployed process behaved this way", and the two are never interchangeable.

---

## Verification protocol (non-negotiable)

1. Edit source under `plugins/orchestrate/`.
2. `node tests/render_config.cjs` -> `leaks:false`; dump markup and GREP for the literal text.
3. `python -m unittest discover -s tests` -> green.
4. `node scripts/sync-desktop-plugin.cjs` -> SYNCED (then `--check` reports OK). This is the step that
   was missing, and it is why a day of work was invisible: the Electron app loads
   `$HERMES_HOME/desktop-plugins/orchestrate/plugin.js`, not `desktop/plugin.js`.
5. **Ask the operator to restart Hermes Desktop** (quit fully and reopen — a gateway restart does
   NOT reload the UI) and confirm visually.

**Status assignment is per CLAIM, not per file.** Steps 1–4 establish `VERIFIED-TEST` (the rule is
pinned) and `VERIFIED-MARKUP` (the deployed copy renders it). Step 5 establishes `DONE` for a UI claim
the operator has now seen. A BACKEND claim (admission, gate enforcement, a probe, rollover) is never
`DONE` from a restart — it needs `VERIFIED-LIVE`, read from the running gateway or real data. The old
rule "stay BUILD until step 5" was wrong for backend claims: a test-pinned rule is genuinely stronger
than `BUILD` even with no restart.

### Status honesty rules

- `DONE` requires the operator to have seen it work **in the deployed app**. Not a green test, not a
  clean render dump, not a source import.
- `VERIFIED-MARKUP` means the rendered UI was inspected and shows the right text/logic, but the
  operator has not confirmed it on screen. It is stronger than `BUILD` and weaker than `DONE`, and it
  may NEVER be used for backend behaviour — markup proves text, not admission, gate enforcement, or a
  rollover.
- `BUILD` means the source is correct and synced but UNVERIFIED in any form. **A backend RULE that has
  a passing, mutation-checked test is `VERIFIED-TEST`, not `BUILD`** — the rule is established even
  though the deployed process has not been watched. What markup and unit tests cannot establish is that
  the RUNNING system behaved that way, and that specific claim needs `VERIFIED-LIVE`.
- `VERIFIED-TEST` therefore answers "is the rule implemented and pinned?", and `VERIFIED-LIVE` answers
  "did the deployed process do it?". A backend rule usually has both, in that order, and having the
  first never substitutes for the second.
- Never promote an entry to `DONE` on the strength of a passing suite. Every failure in this file's
  history was a green suite over behaviour the operator could not see.

### Which status can verify what

| Claim type | Green suite | Rendered markup | Live gateway read | Operator confirmed |
|---|---|---|---|---|
| UI text / label / layout | – | `VERIFIED-MARKUP` | – | `DONE` |
| Quota / usage figure | – | – | `VERIFIED-LIVE` — the observed value in the running gateway's payload | `DONE` |
| Gate blocks / admission / rollover | – | – | `BUILD` until observed blocking | `DONE` |

Live gateway reads count as real evidence for a *number* (they exercise the deployed process), but not
for a *rule*, because a rule needs an observed attempt to break it.

## R35 — Judge review round 5: the five blocking findings (2026-12-08)

**Candidate (HISTORICAL — round 5; superseded twice over).** Working tree on top of `41f0e05`, plus every test named below. Suite at the time: `Ran 789 tests
... OK (skipped=3)`. **Every test file named here is TRACKED in the diff this entry
describes** — finding 5 was that the regression files were untracked and supplied only as hashes, which
made them invisible to the review; the candidate is staged with `git add -A` so the gate reads the
fixtures and assertions themselves. A row marked `BUILD` is a source change with no named test and is
**not** a behaviour claim.

| ID | Criterion | Evidence (named, tracked) | Status |
|---|---|---|---|
| R35.1 | Migration preserves every balance the usage reader accepts | `tests/test_legacy_balance_migrates_with_the_counter.py` (3). One shared predicate `_legacy_bucket_live_at` now serves both the reader's bare branch and `_ledger_migrate`; `_booking_time_in_window` forces the migrated row inside the window. Mutation: passing the old narrow rule fails 3/3 with `carried 2 + 1 granted = 3` | `VERIFIED-TEST` — round-6 item 1 FIXED: `tests/test_bare_balances_migrate_as_the_reader_max.py` (2). Migration now carries the number the reader reports — the MAX over the same accept set, as ONE row at the winning bucket's in-window instant (tie-break: smallest key, which cannot move the number because the ledger counts `n`, not `at`). Two balances of 2 and 3 read 3 before the write, 3 after the reload, 2 after one release. Mutation (restore the per-bucket `_ledger_add`): `5 != 3` |
| R35.2 | The rollback guard catches a PRIOR build rewriting a mirrored balance | `tests/test_prior_writer_rollback_rejected.py` (6). It materialises commit `03844e6` — the build before the sealed candidate, whose `store.py` has no `__mirror_seal__`/`writer_build` — with `git archive`, imports that tree's store by path, and runs ITS OWN persist path (`reserve_alias_slot(period="month")`) against a copy of a dir the candidate populated. Observed: mirror `solar` 1 -> 2, `__mirror__` sentinel survived, `writer_build` survived, candidate seal now stale -> `BudgetRollbackConflict`; the untouched control dir loads; disabling only the seal lookup makes the prior-written file load, and restoring it refuses again. No skip guard. A bare prior `_write_budget` re-write is idempotent over the candidate file (mirror unchanged, still accepted), which is exactly why the old "simulated edit" test proved less than claimed — a balance only moves when the prior build BOOKS usage | `VERIFIED-TEST` plus `tests/test_rollback_seal_detects_foreign_write.py` for the JSON-edit shape |
| R35.3 | Release removes the row it validated | **Narrowed (round 8) to the removal identity these fixtures actually demonstrate.** `tests/test_release_requires_a_ledger_row.py` (4) + `tests/test_release_identity_and_oversized_ts.py` (3). DEMONSTRATED, and no further: (i) removal is bound to the row whose timestamp was validated, via `_ledger_remove(..., index=)`; (ii) in a bucket holding a stale row FIRST, the LIVE row is the one removed (`2 -> 1`, the stale row retained); (iii) a stale-only release returns `released: false` with usage unmoved; (iv) an absorbed legacy balance is released through its surviving BARE-key row. Mutations: dropping `index=_pick` reproduces `2 != 1`; selecting by bucket NAME releases the stale row and leaves the live charge. | `VERIFIED-TEST` for the removal-identity scope above, and no further. **NOT claimed here:** that a release can never report more capacity than it returned. That needs a measurement, and rounds 6–8 each broke a different part of it — `tests/test_release_capacity_and_snapshot.py` (3, floor), `tests/test_release_fails_closed_and_follows_the_row.py` (7, unavailable / snapshot / reset-day), `tests/test_release_measurement_is_authoritative.py` (28 in the round-11 candidate; 13 when this row was written), `tests/test_release_capacity_is_headroom.py` (4, headroom not any decrease). Those files, not this row, carry the capacity claim |
| R35.4 | A malformed or absurd timestamp cannot crash or corrupt a read | `tests/test_nonfinite_and_historical_window.py` (5) + `tests/test_release_identity_and_oversized_ts.py` (3). `_as_float`/`_booking_instant` catch `OverflowError`; telemetry converts through `_as_float` BEFORE `math.isfinite`, because `math.isfinite(10**400)` itself raises; a NaN/inf ledger row is charged, not skipped; an on-disk `10**400` beside a valid row counts exactly 1 | `VERIFIED-TEST` — round-6 item 4 FIXED: `tests/test_implausible_booking_instants.py` (5). A FINITE-but-impossible `at` (`10**100`, or 1970) is now unplaceable (`None`, not "after the window"), so it is charged by `_monthly_used` and refused by a release; the bound is stated in `store.py` (floor 2024-01-01Z, ceiling one year past the reading clock) and a clock-skewed booking plus a genuine next-window booking still classify normally. Mutation (revert the plausibility guard): `0 != 3`, `0 != 2`, `False is not None`; polarity mutation (`is not False`): `True is not false` on the release case |
| R35.5 | A historical qualified bucket is bounded by its OWN cycle, both edges | `tests/test_nonfinite_and_historical_window.py`. For `2026-11@2026-11-04` under today's reset day 11 the fixture plants a row immediately before, exactly on, and immediately before/at each edge (Nov 3 23:59:59, Nov 4 00:00:00, Nov 6, Dec 3 23:59:59, Dec 4 00:00:00) and asserts BOTH edge epochs by EQUALITY against the literal UTC instants of Los Angeles local midnight (`08:00Z`; PST is pinned, not inferred). Three rows, so opening-inclusive/closing-exclusive is exercised | `VERIFIED-TEST` — round-6 item 5 FIXED. Mutations on a throwaway copy (baseline `Ran 1 test OK`): opener +1 day -> `1793865600.0 != 1793779200.0`; closer removed (`+inf`) -> `inf != 1796371200.0`. Both land on the equality assertion, so neither edge can be shifted and still pass. **Narrowed (round 9):** the boundary ARITHMETIC now runs under a controlled `America/Los_Angeles` (patched `orchestrate.store._local_tz`), not the host's zone, and the module passes with `TZ=UTC`. Removing that control under `TZ=UTC` fails on `window_start` (`1793750400.0 == 1793750400.0`, i.e. midnight UTC). This row claims the calculation is correct WHEN THE PROCESS ZONE IS LOS ANGELES. It does **not** claim a deployed host resolves to Los Angeles — production-timezone selection is not exercised by any fixture here |

**Superseded by this entry.** R34's "Per-booking ledger — IMPLEMENTED"/"NOT implemented" heading
contradicted its own item 1 and is retitled; R34's "Release identity is fixed but NOT proven" is replaced
by R35.3's evidence; R34's "Non-finite timestamps" (listed as not rejected centrally) is replaced by
R35.4; R34's description of the guard as only the `__mirror__` sentinel plus `writer_build` is superseded
by the file-level `__mirror_seal__` digest, which is what catches a balance edit that leaves both of those
intact; R34's "Budget / health / remedy integrations are not verified" is sharpened — the R33 remedy path
is absent from this tree entirely and is recoverable from dangling tree `8192e970`.

**OUT OF SCOPE / HISTORICAL — the two paragraphs below are NOT part of this candidate.** They describe
UI and push-flag work on the round-5 tree above. Neither `tests/test_unsafe_push_flags.py` nor
`tests/test_dispatch_split_and_busy_state.py` (nor `desktop/plugin.js`) exists in the round-11
accounting-only diff, and none of their tests are counted in this candidate's 835. They are kept as the
historical record of that revision and are tied to it; their evidence is deliberately EXCLUDED from the
accounting record (R36–R40). Do not read them as evidence about this tree.

**Push flags, separate from the gate (HISTORICAL — round-5 tree).** `tests/test_unsafe_push_flags.py` was restored from its
surviving bytecode after a reset destroyed the source — 5 tests: the recovered `-fn` cluster case, an
enumerated refusal over every entry of `_UNSAFE_PUSH_FLAGS` (that tuple previously had NO assertion for
`--prune`, `--set-upstream`, `-u`, `--follow-tags`, `-d`, or the `+refspec`), the `+<refspec>` shorthand,
unambiguous long-flag abbreviations (`--tag`, `--mir`, `--set-up`, `--fol`), and a positive control
proving ordinary pushes, `--atomic`, `-n`/`--dry-run` and `--no-verify` are still allowed. Dropping
`--prune` from the tuple fails the table with `flag='--prune'`. The recovered module's claim that
`--no-verify`/`-n` are refused is deliberately NOT restored: on the push path `-n` is `--dry-run`
(`git push -h` lists it separately from `--no-verify`), and `--no-verify` skips only a repository
pre-push hook, which is not what enforces this gate. The old assertion conflated `git commit -n` with
`git push -n`; the code is right and the test was wrong.

**UI, separate from the gate (HISTORICAL — round-5 tree).** `desktop/plugin.js` restored after a reset had wiped it: the dispatch
split derives its rows from declared routes plus ledger aliases (no literal alias list, no
traffic filter, so an uncalled route shows zeros), `setSaving(draftKey || key)` records the token the
controls compare against, and six compare/draft-key mismatches were aligned (`alias_rename:`->`name:`,
`alias_model:`->`model:`, `role:`/`offline:`->`prim:`/`off:`, and `aux:` now passed to `save`).
`tests/test_dispatch_split_and_busy_state.py` (4) pins all of it; each of the four bugs re-injected makes
its test fail. The deployed copy at `desktop-plugins/orchestrate/plugin.js` is byte-identical to source
(144278 bytes); it takes effect on the next desktop-plugin reload, not on a gateway restart.

**ROUND 6 — Sol re-reviewed the STAGED diff (`fingerprint a7f57754be8de473`) and returned `stop`.** Four
`store.py` defects block release, and they invalidate part of the table above. Nothing below is disputed
or cosmetic:

1. **(A) Migration SUMs what the reader MAXes.** `store.py:2745` computes the bare balance as
   `bare_total = max(bare_total, amount)`, but `_ledger_migrate` (`store.py:2567-2607`) adds a row for
   every eligible bare bucket, so the ledger sums alternatives. Two eligible, unmirrored bare balances of
   2 and 3 read **3** before migration and **5** after. R35.1 is suspended.
2. **Release can report a freed slot that a telemetry floor still holds.** Removing a ledger row does not
   necessarily raise effective remaining capacity; R35.3's fixture is ledger-only, so the guarantee is
   narrower than the row claims. R35.3 suspended.
3. **Release uses two clocks.** It resolves the target bucket and the `_named_live` decision, then
   validates rows against a freshly captured clock and reset day; across a rollover the fallback scan can
   take a row belonging to a different window. R35.3 suspended.
4. **Finite-but-impossible timestamps.** Conversion overflow and non-finite values are handled, but a
   value like `10**100` converts to a finite float, falls outside every window, and the charge is dropped
   instead of being preserved as unreadable. R35.4 suspended.
5. **The historical test does not pin its boundaries.** It catches the reported reset-day mutations, but
   its Dec 4 sample is noon rather than the closing instant, and its bound assertions allow shifted
   windows that produce the same count. R35.5 suspended.

R35.2 is unaffected: the real prior-writer proof stands. All five items are now FIXED with named,
tracked regressions, and each was re-checked by re-injecting the defect:

- **(A)** `_ledger_migrate` writes ONE row carrying the max over the same accept set (qualified keys keep
  one row each, because the reader sums them) — `tests/test_bare_balances_migrate_as_the_reader_max.py`.
  Re-injecting the per-bucket add fails it with `5 != 3`.
- **(B)** Release measures effective usage on both sides of the removal and returns
  `released: false` / `row_removed: true` / `capacity_restored: false` plus a reason when a telemetry
  floor held the figure — `tests/test_release_capacity_and_snapshot.py`. Removing the measurement makes
  it report a freed slot with usage unmoved.
- **(C)** One instant and one reset policy, captured under the lock, now derive the addressed bucket,
  the liveness answer, the window edges and the projection — same file. Restoring a fresh clock for the
  window makes the fallback scan consume the NEXT window's row
  (`['2026-11@2026-11-04'] != ['2026-12@2026-12-04']`).
- **(D)** A finite-but-impossible instant is unreadable: charged by `_monthly_used`, refused by
  `_ledger_row_is_live` — `tests/test_implausible_booking_instants.py`. Reverting the plausibility guard
  fails three cases (`0 != 3`, `0 != 2`, `False is not None`); the polarity alone fails the release case.
- **(E)** The historical test now pins both edge epochs by equality (LA local midnight = `08:00Z`) with
  rows immediately either side of and exactly on each edge — same file. Opener +1 day and closer removed
  both fail on the equality assertion.

## R36 — Judge review round 7: two release paths that failed OPEN (2026-12-09)

**Candidate (HISTORICAL — round 6; not this tree).** The staged round-6 tree plus the changes below. Suite at the time: `Ran 806 tests ... OK (skipped=3)`.
Both findings are in the release path of `store.py`; the regression file is
`tests/test_release_fails_closed_and_follows_the_row.py` (7 tests) and it is TRACKED in the staged diff.

| ID | Defect | Fix | Evidence | Status |
|---|---|---|---|---|
| R36.1 | **Release failed OPEN when the measurement was unavailable.** `_release_effective_usage` returning `None` left `_measured` false and `_capacity_restored` defaulted to `_row_removed` — the exact inverse of `_monthly_used`, which CHARGES a row it cannot place. The two sides of the comparison also re-tailed telemetry independently, so a row appended mid-release could manufacture (or hide) a delta. The live monthly COUNTER-ONLY path never consulted the floor at all: it decremented a counter and reported a freed slot while `quota_status` still showed the telemetry figure. | ONE snapshot per release, read under the lock and handed to both sides; `None` on either side now returns `capacity_restored: false` with `reason_code: measurement_unavailable`; the counter path measures the same `max(counter, telemetry)` over that snapshot and says `floor_held` when the figure did not move; the ledger half is measured on a DEEP COPY so a release running on counters cannot establish a ledger behind the caller's back (which would strand the remaining counter on the next call). `row_removed` stays separate and truthful. | `test_a_pre_read_that_fails_removes_the_row_but_claims_no_capacity`, `test_a_post_read_that_fails_also_refuses_capacity`, `test_a_request_that_lands_mid_release_cannot_manufacture_a_delta`, `test_the_live_counter_path_is_held_by_the_telemetry_floor`, `test_the_live_counter_path_reports_a_release_the_floor_does_not_hold`. Mutations re-injected on a throwaway copy: defaulting an unmeasured release to restored fails BOTH unmeasured cases (`True is not false`); skipping the counter-path floor fails (c) with `'measurement_unavailable' != 'floor_held'` and (d) with `False is not true`; removing the snapshot plumbing fails the mid-release case with `2 != 1` | `VERIFIED-TEST` |
| R36.2 | **A named-bucket release could bypass a ledger that still charged it.** Authority was gated on `_named_live` — the SPELLING of the addressed key. A reset-day change re-keys the live window while bookings keep the keys they were written under, so a row that still contributed to the CURRENT window under the previously returned qualified key took the counter-only branch: the release decremented a leftover mirror, left the authoritative row charged, and reported success. | For a monthly key with an established ledger, authority comes from a MATCHING ROW's booking instant (`_live_row_index`, window membership under the same single snapshot), not from the key. The removal is bound to that validated index, and both measurements use it. A genuinely counter-only write (no matching contributing row) still takes the counter path; only a `_named_live` key may still borrow ANOTHER live bucket's row (the absorbed-balance shape), so an empty historical/sibling name cannot consume a live charge. | `test_the_original_key_releases_the_still_contributing_row`: reserve under reset day 4 on Dec 20, switch to day 11, release the ORIGINAL `2026-12@2026-12-04` key — the row is removed and usage is 0 after a reload. Control `test_a_counter_only_historical_write_still_uses_the_counter_path` proves the fix is not "always prefer the ledger": the historical counter falls `2 -> 1` and the live row survives. Mutations: restoring the key-based authority fails the regression with the row still charged (`[{'at': 1797768000.0, 'bucket': '2026-12@2026-12-04', 'n': 1}] != []`); making every established ledger authoritative fails the control with `0 != 1` (the historical counter never moved) | `VERIFIED-TEST` |

**Amended by round 8 (R37).** "Failed OPEN" in the two rows above describes the PRE-round-8
composition: the measurement was a `max()` that included the reservation counter and coerced a
missing count to zero, so `measurement_unavailable` was only as good as the composition feeding it.
R37.1 and R37.3 replace it with one explicit measurement taken from the authoritative source.

### R36(a) — Scope exclusions (things this entry does not claim at all)

| # | Exclusion | Why it is outside this entry | Where it is (or is not) covered |
|---|---|---|---|
| S1 | **No live verification.** | Every statement in R36/R37 is a unit-test statement. No running gateway or provider was exercised; nothing here claims the flags were watched on a live release. | Nothing. This is intentionally unclaimed. |
| S2 | **The daily release path.** | The daily counter behaviour is **INTENDED TO REMAIN COMPATIBLE**, not untouched: the daily path shares the revised lock-time clock (one `_snap_now`/`_snap_rd`/`_snap_ts` snapshot) and the shared result construction (`row_removed` / `capacity_restored` / reason block). What it does NOT share is a ledger or a monthly telemetry floor — moving the daily counter is the release there. | `tests/test_release_requires_a_ledger_row.py::TheDailyCounterPathIsUnchanged::test_a_daily_double_release_still_refuses_the_second` pins the counter contract only; the shared clock/result code is exercised incidentally, not asserted per-field. |
| S3 | **`quota_status`'s counter-only monthly branch.** | This entry fixes what a RELEASE may claim. The status reader's own counter path is not given a telemetry-floor check here. | Not covered by any fixture in this tree; see O3. |
| S4 | **Dashboard / CLI / desktop surfaces.** | They consume `alias_window_totals` and `quota_status`; their rendering is outside the release measurement. | Round-7 UI fixtures only (`tests/test_dispatch_split_and_busy_state.py`). |

### R36(b) — Measurement limitations (true even when the code is correct)

1. **The snapshot bounds the claim, not the provider.** Telemetry is read ONCE under the lock; a
   request the provider bills between that snapshot and the write is invisible to the comparison.
   The release can only speak for the figure it measured.
2. **Requests are not dispatches.** `telemetry` counts API requests; the ledger counts bookings. A
   delegated child that greps for a hundred turns spends ~100 requests and 1 booking, so the
   telemetry floor can legitimately hold usage high with an almost-empty ledger. That is why the
   floor exists and why `capacity_restored` is often false on a real release.
3. **A named historical bucket has TWO pass conditions (superseded by R39).** A LEDGER-BACKED
   historical release is a ROW removal: the booking row of the addressed cycle is identified and
   removed, and `released` is false with `reason_code: outside_window` because the slot is not part
   of the current window. A COUNTER-ONLY historical write (no row at all) keeps the counter
   contract. The older definition here — "`released` means the named bucket's charge fell" — is
   withdrawn where it contradicts the headroom rule: a decrement that leaves a ledger row on disk
   is exactly the defect R39.1 fixes.
4. **Counters can move while nothing is freed.** On a ledger-authoritative release the counter is
   rewritten to follow the rows (R37.1's fixture shows it falling 3 -> 2 with no capacity returned),
   and `row_removed` is true for a counter decrement as well as a row removal. `capacity_restored`
   — never the counter, never `row_removed` — is the capacity claim.
5. **An unreadable row is refused, not measured.** A matching row whose instant cannot be placed
   makes the release refuse (`reason_code: unplaceable_row`, R37.2). No figure is published for it;
   `_monthly_used` keeps charging it, so the reader is conservative while the release is silent.

### R36(c) — OPEN requirements, with a fixture or procedure and an explicit pass condition

| ID | Requirement | Fixture / procedure | Explicit pass condition | Status |
|---|---|---|---|---|
| O1 | A release observed on a live gateway against a real provider | Start the gateway with a capped monthly alias, exhaust it, call `release_alias_slot` through the real dispatch path, and read `quota_status` plus the provider's usage page before and after | `capacity_restored` true iff available headroom under the cap INCREASES: headroom is `max(0, cap - effective_usage)`, measured with the same authority on both sides of the write (ledger path `max(live ledger total, telemetry)`; counter-only path `max(counter, telemetry)`), and the claim requires `headroom_after > headroom_before`. A count that falls while the alias is still at its cap (usage 4 -> 3 at cap 2) is `still_exhausted`, NOT capacity; usage held flat by the floor is `floor_held`; an unmeasured side is `measurement_unavailable`; `row_removed` is reported separately in all three. The two surfaces agree on `used`; a refused release leaves usage unchanged | **OPEN** — never attempted |
| O2 | A HISTORICAL named bucket that also has telemetry rows in its own window | Extend `tests/test_release_measurement_is_authoritative.py` with a `2025-01` bucket holding counter 2, one row-free release, and 2 telemetry rows dated inside Jan 2025; release `month="2025-01"` | The historical counter falls 2 -> 1, `reason_code` is `floor_held` when the Jan-2025 floor is >= 2, and the LIVE figure does not move | **OPEN** — no fixture yet; the current historical fixture has an empty telemetry window |
| O3 | `quota_status`'s counter-only monthly branch consults the telemetry floor | Point `alias_window_totals` at a counter of 1 with 3 telemetry requests for a live monthly alias with no ledger, then read `quota_status` | `used` is 3 (the floor), not 1; the release path already returns `floor_held` for the same fixture | **OPEN** — reader-side change not made |
| O4 | A row removed while a telemetry request lands mid-release is not double-counted by the NEXT read | Append a telemetry row between the release's post-read and a fresh `quota_status` | The fresh read reports the appended request once — the release's snapshot does not suppress it | **OPEN** — the mid-release fixture only proves one snapshot is TAKEN, not what the next read sees |

## R37 — Judge review round 8: the release MEASUREMENT was composed of untrustworthy inputs (2026-12-09)

**Candidate (HISTORICAL — round 8; not this tree).** The staged round-7 tree plus the changes below. Suite at the time: `Ran 815 tests ... OK
(skipped=3)`. Three defects, all in how `release_alias_slot` decides what "usage" was on either side
of a write. The regression file is `tests/test_release_measurement_is_authoritative.py` (9 tests,
TRACKED in the staged diff; 7 defect tests + 2 controls).

**The shape of the fix: ONE measurement with its validity attached.** `_release_effective_usage`
returns a non-negative int that was actually taken — `0` included — or `None` for "no measurement";
the release claims capacity only from a decrease between two taken measurements, and `None` on
either side refuses with `measurement_unavailable`. The value is computed from the AUTHORITATIVE
source for the path and from nothing else: `max(live ledger total, telemetry requests)` for a
ledger-authoritative release, `max(addressed counter, telemetry requests)` for a counter-only write.
Every count is read through `_explicit_count`, which accepts only an explicitly reported,
non-negative integral number; absent, null, boolean, string, NaN/inf, negative or fractional is
UNAVAILABLE. This replaces three defensive checks layered on the old `max()`.

| ID | Defect | Fix | Evidence (named, tracked) | Status |
|---|---|---|---|---|
| R37.1 | **THE MEASUREMENT INCLUDED THE COUNTER IT IS SUPPOSED TO DISTRUST.** The ledger-authoritative path returned `max(_monthly_used(...), alias_window_totals(...)["used"])`, and that second term is `max(reservation counter, telemetry)`. A bucket with one live row, two stale rows, a counter of 3 and a telemetry floor of 2 measured 3; after the live row was removed and the release itself rewrote the counter to 2 (the stale rows), the same bucket measured 2. Judge, verbatim: *"Authoritative effective usage was 2 on both sides, so no capacity returned."* | A ledger-authoritative release compares `max(live ledger total, telemetry request count)` ONLY. The aggregate reservation counter is not consulted, not even as a floor; the counter-only path keeps `max(counter, telemetry)` because there the counter IS the reservation. | `test_a_counter_that_moves_with_no_capacity_returned_claims_nothing`: day-4 key addressed under reset day 11 (not the live key, so its raw counter is what `alias_usage` reports), one live row + two stale rows in that bucket, counter 3, floor 2. Asserts the independently restated authoritative figure is 2 before AND after a reload, `capacity_restored: false`, `reason_code: floor_held`, two stale rows left. Control `test_the_same_fixture_reports_a_release_when_the_figure_really_falls` (same fixture, floor 0) reports the release 1 -> 0, so the flag is not a constant. **Mutation** (add `_explicit_count(entry, "reserved")` back into the ledger return): `True is not false : nothing was freed, so the call must not report a returned slot: {'released': True, 'row_removed': True, 'capacity_restored': True, ...} (counter 3 -> 2)` — the judge's exact shape | `VERIFIED-TEST` |
| R37.2 | **AN UNREADABLE ROW WAS TREATED AS AN ABSENT ROW.** For a named key that is no longer the live key after a reset-day change, `_live_row_index` returned the same value for "no row" and "a row is here but its instant cannot be placed". The release then took the counter-only branch, decremented the old key's mirror and reported success — while `_monthly_used` still charged the unreadable row (it fails closed). | `_live_row_index` now returns `(index, unplaceable)`: a matching row whose window state is `None` sets the second element, and an unreadable ledger sets it too. `release_alias_slot` refuses BEFORE any mutation when the addressed key has no live pick but does have an unplaceable one, with `reason_code: unplaceable_row` — distinct from `nothing_recorded` and from `no_ledger_row`. | `test_the_release_is_refused_and_the_counter_is_not_touched`: counter 1 + one row stamped `10**100` under the day-4 key, released by that key under reset day 11. Asserts the counter stays 1, no row removed, `released: false`, `reason_code: unplaceable_row`, and `quota_status` still 1 after reload. Control `test_a_readable_stale_row_under_the_same_key_still_allows_the_counter_path` (same shape, row booked Nov 20) still decrements and reports `released: true`, so the fix is "unreadable", not "any row refuses". The R36 control `test_a_counter_only_historical_write_still_uses_the_counter_path` still passes unchanged. **Mutation** (treat `state is None` as `continue`, return `(None, False)`): `0 != 1 : the counter must be UNTOUCHED ... {'released': True, 'row_removed': True, 'capacity_restored': True, ...}` | `VERIFIED-TEST` |
| R37.3 | **MEASURED ZERO IS NOT UNAVAILABLE.** `int((tot.get(alias) or {}).get("used") or 0)` turned a missing alias or a present-but-null `used` into a measured 0, so a post-read that came back SHORT (rather than raising) could manufacture a decrease. The existing failure test only injected an EXCEPTION, so this shape was never exercised. | The result must be a non-empty mapping that EXPLICITLY CARRIES both required counts: `reserved` and `api_requests` must each be PRESENT and valid (`_explicit_count`) on EVERY path — presence-triggered validation let a ledger-path result of `{api_requests: 0}` through, and a falling ledger total then produced `capacity_restored: true`. `used` is optional, but if present it must be valid. On the ledger path the enforced `reserved` is COMPLETENESS ONLY: it is never part of the figure. A null/absent field, a bare `None` alias entry or an empty result is `None` (unavailable), never 0; an explicitly reported `0` remains a measurement. | Four tests, before- and after-read, on both paths: `test_ledger_before_read_incomplete` (`{}` on the pre-read), `test_ledger_after_read_incomplete_with_a_null_used` (`{"flint": {"used": None}}` on the post-read), `test_counter_only_before_read_incomplete`, `test_counter_only_after_read_incomplete` (same two shapes on the historical-counter path). Each asserts `reason_code: measurement_unavailable`, `capacity_restored: false`, no capacity claim, and the real mutation still reported (`row_removed`, one row left / counter 2 -> 1). Control `test_an_explicit_zero_is_still_a_measurement` (explicit `reserved: 0, api_requests: 0, used: 0`) still reports the release, so "unavailable" did not swallow measured zero. **Mutation** (restore the `int(... or 0)` extraction): 4/4 fail — `True is not false` on three and `'floor_held' != 'measurement_unavailable'` on `test_counter_only_before_read_incomplete`. **Narrowed (round 9):** four more tests — `test_ledger_before_read_omitting_reserved_is_unavailable`, `test_ledger_before_read_omitting_api_requests_is_unavailable`, `test_ledger_after_read_omitting_reserved_is_unavailable`, `test_ledger_after_read_omitting_api_requests_is_unavailable` — pin REQUIRED-PRESENCE on the ledger path (the path that accepted `{api_requests: 0}`), each omitting one required field while the other is valid. Mutation (validate only fields that are present; coerce missing to 0): 4/4 fail with `True is not false ... headroom_before: 8, headroom_after: 9`. Scope: the two release measurement paths (`include_ledger` True/False), not every reader that may call `alias_window_totals`; completeness of third-party or future results beyond these paths is unclaimed | `VERIFIED-TEST` |

**What R37 does not change.** The row-selection identity (R35.3), the reset-day row following
(R36.2), the single telemetry snapshot and the counter-path floor (R36.1) are untouched. The three
limits R36(b) still hold, and O1–O4 remain OPEN — R37 is a unit-test statement, not live evidence.

**Documentation debt closed here.** R36's former "Open acceptance criteria" list mixed scope
exclusions with measurement limitations and one real fixture gap, and described the daily path as
"untouched" — inaccurate, because it shares the revised lock-time clock and result construction.
R36(a)/(b)/(c) separate those categories, give every open item a fixture or procedure and an
explicit pass condition, and state the daily counter behaviour as INTENDED TO REMAIN COMPATIBLE.
R35.3 is narrowed to the removal identity its fixtures demonstrate.

## R38 — Judge review round 9: the CONTRACT was wrong, not just an edge (2026-12-09)

**Candidate (HISTORICAL — round 9, not this tree).** The staged round-8 tree plus the changes below. Suite on that tree: `Ran 823 tests ... OK
(skipped=3)` (815 + 8 new: 4 headroom, 4 required-count). No commits; everything staged. Round 9's
first finding is a contract defect, so the DEFINITION changed rather than adding a fourth guard.

**The corrected capacity contract.** Effective usage is the figure `_release_effective_usage` takes
(`max(live ledger total, telemetry)` on the ledger path, `max(addressed counter, telemetry)` on the
counter-only path). Available headroom is `max(0, cap - effective_usage)`. `capacity_restored` is
true ONLY when `headroom_after > headroom_before`. `released` is an alias for that same answer;
`row_removed` is a separate fact reported in EVERY outcome. "Usage went down" is not capacity:
at cap 2, usage 4 -> 3 removes a real booking and leaves zero headroom.

| ID | Defect | Fix | Evidence (named, tracked) | Status |
|---|---|---|---|---|
| R38.1 | **"USAGE WENT DOWN" WAS TREATED AS "CAPACITY CAME BACK".** The release compared `used_after < used_before`. At cap 2, a measured decrease from 4 to 3 left zero available slots, yet `released` and `capacity_restored` were both true. The booking mutation was real; the capacity claim was not. | The monthly path compares HEADROOM, `max(0, cap - effective_usage)`, before and after the mutation. Three distinct non-capacity outcomes are reported: `still_exhausted` (usage fell, headroom did not — the alias is still at its cap), `floor_held` (usage was held unchanged by the telemetry floor), `measurement_unavailable` (one side could not be measured). The result also publishes `headroom_before`/`headroom_after`. The daily counter path is intentionally unchanged — no ledger and no shared monthly floor, so moving the counter IS the release there. | `tests/test_release_capacity_is_headroom.py` (4). Over-cap on BOTH paths: ledger `cap=2, usage 4 -> 3` asserts `row_removed: true`, `headroom_before/after == 0`, `capacity_restored: false`, `reason_code: still_exhausted`; counter-only historical bucket `4 -> 3` at cap 2 asserts the same after a real counter decrement. Control `test_cap_two_usage_two_to_one_reports_restored_capacity` (2 -> 1, headroom 0 -> 1) is true; control `test_a_flat_floor_reports_floor_held` (cap 5, floor 3 held) is false with `floor_held`. **Mutation** (revert the comparison to usage): 2/2 over-cap tests fail with `True is not false : ... {'released': True, 'row_removed': True, 'capacity_restored': True, ..., 'headroom_before': 0, 'headroom_after': 0}` | `VERIFIED-TEST` |
| R38.2 | **PARTIALLY POPULATED MEASUREMENTS WERE ACCEPTED.** R37.3 requires explicit `reserved` and `api_requests` counts, but the ledger path only validated `reserved` if it was PRESENT. A post-read containing only `{api_requests: 0}` was accepted, and a falling ledger total then produced `capacity_restored: true`. | `reserved` and `api_requests` must each be PRESENT and valid on EVERY path; an absent or invalid one makes the measurement unavailable. `used` remains optional-but-valid-if-present. This is COMPLETENESS, not arithmetic: on the ledger path `reserved` is still not part of the figure, so R37.1's exclusion of the counter is untouched. | Four tests in `tests/test_release_measurement_is_authoritative.py`: `test_ledger_before_read_omitting_reserved_is_unavailable`, `test_ledger_before_read_omitting_api_requests_is_unavailable`, `test_ledger_after_read_omitting_reserved_is_unavailable`, `test_ledger_after_read_omitting_api_requests_is_unavailable` — each omits ONE required field while the other is valid; all assert `row_removed: true`, `capacity_restored: false`, `measurement_unavailable`. The explicit-zero control is unchanged. **Mutation** (validate only fields that are present, coerce missing to 0): 4/4 fail with `True is not false ... headroom_before: 8, headroom_after: 9` | `VERIFIED-TEST` |
| R38.3 | **THE HISTORICAL TEST DID NOT PIN THE TIMEZONE OF THE BOUNDARY CALCULATION.** It built fixture timestamps in Los Angeles and then asserted literal `08:00Z` edges, but `alias_window_totals` resolved the boundary through the HOST's `_local_tz`. Passing `reset_day=11` does not set a timezone. On a UTC host the boundary was `00:00Z` and the test's premise was false. | The real boundary calculation runs under a controlled `America/Los_Angeles`: `tests/test_nonfinite_and_historical_window.py` patches `orchestrate.store._local_tz` for the `alias_window_totals` call, and additionally asserts `window_start != midnight UTC`. The module passes with `TZ=UTC`. | `TZ=UTC python -m unittest tests.test_nonfinite_and_historical_window` -> `Ran 5 tests ... OK`. **Mutation A** (drop the `_local_tz` control, run under `TZ=UTC`): `AssertionError: 1793750400.0 == 1793750400.0 : the boundary must be computed in America/Los_Angeles, not in the host's zone (UTC midnight)`. **Mutation B** (opener +1 day, with the control in place, `TZ=UTC`): `1793865600.0 != 1793779200.0`. **Mutation C** (closer removed, `+inf`, `TZ=UTC`): `inf != 1796371200.0` | `VERIFIED-TEST` |

**Documentation corrections made in this pass.** R36(c) O1's pass condition said capacity is
restored if EITHER the provider count or the ledger total falls — it now requires an INCREASE in
available headroom and names the three non-capacity outcomes. R35.5 is narrowed to "the calculation
is correct when the process zone is Los Angeles"; it does not claim a deployed host's zone. R37.3 is
narrowed to the two release measurement paths and states that the required `reserved` is
completeness only. R30b's `Ran 741 tests` run is labelled HISTORICAL and the current candidate is
identified separately in R40 (the 823-test tree described here is HISTORICAL).

**What R38 does not change.** The daily release path, the row-selection identity (R35.3), the
single telemetry snapshot (R36.1), reset-day row following (R36.2) and the plausibility/non-finite
handling (R35.4) are untouched. O1–O4 remain OPEN: this is a unit-test statement, not live
evidence, and no fixture here observes a deployed host's timezone.

## R39 — Judge review round 10: a named HISTORICAL release left the ledger booking intact (2026-12-09)

**Candidate (HISTORICAL — round 9; NOT this tree).** The staged round-9 tree plus the changes below. Suite on that tree: `Ran 881 tests
... OK (skipped=3)`; README's quoted count was synced mechanically by
`scripts/sync-test-count.py` (`--check` passed: "README says 881 tests, suite has 881"). No commits;
everything staged. Round 10 rejected that candidate on one A defect and one B test-quality defect;
both were fixed there. The two touched files were
`tests/test_named_release_removes_the_historical_row.py` (new, 5 tests) and
`tests/test_release_measurement_is_authoritative.py` (13 -> 24 tests).

**The 881 figure is reconciled, and it is NOT this candidate's count.** 881 = 823 (the round-8 tree) +
5 (the new historical-release module) + 11 (the measurement module 13 -> 24) + **42 tests belonging to
the Config-page rework that was still in that tree and is deliberately NOT in this candidate** (it was
shelved before the accounting-only tree was measured). So the earlier 839 arithmetic was correct for
the accounting share; the missing 42 were Config work, not accounting tests. The current candidate is
the accounting-only tree in R40 and has its own measured count (835).

**The corrected release contract, stated separately per kind of charge.**

* A **ledger-backed** charge is released as a ROW. When the addressed key is cycle-qualified and the
  ledger holds a row in THAT cycle — whether or not the row is inside the CURRENT live window — the
  release identifies the row (`_cycle_key_window` + `_cycle_row_index`, membership judged against
  the cycle the KEY names) and removes it BY INDEX, then rewrites that bucket's counter from its
  remaining rows. It reports `row_removed: true`, `released`/`capacity_restored` false and
  `reason_code: outside_window`, because an ended cycle's booking was never part of the window being
  read. Because the ROW is gone, the booking must not revive after a change of `billing_reset_day`
  and a reload — the assertion the old behaviour failed.
* A **counter-only** charge — a write the ledger never recorded (an explicitly named historical
  month, written straight into the counters) — keeps the counter contract: `released` follows the
  headroom comparison on `max(counter, telemetry)`. This is the control that stops the fix
  degenerating into "always prefer the ledger".
* An addressed key whose row cannot be placed (`NaN`, `10**100`, unreadable ledger) still REFUSES
  before any mutation (`unplaceable_row`), never a counter decrement that leaves the row charged.

| ID | Defect | Fix | Evidence (named, tracked) | Status |
|---|---|---|---|---|
| R39.1 | **A NAMED HISTORICAL RELEASE COULD DECREMENT A COUNTER WHILE LEAVING THE LEDGER ROW ON DISK.** Judge, verbatim: *"reserve on Dec 20 under reset day 4, then release the returned Dec 4 key on Jan 6 while still on day 4, with no telemetry floor. The row is outside the current window, so the release can report restored historical headroom from the counter decrement while leaving the row on disk. Switching to reset day 11 on Jan 6 puts Dec 20 back in the live window, where the supposedly released booking is charged again."* Authority was decided by `_live_row_index` alone (LIVE window) plus `_named_live` (key spelling); an ended cycle's row was neither, so the counter branch ran. | `_cycle_key_window` resolves the window a cycle-qualified key NAMES (or `(None, None)` for a bare key); `_cycle_row_index` returns the first placeable row filed under that key within that cycle, and `(None, True)` for an unplaceable one. `release_alias_slot` uses it whenever `_live_row_index` finds no live row, removes THAT index, and sets `_outside_window` so the capacity block reports `outside_window` instead of inventing headroom. When the addressed cycle holds a row only under a DIFFERENT bucket spelling, `_cycle_foreign_row` detects it and the release REFUSES (`ambiguous_cycle_row`) without touching the counter — the alternative is a decrement with a charged row still on disk. A bare key names no cycle window, so the foreign-row guard does not apply to it. | `tests/test_named_release_removes_the_historical_row.py` (5). The judge's exact sequence: REAL `reserve_alias_slot` Dec 20 under reset day 4, advance to Jan 6 still on day 4, release the returned `2026-12@2026-12-04` key, then fresh loads under day 4 AND day 11. Asserts the persisted rows are `[]`, the addressed counter is 0, `row_removed: true`, `released`/`capacity_restored` false, `reason_code: outside_window`, and `used == 0` under BOTH policies — the booking does not revive. A third test pins that the leftover bare projection counter cannot charge the alias; a fourth pins the `ambiguous_cycle_row` refusal (`row_removed: false`, counter untouched, row left). Control `test_a_counter_only_historical_write_releases_through_the_counter` keeps the counter path alive (`2 -> 1`, `released: true`, no row invented). **Mutation** (`_cycle_row_index` returns `(None, False)`, restoring the counter-only branch for a ledger-backed historical key): `AssertionError: 1 != 0 : switching billing_reset_day back over the booking instant must not revive a RELEASED reservation: the row has to be gone from disk, not merely decremented in a counter` | `VERIFIED-TEST` |
| R39.2 | **THE NULL-USED FIXTURE PROVED TOO LITTLE.** Judge, verbatim: *"The null-used fixture also omits both required counts, so it passes even if validation of a present but invalid used field is removed. The tests cover required-field absence but do not isolate invalid values in otherwise complete measurements, and the single-field omission tests exercise only the ledger path."* `INCOMPLETE_NULL_USED` was `{alias: {used: None}}` — invalid `used` AND both required counts missing — and every omission case ran on the ledger path. | `tests/test_release_measurement_is_authoritative.py` now isolates the `used` field: on BOTH paths, before AND after the read, an otherwise COMPLETE result (`reserved` and `api_requests` valid) supplies one invalid `used` — null, string, `NaN`, negative — and every case asserts `measurement_unavailable`, no capacity claim, and the real mutation (one row left / counter 2 -> 1). One-required-count-missing cases were added for the counter-only path (both sides, both fields). Controls retained and extended: explicit zero on the ledger AND counter paths, and an OMITTED optional `used` on both paths must still be a measurement. | 11 new test methods (`test_ledger_before_read_with_an_invalid_used_is_unavailable`, `..._after_read_...`, the counter-only pair, the four counter-only omission cases, `test_counter_only_explicit_zero_is_still_a_measurement`, and the two `omitting_the_optional_used` controls). **Mutation** (delete the `if "used" in entry and _explicit_count(entry, "used") is None: return None` guard): 4/4 invalid-`used` subcases fail with `True is not false : an unavailable measurement is not a returned slot: {'released': True, 'row_removed': True, 'capacity_restored': True, ... 'headroom_before': 8, 'headroom_after': 9}`. The OLD null fixture still passes under that mutation, which is exactly the judge's point | `VERIFIED-TEST` |

**What R39 does not change.** The headroom contract (R38.1), the exclusion of the aggregate counter
from an authoritative measurement (R37.1), the single telemetry snapshot and counter-path floor
(R36.1), the unreadable-row refusal (R37.2), required-count validation (R37.3/R38.2) and the daily
release path are untouched. O1–O4 remain OPEN: this is a unit-test statement, not live evidence.
R36(b).3's older "`released` means the named bucket's charge fell" definition is withdrawn where it
contradicts the headroom rule, replaced by the two pass conditions stated above.

## R40 — Judge review round 11: identification order, evidence reconciliation, required-field validity (2026-12-09)

**Candidate — the ONLY entry in this file that describes the submitted tree.** (HISTORICAL: "submitted" here
means *at the time of this entry*. R42 and R43.1 supersede it — the current candidate is `1217728` plus its
pending fix, and nothing in this entry describes that tree.) The accounting-only
staged tree: `HEAD = 41f0e053ccf5edf689109db6ff57151fe1c95173`; the index tree id and diff fingerprint
are in the tree-bound proof record named below. Suite, run in an ISOLATED CHECKOUT of that exact tree
(not the working tree): `python -m unittest discover -s tests -q` -> `Ran 835 tests ... OK
(skipped=3)`, exit status 0. Judge fingerprint this supersedes: `36ff74c8d9cfb932`. No commits, no
pushes; 16 paths staged (`store.py`, `README.md`, `docs/REQUEST-LEDGER.md`, 13 accounting test
modules).

**Tree-bound proof record.** `C:/Users/rbf70/AppData/Local/hermes/cache/proofs/orchestrate-round11-proof.json`.
It states the command, the output tail, the exit status, `git rev-parse HEAD`, `git write-tree` of the
index, the sha256 diff fingerprint, the number of test modules, and the superseded judge fingerprint.
It is written OUTSIDE the candidate on purpose: embedding the tree id in a file THAT IS PART OF the
tree would change the very tree it identifies. The record is the authority for the two ids; this entry
quotes its numbers.

**Test inventory — adds up EXACTLY to 835, the measured count of this tree.** 96 test modules.
- Pre-existing suite (every module outside the accounting change): **755** tests.
- The 13 staged accounting test modules: **80** tests — `test_bare_balances_migrate_as_the_reader_max.py` 2,
  `test_implausible_booking_instants.py` 5, `test_legacy_balance_migrates_with_the_counter.py` 3,
  `test_named_release_removes_the_historical_row.py` 6, `test_nonfinite_and_historical_window.py` 5,
  `test_prior_writer_rollback_rejected.py` 6, `test_release_capacity_and_snapshot.py` 3,
  `test_release_capacity_is_headroom.py` 4, `test_release_fails_closed_and_follows_the_row.py` 7,
  `test_release_identity_and_oversized_ts.py` 3, `test_release_measurement_is_authoritative.py` 28,
  `test_release_requires_a_ledger_row.py` 4, `test_rollback_seal_detects_foreign_write.py` 4.
- **755 + 80 = 835.** Round 11 contributes 5 of those 80: 1 mixed-row ordering regression (A1) and 4
  present-but-invalid required-field methods (B); `unittest` counts a method once, however many
  parameterized sub-cases it runs.

**History — every other `Ran ...` figure is HISTORICAL and bound to a DIFFERENT tree.** `741` =
round-5 SLICE 1; `789` = round-5 tree (R35); `806` = round-6 tree (R36); `815` = round-7 tree (R37);
`823` = round-8 tree (R38); `881` = round-9 tree (R39), which still contained the 42-test Config-page
rework that is NOT in this candidate. `830` was THIS accounting-only tree at the START of round 11
(measured here before the two fixes); 830 + 5 = 835. None of the 741/789/806/815/823/881 figures
describes this tree and none may be quoted as the candidate's count.

### R40.1 (A) — a named historical release selected a LIVE row filed OUTSIDE the addressed cycle

Judge, verbatim: *"For a named historical qualified key, release_alias_slot accepts `_live_row_index`
before checking the cycle named by the key. On Jan 6 under reset day 11, a release of
`2026-11@2026-11-04` can remove a Dec 20 row filed under that key instead of a Nov 20 row filed under
the same key: Dec 20 is live today but outside the addressed Nov 4-Dec 4 cycle. That frees current
headroom for the wrong booking and leaves the addressed booking on disk."*

**Fix — the order is now:** resolve the addressed cycle FROM THE KEY (`_cycle_key_window`) -> find the
row that belongs to THAT cycle (`_cycle_row_index`) -> only THEN ask whether that validated row is also
live today (`_ledger_row_is_live`), to measure what its removal is worth. A row that is live today but
filed outside the addressed cycle is never selected by a named historical release. A BARE key names no
cycle, so it keeps the live-first identity.

**Regression:**
`tests/test_named_release_removes_the_historical_row.py::ANamedHistoricalReleaseSelectsTheAddressedCyclesRowFirst::test_the_addressed_booking_goes_and_the_live_outside_row_survives`.
BOTH rows are filed under `2026-11@2026-11-04` (counter 2); release on Jan 6 under reset day 11. It
asserts (a) the EXACT persisted survivor is the Dec 20 row, (b) the addressed counter is 1 (the
survivor), (c) live usage/headroom after a fresh load is UNCHANGED, and (d) a Nov 25 read under reset
day 4 (inside the addressed cycle) is 0 — the removed Nov 20 booking does not revive.

**Mutation** (restore live-index-first ordering: `if True:` in place of the addressed-cycle gate):
the regression FAILS with `AssertionError: Lists differ: [{'at': 1795176000.0, ...}] !=
[{'at': 1797768000.0, ...}]` — the old code removed the Dec 20 row and left the Nov 20 row, exactly the
judge's defect.

### R40.2 (A) — the release proof was not reconciled to the candidate

Fixed by the inventory and the tree-bound record above. `881` is reconciled as 823 + 5 + 11 + 42 Config
tests and is HISTORICAL; the 823/815/806/789/741 runs are HISTORICAL with the tree they came from; this
entry alone describes the submitted tree. The R35 UI and push-flag notes describe work ABSENT from this
diff and are labelled OUT OF SCOPE / HISTORICAL, with their evidence excluded from the accounting
record. The R39.1 row's "uses it whenever `_live_row_index` finds no live row" describes the round-10
tree; R40.1 replaces that ordering.

### R40.3 (B) — a present-but-INVALID required count was never isolated

Judge, verbatim: *"The staged tests isolate invalid values for optional used and missing values for
required reserved and api_requests. They do not isolate a present-but-invalid value in either required
field while the other fields are valid."*

**Fix:** `tests/test_release_measurement_is_authoritative.py` now has four methods that feed an
otherwise COMPLETE result whose ONLY defect is one REQUIRED field — `reserved` and `api_requests`
alike, with `null`, string, `NaN`, negative and infinity — on the ledger path and the counter-only
path, before AND after the write. Each asserts `measurement_unavailable`, no capacity claim, and the
true persisted mutation (one row left / counter 2 -> 1). `used` and the other required field stay valid,
so the case isolates exactly the field under test.

**Mutation** (bypass the validity check for one field at a time): bypassing `reserved` yields
`Ran 4 tests ... FAILED (failures=10, errors=10)` with
`AssertionError: True is not false : an unavailable measurement is not a returned slot: {'released':
True, 'row_removed': True, 'capacity_restored': True, ... 'headroom_before': 8, 'headroom_after': 9}`;
bypassing `api_requests` yields `Ran 4 tests ... FAILED (errors=20)` with
`TypeError: '>' not supported between instances of 'NoneType' and 'int'` inside
`_release_effective_usage`. Both fields therefore have their own failing cases.

**Scope.** Unit tests only; O1–O4 remain OPEN and no live gateway was observed. The daily release path,
the headroom contract (R38.1) and the single-snapshot rule (R36.1) are untouched.

## R41 — Judge review round 12: explicit release requests, persisted cycle bounds, one resolver (2026-12-09)

**Candidate — the ONLY entry that describes the SUBMITTED tree.** (HISTORICAL: superseded by R42, whose
nine-commit push made that work public, and by R43.1 — the current candidate is `1217728` plus its pending
fix.) Working tree on top of
`459ff88` (`main`, clean at the start of the change). No commit and no push: this is a fresh change on
top of a pushed commit. Suite, run from the plugin root: `python -m unittest discover -s tests -q` ->
`Ran 893 tests ... OK (skipped=3)`, exit status 0. Baseline was `Ran 886 ... OK (skipped=3)`; round 12
adds 7 test methods (2 in `test_named_release_removes_the_historical_row.py`, 2 net in
`test_release_measurement_is_authoritative.py`, 3 in `test_nonfinite_and_historical_window.py`).
Every `Ran ...` elsewhere in this file is HISTORICAL and bound to its own tree.

Findings A, B1 and B2 have ONE root cause: the release path had implicit fallbacks, and cycle bounds
were re-derived from the key at read time instead of being recorded when the booking was made. The fix
is the contract below, not three separate patches.

### R41.1 — The release request matrix (`request=`)

`release_alias_slot(..., request="qualified"|"bare"|"counter_only")`; omitted, the old inference is
kept: a key spelling a cycle (`YYYY-MM@YYYY-MM-DD`) is `qualified`, a bare month or implicit release is
`bare`. An unknown request raises `ValueError` rather than guessing. `bucket`, `request` and (for a
qualified bucket) `legacy_bounds` are returned in every result.

| request | exact row IN the addressed cycle | only a FOREIGN row in that cycle | only a SAME-KEY row OUTSIDE that cycle | no row at all |
|---|---|---|---|---|
| `qualified` | remove THAT row (`row_removed`; `outside_window` if it is not live today) | refuse `foreign_cycle_row`, nothing mutated | refuse `row_outside_addressed_cycle`, nothing mutated | refuse `no_booking`, nothing mutated (when the ledger is established) |
| `bare` / implicit | legacy live-first identity, including the UNCHANGED legacy fallback scan | legacy `ambiguous_cycle_row` when the cycle holds a foreign row and the key is not live | row may be left alone; the legacy counter path remains available | counter path (`nothing_recorded` when empty) |
| `counter_only` | n/a | n/a | n/a | decrement the counter when the alias has NO ledger row at all; ANY row refuses `booking_row_present` |

`qualified` NEVER runs the fallback scan. That scan was the A defect: on Dec 21 under reset day 11,
releasing `2026-12@2026-12-11` with no row of its own found the Dec 20 booking filed under
`2026-12@2026-12-04` (live in the addressed cycle) and removed it — a booking the caller never
addressed. The four qualified outcomes are exhaustive and each has a regression.

### R41.2 — Persisted cycle bounds, and the ONE resolver

Every monthly booking written by `reserve_alias_slot` now stores the window it was booked against on
the ledger row:

```json
{"at": 1796947230.0, "bucket": "2026-12@2026-12-11", "n": 1,
 "cycle": {"start": 1796947200.0, "end": 1799625600.0, "zone": "UTC"}}
```

The same pair is recorded on the bucket's `booked_keys` metadata as `cycle_start` + `cycle_end` +
`zone`. `_resolved_cycle_window(key, data)` is the ONE resolver: it returns the persisted pair when
present, otherwise derives the civil date as before and flags `legacy_bounds: true`. Historical reads
(`alias_window_totals(bucket=...)`), release validation (`_cycle_row_index`, `_cycle_foreign_row`) and
the reported `legacy_bounds` all call it, so they cannot disagree. Release MEASUREMENT still passes its
explicit live-window epochs and therefore still prices the live slot; validation and history share the
persisted edges.

**The fallback is ONE-WAY.** A row written before this change has no bounds. It is derived exactly as
before, reported as `legacy_bounds: true`, and nothing ever writes derived bounds back onto it: a
derived value was never the booking's own, so freezing it would manufacture evidence. There is no path
from `legacy_bounds: true` to a stored pair; only a NEW booking persists bounds.

**R41.3 — B2: a bucket keeps the edges it was written with.** The key stores a civil date, but
`_cycle_key_window` used to resolve that date through the timezone in effect AT READ TIME. A bucket
written under UTC and reopened under America/Los_Angeles moved its opening epoch eight hours later
(measured: `1796976000.0 != 1796947200.0`) and excluded a booking made just after the original
opening. Persisted bounds fix that: the test writes under UTC, reopens under Los Angeles, and asserts
the exact opening and closing epochs, that `[open, close)` keeps a booking one second inside and drops
one second outside, and that release validation uses the same edges. **The fixture-portability claim in
R35.5 and this production contract are DIFFERENT properties:** R35.5 pins Los Angeles while varying the
host to prove the CALCULATION is host-independent; R41.3 proves a PERSISTED bucket retains its original
edges across a timezone change, which no host-portability fixture can establish.

### R41.4 — Tests and mutation proofs

| Finding | Regression | Mutation (re-injecting the defect) |
|---|---|---|
| A: explicit qualified key removed a foreign live row | `tests/test_named_release_removes_the_historical_row.py::AnExplicitQualifiedKeyNeverBorrowsAnotherLiveRow::test_4_the_foreign_row_is_refused_and_nothing_is_mutated` — foreign-only, `request="qualified"`, asserts `foreign_cycle_row`, `row_removed/released/capacity_restored` false, `budget.json` BYTE-IDENTICAL, both counters 1, the foreign row still present. Companion `test_5_no_row_at_all_refuses_no_booking`. | `_qualified_request = False` (restore legacy fallback): `AssertionError: None != 'foreign_cycle_row' ... {'released': True, 'row_removed': True, 'capacity_restored': True, ... 'headroom_before': 9, 'headroom_after': 10}` — the foreign row was removed and headroom claimed. |
| B1: out-of-cycle same-key row fell through to a counter decrement | `tests/test_release_measurement_is_authoritative.py::AnUnreadableRowIsNotAnAbsentRow::test_a_readable_row_outside_the_addressed_cycle_refuses_the_counter` — Nov 20 row under the day-4 key addressed on Dec 21 under day 11; asserts `row_outside_addressed_cycle`, nothing mutated (byte-identical), counter 1, row retained. Separate positive control `test_a_genuine_counter_only_charge_still_releases` and refusal `test_counter_only_refuses_when_any_ledger_row_exists`. | Hide the out-of-cycle state and the `no_booking` refusal: `AssertionError: None != 'row_outside_addressed_cycle' ... {'released': True, 'row_removed': True, 'capacity_restored': True, ... 'headroom_before': 9, 'headroom_after': 10}` — the old counter-restored-headroom fallthrough. |
| B2: bounds re-derived through the read-time zone | `tests/test_nonfinite_and_historical_window.py::PersistedCycleBoundsSurviveTimezoneChanges` (3) — write under UTC, reopen under LA, exact epochs and edge membership; legacy row reports `legacy_bounds: true` and still resolves; release uses the persisted bounds for a booking one second inside (removed) and one second outside (refused). | Ignore persisted bounds (`_resolved_cycle_window` skips the stored pair): `AssertionError: 1796976000.0 != 1796947200.0 : reopening under America/Los_Angeles must not move the opening epoch`, and the inside row is refused as `row_outside_addressed_cycle` with `legacy_bounds: True`. |

**Scope.** Unit tests only; O1–O4 remain OPEN and no live gateway was observed. Existing release,
migration, capacity and measurement tests remain green; the only behavioural expectation updated is
R39.1's `ambiguous_cycle_row` fixture, which is now the stricter `foreign_cycle_row` because its
addressed key is explicitly qualified.

## R42 — Judge review round 13: a cumulative diff over the cap returned `stop`; slices are the remedy (2026-12-09)

**Verdict.** The judge returned **`stop`** on the cumulative change `41f0e05`..`7c23cca` (9 commits,
55 files, +12221/−1129) at fingerprint **`e02e2bbf2af6c5e3`**. R40 and R41 describe their own trees and
are HISTORICAL here; no entry before this one described the cumulative tree, and this entry does not
describe the working tree above `7c23cca` either (see the scope note at the end).

**Why the `stop` could not unblock a commit — the mechanical reason, not a code defect.** The judge's
diff input is capped at **500,000 characters**. This candidate submitted **983,544** characters
(measured independently: `git diff 41f0e05 7c23cca | wc -c` = 985,055 including git's own headers); the
judge received and reviewed the first 500,000 and never saw the remainder. A verdict returned over a
truncated input cannot certify the tree it names, so **no commit or push may be released on it** — and
the truncation, not the change, is what made the review incomplete. Re-submitting the same cumulative
diff would hit the same cap and produce the same non-answer, which is why the remedy below is structural.

### R42.1 — Five real findings in the reviewed half (each named once)

1. **Judge identity matched on the model string only, plus a name-keyed `sol` retry.** Attribution
   compared the response MODEL, so another provider serving the same model id was credited as the
   selected judge and the judge budget was charged for it; on an override denial the legacy aux retry
   was chosen because the alias was NAMED `sol`, not because it was the selected route. Pinned by
   `tests/test_judge_route_identity.py`.
2. **`judge_alias_map()` re-inserted a synthetic `sol`.** Renaming or deleting the judge left it in the
   runtime's candidate set for ever while the page applied a different seeding rule and the writer
   accepted `sol` from an alias table that omitted it. Pinned by `tests/test_judge_alias_candidates.py`.
3. **The dashboard health check was never wired to exact-ID pairing.** `dispatch_matches_stop` and the
   identical formula in `apply_remedy("reconcile_silent_dispatch")` subtracted lifetime totals —
   `route rows - stop rows - acknowledged` — so two populations that never shared an id were compared,
   an in-flight child counted as lost, and a stop belonging to nothing stayed invisible. Pinned by
   `tests/test_dashboard_dispatch_pairing.py`.
4. **An aux `route_disable` desynced the persisted `auxiliary.<task>` pair.** The page recomputes an
   aux destination as the first ENABLED hop of `aux_chain`, but the host routes from
   `auxiliary.<task>.{provider, model}`; `route_disable` changed the disabled set without touching that
   pair, so the page reported the fallback while the host kept calling the disabled primary. Pinned by
   `tests/test_aux_pair_sync.py`.
5. **The supplemental threshold governed no decision.** The page saved
   `failure_thresholds.supplemental`, but escalation jumped from the local threshold to a main-rung
   recommendation and the deadlock threshold was local+main, so raising ONLY `supplemental` changed
   nothing — a control that looked live and did nothing. Pinned by
   `tests/test_supplemental_threshold.py`.

**Status of the five, stated at its own level.** Each has a fix and a regression module in the change
now sitting on top of `7c23cca` (uncommitted). Measured in the working tree at the time of writing:
`python -m unittest tests.test_judge_route_identity tests.test_judge_alias_candidates
tests.test_dashboard_dispatch_pairing tests.test_aux_pair_sync tests.test_supplemental_threshold -q`
-> `Ran 38 tests ... OK`. **That is a unit measurement of a DIRTY tree, not a verdict**: `gates.py`,
`settings.py`, `rules.py`, `dashboard/_aggregate.py` and the five test modules are being edited, so no
green count here certifies a tree and none may be quoted as one. The unit status of these rows is
`VERIFIED-TEST` at most; nothing here is `VERIFIED-LIVE`, and O1–O4 remain OPEN.

### R42.2 — Remedy: judge SLICES under the cap, each bound to its own tree and proof

The cap is not going to move because an entry is long. A slice is therefore the reviewable unit:

- **One slice = one root cause**, small enough that `git diff <base> <head> | wc -c` stays clear of
  500,000 characters. Measure it before submitting; the number belongs in the entry, because "it fit"
  is a claim about a measurement.
- **Each slice is bound to its own tree**: `git rev-parse HEAD`, `git write-tree` of the staged index,
  the sha256 of its diff, and a proof record written OUTSIDE the tree (R40's rule — writing the tree id
  into a file that is part of the tree changes the id it names). A slice's entry quotes only its own
  numbers; no cumulative count, no "and also" from the previous slice.
- **A slice that does not fit is split by FILE FAMILY**, never by "review the first half of one diff".
  A truncated review has no boundary an author can act on, which is exactly what produced this `stop`.
- When the slices are individually released, the cumulative tree is described by their composite — the
  ledger says which slices it comprises, not a fresh 500,000-character draft.

**Why this is the right answer and not a workaround:** a `stop` on a slice names a defect in code that
was actually read. A `stop` on a truncated draft names only the truncation, and cannot distinguish a
clean tree from a broken one — so it can neither unblock a commit nor direct a fix.

### R42.3 — Earlier history, stated plainly

The accounting change was committed and **pushed at `6100a92` before approval, on operator instruction**.
Its commit message names `docs/REQUEST-LEDGER.md` R41 as the record of its three open findings; at that
commit R41 did not yet exist — the entry was written afterwards, in `7c23cca`, and does document exactly
those three (R41.1 A, R41.1 B1, R41.3 B2). That is a forward reference that was honoured, not an entry
rewritten after the fact. The findings were then fixed **at the root** in `ce0a03f`: release request
kinds became explicit (`qualified` / `bare` / `counter_only`), and cycle bounds are persisted on the
booking row with a one-way legacy fallback, so the three no longer share the implicit-fallback cause.
The push-before-approval is recorded here rather than retro-approved: it is why the review trail of this
period is read from git and from the fingerprints in each entry, not from commit messages.

**Scope of THIS entry.** It records a verdict, a cause and a process remedy, and claims no gate
behaviour of its own. Unit tests only; O1–O4 remain OPEN and no live gateway was observed. R40 and R41
are untouched; this entry is appended.

## R43 — Judge review round 14: one current candidate, one dispatch contract (2026-12-09)

**Verdict.** Round 14 returned **`stop`** with two findings assigned to this half of the work: (A) the
`allow_shell` preflight overclaimed, and (B) this ledger's own index was stale and its dispatch statements
disagreed with the staged wiring. Neither is a code defect; both are the record saying more, or other, than
the artifact supports. This entry fixes the record, narrows two claims, and claims no code behaviour of its
own.

### R43.1 — ONE current candidate; the slice policy, and the exception it carries

**The current candidate is `1217728` plus its pending fix** — that commit plus the uncommitted working tree
above it. ONE. Everything else is historical and bound to the tree that produced it:

| Tree | State |
|---|---|
| `1217728` + pending fix | **CURRENT.** The only tree a release verdict may address. While the fix is uncommitted the candidate is a working tree: `git diff 1217728 \| wc -c` read **37,071** characters when first measured mid-edit and **84,962** a few minutes later as the fix landed — so the figure moves, and the only one that counts is measured from the submitted bytes (R43.4). SNAPSHOT, not a proof |
| `1217728` alone | THE SLICE. `git diff 7c23cca 1217728 \| wc -c` = **102,217** characters, comfortably under the 500,000 cap. 14 files, +1528/−94 |
| `7c23cca` and the nine commits under it | HISTORICAL — reviewed only as the cumulative draft that was truncated (R42) |
| R40's 835-test tree, R41's tree, the 881 / 823 / 741 trees | HISTORICAL. Each count is bound to its own tree and certifies nothing about the current one |

The stale statement this replaces: the request index said **R40 was the current candidate** and that **no
commit had been made**. Both were true when written and false when read — R42 committed and pushed work that
R40 predates. An index that is not re-read decays silently, which is why the status index now sits at the TOP
of this file instead of inside an entry.

**Nine commits were pushed with no release verdict.** `origin/main` reached `7c23cca` — nine commits,
`6100a92` through `7c23cca` — **before any release verdict on that work**, on operator instruction. R42.3
already records the first of them; this entry records the count and the endpoint. It is recorded, not
retro-approved. Standing consequence: the review trail is read from git plus the per-entry fingerprints,
never from "a pushed tree must have been reviewed".

**Slice policy, stated honestly.** R42.2's rule is **one root cause per slice**. This slice is an
**EXCEPTION**: `1217728` carries **five** fixes — judge route identity, the synthetic `sol` re-insertion,
dashboard exact-id pairing, aux `route_disable` pair sync, and the supplemental threshold. The reason it was
bounded rather than split: all five were found in ONE review of ONE cumulative draft, each is a small,
localised defect with its own regression module, and splitting them would have produced five review rounds
over five diffs that individually change the same three files (`gates.py`, `settings.py`,
`dashboard/_aggregate.py`) — the reviewer would have read overlapping slices and no single tree would have
been coherent. The exception is bounded by what it does NOT license: it does not make multi-root-cause slices
the default, it does not apply to the pending fix (which stays inside the same five roots), and the next
slice returns to one root cause. A second exception would need its own entry and its own reason.

### R43.2 — Finding A: the preflight has three steps and claims two names

Judge, verbatim: *"The preflight claims that a child which says it has no terminal establishes shell denial,
while the table extends that claim to several shell-equivalent tools. A child's narrative and two
source-string checks do not verify the effective toolset on the running host. Conversely, an ungranted
terminal call succeeding shows that denial failed, not that the host necessarily ignored the field."*

Fixed in `INTEGRATION.md` §5, which now separates the steps and prints the assurance of each — and states, in
the document itself, that a claim may only be as strong as the highest step actually run, for the names
actually observed:

| Step | Method | Establishes | Does NOT establish |
|---|---|---|---|
| **PRELIMINARY** | the two source-string checks | intent in the installed source | that this build is running, that the key is read, that any child lacks any tool |
| **EFFECTIVE** | the child's registered tool list, or an authoritative call trace, on the running host | what a child of THIS revision holds, per NAME observed | any unobserved name, any other revision |
| **CONTROL PAIR** | an ungranted child and a granted child must DIFFER | that the grant changes behaviour here | which mechanism did it |

The document now also states the two limits the finding names: **a child's narrative is not evidence** at any
step, and **one ungranted success localises the failure without establishing the mechanism** (key absent from
the schema, unread on this spawn path, re-hydration after the drop set was computed, or a tool outside the
drop list). The host-class table lost its blanket "no shell-equivalent tool" wording and carries a
`Verified names` column instead.

**Scope, narrowed to two names.** The documented protection is `terminal` and `execute_code`. `process_manage`,
`browser_exec` and `computer_use` are DECLARED — they are in the host's `SHELL_EQUIVALENT_TOOLS` and in the
deny set the host computes — and explicitly **not verified**, because no child's registered tool list was
read. `README.md` and `skills/orchestrate/SKILL.md` now point at §5.1 instead of repeating the wider claim.

**What was actually run, and its result.** Host: Hermes Agent v1.0.0 (2026.9.24) · local `2e0157dd9307`,
install `C:\Users\rbf70\AppData\Local\hermes\hermes-agent`, python 3.14.9 (the install's own venv).

| Step | Run | Result |
|---|---|---|
| 1 | `grep -n 'allow_shell' tools/delegate_task_tool.py` | line 65 (docstring), line 177 — `"allow_shell": _p(` in the per-task schema |
| 1 | `grep -n 'if not allow_shell' agent/subagents/toolsets.py` | line 156, inside `_resolve_child_toolsets`; `SHELL_TOOLSETS = ("terminal","code_execution")` at line 31 |
| between 1 and 2 | the host's own `_resolve_child_toolsets` and `agent_tool_drops` executed with a stand-in parent whose toolsets were `[terminal, code_execution, file, web, browser, delegation]` | no grant -> enabled `['file','web','browser']`, disabled `['clarify','cronjob','delegation','memory','project','kanban','terminal','code_execution']`; grant -> `terminal` and `code_execution` enabled; drops for a denied child `{terminal, execute_code, process_manage, browser_exec, computer_use}`, for a granted child only `{manage_catalog, setup_beat}` |
| 2 | a spawned child's registered tool list, or a call trace | **NOT RUN.** The session that wrote this entry is a delegated subagent and holds no `delegate_task`, so it cannot dispatch a child; no other session's child registration was read |
| 3 | the control pair | **NOT RUN**, same reason |

So the assurance recorded here is **between steps 1 and 2**, and `INTEGRATION.md` §5.2 B says exactly that in
its own caveat: the probe ran the host's resolver, not a spawn. No claim stronger than that appears in this
round, and the executor of the control pair must be a parent session — it cannot be done from inside a child.

### R43.3 — Finding B: ONE dispatch acceptance contract

Judge, verbatim: *"The current dispatch contract describes legacy order-based matching, a distinct unverified
outcome, and exact acknowledgement targets. The staged wiring instead treats legacy rows as not judged, passes
`ok: false` for the legacy-only case, and writes a count-only acknowledgement. R42 does not reconcile these
differences."*

The disagreement came from three statements in three places, each partly true of a different stage of the
work. **This is the one contract**; every other sentence about `dispatch_matches_stop` in this file defers to
it, and the request-index cell now says so.

1. **Pairing is EXACT, never by order.** `dispatch_start` ↔ `subagent_stop` pair on `dispatch_id` (the child's
   own session id, written by the plugin on both sides), one to one: each stop consumes at most one start with
   the same id. A stop carrying no id is `unattributed`; a stop whose id has no start, or whose start is
   already consumed, is an orphan. Both stay visible and neither is matched by arrival order or by the grace
   window. A start with no stop is `in flight` inside the grace window and `lost` past it — an unreadable
   timestamp is `lost`, never assumed young.
2. **Legacy id-less rows are UNVERIFIED.** A ledger that predates ids cannot be paired at all. It increments
   `unverified`; it does **not** increment `passed`; it does **not** increment `contradicted`; and it offers
   **no remedy** — a control that acknowledges a count nobody can name is exactly the button that closed gaps
   no one could see. `ok` stays TRUE for it, because `ok` answers only "is this a defect?" and the three-way
   distinction lives in `verdict`.
3. **Acknowledgements bind exact ids.** A `dispatch_reconciled` row retires a LIST of `dispatch_id`s, not a
   count, and revalidates them at write time: an id that is already matched, never existed, or was already
   acknowledged is refused, so a click cannot retire a dispatch that completed between render and write. A
   legacy `silent_count` row is grandfathered for COUNTING only — it can close an unnamed open loss and can
   never close a named dispatch that appeared later.
4. **Verdicts.** `demonstrated` (every identified start matched, in flight, or acknowledged), `contradicted` (an
   identified start past the grace window, neither matched nor acknowledged), `unverified` (nothing could be
   identified, or the ledger could not be read). `ok: false` exactly when `contradicted`; `unverified` is
   `ok: true` with `advisory: true` at every sample size, and this check is `advisory` below 20 identified
   dispatches.

**State of the wiring, measured rather than assumed.** Read at `1217728` plus the working tree of
2026-12-09: `telemetry/dispatch_pairing.py` parses id-bound `dispatch_ids` acknowledgement rows and
grandfathers a legacy `silent_count` for COUNTING only, and `dashboard/_aggregate.py`'s
`reconcile_silent_dispatch` refuses a payload without exact ids and writes them — so clauses 1 and 3 exist in
the tree (`BUILD`: read, not exercised here). It still emits **no `verdict` key** and computes
`ok = (open_lost == 0 and identified > 0)`, so a legacy-only ledger returns `ok: false`. **Clause 4's
vocabulary and clause 2's `ok` rule are still owed, and this entry does not claim they are paid.** The tree
was under edit while this was read, so the measurement is a snapshot of a moving tree; the binding check is
the tree-bound proof in R43.4, not this paragraph.

### R43.4 — The verdict's proof is bound at review time, never reconstructed after

A verdict certifies the input it was given. So every submission must carry, **supplied at review time**:

- `git rev-parse HEAD` — the tree the review addresses;
- `git write-tree` of the staged index, when the candidate is a staged tree rather than a commit;
- the sha256 of the EXACT diff text submitted (`git diff <base> <head> | sha256sum`) and its character count
  from the same bytes — the number that proves it cleared the 500,000 cap.

The proof record is written OUTSIDE the tree (R40's rule: writing a tree id into a file that is part of the
tree changes the id it names). A verdict that names no tree and no diff hash certifies nothing and may not
unblock a commit; a later entry that quotes numbers without that binding is quoting history. This is what
turns R42.2's proof-record requirement into something a reviewer can CHECK — and the reason R43.1 labels its
own mid-edit number a SNAPSHOT rather than a proof.

**Scope of THIS entry.** Documents only: `INTEGRATION.md` §5 (three steps, two claimed names, the evidence
run), `README.md` and `skills/orchestrate/SKILL.md` (scope pointers instead of a wider claim), and this ledger
(status index at the top, R43 appended, one superseded marker in the request index). No `.py` file is touched,
so no test count is claimed: a doc-only change is `BUILD` at most. Unit tests only; O1–O4 remain OPEN and no
live gateway was observed.

## R44 — Round-14 findings closed: the clauses R43.3 called owed are implemented (2026-12-09)

R43.3 recorded two dispatch-contract clauses as still owed and the judge retry as still
permissive. All three are implemented in the pending fix; this entry supersedes that status
without rewriting R43.

**Judge retry is fail-closed.** `gates.py` `_provider_confirms_route` requires exact provider
*instance* equality (a bare family such as `custom` does not confirm `custom:basalt`, and an
unresolved route provider confirms nothing). The retry authorisation uses `_same_route_instance`,
which additionally requires a non-empty model on both sides, and never the attribution helper.
A response is credited and charged only when host metadata names the selected instance.

**Acknowledgement is bound to dispatch IDs.** The remedy payload carries the IDs the page
displayed; the write recomputes pairing, revalidates each ID as still overdue, persists
`dispatch_ids` and no longer a `silent_count`, and reports `refused` and `still_overdue`.
`telemetry/dispatch_pairing.py` closes only the intersection of lost and acknowledged IDs, so
an acknowledgement for a dispatch that completed while the page was open closes nothing, and a
different dispatch that became overdue is not silently acknowledged.

**Legacy-only data is unverified, not contradicted.** `dashboard/_aggregate.py` records
`ok: null` with `verdict: "unverified"`; the summary counts passed, contradicted, unverified and
advisory separately, and unjudgeable data offers no remedy. Applied to `dispatch_matches_stop`,
`local_models_served` and `no_banned_profile_resident`.

**A rename cannot strand the host.** `alias_rename` rejects a rename whose chain cannot be
rewired before committing any side effect, leaving the configuration byte-identical.

Mutation proofs, each obtained by reverting the fix: permissive provider confirmation produced
four failures including `'qwen4' != 'fallback_quota'`; a count-based acknowledgement accepted a
dispatch that had never been displayed; folding `unverified` back into `ok` produced
`measuring nothing is neither a pass nor a failure`; disabling the rename guard produced
`a rename that cannot rewire the chain must be refused`.

**Still not claimed:** the effective-toolset observation in `INTEGRATION.md` §5.2 step 2 and the
granted/ungranted control pair in step 3 were not executed in this round, because a delegated
child cannot spawn children. Section 5 states that limit rather than asserting the guarantee.
