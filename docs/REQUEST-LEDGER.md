# Orchestrate — Request Ledger & Build Plan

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
| R30b | The work is DELIVERED as several smaller reviewed commits | `TODO` — NOT delivered. SLICE 1 (this candidate): `Ran 741 tests, OK`; tree id and patch digest are carried by the submission, since writing them here would change the tree they identify. SLICE 2: dashboard/commands/desktop-UI + cross-layer tests + README |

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
| `dispatch_matches_stop` | every displayed dispatch has a completion event | PAIRING GRACE: staleness uses `min(LEGACY_PAIRING_GRACE_MIN, configured)`, so the fixed 90-minute heuristic is never LOOSER than the panel. OPEN, reason stated: when the configured grace is SHORTER than 90m, a candidate fresh at the stop's instant may already be a displayed gap and FIFO would credit its stop to an older route. A current-clock guard broke four ordinary completion cases, so
code and ledger state the limit rather than claim one. Order-based pairings disclose `paired by order` |
| `subagent_status_recorded` | a dispatched child recorded a terminal status |
| `lane_reason_recorded` | each dispatch recorded why it took its lane |
| `commit_after_release` | no commit happened without a release verdict |
| `evidence_sufficient` | a SAMPLE-SIZE check only: at least 20 routed dispatches. It reports THAT the sample is small; it does not make any other check's result meaningless, and it validates no status claim itself |

**Pass / fail / unverified — per outcome, because "completions >= displayed" does not describe what
the implementation actually does.** `dispatch_matches_stop` pairs by identity where an id exists,
otherwise by order WITHIN ONE display class, with a grace window and acknowledgement handling. There
are THREE verdicts, not two, and they are distinct in the payload:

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
| `ledger_present` | missing file; unreadable file; file with one malformed JSON line | missing -> `contradicted`; unreadable -> `contradicted`; malformed line skipped with the count reported -> `demonstrated` | yes |

**Three kinds of check, judged differently when their input is missing.** Conflating them is how "I could
not read the evidence" became "there is no problem":

| Kind | Checks | Missing input -> |
|---|---|---|
| READABILITY of a resource | `ledger_present`, `data_dir_writable` | `contradicted` — the missing file IS the defect. "unreadable" and "unwritable" are separate conditions with separate fixtures |
| LEDGER-dependent | the route/stop/usage checks | `unverified` — the subject is unknown, never a pass and never a contradiction |
| SETTINGS- or ENDPOINT-only | `aliases_have_models`, `alias_in_ladder`, `ladder_*`, `roles_resolve`, `routes_fully_described`, `disabled_routes`, `local_*`, `billing_classes_valid` | judged normally from their own evidence; an unreadable LEDGER does not make them unverified |

An earlier version of this paragraph claimed every check except two needs the ledger, which was wrong for
the settings-only rows, and listed `billing_classes_valid` as both tested and untested.
| `data_dir_writable` | directory made read-only | `contradicted` | yes |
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
| The rollback mirror (`tier_requests_*`) is an OUTPUT, not an INPUT | `VERIFIED-TEST` — marked with `__mirror__`; a marked mirror is discarded on load, an unmarked old-build file still migrates with MAX. `MirrorIsAnOutputNotAnInput` uses a projection LARGER than the truth, so a reintroduced MAX merge fails |
| A file written by a different build while marked | `VERIFIED-TEST` — FAIL CLOSED: `BudgetRollbackConflict` with recovery instructions. Not reconciled, by operator decision |
| Non-live named writes | `VERIFIED-TEST` — a reservation into a named FUTURE (2099-07) or PAST (2020-03) month consumes no live capacity |
| Qualified key `YYYY-MM@cycle` | `VERIFIED-TEST` — classified monthly, not daily (it split into four dash pieces and read the DAY map as 0); bounds parse the bare month instead of falling back to epoch zero |
| Release publishes the live aggregate | `VERIFIED-TEST` — releasing one of two live bookings leaves the other intact and reaches the downgrade target set including HEAD's UTC month |
| Daily legacy balance before the cutover | `VERIFIED-TEST` — carried whenever the legacy contributes (`used > _own`), not only when the local counter is empty |

**NOT implemented in this slice, and NOT claimed:**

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
   - **Release identity is fixed but NOT proven.** `_ledger_remove` no longer falls back to the newest
     row when the addressed bucket has no booking, so a release cannot consume an unrelated charge —
     but the regression I wrote exits before reaching that path, so the mutation survives it. Treat this
     as a code fix with partial coverage, not a verified guard.
   - Corrected with it: `test_a_DECEMBER_spend_falls_out_of_the_January_window_exactly` previously
     asserted that a Dec 20 booking must exhaust a window opening Jan 4. It cannot — that cycle has
     ended — so the test pinned the defect. It now asserts exact attribution, and a companion test
     (`..._under_the_same_policy_is_still_refused`) keeps the guard itself covered.
2. **Non-finite timestamps.** `NaN` compares false against both window bounds and can be counted in any window; `±inf`/overflow are not rejected centrally.
3. **Undateable legacy records.** A balance with no booking metadata and no migration history cannot be proven stale, so it is counted conservatively rather than dropped — the safe direction, but it can hold a spent allowance open.
4. **Budget / health / remedy integrations** described elsewhere in this document are **Slice 2** and are not verified by this tree.

## R33 — Judge review round 4: four "two readers, one question" defects (2026-12-08)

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
