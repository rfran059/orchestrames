const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const test = require('node:test')
const vm = require('node:vm')

const source = fs.readFileSync(process.env.ORCH_DESKTOP_PLUGIN || path.join(__dirname, '../desktop/plugin.js'), 'utf8')
const start = source.indexOf('function OrchestratePage({ ctx })')
const end = source.indexOf('  const health = data?.health', start)
assert.ok(start >= 0 && end > start, 'OrchestratePage callbacks were not found')
const deferred = () => {
  let resolve
  const promise = new Promise((done) => { resolve = done })
  return { promise, resolve }
}

test('an overview poll started before a save cannot replace its newer readback', async () => {
  const reads = []
  let displayed = null
  const ctx = { rest(route, request) {
    if (route === '/setting') {
      assert.equal(request.body.key, 'alias_thinking')
      return Promise.resolve({ ok: true })
    }
    assert.equal(route, '/overview')
    const read = deferred()
    reads.push(read)
    return read.promise
  } }
  const setters = [() => {}, (value) => { displayed = value }, () => {}, () => {}, () => {}]
  const panel = vm.runInNewContext(source.slice(start, end) + '\nreturn { load, saveSetting }\n}\nOrchestratePage({ ctx })', {
    ctx, useState: (initial) => [initial, setters.shift()], useRef: (current) => ({ current }),
    useCallback: (fn) => fn, useEffect: () => {},
  })
  const oldPoll = panel.load()
  const save = panel.saveSetting('alias_thinking', { alias: 'ember', thinking: 'high' })
  await new Promise((done) => setImmediate(done))
  assert.equal(reads.length, 2)
  reads[1].resolve({ settings: { thinking: 'high' } })
  assert.equal((await save).ok, true)
  assert.equal(displayed.settings.thinking, 'high')
  reads[0].resolve({ settings: { thinking: 'low' } })
  await oldPoll
  assert.equal(displayed.settings.thinking, 'high')
})
