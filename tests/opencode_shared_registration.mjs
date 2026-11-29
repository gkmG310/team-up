import assert from 'node:assert/strict'
import { mkdtempSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join, resolve } from 'node:path'
import { setTimeout as delay } from 'node:timers/promises'
import plugin from '../hosts/opencode/plugin/index.js'
import { startWakeBridge } from '../hosts/opencode/plugin/wake.js'

const root = mkdtempSync(join(tmpdir(), 'teamup-oc-guard-'))
const connectionFile = join(root, 'connection.json')
writeFileSync(connectionFile, JSON.stringify({ connectionId: 'OC-' + 'a'.repeat(24), connectionProof: 'b'.repeat(64) }))
for (const shared of [false, true]) {
  const tools = new Map()
  let assertions = 0
  const ctx = {
    options: { enabled: true, source: 'real', hostVersion: '2.4.2', sharedLedgerPilot: shared,
      connectionFile, targetSessionId: 'target', targetProjectId: 'project', targetDirectory: root,
      pythonExe: process.execPath, stateDir: root, configDir: root },
    location: { project: { id: 'project' }, directory: root },
    session: { get: async () => ({ id: 'target', projectID: 'project', location: { directory: root } }) },
    permission: { assert: async () => { assertions++ } },
    tool: { transform: async (fn) => { fn({ add: (tool) => tools.set(tool.name, tool) }); return { dispose: async () => {} } } },
  }
  const stop = await plugin.setup(ctx)
  assert.equal(tools.has('trisession_send_message'), shared)
  if (shared) {
    const result = await tools.get('trisession_send_message').execute(
      { taskId: 'T-fixture', toRole: 'codex', kind: 'question', body: 'fixture' },
      { sessionID: 'other', messageID: 'message', id: 'call', signal: new AbortController().signal })
    assert.match(result.content, /仅绑定/)
    assert.equal(assertions, 0)
  }
  await stop()
}
console.log('PASS: shared tool gated; wrong session stops before permission or coordinator')

// Exercise the production wake worker with supplied native SDK and pipe fixtures.
const installed = 'old-session'
const target = 'new-session'
const requestId = 'rebind-' + 'a'.repeat(32)
const committed = { ok: true, sessionId: target, generation: '2', connectionId: 'OC-' + 'c'.repeat(24) }
let binding = { ok: true, sessionId: installed, generation: '1', candidate: { requestId, sessionId: target } }
let candidateAllowed = false
const nativeReads = []
const confirmations = []
async function waitUntil(predicate) {
  for (let i = 0; i < 150 && !predicate(); i++) await delay(30)
  assert.ok(predicate(), 'expected live worker transition')
}

async function runBridge() {
  const lifetime = new AbortController()
  const adopted = []
  const health = []
  const options = { source: 'real', sessionRebind: true, targetSessionId: installed, targetDirectory: root,
    hostVersion: '2.4.2', wake: { enabled: true, nativeDb: join(root, 'fixture.sqlite3'),
      host: 'opencode-desktop', account: 'fixture' } }
  const ctx = {
    session: { hook: async () => ({ dispose: async () => {} }), wait: async () => {} },
    event: { subscribe: ({ signal }) => (async function* () {
      if (!signal.aborted) await new Promise((done) => signal.addEventListener('abort', done, { once: true }))
    })() },
  }
  const pipe = async (op, payload) => {
    assert.equal(op, 'opencode_health')
    health.push(payload.session_id)
    return { ok: false } // No task is reserved during the test.
  }
  pipe.installed = async (op, payload) => {
    if (op === 'opencode_binding') return binding
    assert.equal(op, 'opencode_rebind')
    confirmations.push(payload)
    return { ok: true }
  }
  pipe.adopt = (epoch) => adopted.push(epoch)
  const stop = await startWakeBridge(ctx, options, async (session = options.targetSessionId) => {
    nativeReads.push(session)
    return session === installed || candidateAllowed
  }, lifetime.signal, pipe)
  return { options, adopted, health, stop: async () => { lifetime.abort(); await stop() } }
}

const live = await runBridge()
try {
  await waitUntil(() => nativeReads.includes(target))
  assert.deepEqual(confirmations, [])
  assert.equal(live.options.targetSessionId, installed)
  candidateAllowed = true
  await waitUntil(() => confirmations.length === 1)
  assert.deepEqual(confirmations[0], { request_id: requestId, session_id: target, host_version: '2.4.2' })
  assert.equal(live.options.targetSessionId, installed)
  binding = committed
  await waitUntil(() => live.health.includes(target))
  assert.deepEqual(live.adopted, [committed])
  assert.equal(live.options.targetSessionId, target)
} finally {
  await live.stop()
}
const restarted = await runBridge()
try {
  await waitUntil(() => restarted.health.includes(target))
  assert.deepEqual(restarted.adopted, [committed])
  assert.ok(restarted.health.every((id) => id === target))
} finally {
  await restarted.stop()
}
console.log('PASS: OpenCode validates a new native target before confirmation and resumes only the committed epoch on restart')
