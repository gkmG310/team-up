// DSH guard lifecycle over the unified five-tool manifest.
// Uses the packaged ToolsService/pipeline and official dsh-mcp-client in one
// isolated Cordis Context; no live Desktop/profile access.
import assert from 'node:assert/strict'
import { execFileSync } from 'node:child_process'
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'

const DSH = path.join(path.dirname(process.execPath), 'resources', 'app.asar', 'dsh', 'node_modules', '@deepseek-ai')
const here = path.dirname(fileURLToPath(import.meta.url))
const root = here
const candidate = path.resolve(root, '..')
const work = path.resolve(process.argv[2] || path.join(root, 'work-dsh'))
const runId = process.env.TRISESSION_RUN_ID || 'dsh-lifecycle-run'
const caseInfo = JSON.parse(fs.readFileSync(path.join(work, 'case.json'), 'utf8'))
const observerLog = path.join(work, 'evidence', 'dsh-observer.jsonl')
fs.mkdirSync(path.dirname(observerLog), { recursive: true })
fs.rmSync(observerLog, { force: true })

const mod = (p) => import(pathToFileURL(path.join(DSH, p)))
const { Context, Service } = await mod('cordis/lib/index.js')
const { ToolsService } = await mod('dsh-tools/lib/index.js')
const { ToolExecutionPipeline } = await mod('dsh-tools/lib/pipeline.js')
const manager = (await mod('dsh-mcp-manager/lib/index.js')).default
const plugin = await import(pathToFileURL(path.join(candidate, 'hosts', 'dsh', 'plugin', 'index.js')))

class PromptStub extends Service {
  constructor(ctx) { super(ctx, 'systemPrompt') }
  tools() {}
}

const rawTools = ['trisession_list_tasks', 'trisession_claim_task', 'trisession_submit_result',
                  'trisession_send_message', 'trisession_read_inbox']
const publicName = (raw) => `mcp__trisession__${raw}`
const validArgs = (raw, taskId) => raw === 'trisession_list_tasks' ? {}
  : raw === 'trisession_claim_task' ? { taskId }
  : raw === 'trisession_submit_result' ? { taskId, claimReceiptId: 'CLM-synthetic', summary: 'synthetic', artifacts: [] }
  : raw === 'trisession_send_message' ? { taskId, toRole: 'kimi', kind: 'question', body: 'synthetic' }
  : { taskId }
const agentA = { id: 'sess-dsh-A' }
const agentB = { id: 'sess-kimi-code-A' }
const callId = () => `dsh-${Date.now()}-${Math.random().toString(16).slice(2)}`
const signal = () => new AbortController().signal

function records() {
  if (!fs.existsSync(observerLog)) return []
  return fs.readFileSync(observerLog, 'utf8').trim().split('\n').filter(Boolean).map(JSON.parse)
}
function observerCount() {
  return records().filter((r) => r.method === 'tools/call').length
}

function baseMcp(endpoint = 'dsh') {
  return {
    transport: 'stdio', serverName: 'trisession',
    command: caseInfo.python,
    args: ['-m', 'trisession.mcp_server',
           '--transport', 'stdio', '--endpoint', endpoint,
           '--state-dir', caseInfo.state, '--config-dir', caseInfo.config,
           '--source', 'synthetic'],
    env: {
      PYTHONPATH: path.join(candidate, 'src'), PYTHONDONTWRITEBYTECODE: '1',
      PYTHONIOENCODING: 'utf-8',
      TRISESSION_OBSERVER_LOG: observerLog,
      TRISESSION_RUN_ID: runId,
      TRISESSION_MCP_MANIFEST: path.join(candidate, 'mcp', 'tools.json'),
    },
    cwd: candidate, toolCallTimeoutMs: 60000, startupTimeoutMs: 30000,
    closeTimeoutMs: 5000, failOnStartupError: true,
  }
}
function config({ endpoint = 'dsh', target = agentA.id, hooks } = {}) {
  return {
    targetSessionId: target,
    toolsManifest: path.join(candidate, 'mcp', 'tools.json'),
    mcp: baseMcp(endpoint), hooks,
    mcpClientModuleUrl: pathToFileURL(path.join(DSH, 'dsh-mcp-client/lib/index.js')).href,
  }
}
async function makeApp() {
  const app = new Context()
  await app.plugin(PromptStub)
  await app.plugin(ToolsService)
  await app.plugin(manager, { servers: {} })
  return { app, pipe: new ToolExecutionPipeline(app) }
}
async function prepareCall(pipe, agent, raw, args, parent) {
  const currentSignal = signal()
  const toolSet = await app.tools.resolve({ agent, signal: currentSignal, modelSelection: {} })
  return pipe.prepare({ callId: callId(), name: publicName(raw), arguments: args,
    agent, parent, toolSet, signal: currentSignal })
}
async function invoke(pipe, agent, raw, args = {}, parent) {
  const before = observerCount()
  const prep = await prepareCall(pipe, agent, raw, args, parent)
  const result = prep.kind === 'dispatch' ? await pipe.dispatch(prep.exec) : prep.result
  const after = observerCount()
  return { before, after, delta: after - before, result }
}
function state(result) {
  const value = result && result.result ? result.result : result
  if (!value) return {}
  if (value.isError) return { isError: true, code: value.error?.info?.code }
  return { isError: false }
}

const cases = []
function check(name, condition, detail) {
  cases.push({ name, passed: Boolean(condition), detail })
  assert.equal(Boolean(condition), true, `${name}: ${JSON.stringify(detail)}`)
}

const { app, pipe } = await makeApp()
let handle = await app.plugin(plugin, config())
const names = [...app.tools.definitions()].map((d) => d.name)
  .filter((name) => name.startsWith('mcp__trisession__'))
check('five public tools', names.length === 5
      && rawTools.every((raw) => names.includes(publicName(raw))), names)

const normal = await invoke(pipe, agentA, 'trisession_list_tasks', {})
check('A normal list +1', normal.delta === 1 && !state(normal.result).isError, normal)

// Old prepared reference survives a public unload/remount but must be denied.
const oldPrep = await prepareCall(pipe, agentA, rawTools[0], {})
await handle.dispose()
handle = await app.plugin(plugin, config())
const old = await pipe.dispatch(oldPrep.exec)
check('old prepared denied after remount', state(old.result).isError === true
      && observerCount() === normal.after, {
        state: state(old.result), before: normal.after, after: observerCount(),
      })

// Three public unload/remount rounds: all five tools for A and B stay unavailable.
for (let round = 1; round <= 3; round += 1) {
  await handle.dispose()
  const before = observerCount()
  for (const agent of [agentA, agentB]) {
    for (const raw of rawTools) {
      const attempt = await invoke(pipe, agent, raw, validArgs(raw, caseInfo.task))
      check(`round ${round} ${agent.id} ${raw} denied`, state(attempt.result).isError === true
            && attempt.delta === 0, attempt)
    }
  }
  check(`round ${round} unloaded delta 0`, observerCount() === before,
        { before, after: observerCount() })
  handle = await app.plugin(plugin, config())
  const a = await invoke(pipe, agentA, 'trisession_list_tasks', {})
  const b = await invoke(pipe, agentB, 'trisession_list_tasks', {})
  check(`round ${round} A recovery +1`, a.delta === 1 && !state(a.result).isError, a)
  check(`round ${round} B stays denied`, b.delta === 0 && state(b.result).isError, b)
}

// Establish valid current receipts in this same fixture; use them at all three barriers.
const aClaim = await invoke(pipe, agentA, rawTools[1], { taskId: caseInfo.task })
assert.equal(state(aClaim.result).isError, false)
const received = (run) => JSON.parse((run.result.result || run.result).content[0].text)
const aReceipt = received(aClaim).claimReceiptId
assert.ok(aReceipt)
await handle.dispose()
handle = await app.plugin(plugin, config({ endpoint: 'kimicode', target: agentB.id }))
const bClaim = await invoke(pipe, agentB, rawTools[1], { taskId: caseInfo.task })
assert.ok(received(bClaim).claimReceiptId)
await handle.dispose()
handle = await app.plugin(plugin, config())

function deferred() {
  let release
  const promise = new Promise((resolve) => { release = resolve })
  return { promise, release }
}
function submission(taskId, receipt, role) {
  return { taskId, claimReceiptId: receipt, summary: 'isolated DSH lifecycle fixture',
    assertions: [{ name: 'verified', passed: true }],
    evidence: [{ path: caseInfo.evidence }],
    artifacts: [{ path: path.join(caseInfo.artifacts, role + '.md') }], runNo: 1 }
}
function liveArgs(raw) {
  if (raw === rawTools[2]) return submission(caseInfo.task, aReceipt, 'dsh')
  if (raw === rawTools[3]) return { taskId: caseInfo.task, toRole: 'kimicode', kind: 'question', body: 'synthetic guard evidence' }
  return validArgs(raw, caseInfo.task)
}
function prepare(raw) {
  return prepareCall(pipe, agentA, raw, liveArgs(raw))
}
function zeroThrough(before, label, outcomes, expected) {
  for (let i = 0; i < rawTools.length; i += 1) {
    const view = state(outcomes[i].result)
    check(`${label} ${rawTools[i]}`, view.isError === true && view.code === expected,
          { code: view.code, expected, before, after: observerCount() })
  }
  check(`${label} observer 0`, observerCount() === before, { before, after: observerCount() })
}

let phasesBefore = observerCount()
const preArrivals = deferred()
const preRelease = deferred()
let preCount = 0
const stopPreGate = app.on('tools/pre-execute', async (exec, next) => {
  if (exec.name.startsWith('mcp__trisession__')) {
    if (++preCount === 5) preArrivals.release()
    await preRelease.promise
  }
  return next()
})
const beforeGuard = rawTools.map(prepare)
await preArrivals.promise
await handle.dispose()
handle = await app.plugin(plugin, config())
preRelease.release()
const guardResults = await Promise.all(beforeGuard)
stopPreGate()
assert.ok(guardResults.every((outcome) => outcome.kind !== 'dispatch'))
zeroThrough(phasesBefore, 'waiting before guard across remount', guardResults, 'ADMISSION_MISSING')

phasesBefore = observerCount()
const prepared = await Promise.all(rawTools.map(prepare))
assert.ok(prepared.every((outcome) => outcome.kind === 'dispatch'))
await handle.dispose()
handle = await app.plugin(plugin, config())
const dispatchResults = await Promise.all(prepared.map((outcome) => pipe.dispatch(outcome.exec)))
zeroThrough(phasesBefore, 'prepared calls across remount', dispatchResults, 'ADMISSION_MISSING')

await handle.dispose()
const sendArrivals = deferred()
const sendRelease = deferred()
let sendCount = 0
let pendingAfterRevocation = -1
handle = await app.plugin(plugin, config({ hooks: {
  beforeSend: async () => {
    if (++sendCount === 5) sendArrivals.release()
    await sendRelease.promise
  },
  afterDispatch: (pending) => { pendingAfterRevocation = pending },
} }))
phasesBefore = observerCount()
const beforeSend = await Promise.all(rawTools.map(prepare))
assert.ok(beforeSend.every((outcome) => outcome.kind === 'dispatch'))
const sendResults = beforeSend.map((outcome) => pipe.dispatch(outcome.exec))
await sendArrivals.promise
await handle.dispose()
handle = await app.plugin(plugin, config())
sendRelease.release()
zeroThrough(phasesBefore, 'before stdio across remount', await Promise.all(sendResults), 'LIFECYCLE_REVOKED')
check('revoked execution count returns to zero', pendingAfterRevocation === 0, { pendingAfterRevocation })
// A later host wrapper may also await. The retained registration remains
// invalid when dispatch eventually reaches the actual MCP tool body.
await handle.dispose()
const passedOuter = new WeakSet()
handle = await app.plugin(plugin, config({ hooks: { beforeSend: (exec) => passedOuter.add(exec) } }))
const downstreamArrivals = deferred()
const downstreamRelease = deferred()
let downstreamCount = 0
const removeDownstream = app.on('tools/execute', async (exec, next) => {
  if (exec.name.startsWith('mcp__trisession__')) {
    assert.ok(passedOuter.has(exec), 'barrier must be downstream of the guard')
    if (++downstreamCount === 5) downstreamArrivals.release()
    await downstreamRelease.promise
  }
  return next()
})
phasesBefore = observerCount()
const downstreamPrepared = await Promise.all(rawTools.map(prepare))
assert.ok(downstreamPrepared.every((result) => result.kind === 'dispatch'))
const downstreamCalls = downstreamPrepared.map((result) => pipe.dispatch(result.exec))
await downstreamArrivals.promise
await handle.dispose()
handle = await app.plugin(plugin, config())
downstreamRelease.release()
const downstreamResults = await Promise.all(downstreamCalls)
removeDownstream()
for (let i = 0; i < rawTools.length; i += 1) {
  const outcome = state(downstreamResults[i].result)
  check(`downstream host wrapper across remount ${rawTools[i]}`,
    outcome.isError === true && observerCount() === phasesBefore,
    { outcome, before: phasesBefore, after: observerCount() })
}
const missingSelection = await pipe.prepare({ callId: callId(), name: publicName(rawTools[0]),
  arguments: {}, agent: agentA, signal: signal() })
check('protected call without host tool selection denied', missingSelection.kind !== 'dispatch'
  && state(missingSelection.result).code === 'SELECTION_REQUIRED',
  state(missingSelection.result))

const partial = await prepare(rawTools[0])
for (const raw of rawTools) {
  const noIdentity = await invoke(pipe, undefined, raw, liveArgs(raw))
  check(`missing identity ${raw}`, state(noIdentity.result).code === 'CALLER_ID_MISSING'
        && noIdentity.delta === 0, state(noIdentity.result))
  const nested = await invoke(pipe, agentA, raw, liveArgs(raw), partial.exec)
  check(`nested ${raw}`, state(nested.result).code === 'TARGET_SESSION_ONLY'
        && nested.delta === 0, state(nested.result))
}
const removeUnrelated = app.tools.register({
  name: 'isolated_local_check', schema: { type: 'object' }, description: 'synthetic',
  output: { schema: { type: 'string' }, render: (value) => [{ type: 'text', text: value }] },
  execute: () => 'ok',
})
const unrelated = await pipe.prepare({ callId: callId(), name: 'isolated_local_check', arguments: {},
  agent: agentB, signal: signal() })
check('unrelated local tool remains available', unrelated.kind === 'dispatch'
  && !state((await pipe.dispatch(unrelated.exec)).result).isError, { kind: unrelated.kind })
removeUnrelated()

await handle.dispose()
handle = await app.plugin(plugin, config({ endpoint: 'kimicode', target: agentB.id }))
for (const raw of rawTools) {
  const denied = await invoke(pipe, agentA, raw, liveArgs(raw))
  check(`old target after A to B ${raw}`, state(denied.result).code === 'TARGET_SESSION_ONLY'
        && denied.delta === 0, state(denied.result))
}
const freshTask = caseInfo.taskSix
// 跨任务切至同工作区 taskSix 前，经公开 CLI 补记前一任务已交回尝试的停写确认
const cliEnv = {
  ...process.env,
  PYTHONPATH: path.join(candidate, 'src'),
  PYTHONDONTWRITEBYTECODE: '1',
  PYTHONIOENCODING: 'utf-8',
}
for (const stopRole of ['dsh', 'kimicode']) {
  execFileSync(caseInfo.python, [
    '-m', 'trisession.cli', '--state-dir', caseInfo.state, '--config-dir', caseInfo.config,
    '--source', 'synthetic', '--mode', 'synthetic',
    'timeout', '--task', caseInfo.task, '--role', stopRole, '--note', 'dsh-lifecycle-handoff',
  ], { cwd: candidate, env: cliEnv, stdio: 'pipe' })
  execFileSync(caseInfo.python, [
    '-m', 'trisession.cli', '--state-dir', caseInfo.state, '--config-dir', caseInfo.config,
    '--source', 'synthetic', '--mode', 'synthetic',
    'sim', 'stopped', '--role', stopRole, '--task', caseInfo.task, '--attempt', '1',
  ], { cwd: candidate, env: cliEnv, stdio: 'pipe' })
  execFileSync(caseInfo.python, [
    '-m', 'trisession.cli', '--state-dir', caseInfo.state, '--config-dir', caseInfo.config,
    '--source', 'synthetic', '--mode', 'synthetic',
    'stop-confirm', '--task', caseInfo.task, '--role', stopRole, '--attempt', '1',
    '--evidence', `dsh-lifecycle-stop-${stopRole}`, '--children-stopped',
    '--children-evidence', `dsh-lifecycle-child-${stopRole}`,
  ], { cwd: candidate, env: cliEnv, stdio: 'pipe' })
}
const bList = await invoke(pipe, agentB, rawTools[0], { taskId: freshTask })
const bFresh = await invoke(pipe, agentB, rawTools[1], { taskId: freshTask })
const bSubmit = await invoke(pipe, agentB, rawTools[2],
                            submission(freshTask, received(bFresh).claimReceiptId, 'kimicode'))
check('new target B list claim submit', [bList, bFresh, bSubmit].every((op) =>
  op.delta === 1 && !state(op.result).isError) && received(bSubmit).state === 'accepted',
  { list: bList.delta, claim: bFresh.delta, submit: bSubmit.delta, state: received(bSubmit).state })

await handle.dispose()
await app.fiber.dispose()
const report = {
  ok: cases.every((c) => c.passed),
  candidate,
  work,
  runId,
  cases,
  fixtures: { aReceipt, task: caseInfo.task, recipient: "kimicode" },
  observer: { total: observerCount(), records: records() },
}
fs.writeFileSync(path.join(work, 'evidence', 'dsh-lifecycle-result.json'),
                 JSON.stringify(report, null, 2), 'utf8')
console.log(JSON.stringify({ ok: report.ok, cases: cases.length, observer: report.observer }, null, 2))
process.exitCode = report.ok ? 0 : 1
