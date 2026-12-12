# Orchestrate — Request Ledger & Build Plan

## Labels used in this record

This record is published, so the vendor, product and model names it originally carried are replaced
with the ROLE each one played. The mapping is recorded here ONCE and used identically everywhere below:
a reader who needs label -> role reads this table and nothing else.

| Label | Role |
|---|---|
| `model-L1` | the local runtime's default local seat: on-host endpoint, 262,144-token context, vision, no plugin cap |
| `model-L2` | the local runtime's second seat: another worker on the same host, mutually exclusive with `model-L1` |
| `model-M1` | the main provider's metred lead route: 1M context, vision; four direct dispatches is the requested limit, not an enforced limit (see R16b) |
| `model-M2` | a monthly-cycled alias read independently by two surfaces — the row that once rendered `273/0` and read `0/1000` |
| `model-M3` | the main provider's free 262k text-only alias, and the local runtime's offline fallback |
| `model-M4` | the main provider's free 1M text-only alias, reserved for long-context (thinker-class) work |
| `model-P1` | the local runtime's provider-qualified route instance, written `provider:model`; its bare family name does not confirm it |
| the judge route | the separate single-shot judge seat that returns the verdicts (`judge_plan` / `judge_check`) |
| the local runtime | the on-host inference endpoint serving `model-L1` and `model-L2`, one profile at a time |

`model-M1`, `model-M3` and `model-M4` are all served by the same "main provider"; `model-L1`, `model-L2`
and `model-P1` all sit on the local runtime. Nothing else about either provider is recorded here.

**Only names were substituted.** Entry numbers, dates, what was required, what was rejected and why,
the named tests that pin each claim, file paths and every status are unchanged; no entry was renumbered,
merged, reordered or dropped. Quotations of the operator keep their wording apart from the names, and any
sentence that could not survive the substitution carries an explicit `[paraphrased: ...]` marker. The
byte-exact pre-genericisation originals are preserved outside this repository, with their sha256 recorded
in the handover manifest beside them.

## Current status index

**Read this screen first.** It is an INDEX, not history: every line below restates what an entry further
down says and introduces no new claim. It is deliberately NOT the per-request status table — that one lives
in `## Requests`.

| Item | Now |
|---|---|
| **Current candidate** | R47a: the incremental config slice on R46 (`3b9543a`), **STAGED ONLY** — no commit, no push, no release verdict. Scope: alias-table move order, positional role/aux chains (including the legacy assignment writer), the deferred-`n/a` write refusal, and their compatibility regressions. The atomically published bounded config backups are R47b, explicitly DEFERRED and not part of this candidate or its test evidence. WRITING `n/a` as a thinking level is deferred. R46 is HISTORICAL. Custom categories and declaration-driven escalation policy are deferred. |
| **Release state** | R46 was released and is pushed on `release/orchestrate-r46-store-hotfix` at `3b9543a`. R47a exists only as a staged index in scratch; nothing in R47a (or the deferred R47b) is committed or pushed. |
| **Open findings — round 14** | (1) `INTEGRATION.md` §5's preflight overclaimed -> three steps (PRELIMINARY / EFFECTIVE / CONTROL PAIR) with the evidence actually run, and the claim narrowed to `terminal` + `execute_code` (R43.2, `INTEGRATION.md` §5.1–§5.2). (2) This ledger's index was stale and its dispatch statements disagreed with the wiring -> **R43.3 was the ONE dispatch acceptance contract; R45 now supersedes its conflicting clauses**. (3) A truncated ledger cannot be reviewed -> this block, plus R43.4's tree-bound proof rule |
| **Open findings — round 15** | (1) The docs still asserted an assurance that was never obtained: §5.1 read as if terminal/execute_code denial were established on this host. Now stated as EXPECTED behaviour, with the recorded probe labelled resolver-only and the effective observation + control pair marked UNVERIFIED (R45.2, `INTEGRATION.md` §5.1/§5.2, `README.md`, `skills/orchestrate/SKILL.md`). (2) This ledger was truncated by its own reviewer -> the historical entries R31–R42 now live in `docs/REQUEST-LEDGER-ARCHIVE.md` and this file is ~57 KB instead of ~151 KB, with every moved range listed one line at a time in the index. (3) Two contracts disagreed on `ok` for unverified data -> **R45 is the ONE reconciled contract**, with a proof-record block bound at review time |
| **Slice policy** | One root cause per slice (R42.2 — archived). The `1217728` slice was a historical exception (R43.1, archived). The 500,000-character cap applies to the collector snapshot, not the raw Git patch's byte count. R46 (archived) defines the current proof protocol and supersedes the measurement shorthand in R43.4 and R45.3. |
| **Dispatch contract** | exact `dispatch_id` pairs only; legacy id-less rows are `unverified` with `ok: null` — no remedy, counting as neither pass nor contradiction; totals count every contradiction including advisory ones; acknowledgements bind exact ids and are revalidated at write time. One contract: **R45** |
| **R46 source verification** | HISTORICAL. Released commit `3b9543a` on `release/orchestrate-r46-store-hotfix`; its measurements remain bound to its own submitted tree (R43.4/R46). They do not certify R47. |
| **R46 live deployment** | Not established by the source verdict. Live gateway verification remains OPEN. |
| **R47a source verification** | STAGED ONLY on base `3b9543a`. The exact staged tree, patch and collector-snapshot measurements, and the suite output are bound at review time outside the tree (R45.3/R46). R47b (backups/locks) is future work with no measurements claimed here. |
| **R47a live deployment** | NOT ATTEMPTED. A staged-only slice has no deployment and claims no live gateway behaviour. |
| **Historical detail** | R31–R42, R43.1, R43.2, R44, R46 and the superseded pre-R45 `ok`/totals block moved VERBATIM to `docs/REQUEST-LEDGER-ARCHIVE.md`; this file keeps the index, the contract tables, the verification protocol, R43 (without R43.1/R43.2), R43.3, R43.4, R45 and R47a (R47b backups deferred). Nothing deleted |

**Where the history went, one line per archived range** — the detail is in
[`docs/REQUEST-LEDGER-ARCHIVE.md`](REQUEST-LEDGER-ARCHIVE.md), moved byte for byte (entry text only; the archive labels its two non-entry additions), never summarised:

| Archived entry | One line |
|---|---|
| Round 2–3 — R31/R32 | a one-line pointer; verbatim text at `git show 2ff31e1:docs/REQUEST-LEDGER.md` |
| Round 4 — R33 | four "two readers, one question" defects |
| Monthly accounting — R34 | what the slice fixes and what it deliberately does NOT |
| Round 5 — R35 | the five blocking findings, each with its fixture |
| Round 7 — R36 | two release paths that failed OPEN, with scope exclusions and pass conditions |
| Round 8 — R37 | the release MEASUREMENT was composed of untrustworthy inputs |
| Round 9 — R38 | the CONTRACT was wrong, not just an edge |
| Round 10 — R39 | a named HISTORICAL release left the ledger booking intact |
| Round 11 — R40 | identification order, evidence reconciliation, required-field validity |
| Round 12 — R41 | explicit release requests, persisted cycle bounds, one resolver |
| Round 13 — R42 | a cumulative diff over the cap returned `stop`; slices are the remedy |
| Round 14 candidate and slice policy — R43.1 | the `1217728` tree and its numbers, the nine commits pushed with no verdict, and the five-root exception |
| Round 14 finding A — R43.2 | the preflight's three steps, the two-name scope, the host and the step 1–3 probe (resolver-only) |
| Round 14 closure — R44 | the clauses R43.3 called owed, implemented, with mutation proofs; its contract clauses were later superseded by R45 |
| R46 — dashboard standalone loading | the cold-loader change, its release checks, its scope, and its historical status at `3b9543a` |
| Superseded pre-R45 block | the `ok`/totals/aggregate paragraph R45.1 replaced — marked HISTORICAL and kept verbatim, never current |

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
| `docs/REQUEST-LEDGER.md` at `git show 2ff31e1` | the ORIGINAL wording of R1–R30 | current status, current criteria |
| the live index below | CURRENT status, criteria and evidence pointers | original wording |
| `docs/REQUEST-LEDGER-ARCHIVE.md` | the verbatim historical entries R31–R42, R43.1, R43.2, R44, R46 and the superseded pre-R45 block, moved unchanged from this file | current status, and the original wording of R1–R30 (that is the git revision) |

A request text is never edited to reflect a later decision; the correction is added as a new statement
in the index or in a judge-review round (R31–R33 are the append-only record of those corrections).

**The canonical original is a git revision, not a rewritten file.** Before the index was extracted, the
verbatim R1–R30 text lived in `docs/REQUEST-LEDGER.md` at commit `2ff31e1`, which is reachable and
unchanged. That commit — not any `.md` copy — is the immutable pre-move record:

    git show 2ff31e1:docs/REQUEST-LEDGER.md

`REQUEST-LEDGER-ARCHIVE.md` now holds the historical entries R31–R42 (judge rounds 2–13) plus R43.1,
R43.2, R44 and R46 and the superseded pre-R45 block. R31–R42 were MOVED byte for byte when this file
was split so that it could be read end to end; R43.1, R43.2, R44, R46 and the block were moved from
the `3b9543a` ledger without change. It is a storage location, not a second
authority: the index above is the authoritative view of CURRENT status, and the commit is the
authoritative record of what was ORIGINALLY asked. A check that the referenced revision still resolves
and is unchanged is the honest form of the append-only requirement — a copy cannot satisfy it by itself,
which is why this is stated as a git-pinned baseline rather than claimed as byte-preservation in-file.

| Request | Subject | Status |
|---|---|---|
| R1 | Config page: route disable toggle | `VERIFIED-MARKUP` (backend open) |
| R2 | Toolbar: request counter left of Tasks | `VERIFIED-MARKUP`, operator confirmed "requests show" |
| R3 | Remove underscores from labels / tags | `VERIFIED-MARKUP`, operator confirmed |
| R4 | Vision toggle shows broken text | `VERIFIED-MARKUP` (backend open) |
| R5 | Remove `(<judge alias>)` from the judge label | `VERIFIED-MARKUP` |
| R6 | Combine Timeline and Gates | `VERIFIED-MARKUP` |
| R7 | Blurred loading phase on first display | `VERIFIED-MARKUP` |
| R8 | Config layout is clunky / redundant settings | `VERIFIED-MARKUP` — PASS CONDITION: the role/fallback lanes render as ONE horizontal chain with arrows (routing left-to-right, plus a local-runtime-offline arrow), provider AND model are editable per row, vision/text is a clickable toggle, and the monthly-cap field is gone from Config (it lives in Budget). No per-row cap duplication remains |
| R9 | Thin divider between judge-route and main-provider usage | `VERIFIED-MARKUP` |
| R10 | Routes must show even if never called | `VERIFIED-MARKUP` |
| R11 | Billing must distinguish whose cap is whose | `VERIFIED-MARKUP` |
| R12 | Endpoint owns context/model/parallelism | `VERIFIED-LIVE` **for the CONTEXT claim only** — `effective_context_length('model-L1') -> (262144,'endpoint')` read from the gateway. Model-ownership and parallelism are `BUILD` (not separately observed) |
| R13 | Plan file is integral, judge-approved | `VERIFIED-TEST` — approval binds to path + fingerprint (content-only for legacy pathless rows). Tests: a plan whose body changed after approval is NOT accepted; a DELETED governed plan is a VETO, not a silent skip; a truncated plan cannot be approved. Named proof: `tests/` plan-approval cases listed in R33/R31 |
| R14 | Status line printed `null -> null` | `VERIFIED-MARKUP` (backend open) |
| R15 | Cannot change a local alias model via Config | `VERIFIED-MARKUP` (backend open) |
| R16a | Parallel ceiling for the LOCAL aliases (`model-L1`, `model-L2`) | `VERIFIED-TEST` — `tests/test_parallel_limit_enforced.py` proves the per-alias ceiling on the real admission path and `model-L1`/`model-L2` mutual exclusion. SCOPE: local aliases only — it says nothing about `model-M4`, `model-M3`, `model-M2` or `model-M1` |
| R16b | A FIFTH direct `model-M1` dispatch is refused | `TODO` — NOT implemented. No source, no test, no live observation, so it is not `BUILD` and not `VERIFIED-TEST` |
| R17 | Context must be dynamic per model | `VERIFIED-MARKUP` (backend open) |
| R18 | `model-M2` cap renders as "273/0" | `VERIFIED-TEST` — an uncapped alias renders `no cap`, never `273/0`. Test: the R18 no-cap aggregate case in `tests/test_orchestrate.py` (TestDashboardAggregate) |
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
| R30b | Deliver the work in smaller independently tested and reviewed commits | `TODO` — R47 is the current candidate, STAGED ONLY on base `3b9543a`, the pushed R46 release. Nothing is committed or pushed, there is no release verdict and no live observation; R47's live deployment is NOT ATTEMPTED and R46's live deployment remains OPEN (source verdict only). Later slices require their own evidence and verdict. The 741-, 823-, 881- and 835-test reports, the `1217728` candidate, the earlier loader-only candidate `be90c44` and the round-14 closure R44 belong to earlier work and are historical (R40, R42.3, R43.1, R43.4, R46) |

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
| `local_aliases_are_exclusive` | `model-L1` and `model-L2` are never held simultaneously |
| `no_banned_local_profiles` | no banned local profile is served |
| `no_banned_profile_resident` | a banned profile is not resident on the rig |
| `local_models_served` | the endpoint serves the models the config claims |
| `free_aliases_metered` | a free alias's usage is actually counted |
| `billing_classes_valid` | every alias maps to a known billing class |
| `quota_not_overshot` | no capped alias exceeded its window |
| `cap_counter_advancing` | a capped alias with in-window routes has an in-window counter |
| `dispatch_matches_stop` | every displayed dispatch has a completion event. **SUPERSEDED IN PART by R43.3 and, for the outcome/`ok`/totals clauses, by R45 — R45 is the ONE current contract.** Pairing is now exact `dispatch_id` only; the order-based sentence in this cell describes a build that is not this one. Kept verbatim as the record of what was claimed then. PAIRING GRACE: staleness uses `min(LEGACY_PAIRING_GRACE_MIN, configured)`, so the fixed 90-minute heuristic is never LOOSER than the panel. OPEN, reason stated: when the configured grace is SHORTER than 90m, a candidate fresh at the stop's instant may already be a displayed gap and FIFO would credit its stop to an older route. A current-clock guard broke four ordinary completion cases, so
code and ledger state the limit rather than claim one. Order-based pairings disclose `paired by order` |
| `subagent_status_recorded` | a dispatched child recorded a terminal status |
| `lane_reason_recorded` | each dispatch recorded why it took its lane |
| `commit_after_release` | no commit happened without a release verdict |
| `evidence_sufficient` | a SAMPLE-SIZE check only: at least 20 routed dispatches. It reports THAT the sample is small; it does not make any other check's result meaningless, and it validates no status claim itself |

**Pass / fail / unverified — per outcome, because "completions >= displayed" does not describe what
the implementation actually does.** **SUPERSEDED by R45, the ONE current contract (R43.3 stated the
pairing rule; R45 supersedes its `ok` and totals clauses):** the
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

> **HISTORICAL — superseded by R45.1 (moved VERBATIM to `docs/REQUEST-LEDGER-ARCHIVE.md`, under
> "Superseded by R45.1 — pre-R45 `ok`/totals contract"; do not read it as current behaviour).** The
> two bullets and the aggregate paragraph that followed state the pre-R44 contract: an unverified row
> as `ok: true`, and totals a legacy `silent_count` row could reduce. R44 implemented
> `ok: null` + `verdict: "unverified"` for unjudgeable data, and **R45 is the current contract**.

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
| `local_aliases_are_exclusive` | `model-L1` and `model-L2` both leased at once | `contradicted` | yes |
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

> **Historical paragraph below:** Its `ok: true` rule is superseded by R45.1. R46 does not verify or change the dispatch and health outcome implementation.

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

## UI deployment verification (not R47 source review)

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

## R43 — Judge review round 14: one current candidate, one dispatch contract (2026-12-09)

**Verdict.** Round 14 returned **`stop`** with two findings assigned to this half of the work: (A) the
`allow_shell` preflight overclaimed, and (B) this ledger's own index was stale and its dispatch statements
disagreed with the staged wiring. Neither is a code defect; both are the record saying more, or other, than
the artifact supports. This entry fixes the record, narrows two claims, and claims no code behaviour of its
own.

### R43.1 — ONE current candidate; the slice policy, and the exception it carries

> **Moved VERBATIM to `docs/REQUEST-LEDGER-ARCHIVE.md`** (under R43.1). Round 14 only: the `1217728` tree and numbers, the nine commits pushed with no verdict, and the five-root exception. No release authorization; the current candidate is R47.

### R43.2 — Finding A: the preflight has three steps and claims two names

> **Moved VERBATIM to `docs/REQUEST-LEDGER-ARCHIVE.md`** (under R43.2, in full: quote, fix paragraph and table, limits, scope, run record). Finding A of round 14; the current outcome contract is R45.1.

### R43.3 — Finding B: ONE dispatch acceptance contract

Judge, verbatim: *"The current dispatch contract describes legacy order-based matching, a distinct unverified
outcome, and exact acknowledgement targets. The staged wiring instead treats legacy rows as not judged, passes
`ok: false` for the legacy-only case, and writes a count-only acknowledgement. R42 does not reconcile these
differences."*

> **HISTORICAL IN PART, marked in round 15.** Clauses 2 and 4 (the `ok` rule for unverified data) and
> clause 3's grandfathering of a count-only `silent_count` are **superseded by R45.1**, which is the
> current contract. Clause 1 (exact `dispatch_id` pairing) stands. The clauses below are kept VERBATIM
> as the record — they are not rewritten.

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

> **Moved VERBATIM to `docs/REQUEST-LEDGER-ARCHIVE.md`** (under R44). Records that the three clauses R43.3 called owed were implemented in the round-14 pending fix, with mutation proofs, and what was still not claimed; its contract clauses are superseded by R45.1, and it is not a current claim.

## R45 — One reconciled contract: outcome, `ok`, totals, legacy rows, acknowledgements, and a proof record bound at review time (2026-12-09)

**Verdict.** Round 15 returned **`stop`** with two findings owned by this half of the work. (A) The
submitted ledger was TRUNCATED before its own final entry, so the tree ID and full diff hash that R43.4
requires were never reached — a document that cannot be read to the end cannot satisfy a requirement
stated at the end. (B) Two contracts still disagreed in public: R43.3 said `ok: true` for unverified
data while R44 and the staged diff use `ok: null`, and the older health contract in this file carried
`ok`/totals definitions that the staged verdict vocabulary no longer produces.

**Structural fix for (A), done here, not promised.** The historical entries R31–R42 were MOVED byte for
byte to `docs/REQUEST-LEDGER-ARCHIVE.md`; this file now keeps the status index, the contract tables, the
verification protocol and R43–R45 (R44/R46 now archived). Nothing was deleted: the retained parts plus the archive body
reconstruct the pre-split file exactly (`cmp` on the reassembled file), and the index names the archive
and summarises each archived range in one line.

**Scope of this entry.** A contract statement and a documentation correction. It claims no code
behaviour: the fix it describes is being made in the same slice, in parallel with this text (see the
legacy-row clause below), and this entry does not report that fix as done, exercised or observed.

#### (R45.1) The contract — current; every other statement defers to this one

| Clause | Current rule | Status of the clause it supersedes |
|---|---|---|
| **Outcome** | `verdict` is the outcome and is one of `demonstrated`, `contradicted`, `unverified`. `unverified` means "could not be judged" — no sample, no in-window traffic, or an unreadable source — and is neither a pass nor a failure | restates R43.3 clause 4's vocabulary; that clause's `ok` half is historical |
| **`advisory`** | a SEPARATE boolean saying the row does not block top-level health. It may accompany any verdict, it never replaces or rewrites the outcome, and `advisory: true` never means "passed". An advisory CONTRADICTION stays a contradiction and is visible in the totals | replaces the older phrasing that tied `advisory` to `ok` |
| **`ok`** | `true` when `verdict == "demonstrated"`, `false` when `verdict == "contradicted"`, and **`null` when `verdict == "unverified"`**. `null`, never `true`: "we could not judge this" is not "nothing is broken". `ok` may never be the only carrier of an outcome | **supersedes R43.3 clause 2 (which had `ok` stay TRUE) and clause 4 (which had `ok: false` exactly when contradicted)**, and the `ok: true` bullet in the health section above. Those clauses are marked HISTORICAL there and kept verbatim, not rewritten |
| **Totals** | `demonstrated`, `contradicted` and `unverified` are counted once per check; the contradiction total counts **every** contradiction including `advisory` ones; the blocking (`failed`) figure is the NON-advisory subset and is what drives `status`; `status` is `ok` / `warn` / `fail` from the blocking count only | replaces the pre-R44 aggregate paragraph, which counted only non-advisory contradictions in the total |
| **Legacy `silent_count` rows** | historical telemetry ONLY. Such a row can never reduce the open loss set, never closes a named dispatch, and never contributes a pass or a contradiction: its dispatch is `unverified` with `ok: null`. The code change that removes the reduction lands in parallel with this entry and is NOT claimed here | supersedes R43.3 clause 2 (`ok` true) and clause 3's "grandfathered for COUNTING only", which let an unnamed count close an open loss |
| **Acknowledgements** | bound to exact `dispatch_id`s, never a count, and revalidated at WRITE time: an id already matched, never existing, or already acknowledged is refused, and accepted IDs are persisted as `dispatch_ids`. If a dispatch completes between render and write, its stale acknowledgement is refused and it remains matched, not open. A different dispatch that becomes overdue and was not submitted stays open. | Clarifies the existing exact-ID rule; no implementation change in R46. The dispatch race fixture must assert refusal of the stale ID, the completed dispatch remaining matched, and the newly overdue unsubmitted dispatch remaining open. That fixture is separate from the R46 loader proof. |
| **Pairing** | exact `dispatch_id`, one to one; a stop with no id is `unattributed`, a start past the grace window with no stop is `lost`, and arrival order never pairs anything | UNCHANGED from R43.3 clause 1 |

**Marked, not edited.** R43.3 sits above with its conflicting clauses intact; the health section carries
the HISTORICAL banner over the two `ok` bullets and the aggregate paragraph. This entry states the
current rule; it does not rewrite the record of what was claimed before.

#### (R45.2) The assurance that was never obtained — documentation correction

Round 15's other doc finding: `INTEGRATION.md` §5.1 read as if `terminal`/`execute_code` denial were
established on this host, while §5.2 says in its own caveat that no spawned child's registered tool list
and no authoritative call trace were obtained. The three shipped documents now say one thing, at the
strength the evidence supports:

- **What was actually run, and at which step:** step 1 (the two source-string checks) and a
  **resolution-level probe** — the host's own resolver and drop function executed against a stand-in
  parent. That probe sits BETWEEN steps 1 and 2. It shows what the resolver COMPUTES for an ungranted
  child; it is not a child's registered toolset.
- **What that supports:** on this host revision the code path that strips the shell toolsets EXISTS, and
  the resolver strips `terminal` and `execute_code` when the task does not grant them. That is a
  resolver-level observation and nothing stronger.
- **What remains UNVERIFIED:** step 2 (the EFFECTIVE observation — a real child's registered tool list or
  an authoritative call trace) and step 3 (the CONTROL PAIR — one ungranted and one granted child must
  differ). Neither was run, so neither is claimed, in any of the three documents.
- **Declared, not observed:** `process_manage`, `browser_exec` and `computer_use` appear in the host's
  deny set; no child's tool list was read, so they are declared only.

`README.md`, `skills/orchestrate/SKILL.md` and `INTEGRATION.md` §5.1/§5.2 now describe the denial as
EXPECTED behaviour of a host revision that carries per-task `allow_shell`, point at the preflight for the
evidence, and say plainly that the effective observation and the control pair are unverified until run
and recorded. A verbatim before/after of the replaced sentences is in the round-15 fix report.

#### (R45.3) PROOF RECORD — fields fixed here; values bound at review time, none invented

R43.4 said a verdict must carry the tree it certifies. This is the block that does it, and it is
deliberately EMPTY until the operator supplies the numbers from the bytes actually submitted. Each field
is filled at review time and never reconstructed afterwards; an entry that quotes a number without this
binding is quoting history.

| Field | How it is obtained | Value |
|---|---|---|
| Candidate commit | `git rev-parse HEAD` | **NOT YET SUPPLIED — bound at review time** |
| **Staged tree ID** | `git write-tree` of the staged index that is submitted | **NOT YET SUPPLIED — bound at review time** |
| **Full diff SHA-256** | `git diff <base> <head> \| sha256sum`, over the EXACT submitted text | **NOT YET SUPPLIED — bound at review time** |
| **Diff byte size** | `git diff <base> <head> \| wc -c`, same bytes as the hash | **NOT YET SUPPLIED — bound at review time** |
| **Suite tail** | the final line of the submitted suite run, verbatim (`Ran N tests ... OK`, or the failure line) | **NOT YET SUPPLIED — bound at review time** |

**Binding rules.** (1) The record is written OUTSIDE the tree — writing a tree id into a file that is part
of the tree changes the id it names (R40's rule, restated in R43.4). (2) The diff that is hashed is the
diff that is REVIEWED: same base, same head, same bytes, and its size must clear the 500,000-character
cap (R42.2). (3) A verdict that names no tree and no diff hash certifies nothing and may not unblock a
commit. (4) The values above are supplied by the operator after the code fix lands; this entry does not
guess them, and no number in R43.1's mid-edit snapshot is substituted for one.

**Scope of THIS entry.** Documents only: `docs/REQUEST-LEDGER.md` (this entry, the two superseded
markers, the index), `docs/REQUEST-LEDGER-ARCHIVE.md` (created by moving R31–R42 verbatim),
`INTEGRATION.md` §5.1–§5.2, `README.md` and `skills/orchestrate/SKILL.md`. No `.py` file is touched, so
no behaviour and no test count is claimed. Unit status at most; O1–O4 remain OPEN and no live gateway
was observed.

### R46 — Restore standalone dashboard loading

> **Moved VERBATIM to `docs/REQUEST-LEDGER-ARCHIVE.md`** (under R46; the entry is unchanged, and a status note follows it outside the entry). Records the cold-loader change, its release checks and scope, and its HISTORICAL status at `3b9543a`. R46 does not certify R47; live behaviour is not established by its source verdict.

### R47a — Alias order, positional chains, and deferred `n/a` thinking

- **Split record.** The combined chains+backups candidate exceeded the 500,000-char judge cap
  (507,634) and could not be reviewed. The operator split it: R47a (this entry) ships alias order,
  positional chains, and the deferred-`n/a` refusal; R47b ships the backup/lock subsystem. Both
  slices share the same `apply_setting` writer; R47a leaves backup behaviour byte-identical to
  `3b9543a`. This does not include caps, judge routing, gate behavior, or desktop changes.
- **Alias order (requirement).** `alias_move` resolves the requested alias against the SAME rendered table the
  Config page draws — the shipped judge row included, even when it is a seed rather than a file
  entry — swaps that row, and persists the FILE rows in the new order. The response reports `after`
  (the order the table will draw) and `written` (what the file now holds). A move that would CROSS
  an unstored row (a stored row swapping past the judge seed) is REFUSED with no write and the
  seeded name in the error: the file cannot hold that order, so a "success" would snap back on the
  next payload. A seeded row that moves UP is materialised into the file in the same write, so the
  readback equals the reported order. The list order remains the only truth; no `order:` field is
  introduced, and a move never consults `disabled_aliases`: a disabled route still holds a row.
  Refuse a reorder that cannot preserve every stored list entry; leave the original bytes intact.
- **Chains (requirement).** `role_chain`/`aux_chain` are stored POSITIONALLY — slot 0 primary … slot 3 escalation,
  an unused slot is `null`. Trailing holes are trimmed and only trailing ones; a deliberate repeated
  hop is kept. The writer accepts a list/tuple, a single string, or a mapping keyed by slot name.
  A slot-keyed mapping naming ANY key outside the four labels (a misspelling, or unknown keys
  beside valid ones) is refused whole with the keys named and nothing written — never decoded as
  an empty chain. The accepted clear form is an empty list/mapping or all-blank slots in a list or
  mapping. Bare null and blank scalar strings are invalid whole chains, not clear requests; null
  remains valid inside a slot container.
  A submitted clear removes its target only; whole-map rebuilds retain untouched empty entries.
  A clear-only role edit never materializes unrelated legacy fallback entries, which remain readable.
  For a direct auxiliary route update matching an alias, compare the entire stored map for all
  three cases: a populated target replaces slot 0 while preserving the tail, an empty target stays
  empty, and an absent target stays absent.
  Before rebuilding a chain map, refuse a present non-mapping field (including an explicit null)
  and validate the raw stored entries, including untouched ones. Absent maps remain valid.
  The same writer/map matrix must preserve malformed top-level fields byte-for-byte without a backup.
  Refuse non-string role/task entry keys before decoding, including distinct YAML keys `1` and `'1'`
  that would otherwise collide after conversion. For each successful writer/map control, compare
  the entire reloaded chain map with the expected map, including the requested edit and no extra
  entries. On rename, require the exact original alias list with only the source name replaced in
  place; matching chain slots change in place and holes, repeats and unrelated entries survive.
  Refuse rather than lose an unknown slot in any stored mapping; name the config field and key.
  For unknown-only and mixed stored mappings, require a named refusal, byte-identical config and
  no new backup. The matrix covers `role_chain`, `alias_assignment`, and `alias_rename` rebuilding
  the role map, and `aux_chain`, `aux_route`, and `alias_rename` rebuilding the auxiliary map.
  Both dashboard and runtime read non-string slots as holes. Writers refuse stored or posted
  non-string, non-null slots and populated slots beyond position four without changing file bytes
  or making a backup. Before migrating or updating legacy role maps, refuse a present non-mapping
  field by name (including explicit null); missing legacy maps count as empty. In a valid legacy
  map a null or absent alias is a hole. A non-string, non-null alias or non-string role key refuses
  with the field and role named, unchanged file bytes and no new backup, in both role writers.
  The legacy `alias_assignment` writer keeps a chain in step POSITIONALLY too: the online/offline
  pair fills slots 0-1 and slots 2-3 (tertiary, escalation) stay where they are, including when the
  pair is cleared or has a leading hole; a legacy file with no chain is still written maps-only.
  The dashboard and runtime keep the same positions, including `[null, offline]` from a legacy
  offline-only map after an unrelated assignment: an absent or YAML-null primary stays a hole,
  the file stays maps-only, and dashboard/runtime reads agree. If either legacy map names a role,
  an absent counterpart stays a hole in both readers and in migration; defaults apply when neither
  map names the role. The R46 cold loader (`_plugin_module`) and
  its regression (`tests.test_dashboard_standalone_load`) must stay unchanged from `3b9543a`.
- **`n/a` write support is deferred.** Mutation tests exercise BOTH writers on (a) a route with a
  nonempty ladder and (b) a route whose `thinking_options` is demonstrably EMPTY, requiring refusal
  of the literal `n/a` with identical config bytes and no new alias. A pre-existing literal in a
  hand-edited file is proven by THREE separate observations: (1) the dashboard payload reports
  `''` for both thinking keys; (2) the runtime-built outbound route for that alias omits
  `reasoning_effort` (the delegation route builder filters unhonoured efforts, with a
  supported-effort control proving the same builder carries honoured ones); (3) the config bytes
  are identical after both reads. The read-only empty-ladder check alone is not evidence of a
  write refusal. No rendered label or desktop behavior is claimed.
- **Escalation is UNCHANGED from R46 (scope).** The runtime must still climb category order, and the
  settings successor must keep the base policy: a valid declared target wins; a missing,
  self-referential or ineligible target falls back to the same category walk. Compatibility
  regressions must pin that base answer (`test_escalation_category_climb`) and pin that the page
  advertises exactly the three shipped rungs (`test_category_intents`). The fourth routing dropdown's
  routing contract is NOT part of this slice.
- **Deferred.** Arbitrary category definitions (`categories`, `local_category`, `default_category`,
  `local_provider`), the category-as-data reader/writer/UI, declaration-driven escalation policy,
  and WRITING the literal `n/a` as a thinking level. They ship only when their reader, writer, UI
  and runtime contracts land together. `telemetry/escalation.py` stays byte-identical to `3b9543a`,
  and escalation policy in `delegation.py` is frozen — with ONE narrow exception: the
  `reasoning_effort` membership filter at the route copy (plus its `thinking_options` import),
  which exists solely so an unhonoured stored level never reaches dispatch. No other
  `delegation.py` change is in this slice.
- **Required regressions.** The external exact-tree proof must include, on the IDENTICAL
  staged tree: full Windows discovery. It must also include
  `test_alias_move_order`, `test_thinking_na_deferred`,
  `test_positional_chain_slots`, `test_role_chain_loader_positions`, `test_category_intents`,
  `test_escalation_category_climb`, the unchanged R46 cold-load regression, a complete suite run on
  the isolated staged tree, and a clean `git diff --check HEAD`. The count guard must also require
  README's stated suite total to equal the measured total. Caps, judge fallback, gate/release work
  and desktop UI are NOT part of this slice.
- **External release acceptance.** End this slice at an Astra-only `release` verdict for the exact
  proven staged tree. No fallback, commit, push, or deployment in this slice.
- **Deployment status.** STAGED ONLY: not committed, not pushed, no release verdict for R47a, no live
  gateway behaviour claimed; R47a's live deployment is NOT ATTEMPTED. R46 is the released-and-pushed
  historical baseline (`3b9543a` on `release/orchestrate-r46-store-hotfix`; its entry is in the
  archive).

### Config save hotfix

R47a above is historical (published `c50b2f32`). Targets
`delegation.backends.orchestrate` in both orders: Sol readback, route-disable
persistence, unchanged non-target data; refuse mismatches before backup/write.

### Native Tasks banner rule

Adds TRACK PROGRESS to `build_turn_context` before DELEGATE BY DEFAULT: the parent
opens native `todo_list` before dispatch, updates it as results arrive, completes
items only after verifying. Banner-accuracy regression on the exact tree; exact
judge verdict before publishing. Instruction only; no gate/desktop claim.
