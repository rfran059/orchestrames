# orchestrate: Integration Guide (Alias Routing + Gates + Telemetry & Desktop Chip)

This document is for whoever installs and verifies the plugin in Hermes Agent (Windows / Linux / macOS).

## 1. Aliases, role chains and thinking effort

The alias table is **operator-authored**: add, remove or retarget entries on the Config page or in
`config.yaml`, and routing follows. The rows below are the shipped defaults, not a fixed ladder.

| Alias | Role (`agent_role`) | Model Examples | Behaviour |
|---|---|---|---|
| **`qwen4`** | `scout`, `worker`, `coder` | `qwen4-35b-a3b` (local Basalt) | Read-only research, explicitly mapped edits, ordinary coding. Vision. Served by the rig, one task at a time. `swift15-nvfp4-lamina` is the same box and an alternative worker (smarter, slower); the rig keeps ONE profile resident. Auto-probed at `http://127.0.0.1:8081/v1/models`. `channels` must equal the engine's `max-running`. |
| **`swift`** | picked explicitly as a worker (`alias: swift`) | `swift15-nvfp4-lamina` (local Basalt) | Same box, better quality, slower. One task at a time; shares the resident slot with `qwen4`. |
| **`flint`** | overflow only — not a role default | `recursive/flint-v1.1:free` | Equal-intelligence overflow for local work when Basalt is offline, full, or under light parallelism. Capped by request count. **Text only.** |
| **`solar`** | first offline route for `scout` / `worker` / `coder` | `upstage/solar-mini-4-5:free` | Same class as flint with a wider window, so long research sweeps compact less. **Text only.** |
| **`beam`** | `thinker`; offline route for `specialist` / `reviewer` | `reflection/beam-contributor:free` | **Reserved** for long-context synthesis, multi-file refactors, cross-module reasoning. Not a bigger box for cheap work. **Text only.** |
| **`deepseek`** | Main session + `specialist`, `reviewer` | `deepseek/deepseek-v4.1-flash` | Orchestrator, hardest delegable thinking, vision/UI, escalations, adversarial review. Metered. |
| **`sol`** | — (judge, not a dispatch role) | `gpt-6.2-sol` | The shipped default judge for `judge_plan` / `judge_check`. Plan billing. |

Roles are **chains**, not single aliases: each of `scout`, `worker`, `coder`, `thinker`, `specialist`,
`reviewer` walks `role_chain.<role>` (up to three hops, primary → secondary → tertiary). With no stored
chain the router derives `[role_default_aliases[role], offline_role_aliases[role]]`, so an older config
behaves exactly as before. Auxiliary work — approval, compression, the judge (primary + fallback),
vision and title generation — is likewise assigned by **alias name** (`aux_chain.<task>`), with the
first enabled hop written onto `auxiliary.<task>.{provider, model}`.

**Thinking effort is per alias, not global.** An alias entry may carry `reasoning_effort`; the router
copies it onto the delegation route and the host validates it against the provider's real vocabulary.
It is honoured for local Basalt (`qwen4`, `swift`), `commandcode` and `openai-codex`; for any other
provider the key is ignored and no control is offered. A level outside that alias's set is **refused**,
never coerced. Leaving it unset means the provider's default.

Flint, Solar and Beam accept **no image input**; a task carrying images must set
`vision_required: true` and is rerouted to `deepseek` (or a local Basalt alias).

Parallel subagents are capped at **8** (`delegation.max_concurrent_children: 8` and
`max_parallel_subagents: 8`) whether Basalt is online or offline; `max_parallel_subagents` is how many
children are *assigned*, not how many the local engine can run at once.

## 2. What the plugin includes

1. **Raw Token & Cache Telemetry Ledger (`telemetry/ledger.py`)**: Tracks `in_new`, `cache_read`, `cache_write`, `out`, `reasoning`, subagent task pass rates, the share of work off the primary alias, and `% local/free` across Session and rolling 24h windows. Persists counters-only (never prompts or tool payloads) to size-rotated `telemetry.jsonl`.
2. **Cache-Aware Compaction (`telemetry/compaction.py`)**: Registers `ContextEngine` `orchestrate_cache_aware` wrapping Hermes's built-in `ContextCompressor`. Defers soft-threshold compaction (`0.72`) while the prompt cache is warm (`< 300s`), while still compacting immediately at the hard ceiling (`0.88`) or once TTL cools.
3. **Quality-Preserving Loop Guard (`telemetry/loop_guard.py`)**: Blocks repeated identical failing tool calls (`3x`) and `A -> B -> A -> B` failing oscillations without ever downgrading the orchestrator model.
4. **Task-Level-Only Escalation (`telemetry/escalation.py`)**: Wired directly into `OrchestrateDelegationProvider.route_task()`. Only failed delegated tasks are promoted on retry, along the configurable `telemetry.escalation_ladder` (default `qwen4 -> beam -> deepseek`). Flint and solar are not rungs — they are equal-intelligence alternatives, so a failure climbs provider-side. A failed task never escalates into the judge.
5. **CLI & Desktop Observability (`telemetry/commands.py`, `telemetry/bridge.py`, `desktop/plugin.js`)**: Adds `/tokens [session|24h|reset]` and `/orchestrate tokens`, REST routes (`GET /api/plugins/orchestrate/telemetry`, `POST /api/plugins/orchestrate/reset`), throttled live `telemetry.updated` broadcasts, and a zero-build ESM Desktop status-bar chip.

## 3. File Inventory

| File | Responsibility |
|---|---|
| `plugin.yaml` | Manifest declaring exact `provides_tools` and `provides_hooks` (11) |
| `__init__.py` | `register(ctx)` wiring delegation, telemetry, compaction, health monitor, aux tasks, tools, hooks, `/orchestrate`, `/tokens`, skill |
| `settings.py` | Alias defaults, billing classes, thinking vocabulary, role/aux chains, per-alias caps, offline reroute |
| `health.py` | Fast, thread-safe, TTL-cached HTTP health probe for Basalt |
| `schemas.py` | Tool schemas and structured JSON verdict schemas |
| `delegation.py` | `OrchestrateDelegationProvider` (live Basalt probe, offline auto-reroute, task-level escalation, refuses to dispatch a single-shot judge alias) |
| `gates.py` | Single-shot `judge_plan` and `judge_check` on the configured judge alias, with the judge budget and fallback route |
| `gitstate.py` | Windows-safe UTF-8 git diff collector; SHA-256 fingerprint over HEAD vs the working tree (staging-order independent) plus every untracked file's full content; and `staged_index_problem`, which refuses a commit whose index differs from the reviewed worktree |
| `rules.py` | Turn context builder (live Basalt ONLINE/OFFLINE state), high-risk regexes, Windows `git.exe` matchers |
| `runtime.py` | Core lifecycle hooks + `orchestrate_lane` & `orchestrate_status` (includes telemetry summary) |
| `store.py` | Thread-safe, Windows-safe atomic JSON state, judge budget, alias dispatch counts, JSONL ledger |
| `commands.py` | `/orchestrate` slash command handler (including `tokens`, `probe`, `status`, `budget`, `ledger`) |
| `telemetry/*` | `config.py`, `ledger.py`, `loop_guard.py`, `compaction.py`, `escalation.py`, `bridge.py`, `commands.py`, `__init__.py` |
| `desktop/plugin.js` | Zero-build ESM status-bar chip + hover/click popover for Hermes Desktop |
| `dashboard/manifest.json` + `dashboard/plugin_api.py` | The REST backend the chip actually talks to (`/api/plugins/orchestrate/{telemetry,reset}`); `PluginContext` has no `register_routes`, so this file — not `bridge.register_routes` — is what mounts on this host |
| `skills/orchestrate/SKILL.md` | Agent playbook for the adaptive alias table + guardrails |
| `config.example.yaml` | Ready-to-merge Windows Hermes config (illustrative — the alias table is yours to edit) |
| `tests/` | Offline unit test suite covering the routing, gate and telemetry features (stdlib only) |

## 4. Install Steps

Verified layout (this describes the reference install — adapt the paths to your `HERMES_HOME`):

- Plugin: `%HERMES_HOME%\plugins\orchestrate\` — resolve `HERMES_HOME` from the environment,
  and note that on Windows `$HERMES_HOME` and `~\.hermes` are often *different* directories.
- Desktop chip: `%HERMES_HOME%\desktop-plugins\orchestrate\plugin.js`. Electron re-materializes this
  folder from `plugins/orchestrate/desktop/` on every boot and always writes a
  `.hermes-package.json` marker; a marker'd desktop half ships **disabled by design**
  (`contrib/runtime-loader.ts`: `defaultEnabled: marker ? false : undefined`). Enable it once on
  the Plugins page — the choice persists in `hermes.desktop.pluginDecisions.v2`.
- Dashboard backend: `dashboard/manifest.json` + `dashboard/plugin_api.py`, mounted at
  `/api/plugins/orchestrate/{telemetry,reset}`.
- `config.yaml`: `delegation.backend: orchestrate`, the `delegation.backends.orchestrate`
  block, the `judge_alias` setting (which alias serves `judge_plan` / `judge_check`),
  `auxiliary.judge_sol` / `judge_fallback`, `context.engine: orchestrate_cache_aware`, and
  `plugins.enabled: [..., orchestrate]`.

Re-verify after any edit:

```bash
hermes plugins validate "<plugins>/orchestrate"
hermes plugins doctor   "<plugins>/orchestrate" --ci
"<venv>/Scripts/python.exe" -B tests/test_orchestrate.py
```

### Host facts that the shipped defaults got wrong

| Item | Shipped value | Reality on this host |
|---|---|---|
| Command Code provider | `custom:command_code` | `commandcode` (`custom:command_code` does not exist) |
| DeepSeek model id | `CommandCode/deepseek/deepseek-v4.1-flash` | `deepseek/deepseek-v4.1-flash` (the prefixed id returns HTTP 400) |
| Basalt model id | `qwen4-35b-a3b-256k` / `swift15-nvfp4-lamina-256k` | must match an id in `/v1/models` exactly (a `basalt/` prefix 404s) |
| Flint / Beam / Solar provider | `openrouter` | `commandcode` for flint and beam, `nous` for solar |
| Flint / Beam / Solar images | (not stated) | **Text-only** — no image input |
| Judge alias (default `sol`) | `OPENAI_API_KEY` | `openai-codex` OAuth for `gpt-6.2-sol` (`gpt-6.2-sol` is not in the Command Code plan). This is a fact about the Sol alias, not a requirement: point `judge_alias` at any alias you trust. |

### Behaviour you should know

- **Images never reach a text-only alias.** Any delegated task with images must set
  `vision_required: true`; the plugin reroutes it to `deepseek` (or a local Basalt alias),
  labels the route `vision-rerouted`, and records it in the ledger.
- **The judge's provider quota is separate from the plugin budget.** When the configured judge is rate
  limited (HTTP 429 `usage_limit_reached`), Hermes's auxiliary ladder answers on the fallback route.
  The gate reports that honestly as `judge_alias: fallback_quota`, `fallback_used: true` — never as the
  configured judge's verdict.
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

## 5. Smoke test

- `/orchestrate probe` — live Basalt ONLINE/OFFLINE, and the routes actually in force.
- `/orchestrate status` — lane, gates, budget, dispatch counts, telemetry line.
- `/orchestrate budget` — per-alias cap headroom, with each alias's own window (day vs cycle).
- `/tokens` and `/orchestrate tokens 24h` — Markdown token-spread table + cache hit rate.
- Desktop: hover/click the right status-bar chip for the route/model table, `% local/free`,
  compactions/deferrals, loop blocks, escalations, last cache bust.
- Judge: `judge_plan(gate='plan', ...)` — check `judge_alias` in the result to see which alias
  actually ruled.
