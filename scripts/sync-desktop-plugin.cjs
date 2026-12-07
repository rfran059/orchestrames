#!/usr/bin/env node
/**
 * Sync desktop/plugin.js into the copy Hermes Desktop actually loads.
 *
 * WHY THIS EXISTS
 * ---------------
 * `desktop/plugin.js` is the source, but the Hermes Desktop UI does not import it. Its loader copies
 * the file to `$HERMES_HOME/desktop-plugins/<name>/plugin.js` and the **Electron process** evaluates
 * THAT copy. Two consequences cost the operator a full day of invisible work:
 *
 *   1. Restarting the python gateway does NOT reload the UI. Only a restart of the Desktop app does.
 *   2. A stale deployed copy silently shadows correct source. Every test can pass, the source can be
 *      right, and the operator still sees the old panel.
 *
 * SO: after editing desktop/plugin.js, run this, then RESTART HERMES DESKTOP (quit fully, reopen).
 * `--check` exits non-zero when the deployed copy is stale, so CI or a hook can catch it.
 */
'use strict';

const fs = require('fs');
const path = require('path');

const HERE = __dirname;
const SOURCE = path.join(HERE, '..', 'desktop', 'plugin.js');

// Resolve the Hermes home the same way the host does. HERMES_HOME wins; otherwise the Windows default.
const HOME = process.env.HERMES_HOME
  || (process.env.LOCALAPPDATA && path.join(process.env.LOCALAPPDATA, 'hermes'))
  || '';
if (!HOME) {
  console.error('FAIL: cannot resolve HERMES_HOME (set it explicitly)');
  process.exit(2);
}

const DEPLOYED = path.join(HOME, 'desktop-plugins', 'orchestrate', 'plugin.js');
const check = process.argv.includes('--check');

if (!fs.existsSync(SOURCE)) {
  console.error('FAIL: source missing: ' + SOURCE);
  process.exit(2);
}
if (!fs.existsSync(DEPLOYED)) {
  console.error('FAIL: deployed copy missing: ' + DEPLOYED
    + '\n  Is the desktop plugin installed? Try: hermes plugins validate ./orchestrate');
  process.exit(2);
}

const src = fs.readFileSync(SOURCE, 'utf8');
const dst = fs.readFileSync(DEPLOYED, 'utf8');

if (src === dst) {
  console.log('OK: deployed copy is identical to source (' + Buffer.byteLength(src) + ' bytes)');
  process.exit(0);
}

if (check) {
  const s = fs.statSync(SOURCE).mtime;
  const d = fs.statSync(DEPLOYED).mtime;
  console.error('STALE: deployed copy differs from source.');
  console.error('  source  : ' + s.toISOString() + '  (' + Buffer.byteLength(src) + ' bytes)');
  console.error('  deployed: ' + d.toISOString() + '  (' + Buffer.byteLength(dst) + ' bytes)');
  console.error('  fix     : node scripts/sync-desktop-plugin.cjs  then restart Hermes Desktop');
  process.exit(1);
}

fs.copyFileSync(SOURCE, DEPLOYED);
const after = fs.readFileSync(DEPLOYED, 'utf8');
if (after !== src) {
  console.error('FAIL: copy did not verify');
  process.exit(2);
}
console.log('SYNCED -> ' + DEPLOYED);
console.log('  ' + Buffer.byteLength(src) + ' bytes, verified identical');
console.log('  NOW RESTART HERMES DESKTOP (quit fully, reopen). A gateway restart does NOT reload the UI.');
