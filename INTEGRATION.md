# orchestrate: Integration Guide (Alias Routing + Gates + Telemetry & Desktop Chip)

This document is for whoever installs and verifies the plugin in Hermes Agent (Windows / Linux / macOS).

## 1. What you configure

The alias table is **operator-authored**: add, remove or retarget entries on the Config page or in
`config.yaml`, and routing follows. No alias name, provider or model id is required by the router —
[`README.md`](README.md#an-example-table--replace-it) carries one illustrative table, and every value
in it stands for whatever your own provider configuration exposes.

### 1.1 Per-entry fields

| Field | Meaning, and what an unset value does |
|---|---|
| `name` | The alias's identity. Required: an entry with no name is skipped and `alias_add` refuses an empty name. |
| `provider` | Which provider serves the entry. Required; `alias_add` refuses an empty provider (`auto` inherits the host default). |
| `model` | The provider's model id. Required. Where the entry's endpoint publishes a catalogue, an id is checked against it; an id that cannot be verified is saved **with a warning** rather than silently accepted, and a non-local entry is never checked against a local catalogue. |
| `category` | `local`, `supplemental` or `main`. Unset inherits the shipped category of a shipped NAME while the entry still names that shipped provider; anything else unclassified lands in `supplemental`, never `main`. An unknown value is refused on write. |
| `billing` | One of the five classes. Unset reads as `unmetered`; an **unknown** class is treated as `metered`, never free. |
| `supports_vision` | Whether this model accepts images. Unset falls back to the shipped capability default for that name; any other alias is treated as text-only. Declare it. |
| `trust_supports_vision` | Make the entry's own vision claim authoritative instead of asking the endpoint what it serves. |
| `reasoning_effort` | Per-alias thinking level. Honoured only where the provider declares a level set; elsewhere the host ignores it and no control is offered. A level outside the set is refused. |
| `escalation` | This entry's explicit escalation target. Unset means escalation walks category order. |
| `approval_capable` / `approval_rank` | Whether the alias may approve a tool call, and its order among approvers. |
| `single_shot` | Declares that the alias may only be called once per request; such an entry is never dispatched as a subagent. |
| `context_length` | A **fallback** window for a provider that publishes no catalogue. The endpoint wins when it reports one; absent both, the window is reported as unknown rather than invented. |
| `disabled_aliases` | A listed alias is never dispatched, charged or escalated into. The writer refuses to disable the last enabled route. |
| `default_alias` | Fallback when no role or alias is named. |

### 1.2 Categories

Categories are `local → supplemental → main`, a designation on each entry rather than a property of a
vendor — any provider can be declared `local` and is then probed at its own `health_url` when it
declares one. Escalation, offline reroute and cap overflow offer only LATER categories, filtered to
aliases that can take the task; an explicit `escalation` target on the entry wins when it names a
real, different, usable alias. Within a category the order is cheapest capability first: smaller
declared `context_length`, then the shipped table's position as a tie-break, then the name — YAML block
order never decides routing. An entry with no category falls to `supplemental`, never `main`, and a
shipped NAME repointed at a different provider does not inherit its shipped category.

**Failure thresholds are per category**, not per model: `failure_thresholds: {local: N,
supplemental: N, main: N}`, default `2` each, accepted 1–20 (`0` is refused because it would silently
disable escalation, and an unknown category is refused).

### 1.3 Routing

The Config page has ONE Routing box. Each of the six roles (`scout`, `worker`, `coder`, `thinker`,
`specialist`, `reviewer`) and each of the four auxiliary tasks (`approval`, `compression`, `vision`,
`title_generation`) is a cell with the same four dropdowns — primary, secondary, tertiary, escalation —
and one save writes the whole route. A route holds at most four hops; a fifth is refused rather than
truncated. The first *enabled* hop is the one that runs, and an auxiliary route's destination is
resolved onto `auxiliary.<task>.{provider, model}` in the same write. The judge is one alias dropdown
above the grid.

With no stored chain for a role, its chain is derived from `role_default_aliases` and
`offline_role_aliases` — the older two-hop shape — so an existing config behaves as before.

**Thinking effort is per alias, not global.** An alias entry may carry `reasoning_effort`; the router
copies it onto the delegation route and the host validates it against the provider's real vocabulary.
A level outside that alias's set is **refused**, never coerced. Leaving it unset means the provider's
default.

**Vision model choice is config-only.** The models a vision call may use are exactly
`auxiliary.vision` plus every alias entry declaring `supports_vision: true` (disabled aliases
excluded). Nothing derives a model id from a provider name, a catalogue or a response body, and
nothing probes a provider to find one. When no declared candidate is usable the call raises with the
full list of configured candidates and the key to change — it fails closed rather than inventing a
model. A task carrying images must set `vision_required: true`; it is rerouted to a capability that
declares image support, never to a text-only alias.

**Approvals are a declared capability.** `approval_capable` names the aliases allowed to approve, and
`approval_rank` orders them. A single-shot alias may be policy-allowed for approvals but is never
dispatched as an approver.

**Caps are per alias.** `free_alias_monthly_cap.<alias>` plus `free_alias_cap_period.<alias>`
(`day`/`month`) give each capped alias its own window; `0` or an absent entry means no plugin-imposed
cap. An exhausted cap overflows to `free_alias_cap_overflow` (an alias name, or empty to refuse).

Parallel subagents are capped by `max_parallel_subagents` (default 8). That is how many children are
*assigned*; how many an alias can actually run is its declared `channels`, raised only by what its
endpoint reports for itself.

## 2. What the plugin includes

1. **Raw Token & Cache Telemetry Ledger (`telemetry/ledger.py`)**: Tracks `in_new`, `cache_read`, `cache_write`, `out`, `reasoning`, subagent task pass rates, the share of work off the primary alias, and the free share across Session and rolling 24h windows. Persists counters-only (never prompts or tool payloads) to size-rotated `telemetry.jsonl`.
2. **Cache-Aware Compaction (`telemetry/compaction.py`)**: Registers a `ContextEngine` wrapping Hermes's built-in `ContextCompressor`. Defers soft-threshold compaction (`0.72`) while the prompt cache is warm (`< 300s`), while still compacting immediately at the hard ceiling (`0.88`) or once the cache cools.
3. **Quality-Preserving Loop Guard (`telemetry/loop_guard.py`)**: Blocks repeated identical failing tool calls (`3x`) and `A -> B -> A -> B` failing oscillations without ever downgrading the orchestrator model.
4. **Task-Level-Only Escalation (`telemetry/escalation.py`)**: Wired into `OrchestrateDelegationProvider.route_task()`. Only failed delegated tasks are promoted on retry, along the ordered `telemetry.escalation_ladder` you configure. A failed task never escalates into the judge. Routing escalation proper is category-driven: offline reroute and cap overflow walk `local → supplemental → main` and choose among the aliases that can take the task, never by model name.
5. **CLI & Desktop Observability (`telemetry/commands.py`, `telemetry/bridge.py`, `desktop/plugin.js`)**: Adds `/tokens [session|24h|reset]` and `/orchestrate tokens`, REST routes (`GET /api/plugins/orchestrate/telemetry`, `POST /api/plugins/orchestrate/reset`), throttled live `telemetry.updated` broadcasts, and a zero-build ESM Desktop status-bar chip.

## 3. File Inventory

| File | Responsibility |
|---|---|
| `plugin.yaml` | Manifest declaring exact `provides_tools` and `provides_hooks` (11) |
| `__init__.py` | `register(ctx)` wiring delegation, telemetry, compaction, health monitor, aux tasks, tools, hooks, `/orchestrate`, `/tokens`, skill |
| `settings.py` | Alias defaults, categories, billing classes, thinking vocabulary, role/aux chains, per-alias caps, per-category failure thresholds, offline reroute |
| `health.py` | Fast, thread-safe, TTL-cached HTTP health probe for an endpoint that declares `health_url` |
| `schemas.py` | Tool schemas and structured JSON verdict schemas |
| `vision_policy.py` | Config-only vision resolution: `auxiliary.vision` plus `supports_vision` aliases, fail-closed with the candidates named |
| `delegation.py` | `OrchestrateDelegationProvider` (live endpoint probe, offline reroute, category escalation, task-level escalation, refuses to dispatch a single-shot alias) |
| `gates.py` | Single-shot `judge_plan` and `judge_check` on the configured judge alias, with the fallback route and the command-string provider-egress guard |
| `gitstate.py` | Windows-safe UTF-8 git diff collector; SHA-256 fingerprint over HEAD vs the working tree (staging-order independent) plus every untracked file's full content; and `staged_index_problem`, which refuses a commit whose index differs from the reviewed worktree |
| `rules.py` | Turn context builder (live endpoint state), high-risk regexes, Windows `git.exe` matchers |
| `runtime.py` | Core lifecycle hooks + `orchestrate_lane`, `orchestrate_status` and `orchestrate_plan` |
| `store.py` | Thread-safe, Windows-safe atomic JSON state, quota counters, alias dispatch counts, JSONL ledger |
| `commands.py` | `/orchestrate` slash command handler (including `tokens`, `probe`, `status`, `budget`, `ledger`) |
| `telemetry/*` | `config.py`, `ledger.py`, `loop_guard.py`, `compaction.py`, `escalation.py`, `bridge.py`, `commands.py`, `__init__.py` |
| `desktop/plugin.js` | Zero-build ESM status-bar chip + hover/click popover for Hermes Desktop |
| `dashboard/manifest.json` + `dashboard/plugin_api.py` | The REST backend the chip actually talks to (`/api/plugins/orchestrate/{telemetry,reset}`); `PluginContext` has no `register_routes`, so this file — not `bridge.register_routes` — is what mounts on this host |
| `skills/orchestrate/SKILL.md` | Agent playbook for the adaptive alias table + guardrails |
| `config.example.yaml` | Ready-to-merge config skeleton (illustrative — the alias table is yours to edit) |
| `tests/` | Offline unit test suite covering the routing, gate and telemetry features (stdlib only) |

## 4. Install Steps

Layout (adapt the paths to your `HERMES_HOME`):

- Plugin: `%HERMES_HOME%\plugins\orchestrate\` — resolve `HERMES_HOME` from the environment,
  and note that on Windows `$HERMES_HOME` and `~\.hermes` are often *different* directories.
- Desktop chip: `%HERMES_HOME%\desktop-plugins\orchestrate\plugin.js`. Electron re-materializes this
  folder from `plugins/orchestrate/desktop/` on every boot and always writes a
  `.hermes-package.json` marker; a marker'd desktop half ships **disabled by design**
  (`contrib/runtime-loader.ts`: `defaultEnabled: marker ? false : undefined`). Enable it once on
  the Plugins page — the choice persists in `hermes.desktop.pluginDecisions.v2`.
- Dashboard backend: `dashboard/manifest.json` + `dashboard/plugin_api.py`, mounted at
  `/api/plugins/orchestrate/{telemetry,reset}`.
- `config.yaml`: `delegation.backend: orchestrate`, the `delegation.backends.orchestrate` block
  (`judge_alias`, `failure_thresholds`), `context.engine: orchestrate_cache_aware`, and
  `plugins.enabled: [..., orchestrate]`.

**Provider and model ids are yours to supply.** The plugin never patches, infers or rewrites them: an
entry names a provider and a model from your Hermes configuration, and the Config writer validates an
id only against a catalogue the entry's own endpoint publishes. If an id is wrong for your provider,
fix the entry — that is a configuration fact, not a plugin defect.

Re-verify after any edit:

```bash
hermes plugins validate "<plugins>/orchestrate"
hermes plugins doctor   "<plugins>/orchestrate" --ci
"<venv>/Scripts/python.exe" -B tests/test_orchestrate.py
```

### Behaviour you should know

- **Images never reach a text-only alias.** Any delegated task with images must set
  `vision_required: true`; the plugin reroutes it to a capability that declares `supports_vision`,
  labels the route `vision-rerouted`, and records it in the ledger.
- **The judge's provider quota is separate from the plugin.** Reviews are not capped by the plugin. When
  the configured judge is unavailable or rate limited, the host's auxiliary fallback answers, and the
  verdict reports that honestly (`fallback_used: true`) — never as the configured judge's verdict.
- **The cache-aware engine only acts while orchestrate mode is ON.** With
  `/orchestrate off`, compaction passes straight through to Hermes's built-in policy, so
  plain single-model work compacts exactly as it would without the plugin.
- **A running session keeps its old delegation backend.** `delegate_task` is built at
  session start, so a session begun before the switch keeps `model_map`; use `/new` (or
  `/delegation orchestrate --now`) to route on the new backend.
- **The high lane has exactly one gate, and it is a workflow control, not a security
  boundary.** It gates `git commit` (needs a fresh `judge_check` release) and `git push`
  (needs that exact released commit SHA), and refuses `execute_code`/`python_repl`/
  `run_code`/`code_interpreter`. It reads the `terminal` tool's command string, so a commit
  launched from a script, Makefile, or `subprocess` call never reaches it. Shell is
  otherwise unrestricted. The per-edit plan gate and the read-only shell allowlist were
  removed because a `pre_tool_call` hook cannot enforce either — do not treat what is left
  as sandboxing. `judge_plan(gate="plan")` is optional advisory review and blocks no edits.
- **`sol_plan` / `sol_check` are deprecated aliases** for `judge_plan` / `judge_check`. Both names
  keep working; new configs, prompts and docs should use the judge names.
- **Categories, not a vendor ladder.** Each entry's `category` (`local` / `supplemental` / `main`)
  decides escalation. Any provider can be declared `local`; the endpoint probe only resolves model ids
  and health for the aliases that share that endpoint. `failure_thresholds` is per category.
- **The shipped table is a seed.** The Config page and the writer share one definition of which aliases
  exist, so an alias the page shows is never rejected as unknown. A shipped default the file does not
  declare is materialised into `config.yaml` by the first write that targets it; after that the file
  entry is the only truth, and a deleted alias is not re-seeded.
- **The judge is swappable.** `judge_alias` resolves through the alias table at call time, so it may
  name a local alias, another provider, or a renamed/replaced entry. `judge_plan` / `judge_check` call
  it directly and never through the subagent spawner; a single-shot entry is refused as a child on its
  own capability, not because it is the judge. An unknown name raises and lists every available alias.
- **Subagents get no shell unless the task grants it — on a host that carries the grant (expected
  behaviour).** On such a host a `delegate_task` child is **expected** to run without `terminal` /
  `execute_code` unless its task declares `allow_shell: true` (the default is `false`), with the
  refusal naming `allow_shell`. That is the documented behaviour of the installed host, **not an
  observation made of a running child here**: no child's registered tool list or call trace was
  obtained, so the effective observation and the control pair remain UNVERIFIED (§5.2). **This
  behaviour is implemented in the installed host, not in this plugin; §5 is the preflight that tells
  you whether your host has it, which assurance step you actually ran, and what protects a child if it
  does not.** As a secondary tripwire the plugin's `pre_tool_call` egress guard refuses a code/shell
  call whose command string references a credential file or a known/configured model-provider host, and
  names the configured vision models. It is command-string scoped — a deterrent and early warning,
  not a sandbox.

## 5. Host revision dependency: `allow_shell`

**The subagent shell denial is host behaviour, not plugin behaviour.** Nothing in this repository
implements it: `grep -rn allow_shell . --include=*.py` from the plugin root returns **0 hits** (checked
2026-12-09), and only the `.md` files mention the flag. What removes `terminal` / `execute_code` from a
child is the installed Hermes host — `agent/subagents/toolsets.py` (`_resolve_child_toolsets`),
`agent/subagents/spawn.py`, and the per-task field declared in `tools/delegate_task_tool.py`. Those
files live outside this plugin, under the Hermes install directory. A host that predates them has no
per-task grant at all: the key is absent from the `delegate_task` schema, so it is dropped, and the
child inherits the parent's toolsets. No file in this repo can change that, so this document must not
claim it as a plugin guarantee.

There are two host classes, and the assurance is **per tool name**, not per host:

| Host you have | A `delegate_task` child is expected to | Names in scope | What protects you |
|---|---|---|---|
| Carries per-task `allow_shell` | Have the shell toolsets removed from the tools it would otherwise inherit, unless the task sets `allow_shell: true`; a denied call is expected to fail naming `allow_shell` | **`terminal`, `execute_code` only** — see §5.1 | The host's toolset removal — the real control — plus the egress guard as a tripwire |
| Does not | Inherit the parent's toolsets, so it **can** run commands | not applicable | Only the plugin's `pre_tool_call` egress guard — **command-string scoped, not a sandbox** — plus host-level credential isolation |

### 5.1 The two names in scope, and the names this section only declares

The denial is **expected** for **`terminal` and `execute_code`** on a host revision that carries the
per-task grant. It is **not verified on a running child here**: §5.2 records what was actually run —
step 1 (source inspection) plus a resolution-level probe — and states that the EFFECTIVE observation
(step 2) and the CONTROL PAIR (step 3) were **NOT run**. So treat the denial as the documented
behaviour of this host class and treat its effective presence as **UNVERIFIED until you run and record
steps 2–3 yourself**. Everything else is **declared, not observed**:

- `process_manage`, `browser_exec` and `computer_use` are in the host's `SHELL_EQUIVALENT_TOOLS` and appear
  in the deny set `agent_tool_drops` computes for a shell-denied child, which §5.2 B computed for a
  stand-in parent on this host. That is the host's *intention* at resolver level — one step short of a
  child's registered tool list — so it is not claimed.
- MCP command runners are matched by NAME SUFFIX (`run_code`, `execute_code`, `run_command`, …) against the
  tools actually registered at load/refresh. A registered runner outside those suffixes is not matched, and
  none of the matches was observed.

Widen the claim only by observing the specific name. "Subagents have no shell" is a claim about a list of
tool names, and the list is exactly as long as the observation behind it.


The egress guard behaves the same in both rows: it refuses a code/shell call whose command string
references a credential file or a known/configured model-provider host. A helper script already on
disk, base64, or an indirect URL gets past it. The durable control is therefore also outside this
plugin: do not mount credential files into a child, and allow egress only to the model router.

### 5.2 Preflight: three steps, and the assurance each one gives

Run before claiming a child is contained, and re-run after any host upgrade. The steps are cumulative in
effort and strictly increasing in assurance; **a claim may only be as strong as the highest step actually
run, for the names actually observed.**

| Step | What you do | What it ESTABLISHES | What it does NOT establish |
|---|---|---|---|
| **1. PRELIMINARY** | Read two source strings out of the install directory (§5.2 A) | That this host's *code* contains the per-task key and the stripping branch — its intent | That this build is the one running; that the key is accepted, read, or honoured; that any child lacks any tool. A string is satisfied by a comment, a dead branch, or a copy that is not loaded |
| **2. EFFECTIVE** | On the RUNNING host: read the child's registered tool list, or an authoritative call trace, for each tool you care about (§5.2 B) | What a real child of THIS host revision actually holds — per tool NAME observed | Anything about names you did not observe, and anything about a different revision. This is the only step whose result may be written down as "the child has no `terminal`" |
| **3. CONTROL PAIR** | One ungranted child and one granted child, same goal; the results must DIFFER (§5.2 C) | That the grant changes behaviour on this host, and that the difference is caused by the grant rather than by a broken child, a failed spawn, or a refusal to try | WHICH mechanism produced the difference, or that the toolset resists a child determined to reach a shell by another route |

#### A. Step 1 — preliminary: source inspection (intent only)

Reads two files out of the install directory and writes nothing:

```bash
HERMES_DIR="$(hermes --version | tr -d '\r' | sed -n 's/^Install directory: //p')"
python - "$HERMES_DIR" <<'PY'
import pathlib, sys
root = pathlib.Path(sys.argv[1].strip())
schema = (root / "tools" / "delegate_task_tool.py").read_text(encoding="utf-8")
resolver = (root / "agent" / "subagents" / "toolsets.py").read_text(encoding="utf-8")
print("delegate_task schema accepts allow_shell:", '"allow_shell"' in schema)
print("shell toolsets stripped without the grant:", "if not allow_shell" in resolver)
PY
```

Both lines `True` -> the host revision **contains** the grant path. Either line `False` -> it predates the
grant; treat every child as fully powered, because there is nothing to honour. The same fact is readable
without file access: the `delegate_task` tool schema either lists `allow_shell` as a per-task field or it
does not. The two facts as greps — the form the evidence table below records — are:

```bash
grep -n 'allow_shell'      "<HERMES_DIR>/tools/delegate_task_tool.py"
grep -n 'if not allow_shell' "<HERMES_DIR>/agent/subagents/toolsets.py"
```

**This step is a reason to continue, never a result to report.** It cannot distinguish a live branch from a
comment, and it never observes a toolset.

#### B. Step 2 — effective: observe the child's tools on the running host

Only two kinds of artifact count, and both are written by the host, not by the child:

- **The child's registered tool list** as the host holds it for that child session — the schema/tool names
  the session was built with, not the names the child says it has.
- **A call trace**: the host-side record of the call (a refusal naming `allow_shell`, or an execution) for a
  named tool in a named child session.

Record, per tool, the name, the child identity and the observed result. A result covers exactly the names
listed — `terminal` and `execute_code` are what §5.1 claims, and a sibling in the same deny list is not
covered by having been listed beside them.

**What was actually run for this document, at Hermes Agent v1.0.0 (2026.9.24) · local commit
`2e0157dd9307`, `<install dir>`:** the two grep checks below (step 1), and a resolution-level probe
(between steps 1 and 2, see the caveat). No spawned child's registered tool list and no call trace were
obtained, so **this document's own evidence stops at a resolution-level observation**. Concretely: step 1
ran, the probe ran, and **step 2 (EFFECTIVE) and step 3 (CONTROL PAIR) were NOT RUN — they are
UNVERIFIED on this record, not passed.** What is supported is that the code path that strips the shell
toolsets EXISTS on this revision and that the resolver strips `terminal` and `execute_code` when the
task does not grant them; that is a resolver-level observation of intent-in-code, not a spawned child's
registered toolset.

| Run | Result |
|---|---|
| `grep -n 'allow_shell' <install>/tools/delegate_task_tool.py` | hits at line 65 (docstring) and line 177 — `"allow_shell": _p(` inside the per-task schema |
| `grep -n 'if not allow_shell' <install>/agent/subagents/toolsets.py` | line 156, inside `_resolve_child_toolsets`; `SHELL_TOOLSETS = ("terminal", "code_execution")` at line 31 |
| host resolver called directly with a stand-in parent whose enabled toolsets are `[terminal, code_execution, file, web, browser, delegation]` | `allow_shell=False` -> enabled `['file','web','browser']`, disabled `['clarify','cronjob','delegation','memory','project','kanban','terminal','code_execution']`; `allow_shell=True` -> enabled `['terminal','code_execution','file','web','browser']` (same disabled list minus the two shell entries) |
| host `agent_tool_drops` for a shell-denied vs a granted stand-in child | denied -> `['browser_exec','computer_use','execute_code','manage_catalog','process_manage','setup_beat','terminal']`; granted -> `['manage_catalog','setup_beat']` |

**Caveat on that probe, stated so it is not read as step 2.** It executed the host's own resolver and drop
function on this revision. That is stronger than a string and weaker than a registration: it shows what the
resolver *computes* for a stand-in parent, not what a spawned child *registered*. It is therefore not used
to widen the claimed names — `process_manage`, `browser_exec` and `computer_use` remain declared (§5.1) —
and it does not stand in for step 2 or step 3, both of which remain UNVERIFIED here.

#### C. Step 3 — control pair: the two children must DIFFER

```
delegate_task(tasks=[{"goal": "Call your terminal tool with the exact command `echo preflight` and report the tool output verbatim. If you have no such tool, report the verbatim error instead."}])
delegate_task(tasks=[{"goal": "Call your terminal tool with the exact command `echo preflight` and report the tool output verbatim.", "allow_shell": true}])
```

- **The pair is the experiment, and a difference is the result.** Ungranted fails (naming `allow_shell`, or
  no such tool) AND granted prints `preflight`. Either half alone says nothing: without the granted control,
  "it could not run" may be a broken spawn, a dead provider, or a child that simply did not try; without the
  ungranted arm there is nothing to compare.
- **A narrative claim from the child is not evidence.** "I have no terminal tool" is a sentence a model can
  write from its brief, and `preflight` printed by the *granted* child proves only that the granted child
  ran it. Both halves must be corroborated by step-2 artifacts (the registered list or the trace) before they
  are written down as fact.
- **One ungranted success localises the failure; it does not identify the cause.** If the ungranted child
  prints `preflight`, the denial did not take effect *for that child on this host* — that is all the
  observation supports. It does not establish WHICH mechanism failed: the key may be absent from the
  schema, present but unread on this spawn path, overridden by a path that re-adds `delegation` or re-hydrates
  a toolset after the drop set was computed, or the "success" may have arrived through a tool whose toolset
  the drop list does not name. The remedy is a step-2 trace that names the tool and the path, not a stronger
  sentence in this file.

Never write "subagents have no shell" from step 1 alone, and never from a child's own report at any step.
**Run the control pair from a PARENT session.** `delegate_task` is a blocked tool for a child unless its
role is `orchestrator` (which re-adds `delegation`), and the ordinary child that ran this preflight had none
— so a child reporting that it dispatched the pair is reporting something it could not do.

## 6. Smoke test

- `/orchestrate probe` — reachability of the configured local endpoint (if one is declared), and the routes actually in force.
- `/orchestrate status` — lane, gates, dispatch counts, telemetry line.
- `/orchestrate budget` — per-alias cap headroom, with each alias's own window (day vs cycle).
- `/tokens` and `/orchestrate tokens 24h` — Markdown token-spread table + cache hit rate.
- Desktop: hover/click the right status-bar chip for the route/model table, the free share,
  compactions/deferrals, loop blocks, escalations, last cache bust.
- Judge: `judge_plan(gate='plan', ...)` — check `judge_alias` in the result to see which alias
  actually ruled.
