const NM = process.env.HERMES_NODE_MODULES || 'C:/Users/rbf70/AppData/Local/hermes/hermes-agent/web/node_modules';
const fs = require('fs');
const path = require('path');
const { pathToFileURL } = require('url');
const { renderToStaticMarkup } = require(NM + '/react-dom/server');
const { jsx } = require(NM + '/react/jsx-runtime');

// ---------------------------------------------------------------------------
// GUARD: the harness must load the REAL desktop/plugin.js at runtime.
// An inlined copy of the plugin source silently measures a stale build — that
// is how a blank Config tab passed verification before. Fail loudly if a copy
// sneaks back in: require a reference to the real file path, and refuse more
// than one ConfigView definition (the harness itself defines none).
// ---------------------------------------------------------------------------
const __selfSrc = fs.readFileSync(__filename, 'utf8');
if (!__selfSrc.includes('desktop/plugin.js')) {
  console.error('GUARD FAIL: harness must reference desktop/plugin.js');
  process.exit(1);
}
if ((__selfSrc.match(/function\s+ConfigView/g) || []).length > 0) {
  console.error('GUARD FAIL: inlined ConfigView copy detected in harness');
  process.exit(1);
}

const testsDir = __dirname;
const repoRoot = path.resolve(testsDir, '..');
const pluginPath = path.join(repoRoot, 'desktop/plugin.js');

// Temporary helper modules + transformed copy of the real plugin. Cleaned up after import.
const tmpBase = path.join(testsDir, '_rw_' + process.pid);
const stubJsx = tmpBase + '_jsx.mjs';
const stubReact = tmpBase + '_react.mjs';
const stubSdk = tmpBase + '_sdk.mjs';
const tmpPlugin = tmpBase + '_plugin.mjs';

function cleanup() {
  for (const f of [stubJsx, stubReact, stubSdk, tmpPlugin]) {
    try { fs.unlinkSync(f); } catch (_) {}
  }
}

try {
  fs.writeFileSync(stubJsx, [
    "import { createRequire } from 'node:module';",
    "const require = createRequire(import.meta.url);",
    "const m = require(" + JSON.stringify(NM + '/react/jsx-runtime') + ");",
    "export const jsx = m.jsx;",
    "export const jsxs = m.jsxs;",
  ].join('\n'));

  fs.writeFileSync(stubReact, [
    "export const useState = (v) => [typeof v === 'function' ? v() : v, () => {}];",
    "export const useEffect = () => {};",
    "export const useMemo = (f) => f();",
    "export const useCallback = (f) => f;",
    "export const useRef = (v) => ({ current: v });",
  ].join('\n'));

  fs.writeFileSync(stubSdk, [
    "import { jsx } from './" + path.basename(stubJsx) + "';",
    "const Button = ({children}) => jsx('button', {}, children);",
    "const Popover = ({children}) => jsx('div', {}, children);",
    "const PopoverContent = ({children}) => jsx('div', {}, children);",
    "const PopoverTrigger = ({children}) => jsx('div', {}, children);",
    "const Separator = () => jsx('hr', {});",
    "const PALETTE_AREA = 'palette'; const ROUTES_AREA = 'routes';",
    "const SIDEBAR_NAV_AREA = 'sidebar'; const STATUSBAR_AREAS = ['statusbar'];",
    "export { Button, Popover, PopoverContent, PopoverTrigger, PALETTE_AREA, ROUTES_AREA, Separator, SIDEBAR_NAV_AREA, STATUSBAR_AREAS };",
  ].join('\n'));

  // Rewrite plugin.js imports to point at the stub modules, then expose ConfigView.
  let src = fs.readFileSync(pluginPath, 'utf8');
  src = src.replace(/^import \{ jsx, jsxs \} from 'react\/jsx-runtime'$/m,
    "import { jsx, jsxs } from './" + path.basename(stubJsx) + "'");
  src = src.replace(/^import \{ useCallback, useEffect, useMemo, useRef, useState \} from 'react'$/m,
    "import { useCallback, useEffect, useMemo, useRef, useState } from './" + path.basename(stubReact) + "'");
  src = src.replace(/import\s*\{\s*\n\s*Button[\s\S]*?@hermes\/plugin-sdk'/,
    "import { Button, Popover, PopoverContent, PopoverTrigger, PALETTE_AREA, ROUTES_AREA, Separator, SIDEBAR_NAV_AREA, STATUSBAR_AREAS } from './" + path.basename(stubSdk) + "'");
  src += "\nexport { ConfigView };\n";
  fs.writeFileSync(tmpPlugin, src);
} catch (e) {
  cleanup();
  console.error('SETUP THREW: ' + e.message);
  process.exit(2);
}

const data =
{
  config: {
    // Billing is EXPLICIT per alias and one of every class is present, so the billing column has a
    // "Request cap" / "Metered" / "Plan" / "Unmetered" label to render. A fixture that declares no
    // billing at all cannot exercise the labels the tests assert on.
    // `context_length` + `context_source:'endpoint'` so the Context column renders a LIVE number
    // (abbreviated, e.g. 524.3k). Without them the cell shows an em dash and the endpoint-rendering
    // regression test has nothing to look at.
    // `single_shot` on the first alias so the judge-only checkbox renders CHECKED somewhere;
    // `trust_supports_vision` and a `channels` count on flint so the vision checkbox is checked and
    // the parallel number box shows a real configured value. A fixture where every control is in
    // its default-off state could not prove the new columns render their values.
    aliases: [{name:'qwen4',provider:'custom:basalt',billing:'unmetered',category:'local',
               single_shot:true,
               // The local rig ignores thinking: an EMPTY set must render n/a, not a dead button.
               thinking_options:[]},
            {name:'swift',provider:'custom:basalt',billing:'unmetered',category:'local',thinking_options:[]},
            {name:'flint',provider:'commandcode',billing:'request_cap',category:'supplemental',
               trust_supports_vision:true,channels:3,channels_source:'config',
               thinking:'medium',thinking_options:['off','low','medium','high']},
            {name:'beam',provider:'commandcode',billing:'request_cap',disabled:true,category:'supplemental',
               thinking:'high',thinking_options:['off','low','medium','high']},
            {name:'solar',provider:'nous',billing:'usage_cap',category:'supplemental',
               thinking:'low',thinking_options:['low','medium']},
            {name:'deepseek',provider:'commandcode',billing:'metered',category:'main',
               thinking:'medium',thinking_options:['off','low','medium','high']},
            {name:'sol',provider:'openai-codex',billing:'plan',category:'main',
               thinking:'high',thinking_options:['low','medium','high']}],
    // The ordered set the billing control cycles. Raw tokens; the UI must render Human labels.
    billing_classes: ['unmetered','request_cap','usage_cap','metered','plan'],
    // Per-category failure thresholds, as the writer publishes them. The Config page renders a
    // control per REPORTED category and saves `category_threshold` — a fixture without this key
    // could never exercise the control, and the degrade case (key absent) is covered by the unit
    // test that renders a config with the key removed.
    failure_thresholds: {local: 3, supplemental: 4, main: 2},

    // Ordered chains: primary, secondary, tertiary with null for an unused slot.
    // FOUR slots per entry: primary, secondary, tertiary, escalation. The fourth IS the entry's
    // escalation target; a null means the slot is unused.
    role_chain: {
      scout: ['qwen4','flint','beam','deepseek'], worker: ['qwen4','flint','beam',null],
      coder: ['qwen4','beam','deepseek',null], thinker: ['beam','deepseek','sol',null],
      specialist: ['deepseek','beam','sol',null], reviewer: ['deepseek','beam','sol',null],
    },
    aux_chain: {
      approval: ['deepseek','beam',null,null], compression: ['flint','beam','deepseek',null],
      judge_sol: ['sol','deepseek',null,null], judge_fallback: ['deepseek',null,null,null],
      vision: ['deepseek','beam',null,null], title_generation: ['flint','beam',null,null],
    },
    // The ordered alias categories, as the writer publishes them. The UI derives its category
    // dropdown from this, and a fixture without it could never exercise an assignable category.
    category_classes: ['local','supplemental','main'],
    // One alias explicitly disabled, so the Status column renders "Disabled" somewhere. The suite
    // asserts that the disabled STATE is visible; a fixture with every row enabled cannot show it.
    disabled_aliases: ['beam'],
    // THE PAYLOAD SHAPE THE BACKEND ACTUALLY EMITS.
    //
    // These were `free_tier_monthly_cap` / `free_tier_cap_period` / `default_tier` /
    // `free_tier_cap_overflow` / `local_offline_tier` — the PRE-RENAME spellings. The backend stopped
    // emitting those (`_aggregate.py` builds `free_alias_*`, `default_alias`, `local_offline_alias`)
    // and the UI reads only the alias spellings, so the harness was rendering a payload that cannot
    // occur: every one of those keys resolved to undefined and the controls silently rendered empty.
    // A render fixture that feeds dead keys proves nothing about the controls fed by live ones.
    free_alias_monthly_cap: {flint: 1000, beam: 1000},
    // flint/beam are per DAY, so a cap label must say so. Without this the harness could never catch
    // a 'Monthly cap' label on a daily-capped alias.
    free_alias_cap_period: {flint: 'day', beam: 'day', solar: 'month'},
    offline_role_aliases: {scout:'flint',worker:'flint',coder:'beam',thinker:'beam',specialist:'beam',reviewer:'beam'},
    role_default_aliases: {scout:'qwen4',worker:'qwen4',coder:'qwen4',thinker:'beam',specialist:'deepseek',reviewer:'deepseek'},
    max_parallel_subagents: 8, default_alias: 'qwen4',
    judge_alias: 'sol',
    free_alias_cap_overflow: 'deepseek',
    basalt_health_url: 'http://127.0.0.1:8081/v1/models', basalt_probe_timeout_s: 0.75,
    basalt_probe_ttl_s: 15, pass_context_length_in_route: false,
    edit_tools: ['write_file'], shell_tools: ['terminal'],
    served_models: ['qwen4-35b-a3b-256k'],
    telemetry: {cache_ttl_seconds:300,soft_compact_ratio:0.72,hard_compact_ratio:0.88,
                loop_guard_enabled:true,task_escalation_enabled:true,loop_repeat_threshold:3,
                loop_oscillation_window:6,rolling_window_seconds:86400,warn_cache_hit_rate:0.4,
                primary_label:'Sol',paid_model_patterns:['sol','deepseek'],primary_model_patterns:['sol']}
  },
  capacity: {max_parallel_subagents:8,local_ceiling:1,local_exclusive:true,
             exclusive_aliases:['qwen4','swift'],queues_beyond_slots:7,overflow_targets:['beam','deepseek','flint']},
  health: {checks: [], passed: 0, failed: 0, status: 'ok'},
  // One route with roles attached, plus the dispatch counts and a gate release, so the Routes
  // table has a row, the Roles column has content and the Timeline has BOTH a `route` and a `gate`
  // event to interleave. Empty fixtures here made those assertions unreachable.
  // Field names must match what RoutesView reads: `alias` / `model`, with roles coming from the
  // top-level `roles` list keyed by the alias the role resolved to.
  routes: [
    {alias:'qwen4', model:'qwen4-35b-a3b-256k', dispatches: 12, reroutes: 1, overflows: 0,
     escalations: 2, last_used:'2026-12-07T01:00:00Z'},
    {alias:'beam', model:'beam-1.0', dispatches: 4, reroutes: 0, overflows: 0,
     escalations: 0, last_used:'2026-12-07T00:30:00Z'},
  ],
  roles: [
    {role:'scout', alias:'qwen4', single_shot:false},
    {role:'worker', alias:'qwen4', single_shot:false},
    {role:'coder', alias:'qwen4', single_shot:false},
    {role:'thinker', alias:'beam', single_shot:false},
    {role:'specialist', alias:'deepseek', single_shot:false},
  ],
  dispatches: {qwen4: 12, beam: 4},
  budget: {}, gates: {releases: [
    {ts:'2026-12-07T02:00:00Z', gate:'release', verdict:'run', judge:'sol', fingerprint:'abc123'},
  ], commits: []}, overview: {},
  // One row per event kind the Timeline view must humanise. An empty array here meant the
  // view rendered nothing, so the label assertions could not pass and a regression in
  // humanLabel would go unseen.
  timeline: [
    {ts:'2026-12-07T00:00:00Z',kind:'subagent_stop',alias:'beam',lane:'standard',reason:'ok'},
    {ts:'2026-12-07T01:00:00Z',kind:'release_committed',alias:'beam',lane:'standard',reason:'ok'},
    {ts:'2026-12-07T02:00:00Z',kind:'gates_unlocked',alias:'beam',lane:'standard',reason:'ok'},
    {ts:'2026-12-07T03:00:00Z',kind:'stop_status_backfilled',alias:'beam',lane:'standard',reason:'ok'},
    {ts:'2026-12-07T04:00:00Z',kind:'lane_auto_raise',alias:'beam',lane:'standard',reason:'ok'},
    {ts:'2026-12-07T05:00:00Z',kind:'dispatch_reconciled',alias:'beam',lane:'standard',reason:'ok'},
    {ts:'2026-12-07T06:00:00Z',kind:'gates_locked',alias:'beam',lane:'standard',reason:'ok'},
    {ts:'2026-12-07T07:00:00Z',kind:'auto_release',alias:'beam',lane:'standard',reason:'ok'},
    {ts:'2026-12-07T08:00:00Z',kind:'auto_review_error',alias:'beam',lane:'standard',reason:'ok'},
    // A ROUTE event: the `routes` array only feeds the Routes TABLE. The timeline's `route` kind
    // must come from the event list itself, or the two chips the consolidation test wants can never
    // appear in the same list.
    {ts:'2026-12-07T09:30:00Z',kind:'route',alias:'qwen4',lane:'standard',reason:'routed'},
    {ts:'2026-12-07T09:00:00Z',kind:'budget_adjust',alias:'beam',lane:'standard',reason:'ok'}  ],
  roles: [{role:'scout',alias:'qwen4',tasks:2,intended_alias:'qwen4',matches_intended:true,alias_counts:{qwen4:2},reroutes:0,escalations:0}],
  aux_routes: [
    {task:'compression',label:'Compaction',purpose:'Summarises the conversation when the window fills.',provider:'commandcode',model:'stealth/glyph-cluster:free',inherits:false,calls:4,last_model:'stealth/glyph-cluster:free',configured:true},
    {task:'judge_sol',label:'Judge (Sol)',purpose:'Release gate.',provider:'openai-codex',model:'gpt-6.2-sol',inherits:false,calls:1,last_model:'gpt-6.2-sol',configured:true},
    {task:'judge_fallback',label:'Judge (fallback)',purpose:'Release gate when Sol is unavailable.',provider:'commandcode',model:'deepseek/deepseek-v4.1-flash',inherits:false,calls:0,last_model:'',configured:true},
    {task:'approval',label:'Approval',purpose:'Auto-approves or escalates a tool call.',provider:'commandcode',model:'deepseek/deepseek-v4.1-flash',inherits:false,calls:1340,last_model:'deepseek/deepseek-v4.1-flash',configured:true},
    {task:'vision',label:'Vision',purpose:'Image understanding.',provider:'auto',model:'<inherits main provider>',inherits:true,calls:192,last_model:'deepseek/deepseek-v4.1-flash',configured:true},
    {task:'title_generation',label:'Title generation',purpose:'Names a conversation.',provider:'auto',model:'<inherits main provider>',inherits:true,calls:7,last_model:'',configured:false}
  ]
};

// The category column and the per-category thresholds are BOTH optional: a config that predates
// those keys carries neither. This flag renders that payload, so a test can prove the page shows
// NO control (rather than only proving the control exists).
if (process.env.ORCH_CONFIG_NO_CATEGORY) {
  for (const a of (data.config.aliases || [])) delete a.category
  delete data.config.failure_thresholds
  delete data.config.category_classes
}

(async () => {
  let html;
  try {
    const mod = await import(pathToFileURL(tmpPlugin).href);
    const ConfigView = mod.ConfigView;
    if (typeof ConfigView !== 'function') {
      throw new Error('ConfigView not exported from real plugin');
    }
    html = renderToStaticMarkup(jsx(ConfigView, { data, onSave: async () => ({ok:true}) }));
    // The suite also asserts how TIMELINE events are humanised ("Subagent stop", "Budget adjust"...)
    // from this same dump. Rendering only ConfigView made those labels unreachable: no timeline row
    // could ever appear, so the assertion could not pass and a humanLabel regression would go
    // unseen. Render the Timeline view and concatenate, so one dump covers both screens.
    // Render EVERY screen the suite makes assertions about, into one dump. Previously only
    // ConfigView was rendered, so the Roles column, the merged Timeline and the first-load blur
    // skeleton were all unreachable and their assertions could never pass.
    const TimelineView = mod.TimelineView;
    if (typeof TimelineView === 'function') {
      html += '\n<!--timeline-->' + renderToStaticMarkup(jsx(TimelineView, { data }));
    }
    const RoutesView = mod.RoutesView;
    if (typeof RoutesView === 'function') {
      html += '\n<!--routes-->' + renderToStaticMarkup(jsx(RoutesView, { data }));
    }
    const OverviewView = mod.OverviewView;
    if (typeof OverviewView === 'function') {
      html += '\n<!--overview-->' + renderToStaticMarkup(jsx(OverviewView, { data, onJump: () => {} }));
    }
    // The empty first-load skeleton: `data` absent is exactly the state the blur is for.
    const PanelSurface = mod.PanelSurface;
    if (typeof PanelSurface === 'function') {
      html += '\n<!--skeleton-->' + renderToStaticMarkup(
        jsx(PanelSurface, { data: null, children: jsx('div', { children: 'skeleton' }) }));
    }
  } catch (e) {
    cleanup();
    console.log('RENDER THREW: ' + e.message);
    process.exit(2);
  }
  cleanup();
  // The tests read the rendered HTML from ORCH_CONFIG_DUMP. Without this the harness printed only a
  // summary, the file never existed, and every render-based assertion failed in setUpClass with an
  // empty stderr — a harness that "passes" while the UI bench is blind.
  const _dump = process.env.ORCH_CONFIG_DUMP;
  if (_dump) {
    try {
      require('node:fs').writeFileSync(_dump, html, 'utf8');
    } catch (e) {
      console.error('dump failed: ' + e.message);
      process.exit(3);
    }
  }
  const count = (t) => (html.match(new RegExp('<' + t + '[ >/]', 'g')) || []).length;
  console.log(JSON.stringify({bytes: html.length, inputs: count('input'), selects: count('select'),
    textareas: count('textarea'), buttons: count('button'),
    leaks: /undefined|NaN/.test(html),
    sections: ['Routing','Guardrails','Telemetry','Editing'].filter((h)=>html.includes(h))}));
})();
