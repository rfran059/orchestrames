/* Render EVERY view of the live plugin.js with the real React runtime and dump the markup,
 * so requirement checks read actual output instead of trusting a status label.
 *
 * The Config harness rewrites imports to stub modules; reuse the same technique and expose all
 * views. Real `react/jsx-runtime` + `renderToStaticMarkup`, so `jsx(type, props)` puts children in
 * props where they belong (a hand-rolled stub silently empties every child — see the skill note).
 *
 * Usage: node tests/render_all_views.cjs [outdir]
 */
const fs = require('fs');
const os = require('os');
const path = require('path');
const { createRequire } = require('module');

const repo = path.resolve(__dirname, '..');
const outdir = process.argv[2] || path.join(os.tmpdir(), 'orch_views');

// The same React install the Config harness uses (env override honoured).
const NM = process.env.HERMES_NODE_MODULES
  || 'C:/Users/rbf70/AppData/Local/hermes/hermes-agent/web/node_modules';
try {
  createRequire(path.join(NM, 'x.js')).resolve('react');
} catch (e) {
  console.error('NO_REACT at ' + NM + ': ' + e.message);
  process.exit(3);
}

const { renderToStaticMarkup } = require(path.join(NM, 'react-dom/server'));
const { jsx, jsxs } = require(path.join(NM, 'react/jsx-runtime'));

const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'orchviews_'));
const stubReact = path.join(tmp, 'react.mjs');
fs.writeFileSync(stubReact, `
export const useState = (init) => [typeof init === 'function' ? init() : init, () => {}];
export const useEffect = () => {};
export const useMemo = (fn) => fn();
export const useCallback = (fn) => fn;
export const useRef = (v) => ({ current: v });
`);
const stubSdk = path.join(tmp, 'sdk.mjs');
fs.writeFileSync(stubSdk, `
const passthrough = (props) => props.children;
export const Button = passthrough;
export const Popover = passthrough;
export const PopoverContent = passthrough;
export const PopoverTrigger = passthrough;
export const Separator = () => null;
export const PALETTE_AREA = 'palette';
export const ROUTES_AREA = 'routes';
export const SIDEBAR_NAV_AREA = 'nav';
export const STATUSBAR_AREAS = {};
`);

const pluginPath = path.join(repo, 'desktop', 'plugin.js');
let src = fs.readFileSync(pluginPath, 'utf8');
const reactUrl = 'file://' + path.join(NM, 'react', 'jsx-runtime.js').replace(/\\/g, '/');
src = src.replace(/^import \{ jsx, jsxs \} from 'react\/jsx-runtime'$/m,
  `import { jsx, jsxs } from '${reactUrl}'`);
src = src.replace(/^import \{ useCallback, useEffect, useMemo, useRef, useState \} from 'react'$/m,
  `import { useCallback, useEffect, useMemo, useRef, useState } from './react.mjs'`);
src = src.replace(/import\s*\{\s*\n\s*Button[\s\S]*?@hermes\/plugin-sdk'/,
  `import { Button, Popover, PopoverContent, PopoverTrigger, PALETTE_AREA, ROUTES_AREA, Separator, SIDEBAR_NAV_AREA, STATUSBAR_AREAS } from './sdk.mjs'`);
// plugin.js already exports four of these; re-exporting them is a SyntaxError. Only add the rest.
const VIEWS = ['OverviewView', 'RoutesView', 'TimelineView', 'BudgetView', 'HealthView', 'ConfigView'];
const ALREADY = new Set(['OverviewView', 'RoutesView', 'TimelineView', 'PanelSurface']);
const EXTRA = VIEWS.filter((v) => !ALREADY.has(v));
src += `\nexport { ${EXTRA.join(', ')} };\n`;
const entry = path.join(tmp, 'entry.mjs');
fs.writeFileSync(entry, src);

// A fixture with one value from every class the views branch on.
const data = JSON.parse(fs.readFileSync(path.join(repo, 'tests', 'views_fixture.json'), 'utf8'));

(async () => {
  const mod = await import('file://' + entry.replace(/\\/g, '/'));
  fs.mkdirSync(outdir, { recursive: true });
  const report = {};
  for (const name of VIEWS) {
    const fn = mod[name];
    if (typeof fn !== 'function') { report[name] = 'MISSING'; continue; }
    try {
      const html = renderToStaticMarkup(jsx(fn, { data, probe: { online: true }, onSave: () => {}, onRemedy: () => {}, onJump: () => {} }));
      fs.writeFileSync(path.join(outdir, name + '.html'), html);
      report[name] = html.length;
    } catch (e) {
      report[name] = 'THREW: ' + e.message;
    }
  }
  console.log(JSON.stringify(report));
  fs.rmSync(tmp, { recursive: true, force: true });
})();
