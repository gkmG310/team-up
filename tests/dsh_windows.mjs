// Six failure windows and admission-release check for the DSH five-tool guard.
import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'

const DSH = path.join(path.dirname(process.execPath), 'resources', 'app.asar', 'dsh', 'node_modules', '@deepseek-ai')
const here = path.dirname(fileURLToPath(import.meta.url))
const candidate = path.resolve(here, '..')
const work = path.resolve(process.argv[2] || path.join(here, 'work-dsh'))
const caseInfo = JSON.parse(fs.readFileSync(path.join(work, 'case.json'), 'utf8'))
const runId = process.env.TRISESSION_RUN_ID || 'dsh-windows-run'
const observerLog = path.join(work, 'evidence', 'dsh-windows-observer.jsonl')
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
const lifecycle = JSON.parse(fs.readFileSync(path.join(work, 'evidence', 'dsh-lifecycle-result.json'), 'utf8'))
const validArgs = (raw, taskId) => raw === 'trisession_list_tasks' ? {}
  : raw === 'trisession_submit_result' ? { taskId, claimReceiptId: lifecycle.fixtures.aReceipt,
    summary: 'synthetic', assertions: [{ name: 'done', passed: true }],
    evidence: [{ path: caseInfo.evidence }],
    artifacts: [{ path: path.join(caseInfo.artifacts, 'dsh.md') }], runNo: 1 }
  : raw === 'trisession_send_message' ? { taskId, toRole: lifecycle.fixtures.recipient, kind: 'question', body: 'synthetic' }
  : { taskId }
const agentA = { id: 'sess-dsh-A' }
const callId = () => `dshwin-${Date.now()}-${Math.random().toString(16).slice(2)}`
const signal = () => new AbortController().signal

function records() {
  if (!fs.existsSync(observerLog)) return []
  return fs.readFileSync(observerLog, 'utf8').trim().split('\n').filter(Boolean).map(JSON.parse)
}
function observerCount() { return records().filter((r) => r.method === 'tools/call').length }

function mcp() {
  return {
    transport: 'stdio', serverName: 'trisession', command: caseInfo.python,
    args: ['-m', 'trisession.mcp_server', '--transport', 'stdio', '--endpoint', 'dsh',
           '--state-dir', caseInfo.state, '--config-dir', caseInfo.config,
           '--source', 'synthetic'],
    env: { PYTHONPATH: path.join(candidate, 'src'), PYTHONDONTWRITEBYTECODE: '1', PYTHONIOENCODING: 'utf-8',
           TRISESSION_OBSERVER_LOG: observerLog, TRISESSION_RUN_ID: runId,
           TRISESSION_MCP_MANIFEST: path.join(candidate, 'mcp', 'tools.json') },
    cwd: candidate, toolCallTimeoutMs: 60000, startupTimeoutMs: 30000,
    closeTimeoutMs: 5000, failOnStartupError: true,
  }
}
function config(target = 'sess-dsh-A', overrides = {}) {
  return { targetSessionId: target,
           toolsManifest: path.join(candidate, 'mcp', 'tools.json'),
           mcp: overrides.mcp || mcp(),
           mcpClientModuleUrl: pathToFileURL(path.join(DSH, 'dsh-mcp-client/lib/index.js')).href,
           hooks: overrides.hooks }
}
async function makeApp() {
  const app = new Context()
  await app.plugin(PromptStub)
  await app.plugin(ToolsService)
  await app.plugin(manager, { servers: {} })
  return { app, pipe: new ToolExecutionPipeline(app) }
}
async function invoke(app, pipe, raw, args = {}) {
  const before = observerCount()
  const currentSignal = signal()
  const toolSet = await app.tools.resolve({ agent: agentA, signal: currentSignal, modelSelection: {} })
  const prep = await pipe.prepare({ callId: callId(), name: publicName(raw),
                                    arguments: args, agent: agentA, signal: currentSignal, toolSet })
  const result = prep.kind === 'dispatch' ? await pipe.dispatch(prep.exec) : prep.result
  const after = observerCount()
  const payload = result?.result ?? result
  return { before, after, delta: after - before, stage: prep.kind,
    isError: Boolean(payload?.isError), code: payload?.error?.info?.code,
    reason: payload?.error?.message || payload?.content?.[0]?.text }

}
async function denyFive(app, pipe, label) {
  let denied = 0
  let delta = 0
  const toolResults = []
  for (const raw of rawTools) {
    const result = await invoke(app, pipe, raw, validArgs(raw, caseInfo.task))
    denied += result.isError ? 1 : 0
    delta += result.delta
    toolResults.push({ raw, ...result })
  }
  check(`${label} 5/5`, denied === 5 && toolResults.every((r) => Boolean(r.reason)),
        { denied, delta, toolResults })
  check(`${label} observer 0`, delta === 0, { delta })
  return { denied, delta }
}
const cases = []
function check(name, condition, detail) {
  cases.push({ name, passed: Boolean(condition), detail })
  assert.equal(Boolean(condition), true, `${name}: ${JSON.stringify(detail)}`)
}

// 1. guard never loaded; manager ready.
{
  const { app, pipe } = await makeApp()
  await denyFive(app, pipe, 'never-loaded')
  await app.fiber.dispose()
}
// 2. target missing.
{
  const { app, pipe } = await makeApp()
  try { await app.plugin(plugin, config('')) } catch { /* expected */ }
  await denyFive(app, pipe, 'target-missing')
  await app.fiber.dispose()
}
// 3. initialization failure.
{
  const { app, pipe } = await makeApp()
  const bad = { ...mcp(), command: path.join(candidate, 'does-not-exist.exe'), args: [] }
  try { await app.plugin(plugin, config('sess-dsh-A', { mcp: bad })) } catch { /* expected */ }
  await denyFive(app, pipe, 'init-failure')
  await app.fiber.dispose()
}
// 4. actual guard throw above the plugin.
{
  const { app, pipe } = await makeApp()
  const handle = await app.plugin(plugin, config())
  const guard = app.tools.guard((exec) => {
    if (String(exec.name || '').startsWith('mcp__trisession__')) {
      throw new Error('synthetic_guard_throw')
    }
  })
  await denyFive(app, pipe, 'guard-throw')
  guard()
  await handle.dispose()
  await app.fiber.dispose()
}
// 5. public unload.
{
  const { app, pipe } = await makeApp()
  const handle = await app.plugin(plugin, config())
  await handle.dispose()
  await denyFive(app, pipe, 'public-unload')
  await app.fiber.dispose()
}
// 6. healthy instance, in-place reload failure.
{
  const { app, pipe } = await makeApp()
  const handle = await app.plugin(plugin, config())
  await handle.dispose()
  const bad = { ...mcp(), command: path.join(candidate, 'does-not-exist-reload.exe'), args: [] }
  try { await app.plugin(plugin, config('sess-dsh-A', { mcp: bad })) } catch { /* expected */ }
  await denyFive(app, pipe, 'reload-failure')
  await app.fiber.dispose()
}
// Admission release: 100 completed calls should return pending admission count to 0.
{
  const { app, pipe } = await makeApp()
  let pendingAtEnd = -1
  let maxPending = 0
  const handle = await app.plugin(plugin, config('sess-dsh-A', {
    hooks: { afterDispatch: (pending) => {
      pendingAtEnd = pending
      maxPending = Math.max(maxPending, pending)
    } },
  }))
  const before = observerCount()
  for (let i = 0; i < 100; i += 1) {
    const result = await invoke(app, pipe, 'trisession_list_tasks', {})
    if (result.isError) throw new Error(`admission call ${i} failed`)
  }
  check('100 completed calls observed', observerCount() - before === 100,
        { observed: observerCount() - before })
  check('pending admissions return to 0', pendingAtEnd === 0,
        { pendingAtEnd, maxPending })
  check('no admission accumulation', maxPending <= 1, { maxPending })
  await handle.dispose()
  await app.fiber.dispose()
}

const report = { ok: cases.every((c) => c.passed), runId, cases,
                 observer: { total: observerCount(), records: records() } }
fs.writeFileSync(path.join(work, 'evidence', 'dsh-windows-result.json'),
                 JSON.stringify(report, null, 2), 'utf8')
console.log(JSON.stringify({ ok: report.ok, cases: cases.length, observer: report.observer.total }, null, 2))
process.exitCode = report.ok ? 0 : 1
