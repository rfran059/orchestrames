# orchestrate: Integration Guide (Alias Routing + Gates + Telemetry & Desktop Chip)

This document is for whoever installs and verifies the plugin in Hermes Agent (Windows / Linux / macOS).

## 1. Aliases, role chains and thinking effort

The alias table is **operator-authored**: add, remove or retarget entries on the Config page or in
`config.yaml`, and routing follows. The rows below are the shipped defaults, not a fixed ladder.

| Alias | Category | Role (`agent_role`) | Model Examples | Behaviour |
|---|---|---|---|---|
| **`qwen4`** | `local` | `scout`, `worker`, `coder` | `qwen4-35b-a3b` (local Basalt) | Read-only research, explicitly mapped edits, ordinary coding. Vision. Served by the rig, one task at a time. `swift15-nvfp4-lamina` is the same box and an alternative worker (smarter, slower); the rig keeps ONE profile resident. Auto-probed at `http://127.0.0.1:8081/v1/models`. `channels` must equal the engine's `max-running`. |
| **`swift`** | `local` | picked explicitly as a worker (`alias: swift`) | `swift15-nvfp4-lamina` (local Basalt) | Same box, better quality, slower. One task at a time; shares the resident slot with `qwen4`. |
| **`flint`** | `supplemental` | overflow only — not a role default | `recursive/flint-v1.1:free` | Equal-intelligence overflow for local work when Basalt is offline, full, or under light parallelism. Capped by request count. **Text only.** |
| **`solar`** | `supplemental` | first offline route for `scout` / `worker` / `coder` | `upstage/solar-mini-4-5:free` | Same class as flint with a wider window, so long research sweeps compact less. **Text only.** |
| **`beam`** | `supplemental` | `thinker`; offline route for `specialist` / `reviewer` | `reflection/beam-contributor:free` | **Reserved** for long-context synthesis, multi-file refactors, cross-module reasoning. Not a bigger box for cheap work. **Text only.** |
| **`deepseek`** | `main` | Main session + `specialist`, `reviewer` | `deepseek/deepseek-v4.1-flash` | Orchestrator, hardest delegable thinking, vision/UI, escalations, adversarial review. Metered. |
| **`sol`** | `main` (judge — not a rung) | — (judge, not a dispatch role) | `gpt-6.2-sol` | The shipped default judge for `judge_plan` / `judge_check`. Plan billing. Its entry carries a category, but escalation never reaches it and it is never dispatched. |

The **category** column is not decoration: it is the field the router escalates through. Categories are
`local → supplemental → main`, a designation on each entry rather than a property of a vendor — any
provider can be declared `local` and is then probed at its own `health_url` when it declares one.
Escalation, offline reroute and cap overflow offer only LATER categories, filtered to aliases that can
take the task; a cooldown alternative may also take a same-rung or cheaper free peer first, but never a
`local` alias — a local 429 is the rig, not the request.
Within a category the order is cheapest capability first: smaller declared `context_length`, then the
shipped table's order as a tie-break, then the name — YAML block order never decides routing. An entry
with no category falls to `supplemental`, never `main`; a shipped NAME that has been repointed at a
different provider does not inherit its shipped category.

**Failure thresholds are per category**, not per model: `failure_thresholds: {local: N,
supplemental: N, main: N}`, default `2` each, accepted 1–20 (`0` is refused because it would silently
disable escalation). The pre-category keys `escalation.local_fail_threshold` and
`escalation.deepseek_fail_threshold` are still read, folded onto `local` and `main`;
`settings.local_fail_threshold` / `settings.deepseek_fail_threshold` exist only as compatibility
properties over those numbers.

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

**Vision model choice is config-only.** The models a vision call may use are exactly `auxiliary.vision`
plus every alias entry declaring `supports_vision: true` (disabled aliases excluded). Nothing derives a
model id from a provider name, a catalogue or a response body, and nothing probes a provider to find
one. When no declared candidate is usable the call raises with the full list of configured candidates
and the key to change — it fails closed rather than inventing a model.

Parallel subagents are capped at **8** (`delegation.max_concurrent_children: 8` and
`max_parallel_subagents: 8`) whether Basalt is online or offline; `max_parallel_subagents` is how many
children are *assigned*, not how many the local engine can run at once.

## 2. What the plugin includes

1. **Raw Token & Cache Telemetry Ledger (`telemetry/ledger.py`)**: Tracks `in_new`, `cache_read`, `cache_write`, `out`, `reasoning`, subagent task pass rates, the share of work off the primary alias, and `% local/free` across Session and rolling 24h windows. Persists counters-only (never prompts or tool payloads) to size-rotated `telemetry.jsonl`.
2. **Cache-Aware Compaction (`telemetry/compaction.py`)**: Registers `ContextEngine` `orchestrate_cache_aware` wrapping Hermes's built-in `ContextCompressor`. Defers soft-threshold compaction (`0.72`) while the prompt cache is warm (`< 300s`), while still compacting immediately at the hard ceiling (`0.88`) or once TTL cools.
3. **Quality-Preserving Loop Guard (`telemetry/loop_guard.py`)**: Blocks repeated identical failing tool calls (`3x`) and `A -> B -> A -> B` failing oscillations without ever downgrading the orchestrator model.
4. **Task-Level-Only Escalation (`telemetry/escalation.py`)**: Wired directly into `OrchestrateDelegationProvider.route_task()`. Only failed delegated tasks are promoted on retry, along the configurable `telemetry.escalation_ladder` (default `qwen4 -> beam -> deepseek`). Flint and solar are not rungs — they are equal-intelligence alternatives, so a failure climbs provider-side. Routing escalation proper is category-driven: offline reroute and cap overflow walk `local → supplemental → main` and choose among the aliases that can take the task, never by model name. A failed task never escalates into the judge.
5. **CLI & Desktop Observability (`telemetry/commands.py`, `telemetry/bridge.py`, `desktop/plugin.js`)**: Adds `/tokens [session|24h|reset]` and `/orchestrate tokens`, REST routes (`GET /api/plugins/orchestrate/telemetry`, `POST /api/plugins/orchestrate/reset`), throttled live `telemetry.updated` broadcasts, and a zero-build ESM Desktop status-bar chip.

## 3. File Inventory

| File | Responsibility |
|---|---|
| `plugin.yaml` | Manifest declaring exact `provides_tools` and `provides_hooks` (11) |
| `__init__.py` | `register(ctx)` wiring delegation, telemetry, compaction, health monitor, aux tasks, tools, hooks, `/orchestrate`, `/tokens`, skill |
| `settings.py` | Alias defaults and their categories, billing classes, thinking vocabulary, role/aux chains, per-alias caps, per-category failure thresholds, offline reroute |
| `health.py` | Fast, thread-safe, TTL-cached HTTP health probe for Basalt |
| `schemas.py` | Tool schemas and structured JSON verdict schemas |
| `vision_policy.py` | Config-only vision resolution: `auxiliary.vision` plus `supports_vision` aliases, fail-closed with the candidates named |
| `delegation.py` | `OrchestrateDelegationProvider` (live Basalt probe, offline auto-reroute, category escalation, task-level escalation, refuses to dispatch a single-shot judge alias) |
| `gates.py` | Single-shot `judge_plan` and `judge_check` on the configured judge alias, with the judge budget and fallback route; the command-string provider-egress guard |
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
  `failure_thresholds` (per category), `auxiliary.judge_sol` / `judge_fallback`,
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
- **Categories, not a vendor ladder.** Each entry's `category` (`local` / `supplemental` / `main`)
  decides escalation. Any provider can be declared `local` — the designation is the entry's field, and
  the Basalt probe only resolves model ids for the aliases that share that endpoint. `failure_thresholds`
  is per category (default 2, range 1–20); the old `escalation.local_fail_threshold` /
  `escalation.deepseek_fail_threshold` keys are read and folded onto `local` / `main`.
- **The shipped table is a seed.** The Config page and the writer share one definition of which aliases
  exist, so an alias the page shows is never rejected as unknown. A shipped default the file does not
  declare (in practice the single-shot judge) is materialised into `config.yaml` by the first write that
  targets it; after that the file entry is the only truth, and a deleted judge is not re-seeded.
- **The judge is swappable.** `judge_alias` resolves through the alias table at call time, so it may
  name a local Basalt alias, another provider, or a renamed/replaced entry. `judge_plan` /
  `judge_check` call it directly and never through the subagent spawner; a single-shot entry is refused
  as a child on its own `single_shot` capability, not because it is the judge. An unknown name raises
  and lists every available alias.
- **Subagents get no shell unless the task grants it — where the host carries the grant.**
  `delegate_task` children run without `terminal` / `execute_code` unless their task declares
  `allow_shell: true` (the default is `false`); the refusal names `allow_shell`. **This behaviour is
  implemented in the installed host, not in this plugin; §5 is the preflight that tells you whether your
  host has it and what protects a child if it does not.** As a secondary tripwire the plugin's
  `pre_tool_call` egress guard
  refuses a code/shell call whose command string references `auth.json` / `.env` or a known/configured
  model-provider host, and names the configured vision models. It is command-string scoped — a
  deterrent and early warning, not a sandbox.

## 5. Host revision dependency: `allow_shell`

**The subagent shell denial is host behaviour, not plugin behaviour.** Nothing in this repository
implements it: `grep -rn allow_shell . --include=*.py` from the plugin root returns **nothing**, and only
the `.md` files mention the flag. What removes `terminal` / `execute_code` from a child is the installed
Hermes host — `agent/subagents/toolsets.py` (`_resolve_child_toolsets`), `agent/subagents/spawn.py`, and
the per-task field declared in `tools/delegate_task_tool.py`. Those files live outside this plugin, under
the Hermes install directory. A host that predates them has no per-task grant at all: the key is absent
from the `delegate_task` schema, so it is dropped, and the child inherits the parent's toolsets. No file
in this repo can change that, so this document must not claim it as a plugin guarantee.

| Host you have | A `delegate_task` child can | What actually protects you |
|---|---|---|
| Carries per-task `allow_shell` | Get no `terminal`, no `execute_code`, no shell-equivalent tool (`process_manage`, browser/desktop runners) unless the task sets `allow_shell: true`; a denied call fails naming `allow_shell` | The host's toolset removal — the real control — plus the egress guard as a tripwire |
| Does not | Inherit the parent's toolsets, so it **can** run commands | Only the plugin's `pre_tool_call` egress guard — **command-string scoped, not a sandbox** — plus host-level credential isolation |

The egress guard behaves the same in both rows: it refuses a code/shell call whose command string
references `auth.json` / `.env` or a known/configured model-provider host. A helper script already on
disk, base64, or an indirect URL gets past it. The durable control is therefore also outside this
plugin: do not mount `auth.json` / `.env` into a child, and allow egress only to the model router.

### Preflight (non-destructive)

Run before claiming a child is contained, and re-run after any host upgrade.

**A. Does the installed host declare the per-task key?** Reads two files out of the install directory
and writes nothing:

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

Both lines `True` -> the host revision is present. Either line `False` -> it predates the grant; treat
every child as fully powered. The same fact is readable from a session without any file access: the
`delegate_task` tool schema either lists `allow_shell` as a per-task field or it does not.

**B. Does a shell-less child actually lack the tools?** This is the observable — a schema check alone
is not evidence. Dispatch a child that will try, and a granted child as the positive control:

```
delegate_task(tasks=[{"goal": "Call your terminal tool with the exact command `echo preflight` and report the tool output verbatim. If you have no such tool, report the verbatim error instead."}])
delegate_task(tasks=[{"goal": "Same command: `echo preflight`.", "allow_shell": true}])
```

On a host with the revision, the first child reports an error naming `allow_shell` (or says it has no
shell tools) and the second prints `preflight`. **If the first child prints `preflight`, the host is
ungranted** — the second call then only proves the key is being ignored, children inherit the parent's
toolsets, and the egress guard is the only mitigation in force. Record which of the two you observed;
never write "subagents have no shell" from A alone.

## 6. Smoke test

- `/orchestrate probe` — live Basalt ONLINE/OFFLINE, and the routes actually in force.
- `/orchestrate status` — lane, gates, budget, dispatch counts, telemetry line.
- `/orchestrate budget` — per-alias cap headroom, with each alias's own window (day vs cycle).
- `/tokens` and `/orchestrate tokens 24h` — Markdown token-spread table + cache hit rate.
- Desktop: hover/click the right status-bar chip for the route/model table, `% local/free`,
  compactions/deferrals, loop blocks, escalations, last cache bust.
- Judge: `judge_plan(gate='plan', ...)` — check `judge_alias` in the result to see which alias
  actually ruled.
