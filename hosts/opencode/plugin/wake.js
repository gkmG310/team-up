import { execFile } from 'node:child_process'
import { createHash, timingSafeEqual } from 'node:crypto'
import { readFile, realpath } from 'node:fs/promises'
import { createServer } from 'node:http'
import { isAbsolute, relative, sep } from 'node:path'
import { fileURLToPath } from 'node:url'
import { promisify } from 'node:util'
import { setTimeout as delay } from 'node:timers/promises'

const run = promisify(execFile)
const frozenKeys = ['delivery_id', 'dispatch_id', 'task_id', 'attempt_no', 'host', 'session_id', 'account', 'workspace']
const deliveryPattern = /^DEL-[a-f0-9]{24}$/
const digest = (text) => createHash('sha256').update(text, 'utf8').digest('hex')
const reply = (res, status, value) => {
  res.writeHead(status, { 'Content-Type': 'application/json; charset=utf-8', 'Cache-Control': 'no-store' })
  res.end(JSON.stringify(value))
}

async function requestBody(req) {
  let length = 0
  const chunks = []
  for await (const data of req) {
    length += data.length
    if (length > 256 * 1024) throw new Error('request_too_large')
    chunks.push(data)
  }
  return JSON.parse(Buffer.concat(chunks).toString('utf8'))
}

const baselineQuery = [
  'import os, sqlite3',
  'from pathlib import Path',
  'from contextlib import closing',
  'db=Path(os.environ["TRISESSION_NATIVE_DB"]).resolve(strict=True)',
  'with closing(sqlite3.connect(db.as_uri()+"?mode=ro",uri=True)) as c:',
  '    c.execute("PRAGMA query_only=ON")',
  '    row=c.execute("SELECT seq FROM event_sequence WHERE aggregate_id=?",',
  '        (os.environ["TRISESSION_NATIVE_SESSION"],)).fetchone()',
  '    if not row or type(row[0]) is not int or row[0] < 0: raise ValueError("missing watermark")',
  '    print(row[0])',
].join('\n')

async function readBaseline(options, signal) {
  const env = {
    TRISESSION_NATIVE_DB: options.wake.nativeDb,
    TRISESSION_NATIVE_SESSION: options.targetSessionId,
  }
  for (const name of ['WINDIR', 'SystemRoot', 'TEMP', 'TMP']) {
    if (process.env[name]) env[name] = process.env[name]
  }
  const { stdout } = await run(options.pythonExe, ['-B', '-P', '-S', '-c', baselineQuery], {
    env, windowsHide: true, signal, timeout: 3000,
  })
  if (!/^\d+$/.test(stdout.trim())) throw new Error('missing watermark')
  const baseline = Number(stdout.trim())
  if (!Number.isSafeInteger(baseline)) throw new Error('invalid watermark')
  return baseline
}

export async function startWakeBridge(ctx, options, verifyTarget, signal, pipe, report = () => {}) {
  const real = options.source === 'real'
  const config = options.wake
  const isPrivateTest = process.env.TRISESSION_OPENCODE_PRIVATE_TEST === '1'
  const isDesktopSynthetic = config?.desktopSynthetic === true
  if (config?.enabled !== true || (real ? !pipe : (!isPrivateTest && !isDesktopSynthetic))) return
  if (!isAbsolute(config.nativeDb || '') ||
      (!real && (!Number.isInteger(config.port) || config.port < 1024 || config.port > 65535 ||
                 !isAbsolute(config.tokenFile || ''))) ||
      typeof config.host !== 'string' || !config.host.trim() ||
      typeof config.account !== 'string' || !config.account.trim()) {
    throw new Error('invalid OpenCode wake bridge configuration')
  }
  if (!real && isPrivateTest) {
    const privateRoot = process.env.TRISESSION_OPENCODE_PRIVATE_ROOT
    if (!privateRoot || !isAbsolute(privateRoot) || !process.env.OPENCODE_DB) {
      throw new Error('private OpenCode fixture not configured')
    }
    const root = await realpath(privateRoot)
    for (const path of [config.nativeDb, config.tokenFile, options.stateDir,
      options.configDir, options.targetDirectory, ctx.location.directory]) {
      const inside = relative(root, await realpath(path))
      if (isAbsolute(inside) || inside === '..' || inside.startsWith('..' + sep)) {
        throw new Error('OpenCode test bridge path escapes private working directory')
      }
    }
    if (await realpath(config.nativeDb) !== await realpath(process.env.OPENCODE_DB)) {
      throw new Error('OpenCode test bridge database is not the running profile')
    }
  }
  let authorization
  if (!real) {
    const tokenPath = relative(await realpath(options.configDir), await realpath(config.tokenFile))
    if (!tokenPath || isAbsolute(tokenPath) || tokenPath === '..' || tokenPath.startsWith('..' + sep)) {
      throw new Error('OpenCode wake bridge token must be in the coordinator configuration directory')
    }
    const token = (await readFile(config.tokenFile, 'utf8')).trim()
    if (!/^[a-fA-F0-9]{64}$/.test(token)) throw new Error('invalid OpenCode wake bridge token')
    authorization = Buffer.from('Bearer ' + token)
  }
  const identity = { host: config.host, account: config.account, workspace: options.targetDirectory,
    session_id: options.targetSessionId }
  const watch = new AbortController()
  const active = new Map()
  let observing = false
  const sameSession = (event) => event.sessionID === identity.session_id
  const sameBinding = (value) => Object.entries(identity).every(([key, expected]) => value?.[key] === expected)
  const wakeRpc = (op, payload) => pipe(op, { session_id: identity.session_id,
    host_version: options.hostVersion, ...payload }, signal)
  let nextBindingRead = 0
  async function refreshBinding() {
    if (options.sessionRebind !== true || Date.now() < nextBindingRead) return
    nextBindingRead = Date.now() + 2000
    const query = (op, payload) => pipe.installed(op, { host_version: options.hostVersion, ...payload }, signal)
    const current = await query('opencode_binding', {})
    if (!current.ok) return
    if (current.sessionId !== identity.session_id) {
      pipe.adopt(current)
      active.clear()
      identity.session_id = options.targetSessionId = current.sessionId
    }
    const candidate = current.candidate
    if (!candidate || !await verifyTarget(candidate.sessionId)) return
    const limit = AbortSignal.any([signal, AbortSignal.timeout(700)])
    await ctx.session.wait({ sessionID: candidate.sessionId }, { signal: limit })
    if (!limit.aborted && await verifyTarget(candidate.sessionId)) {
      await query('opencode_rebind', { request_id: candidate.requestId, session_id: candidate.sessionId })
    }
  }
  async function journal(operation, values) {
    const env = {
      PYTHONPATH: fileURLToPath(new URL('../../../src', import.meta.url)),
      PYTHONIOENCODING: 'utf-8',
    }
    for (const name of ['SystemRoot', 'WINDIR', 'TEMP', 'TMP']) {
      if (process.env[name]) env[name] = process.env[name]
    }
    const task = run(options.pythonExe, ['-B', '-P', '-S', '-m', 'trisession.opencode_wakes', options.stateDir],
      { env, signal, timeout: 4000, windowsHide: true })
    task.child.stdin.on('error', () => {})
    task.child.stdin.end(JSON.stringify({ operation, ...values }), 'utf8')
    return JSON.parse((await task).stdout)
  }

  async function complete(job) {
    if (job.saving || signal.aborted || !observing || !job.projection ||
        job.enqueues.size !== 1 || job.delivered.size !== 1) return
    const [enqueued] = job.enqueues.values()
    const [delivered] = job.delivered.values()
    if (enqueued.inbox_id !== delivered.inbox_id || delivered.inbox_id !== job.projection.message_id ||
        enqueued.seq >= delivered.seq || job.projection.body_sha256 !== job.command_sha256) return
    if (delivered.seq - job.baseline > 10000) return
    for (let seq = job.baseline + 1; seq <= delivered.seq; seq++) {
      if (!job.sequences.has(seq)) return
    }
    job.saving = true
    try {
      const proof = job.proof ?? {
        state: 'submitted', delivery_id: job.deliveryId, request_sha256: job.fingerprint,
        receipt: { ...job.frozen, persisted: true, command_sha256: job.command_sha256,
          native_message_id: delivered.inbox_id, observed_at: new Date().toISOString() },
        native: { enqueue: enqueued, delivered, projection: job.projection,
          coverage: { baseline_seq: job.baseline, observed_seq: delivered.seq,
            continuous: true, matching_inbox_ids: 1 } },
      }
      if (real) job.proof = proof
      const result = real ? await wakeRpc('opencode_complete_wake', { record: proof })
        : await journal('commit', { record: proof })
      if (real ? result.ok && result.state === 'verified' : result.status === 'saved') active.delete(job.deliveryId)
    } catch {
      // Keep the pending reservation if the proof could not be committed.
    } finally {
      if (real) job.saving = false
    }
  }

  const contextHook = await ctx.session.hook('context', async (event) => {
    if (!sameSession(event) || signal.aborted) return
    for (const job of active.values()) {
      const matches = event.messages.filter((entry) =>
        entry.role === 'user' && entry.metadata?.trisessionDeliveryId === job.deliveryId)
      if (matches.length !== 1) continue
      const [entry] = matches
      const parts = typeof entry.content === 'string' ? [entry.content] :
        entry.content?.filter((part) => part.type === 'text').map((part) => part.text)
      if (parts?.length !== 1 || typeof parts[0] !== 'string') continue
      job.projection = { type: 'user', session_id: identity.session_id, message_id: entry.id,
        delivery_id: job.deliveryId, body_sha256: digest(parts[0]) }
      await complete(job)
    }
  })

  async function observe() {
    try {
      const iterator = ctx.event.subscribe({ signal: watch.signal })[Symbol.asyncIterator]()
      // Start subscription before publishing readiness. Any gap stays unverified.
      let pending = iterator.next()
      observing = true
      while (!watch.signal.aborted) {
        const next = await pending
        if (next.done) break
        pending = iterator.next()
        const event = next.value
        const seq = event.durable?.seq
        if (event.durable?.aggregateID !== identity.session_id || !Number.isSafeInteger(seq)) continue
        for (const job of active.values()) {
          if (seq <= job.baseline || seq - job.baseline > 10000) continue
          job.sequences.add(seq)
          if (!sameSession(event.data || {})) continue
          const id = event.data.inboxID
          if (typeof id !== 'string' || !id) continue
          const proof = { type: event.type, session_id: identity.session_id,
            aggregate_id: event.durable.aggregateID, inbox_id: id, seq }
          if (event.type === 'session.inbox.enqueued' &&
              event.data.item?.payload?.metadata?.trisessionDeliveryId === job.deliveryId) {
            job.enqueues.set(id, { ...proof, delivery_id: job.deliveryId })
          }
          if (event.type === 'session.inbox.delivered' && job.enqueues.has(id)) job.delivered.set(id, proof)
          await complete(job)
        }
      }
    } catch {
      // A lost observation window cannot prove delivery.
    } finally {
      observing = false
    }
  }
  const observer = observe()
  if (real) {
    const worker = async () => {
      while (!signal.aborted) {
        try {
          if (observing) await refreshBinding()
          for (const job of active.values()) {
            if (job.proof && (job.confirmations ?? 0) < 3) {
              job.confirmations = (job.confirmations ?? 0) + 1
              await complete(job)
            }
          }
          if (observing && active.size === 0 && await verifyTarget()) {
            let idle = false
            try {
              const limit = AbortSignal.any([signal, AbortSignal.timeout(700)])
              await ctx.session.wait({ sessionID: identity.session_id }, { signal: limit })
              idle = !limit.aborted
            } catch { /* Busy or unavailable is not idle. */ }
            const health = await wakeRpc('opencode_health', { running: !idle })
            report(!health.ok ? `health-${health.code ?? 'unavailable'}` : idle ? 'idle-confirmed' : 'busy-or-unknown')
            if (health.ok && idle && observing && await verifyTarget()) {
              const baseline = await readBaseline(options, signal)
              const { wake } = await wakeRpc('opencode_take_wake', { baseline })
              if (wake && wake.frozen && sameBinding(wake.frozen) && wake.baseline === baseline &&
                  deliveryPattern.test(wake.frozen.delivery_id) && digest(wake.text) === wake.command_sha256 &&
                  observing && !signal.aborted && await verifyTarget()) {
                const limit = AbortSignal.any([signal, AbortSignal.timeout(700)])
                await ctx.session.wait({ sessionID: identity.session_id }, { signal: limit })
                if (!observing || limit.aborted || signal.aborted) continue
                const deliveryId = wake.frozen.delivery_id
                const job = { baseline, deliveryId, fingerprint: wake.command_sha256, frozen: wake.frozen,
                  command_sha256: wake.command_sha256, enqueues: new Map(), delivered: new Map(),
                  sequences: new Set() }
                active.set(deliveryId, job)
                report('native-send-started')
                await ctx.session.prompt({ sessionID: identity.session_id, text: wake.text,
                  delivery: 'queue', resume: true, metadata: { trisessionDeliveryId: deliveryId } }, { signal })
              }
            }
          }
        } catch { report('wake-transport-unconfirmed') /* An issued delivery is never retried. */ }
        try { await delay(750, undefined, { signal }) } catch { break }
      }
    }
    const running = worker()
    return async () => {
      watch.abort()
      await contextHook.dispose()
      await Promise.allSettled([observer, running])
    }
  }
  let dispatching = false
  const server = createServer((req, res) => {
    async function handle() {
      const credentials = Buffer.from(req.headers.authorization ?? '')
      if (credentials.length !== authorization.length || !timingSafeEqual(credentials, authorization)) {
        return reply(res, 401, { error: 'unauthorized' })
      }
      if (signal.aborted) return reply(res, 503, { error: 'bridge_inactive' })
      if (req.method === 'GET' && req.url === '/health') {
        const ok = observing && await verifyTarget()
        return reply(res, ok ? 200 : 503, ok ? identity : { error: 'host_unverified' })
      }
      const readback = req.url?.match(/^\/receipt\/(DEL-[a-f0-9]{24})$/)
      if (req.method === 'GET' && readback) {
        if (!await verifyTarget()) return reply(res, 503, { error: 'host_unverified' })
        const observed = await journal('read', { deliveryId: readback[1] })
        if (!sameBinding(observed?.receipt)) return reply(res, 404, { state: 'unknown' })
        return reply(res, 200, observed)
      }
      if (req.method === 'POST' && req.url === '/stop') {
        return reply(res, 200, { state: 'unconfirmed', detail: 'No attempt-scoped stop evidence' })
      }
      if (req.method !== 'POST' || req.url !== '/deliver') return reply(res, 404, { error: 'not_found' })
      const request = await requestBody(req)
      const deliveryId = request?.delivery_id
      if (request?.kind !== 'dispatch' || request?.source !== options.source ||
          request?.harness !== 'opencode' || request?.session_key !== 'opencode' ||
          typeof request?.task_id !== 'string' || typeof request?.role !== 'string' ||
          request.dispatch_id !== request.task_id + '/' + request.role + '/a' + request.attempt_no ||
          typeof deliveryId !== 'string' || !deliveryPattern.test(deliveryId) ||
          !Number.isSafeInteger(request.attempt_no) || request.attempt_no < 1 ||
          !frozenKeys.every((key) => request[key]) ||
          !sameBinding(request) || deliveryId !== 'DEL-' + digest(JSON.stringify({ dispatch: request.dispatch_id })).slice(0, 24)) {
        return reply(res, 400, { error: 'dispatch_binding_mismatch' })
      }
      if (dispatching) return reply(res, 409, { error: 'dispatch_in_progress' })
      dispatching = true
      try {
        const frozen = Object.fromEntries(frozenKeys.map((key) => [key, request[key]]))
        const text = [String(request.task_title ?? ''), String(request.scope ?? ''),
          '通过统一 MCP 查单，确认原任务已送达后再领取。', '任务 ' + frozen.task_id].join('\n')
        const command_sha256 = digest(text)
        const fingerprint = digest(JSON.stringify({ frozen, command_sha256 }))
        if (!await verifyTarget()) return reply(res, 503, { error: 'host_unverified' })
        const old = await journal('read', { deliveryId })
        if (old) {
          if (old.request_sha256 !== fingerprint) return reply(res, 409, { error: 'delivery_conflict' })
          return reply(res, 200, old)
        }
        if (!observing || !await verifyTarget()) return reply(res, 503, { error: 'host_unverified' })
        if (active.size) return reply(res, 409, { error: 'previous_delivery_unconfirmed' })
        const baseline = await readBaseline(options, signal)
        const pending = { state: 'unknown', delivery_id: deliveryId, request_sha256: fingerprint,
          receipt: { ...frozen, command_sha256, native_baseline_seq: baseline } }
        const result = await journal('reserve', { record: pending })
        if (result.status === 'observed') return reply(res, 200, result.record)
        if (result.status !== 'reserved') return reply(res, 409, { error: result.status })
        const currentTarget = await verifyTarget()
        if (!currentTarget || signal.aborted || !observing) return reply(res, 200, pending)
        const job = { baseline, deliveryId, fingerprint, frozen, command_sha256,
          enqueues: new Map(), delivered: new Map(), sequences: new Set() }
        active.set(deliveryId, job)
        try {
          await ctx.session.prompt({ sessionID: identity.session_id, text, delivery: 'queue', resume: true,
            metadata: { trisessionDeliveryId: deliveryId } })
        } catch {
          // The durable reservation is kept. Explicit delivery replay is readback only.
        }
        return reply(res, 200, await journal('read', { deliveryId }) ?? pending)
      } finally {
        dispatching = false
      }
    }
    void handle().catch(() => {
      if (!res.headersSent) reply(res, 503, { error: 'wake_result_unconfirmed' })
      else res.destroy()
    })
  })
  try {
    await new Promise((resolve, reject) => {
      server.once('error', reject)
      server.listen(config.port, '127.0.0.1', resolve)
    })
  } catch (error) {
    watch.abort()
    await contextHook.dispose()
    throw error
  }
  return async () => {
    watch.abort()
    active.clear()
    server.close()
    server.closeAllConnections?.()
    await contextHook.dispose()
    await observer
  }
}
