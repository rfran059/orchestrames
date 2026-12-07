# Context migration plan: endpoint becomes authoritative

## 1. Purpose

Remove stored per-entry `context_length` as the **source of truth** for alias context windows.
The local Basalt endpoint (`/v1/models`) already publishes each model's window; the plugin must
read that value first and treat any configured number as a **fallback**, never as the truth.

This plan is a migration plan only. It does **not** change repository code; it defines the
ordered steps, blast radius, and test updates that a later implementation must follow.

## 2. Design decisions (authoritative)

### (a) Cloud alias whose provider exposes no window
**Keep the configured value, labelled as `config` (fallback), and display it with a `*` marker.**
Cloud providers in this plugin (commandcode, nous, openai-codex) have no probed catalogue, so there
is no live source to ask. Dropping the number entirely would make 5 of 7 aliases permanently show
`—` and would remove the only honest information available. The configured value remains a
*fallback*, never a live figure, and is re-labelled whenever a per-provider probe is added later.

### (b) Stored per-entry field: delete vs. deprecated fallback
**Keep `context_length` as a deprecated fallback. Do not delete it from the schema.**
Deleting it breaks existing `config.yaml` files, the cloud aliases that have no live source, and
cold-start behaviour. Instead:
- the field stays in `OrchestrateSettings` aliases and `config.example.yaml`;
- it is annotated as "fallback only — endpoint wins when present";
- the loader keeps accepting it (ignored if unparseable, never defaulted);
- a future major version may delete it behind a deprecation window.

### (c) Cold start with the endpoint down
**Show the configured (stale) number, labelled `config` / `*`, not `—`.**
The endpoint being temporarily unreachable is not the same as the model having no window. Hiding the
number would make every cold start look like an unknown model. The provenance marker is what makes
the staleness visible; the value itself is still useful for planning. Only when *no* configured or
global fallback exists at all does the UI show `—`.

## 3. Inventory of reads and writes

### 3.1 `settings.py`

| Line(s) | Current behaviour | Required change |
|---|---|---|
| 30, 47, 62, 76, 90, 103 | `DEFAULT_ALIASES` entries carry `context_length` | Keep as deprecated fallback; add comment "fallback only". |
| 492, 494 | Dead fields `qwen4_context`, `swift1_context` (no readers) | Remove in cleanup phase (optional). |
| 495 | `local_context_window: int = 262144` global fallback | Keep as deprecated global fallback; annotate. |
| 498–502 | `served_context` docstring claims fallback to config | Update docstring to match decision (c): stale number labelled `config`. |
| 578–590 | `live_context_length()` reads `served_context` | No change (already endpoint-only). |
| 592–606 | `effective_context_length()` endpoint → config → `local_context_window` | Keep fallback chain; add `"unknown"` source when nothing available (returns `(0, "unknown")`). |
| 705–706 | Endpoint probe parses `context_length`/`max_context`/`n_ctx` | No change (endpoint parsing stays authoritative). |
| 807–840 | `_with_live_catalogue()` keys `served_context` by resolved id | No change; ensure cloud aliases never enter `served_context`. |
| 863–864 | Reads top-level `local_context_window` | No change. |
| 909–913 | Auto-derives `local_context_window` from the first Basalt alias's `context_length` | **Remove**: this is the main silent-stale path. `local_context_window` must only come from an explicit key. |
| 912 condition | `primary.get("context_length")` truthiness | Remove with 909–913. |

### 3.2 `config.example.yaml`

| Line(s) | Current behaviour | Required change |
|---|---|---|
| 20 | Main model `context_length: 1000000` | Keep; annotate as fallback. |
| 34 | `local_context_window: 262144` | Keep; annotate "fallback only". |
| 49–50 | `pass_context_length_in_route` | No change. |
| 104, 115, 123, 131, 139, 150 | Per-alias `context_length` | Keep; annotate as fallback. |
| 158, 162 | Auxiliary judge `context_length` | Keep; annotate as fallback. |

### 3.3 `dashboard/_aggregate.py`

| Line(s) | Current behaviour | Required change |
|---|---|---|
| 107 | `local_context_window` in editable list | Keep; relabel in UI as fallback. |
| 329 | `SOL_ALIAS` carries `context_length: 1050000` | Keep as fallback. |
| 489 | Alias row copies `t.get("context_length")` | Keep as fallback value. |
| 554 | Overview exposes `local_context_window` | Keep. |
| 924–930 | Write validation for `local_context_window` | Keep. |
| 2946–2993 | `_with_live_context()` live value wins; else keeps stored + `context_source="config"` | Keep; this is the correct demotion. Ensure `context_live=null` when no live value. |
| 3154 | Calls `_with_live_context()` | No change. |

### 3.4 `dashboard/plugin_api.py`

| Line(s) | Current behaviour | Required change |
|---|---|---|
| 176–200, 220 | Overview probes `served_context_from_url` | No change. |
| 278–294 | Probe path parses `served_context` | No change. |

### 3.5 `rules.py`

| Line(s) | Current behaviour | Required change |
|---|---|---|
| 634–647 | `_local_window_label()` endpoint-first, falls back to `local_context_window` | Keep. |
| 735–736, 754, 759–760 | Hardcoded `262k` / `1M` in banner copy | Replace literals with values from `effective_context_length()` (config fallback) so a model change flows through. |
| 720, 722 | Uses `effective_context_length()` already | No change. |

### 3.6 `delegation.py`

| Line(s) | Current behaviour | Required change |
|---|---|---|
| 714–722 | On re-provision, injects `context_length` only if endpoint source | Keep; already correct. |
| 1058 | `allowed_keys` includes `context_length` if `pass_context_length_in_route` | Keep, but see 1071–1074. |
| 1067–1074 | Overrides with live context when available | Add: if no live context, `route.pop("context_length", None)` so a stale stored value is never advertised. Set `context_source` accordingly. |
| 1148 | `on_route` logs `alias_cfg.get("context_length")` (stored) | Change to log the effective (live) context or `None`, plus `context_source`. |

### 3.7 `commands.py`

| Line(s) | Current behaviour | Required change |
|---|---|---|
| 91 | `ctx = int(cfg_local.get("context_length") or settings.local_context_window)` | Use `settings.effective_context_length(local)`; print `—` when unknown. |

### 3.8 `runtime.py`

| Line(s) | Current behaviour | Required change |
|---|---|---|
| 506 | `context_per_lane = settings.local_context_window` | Derive from the default local alias's effective (live) window; report `null`/`—` when unknown instead of a stored global. |

### 3.9 `desktop/plugin.js`

| Line(s) | Current behaviour | Required change |
|---|---|---|
| 1618 | `Local context` stat uses `local_context_window` | Use the live local window (or `—`). |
| 1704–1709 | Context cell uses `context_source`, shows `*` for config | Keep; ensure `—` when no value. |
| 2025–2033 | `pass_context_length_in_route` toggle | No change. |
| 2277–2291 | `local_context_window` editor | Keep but label as "fallback only". |

## 4. Ordered implementation sequence

| Step | Change | Blast radius | How to stay safe |
|---|---|---|---|
| 1 | Provenance hardening in consumers (`delegation.py` route pop, `commands.py`, `runtime.py`, `rules.py` literals → `effective_context_length`) | Display/copy/route only | Fallback still available; no schema change. Run `test_live_window_copy`, `test_banner_accuracy`. |
| 2 | Remove implicit truth: delete auto-derive in `settings.py` lines 909–913 | `local_context_window` no longer silently inherits alias value | Explicit key keeps working; default stays 262144. Update `test_orchestrate.py` line 5206 assertion. |
| 3 | Add `"unknown"` source in `effective_context_length()` when no stored/global value | Callers must handle `(0, "unknown")` | Only affects aliases with no fallback; UI shows `—`. Run `test_live_context`. |
| 4 | UI demotion in `desktop/plugin.js` | Config tab only | No backend change. Run `test_render_context_cell`. |
| 5 | Schema annotation pass (`settings.py`, `config.example.yaml`) | Docs/comments only | No runtime effect. |
| 6 | Optional cleanup: remove dead `qwen4_context`/`swift1_context` | None (no readers) | Run full test suite. |

**Intermediate-state rule:** never remove the fallback before all consumers have stopped *depending* on it.
Steps 1–3 keep the fallback available while making it non-authoritative; step 6 is the only
removal and is optional.

## 5. Test changes (legitimate, not weakening)

| Test | Why it must change | Why that is legitimate |
|---|---|---|
| `tests/test_orchestrate.py:5205-5207` (auto-derive `local_context_window`) | Asserts the behaviour being removed | The implicit derivation is exactly the stale-global bug; the new assertion is that an explicit key wins and absence keeps the default. |
| `tests/test_live_window_copy.py` banner literals | If `rules.py` literals become derived, the scan allowlist may need updating | Coverage moves from "no literal stored window in copy" to "copy derives from `effective_context_length`". |
| `tests/test_render_context_cell.py` | Already expects the live number; no change expected | Confirms the cell still renders after demotion. |
| `tests/test_live_context.py` | `effective_context_length` gains an `"unknown"` source | Tests still assert endpoint-wins and labelled fallback; the new source is an additional honest state, not a relaxation. |
| `tests/test_setting_contracts.py` fixtures | Still include `context_length` (field retained) | No change; field is deprecated, not deleted. |
| `tests/test_legacy_key_normalization.py` | Still includes `context_length` | No change. |

No test that asserts endpoint provenance or the labelled fallback should be weakened; those invariants
remain and are strengthened by the `"unknown"` state.

## 6. Risks and mitigations

- **Stale global fallback persists** (`local_context_window`): mitigated by removing auto-derive (step 2) and labelling it fallback-only.
- **Route consumers expect `context_length` always present**: mitigated by documenting it as optional and only present when live; `pass_context_length_in_route` already gates it.
- **Cloud aliases keep configured numbers that can go stale on model upgrades**: mitigated by provenance marker and a future per-provider probe; accepted trade-off per decision (a).
- **Cold start shows a stale number**: accepted per decision (c); the `*` marker makes it visible.
- **Hidden/legacy configs with `context_length`**: loader keeps accepting the key (ignored if unparseable), so old configs keep loading.

## 7. Rollback

All changes are additive/demotion only until optional step 6. Reverting steps 1–4 restores the previous
behaviour without data migration. No persisted state format changes.