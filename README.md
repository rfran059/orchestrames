# orchestrames

A 7-alias routing, gating and telemetry plugin for [Hermes Agent](https://hermes-agent.nousresearch.com/docs).

It splits model work across a ladder that starts cheap and local, and only escalates when a task
genuinely needs a bigger model — plus a single optional judge gate before commits, and raw token
telemetry so you can see where the budget actually goes.

```
local (Qwen-class, free)  ->  flint (small, 262k, free)  ->  beam (large, 1M, free)  ->  deepseek  ->  sol
```

## The ladder

| Alias | Roles | Model | Context | What it is for |
|---|---|---|---|---|
| **0** Local | `scout`, `worker`, `coder` | `qwen4-35b-a3b-256k` (Qwen4) | 262,144 × **1 slot** | **Fastest worker.** Outpaces Swift, but ONE task at a time. Vision. Free. |
| **0b** Local | — (choose `alias: swift`) | `swift15-nvfp4-lamina-256k` (Swift 1.5) | 262,144 × **1 slot** | **Smarter worker.** Better quality, slower. ONE task at a time. Beam is its fallback. |
| **1** Free | `scout`/`worker`/`coder` when Basalt is offline or full | `recursive/flint-v1.1:free` | 262,144 | The local model's **overflow**, not a specialty |
| **2** Free | `thinker` | `reflection/beam-contributor:free` | 1,000,000 | **Reserved.** Long-context synthesis, multi-file refactors, cross-module reasoning |
| **3** Metered | main session, `specialist`, `reviewer` | `deepseek/deepseek-v4.1-flash` | 1,000,000 | Hard thinking, vision, adversarial review. **Real money.** |
| **4** Plan | `sol_plan`, `sol_check` | `gpt-6.2-sol` | 1,050,000 | Single-shot plan and release verdicts. **Plan allowance, no monetary value.** |

**The ladder runs low intelligence first.** The whole point is that cheap work stays cheap. Beam is
not a bigger box for research — it is reserved for work the small models structurally cannot hold.

### qwen4 OR swift — one resident at a time

**Basalt holds one model pack resident at a time.** These two aliases are therefore alternatives, not
additive, and **each runs ONE task at a time** — the concurrent local ceiling is **1**. Dispatch must
not alternate them in one batch: each switch is a ~20-25s reload, and a second simultaneous call to
whichever is resident queues behind that single slot rather than running in parallel.

A request for the non-resident model **does swap it in** — re-measured on this host, `swift ->
qwen4 -> swift` all returned `HTTP 200` at 24.8s / 19.9s / 24.5s. What makes it dangerous is not
that it fails but that it **reconfigures the engine from the profile it loads**: asking for the
retired `swift15-iq3_xxs-np8-65k` re-provisions it to **8 slots x 65k**, after which the 1-slot
262k profiles 500 with `"the KV pool has no room"` until a request for one of them swaps it back.
That is why the retired aliases are banned and why dispatch must not alternate qwen4/swift: every
switch is a ~20-25s reload of the whole engine.

Escalation still steps *over* the sibling — retrying a failed qwen4 task on swift pays a reload for
a task that just failed on the same hardware.

**Flint and Beam are different providers and may always run in parallel.** Multiple flint + qwen4
children is the intended shape: flint is qwen4's equivalent-intelligence peer, not a rung above it.
Beam plays the same role for swift.

**Flint is the local model's overflow, not a specialist alias.** It is the same intelligence class as
Qwen4 and carries the *same work* — research, mapped edits, ordinary coding — whenever Basalt is
offline or full. `qwen4` and `swift` are the same physical box, so escalation steps over
`swift` rather than retrying a failed local task on the other local model.

Flint and Beam are **text-only**; any task carrying images is routed to a vision-capable alias
(`qwen4`, `swift`, or `deepseek`). Vision is read from each alias's **own** model on the live
endpoint — not from whichever quant happens to be resident — and Basalt aliases are skipped when the
endpoint is down, so an image task lands on `deepseek` instead of failing.

### Basalt goes offline — what happens

Basalt is probed live at `http://127.0.0.1:8081/v1/models` before every turn and before every local
dispatch. When it is down, Basalt's work does **not** escalate: by default `scout` and `worker`
reroute to **Flint**, the same intelligence class and the same 262,144 context. Beam's task class is
unaffected. The map is configurable (`offline_role_aliases`) and `/orchestrate probe` always reports
the routes actually in force.

### Three billing classes, not two

A single "paid" flag was wrong in both directions: it reported plan usage as if it were spend, and it
under-reported metered usage as if it were free. Every alias declares one of:

| Class | Aliases | What it consumes |
|---|---|---|
| **free** | `qwen4`, `swift`, `flint`, `beam` | Nothing. No allowance of any kind. |
| **metered** | `deepseek` (Command Code) | **Money** against a monthly API allowance, plus weekly and 5-hour windows. |
| **plan** | `sol` (Codex Plus) | A subscription entitlement with weekly and 5-hour caps and **no monetary value**. |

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

### Capacity: assigned is not the same as running

`max_parallel_subagents` is how many children may be **assigned** concurrently; each local alias has
far fewer engine **slots**. The default is **8** assigned against a local ceiling of **1**:
extra children queue rather than fail, and beyond that the router overflows to `flint`, `beam` or
`deepseek`. Claiming more slots than the engine has returns `the KV pool has no room` — the Config
tab states both numbers so the ceiling is never guessed at.

## The gate — read this before relying on it

The high lane has **exactly one gate, and it is a workflow control, not a security boundary.**

- `git commit` requires a fresh `sol_check` release verdict.
- `git push` requires that exact released commit SHA.
- `execute_code` / `python_repl` / `run_code` / `code_interpreter` are refused in the high lane.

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

## Telemetry

`/tokens` and `/orchestrate tokens 24h` give a Markdown token-spread table with cache hit rate.
Counters only — never prompts or tool payloads — persisted to a size-rotated `telemetry.jsonl`.
The Desktop plugin adds a status-bar chip showing `% non-Sol` and `% local/free`.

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
      offline_role_aliases:
        scout: flint
        worker: flint
        coder: flint
        thinker: beam

auxiliary:
  judge_sol: { ... }        # Sol judge (release gate)
  judge_fallback: { ... }   # judge used when Sol is unavailable
  compression: { ... }      # runs on every long turn
```

On Windows, `$HERMES_HOME` and `~/.hermes` are frequently **different** directories — resolve
`HERMES_HOME` from the environment. See [INTEGRATION.md](INTEGRATION.md) for the full install,
the host-specific provider/endpoint corrections, and the smoke test.

## Tests

Standard library only, no network, no API keys:

```bash
python -m unittest discover -s tests -q     # 579 tests
```

## Layout

| Path | Responsibility |
|---|---|
| `plugin.yaml` | Manifest: 4 tools, 11 hooks |
| `__init__.py` | `register(ctx)` wiring |
| `settings.py` | Alias defaults, model IDs, offline reroute map |
| `health.py` | TTL-cached HTTP health probe for Basalt |
| `delegation.py` | Routing provider: live probe, offline reroute, escalation, vision reroute |
| `gates.py` | `sol_plan` / `sol_check` with budget and fallback |
| `gitstate.py` | Worktree fingerprint + index/worktree divergence check |
| `rules.py` | Turn context, risk detection, commit/push matchers |
| `runtime.py` | Lifecycle hooks, `orchestrate_lane`, `orchestrate_status` |
| `store.py` | Atomic JSON state, budgets, JSONL ledger |
| `telemetry/` | Ledger, loop guard, compaction, escalation, bridge |
| `desktop/`, `dashboard/` | Status-bar chip and its REST backend |

## License

MIT — see [LICENSE](LICENSE).
