import { createServer as createHttpServer } from 'node:http'
import { createServer as createHttpsServer } from 'node:https'
import {
  readFileSync, mkdirSync, openSync, writeSync, fsyncSync, closeSync, renameSync, unlinkSync, statSync, existsSync,
} from 'node:fs'
import { dirname, basename, win32 } from 'node:path'
import { timingSafeEqual, createHash, randomBytes } from 'node:crypto'

export const inject = ['sessionController', 'sessions', 'agents']

// R10: 回执只能来自宿主原生消息读回；prompt 的 accepted 只代表“已受理”。
// 状态词表：pending（仅落盘登记，绝不外发）/ queued（原生 inbox 仍在等）/
// submitted（已读回 durable user/message 原生身份）/ unknown（其余）。
//
// R10-repair: 登记账本改为“跨进程锁 + 读-改-写”：
//   * 同一 delivery_id 的去重判定与首次登记在同一把跨进程文件锁内完成，
//     两个桥进程共享同一账本时合计上游 prompt <= 1；
//   * 账本/标记文件存在性用于区分“首次初始化（无账本、无标记）”与
//     “已初始化后账本损坏/遗失（必须待核，禁止从空库重发）”；
//   * 所有写盘均为 同目录临时文件 + fsync + 原子 rename + 回读校验。
const STATE_SCHEMA_VERSION = 2
const READBACK_TIMEOUT_MS = 2000
const READBACK_MAX_MESSAGES = 50
const EXPOSED_STATES = new Set(['queued', 'submitted', 'unknown'])
const DEFAULT_LOCK_TIMEOUT_MS = 5000
const DEFAULT_LOCK_STALE_MS = 60000
const REGISTRATION_FAILURE_TTL_MS = 120000
const SHARED_PILOT_LIFECYCLE_MAX_MS = 180 * 60_000
const LEDGER_READ_ERROR_CODES = new Set([
  'state_file_not_configured',
  'ledger_missing_after_initialization',
  'ledger_path_is_directory',
  'ledger_parse_failed',
  'ledger_empty',
  'ledger_malformed',
  'ledger_unreadable',
])

const nowIso = () => new Date().toISOString()

const clip = (value, max = 240) => {
  const text = String(value === undefined || value === null ? '' : value)
  return text.length > max ? `${text.slice(0, max)}…` : text
}

const clampInt = (raw, fallback, min, max) => {
  const value = Number(raw)
  if (!Number.isFinite(value)) return fallback
  return Math.min(max, Math.max(min, Math.trunc(value)))
}

const textOf = (value) => (value === undefined || value === null ? '' : String(value))

class BridgeStateError extends Error {
  constructor(code, cause) {
    super(code)
    this.name = 'BridgeStateError'
    this.code = code
    if (cause !== undefined) this.cause = cause
  }
}

function auth(header, token) {
  if (typeof header !== 'string' || !token) return false
  const expected = Buffer.from(`Bearer ${token}`, 'utf8')
  let given
  try { given = Buffer.from(header, 'utf8') } catch { return false }
  if (given.length !== expected.length) return false
  return timingSafeEqual(given, expected)
}

function json(res, status, payload) {
  if (res.writableEnded) return
  const body = Buffer.from(JSON.stringify(payload), 'utf8')
  res.writeHead(status, { 'Content-Type': 'application/json; charset=utf-8', 'Content-Length': body.length })
  res.end(body)
}

function canonical(value) {
  return JSON.stringify(value, Object.keys(value).sort())
}

function requestSha(envelope) {
  return createHash('sha256').update(canonical({
    host: envelope.host || '', account: envelope.account || '', workspace: envelope.workspace || '',
    session_id: envelope.session_id || '', task_id: envelope.task_id || '',
    attempt_no: String(envelope.attempt_no || ''), dispatch_id: envelope.dispatch_id || '',
    delivery_id: envelope.delivery_id || '', kind: envelope.kind || '',
    title: envelope.title || '', task_title: envelope.task_title || '', scope: envelope.scope || '',
    task_role: envelope.task_role || '', write_scope: envelope.write_scope || '',
    ...(envelope.execution_workspace ? { execution_workspace: envelope.execution_workspace } : {}),
    from_role: envelope.from_role || '', msg_id: envelope.msg_id || '', body: envelope.body || '',
    ...(envelope.transport === 'mcp-claim' ? { transport: 'mcp-claim' } : {}),
  })).digest('hex')
}

function readBody(req) {
  return new Promise((resolve) => {
    let raw = ''
    req.setEncoding('utf8')
    req.on('data', (chunk) => { raw += chunk })
    req.on('end', () => {
      try { resolve(raw ? JSON.parse(raw) : {}) } catch { resolve(null) }
    })
    req.on('error', () => resolve(null))
  })
}

function hasNativeIdentity(receipt) {
  if (!receipt || typeof receipt !== 'object') return false
  const native = receipt.native && typeof receipt.native === 'object' ? receipt.native : {}
  const messageId = receipt.native_message_id !== undefined ? receipt.native_message_id : native.message_id
  const rpcId = receipt.native_rpc_id !== undefined ? receipt.native_rpc_id : native.rpc_id
  return Boolean(String(messageId || '').trim()) && Boolean(String(rpcId || '').trim())
}

function setNativeIdentity(receipt, native) {
  receipt.native = native
  receipt.native_message_id = native.message_id
  receipt.native_rpc_id = native.rpc_id
  receipt.native_source = native.source
}

function markNativeStale(receipt) {
  if (!receipt.native || typeof receipt.native !== 'object') return
  receipt.native = { ...receipt.native, stale: true, stale_at: nowIso() }
}

// 载入/读回前的运行时归一化：
//   * 上一进程遗留的 pending 一律降级为 unknown（禁止自动补发）；
//   * 没有原生消息身份的旧 delivered/queued/submitted 一律降级；
//   * 无法识别的状态一律 unknown。
function normalizeLoadedState(raw) {
  const state = raw && typeof raw === 'object' && !Array.isArray(raw) ? raw : {}
  if (!state.deliveries || typeof state.deliveries !== 'object' || Array.isArray(state.deliveries)) {
    state.deliveries = {}
  }
  const recovered = []
  for (const [deliveryId, value] of Object.entries(state.deliveries)) {
    if (!value || typeof value !== 'object' || Array.isArray(value)) {
      state.deliveries[deliveryId] = {
        delivery_id: deliveryId, state: 'unknown', detail: 'corrupt_receipt_record', recovered_at: nowIso(),
      }
      recovered.push(deliveryId)
      continue
    }
    const receipt = value
    const nativeKnown = hasNativeIdentity(receipt)
    if (!nativeKnown) {
      receipt.native = null
      delete receipt.native_message_id
      delete receipt.native_rpc_id
      delete receipt.native_source
    } else {
      const native = receipt.native && typeof receipt.native === 'object' ? receipt.native : {}
      receipt.native_message_id = String(receipt.native_message_id || native.message_id)
      receipt.native_rpc_id = String(receipt.native_rpc_id || native.rpc_id)
    }
    receipt.delivery_id = deliveryId
    if (receipt.state === 'pending') {
      receipt.state = 'unknown'
      receipt.detail = 'restart_without_native_identity'
      receipt.recovered_at = nowIso()
      receipt.recovery = { reason: 'pending_at_startup', auto_resend: false }
      recovered.push(deliveryId)
    } else if (receipt.state === 'delivered') {
      receipt.state = nativeKnown ? 'submitted' : 'unknown'
      receipt.detail = nativeKnown ? 'legacy_delivered_upgraded_by_native_identity' : 'legacy_delivered_without_native_identity'
      receipt.recovered_at = nowIso()
      receipt.recovery = { reason: 'legacy_delivered_state', auto_resend: false }
      recovered.push(deliveryId)
    } else if ((receipt.state === 'queued' || receipt.state === 'submitted') && !nativeKnown) {
      receipt.state = 'unknown'
      receipt.detail = 'native_state_without_native_message_identity'
      receipt.recovered_at = nowIso()
      receipt.recovery = { reason: 'native_state_without_native_identity', auto_resend: false }
      recovered.push(deliveryId)
    } else if (!EXPOSED_STATES.has(receipt.state)) {
      receipt.state = 'unknown'
      receipt.detail = `unsupported_receipt_state_${clip(receipt.state, 32)}`
      receipt.recovered_at = nowIso()
      receipt.recovery = { reason: 'unsupported_receipt_state', auto_resend: false }
      recovered.push(deliveryId)
    }
  }
  return { state, recovered }
}

const RECOVERY_REASONS = {
  state_file_not_configured: 'state_file_not_configured',
  ledger_missing_after_initialization: 'ledger_missing_after_initialization',
  ledger_path_is_directory: 'ledger_path_is_directory',
  ledger_parse_failed: 'ledger_corrupt_parse',
  ledger_empty: 'ledger_corrupt_empty',
  ledger_malformed: 'ledger_corrupt_malformed',
  ledger_unreadable: 'ledger_unreadable',
}

const recoveryReasonForCode = (code) => RECOVERY_REASONS[code] || 'ledger_unreadable'

export function apply(ctx, config) {
  const sessionId = typeof config?.session_id === 'string' ? config.session_id.trim() : ''
  if (!sessionId) throw new Error('target_session_missing')
  const statePath = String(config.state_file || '')
  const tokenFile = String(config.token_file || '')
  const host = String(config.host || 'dsh-desktop')
  const account = String(config.account || '')
  const workspace = String(config.workspace || '')
  const hostVersion = String(config.host_version || '')
  const port = Number(config.port || 39011)
  const lockTimeoutMs = clampInt(config.lock_timeout_ms, DEFAULT_LOCK_TIMEOUT_MS, 100, 120000)
  const lockStaleMs = clampInt(config.lock_stale_ms, DEFAULT_LOCK_STALE_MS, 100, 3600000)
  const readbackRetryMs = clampInt(config.readback_retry_ms, 1500, 0, 5000)
  const readbackPollMs = clampInt(config.readback_poll_ms, 100, 20, 500)
  const lockPath = statePath ? `${statePath}.lock` : ''
  const markerPath = statePath ? `${statePath}.initialized` : ''

  let token = ''
  try { token = readFileSync(tokenFile, 'utf8').trim() } catch { token = '' }

  let tmpSeq = 0
  const registry = {
    configured: Boolean(statePath),
    initialized: false,
    readable: true,
    needs_verification: false,
    recovery: null,
    read_error: null,
    write_failures: 0,
    registration_failures: 0,
    last_write_at: null,
    last_write_error: null,
    startup_recovered: [],
    startup_persist_error: null,
  }

  let state = { schema_version: STATE_SCHEMA_VERSION, deliveries: {} }

  // --------------------------------------------------------------- controller
  const controller = () => (ctx && ctx.sessionController) || null

  const findStateReader = () => {
    const sc = controller()
    if (!sc) return null
    if (typeof sc.state === 'function') return { fn: sc.state, bind: sc, via: 'session/state' }
    const nested = sc.session
    if (nested && typeof nested.state === 'function') return { fn: nested.state, bind: nested, via: 'session/state' }
    return null
  }

  const findEventsReader = () => {
    const sc = controller()
    if (!sc) return null
    if (typeof sc.events === 'function') return { fn: sc.events, bind: sc, via: 'session/events' }
    if (typeof sc.page === 'function') return { fn: sc.page, bind: sc, via: 'session/page' }
    const nested = sc.session
    if (nested && typeof nested.events === 'function') return { fn: nested.events, bind: nested, via: 'session/events' }
    if (nested && typeof nested.page === 'function') return { fn: nested.page, bind: nested, via: 'session/page' }
    return null
  }

  const capabilityReport = () => {
    const sc = controller()
    const nested = sc && sc.session ? sc.session : null
    return {
      session_controller: Boolean(sc),
      prompt: Boolean(sc && typeof sc.prompt === 'function'),
      state: Boolean(findStateReader()),
      events: Boolean(sc && (typeof sc.events === 'function' || (nested && typeof nested.events === 'function'))),
      page: Boolean(sc && (typeof sc.page === 'function' || (nested && typeof nested.page === 'function'))),
      prompt_returns_native_message_id: false,
      attempt_scoped_cancel: false,
    }
  }

  const capabilityGap = () => {
    const capabilities = capabilityReport()
    const gaps = []
    if (!capabilities.state) gaps.push('session/state')
    if (!capabilities.events && !capabilities.page) gaps.push('session/events')
    gaps.push('attempt_scoped_stop')
    return gaps
  }

  const callWithTimeout = async (label, invoke) => {
    const abort = new AbortController()
    const timer = setTimeout(() => { try { abort.abort(new Error(`${label}_timeout`)) } catch { /* ignore */ } }, READBACK_TIMEOUT_MS)
    try {
      return { ok: true, value: await invoke(abort.signal) }
    } catch (error) {
      return { ok: false, error: clip(error && error.message || error) }
    } finally {
      clearTimeout(timer)
    }
  }

  const readControllerState = (targetId = sessionId) => {
    const reader = findStateReader()
    if (!reader) return Promise.resolve({ ok: false, error: 'session/state_unavailable' })
    return callWithTimeout('session_state', (signal) => reader.fn.call(reader.bind, { sessionId: targetId }, signal))
  }

  const readControllerEvents = async (throughSeq) => {
    const reader = findEventsReader()
    if (!reader) return { ok: false, error: 'session/events_unavailable' }
    const request = { address: { kind: 'session', sessionId }, maxMessages: READBACK_MAX_MESSAGES }
    if (Number.isSafeInteger(throughSeq) && throughSeq >= 0) request.throughSeq = throughSeq
    const result = await callWithTimeout('session_events', (signal) => reader.fn.call(reader.bind, request, signal))
    if (result.ok) result.via = reader.via
    return result
  }

  // -------------------------------------------------------------- ledger base
  const markerExists = () => {
    if (!markerPath) return false
    try { statSync(markerPath); return true } catch { return false }
  }

  const ensureMarkerLocked = () => {
    if (!markerPath || markerExists()) return
    const tmpPath = `${markerPath}.tmp-${process.pid}-${++tmpSeq}`
    let fd
    try {
      fd = openSync(tmpPath, 'w', 0o600)
      writeSync(fd, JSON.stringify({
        schema_version: STATE_SCHEMA_VERSION, created_at: nowIso(), lock: 'cross-process',
      }))
      fsyncSync(fd)
      closeSync(fd)
      fd = undefined
      renameSync(tmpPath, markerPath)
    } catch {
      try { unlinkSync(tmpPath) } catch { /* best effort */ }
    } finally {
      if (fd !== undefined) { try { closeSync(fd) } catch { /* already closing */ } }
    }
  }

  // 读账本：ENOENT 且无初始化标记 = 首次初始化；ENOENT 但有标记 / 截断 / 不可读 = 待核。
  const readLedger = () => {
    if (!statePath) throw new BridgeStateError('state_file_not_configured')
    let text
    try {
      text = readFileSync(statePath, 'utf8')
    } catch (error) {
      const code = error && error.code
      if (code === 'ENOENT') {
        if (markerExists()) throw new BridgeStateError('ledger_missing_after_initialization', error)
        return { fresh: true, state: { schema_version: STATE_SCHEMA_VERSION, deliveries: {} } }
      }
      if (code === 'EISDIR') throw new BridgeStateError('ledger_path_is_directory', error)
      throw new BridgeStateError('ledger_unreadable', error)
    }
    if (!String(text).trim()) throw new BridgeStateError('ledger_empty')
    let parsed
    try {
      parsed = JSON.parse(text)
    } catch (error) {
      throw new BridgeStateError('ledger_parse_failed', error)
    }
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
      throw new BridgeStateError('ledger_malformed')
    }
    return { fresh: false, state: parsed }
  }

  const loadLedgerLocked = () => {
    const loaded = readLedger()
    if (loaded.fresh) return { fresh: true, deliveries: {} }
    try {
      const normalized = normalizeLoadedState(loaded.state)
      return { fresh: false, deliveries: normalized.state.deliveries }
    } catch (error) {
      throw new BridgeStateError('ledger_malformed', error)
    }
  }

  const isLedgerReadError = (error) => error instanceof BridgeStateError && LEDGER_READ_ERROR_CODES.has(error.code)

  const markRegistryUnreadable = (error) => {
    const code = error && error.code ? String(error.code) : 'ledger_unreadable'
    registry.readable = false
    registry.needs_verification = true
    registry.recovery = recoveryReasonForCode(code)
    registry.read_error = {
      code: clip(code, 64),
      cause_code: error && error.cause && error.cause.code ? clip(error.cause.code, 64) : null,
      message: clip(error && error.cause && error.cause.message || error && error.message || error),
    }
  }

  const recordPersistFailure = (error) => {
    registry.write_failures += 1
    registry.last_write_error = {
      code: error && error.code ? String(error.code) : 'state_write_failed',
      message: clip(error && error.cause && error.cause.message || error && error.message || error),
      at: nowIso(),
    }
    return registry.last_write_error
  }

  // -------------------------------------------------------------- atomic write
  const writeLedger = (deliveries, verifyDeliveryId) => {
    if (!statePath) throw new BridgeStateError('state_file_not_configured')
    const directory = dirname(statePath)
    try {
      mkdirSync(directory, { recursive: true })
    } catch (error) {
      throw new BridgeStateError('state_directory_unwritable', error)
    }
    const payload = JSON.stringify({ schema_version: STATE_SCHEMA_VERSION, deliveries }, null, 2)
    const tmpPath = `${statePath}.tmp-${process.pid}-${++tmpSeq}`
    let fd
    try {
      fd = openSync(tmpPath, 'w', 0o600)
      writeSync(fd, payload)
      fsyncSync(fd)
      closeSync(fd)
      fd = undefined
    } catch (error) {
      if (fd !== undefined) { try { closeSync(fd) } catch { /* already failing */ } }
      try { unlinkSync(tmpPath) } catch { /* best effort */ }
      throw new BridgeStateError('state_write_failed', error)
    }
    try {
      renameSync(tmpPath, statePath)
    } catch (error) {
      try { unlinkSync(tmpPath) } catch { /* best effort */ }
      throw new BridgeStateError('state_replace_failed', error)
    }
    try {
      const directoryFd = openSync(directory, 'r')
      try { fsyncSync(directoryFd) } catch { /* directory fsync unsupported on this platform */ }
      finally { closeSync(directoryFd) }
    } catch { /* best-effort directory durability */ }
    if (verifyDeliveryId !== undefined && verifyDeliveryId !== null) {
      let parsed
      try {
        parsed = JSON.parse(readFileSync(statePath, 'utf8'))
      } catch (error) {
        throw new BridgeStateError('state_verification_failed', error)
      }
      const written = parsed && parsed.deliveries ? parsed.deliveries[verifyDeliveryId] : undefined
      const expected = deliveries[verifyDeliveryId]
      if (!written || !expected
        || String(written.request_sha256 || '') !== String(expected.request_sha256 || '')
        || String(written.state || '') !== String(expected.state || '')) {
        throw new BridgeStateError('state_verification_failed', new Error('registration is not present after write'))
      }
    }
    // 首次成功写账本后落一个初始化标记：以后账本整体遗失时能与首次初始化区分。
    ensureMarkerLocked()
  }

  // ------------------------------------------------------- cross-process lock
  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms))

  const maybeReclaimStaleLock = () => {
    if (!lockPath) return false
    let stats
    try { stats = statSync(lockPath) } catch { return false }
    const age = Date.now() - Number(stats.mtimeMs || 0)
    if (!(age > lockStaleMs)) return false
    // 陈旧锁回收也必须原子：rename 成功者才算取得回收权，失败者回到重试。
    const asidePath = `${lockPath}.stale-${process.pid}-${++tmpSeq}`
    try { renameSync(lockPath, asidePath) } catch { return false }
    try { unlinkSync(asidePath) } catch { /* best effort */ }
    return true
  }

  const acquireLedgerLock = async () => {
    if (!statePath) throw new BridgeStateError('state_file_not_configured')
    const directory = dirname(statePath)
    try {
      mkdirSync(directory, { recursive: true })
    } catch (error) {
      throw new BridgeStateError('state_directory_unwritable', error)
    }
    const lockToken = `${process.pid}-${Date.now()}-${randomBytes(6).toString('hex')}`
    const deadline = Date.now() + lockTimeoutMs
    let delay = 5
    for (;;) {
      let fd
      try {
        fd = openSync(lockPath, 'wx', 0o600)
        try {
          writeSync(fd, JSON.stringify({ token: lockToken, pid: process.pid, acquired_at: nowIso() }))
          fsyncSync(fd)
        } finally {
          try { closeSync(fd) } catch { /* ignore */ }
          fd = undefined
        }
        return { token: lockToken }
      } catch (error) {
        if (fd !== undefined) { try { closeSync(fd) } catch { /* ignore */ } }
        const code = error && error.code
        if (code === 'EEXIST') {
          if (maybeReclaimStaleLock()) continue
          if (Date.now() >= deadline) throw new BridgeStateError('state_registry_locked')
          await sleep(delay)
          delay = Math.min(delay * 2, 50)
          continue
        }
        // Windows: a lock file being deleted/released can transiently fail
        // open(..., 'wx') with EPERM/EACCES (delete-pending). Treat it as
        // contention while the lock path still exists, but never as success.
        if (code === 'EACCES' || code === 'EPERM') {
          // Windows delete-pending / release race: the lock can disappear between
          // our open attempt and existsSync. Treat permission contention as
          // lock contention until the deadline; still fail closed after it.
          if (maybeReclaimStaleLock()) continue
          if (Date.now() >= deadline) throw new BridgeStateError('state_registry_locked')
          await sleep(delay)
          delay = Math.min(delay * 2, 50)
          continue
        }
        if (code === 'ENOENT' || code === 'ENOTDIR' || code === 'EROFS') {
          throw new BridgeStateError('state_directory_unwritable', error)
        }
        throw new BridgeStateError('state_write_failed', error)
      }
    }
  }

  const releaseLedgerLock = (lock) => {
    if (!lockPath || !lock) return
    let held = null
    try {
      held = JSON.parse(readFileSync(lockPath, 'utf8'))
    } catch { return }
    if (!held || String(held.token || '') !== lock.token) return
    try { unlinkSync(lockPath) } catch { /* already gone */ }
    try {
      const directory = dirname(lockPath)
      const directoryFd = openSync(directory, 'r')
      try { fsyncSync(directoryFd) } catch { /* best effort */ }
      finally { closeSync(directoryFd) }
    } catch { /* best-effort lock durability */ }
  }

  const withLedgerLock = async (fn) => {
    const lock = await acquireLedgerLock()
    try {
      return fn()
    } finally {
      releaseLedgerLock(lock)
    }
  }

  // --------------------------------------------------------------- register
  const registerDelivery = (receipt) => withLedgerLock(() => {
    const loaded = loadLedgerLocked()
    const existing = loaded.deliveries[receipt.delivery_id]
    if (existing) return { duplicate: true, record: existing }
    const merged = { ...loaded.deliveries, [receipt.delivery_id]: receipt }
    writeLedger(merged, receipt.delivery_id)
    state.deliveries = merged
    return { duplicate: false }
  })

  const loadExistingReceipt = (deliveryId) => withLedgerLock(
    () => loadLedgerLocked().deliveries[deliveryId] || null,
  )

  // 已读回的原生 submitted 是单调事实：更新写盘时不允许被后到的 unknown 覆盖。
  const chooseReceiptForWrite = (existing, incoming) => {
    if (existing && String(existing.state) === 'submitted' && hasNativeIdentity(existing)
      && !(String(incoming.state) === 'submitted' && hasNativeIdentity(incoming))) {
      return existing
    }
    return incoming
  }

  const adoptLedgerReceipt = (receipt, ledgerReceipt) => {
    if (!ledgerReceipt || ledgerReceipt === receipt) return
    const native = ledgerReceipt.native && typeof ledgerReceipt.native === 'object'
      ? { ...ledgerReceipt.native }
      : { message_id: ledgerReceipt.native_message_id, rpc_id: ledgerReceipt.native_rpc_id, source: ledgerReceipt.native_source }
    receipt.adopted_from_ledger = true
    receipt.state = String(ledgerReceipt.state || 'unknown')
    receipt.detail = ledgerReceipt.detail || receipt.detail
    if (hasNativeIdentity(ledgerReceipt)) setNativeIdentity(receipt, native)
    if (ledgerReceipt.capability_gap) receipt.capability_gap = ledgerReceipt.capability_gap
    if (ledgerReceipt.last_readback) receipt.last_readback = ledgerReceipt.last_readback
    if (ledgerReceipt.readback_at) receipt.readback_at = ledgerReceipt.readback_at
  }

  // 宿主已受理后的写盘是尽力而为的留痕；失败只记录，不能反过来声称成功。
  const persistReceipt = async (receipt) => {
    try {
      const chosen = await withLedgerLock(() => {
        const loaded = loadLedgerLocked()
        const existing = loaded.deliveries[receipt.delivery_id]
        const next = chooseReceiptForWrite(existing, receipt)
        const merged = { ...loaded.deliveries, [receipt.delivery_id]: next }
        writeLedger(merged, receipt.delivery_id)
        state.deliveries = merged
        return next
      })
      if (chosen !== receipt) adoptLedgerReceipt(receipt, chosen)
      registry.last_write_at = nowIso()
      registry.last_write_error = null
      receipt.persisted = true
      if (receipt.evidence && typeof receipt.evidence === 'object') {
        receipt.evidence.persisted_at = registry.last_write_at
        delete receipt.evidence.persist_error
      }
      return true
    } catch (error) {
      if (isLedgerReadError(error)) markRegistryUnreadable(error)
      const failure = recordPersistFailure(error)
      receipt.persisted = false
      receipt.persist_error = failure
      if (receipt.evidence && typeof receipt.evidence === 'object') receipt.evidence.persist_error = failure
      return false
    }
  }

  // 首次登记失败的短时闩锁：同一进程内等待方不得把旧 pending 当成 duplicate 成功。
  const registrationFailures = new Map()
  const recordRegistrationFailure = (deliveryId, code, detail) => {
    registrationFailures.set(deliveryId, { code, detail, at: Date.now() })
    registry.registration_failures += 1
  }
  const currentRegistrationFailure = (deliveryId) => {
    const entry = registrationFailures.get(deliveryId)
    if (!entry) return null
    if (Date.now() - entry.at > REGISTRATION_FAILURE_TTL_MS) {
      registrationFailures.delete(deliveryId)
      return null
    }
    return entry
  }
  const clearRegistrationFailure = (deliveryId) => { registrationFailures.delete(deliveryId) }

  // ------------------------------------------------------------ startup load
  if (!statePath) {
    registry.readable = false
    registry.read_error = { code: 'state_file_not_configured', cause_code: null, message: 'state_file is not configured' }
  } else {
    try {
      const loaded = readLedger()
      if (!loaded.fresh) {
        const normalized = normalizeLoadedState(loaded.state)
        state = normalized.state
        registry.startup_recovered = normalized.recovered
        registry.initialized = true
        // 账本存在即证明该状态目录曾经完成过初始化：补一个标记，之后账本整体遗失时
        // 必须能与首次初始化区分开。旧版账本（网格目录）升级后也能获得该保护。
        ensureMarkerLocked()
      }
    } catch (error) {
      markRegistryUnreadable(error)
    }
  }
  state.schema_version = STATE_SCHEMA_VERSION
  if (!state.deliveries || typeof state.deliveries !== 'object' || Array.isArray(state.deliveries)) {
    state.deliveries = {}
  }

  // --------------------------------------------------------------- readback
  // 只认本会话自己的 append 面事件：fork 继承的旧前缀 seq 不大于登记基线，必须排除。
  // 同一 requestId 命中多条 durable user/message 视为归属不清，不得报 submitted。
  const scanUserMessages = (records, deliveryId, baselineSeq) => {
    const matches = []
    let sequenceUnavailable = false
    for (const record of Array.isArray(records) ? records : []) {
      const event = record && record.type === 'event' ? record.event : null
      if (!event || event.type !== 'user/message') continue
      const data = event.data && typeof event.data === 'object' ? event.data : {}
      const source = data.source && typeof data.source === 'object' ? data.source : {}
      if (textOf(source.rpcId) !== deliveryId) continue
      if (!data.id) continue
      if (source.kind !== undefined && source.kind !== 'user') continue
      if (event.surfaceOp !== undefined && event.surfaceOp !== 'append') continue
      if (!Number.isSafeInteger(event.seq)) { sequenceUnavailable = true; continue }
      if (!Number.isSafeInteger(baselineSeq)) return { matched: false, reason: 'native_baseline_unavailable' }
      if (event.seq <= baselineSeq) continue
      matches.push({
        message_id: String(data.id),
        event_seq: event.seq,
        event_type: String(event.type),
        surface_op: event.surfaceOp === undefined ? null : String(event.surfaceOp),
      })
    }
    if (sequenceUnavailable) return { matched: false, reason: 'event_sequence_unavailable' }
    if (matches.length === 0) return { matched: false, reason: 'no_matching_durable_user_message' }
    if (matches.length > 1) {
      return {
        matched: false,
        ambiguous: true,
        candidates: matches.length,
        message_ids: matches.map((item) => item.message_id).slice(0, 5),
        reason: 'ambiguous_multiple_durable_user_messages',
      }
    }
    return { matched: true, ...matches[0] }
  }

  // delivery_id/requestId -> 原生 message id：
  //  1) session/state 队列里的 rpcId 唯一命中 => queued（原生 inbox 仍待处理）
  //  2) session/events（或旧 session/page）里 source.rpcId 唯一命中且 seq > baseline => submitted
  //  3) 队列/事件多条命中（归属不清）、都没有、或没有读回能力 => unknown，并明确 capability gap
  const readbackDelivery = async (receipt, deliveryId) => {
    const capabilities = capabilityReport()
    const baselineSeq = Number.isSafeInteger(receipt.native_baseline_seq) ? receipt.native_baseline_seq : null
    const evidence = {
      observed_at: nowIso(),
      contract: 'dsh-session-controller',
      prompt_request_id: deliveryId,
      capabilities,
      baseline_seq: baselineSeq,
      state: null,
      events: null,
    }
    const gaps = []
    const hostState = { active: null, running: null, cursor: null, queue: null, observed_at: nowIso() }

    const stateResult = await readControllerState()
    if (stateResult.ok) {
      const value = stateResult.value && typeof stateResult.value === 'object' ? stateResult.value : {}
      hostState.active = value.active === true
      hostState.running = value.running === true
      hostState.cursor = Number.isSafeInteger(value.cursor) ? value.cursor : null
      hostState.queue = Array.isArray(value.queue) ? value.queue.length : null
      evidence.state = {
        available: true,
        active: hostState.active,
        running: hostState.running,
        cursor: hostState.cursor,
        queue_length: hostState.queue,
      }
      if (Array.isArray(value.queue)) {
        const queueHits = value.queue.filter((item) => item && typeof item === 'object'
          && textOf(item.rpcId) === deliveryId && item.id)
        if (queueHits.length === 1) {
          const hit = queueHits[0]
          return {
            status: 'queued',
            native: {
              message_id: String(hit.id),
              rpc_id: deliveryId,
              source: 'session/state.queue',
              placement: hit.placement === undefined ? null : String(hit.placement),
              observed_at: nowIso(),
              native_state: 'queued',
            },
            evidence,
            capability_gap: gaps,
            detail: 'native_inbox_item_mapped',
            host_state: hostState,
          }
        }
        if (queueHits.length > 1) {
          evidence.state.ambiguous = true
          evidence.state.rpc_id_hits = queueHits.length
          evidence.state.rpc_id_message_ids = queueHits.map((item) => String(item.id)).slice(0, 5)
          return {
            status: 'unknown',
            native: null,
            evidence,
            capability_gap: [...gaps, 'native_identity_ambiguous'],
            detail: 'ambiguous_queued_native_mapping',
            host_state: hostState,
          }
        }
      }
    } else {
      evidence.state = { available: false, error: stateResult.error }
      gaps.push('session/state')
    }

    const eventsResult = await readControllerEvents(hostState.cursor)
    if (eventsResult.ok) {
      const page = eventsResult.value && typeof eventsResult.value === 'object' ? eventsResult.value : {}
      const records = Array.isArray(page.records) ? page.records : []
      evidence.events = {
        available: true,
        via: eventsResult.via,
        cursor: Number.isSafeInteger(page.cursor) ? page.cursor : null,
        record_count: records.length,
        has_more: page.hasMore === true,
      }
      const match = scanUserMessages(records, deliveryId, baselineSeq)
      if (match.matched) {
        return {
          status: 'submitted',
          native: {
            message_id: match.message_id,
            rpc_id: deliveryId,
            source: eventsResult.via,
            event_seq: match.event_seq,
            event_type: match.event_type,
            surface_op: match.surface_op,
            observed_at: nowIso(),
            native_state: 'submitted',
          },
          evidence,
          capability_gap: gaps,
          detail: 'durable_user_message_mapped',
          host_state: hostState,
        }
      }
      evidence.events.matched = false
      evidence.events.reason = match.reason
      if (match.ambiguous) {
        evidence.events.ambiguous = true
        evidence.events.candidates = match.candidates
        evidence.events.message_ids = match.message_ids
        gaps.push('native_identity_ambiguous')
      }
      if (match.reason === 'native_baseline_unavailable') gaps.push('native_baseline_unavailable')
    } else {
      evidence.events = { available: false, error: eventsResult.error }
      gaps.push('session/events')
    }

    const ambiguous = Boolean(evidence.events && evidence.events.ambiguous)
    return {
      status: 'unknown',
      native: null,
      evidence,
      capability_gap: gaps,
      detail: ambiguous
        ? 'ambiguous_durable_user_message_mapping'
        : (baselineSeq === null && eventsResult.ok
          ? 'native_baseline_unavailable'
          : 'accepted_but_native_identity_not_found'),
      host_state: hostState,
    }
  }

  // 单调规则：durable user/message 一旦读回就保持 submitted；其余以最新读回为准。
  const applyReadback = (receipt, readback) => {
    receipt.readback_at = nowIso()
    receipt.capability_gap = readback.capability_gap
    receipt.last_readback = readback.evidence
    if (receipt.state === 'submitted' && hasNativeIdentity(receipt)) {
      if (readback.status === 'submitted') setNativeIdentity(receipt, readback.native)
      return receipt
    }
    if (readback.status === 'submitted') {
      receipt.state = 'submitted'
      receipt.detail = readback.detail
      setNativeIdentity(receipt, readback.native)
    } else if (readback.status === 'queued') {
      receipt.state = 'queued'
      receipt.detail = readback.detail
      setNativeIdentity(receipt, readback.native)
    } else {
      receipt.state = 'unknown'
      receipt.detail = readback.detail
      if (hasNativeIdentity(receipt)) markNativeStale(receipt)
    }
    return receipt
  }

  const exposeReceipt = (receipt) => {
    const stateValue = EXPOSED_STATES.has(receipt.state) ? receipt.state : 'unknown'
    return {
      state: stateValue,
      delivery_id: receipt.delivery_id,
      receipt,
      native: receipt.native || null,
      native_message_id: receipt.native_message_id || null,
      native_rpc_id: receipt.native_rpc_id || null,
      capability_gap: Array.isArray(receipt.capability_gap) ? receipt.capability_gap : capabilityGap(),
      persisted: receipt.persisted !== false,
    }
  }

  const shouldRetryReadback = (rb) => Boolean(
    rb
    && ((rb.status === 'unknown' && rb.detail === 'accepted_but_native_identity_not_found')
      || (rb.status === 'queued' && rb.detail === 'native_inbox_item_mapped'))
    && (!Array.isArray(rb.capability_gap) || rb.capability_gap.length === 0)
  )

  const readbackAndPersist = async (receipt, deliveryId) => {
    let readback
    try {
      readback = await readbackDelivery(receipt, deliveryId)
      applyReadback(receipt, readback)
      if (readbackRetryMs > 0 && shouldRetryReadback(readback)) {
        const deadline = Date.now() + readbackRetryMs
        while (!stopped && !expired() && Date.now() < deadline && shouldRetryReadback(readback)) {
          const remaining = deadline - Date.now()
          if (remaining <= 0) break
          await sleep(Math.min(readbackPollMs, remaining))
          if (stopped || expired()) break
          const nextReadback = await readbackDelivery(receipt, deliveryId)
          readback = nextReadback
          applyReadback(receipt, readback)
          if (readback.status === 'submitted') {
            break
          }
        }
      }
    } catch (error) {
      receipt.readback_at = nowIso()
      receipt.detail = receipt.detail || 'readback_error'
      receipt.evidence = receipt.evidence && typeof receipt.evidence === 'object' ? receipt.evidence : {}
      receipt.evidence.readback_error = clip(error && error.message || error, 200)
      readback = { host_state: null, status: 'unknown', evidence: null, capability_gap: capabilityGap() }
    }
    await persistReceipt(receipt)
    return readback
  }

  // --------------------------------------------------------------- identity
  const inflight = new Map()

  const envelopeTargetOk = (envelope) => String(envelope.host || '') === host
    && String(envelope.session_id || '') === sessionId
    && String(envelope.account || '') === account
    && String(envelope.workspace || '') === workspace

  const recordTargetOk = (receipt) => String(receipt.host || '') === host
    && String(receipt.session_id || '') === sessionId
    && String(receipt.account || '') === account
    && String(receipt.workspace || '') === workspace

  // 已用 ID：目标变化 403、任务/尝试/派工/内容变化 409；两种都绝不重复调用上游。
  const rejectIfUsed = (existing, envelope, sha) => {
    if (!envelopeTargetOk(envelope)) {
      return { status: 403, payload: { error: 'target_mismatch' } }
    }
    if (!recordTargetOk(existing)) {
      return { status: 403, payload: { error: 'target_mismatch' } }
    }
    if (String(existing.request_sha256 || '') !== sha) {
      return {
        status: 409,
        payload: {
          error: 'delivery_conflict',
          detail: '同一 delivery_id 的请求内容或归属已变化；拒绝重复投递',
        },
      }
    }
    return null
  }

  const unreadableDeliverResponse = (res, deliveryId) => {
    json(res, 503, {
      error: 'state_registry_unreadable',
      state: 'not_sent',
      delivery_state: 'unknown',
      delivery_id: deliveryId,
      needs_verification: true,
      recovery: registry.recovery,
      read_error: registry.read_error,
      detail: '旧投递登记无法确认，无法保证同一 ID 不被重复发送；已在调用宿主前拒绝，禁止从空库重发',
    })
  }

  const unreadableReceiptResponse = (res) => {
    json(res, 503, {
      error: 'state_registry_unreadable',
      state: 'unknown',
      needs_verification: true,
      recovery: registry.recovery,
      read_error: registry.read_error,
      detail: '投递登记损坏或遗失，回执只能待核；禁止自动补发',
    })
  }

  const registrationFailureResponse = (res, deliveryId, failure) => {
    json(res, 503, {
      error: failure.code,
      state: 'not_sent',
      delivery_id: deliveryId,
      needs_verification: false,
      detail: '投递意图未能落盘，已在调用宿主前拒绝；不返回重复成功',
      cause: failure.detail || null,
    })
  }

  const tlsRequired = config.tls_required === true
  const stopFile = typeof config.lifecycle_stop_file === 'string' ? config.lifecycle_stop_file : ''
  const expires = config.lifecycle_expires_at
  const boundedPilot = tlsRequired && stopFile !== '' && Number.isFinite(expires)
  if (stopFile && (!boundedPilot || expires <= Date.now()
      || expires > Date.now() + SHARED_PILOT_LIFECYCLE_MAX_MS || existsSync(stopFile))) {
    throw new Error('bridge_lifecycle_invalid')
  }
  let stopped = false
  const expired = () => boundedPilot && (Date.now() >= expires || existsSync(stopFile))
  const certFile = String(config.tls_cert_file || '')
  const keyFile = String(config.tls_key_file || '')
  if (tlsRequired && (!certFile || !keyFile)) throw new Error('bridge_tls_required')
  if (!tlsRequired && (certFile || keyFile)) throw new Error('bridge_tls_mode_invalid')
  const realDeliveryEnabled = () => {
    if (process.env.TRISESSION_ALLOW_REAL_DELIVERY === '0') return false
    if (config.allow_real_delivery === false) return false
    if (!Boolean(token)) return false
    const productionFixedTls = (
      tlsRequired && Boolean(certFile && keyFile)
      && config.allow_real_delivery === true && config.session_rebind === true
    )
    if (productionFixedTls || (boundedPilot && config.allow_real_delivery === true)) {
      return true
    }
    if (process.env.TRISESSION_ALLOW_REAL_DELIVERY === '1') {
      if (config.session_rebind === true && (!tlsRequired || config.allow_real_delivery !== true)) {
        return false
      }
      return !tlsRequired || Boolean(certFile && keyFile)
    }
    return false
  }
  const liveTarget = (targetId) => {
    const session = ctx?.sessions?.get?.(targetId)
    const agent = ctx?.agents?.get?.(targetId)
    const cwd = session?.header?.cwd
    if (!session || !agent || agent.session !== session || session.id !== targetId
        || session.header?.id !== targetId || typeof cwd !== 'string'
        || !win32.isAbsolute(cwd) || !win32.isAbsolute(workspace)
        || win32.resolve(cwd).toLowerCase() !== win32.resolve(workspace).toLowerCase()) return null
    return { session, agent }
  }
  const observeTarget = async (targetId) => {
    const before = liveTarget(targetId)
    const result = await readControllerState(targetId)
    const after = liveTarget(targetId)
    const observed = result.ok && result.value && typeof result.value === 'object' ? result.value : null
    const confirmed = typeof observed?.running === 'boolean'
      && (!('sessionId' in observed) || observed.sessionId === targetId)
      && (!tlsRequired || Boolean(before && after && before.session === after.session
          && before.agent === after.agent && observed.active === true))
    return { confirmed, running: confirmed ? observed.running : null,
      session_id: confirmed && tlsRequired ? before.session.id : null, observed }
  }
  const listener = async (req, res) => {
    if (stopped || expired()) { json(res, 503, { error: 'bridge_lifecycle_closed' }); return }
    const url = new URL(req.url || '/', `http://127.0.0.1:${port}`)
    if (!auth(req.headers.authorization, token)) {
      json(res, 401, { error: 'unauthorized' })
      return
    }
    try {
      if (req.method === 'GET' && url.pathname === '/rebind/target') {
        if (!tlsRequired || config.session_rebind !== true) {
          json(res, 404, { error: 'not_found' }); return
        }
        const targetId = url.searchParams.get('id') || ''
        if ([...url.searchParams].length !== 1 || !/^[A-Za-z0-9._:-]{1,256}$/.test(targetId)) {
          json(res, 400, { error: 'rebind_target_invalid' }); return
        }
        const { confirmed, running, session_id } = await observeTarget(targetId)
        json(res, 200, { host, account, workspace, host_version: hostVersion,
          target_state_readback: { confirmed, running, session_id } })
        return
      }
      if (req.method === 'GET' && url.pathname === '/health') {
        const { confirmed, running, session_id, observed } = await observeTarget(sessionId)
        let lockPresent = false
        try { statSync(lockPath); lockPresent = true } catch { lockPresent = false }
        json(res, 200, {
          host, account, workspace, session_id: sessionId, host_version: hostVersion,
          running: Boolean(observed?.running),
          target_state_readback: {
            confirmed, running, ...(tlsRequired ? { session_id } : {}),
          },
          capabilities: ['deliver', 'readback', 'stop'],
          readback: capabilityReport(),
          capability_gap: capabilityGap(),
          native_readback: {
            queue: capabilityReport().state,
            events: capabilityReport().events || capabilityReport().page,
            prompt_response_native_message_id: false,
          },
          attempt_scoped_stop: false,
          session_wide_cancel_supported: false,
          state_registry: {
            schema_version: state.schema_version,
            configured: registry.configured,
            initialized: registry.initialized,
            readable: registry.readable,
            needs_verification: registry.needs_verification,
            recovery: registry.recovery,
            read_error: registry.read_error,
            deliveries: Object.keys(state.deliveries).length,
            write_failures: registry.write_failures,
            registration_failures: registry.registration_failures,
            last_write_at: registry.last_write_at,
            last_write_error: registry.last_write_error,
            startup_recovered: registry.startup_recovered.slice(-20),
            startup_persist_error: registry.startup_persist_error,
            cross_process_lock: {
              implemented: Boolean(statePath),
              lock_file: lockPath ? basename(lockPath) : null,
              timeout_ms: lockTimeoutMs,
              stale_ms: lockStaleMs,
              present: lockPresent,
            },
          },
          auth: 'local-loopback-token', observed_at: nowIso(),
        })
        return
      }

      if (req.method === 'POST' && url.pathname === '/deliver') {
        if (!realDeliveryEnabled()) {
          json(res, 403, { error: 'real_delivery_disabled' })
          return
        }
        const envelope = await readBody(req)
        if (!envelope || typeof envelope !== 'object' || Array.isArray(envelope)) {
          json(res, 400, { error: 'bad_json' }); return
        }
        const deliveryId = String(envelope.delivery_id || '')
        const taskId = String(envelope.task_id || '')
        const attemptNo = String(envelope.attempt_no || '')
        if (!deliveryId || !taskId || !attemptNo) {
          json(res, 400, { error: 'missing_delivery_identity' }); return
        }
        if (!statePath) {
          json(res, 503, {
            error: 'state_file_not_configured',
            state: 'not_sent',
            delivery_id: deliveryId,
            needs_verification: true,
            detail: '未配置投递登记文件，无法在调用宿主前登记去重',
          })
          return
        }
        if (!registry.readable) {
          unreadableDeliverResponse(res, deliveryId)
          return
        }
        if (!envelopeTargetOk(envelope)) { json(res, 403, { error: 'target_mismatch' }); return }
        const sha = requestSha(envelope)

        // 同进程等待方：首投仍在进行时只等结算，绝不并发再次 prompt，也不拿旧 pending 当 duplicate。
        const localInflight = inflight.get(deliveryId)
        if (localInflight) {
          await localInflight.promise
          const failure = currentRegistrationFailure(deliveryId)
          if (failure) { registrationFailureResponse(res, deliveryId, failure); return }
          let record = null
          try {
            record = await loadExistingReceipt(deliveryId)
          } catch (error) {
            if (isLedgerReadError(error)) { markRegistryUnreadable(error); unreadableDeliverResponse(res, deliveryId); return }
            const classified = { code: error && error.code ? String(error.code) : 'state_write_failed', detail: clip(error && error.message || error) }
            registrationFailureResponse(res, deliveryId, classified)
            return
          }
          if (!record) {
            json(res, 503, {
              error: 'registration_not_observed',
              state: 'not_sent',
              delivery_id: deliveryId,
              needs_verification: false,
              detail: '首次投递未留下可确认登记，等待方不重复发送',
            })
            return
          }
          const rejection = rejectIfUsed(record, envelope, sha)
          if (rejection) { json(res, rejection.status, rejection.payload); return }
          await readbackAndPersist(record, deliveryId)
          json(res, 200, { ...exposeReceipt(record), duplicate: true })
          return
        }

        // 本请求成为该 delivery_id 的唯一在途发起方；占位在任何 await 之前完成。
        let releaseInflight = () => {}
        const gate = new Promise((resolveGate) => { releaseInflight = resolveGate })
        inflight.set(deliveryId, { promise: gate })
        try {
          const receipt = {
            ...(envelope.execution_workspace ? { execution_workspace: envelope.execution_workspace } : {}),
            receipt_id: 'DSH-' + deliveryId.replace(/[^A-Za-z0-9_-]/g, '').slice(-24),
            delivery_id: deliveryId, host, session_id: sessionId,
            account, workspace, task_id: taskId, attempt_no: attemptNo,
            dispatch_id: String(envelope.dispatch_id || ''),
            request_sha256: sha,
            state: 'pending',
            native: null,
            native_baseline_seq: null,
            registered_at: null,
            accepted_at: null,
            readback_at: null,
            persisted: false,
            evidence: {
              source: 'dsh-desktop-session-controller',
              host_version: hostVersion,
              prompt_request_id: deliveryId,
              registry: { pre_prompt_persisted: false, baseline_seq: null },
            },
          }
          let registration
          try {
            receipt.registered_at = nowIso()
            receipt.evidence.registry = { pre_prompt_persisted: false, baseline_seq: null }
            registration = await registerDelivery(receipt)
          } catch (error) {
            const code = error instanceof BridgeStateError ? error.code : 'state_write_failed'
            const ledgerRead = isLedgerReadError(error)
            if (ledgerRead) markRegistryUnreadable(error)
            else recordPersistFailure(error)
            const failure = {
              code,
              detail: clip(error && error.cause && error.cause.message || error && error.message || error),
            }
            recordRegistrationFailure(deliveryId, code, failure.detail)
            if (ledgerRead) {
              json(res, 503, {
                error: 'state_registry_unreadable',
                state: 'not_sent',
                delivery_state: 'unknown',
                delivery_id: deliveryId,
                needs_verification: true,
                recovery: registry.recovery,
                read_error: registry.read_error,
                detail: '投递登记读取失败，已在调用宿主前拒绝',
                cause: failure.detail,
              })
            } else {
              json(res, 503, {
                error: code,
                state: 'not_sent',
                delivery_id: deliveryId,
                needs_verification: false,
                detail: '投递意图未能落盘，已在调用宿主前拒绝',
                cause: failure.detail,
              })
            }
            return
          }

          if (registration.duplicate) {
            // 跨进程竞争：另一个桥进程已在同一账本登记了该 ID；本进程绝不再次 prompt。
            clearRegistrationFailure(deliveryId)
            const record = registration.record
            const rejection = rejectIfUsed(record, envelope, sha)
            if (rejection) { json(res, rejection.status, rejection.payload); return }
            await readbackAndPersist(record, deliveryId)
            json(res, 200, { ...exposeReceipt(record), duplicate: true })
            return
          }

          clearRegistrationFailure(deliveryId)
          receipt.persisted = true
          receipt.evidence.registry.pre_prompt_persisted = true
          receipt.evidence.registry.persisted_at = nowIso()

          // 登记落盘后、prompt 之前只读记录事件游标：events 读回只认 seq 大于该值的新事件，
          // 用于排除分叉继承前缀。该补充信息写盘失败不阻塞已登记的投递。
          try {
            const baseline = await readControllerState()
            if (baseline.ok) {
              const baselineValue = baseline.value && typeof baseline.value === 'object' ? baseline.value : {}
              if (Number.isSafeInteger(baselineValue.cursor)) {
                receipt.native_baseline_seq = baselineValue.cursor
                receipt.evidence.registry.baseline_seq = baselineValue.cursor
                await persistReceipt(receipt)
              }
            }
          } catch { /* baseline is optional readback metadata */ }

          if (envelope.execution_workspace) {
            const fresh = await readControllerState()
            const target = fresh.ok && fresh.value
            if (!target || target.running !== false
                || ('sessionId' in target && target.sessionId !== sessionId)) {
              receipt.state = 'blocked'
              receipt.detail = 'isolated_target_not_idle'
              receipt.readback_at = nowIso()
              await persistReceipt(receipt)
              json(res, 200, { ...exposeReceipt(receipt), state: 'blocked' })
              return
            }
          }
          let accepted = false
          try {
            if (stopped || expired()) throw new Error('bridge_lifecycle_closed')
            const result = await controller().prompt({
              sessionId, requestId: deliveryId, mode: 'queue',
              content: [{ type: 'text', text: promptText(envelope, deliveryId, taskId, attemptNo) }],
            }, new AbortController().signal)
            accepted = Boolean(result && result.accepted === true)
            if (!accepted) {
              receipt.state = 'unknown'
              receipt.detail = 'prompt_not_accepted_unknown'
              receipt.evidence.prompt = { accepted: false, accepted_at: null }
            } else {
              receipt.state = 'queued'
              receipt.detail = 'accepted_pending_native_readback'
              receipt.accepted_at = nowIso()
              receipt.evidence.prompt = { accepted: true, accepted_at: receipt.accepted_at }
            }
          } catch (error) {
            receipt.state = 'unknown'
            receipt.detail = 'upstream_response_unknown'
            receipt.evidence.prompt = { accepted: false, accepted_at: null }
            receipt.evidence.transport_error = clip(error && error.message || error, 200)
          }
          receipt.readback_at = nowIso()
          await persistReceipt(receipt)
          if (accepted) await readbackAndPersist(receipt, deliveryId)
          json(res, 200, exposeReceipt(receipt))
          return
        } finally {
          inflight.delete(deliveryId)
          releaseInflight()
        }
      }

      if (req.method === 'GET' && url.pathname.startsWith('/receipt/')) {
        const deliveryId = decodeURIComponent(url.pathname.slice('/receipt/'.length))
        if (!statePath) {
          json(res, 503, {
            error: 'state_file_not_configured', state: 'unknown',
            needs_verification: true, delivery_id: deliveryId,
            detail: '未配置投递登记文件，回执无法核验',
          })
          return
        }
        if (!registry.readable) { unreadableReceiptResponse(res); return }
        let receipt = null
        try {
          receipt = await loadExistingReceipt(deliveryId)
        } catch (error) {
          if (isLedgerReadError(error)) { markRegistryUnreadable(error); unreadableReceiptResponse(res); return }
          json(res, 503, {
            error: error && error.code ? String(error.code) : 'state_read_failed',
            state: 'unknown', needs_verification: true, delivery_id: deliveryId,
            detail: clip(error && error.message || error),
          })
          return
        }
        if (!receipt) { json(res, 404, { error: 'unknown_delivery' }); return }
        if (!recordTargetOk(receipt)) { json(res, 403, { error: 'target_mismatch' }); return }
        const localInflight = inflight.get(deliveryId)
        if (localInflight) {
          await localInflight.promise
          try {
            receipt = await loadExistingReceipt(deliveryId) || receipt
          } catch { /* keep the last known receipt */ }
        }
        const readback = await readbackAndPersist(receipt, deliveryId)
        json(res, 200, {
          delivery_id: deliveryId,
          state: EXPOSED_STATES.has(receipt.state) ? receipt.state : 'unknown',
          receipt,
          native: receipt.native || null,
          native_message_id: receipt.native_message_id || null,
          native_rpc_id: receipt.native_rpc_id || null,
          capability_gap: Array.isArray(receipt.capability_gap) ? receipt.capability_gap : capabilityGap(),
          persisted: receipt.persisted !== false,
          host_status: EXPOSED_STATES.has(receipt.state) ? receipt.state : 'unknown',
          host_state: readback.host_state,
        })
        return
      }

      if (req.method === 'POST' && url.pathname === '/stop') {
        if (!realDeliveryEnabled()) {
          json(res, 403, { error: 'real_delivery_disabled' }); return
        }
        const body = await readBody(req) || {}
        const requestedAt = nowIso()
        const taskId = String(body.task_id || '')
        const attemptNo = String(body.attempt_no || '')
        const dispatchId = String(body.dispatch_id || '')
        let deliveries = state.deliveries
        try {
          deliveries = await withLedgerLock(() => loadLedgerLocked().deliveries)
          state.deliveries = deliveries
        } catch { /* stop 匹配用内存快照即可，绝不因此调用取消 */ }
        const exact = Object.values(deliveries).filter((item) =>
          String(item.task_id || '') === taskId && String(item.attempt_no || '') === attemptNo
          && (!dispatchId || String(item.dispatch_id || '') === dispatchId)
          && String(item.host || '') === host && String(item.session_id || '') === sessionId
          && String(item.account || '') === account && String(item.workspace || '') === workspace)
        // DSH 0.2.2-rc.5 的 session/cancel 只接受 sessionId，作用对象是调用时的活动 Agent：
        // 无法按 delivery/attempt 定位，也不能证明只停当前轮次，因此逐尝试停止保持 unconfirmed，
        // 且本桥永远不调用 session/cancel（调用计数恒为 0）。
        const evidence = {
          requestedAt, observedAt: nowIso(), cancelled: false,
          session_cancel_invocations: 0,
          task_id: taskId, attempt_no: attemptNo,
          reason: 'whole_session_cancel_not_attempt_scoped',
          source: 'dsh-desktop-session-controller',
          attempt_scoped_stop: false,
          matched_deliveries: exact.length,
        }
        if (!exact.length) {
          json(res, 404, {
            state: 'unconfirmed',
            detail: '没有与当前任务/尝试匹配的投递；未发出整会话取消',
            evidence,
          })
          return
        }
        json(res, 200, {
          state: 'unconfirmed',
          detail: 'DSH 宿主取消只能作用于整会话，不能证明仅当前轮次停止；保持待核，未发出取消',
          evidence,
        })
        return
      }

      json(res, 404, { error: 'not_found' })
    } catch (error) {
      json(res, 500, { error: 'bridge_error', detail: clip(error && error.message || error, 300) })
    }
  }
  const server = tlsRequired
    ? createHttpsServer({ cert: readFileSync(certFile), key: readFileSync(keyFile), minVersion: 'TLSv1.3' }, listener)
    : createHttpServer(listener)

  ctx.effect(() => {
    const close = () => {
      stopped = true
      clearInterval(timer)
      return new Promise((resolve) => {
        server.close(() => resolve())
        server.closeAllConnections?.()
      })
    }
    const timer = boundedPilot ? setInterval(() => { if (expired()) void close() }, 250) : null
    server.listen(port, '127.0.0.1')
    return close
  })
}

function promptText(envelope, deliveryId, taskId, attemptNo) {
  const title = String(envelope.task_title || envelope.title || '')
  if (envelope.kind === 'message') {
    return `【三原协作桥接】delivery_id=${deliveryId}\n来自 ${envelope.from_role || ''} 的消息：\n${envelope.body || ''}\n请在原会话中处理；不要重复派发。`
  }
  const executionRoot = envelope.execution_workspace ? '\n本次独立工作树：' + envelope.execution_workspace + '（文件操作和终端命令均在此目录执行）' : ''
  if (envelope.transport === 'mcp-claim') {
    if (executionRoot) {
      return `【协作任务通知】\ndelivery_id=${deliveryId}\ntask_id=${taskId}\nattempt=${attemptNo}${executionRoot}\n任务范围：${envelope.scope || ''}\n请在此会话领取，领取成功后按上面的任务范围执行。未领取前不要执行，不新建会话。`
    }
    return `【协作任务通知】\ndelivery_id=${deliveryId}\ntask_id=${taskId}\nattempt=${attemptNo}${executionRoot}\n请在本会话使用 trisession_list_tasks 和 trisession_claim_task 领取此任务。领取成功后按任务范围执行，再用 trisession_submit_result 交回。尚未可领取时等待协调器读回，不执行任务，不新建会话。`
  }
  return `【三原协作桥接任务】\ndelivery_id=${deliveryId}\ntask_id=${taskId}\nattempt=${attemptNo}\n标题：${title}\n任务角色：${envelope.task_role || ''}\n准写范围：${envelope.write_scope || ''}\n任务范围：${envelope.scope || ''}${executionRoot}\n请在本会话中执行并交回；不要新建会话或重复派发。`
}
