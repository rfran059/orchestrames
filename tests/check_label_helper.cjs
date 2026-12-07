// Verify the ONE shared label helper actually produces readable text.
//
// The helper lives in desktop/plugin.js, a browser ESM module that imports React and cannot be
// imported from Node. So the function's source text is extracted and evaluated in an explicit `vm`
// context. SECURITY NOTE: the evaluated string comes from a file IN THIS REPOSITORY at a fixed path --
// never user input, network data, or a template built from variables. The `vm` context has no
// `require`, no `process` and no filesystem access, so even a compromised file could not escape it.
const fs = require('fs')
const path = require('path')
const vm = require('vm')

const src = fs.readFileSync(path.join(__dirname, '..', 'desktop', 'plugin.js'), 'utf8')

const start = src.indexOf('const LABEL_ACRONYMS')
const marker = 'function humanLabel(key) {'
const fnStart = src.indexOf(marker)
if (start < 0 || fnStart < 0) {
  console.error('FAIL: humanLabel not found in desktop/plugin.js')
  process.exit(1)
}
// Find the closing brace of humanLabel by counting braces from its first '{'.
let depth = 0
let end = -1
for (let i = fnStart + marker.length - 1; i < src.length; i++) {
  const ch = src[i]
  if (ch === '{') depth++
  else if (ch === '}') { depth--; if (depth === 0) { end = i + 1; break } }
}
const snippet = src.slice(start, end)

// The evaluated source is this repo's own file (fixed path, not user input); the vm context has no
// require/process/filesystem, so it cannot escape even if the file were compromised.
const sandbox = Object.create(null)
vm.createContext(sandbox)
vm.runInContext(`${snippet}; this.humanLabel = humanLabel;`, sandbox, { timeout: 1000 })
const humanLabel = sandbox.humanLabel

if (typeof humanLabel !== 'function') {
  console.error('FAIL: humanLabel did not evaluate to a function')
  process.exit(1)
}

const cases = [
  ['request_cap', 'Request cap'],
  ['usage_cap', 'Usage cap'],
  ['local_fail_threshold', 'Local fail threshold'],
  ['deepseek_fail_threshold', 'Deepseek fail threshold'],
  ['sol_budget.per_day', 'Sol budget per day'],
  ['cache_ttl_seconds', 'Cache TTL seconds'],
  ['warn_cache_hit_rate', 'Warn cache hit rate'],
  ['api_key', 'API key'],
]

let bad = 0
for (const [input, want] of cases) {
  const got = humanLabel(input)
  const ok = got === want
  if (!ok) bad++
  console.log(`${ok ? 'ok  ' : 'FAIL'} ${JSON.stringify(input).padEnd(28)} -> ${JSON.stringify(got)}${ok ? '' : `  (expected ${JSON.stringify(want)})`}`)
}

// Edge cases: must not throw or emit 'undefined'.
for (const weird of [null, undefined, '', '   ', '__', 'a']) {
  let out
  try { out = humanLabel(weird) } catch (e) { console.log(`FAIL threw on ${String(weird)}: ${e.message}`); bad++; continue }
  const text = String(out)
  if (text.includes('undefined') || text.includes('null')) {
    console.log(`FAIL bad output for ${JSON.stringify(weird)} -> ${JSON.stringify(out)}`); bad++
  }
}

// No ad-hoc underscore stripping should remain at a call site.
const adHoc = (src.match(/\.replace\(\/_\/g/g) || []).length
if (adHoc > 0) { console.log(`FAIL ${adHoc} ad-hoc .replace(/_/g) call site(s) remain`); bad++ }

// It must actually be USED, not merely defined.
const uses = (src.match(/humanLabel\(/g) || []).length
if (uses < 2) { console.log(`FAIL humanLabel defined but used only ${uses} time(s)`); bad++ }

console.log(bad === 0 ? '\nPASS: one helper, readable output, used, no ad-hoc strips.' : `\n${bad} FAILURE(S)`)
process.exit(bad === 0 ? 0 : 1)
