# orchestrate v3.1: Integration Guide (6-Tier Routing + Gates + Telemetry & Desktop Chip)

This document is for whoever installs and verifies the v3 plugin in Hermes Agent (Windows / Linux / macOS).

## 1. 6-Tier Architecture & Verified Context Windows

All models run on Hermes's native default **medium** thinking (no `reasoning_effort` flags set).

| Tier | Role (`agent_role`) | Model ID | Context Window | Behavior |
|---|---|---|---|---|
| **0: Local** | `scout`, `worker`, `coder` | `qwen4-35b-a3b-256k` | `262,144` (1 slot) | Read-only research, explicitly mapped edits, ordinary coding. `swift15-nvfp4-lamina-256k` is the same box and the same 262,144 — an alternative worker (smarter, slower), resident ONE at a time. Image input from whichever profile is live. Auto-probed at `http://127.0.0.1:8081/v1/models`. `channels` must equal the engine's `max-running`. |
| **1: Free Fallback** | `scout`, `worker`, `coder` (only when Basalt is offline or full) | `recursive/flint-v1.1:free` | `262,144` | The local model's equal-intelligence ALTERNATIVE, never its superior: same 262,144 context, and its 1000/month cap counts API REQUESTS. **Text only** |
| **2: Free Thinker** | `thinker` only | `reflection/beam-contributor:free` | `1,000,000` | **Reserved** for work the small models cannot hold: long-context synthesis, multi-file refactors, cross-module reasoning. Not a bigger box for cheap work. **Text only** |
| **3: Paid Core** | Main session + `specialist`, `reviewer` | `deepseek/deepseek-v4.1-flash` | `1,000,000` | Orchestrator, hardest thinking before Sol, vision/UI, escalations, adversarial review |
| **4: Gate Judge** | `sol_plan`, `sol_check` | `gpt-6.2-sol` | `1,050,000` | Single-shot budgeted plan, deadlock, and fingerprinted release gates (DeepSeek fallback when budget spent **or the plan's Sol quota is exhausted**) |

Flint and Beam are served by Command Code and accept **no image input**; a task carrying images
must set `vision_required: true` and is rerouted to `deepseek` (or `local` Basalt).

Parallel subagents are capped at **8** (`delegation.max_concurrent_children: 8` and `max_parallel_subagents: 8`) whether Basalt is online or offline.

## 2. What's New in v3.0

1. **Raw Token & Cache Telemetry Ledger (`telemetry/ledger.py`)**: Tracks `in_new`, `cache_read`, `cache_write`, `out`, `reasoning`, subagent task pass rates, `% non-Sol`, and `% local/free (non-Sol & non-DeepSeek)` across Session and rolling 24h windows. Persists counters-only (never prompts or tool payloads) to size-rotated `telemetry.jsonl`.
2. **Cache-Aware Compaction (`telemetry/compaction.py`)**: Registers `ContextEngine` `orchestrate_cache_aware` wrapping Hermes's built-in `ContextCompressor`. Defers soft-threshold compaction (`0.72`) while the prompt cache is warm (`< 300s`), while still compacting immediately at the hard ceiling (`0.88`) or once TTL cools.
3. **Quality-Preserving Loop Guard (`telemetry/loop_guard.py`)**: Blocks repeated identical failing tool calls (`3x`) and `A -> B -> A -> B` failing oscillations without ever downgrading the orchestrator model.
4. **Task-Level-Only Escalation (`telemetry/escalation.py`)**: Wired directly into `OrchestrateDelegationProvider.route_task()`. Only promotes failed delegated tasks up `qwen4 -> beam -> deepseek` on retry (flint is not a rung: it is an alternative to qwen4, so a failure climbs provider-side) (never triggers on single tool failures, never auto-escalates to Sol).
5. **CLI & Desktop Observability (`telemetry/commands.py`, `telemetry/bridge.py`, `desktop/plugin.js`)**: Adds `/tokens [session|24h|reset]` and `/orchestrate tokens`, REST routes (`GET /api/plugins/orchestrate/telemetry`, `POST /api/plugins/orchestrate/reset`), throttled live `telemetry.updated` broadcasts, and a zero-build ESM Desktop status-bar chip.

## 3. File Inventory

| File | Responsibility |
|---|---|
| `plugin.yaml` | Manifest declaring exact `provides_tools` (4) and `provides_hooks` (11) |
| `__init__.py` | `register(ctx)` wiring delegation, telemetry, compaction, health monitor, aux tasks, tools, hooks, `/orchestrate`, `/tokens`, skill |
| `settings.py` | 6-tier defaults, exact model IDs, verified context lengths, offline reroute maps |
| `health.py` | Fast, thread-safe, TTL-cached HTTP health probe for Basalt |
| `schemas.py` | Tool schemas and structured JSON verdict schemas |
| `delegation.py` | `OrchestrateDelegationProvider` (live Basalt probe, offline auto-reroute, task-level escalation, blocks Sol) |
| `gates.py` | Single-shot `sol_plan` and `sol_check` with daily/weekly Sol budget and DeepSeek fallback |
| `gitstate.py` | Windows-safe UTF-8 git diff collector; SHA-256 fingerprint over HEAD vs the working tree (staging-order independent) plus every untracked file's full content; and `staged_index_problem`, which refuses a commit whose index differs from the reviewed worktree |
| `rules.py` | Turn context builder (live Basalt ONLINE/OFFLINE state), high-risk regexes, Windows `git.exe` matchers |
| `runtime.py` | Core lifecycle hooks + `orchestrate_lane` & `orchestrate_status` (now includes telemetry summary) |
| `store.py` | Thread-safe, Windows-safe atomic JSON state, Sol budget, tier dispatch counts, JSONL ledger |
| `commands.py` | `/orchestrate` slash command handler (including `tokens`, `probe`, `status`, `budget`, `ledger`) |
| `telemetry/*` | `config.py`, `ledger.py`, `loop_guard.py`, `compaction.py`, `escalation.py`, `bridge.py`, `commands.py`, `__init__.py` |
| `desktop/plugin.js` | Zero-build ESM status-bar chip + hover/click popover for Hermes Desktop |
| `dashboard/manifest.json` + `dashboard/plugin_api.py` | The REST backend the chip actually talks to (`/api/plugins/orchestrate/{telemetry,reset}`); `PluginContext` has no `register_routes`, so this file — not `bridge.register_routes` — is what mounts on this host |
| `skills/orchestrate/SKILL.md` | Full 6-tier + v3 guardrails playbook |
| `config.example.yaml` | Ready-to-merge Windows Hermes config |
| `tests/test_orchestrate.py` | Offline unit test suite covering v2 + v3 features (stdlib only) |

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
  block, `auxiliary.orchestrate_sol` / `orchestrate_fallback`,
  `context.engine: orchestrate_cache_aware`, and `plugins.enabled: [..., orchestrate]`.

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
| Flint / Beam provider | `openrouter` | `commandcode` |
| Flint / Beam images | (not stated) | **Text-only** — no image input |
| Sol | `OPENAI_API_KEY` | `openai-codex` OAuth (`gpt-6.2-sol` is not in the Command Code plan) |

### Behaviour you should know

- **Images never reach Flint or Beam.** Any delegated task with images must set
  `vision_required: true`; the plugin reroutes it to `deepseek` (or `local` Basalt),
  labels the route `vision-rerouted`, and records it in the ledger.
- **Sol quota is separate from the plugin budget.** When the Codex plan is rate limited
  (HTTP 429 `usage_limit_reached`), Hermes's auxiliary ladder answers on the main
  provider. The gate reports that honestly as `judge_tier: fallback_quota`,
  `fallback_used: true`, `sol_unavailable: true` — never as a Sol verdict.
- **The cache-aware engine only acts while orchestrate mode is ON.** With
  `/orchestrate off`, compaction passes straight through to Hermes's built-in policy, so
  plain single-model work compacts exactly as it would without the plugin.
- **A running session keeps its old delegation backend.** `delegate_task` is built at
  session start, so a session begun before the switch keeps `model_map`; use `/new` (or
  `/delegation orchestrate --now`) to route on the new backend.
- **The high lane has exactly one gate, and it is a workflow control, not a security
  boundary.** It gates `git commit` (needs a fresh `sol_check` release) and `git push`
  (needs that exact released commit SHA), and refuses `execute_code`/`python_repl`/
  `run_code`/`code_interpreter`. It reads the `terminal` tool's command string, so a commit
  launched from a script, Makefile, or `subprocess` call never reaches it. Shell is
  otherwise unrestricted. The per-edit plan gate and the read-only shell allowlist were
  removed because a `pre_tool_call` hook cannot enforce either — do not treat what is left
  as sandboxing. `sol_plan(gate="plan")` is optional advisory review and blocks no edits.

## 5. Smoke test

- `/orchestrate probe` — live Basalt ONLINE/OFFLINE.
- `/orchestrate status` — lane, gates, budget, dispatch counts, telemetry line.
- `/tokens` and `/orchestrate tokens 24h` — Markdown token-spread table + cache hit rate.
- Desktop: hover/click the right status-bar chip (`% non-Sol`) for the route/model table,
  `% local/free`, compactions/deferrals, loop blocks, escalations, last cache bust.
- Sol gate: `sol_plan(gate='plan', ...)` — check `judge_tier` and `sol_unavailable`.
