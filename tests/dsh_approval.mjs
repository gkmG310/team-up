// Runs official DSH tools/pipeline and MCP SDK as Electron-as-Node.
import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import { pathToFileURL } from 'node:url'

const [candidate, work, python, mode] = process.argv.slice(2)
const shared = mode === 'shared'
const sdkDir = path.join(path.dirname(process.execPath), 'resources', 'app.asar', 'dsh', 'node_modules', '@deepseek-ai')
const load = (name) => import(pathToFileURL(path.join(sdkDir, name)))
const { Context, Service } = await load('cordis/lib/index.js')
const { ToolsService } = await load('dsh-tools/lib/index.js')
const { ToolExecutionPipeline } = await load('dsh-tools/lib/pipeline.js')
const plugin = await import(pathToFileURL(path.join(candidate, 'hosts', 'dsh', 'plugin', 'index.js')))
const info = path.join(work, 'case.json')
const log = path.join(work, 'calls.jsonl')
fs.mkdirSync(work, { recursive: true })

class PromptStub extends Service {
  constructor(ctx) { super(ctx, 'systemPrompt') }
  tools() {}
}
const app = new Context()
await app.plugin(PromptStub)
await app.plugin(ToolsService)
const pipeline = new ToolExecutionPipeline(app)
// Exercise rejection in the packaged pipeline with a controlled policy decision.
app.tools.guard((exec) => exec.callId !== 'policy-deny' ? undefined : {
  reason: 'fixture policy blocked dispatch', info: { name: 'isolated-policy', code: 'NATIVE_POLICY_DENIED' },
})

const handle = await app.plugin(plugin, {
  approvalPilot: true,
  sharedLedgerPilot: shared,
  targetSessionId: 'fixture-dsh',
  toolsManifest: path.join(candidate, 'mcp', 'tools.json'),
  mcpClientModuleUrl: pathToFileURL(path.join(sdkDir, 'dsh-mcp-client', 'lib', 'index.js')).href,
  mcp: {
    transport: 'stdio', serverName: 'trisession', command: python,
    args: ['-B', path.join(candidate, 'tests', 'approval_mcp_stdio_fixture.py'), info, ...(shared ? ['shared'] : [])],
    cwd: candidate,
    env: {
      PYTHONPATH: path.join(candidate, 'src'), PYTHONIOENCODING: 'utf-8',
      TRISESSION_CONNECTION_PROOF: 'a'.repeat(64), TRISESSION_CONNECTION_ID: 'approval-fixture',
    },
  },
})
try {
  const registered = [...app.tools.definitions()].map(x => x.name)
    .filter(x => x.startsWith('mcp__trisession__'))
  assert.equal(registered.length, shared ? 5 : 4)
  assert.equal(registered.some(x => x.endsWith('send_message')), shared)
  const { taskId, artifact } = JSON.parse(fs.readFileSync(info, 'utf8'))
  const run = async (agent, rawName, callId, args) => {
    const signal = new AbortController().signal
    const toolSet = await app.tools.resolve({ agent, signal, modelSelection: {} })
    const prep = await pipeline.prepare({
      callId, name: 'mcp__trisession__' + rawName, arguments: args, agent, signal, toolSet,
    })
    const outcome = prep.kind === 'dispatch' ? await pipeline.dispatch(prep.exec) : prep
    return outcome.result
  }
  const worker = { id: 'fixture-dsh' }
  const wrong = await run({ id: 'wrong-session' }, 'trisession_claim_task', 'wrong-session-call', { taskId })
  assert.equal(wrong.isError, true)
  const denied = await run(worker, 'trisession_claim_task', 'policy-deny', { taskId })
  assert.equal(denied.isError, true)
  assert.equal(fs.existsSync(log) ? fs.readFileSync(log, 'utf8').includes('approval_request') : false, false)
  const listed = await run(worker, 'trisession_list_tasks', 'list-a', { taskId })
  assert.equal(Boolean(listed.isError), false, JSON.stringify(listed.error || {}))
  const claim = await run(worker, 'trisession_claim_task', 'claim-a', { taskId })
  assert.equal(Boolean(claim.isError), false, JSON.stringify(claim.error || {}))
  const claimReceiptId = claim.value.structuredContent.claimReceiptId
  if (shared) {
    const wrongMessage = await run({ id: 'wrong-session' }, 'trisession_send_message', 'wrong-send',
      { taskId, toRole: 'codex', kind: 'question', body: 'fixture message' })
    assert.equal(wrongMessage.isError, true)
    const message = await run(worker, 'trisession_send_message', 'send-a',
      { taskId, toRole: 'codex', kind: 'question', body: 'fixture message' })
    assert.equal(Boolean(message.isError), false, JSON.stringify(message.error || {}))
    assert.equal(message.value.structuredContent.recovered, true)
    assert.equal(message.value.structuredContent.state, 'inbox_committed')
    assert.match(message.value.structuredContent.messageId, /^M-/)
  }
  const submit = await run(worker, 'trisession_submit_result', 'submit-a', {
    taskId, claimReceiptId, summary: 'fixture', assertions: [{ name: 'fixture', passed: true }],
    evidence: [artifact], artifacts: [artifact],
  })
  assert.equal(Boolean(submit.isError), false, JSON.stringify(submit.error || {}))
  assert.equal(submit.value.structuredContent.state, 'accepted')
  assert.equal(submit.value.structuredContent.recovered, true)
  const calls = fs.readFileSync(log, 'utf8').trim().split('\n').map(JSON.parse)
  assert.equal(calls.filter(call => call.method === 'approval_request').length, shared ? 4 : 3)
  assert.equal(calls.filter(call => call.method === 'approval_status').length, shared ? 4 : 3)
  assert.equal(calls.filter(call => call.method === 'tools/call').length, shared ? 4 : 3)
  fs.writeFileSync(path.join(work, 'result.json'), JSON.stringify({
    ok: true, runId: process.env.TRISESSION_RUN_ID || 'isolated-dsh-approval',
    wrongSessionCalls: 0, deniedPolicyCalls: 0, list: 1, claim: 1, submit: 1, submitRecovered: 1,
    scope: 'isolated_official_pipeline_with_synthetic_host_and_approval',
    shared, ...(shared ? { message: 1, messageRecovered: 1, wrongSessionMessageCalls: 0 } : {})
  }))
  console.log('PASS packaged DSH: wrong session 0, denied policy 0, list 1, claim 1, submit 1, receipt readback 1')
} finally {
  await handle.dispose()
}
