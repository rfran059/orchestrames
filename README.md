# orchestrames

A 5-tier routing, gating and telemetry plugin for [Hermes Agent](https://hermes-agent.nousresearch.com/docs).

It splits model work across a ladder that starts cheap and local, and only escalates when a task
genuinely needs a bigger model — plus a single optional judge gate before commits, and raw token
telemetry so you can see where the budget actually goes.

```
local (Qwen-class, free)  ->  flint (small, 262k, free)  ->  beam (large, 1M, free)  ->  deepseek  ->  sol
```

## The ladder

| Tier | Roles | Model | Context | What it is for |
|---|---|---|---|---|
| **0** Local | `scout`, `worker` | Basalt-hosted GGUF | 65k × 8 lanes | Read-only research, explicitly mapped edits |
| **1** Free | `coder` (+ Basalt's work when Basalt is down) | `recursive/flint-v1.1:free` | 262,144 | Coding loops, tests, lint/build fixes, simple bugs |
| **2** Free | `thinker` | `reflection/beam-contributor:free` | 1,000,000 | **Reserved.** Long-context synthesis, multi-file refactors, cross-module reasoning |
| **3** Paid | main session, `specialist`, `reviewer` | `deepseek/deepseek-v4.1-flash` | 1,000,000 | Hard thinking, vision, adversarial review |
| **4** Judge | `sol_plan`, `sol_check` | `gpt-6.2-sol` | 1,050,000 | Single-shot plan and release verdicts |

**The ladder runs low intelligence first.** The whole point is that cheap work stays cheap. Beam is
not a bigger box for research — it is reserved for work the small models structurally cannot hold.
Flint and Beam are **text-only**; any task carrying images is rerouted to a vision-capable tier.

### Basalt goes offline — what happens

Basalt is probed live at `http://127.0.0.1:8081/v1/models` before every turn and before every local
dispatch. When it is down, Basalt's work does **not** escalate: by default `scout` and `worker`
reroute to **Flint**, the same intelligence class with 4× the context. Beam's task class is
unaffected. The map is configurable (`offline_role_tiers`) and `/orchestrate probe` always reports
the routes actually in force.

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
      offline_role_tiers:
        scout: flint
        worker: flint
        coder: flint
        thinker: beam

auxiliary:
  orchestrate_sol: { ... }
  orchestrate_fallback: { ... }
```

On Windows, `$HERMES_HOME` and `~/.hermes` are frequently **different** directories — resolve
`HERMES_HOME` from the environment. See [INTEGRATION.md](INTEGRATION.md) for the full install,
the host-specific provider/endpoint corrections, and the smoke test.

## Tests

Standard library only, no network, no API keys:

```bash
python -m unittest discover -s tests -q     # 52 tests
```

## Layout

| Path | Responsibility |
|---|---|
| `plugin.yaml` | Manifest: 4 tools, 11 hooks |
| `__init__.py` | `register(ctx)` wiring |
| `settings.py` | Tier defaults, model IDs, offline reroute map |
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
