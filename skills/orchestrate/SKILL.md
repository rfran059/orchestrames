---
name: orchestrate
description: Adaptive alias-table orchestration playbook — categories with per-category thresholds, role chains, per-alias thinking/caps, config-only vision, the swappable judge gate, and guardrails.
---

# Orchestrate Playbook (adaptive alias table + guardrails)

You are the **orchestrator**. You own understanding, planning, sharp briefs, integration, hardest thinking, vision tasks, proof verification, and commits.

Work is dispatched by **role** into an alias table the operator authors; the orchestrator itself runs on whichever main model the operator configured (the shipped default is `deepseek/deepseek-v4.1-flash`, 1M context). Save paid API spend by pushing work down that table — while keeping every model inside its sweet spot and capping parallel fan-out at **8 subagents maximum**.

## The team (shipped defaults — not a fixed set)

| Alias | Category | Roles (`agent_role`) | Model Examples | Use for |
|---|---|---|---|---|
| **`qwen4`** | `local` | `scout`, `worker`, `coder` | `qwen4-35b-a3b` (local Basalt) | **Read-only** parallel repo research, `file:line` mapping, grep sweeps; explicitly mapped mechanical edits on disjoint files; ordinary multi-turn coding and test loops. Vision. ONE task at a time. |
| **`swift`** | `local` | picked explicitly (`alias: swift`) | `swift15-nvfp4-lamina` (local Basalt) | Harder coding where quality beats speed. Same box as qwen4 — one resident profile at a time. |
| **`flint`** | `supplemental` | overflow, not a role default | `recursive/flint-v1.1:free` | Equal-intelligence overflow when Basalt is offline, full, or you need light parallelism. **Text only.** |
| **`solar`** | `supplemental` | first offline route for `scout`/`worker`/`coder` | `upstage/solar-mini-4-5:free` | Same class as flint with a wider window, so long sweeps compact less. **Text only.** |
| **`beam`** | `supplemental` | `thinker`; offline route for `specialist`/`reviewer` | `reflection/beam-contributor:free` | **Reserved for work the small models cannot hold:** long-context synthesis, multi-file refactors, cross-module reasoning, debugging that spans modules. Not a bigger box for cheap work. **Text only.** |
| **`deepseek`** | `main` | `specialist` / `reviewer` / main session | `deepseek/deepseek-v4.1-flash` | Hardest delegable thinking, complex cross-file architecture, UI/image tasks, escalations, independent adversarial review. Vision. |
| **`sol`** | `main` (judge — not a rung) | — (judge, not a dispatch role) | `gpt-6.2-sol` | The shipped default judge for `judge_plan` / `judge_check`. Cannot edit files, cannot be dispatched as a subagent. |

Read the **live** table (`orchestrate_status`, or the delegation tool schema) before assuming an alias exists: the operator can add, remove or retarget entries and the names above will drift. `Model Examples` is what each shape points at today, not a supported set.

**Escalate through the CATEGORY, never a name.** Each entry has `category` = `local` | `supplemental` | `main`, and that is the escalation order. Escalation, offline reroute and cap overflow offer only LATER categories, filtered to the aliases that can take the task, and within a category ordered cheapest-capability-first (smaller declared `context_length`). A cooldown alternative may also take a same-rung or cheaper free peer first, but never a `local` alias — a local 429 is the rig, not the request. YAML block order never decides routing. An entry with no category is `supplemental`, never `main`. `local` is a DESIGNATION: any provider can be declared local, so do not decide locality from a provider or model name.

**Failure thresholds are per category**, not per model: `failure_thresholds: {local, supplemental, main}`, default 2 each. The old `local_fail_threshold` / `deepseek_fail_threshold` names are compatibility readers over the `local` / `main` numbers.

**Roles are chains.** Each role walks `role_chain.<role>` — up to three hops, primary → secondary → tertiary. With no stored chain it derives the two legacy hops (`role_default_aliases` then `offline_role_aliases`). Auxiliary work (approval, compression, judge, vision, title generation) is assigned by alias name too, with its own fallback hops.

**Thinking effort is per alias.** Where the provider supports a level set (local Basalt `qwen4`/`swift`, `commandcode`, `openai-codex`), the alias entry's `reasoning_effort` travels on the route; anywhere else the host ignores it and no control is offered. A level outside that alias's set is refused, not coerced. Set `alias` to any name in the live table to override a role's default. Give `scout` and `reviewer` read-only toolsets and state `"Do not edit files"` in their brief.

## Images follow the alias, not the name

The text-only aliases in the shipped table (Flint 1.1, Solar Mini 4.5, Beam 1.0 Contributor) **do not accept image input**. Never send screenshots, diagrams, photos, or image files to `coder`/`thinker` (or to `worker` when it has fallen back to one of them).

- Set `vision_required: true` on any task that carries images. The plugin reroutes it to **deepseek** (vision), or to **local Basalt** when DeepSeek is unavailable, and tags the route `vision-rerouted`. Asking for `alias=flint`/`alias=beam` cannot override this.
- Cheapest correct pattern: inspect the image yourself with `vision_analyze` and pass the findings to a text-only alias as text.
- **Only configured models may do vision.** The permitted set is the host's `auxiliary.vision` plus every alias whose entry declares `supports_vision: true` (disabled aliases excluded). When none is usable the call fails closed and lists those candidates — report the error. Never invent a model id, probe a provider for one, POST raw HTTP to an endpoint, or read `auth.json` / `.env`. A subagent that does is blocked by the egress guard, and the durable fix is a config edit.
- `qwen4` / `swift` (local Basalt) accept images, but the rig holds ONE resident profile and DOES swap on demand — measured `swift -> qwen4 -> swift` all HTTP 200 at ~20-25s per switch — so mixing them is expensive, not impossible. Vision is read from each alias's OWN model on the live endpoint, not from whichever quant happens to be resident.

## Subagents: shell is opt-in

On a host revision that carries per-task `allow_shell`, a delegated child is **expected to run with no
`terminal` and no `execute_code`** unless its task declares `allow_shell: true`; the default is `false` and
the host is documented to remove the shell toolsets plus `process_manage` / browser / desktop command
runners. **Scope, at the strength the evidence supports:** that removal is the host's documented behaviour
on the revision whose source was read — it is **not** an observation of a running child here. No child's
registered tool list and no call trace were obtained, so the EFFECTIVE observation and the CONTROL PAIR are
**UNVERIFIED**; `INTEGRATION.md` §5.1–§5.2 records exactly what was run (two source checks plus a
resolver-level probe) and how to run the rest. The by-name siblings come from the host's own deny list and
are NOT individually observed, so do not quote them as observed. That is deliberate — children
once answered a broken `vision_analyze` by opening `execute_code`, reading keys from `auth.json` / `.env` and POSTing
raw HTTP to providers nobody had configured. So write briefs to that boundary: state the exact file
edits and the proof command for the parent to run, or set `allow_shell: true` on the task that must run
commands. A denied call is expected to fail naming `allow_shell`; do not work around it. This denial is implemented by
the installed host, not by this plugin: on a host without per-task `allow_shell` the child inherits the
parent's toolsets and the egress guard below (command-string scoped) is the only mitigation — see
`INTEGRATION.md` §5 for the preflight before relying on it.

The plugin's **egress guard** is the secondary tripwire, not the control: on code/shell calls it reads
the command string and refuses a credential-file reference (`auth.json`, `.env`; templates exempt) or a
known/configured model-provider host, naming the configured vision models in the refusal. It is
command-string scoped — a helper script, base64, or an indirect URL gets past it — so never treat it as
a sandbox. It runs before the mode/lane checks, so it applies even with orchestrate off.

## Local Basalt Availability & Offline Auto-Skip

Before every turn and before any local (`qwen4`/`swift`) dispatch, the plugin probes `http://127.0.0.1:8081/v1/models`:
- **When Basalt is ONLINE:** `scout`, `worker`, and `coder` run locally (up to 8 assigned, but one slot each, so they queue). Scout/worker get read-only research and explicitly mapped edits; coder takes ordinary multi-turn coding, tests, and lint/build fixes. The hosted free aliases are the local model's OVERFLOW, not a specialty: they carry the same work only when Basalt is offline or full. Hand open-ended architecture and cross-module reasoning to `thinker` (Beam).
- **When Basalt is OFFLINE:** the role chain's next hops apply. In the shipped table that is **solar first, then flint** for `scout`/`worker`/`coder` (same intelligence class, wider/narrower window), and **beam** for `specialist`/`reviewer` — never the weakest free alias. Keep **Beam** (`thinker`) for what genuinely needs it: long-context synthesis, multi-file refactors, cross-module reasoning. Never route cheap research or mapped edits to Beam. `offline_role_aliases` / `role_chain` control this map; run `/orchestrate probe` to see the routes actually in force.

## The table is yours to change

Nothing in this playbook should be read as "the supported set". The operator can add an alias on the Config page (or in `config.yaml`) with its own provider, model id, **category**, billing class, vision flag, thinking effort, role-chain position, aux-route assignment, caps and judge selection, and can set a failure threshold per category. If a route is missing or misrouted, the fix is a config edit, not a code change — check `/orchestrate probe` and `/orchestrate status` before blaming the router.

The shipped table is a **seed**, not a second layer: the page and the writer share one definition of which aliases exist, and a shipped entry the file omits is materialised by the first write that targets it. So any alias — including the judge — can be renamed, repointed, recategorised or deleted, and the edit sticks.

**The judge is swappable.** `judge_alias` (default `sol`) resolves through the alias table at call time, so it can name a local alias, another provider, or a replacement entry you added. `judge_plan` / `judge_check` call it directly — never through the subagent spawner — and `sol_plan` / `sol_check` are deprecated forwarding aliases. A single-shot entry is refused as a child on its own capability, not because it is the judge; an unknown `judge_alias` raises and lists the real names instead of silently judging with something else.

## Verifying a routing/capacity claim

`_local_ceiling` reads an explicit per-alias `channels`, then a HARD `swift1_channels` ceiling for
swift only, then the endpoint. qwen4 is deliberately NOT pinned: it serves 1..8 dynamically, so a
hard pin would throttle a 4-slot engine. `/props total_slots` is ONE number broadcast to every
Basalt alias, so removing the swift ceiling silently gives swift qwen4's lane count. When adding a
ceiling test, build the config the plugin SHIPS (no `channels` overrides) — tests that hand-pass
`channels=N` never exercise the production shape and cannot catch a leaked ceiling.

## Gate checks are per-verb, not per-command

A command can be BOTH a commit and a push (`git commit && git push`). The gate must run the commit
checks whenever the command commits and the push checks whenever it pushes. Branching on `is_push`
alone makes every commit-side check bypassable with `&&`.

## A review must cover, or fingerprint, everything in the tree

`collect_snapshot`'s `combined` text is both the judge's input AND the release-fingerprint input.
Anything summarised out of that text (large files, omitted untracked entries) must still contribute a
digest to it, or editing that content leaves the release fingerprint bit-identical and the commit gate
compares equal.

## Dead guards read as real

Check that a guard's value is not hard-wired before trusting it. `store.is_unlocked()` returns False
unconditionally — use `is_conv_unlocked(conv_id)`. A module constant nobody references (e.g. a
`_MIN_ADMISSION_TTL_S` that was deleted) documents a guarantee the code deliberately does not make.
Prove each guard non-vacuous by mutation; if the mutation is NOT caught, either the guard is redundant
or the test asserts the wrong thing (a fake SHA can make a test pass for the wrong reason).

## What this plugin cannot do (read before trusting the gate)

- **A green suite in your working directory is not a green suite.** Tests here add `ROOT.parent` to
  `sys.path` and import `orchestrate.*`, so they only run where the directory is literally named
  `orchestrate`. Prove a change by cloning the repo to a dir of that name and running `discover`
  there, at least twice (order/state dependence) and once with Basalt unreachable. Real defects found
  this way and invisible locally: a test reading `git show HEAD:store.py` for a method that HEAD had
  just renamed (so it could never pass again), `setUp` building a live `BasaltHealthMonitor()` (green
  or red depending on whether the rig was up), a sticky local-slot lease making a second back-to-back
  route legitimately leave for flint, and a literal `131072` asserted where
  `effective_context_length()` is required to prefer the endpoint's number. Whenever a test compares
  against `HEAD`, ask what it means once your change IS HEAD — pin a SHA instead.
- **Slicing commits by `git diff HEAD --name-only` silently drops every new file.** Untracked paths
  never appear in that listing, so a slicer built on it commits a history whose new modules
  (`planfile.py`) are missing and that fails on a fresh checkout while passing locally. Enumerate
  with `git status --porcelain --untracked-files=all`, and count an added file's cost as its own
  size. Then verify each commit imports on its own — fetch it into a dir named `orchestrate` and
  import the package — or `git bisect` lands on nothing.
- **The release gate is a workflow control, not a security boundary.** It reads the `terminal` tool's command string, so a commit launched from a script, Makefile, `subprocess`, or an editor's git integration never reaches it. Reliable against a cooperative agent making honest mistakes; not sandboxing. A `pre_tool_call` hook cannot bind approval to the tree git actually commits — do not try to close that with more preflight checks.
- **Two gates were removed rather than shipped as theatre:** the per-edit plan gate and the read-only shell allowlist. Neither is sound from a `pre_tool_call` hook, and a prefix match cannot tell `git branch` from `git branch -D`. A test fails if the docs re-advertise them.
- **`git diff HEAD` compares HEAD to the working tree**, so the worktree fingerprint alone cannot see a staged version differing from the reviewed copy. `gitstate.staged_index_problem()` closes that case; keep both checks.
- **Text-only aliases are routed by capability.** Any delegated task carrying images must set `vision_required: true`; the reroute is decided from the alias's `supports_vision` flag and, on Basalt, the live endpoint — never from the alias name.

- **Strip `PYTHONPATH` when shelling out to a mutation check.** The Hermes `execute_code` kernel
  injects `<hermes-home>/hermes-agent` into `PYTHONPATH`, and that tree has its own `tests/` package.
  A copied `orchestrate` directory therefore resolves `import tests.x` to *Hermes's* tests, so
  `unittest` reports `ModuleNotFoundError` and a non-vacuity probe reads as "NOT CAUGHT" for a reason
  unrelated to the mutation. Pass
  `env={k: v for k, v in os.environ.items() if k != "PYTHONPATH"}` to every `subprocess.run` that runs
  the suite, and confirm a BASELINE green before mutating — a red baseline means the harness changed,
  not the guard.
- **A deny-list matched with a literal token loses to fewer letters.** Git expands any UNAMBIGUOUS
  prefix of a long option, so `re.search(r"--amend\b")` (and `flag in (...)`, and `.startswith`)
  sees nothing when the caller types `--amen` or `--am` — measured, `git commit --am` really does
  resolve to `--amend` (commit count stayed 2 and the prior commit was replaced). Match the RESOLVED
  option, and resolve ambiguity toward refusal: "cannot tell" must never read as "safe". The commit
  path's `_unsafe_commit_flag` and the push path's `canonical_push_flag` both do this now.
- **Do not "harden" a flag list by porting a short option across subcommands.** `-n` is
  `--no-verify` for `git commit` but `--dry-run` for `git push` (verified: `git push -h` lists them
  as separate options). Adding `-n`/`--no-verify` to `_UNSAFE_PUSH_FLAGS` breaks harmless dry runs
  and protects nothing, because this gate is a Hermes `pre_tool_call` hook — a repository pre-push
  hook is not the control it relies on. Check `git <sub> -h` before copying a flag between paths.
- **A count can be double-booked across two bucket keys.** `budget.json` publishes a rollback mirror
  keyed by the UTC day (`step_requests_day`) while the live counters use the LOCAL day, and
  `_load_budget` merges the mirror back with max. Any reader that walks buckets and SUMS counts one
  reservation once per spelling — measured, one `reserve_alias_slot("flint", 3, period="day")` made
  `rename_alias_usage` report 2. The conflict rule in this codebase is always max, never sum.
- **An approval bound to content is not bound to an artifact.** `PLAN_HEADER` is canonical, so two
  freshly created ledgers are byte-identical and hash equal; with a content-only check, project A's
  approval certified project B's never-judged plan. Bind approvals to the PATH as well as the
  fingerprint — the same rule the diff fingerprint already enforces. Pathless (older) conversations
  keep the content-only binding rather than retroactively losing their approval.
- **A test that seeds a day key from `time.gmtime()` disagrees with code that uses the local day.**
  It passes in the afternoon and fails in the evening, only during the hours when UTC and local are on
  different dates — so a bug can sit in the suite for days. Seed the same clock the reader uses.

- **A process-local lock is not a lock.** `threading.RLock` serialises threads in ONE process; the
  gateway and a CLI are different processes with different RLocks. The plan ledger had this and lost
  requests (measured: 4 processes x 6 appends -> 18 of 24 entries, 6 unique ids). Any read-modify-write
  of a file two processes can reach needs an OS-level lock: copy `store._cross_process_lock` /
  `planfile._ledger_file_lock` (flock / msvcrt). Lock a SIBLING file, never the file you are about to
  `os.replace`. A threaded test cannot see this defect, so test it with real subprocesses.
- **A fixture that passes the wrong path hides a real contract.** `append_request` takes the LEDGER
  FILE; passing the project directory "worked" in no test and raised `PermissionError` on read only
  when exercised for real. Before blaming code, check the caller matches the documented parameter —
  and conversely, exercise the tool path (`runtime.tool_orchestrate_plan`) rather than only the API.

- **Restoring a monkeypatched `staticmethod` by assignment poisons the whole suite.** `getattr`
  returns the plain function for a staticmethod, so `C.x = C.x` on teardown re-binds it as an
  INSTANCE method. The module still passes alone; five unrelated tests then fail with "takes 1
  positional argument but 2 were given". Read the descriptor from `C.__dict__["x"]` and put it back
  with `staticmethod(...)`. Symptom to recognise: a full-suite failure set that is disjoint from the
  module you just added, and that disappears when the new file is excluded.

- **The desktop UI runs a COPY, and a gateway restart does not refresh it.** `desktop-plugins/
  orchestrate/plugin.js` is copied from `plugins/orchestrate/desktop/plugin.js` when the APP starts,
  not when the gateway restarts. Measured here: the copy was 12 hours stale while the source was
  correct, so every UI fix was invisible and the operator kept re-reporting bugs that were already
  fixed. Before claiming a UI change shipped, compare the two files (``cmp``) and compare the copy's
  mtime against the running `Hermes.exe` start time. Fix with `cp`, then either restart the app or run
  the command-palette action **"Reload desktop plugins"** (`plugins.reload`) — the palette path does
  not drop the session.

- **A `BUILD` status in the ledger is not a claim, and neither is a green suite.** 27 entries sat at
  `BUILD` (implemented-in-source, unverified-in-UI) while the operator waited. Rendering every view
  with the real `jsx` runtime and grepping the markup (`tests/render_all_views.cjs`) resolved them in
  one pass: 26 were already correct and one was not (`273/0` for an uncapped alias, which no unit test
  had ever looked at). That pass is now `tests/test_ledger_requests_in_markup.py`, so the next
  regression fails a test instead of waiting for the operator to notice.

- **A cap counts what the PROVIDER counts, not what you counted.** `free_alias_monthly_cap` is a
  request allowance, but the local counter incremented once per DISPATCH — one child that greps and
  reads for a hundred turns spends ~100 requests and 1 unit. The dashboard already computed the honest
  number and the enforcement did not, so the guard fired about an order of magnitude late (measured
  upstream: a real "used all 1000 free requests" 429). Before enforcing a provider limit, find out
  what unit the provider meters; take `max(reservations, telemetry requests)`, never reservations
  alone.

## Automatic Guardrails & Telemetry

- **Loop Guard:** If you or a subagent repeats the exact same failing tool call 3 times (or oscillates `A -> B -> A -> B` with failures), the plugin blocks the next identical call so you stop burning tokens and change strategy. It never downgrades your model.
- **Task-Level Escalation:** When a delegated subagent fails, times out, or exhausts turns, retrying that same task automatically promotes it along `telemetry.escalation_ladder` (default `qwen4 -> beam -> deepseek`). The hosted free aliases (flint, solar) are NOT rungs — they are equal-intelligence alternatives, so a failure climbs PROVIDER-side, never into the same intelligence class. `swift` is skipped: same local box, so a failure is not fixed by the other local model. A failed task **never escalates into the judge alias**. Single transient tool errors inside a child do not trigger escalation.
- **Cache-Aware Compaction:** While your prompt cache is warm (`< 5 min`), soft-threshold compaction (`72%`) is deferred to avoid busting cached prefix tokens; hard-ceiling compaction (`88%`) still runs safely.
- **Token Spread Observability:** Check live token spread (share off the primary alias, `% local/free`, cache hit rate, compactions, loop blocks, escalations) via `/tokens`, `/tokens 24h`, `/orchestrate tokens`, `orchestrate_status`, or the Hermes Desktop right status-bar chip.

## Parallelism Rules (Max 8 Subagents)

- **Hard ceiling:** Never launch more than **8 subagents** in parallel (whether on local Basalt or on hosted aliases when Basalt is offline).
- **LOCAL FIRST, ALWAYS.** Dispatch to `qwen4`/`swift` before the hosted free aliases. Local is unmetered; the free hosted aliases carry provider caps (flint and beam are capped per **day** by default), and a request cap counts REQUESTS, not tasks — a chatty child that greps and reads for 100 turns spends 100 of them. Reaching for a bigger hosted window because it is bigger is the expensive way to do work Basalt would do for nothing.
- **Scouts fan out freely:** Dispatch 3–8 parallel `scout` tasks to map a codebase so your own context stays clean — on the LOCAL alias first.
- **Disjoint file ownership for editors:** Never assign two concurrent `worker` / `coder` / `thinker` tasks to edit the same file. Partition by module/file and integrate afterward.
- **Respect context ceilings:** Keep local Basalt briefs lean. Use `beam` for huge cross-file synthesis and a mid-size hosted alias for multi-turn test/code loops. Check `/orchestrate probe` and `orchestrate_status` for the windows actually in force rather than assuming a number.

## Asking the User (you own this)

You are the orchestrator and you hold the project picture, so asking is **your** job — not the judge's.

- Ask the user with the `clarify` tool whenever a decision is genuinely theirs: a product
  requirement, a destructive or irreversible step, a security tradeoff, scope/cost, or two
  reasonable paths with different blast radius.
- Agents below you **cannot** ask — `clarify` is stripped from every subagent
  (`agent/subagents/toolsets.py: DELEGATE_BLOCKED_TOOLS`). Their open questions arrive in their
  results as stated assumptions. Relay those to the user with the context they lack.
- One `clarify` call, questions grouped, then wait. Do not proceed on an assumption you yourself
  flagged as load-bearing.
- `judge_plan` returning `ask_user` is a signal to relay, not a substitute: take the judge's questions to
  the user verbatim and wait for the answer before re-submitting the plan.

## Lanes

Pick a lane with `orchestrate_lane`, and raise it if risk increases.

### `quick`
Text tweaks, config values, obvious single-file fixes with negligible blast radius.
Do it yourself directly. No subagents, no gates.

### `standard`
Normal features, refactors, and low-risk bug fixes.
1. Fan out `scout` tasks in parallel (local when online, the offline chain when not) to gather exact `file:line` facts.
2. Route execution to the right alias:
   - Explicitly mapped mechanical edits across disjoint files → `worker` (local / offline chain)
   - Multi-turn coding, tests, lint/build fixes, simple bugs → `coder`
   - Moderate debugging or multi-file refactoring → `thinker` (Beam)
   - Complex architecture, vision/UI, or tricky bugs → `specialist` (DeepSeek) or handle directly
3. Run the proof command (tests, typecheck, build).
4. Call `delegate_task` `agent_role=reviewer` (fresh context, read-only) with the goal, diff, and proof output.
5. Fix all A and B findings, re-run the proof command, and report.

### `high`
Saved data, schemas, migrations, auth, secrets, billing/money, deploys, or anything hard to reverse.

The high lane enforces **one** gate: the release gate. There is deliberately no per-edit plan gate
and no shell allowlist — a `pre_tool_call` hook can neither police arbitrary shell and code execution
nor reasonably claim to. Both were tried, rejected, and removed rather than shipped as security
theatre. What the lane actually enforces:

- **Code-execution tools are blocked** (`execute_code`, `python_repl`): their source cannot be
  inspected before it runs.
- **`git commit` needs a release verdict; `git push` needs that exact released commit.**
- Everything else — including shell — is unconstrained. Do not dress that up as sandboxing.

**Scope of the release gate, stated honestly.** It inspects the `terminal` tool's command string. A
commit launched from a script, Makefile, or `subprocess` call never reaches this hook, so the gate is
reliable against a cooperative agent following this playbook and advisory against anything else. It
is not a security boundary. Real enforcement belongs at the execution boundary (structured git
plumbing, mediated refs) and is host work, not plugin work.

Workflow:
1. Optionally get an independent plan review with `judge_plan(gate="plan", ...)`. It is advisory now:
   nothing is blocked on its verdict. On `ask_user`, stop and relay the judge's `questions` to the user
   with `clarify` — those are product/security tradeoffs you must not decide.
2. Build: route hard/risky logic to `specialist` (DeepSeek) or build directly; use `thinker` (Beam) /
   `coder` / `worker` (local) only for well-bounded subtasks and tests.
3. Run the proof command until it passes cleanly.
4. Run `delegate_task` `agent_role=reviewer` (read-only), up to two rounds until zero A/B
   findings remain.
5. Call `judge_check(...)` with `repo_path`, `goal`, `test_command`, `test_output`, `reviewer_report`.
   - On `release`, commit immediately. The fingerprint covers **worktree content vs HEAD**, so
     `git add` before or after `judge_check` is irrelevant — staging no longer voids the verdict. Any
     real content edit still does.
   - Then push with `git push <remote> <branch>`: the gate authorizes that exact commit SHA. `--force`,
     `--delete`, `--all`, `--tags` and refspecs are refused in this lane.
   - On `stop`, fix all A/B findings, re-run proof and reviewer, and call `judge_check` again. After two
     `stop` verdicts on the same change, ask the user.
6. After the released commit succeeds, you may lower the lane.

The plugin auto-raises the lane to `high` on a high-risk phrase in **your own message** — quoted code
blocks, markdown tables and tool/subagent output are stripped first. Acknowledge it in one line; the
user can run `/orchestrate unlock` (this conversation only) if it was a false alarm.

## Free-Alias Allowances

Capped free aliases are metered **per alias, on their own window** — the shipped flint and beam
allowance is **1000 requests per UTC day** each, while `solar` carries no plugin-imposed request cap
(the provider quota is the real ceiling). `0` or an absent entry disables a cap; independent counters,
one per alias. A request is reserved atomically at dispatch, so concurrent children cannot overshoot
within the gateway process. When an alias is exhausted the route overflows to `free_alias_cap_overflow`
(the shipped default is `deepseek`, paid) and is labelled `cap-overflow`; set it to `refuse` to fail
instead. Check headroom with `/orchestrate budget`.

## Escalation and per-category thresholds

The plugin tracks consecutive failing test/build commands in `post_tool_call`. The trigger points are
per **category**, not per model, and each is independently configurable
(`failure_thresholds: {local, supplemental, main}`, default 2, range 1–20):

1. If local `worker` stalls on an edit, move up to `coder` or `thinker` (Beam) — failed delegated tasks also auto-escalate on retry.
2. **At the `local` threshold (default 2 consecutive failures)** the banner tells you to stop retrying on the local and supplemental rungs: delegate to `agent_role=specialist` — an alias in the `main` category (`deepseek` in the shipped table) — with the failing command, exact error output, and prior attempts.
3. **At the `local` + `main` thresholds (default 4 total)** it declares the ladder stuck: call `judge_plan(gate="deadlock", ...)` once with the failing command, exact output, code excerpts, and failed hypotheses.
4. If still blocked after the deadlock diagnosis, summarize the evidence and ask the user.

The `supplemental` threshold is stored and editable beside the other two; the banner's two decision
points are the local threshold and local + main. Raising the local number makes the plugin tolerate more
churn before it recommends the paid rung; it never changes *which* rung that is — that is the category
order.

## Brief Format (for `delegate_task`)

Every delegated task brief should include:
- **Objective:** One concrete outcome.
- **Scope / Files:** Exact file paths (`"Do not edit files"` for scouts/reviewers; disjoint file ownership for parallel editors; exact line-level instructions for a local `worker`).
- **Context / Constraints:** Key invariants, types, or prior error output.
- **Done criteria:** What to return (e.g. `file:line` findings table, or passing test command).

## Severity Scale (Reviewer & Judge)
- **A (Blocker):** Data loss, security bug, broken invariant, failed proof, or irreversible error. Must fix.
- **B (Major):** Edge-case failure, concurrency/race bug, missing error handling, incomplete verification. Must fix.
- **C (Minor):** Style, naming, or optional cleanup. Fix only if cheap and safe.
