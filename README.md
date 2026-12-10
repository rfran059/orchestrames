# orchestrames

An adaptive alias-table routing, gating and telemetry plugin for [Hermes Agent](https://hermes-agent.nousresearch.com/docs).

It splits model work across a table of aliases that **you** author — cheapest and most local first by
default — and only escalates when a task genuinely needs a bigger model. On top of that sits one
optional judge gate before commits and raw token telemetry, so you can see where the budget actually
goes.

Every alias named below is a **shipped default**, not a fixed set. Add, remove or retarget entries on
the Config page (or directly in `config.yaml`) and routing follows: nothing in the router is keyed to a
specific alias name except the capability rules it reads off the entries themselves.

Each entry also carries a **category** — `local`, `supplemental` or `main` — and that field, not a
model name and not a provider, is what the router escalates through.

## The shipped alias table

| Alias | Category | Roles | Model Examples | What it is for |
|---|---|---|---|---|
| `qwen4` | `local` | `scout`, `worker`, `coder` | `qwen4-35b-a3b` (local Basalt) | **Fastest worker.** Read-only research, explicitly mapped edits, ordinary coding. Vision. Served by the local rig, one task at a time. |
| `swift` | `local` | picked explicitly as a worker (`alias: swift`) | `swift15-nvfp4-lamina` (local Basalt) | **Smarter, slower worker** on the same box. Shares the rig's single resident slot with `qwen4`. |
| `flint` | `supplemental` | overflow only — not a role default | `recursive/flint-v1.1:free` | Equal-intelligence overflow for local work when Basalt is offline, full, or you need light parallelism. Text only. |
| `solar` | `supplemental` | first offline route for `scout` / `worker` / `coder` | `upstage/solar-mini-4-5:free` | Same job as flint with double the window, so long sweeps need less compaction. Text only. |
| `beam` | `supplemental` | `thinker`; offline route for `specialist` / `reviewer` | `reflection/beam-contributor:free` | **Reserved** for long-context synthesis, multi-file refactors, cross-module reasoning. Not a bigger box for cheap work. Text only. |
| `deepseek` | `main` | main session, `specialist`, `reviewer` | `deepseek/deepseek-v4.1-flash` | Hardest thinking the router can delegate, vision, adversarial review, escalations. Metered. |
| `sol` | `main`* | — (single-shot judge, not a dispatch role) | `gpt-6.2-sol` | The judge alias the release gate calls by default. Plan billing, no monetary value. |

\* The judge entry carries a category like every other row, but judging is not a rung: escalation
never reaches it, and a single-shot entry is refused by the subagent dispatcher outright.

The **Model Examples** column shows what an alias of that shape points at today; it is not the
supported set. Any provider/model id your Hermes install can reach can fill the slot — see
[Every input is a slot you fill](#every-input-is-a-slot-you-fill).

## Categories, not a vendor ladder

The ladder is three **categories**, in escalation order:

```
local  →  supplemental  →  main
```

- **A category is a designation on the entry**, not a detection. `aliases[].category` decides it, and
  `settings.is_local_alias()`/`category_of()` read that field. Any provider can be declared `local`:
  point an entry at a second box, a LAN server, or a hosted relay and it is the local rung, probed at
  its own `health_url` when it declares one. The Basalt provider check still exists, but only to decide which aliases share
  the one endpoint for model-id resolution and the health probe — never what "local" means.
- **Escalation walks category order, never a name.** `escalation_successor()` offers only LATER
  categories, filtered to aliases that can take the task (role, vision, single-shot). Once `main` is
  reached there is nowhere above it. The offline reroute and cap overflow walk that same upward order.
  A cooldown alternative may also take a same-rung or cheaper free peer first — a 429 is the moment not
  to start paying — but never a `local` alias, whose 429 means the rig rather than the request.
- **Within a category: cheapest capability first** — the smaller declared `context_length`, then the
  shipped table's order as a tie-break, then the name. YAML block order never decides routing; moving
  a block must not move a task.
- **An unclassified entry is `supplemental`**, never `main`: a new alias cannot silently become the
  paid primary. A name that reuses a shipped alias but points at a different provider does **not**
  inherit that alias's shipped category — a hosted `qwen4` is a different route, not the local rig.
- **Each category has its own failure threshold.** `failure_thresholds` is a mapping,
  `{local: N, supplemental: N, main: N}`, default `2` each and accepted in the range 1–20; `0` is
  refused because it would quietly switch the escalation off. The two old keys —
  `escalation.local_fail_threshold` and `escalation.deepseek_fail_threshold` — are still read and
  folded onto `local` and `main`, and `settings.local_fail_threshold` /
  `settings.deepseek_fail_threshold` survive only as compatibility properties over the per-category
  numbers. Nothing is keyed to a vendor: pointing `main` at a different paid model does not change
  when it trips.

**The shipped categories run cheap first.** The point is that cheap work stays cheap: `beam` is not a
bigger box for research, it is reserved for work the small models structurally cannot hold.

## How routing is configured now

- **Role chains.** Every dispatchable role (`scout`, `worker`, `coder`, `thinker`,
  `specialist`, `reviewer`) has a chain of one to three hops — primary, secondary, tertiary. A role
  with no stored chain derives `[role_default_aliases[role], offline_role_aliases[role]]`, which is the
  old two-hop behaviour. A third hop is a real route, not a note: the offline fallback walks the chain's
  second and third entries in order.
- **Auxiliary routes are chosen by alias name too.** Approval, compression, the judge (primary plus
  fallback), vision and title generation each name an alias; the first enabled hop is resolved onto the
  host's `auxiliary.<task>` provider/model pair. Their chains fall back to the next alias when a hop is
  disabled or cooling.
- **Thinking effort is per alias.** Where the provider supports it, an alias entry carries its own
  `reasoning_effort`; the router copies it onto the delegation route, and the host validates it against
  that provider's real vocabulary. An unsupported level is refused, not silently coerced.
- **Caps are per alias.** `free_alias_monthly_cap` plus `free_alias_cap_period` give each capped alias
  its own window (the shipped defaults are per day, not per month); `0` or an absent entry means the
  plugin imposes no cap.

## Every input is a slot you fill

This is the template. Each row is an input the router reads, an example value, and what happens when
you leave it unset — not a list of the values that exist.

| Input | Where it lives | Example value | If you leave it unset |
|---|---|---|---|
| **Alias name** | `aliases[].name` | `fast-local` | Required. An entry with no name is skipped, and `alias_add` refuses an empty name. |
| **Category** | `aliases[].category` | `supplemental` | Unset inherits the shipped category of a shipped NAME — but only while the entry still names the shipped provider; anything else unclassified lands in `supplemental`, never `main`. An unknown value is refused on write rather than coerced to a rung. |
| **Provider** | `aliases[].provider` | `commandcode` | Required. `alias_add` refuses an empty provider (write `auto` to inherit the host default). |
| **Model id** | `aliases[].model` | `deepseek/deepseek-v4.1-flash` | Required. For a Basalt alias the id is checked against the endpoint's live `/v1/models`; an unverifiable id is saved **with a warning** rather than silently accepted. |
| **Billing class** | `aliases[].billing` | `request_cap` | Unset or empty reads as `unmetered`. An **unknown** class is treated as `metered`, never as free, so a typo cannot hide spend. |
| **Vision support** | `aliases[].supports_vision` | `true` | Unset falls back to the built-in list (`qwen4`, `swift`, `deepseek`); any other alias is treated as text-only. On Basalt the live endpoint is asked instead, unless you set `trust_supports_vision: true` to make the entry authoritative. |
| **Thinking effort** | `aliases[].reasoning_effort` | `high` | Unset means the provider's default. **Only honoured on providers with a declared level set** (local Basalt `qwen4`/`swift`, `commandcode`, `openai-codex`); elsewhere the host ignores the key and the control is not offered. A level outside that alias's set is refused. |
| **Role-chain position** | `role_chain.<role>` as `[primary, secondary, tertiary]` (max 3) | `coder: [qwen4, solar, deepseek]` | Absent, the role's chain is derived from `role_default_aliases` and `offline_role_aliases` — the legacy two hops. |
| **Aux-route assignment** | `aux_chain.<task>` as `[alias, ...]` | `compression: [beam]` | Absent, `auxiliary.<task>` is left exactly as the host has it (which may inherit the main provider). Tasks: `approval`, `compression`, `judge_sol` / `judge_fallback`, `vision`, `title_generation`. |
| **Per-alias caps** | `free_alias_monthly_cap.<alias>` + `free_alias_cap_period.<alias>` | `flint: 1000`, period `day` | No entry, or a cap of `0`, means no plugin-imposed cap — the provider quota is the only ceiling. An exhausted cap overflows to `free_alias_cap_overflow` (an alias name, or `refuse`). |
| **Per-category failure threshold** | `failure_thresholds.<category>` | `local: 3` | Unset uses `2` for each of the three categories; the accepted range is 1–20 and `0` is refused. The pre-category keys (`escalation.local_fail_threshold`, `escalation.deepseek_fail_threshold`) are folded onto `local` and `main`. |
| **Judge alias** | `judge_alias` | `sol` | Unset resolves to the shipped default: the `sol` entry. Any alias in your table can serve as judge; it is called single-shot, never dispatched as a subagent. |

Also worth knowing while filling the table: `default_alias` (fallback when no role or alias is named),
`disabled_aliases` (a listed alias is never dispatched, charged or escalated into), and
`max_parallel_subagents` (how many children may be *assigned* — see
[Capacity](#capacity-assigned-is-not-the-same-as-running)).

### The shipped table is a seed

The shipped entries are defaults, not a privileged layer. The Config page and the writer share ONE
definition of which aliases exist (`_alias_table`, built from the same entry in `settings.py`), so an
alias the page shows can never be refused by a validator as unknown. A shipped entry the file does not
declare is offered as a **seed**: the first write that targets it materialises a real entry into
`config.yaml`, and from then on the file is the only truth. That is what makes the single-shot judge —
which is not a dispatch row and so is usually absent from the file — editable like any other alias, and
it is why renaming, repointing, recategorising or deleting any shipped alias sticks. A judge you have
deleted and replaced is not re-seeded: the seed only fills a table that has no judge of its own.

### The shipped defaults, and why they are shaped that way

#### Local first — and one resident pack at a time

**The Basalt rig holds one model pack resident at a time.** `qwen4` and `swift` are therefore
alternatives, not additive, and dispatch must not alternate them in one batch: each switch is a
~20-25s reload of the whole engine, and a second simultaneous call to whichever is resident queues
behind that single slot rather than running in parallel.

A request for the non-resident model **does swap it in** — re-measured on this host, `swift ->
qwen4 -> swift` all returned `HTTP 200` at 24.8s / 19.9s / 24.5s. What makes it dangerous is that a
switch **reconfigures the engine from the profile it loads**: asking for a retired low-context profile
re-provisions it, after which a 262k profile refuses with `"the KV pool has no room"` until something
asks for it again.

Escalation therefore steps *over* the sibling: retrying a failed `qwen4` task on `swift` pays a reload
for a task that just failed on the same hardware. The successor is chosen by **category order** — the
next alias that can take the task in `supplemental`, then `main` — never by a model name, so with the
shipped table a failed local task climbs to a supplemental alias and then to `deepseek`. A `local`
alias is never a destination: it shares the residency/availability fact that just failed.

The retry order for *failed delegated tasks* is a separate, explicitly configured alias list
(`telemetry.escalation_ladder`, default `qwen4 -> beam -> deepseek`); the offline reroute, cap overflow
and cooldown paths all walk the categories instead.

Hosted free aliases (`flint`, `solar`, `beam`) are served off-box and may always run in parallel
with the local rig. Multiple hosted children plus `qwen4` is the intended shape: they are
equal-or-better intelligence peers and overflow capacity, not rungs above the local box.

#### Vision follows the alias, not the name

Flint, Solar and Beam are **text-only**; any task carrying images is routed to a vision-capable alias
(`qwen4`, `swift`, or `deepseek`). Vision is read from each alias's **own** model on the live
endpoint — not from whichever quant happens to be resident — and Basalt aliases are skipped when the
endpoint is down, so an image task lands on `deepseek` instead of failing.

**Vision may only use models declared in config.** There are exactly two sources: the host's
`auxiliary.vision` provider/model, and every alias in the table whose entry declares
`supports_vision: true` (disabled aliases excluded). Nothing builds a model id from a provider name,
a catalogue, or a response body, and nothing probes a provider to discover one. Use
`vision_analyze` — which calls `auxiliary.vision` — and if that fails, report the error. When no
declared candidate is usable the call fails closed and names every configured candidate and the key to
set, instead of improvising a model id.

#### Basalt goes offline — what happens

Basalt is probed live at `http://127.0.0.1:8081/v1/models` before every turn and before every local
dispatch. When it is down, Basalt's work does **not** escalate: by default `scout` / `worker` / `coder`
reroute to **`solar`** (the same free class with a wider window), with `flint` as the next fallback if
solar is unavailable; `specialist` and `reviewer` drop to `beam` rather than to the weakest free
alias, and `thinker` is already on `beam`.
The map is configurable (`offline_role_aliases` / `role_chain`) and `/orchestrate probe` always reports
the routes actually in force.

#### Capacity: assigned is not the same as running

`max_parallel_subagents` is how many children may be **assigned** concurrently; each local alias has
far fewer engine **slots**. The default is **8** assigned against a local ceiling of **1**: extra
children queue rather than fail, and beyond that the router overflows to the hosted free aliases or
`deepseek`. Claiming more slots than the engine has returns `the KV pool has no room` — the Config tab
states both numbers so the ceiling is never guessed at.

### Five billing classes

A single "paid" flag was wrong in both directions: it reported plan usage as if it were spend, and it
under-reported metered usage as if it were free. Every alias declares one of five:

| Class | Example aliases | What it consumes |
|---|---|---|
| **unmetered** | `qwen4`, `swift` | Nothing. No provider allowance of any kind — the only limits are physical: one engine slot and the reload cost. |
| **request_cap** | `flint`, `beam` | No money, but a fixed number of **requests** per window (1000/day by default). The cap counts requests, not tasks: a chatty child that greps and reads for 100 turns spends 100. |
| **usage_cap** | `solar` | A **token/volume** allowance, metered by the provider; a few enormous prompts can exhaust what a hundred small ones would not. |
| **metered** | `deepseek` | **Money** against a monthly API allowance, plus weekly and 5-hour windows. |
| **plan** | `sol` | A subscription entitlement with weekly and 5-hour caps and **no monetary value**. |

Unknown or absent values never report themselves as free — see the template above.

The provider resets its monthly allowance on the **4th** of the month, not the 1st, so usage is
counted per billing cycle rather than per calendar month.

**Command Code has no usage endpoint.** Spend is COMPUTED from the raw token ledger at the published
rate card, peak-aware:

- Peak is `01:00–04:00` and `06:00–10:00` UTC, **Monday to Friday only**, at exactly 2x. The other 17
  hours and the entire weekend are off-peak. Every advertised rate is the off-peak rate.
- A GOAT/MOAT member pays 40% of list (60% off), applied before the peak multiplier.

Both the member figure and the equivalent list-rate figure are reported, because they answer
different questions and differ by ~2.5x. The figure covers work routed through Hermes only — CLI use
elsewhere is invisible to it, so the provider's Usage page will read higher.

**Codex allowance IS readable** and is read live through Hermes' own usage API
(`agent.account_usage.fetch_account_usage`), so the panel and `/usage` cannot disagree.

### The judge

Judging is done with `judge_plan` and `judge_check`. Both are single-shot calls to **whichever alias
`judge_alias` names** — the shipped default is the `sol` entry, and the setting resolves through the
alias table like any other route. `sol_plan` / `sol_check` still work as deprecated forwarding aliases
for the two judge tools.

The judge is swappable, and it is the role that is special, never the name:

- **Point `judge_alias` at any alias in your table.** A local Basalt model, another provider, a renamed
  entry — nothing requires Sol, and nothing requires a Codex-OAuth model. Point it at something whose
  provider/model you trust for a verdict.
- **Rename or replace the entry.** Renaming the shipped judge entry (or adding `my-judge` and pointing
  `judge_alias` at it) then deleting `sol` is a supported path; the seed does not come back. A typo
  raises an error naming the alias and every alias that exists, rather than silently judging with a
  different model.
- **Judging never goes through the subagent spawner.** `judge_plan`/`judge_check` call the configured
  judge directly, through the host's LLM handle, and never call `route_task`. The dispatch guard is
  keyed to the entry's own capability, not to `judge_alias`: an entry that declares itself single-shot
  (or is served by the judge's Codex-OAuth route) is refused as a child. A judge you point at an
  ordinary dispatchable alias stays dispatchable for ordinary work — it is simply also the judge.

The judge never edits or runs tools. A separate fallback route (`judge_fallback`) answers when the
configured judge is unavailable or its plan is rate limited. Every verdict reports which alias actually
ruled (`judge_alias` in the result), so a quota fallback is never dressed up as the configured judge's
verdict.

## The gate — read this before relying on it

The high lane has **exactly one gate, and it is a workflow control, not a security boundary.**

- `git commit` requires a fresh `judge_check` release verdict.
- `git push` requires that exact released commit SHA.
- `execute_code` / `python_repl` / `run_code` / `code_interpreter` are refused in the high lane.

`judge_plan(gate="plan")` is optional advisory review and blocks no edits.

**How it can be bypassed, by design:** it reads the `terminal` tool's command string. A commit
launched from a script, a Makefile, a `subprocess` call, or an editor's git integration never
reaches it. Shell is otherwise unrestricted by the gate. It is reliable against a cooperative agent
making honest mistakes — which is the actual failure mode worth defending against — and it is **not**
sandboxing.

Two gates were deliberately **removed** rather than shipped as theatre: a per-edit plan gate and a
read-only shell allowlist. Neither can be enforced soundly from a `pre_tool_call` hook, and a
prefix-matching allowlist cannot tell `git branch` from `git branch -D`. If you need real
enforcement, you need host-level git plumbing, not this plugin. There is a test that fails if the
docs start claiming otherwise.

> The old tool names `sol_plan` / `sol_check` remain as **deprecated forwarding aliases** for
> `judge_plan` / `judge_check`; new prompts and configs should use the judge names.

## Subagents: shell is opt-in (host behaviour, expected not observed)

A delegated child is **expected to get no `terminal` and no `execute_code`** unless its task declares
`allow_shell: true`. That is the host's documented default (`false`), and only a host revision
that declares per-task `allow_shell` at all behaves that way: the shell toolsets are removed
from the child's enabled list and added to its disabled list, and shell-equivalent tools with harmless
siblings (`process_manage`, `browser_exec`, `computer_use`) are dropped by name. **This is expected
behaviour, not an observation of a running child here.** Which names are in scope and which are only
declared is stated in [`INTEGRATION.md` §5.1](INTEGRATION.md#51-the-two-names-in-scope-and-the-names-this-section-only-declares)
— the expected protection covers `terminal` and `execute_code`, the siblings are declared only, and the
document says plainly that the EFFECTIVE observation and the CONTROL PAIR were never run and remain
unverified. The default exists because
subagents once hit a `vision_analyze` failure, opened `execute_code`, read keys out of `auth.json` /
`.env` and POSTed raw HTTP straight to provider endpoints — six models the operator never configured,
invisible to and unbilled by the router. A denied call is expected to fail with an error naming
`allow_shell` — confirm that on your host with the control pair in §5.2 C — so
a child that genuinely needs a command asks for a re-dispatch with `allow_shell: true` instead of
improvising around the refusal.

The plugin's **egress guard** is the secondary tripwire, not the fix. On every code/shell tool call it
reads the command or code string and refuses one that references a credential file
(`auth.json`, `.env`; templates such as `.env.example` are exempt) or that names a known/configured
model-provider host. The refusal names the configured vision models, because the incident it answers
started with a broken vision route. It is **command-string scoped** — a helper script already on disk,
base64, or an indirect URL gets past it — so treat it as a deterrent and an early warning, never as a
sandbox. It runs before the mode and lane checks, so it applies even with orchestrate mode off. The
durable control is host-level credential isolation: do not mount `auth.json`/`.env` into a child, and
allow egress only to the model router.

Whether the denial exists at all is a property of the installed host, not of this plugin — nothing in
this repository implements it. [`INTEGRATION.md` §5](INTEGRATION.md#5-host-revision-dependency-allow_shell)
carries the non-destructive preflight that says which host you have, and what protects a child if it does
not.

## Telemetry

`/tokens` and `/orchestrate tokens 24h` give a Markdown token-spread table with cache hit rate.
Counters only — never prompts or tool payloads — persisted to a size-rotated `telemetry.jsonl`.
The Desktop plugin adds a status-bar chip showing the share of work that stayed off the primary
alias (`% non-<primary>`, primary defaults to the Sol alias in the shipped config) and `% local/free`.

Also included: cache-aware compaction (defers soft-threshold compaction while the prompt cache is
warm), a loop guard that blocks repeated identical failing tool calls without ever downgrading your
orchestrator model, and task-level escalation that only promotes *failed delegated tasks* on retry.

## Install

Hermes Agent plugin — drop this directory into `%HERMES_HOME%/plugins/orchestrate/` and enable it:

```yaml
plugins:
  enabled: [..., orchestrate]

delegation:
  backend: orchestrate
  backends:
    orchestrate:
      judge_alias: sol          # alias that serves judge_plan / judge_check
      failure_thresholds:       # consecutive test/build failures per CATEGORY
        local: 2
        supplemental: 2
        main: 2
      offline_role_aliases:
        scout: solar
        worker: solar
        coder: solar
        thinker: beam

auxiliary:
  judge_sol: { ... }        # primary judge route (the Sol alias in the shipped default)
  judge_fallback: { ... }   # judge used when the configured judge is unavailable
  compression: { ... }      # runs on every long turn
```

On Windows, `$HERMES_HOME` and `~/.hermes` are frequently **different** directories — resolve
`HERMES_HOME` from the environment. See [INTEGRATION.md](INTEGRATION.md) for the full install,
the host-specific provider/endpoint corrections, and the smoke test.

## Tests

Standard library only, no network, no API keys:

```bash
python -m unittest discover -s tests -q     # 1019 tests
```

## Layout

| Path | Responsibility |
|---|---|
| `plugin.yaml` | Manifest: registered tools and 11 hooks |
| `__init__.py` | `register(ctx)` wiring |
| `settings.py` | Alias defaults and their categories, billing classes, thinking vocabulary, role/aux chains, caps, per-category failure thresholds |
| `health.py` | TTL-cached HTTP health probe for Basalt |
| `delegation.py` | Routing provider: live probe, offline reroute, category escalation, vision reroute |
| `vision_policy.py` | Config-only vision resolution: `auxiliary.vision` plus `supports_vision` aliases, fail-closed |
| `gates.py` | `judge_plan` / `judge_check` with budget, fallback, and the provider-egress guard |
| `gitstate.py` | Worktree fingerprint + index/worktree divergence check |
| `rules.py` | Turn context, risk detection, commit/push matchers |
| `runtime.py` | Lifecycle hooks, `orchestrate_lane`, `orchestrate_status` |
| `store.py` | Atomic JSON state, budgets, JSONL ledger |
| `telemetry/` | Ledger, loop guard, compaction, escalation, bridge |
| `desktop/`, `dashboard/` | Status-bar chip and its REST backend |

## License

MIT — see [LICENSE](LICENSE).
