# orchestrames

An adaptive alias-table routing, gating and telemetry plugin for [Hermes Agent](https://hermes-agent.nousresearch.com/docs).

You author a table of **aliases** — a name, a provider, a model, and a few capability fields each — and
the plugin routes delegated work across it. Nothing is keyed to an alias name or a provider: any alias
can be a worker, a scout, an escalation target, the judge, or the model the orchestrator itself runs on.
The shipped table is an **example to replace**, not a required configuration.

On top of routing sit one optional judge gate before commits, and raw token telemetry so you can see
where the budget actually goes.

## What you can configure

| Capability | Where it lives | What it does |
|---|---|---|
| **Alias entries** | Config page → alias table, or `aliases:` in `config.yaml` | One row per alias: provider, model, thinking effort, billing class, vision flag, enabled/disabled. Add, rename, repoint or delete any of them. |
| **Category** | Per-entry dropdown → `aliases[].category` | `local`, `supplemental` or `main`. The category, not a name, is what escalation walks through. |
| **Routing** | One Routing box: a cell per role and per auxiliary task, four dropdowns each | `primary`, `secondary`, `tertiary`, `escalation`. One save writes the whole four-slot route. |
| **Judge** | One alias dropdown above the routing grid → `judge_alias` | Which alias answers `judge_plan` / `judge_check`. |
| **Failure thresholds** | One number per category → `failure_thresholds` | Consecutive test/build failures before a category is considered exhausted. |
| **Per-alias cap** | `free_alias_monthly_cap` + `free_alias_cap_period` + `free_alias_cap_overflow` | A request allowance per alias, its window, and where work goes when it is spent. |
| **Approvals** | `approval_capable` + `approval_rank` on the entry | Which aliases may auto-approve a tool call, and in what order. |
| **Gate** | `delegation.backends.orchestrate` | A release verdict for `git commit`, bound to the exact commit for `git push`, code-execution tools refused in the high lane. |
| **Telemetry** | `/tokens`, `/orchestrate status`, Desktop chip | Cache-aware token counters, loop guard, task-level escalation. |

## The alias table

The Config page renders the aliases as **one row per alias**, seven cells wide: alias, provider, model,
thinking, billing, status, actions. Category is not a column — it is a select in each row's actions
cell, saved as `alias_category`, because it is a property of the entry rather than a separate table.
Billing and thinking are cycling controls; a thinking set the provider does not declare renders as
`n/a` instead of a dead button.

### An example table — replace it

Every value below is **illustrative**. `provider-a` / `model-a` stand for whatever ids your own Hermes
provider configuration exposes; the plugin reads them from your entry and never assumes one.

| Alias | Category | Provider | Model | Billing | Thinking | Vision |
|---|---|---|---|---|---|---|
| `fast-local` | `local` | `provider-a` | `model-a` | `unmetered` | `high` | yes |
| `overflow-a` | `supplemental` | `provider-b` | `model-b` | `request_cap` | — | no |
| `deep-a` | `main` | `provider-c` | `model-c` | `metered` | `high` | yes |
| `judge-a` | `main` | `provider-d` | `model-d` | `plan` | — | no |

Nothing about those names, providers or models is required. The sections below describe what each
entry field *means*, so you can build the same table against your own providers.

## A category is a designation, not a vendor

The escalation order is three categories:

```
local  →  supplemental  →  main
```

- **The category is a field on the entry.** `aliases[].category` decides it; `settings.category_of()`
  and `is_local_alias()` read that field. Any provider can be declared `local` — a second box, a LAN
  server, a hosted relay — and when the entry declares a `health_url` the plugin probes that endpoint
  before a local dispatch. Nothing decides locality from a provider or model name.
- **Escalation walks category order, never a name.** Only LATER categories are offered, filtered to
  aliases that can take the task (role, vision, single-shot). Once `main` is reached there is nowhere
  above it. An alias may also declare an explicit `escalation` target; when that target names a real,
  different, still-usable alias it wins, and otherwise the category order applies.
- **Within a category: cheapest capability first** — the smaller declared `context_length`, then the
  shipped table's position as a tie-break, then the name. YAML block order never decides routing, so
  moving a block cannot move a task.
- **An unclassified entry is `supplemental`, never `main`**, so a new alias cannot silently become
  the paid primary. An entry that reuses a shipped name but points at a different provider does not
  inherit that name's shipped category.
- **No alias is privileged.** Any alias in the table can serve as the judge, a worker, an escalation
  target, or the orchestrator; the judge is a separate role, not a special model.

## Routing: one box, four slots

The Config page has **one Routing box, two entries wide**. Every entry in it is a cell — each of the
six roles (`scout`, `worker`, `coder`, `thinker`, `specialist`, `reviewer`) and each of the four
auxiliary tasks (`approval`, `compression`, `vision`, `title_generation`) — and every cell carries the
same four dropdowns:

| Slot | Meaning |
|---|---|
| **primary** | The alias the route uses first. |
| **secondary** | The next hop when the primary is unavailable, disabled or cooling. |
| **tertiary** | The third hop, same rules. |
| **escalation** | The alias this route escalates to. It belongs to the entry it escalates *from*, so there is no separate escalation section and no global ladder control. |

- **One save writes all four.** Changing one dropdown posts the whole four-slot route, so moving a
  primary can never silently drop a fallback. A route holds at most four hops; a fifth is refused
  rather than truncated.
- **A disabled hop is skipped, not greyed.** The first *enabled* hop is the one that runs, and an
  auxiliary route's destination is resolved onto the host's `auxiliary.<task>` provider/model at write
  time so the page and the host cannot disagree.
- **An empty chain is derived, not stored.** With no `role_chain.<role>`, the chain is
  `[role_default_aliases[role], offline_role_aliases[role]]` — the older two-hop shape — so an
  existing config keeps behaving as it did.
- **The judge is chosen above the grid**, from the same alias list.

## Failure thresholds: one number per category

`failure_thresholds` is a mapping, `{local: N, supplemental: N, main: N}`. Each is independently
configurable, defaults to `2`, and is accepted in the range 1–20; `0` is refused because it would
quietly switch escalation off, and an unknown category is refused on write rather than coerced.

The thresholds are properties of the rung, not of a model: pointing `main` at a different model does
not change when it trips. The banner's decision points are the local threshold (stop retrying
below `main` and hand the failure upward) and the local-plus-main point, at which the ladder is called
stuck and a deadlock review is the next step.

## Thinking effort is per alias

Where the provider declares a level set, an alias entry carries its own `reasoning_effort`; the router
copies it onto the delegation route and the host validates it against that provider's real vocabulary.
A level outside the alias's set is refused, not silently coerced, and where a provider declares no
levels the key is ignored and the page offers no control. Leaving it unset means the provider default.

## Billing class is per alias

A single "paid" flag was wrong in both directions: it reported plan usage as if it were spend, and it
under-reported metered usage as if it were free. Every entry declares one of five classes:

| Class | What it consumes |
|---|---|
| **unmetered** | Nothing. No provider allowance of any kind; the only limits are physical (engine slots, load time). |
| **request_cap** | A fixed number of **requests** per window. The cap counts requests, not tasks: a chatty child that greps and reads for 100 turns spends 100. |
| **usage_cap** | A **token/volume** allowance metered by the provider; a few enormous prompts can exhaust what a hundred small ones would not. |
| **metered** | **Money** against a monthly API allowance, plus any shorter windows the provider applies. |
| **plan** | A subscription entitlement with the provider's own windows and no monetary value. |

Unset or empty reads as `unmetered`; an **unknown** class is treated as `metered`, never as free, so a
typo cannot hide spend.

Each alias can also carry its own cap: `free_alias_monthly_cap.<alias>` with
`free_alias_cap_period.<alias>` (`day` or `month`) and `free_alias_cap_overflow` — an alias name, or
empty to refuse the task. An absent entry, or a cap of `0`, means no plugin-imposed cap and the
provider quota is the only ceiling. Requests are reserved atomically at dispatch, so concurrent
children cannot overshoot.

## Vision follows the entry, not the name

**Vision may only use models declared in config.** There are exactly two sources: the host's
`auxiliary.vision` provider/model, and every alias whose entry declares `supports_vision: true`
(disabled aliases excluded). Nothing builds a model id from a provider name, a catalogue or a response
body, and nothing probes a provider to discover one. When no declared candidate is usable the call
fails closed and names every configured candidate and the key to set.

A delegated task that carries images sets `vision_required: true`, and the router sends it to a
capability that declares image support rather than to a text-only alias — decided from the flag (and,
for an endpoint that publishes a catalogue, from the model it reports), never from the alias name.
With an unset flag the plugin falls back to the shipped capability default for that name and treats an
unknown name as text-only, so declare it if you point an alias at a vision model. The cheapest correct
pattern for a text-only worker is to call `vision_analyze` yourself and pass the findings as text.

## Approvals are a declared capability

`approval_capable` marks the aliases allowed to auto-approve a tool call, and `approval_rank` orders
them. The rule is read from the entry, so renaming or repointing an alias keeps the capability with
it. A single-shot alias may be policy-allowed for approvals but is never dispatched as an approver;
the approval route is one of the four auxiliary cells in the Routing box.

## The judge

Judging is done with `judge_plan` and `judge_check`. Both are single-shot calls to whichever alias
`judge_alias` names, resolved through the alias table at call time:

- **Point `judge_alias` at any alias in your table** — a local one, another provider, a renamed
  entry. Nothing requires a particular vendor or a particular authentication path.
- **A typo raises an error naming the alias and every alias that exists**, rather than silently
  judging with a different model.
- **Judging never goes through the subagent spawner.** `judge_plan` / `judge_check` call the alias
  directly through the host's LLM handle and never call `route_task`. An entry that declares itself
  `single_shot` is refused as a child on that capability, not because it is the judge; a judge pointed
  at an ordinary dispatchable alias stays dispatchable for ordinary work.
- **The verdict says which alias ruled.** When the configured judge is unavailable and the host's
  auxiliary fallback answers, the result carries a fallback marker (`fallback_used: true`) instead of
  dressing the fallback up as the configured judge's verdict.
- **Reviews are not capped by the plugin.** Quality is the point of the gate, so no local call counter
  degrades it; the provider quota is the only ceiling.

The older tool names `sol_plan` / `sol_check` still work as deprecated forwarding aliases for
`judge_plan` / `judge_check`; new prompts and configs should use the judge names.

## The gate — read this before relying on it

The high lane has **exactly one gate, and it is a workflow control, not a security boundary.**

- `git commit` requires a fresh `judge_check` release verdict.
- `git push` requires that exact released commit SHA.
- `execute_code` / `python_repl` / `run_code` / `code_interpreter` are refused in the high lane.

`judge_plan(gate="plan")` is optional advisory review and blocks no edits. The release review can also
run automatically at a green proof checkpoint above a materiality threshold (files and lines changed,
both configurable), at most once per diff fingerprint.

**How it can be bypassed, by design:** it reads the `terminal` tool's command string. A commit
launched from a script, a Makefile, a `subprocess` call, or an editor's git integration never reaches
it, and shell is otherwise unrestricted by the gate. It is reliable against a cooperative agent making
honest mistakes — the actual failure mode worth defending against — and it is **not** sandboxing.

Two gates were deliberately **removed** rather than shipped as theatre: a per-edit plan gate and a
read-only shell allowlist. Neither can be enforced soundly from a `pre_tool_call` hook, and a
prefix-matching allowlist cannot tell `git branch` from `git branch -D`. If you need real enforcement,
you need host-level git plumbing, not this plugin. There is a test that fails if the docs start
claiming otherwise.

## Subagents: shell is opt-in (host behaviour, expected not observed)

A delegated child is **expected to get no `terminal` and no `execute_code`** unless its task declares
`allow_shell: true`. That is the host's documented default (`false`), and only a host revision that
declares per-task `allow_shell` at all behaves that way: the shell toolsets are removed from the
child's enabled list, and shell-equivalent tools with harmless siblings are dropped by name. **This is
expected behaviour, not an observation of a running child here.** Which names are in scope and which
are only declared is stated in [`INTEGRATION.md` §5](INTEGRATION.md#5-host-revision-dependency-allow_shell)
— the expected protection covers `terminal` and `execute_code`, the siblings are declared only, and
the document says plainly that the EFFECTIVE observation and the CONTROL PAIR were never run and
remain unverified. The default exists because children once answered a broken vision call by opening
`execute_code`, reading keys out of credential files and POSTing raw HTTP straight to provider
endpoints — models the operator never configured, invisible to and unbilled by the router. A denied
call is expected to fail with an error naming `allow_shell` — confirm that on your host with the
control pair in §5.2 C — so a child that genuinely needs a command asks for a re-dispatch with
`allow_shell: true` instead of improvising around the refusal.

The plugin's **egress guard** is the secondary tripwire, not the fix. On every code/shell tool call it
reads the command or code string and refuses one that references a credential file (templates such as
`.env.example` are exempt) or that names a known/configured model-provider host. The refusal names
the configured vision models, because the incident it answers started with a broken vision route. It is
**command-string scoped** — a helper script already on disk, base64, or an indirect URL gets past it —
so treat it as a deterrent and an early warning, never as a sandbox. It runs before the mode and lane
checks, so it applies even with orchestrate mode off. The durable control is host-level credential
isolation: do not mount credential files into a child, and allow egress only to the model router.

Whether the denial exists at all is a property of the installed host, not of this plugin — nothing in
this repository implements it. [`INTEGRATION.md` §5](INTEGRATION.md#5-host-revision-dependency-allow_shell)
carries the non-destructive preflight that says which host you have, and what protects a child if it
does not.

## Capacity: assigned is not the same as running

`max_parallel_subagents` is how many children may be **assigned** concurrently; each alias has far
fewer engine **slots**. The local ceiling is the entry's declared `channels`, raised only by what the
endpoint reports for itself; extra children queue rather than fail, and beyond that the router
overflows along the route. `busy_policy` decides whether a busy local alias reroutes to the next free
route (`prefer_other`, the default) or waits (`queue_local`). The Config tab states the numbers in
force so the ceiling is never guessed at.

## Context windows come from the model

A model's window is resolved as **endpoint first, then the entry's `context_length`, then "unknown"**
— and the source is reported alongside the number, so a configured value is never presented as a live
one. The per-entry `context_length` is a fallback you can set in `config.yaml` for a provider that
publishes no catalogue. See [`docs/context-provenance.md`](docs/context-provenance.md).

## Telemetry

`/tokens` and `/orchestrate tokens 24h` give a Markdown token-spread table with cache hit rate.
Counters only — never prompts or tool payloads — persisted to a size-rotated `telemetry.jsonl`. The
Desktop plugin adds a status-bar chip showing the share of work that stayed off the primary alias
(`% non-<primary>`) and the free share.

Also included: cache-aware compaction (defers soft-threshold compaction while the prompt cache is
warm, still compacts at the hard ceiling), a loop guard that blocks repeated identical failing tool
calls without ever downgrading your orchestrator model, and task-level escalation that only promotes
*failed delegated tasks* on retry, along the ordered `telemetry.escalation_ladder` you configure.

## Install

Hermes Agent plugin — drop this directory into `%HERMES_HOME%/plugins/orchestrate/` and enable it:

```yaml
plugins:
  enabled: [..., orchestrate]

delegation:
  backend: orchestrate
  backends:
    orchestrate:
      judge_alias: judge-a      # any alias in YOUR table
      failure_thresholds:       # consecutive test/build failures per CATEGORY
        local: 2
        supplemental: 2
        main: 2
```

Then create the aliases on the Config page (or in `aliases:`), and set each role's four-slot route in
the Routing box. Nothing else is required — in particular, no provider and no model id is assumed by
the plugin.

On Windows, `$HERMES_HOME` and `~/.hermes` are frequently **different** directories — resolve
`HERMES_HOME` from the environment. See [INTEGRATION.md](INTEGRATION.md) for the full install, the
host-revision preflight, and the smoke test.

## Tests

Standard library only, no network, no API keys:

```bash
python -m unittest discover -s tests -q     # 1121 tests
```

## Layout

| Path | Responsibility |
|---|---|
| `plugin.yaml` | Manifest: registered tools and 11 hooks |
| `__init__.py` | `register(ctx)` wiring |
| `settings.py` | Alias defaults, categories, billing classes, thinking vocabulary, role/aux chains, caps, per-category failure thresholds |
| `health.py` | TTL-cached HTTP health probe for an alias endpoint that declares `health_url` |
| `delegation.py` | Routing provider: live probe, offline reroute, category escalation, vision reroute |
| `vision_policy.py` | Config-only vision resolution: `auxiliary.vision` plus `supports_vision` aliases, fail-closed |
| `gates.py` | `judge_plan` / `judge_check` with fallback and the provider-egress guard |
| `gitstate.py` | Worktree fingerprint + index/worktree divergence check |
| `rules.py` | Turn context, risk detection, commit/push matchers |
| `runtime.py` | Lifecycle hooks, `orchestrate_lane`, `orchestrate_status`, `orchestrate_plan` |
| `store.py` | Atomic JSON state, budget counters, JSONL ledger |
| `telemetry/` | Ledger, loop guard, compaction, escalation, bridge |
| `desktop/`, `dashboard/` | Status-bar chip and its REST backend |

## License

MIT — see [LICENSE](LICENSE).
