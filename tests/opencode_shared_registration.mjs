import assert from 'node:assert/strict'
import { mkdtempSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join, resolve } from 'node:path'
import plugin from '../hosts/opencode/plugin/index.js'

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
