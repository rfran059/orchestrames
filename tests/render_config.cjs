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
    tiers: [{name:'qwen4',provider:'custom:basalt'},{name:'swift',provider:'custom:basalt'},
            {name:'flint',provider:'commandcode'},{name:'beam',provider:'commandcode'},
            {name:'deepseek',provider:'commandcode'},{name:'sol',provider:'openai-codex'}],
    free_tier_monthly_cap: {flint: 1000, beam: 1000},
    // flint/beam are per DAY, so the cap column must say so. Without this the harness could
    // never catch a 'Monthly cap' label on a daily-capped tier.
    free_tier_cap_period: {flint: 'day', beam: 'day', solar: 'month'},
    offline_role_tiers: {scout:'flint',worker:'flint',coder:'beam',thinker:'beam',specialist:'beam',reviewer:'beam'},
    role_default_tiers: {scout:'qwen4',worker:'qwen4',coder:'qwen4',thinker:'beam',specialist:'deepseek',reviewer:'deepseek'},
    escalation: {local_fail_threshold: 2, deepseek_fail_threshold: 2},
    escalation_ladder: ['qwen4','beam','deepseek'],
    max_parallel_subagents: 8, default_tier: 'qwen4', local_context_window: 262144,
    free_tier_cap_overflow: 'deepseek',
    basalt_health_url: 'http://127.0.0.1:8081/v1/models', basalt_probe_timeout_s: 0.75,
    basalt_probe_ttl_s: 15, local_offline_tier: 'flint', pass_context_length_in_route: false,
    edit_tools: ['write_file'], shell_tools: ['terminal'],
    sol_budget_per_day: 0, sol_budget_per_week: 0, served_models: ['qwen4-35b-a3b-256k'],
    telemetry: {cache_ttl_seconds:300,soft_compact_ratio:0.72,hard_compact_ratio:0.88,
                loop_guard_enabled:true,task_escalation_enabled:true,loop_repeat_threshold:3,
                loop_oscillation_window:6,rolling_window_seconds:86400,warn_cache_hit_rate:0.4,
                primary_label:'Sol',paid_model_patterns:['sol','deepseek'],primary_model_patterns:['sol']}
  },
  capacity: {max_parallel_subagents:8,local_ceiling:1,local_exclusive:true,
             exclusive_tiers:['qwen4','swift'],queues_beyond_slots:7,overflow_targets:['beam','deepseek','flint']},
  health: {checks: [], passed: 0, failed: 0, status: 'ok'},
  routes: [], dispatches: {}, budget: {}, gates: {}, overview: {}, timeline: [],
  roles: [{role:'scout',tier:'qwen4',tasks:2,intended_tier:'qwen4',matches_intended:true,tier_counts:{qwen4:2},reroutes:0,escalations:0}],
  aux_routes: [
    {task:'compression',label:'Compaction',purpose:'Summarises the conversation when the window fills.',provider:'commandcode',model:'stealth/glyph-cluster:free',inherits:false,calls:4,last_model:'stealth/glyph-cluster:free',configured:true},
    {task:'judge_sol',label:'Judge (Sol)',purpose:'Release gate.',provider:'openai-codex',model:'gpt-6.2-sol',inherits:false,calls:1,last_model:'gpt-6.2-sol',configured:true},
    {task:'judge_fallback',label:'Judge (fallback)',purpose:'Release gate when Sol is unavailable.',provider:'commandcode',model:'deepseek/deepseek-v4.1-flash',inherits:false,calls:0,last_model:'',configured:true},
    {task:'approval',label:'Approval',purpose:'Auto-approves or escalates a tool call.',provider:'commandcode',model:'deepseek/deepseek-v4.1-flash',inherits:false,calls:1340,last_model:'deepseek/deepseek-v4.1-flash',configured:true},
    {task:'vision',label:'Vision',purpose:'Image understanding.',provider:'auto',model:'<inherits main provider>',inherits:true,calls:192,last_model:'deepseek/deepseek-v4.1-flash',configured:true},
    {task:'title_generation',label:'Title generation',purpose:'Names a conversation.',provider:'auto',model:'<inherits main provider>',inherits:true,calls:7,last_model:'',configured:false}
  ]
};

(async () => {
  let html;
  try {
    const mod = await import(pathToFileURL(tmpPlugin).href);
    const ConfigView = mod.ConfigView;
    if (typeof ConfigView !== 'function') {
      throw new Error('ConfigView not exported from real plugin');
    }
    html = renderToStaticMarkup(jsx(ConfigView, { data, onSave: async () => ({ok:true}) }));
  } catch (e) {
    cleanup();
    console.log('RENDER THREW: ' + e.message);
    process.exit(2);
  }
  cleanup();
  const count = (t) => (html.match(new RegExp('<' + t + '[ >/]', 'g')) || []).length;
  console.log(JSON.stringify({bytes: html.length, inputs: count('input'), selects: count('select'),
    textareas: count('textarea'), buttons: count('button'),
    leaks: /undefined|NaN/.test(html),
    sections: ['Routing','Guardrails','Telemetry','Editing'].filter((h)=>html.includes(h))}));
})();
