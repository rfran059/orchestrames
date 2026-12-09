# orchestrames

An adaptive alias-table routing, gating and telemetry plugin for [Hermes Agent](https://hermes-agent.nousresearch.com/docs).

It splits model work across a table of aliases that **you** author — cheapest and most local first by
default — and only escalates when a task genuinely needs a bigger model. On top of that sits one
optional judge gate before commits and raw token telemetry, so you can see where the budget actually
goes.

Every alias named below is a **shipped default**, not a fixed set. Add, remove or retarget entries on
the Config page (or directly in `config.yaml`) and routing follows: nothing in the router is keyed to a
specific alias name except the capability rules it reads off the entries themselves.

## The shipped alias table

| Alias | Roles | Model Examples | What it is for |
|---|---|---|---|
| `qwen4` | `scout`, `worker`, `coder` | `qwen4-35b-a3b` (local Basalt) | **Fastest worker.** Read-only research, explicitly mapped edits, ordinary coding. Vision. Served by the local rig, one task at a time. |
| `swift` | picked explicitly as a worker (`alias: swift`) | `swift15-nvfp4-lamina` (local Basalt) | **Smarter, slower worker** on the same box. Shares the rig's single resident slot with `qwen4`. |
| `flint` | overflow only — not a role default | `recursive/flint-v1.1:free` | Equal-intelligence overflow for local work when Basalt is offline, full, or you need light parallelism. Text only. |
| `solar` | first offline route for `scout` / `worker` / `coder` | `upstage/solar-mini-4-5:free` | Same job as flint with double the window, so long sweeps need less compaction. Text only. |
| `beam` | `thinker`; offline route for `specialist` / `reviewer` | `reflection/beam-contributor:free` | **Reserved** for long-context synthesis, multi-file refactors, cross-module reasoning. Not a bigger box for cheap work. Text only. |
| `deepseek` | main session, `specialist`, `reviewer` | `deepseek/deepseek-v4.1-flash` | Hardest thinking the router can delegate, vision, adversarial review, escalations. Metered. |
| `sol` | — (single-shot judge, not a dispatch role) | `gpt-6.2-sol` | The judge alias the release gate calls by default. Plan billing, no monetary value. |

The **Model Examples** column shows what an alias of that shape points at today; it is not the
supported set. Any provider/model id your Hermes install can reach can fill the slot — see
[Every input is a slot you fill](#every-input-is-a-slot-you-fill).

**The shipped order runs low intelligence first.** The point is that cheap work stays cheap: `beam`
is not a bigger box for research, it is reserved for work the small models structurally cannot hold.

## How routing is configured now

- **Role chains, not fixed rungs.** Every dispatchable role (`scout`, `worker`, `coder`, `thinker`,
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
| **Provider** | `aliases[].provider` | `commandcode` | Required. `alias_add` refuses an empty provider (write `auto` to inherit the host default). |
| **Model id** | `aliases[].model` | `deepseek/deepseek-v4.1-flash` | Required. For a Basalt alias the id is checked against the endpoint's live `/v1/models`; an unverifiable id is saved **with a warning** rather than silently accepted. |
| **Billing class** | `aliases[].billing` | `request_cap` | Unset or empty reads as `unmetered`. An **unknown** class is treated as `metered`, never as free, so a typo cannot hide spend. |
| **Vision support** | `aliases[].supports_vision` | `true` | Unset falls back to the built-in list (`qwen4`, `swift`, `deepseek`); any other alias is treated as text-only. On Basalt the live endpoint is asked instead, unless you set `trust_supports_vision: true` to make the entry authoritative. |
| **Thinking effort** | `aliases[].reasoning_effort` | `high` | Unset means the provider's default. **Only honoured on providers with a declared level set** (local Basalt `qwen4`/`swift`, `commandcode`, `openai-codex`); elsewhere the host ignores the key and the control is not offered. A level outside that alias's set is refused. |
| **Role-chain position** | `role_chain.<role>` as `[primary, secondary, tertiary]` (max 3) | `coder: [qwen4, solar, deepseek]` | Absent, the role's chain is derived from `role_default_aliases` and `offline_role_aliases` — the legacy two hops. |
| **Aux-route assignment** | `aux_chain.<task>` as `[alias, ...]` | `compression: [beam]` | Absent, `auxiliary.<task>` is left exactly as the host has it (which may inherit the main provider). Tasks: `approval`, `compression`, `judge_sol` / `judge_fallback`, `vision`, `title_generation`. |
| **Per-alias caps** | `free_alias_monthly_cap.<alias>` + `free_alias_cap_period.<alias>` | `flint: 1000`, period `day` | No entry, or a cap of `0`, means no plugin-imposed cap — the provider quota is the only ceiling. An exhausted cap overflows to `free_alias_cap_overflow` (an alias name, or `refuse`). |
| **Judge alias** | `judge_alias` | `sol` | Unset resolves to the shipped default: the `sol` alias. Any alias in your table can serve as judge; it is called single-shot, never dispatched as a subagent. |

Also worth knowing while filling the table: `default_alias` (fallback when no role or alias is named),
`disabled_aliases` (a listed alias is never dispatched, charged or escalated into), and
`max_parallel_subagents` (how many children may be *assigned* — see
[Capacity](#capacity-assigned-is-not-the-same-as-running)).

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
for a task that just failed on the same hardware. The escalated ladder is configurable
(`telemetry.escalation_ladder`, default `qwen4 -> beam -> deepseek`).

Hosted free aliases (`flint`, `solar`, `beam`) are served off-box and may always run in parallel
with the local rig. Multiple hosted children plus `qwen4` is the intended shape: they are
equal-or-better intelligence peers and overflow capacity, not rungs above the local box.

#### Vision follows the alias, not the name

Flint, Solar and Beam are **text-only**; any task carrying images is routed to a vision-capable alias
(`qwen4`, `swift`, or `deepseek`). Vision is read from each alias's **own** model on the live
endpoint — not from whichever quant happens to be resident — and Basalt aliases are skipped when the
endpoint is down, so an image task lands on `deepseek` instead of failing.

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

`judge_plan` and `judge_check` are single-shot calls to **whichever alias `judge_alias` names** —
the shipped default is the `sol` alias, and the setting resolves through the alias table like any
other route. There is no requirement that the judge be Sol, and none that it be a Codex-OAuth model;
point it at any alias whose provider/model you trust for a verdict.

The judge never edits, runs tools, or runs as a subagent. A separate fallback route (`judge_fallback`)
answers when the configured judge is unavailable or its plan is rate limited. Every verdict reports
which alias actually ruled (`judge_alias` in the result), so a quota fallback is never dressed up as
the configured judge's verdict.

## The gate — read this before relying on it

The high lane has **exactly one gate, and it is a workflow control, not a security boundary.**

- `git commit` requires a fresh `judge_check` release verdict.
- `git push` requires that exact released commit SHA.
- `execute_code` / `python_repl` / `run_code` / `code_interpreter` are refused in the high lane.

`judge_plan(gate="plan")` is optional advisory review and blocks no edits.

**How it can be bypassed, by design:** it reads the `terminal` tool's command string. A commit
launched from a script, a Makefile, a `subprocess` call, or an editor's git integration never
reaches it. Shell is otherwise unrestricted. It is reliable against a cooperative agent making
honest mistakes — which is the actual failure mode worth defending against — and it is **not**
sandboxing.

Two gates were deliberately **removed** rather than shipped as theatre: a per-edit plan gate and a
read-only shell allowlist. Neither can be enforced soundly from a `pre_tool_call` hook, and a
prefix-matching allowlist cannot tell `git branch` from `git branch -D`. If you need real
enforcement, you need host-level git plumbing, not this plugin. There is a test that fails if the
docs start claiming otherwise.

> The old tool names `sol_plan` / `sol_check` remain as **deprecated forwarding aliases** for
> `judge_plan` / `judge_check`; new prompts and configs should use the judge names.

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
python -m unittest discover -s tests -q     # 902 tests
```

## Layout

| Path | Responsibility |
|---|---|
| `plugin.yaml` | Manifest: registered tools and 11 hooks |
| `__init__.py` | `register(ctx)` wiring |
| `settings.py` | Alias defaults, billing classes, thinking vocabulary, role/aux chains, caps |
| `health.py` | TTL-cached HTTP health probe for Basalt |
| `delegation.py` | Routing provider: live probe, offline reroute, escalation, vision reroute |
| `gates.py` | `judge_plan` / `judge_check` with budget and fallback |
| `gitstate.py` | Worktree fingerprint + index/worktree divergence check |
| `rules.py` | Turn context, risk detection, commit/push matchers |
| `runtime.py` | Lifecycle hooks, `orchestrate_lane`, `orchestrate_status` |
| `store.py` | Atomic JSON state, budgets, JSONL ledger |
| `telemetry/` | Ledger, loop guard, compaction, escalation, bridge |
| `desktop/`, `dashboard/` | Status-bar chip and its REST backend |

## License

MIT — see [LICENSE](LICENSE).
