import { execFile } from 'node:child_process'
import { createHash, createHmac } from 'node:crypto'
import { setTimeout as delay } from 'node:timers/promises'
import { readFileSync, realpathSync, writeFileSync } from 'node:fs'
import { isAbsolute } from 'node:path'
import { fileURLToPath } from 'node:url'
import { promisify } from 'node:util'
import { startWakeBridge } from './wake.js'

const run = promisify(execFile)
const candidate = fileURLToPath(new URL('../../../', import.meta.url))
const manifest = JSON.parse(readFileSync(new URL('../../../mcp/tools.json', import.meta.url), 'utf8'))
const endpoint = 'opencode'
const protectedTools = new Map([
  ['trisession_list_tasks', 'list_mcp_tasks'],
  ['trisession_claim_task', 'claim_mcp_task'],
  ['trisession_submit_result', 'submit_mcp_result'],
  ['trisession_read_inbox', 'read_mcp_inbox'],
  ['trisession_send_message', 'send_mcp_message'],
])

function protectedClient(options) {
  const config = JSON.parse(readFileSync(options.connectionFile, 'utf8'))
  if (typeof config.connectionId !== 'string' || !/^OC-[a-f0-9]{24}$/.test(config.connectionId) ||
      typeof config.connectionProof !== 'string' || !/^[a-f0-9]{64}$/.test(config.connectionProof)) {
    throw new Error('OpenCode protected connection is invalid')
  }
  const entry = fileURLToPath(new URL('../../../scripts/opencode_pipe_entry.py', import.meta.url))
  let current = config
  const request = async (op, payload, signal, credentials) => {
    const task = run(options.pythonExe, ['-I', '-B', entry, options.configDir],
      { windowsHide: true, signal, timeout: 10000, maxBuffer: 1024 * 1024 })
    task.child.stdin.on('error', () => {})
    task.child.stdin.end(JSON.stringify({ op, ...payload, connection_id: credentials.connectionId,
      connection_proof: credentials.connectionProof }), 'utf8')
    return JSON.parse((await task).stdout)
  }
  const client = (op, payload, signal) => request(op, payload, signal, current)
  client.fixed = () => {
    const credentials = current
    return (op, payload, signal) => request(op, payload, signal, credentials)
  }
  client.installed = (op, payload, signal) => request(op, payload, signal, config)
  client.adopt = ({ connectionId, generation, sessionId }) => {
    if (!/^OC-[a-f0-9]{24}$/.test(connectionId) || !/^[1-9][0-9]*$/.test(generation) ||
        !/^[A-Za-z0-9._:-]{1,256}$/.test(sessionId)) throw new Error('OpenCode binding is invalid')
    const scope = `teamup-opencode-rebind:${generation}:${sessionId}`
    const key = createHash('sha256').update(config.connectionProof, 'ascii').digest('hex')
    current = generation === '1' ? config : { connectionId,
      connectionProof: createHmac('sha256', key).update(scope, 'ascii').digest('hex') }
  }
  return client
}

async function callProtected(pipe, tool, input, context, signal, assertLive) {
  if (!input.taskId || input.includeArchived) return '仅开放本次试点任务'
  const hostCallId = createHash('sha256')
    .update(JSON.stringify([context.sessionID, context.messageID, context.id])).digest('hex')
  const deadline = Date.now() + 120000
  const proofDeadline = Date.now() + 5000
  let approval
  do {
    assertLive()
    approval = await pipe('approval_request', {
      endpoint_id: endpoint, tool_name: tool, tool_args: input, host_call_id: hostCallId,
    }, signal)
    if (tool !== 'trisession_claim_task' || approval?.code !== 'approval_dispatch_required' ||
        Date.now() >= proofDeadline) break
    // The native event and context projections may arrive just after the model calls the tool.
    await delay(300, undefined, { signal })
  } while (true)
  const requestId = approval?.requestId
  if (!approval?.ok || !/^[a-f0-9]{64}$/.test(requestId || '')) {
    return '协调器未创建审批：' + (approval?.code ?? 'unknown')
  }
  const status = () => pipe('approval_status', { endpoint_id: endpoint, request_id: requestId, cancel: false }, signal)
  while (approval.ok && approval.state === 'pending' && Date.now() < deadline) {
    await delay(450, undefined, { signal })
    assertLive()
    approval = await status()
  }
  if (approval?.ok && approval.state === 'committed') return JSON.stringify(approval)
  if (!approval?.ok || approval.state !== 'issued' ||
      !/^[A-Za-z0-9_-]{1,128}$/.test(approval.proofNonce || '')) {
    return '审批未签发：' + (approval?.state ?? approval?.code ?? 'unknown')
  }
  assertLive()
  try {
    const result = await pipe(protectedTools.get(tool), { endpoint_id: endpoint, tool_name: tool, tool_args: input,
      proof_nonce: approval.proofNonce, approval_request_id: requestId }, signal)
    if (result?.mcp_result?.structuredContent) return JSON.stringify(result.mcp_result.structuredContent)
    return '协调器未记账：' + (result?.code ?? 'unknown')
  } catch {
    // Only the original request may be read after an ambiguous transport result.
    const observed = await status()
    if (observed?.ok && observed.state === 'committed' && observed.tool === tool) return JSON.stringify(observed)
    throw new Error('OpenCode approval delivery is unconfirmed')
  }
}

function realDirectory(path) {
  const resolved = realpathSync(path)
  return process.platform === 'win32' ? resolved.toLowerCase() : resolved
}

async function callMcp(options, tool, input, signal) {
  const request = { jsonrpc: '2.0', id: 2, method: 'tools/call', params: { name: tool, arguments: input } }
  const frames = [
    { jsonrpc: '2.0', id: 1, method: 'initialize', params: { protocolVersion: manifest.protocolVersion } },
    { jsonrpc: '2.0', method: 'notifications/initialized' },
    request,
  ]
  const args = ['-B', '-P', '-S', '-m', 'trisession.mcp_server', '--transport', 'stdio',
    '--endpoint', endpoint, '--state-dir', options.stateDir, '--config-dir', options.configDir,
    '--source', options.source, '--mode', options.source === 'real' || options.wake?.enabled === true ? 'native' : 'synthetic']
  const childEnv = {
    PYTHONPATH: fileURLToPath(new URL('../../../src', import.meta.url)),
    PYTHONIOENCODING: 'utf-8',
    TRISESSION_EXPECTED_SESSION_ID: options.targetSessionId,
    TRISESSION_EXPECTED_WORKSPACE: options.targetDirectory,
  }
  for (const name of ['SystemRoot', 'WINDIR', 'PATH', 'TEMP', 'TMP']) {
    if (process.env[name]) childEnv[name] = process.env[name]
  }
  if (options.source === 'real') {
    childEnv.TRISESSION_ALLOW_REAL_DELIVERY = process.env.TRISESSION_ALLOW_REAL_DELIVERY
  } else {
    for (const name of ['TRISESSION_OBSERVER_LOG', 'TRISESSION_RUN_ID']) {
      if (process.env[name]) childEnv[name] = process.env[name]
    }
  }
  const result = run(options.pythonExe, args, {
    cwd: candidate,
    env: childEnv,
    windowsHide: true,
    timeout: 15000,
    maxBuffer: 1024 * 1024,
    signal,
  })
  result.child.stdin.on('error', () => {}) // The coordinator may fail closed before reading stdio.
  result.child.stdin.end(frames.map((frame) => JSON.stringify(frame)).join('\n') + '\n', 'utf8')
  const { stdout } = await result
  const messages = stdout.trim().split(/\r?\n/).map((line) => JSON.parse(line))
  const handshake = messages.find((message) => message.id === 1)?.result
  const reply = messages.find((message) => message.id === 2)?.result
  if (handshake?.serverInfo?.name !== 'trisession-mcp' ||
      handshake.protocolVersion !== manifest.protocolVersion || !Array.isArray(reply?.content)) {
    throw new Error('协调器未返回有效的 MCP 回执')
  }
  const content = reply.content.filter((item) => item.type === 'text').map((item) => item.text).join('\n')
  return reply.isError === true ? 'MCP: ' + (reply._meta?.errorCode ?? 'rejected') + '\n' + content : content
}

export default {
  id: 'teamup-r9-opencode-desktop',
  async setup(ctx) {
    const options = { ...ctx.options }
    let lastPhase
    const report = (phase) => {
      if (!options.statusFile || !isAbsolute(options.statusFile) || phase === lastPhase) return
      try {
        writeFileSync(options.statusFile, JSON.stringify({ phase, at: new Date().toISOString() }))
        lastPhase = phase
      } catch { /* Host-local status is diagnostic only. */ }
    }
    report('setup')
    if (options.enabled !== true) return
    if (options.source !== 'synthetic' && options.source !== 'real') {
      throw new Error('必须明确配置 OpenCode 接入来源')
    }
    const real = options.source === 'real'
    if (real && (options.hostVersion !== '2.4.2' || !isAbsolute(options.connectionFile || ''))) {
      report('configuration-rejected')
      return
    }
    for (const flag of ['targetSessionId', 'targetProjectId', 'targetDirectory', 'pythonExe', 'stateDir', 'configDir']) {
      if (typeof options[flag] !== 'string' || !options[flag].trim()) {
        throw new Error('缺少 OpenCode 接入参数 ' + flag)
      }
    }
    for (const flag of ['pythonExe', 'stateDir', 'configDir', 'targetDirectory']) {
      if (!isAbsolute(options[flag])) throw new Error(flag + ' 必须是绝对路径')
    }
    const directory = realDirectory(options.targetDirectory)
    if (ctx.location?.project?.id !== options.targetProjectId ||
        realDirectory(ctx.location.directory) !== directory) {
      report('location-rejected')
      return
    }
    async function verifyTarget(sessionId = options.targetSessionId) {
      const session = await ctx.session.get({ sessionID: sessionId })
      return session?.id === sessionId &&
        session.projectID === options.targetProjectId &&
        !session.parentID &&
        !session.time?.archived &&
        realDirectory(session.location.directory) === directory
    }
    if (!options.sessionRebind && !await verifyTarget()) {
      report('session-rejected')
      return
    }
    report('target-verified')
    const pipe = real ? protectedClient(options) : undefined

    const lifetime = new AbortController()
    let ready = false
    function canDispatch(context) {
      return ready && !lifetime.signal.aborted && context?.sessionID === options.targetSessionId &&
        context.signal && !context.signal.aborted &&
        (!real || [context.messageID, context.id].every((value) =>
          typeof value === 'string' && value.length > 0 && value.length <= 192))
    }
    const registry = await ctx.tool.transform((editor) => {
      for (const tool of manifest.tools) {
        if (real && !protectedTools.has(tool.name)) continue
        if (real && tool.name === 'trisession_send_message' && options.sharedLedgerPilot !== true) continue
        editor.add({
          name: tool.name,
          description: tool.description,
          input: tool.inputSchema,
          options: { codemode: false },
          async execute(input, context) {
            if (!canDispatch(context)) return { content: '仅绑定的 OpenCode 原会话可以调用协调器' }
            await ctx.permission.assert({
              sessionID: context.sessionID,
              agent: context.agent,
              source: { type: 'tool', id: context.id, messageID: context.messageID },
              action: tool.name,
              resources: ['*'],
            })
            if (!canDispatch(context)) return { content: 'OpenCode call revoked' }
            const valid = await verifyTarget()
            if (!valid || !canDispatch(context)) return { content: 'OpenCode 会话绑定已失效' }
            const signal = AbortSignal.any([context.signal, lifetime.signal])
            try {
              if (real) {
                const assertLive = () => {
                  if (!canDispatch(context)) throw new Error('OpenCode call revoked')
                }
                return { content: await callProtected(pipe.fixed(), tool.name, input, context, signal, assertLive) }
              }
              return { content: await callMcp(options, tool.name, input, signal) }
            } catch {
              return { content: '协调器调用未确认。请按原任务和回执核对后再继续。' }
            }
          },
        })
      }
    })
    let stopWake
    try {
      stopWake = await startWakeBridge(ctx, options, verifyTarget, lifetime.signal, pipe, report)
    } catch (error) {
      lifetime.abort()
      await registry.dispose()
      throw error
    }
    ready = true
    report('tools-ready')
    return async () => {
      ready = false
      lifetime.abort()
      try {
        await stopWake?.()
      } finally {
        await registry.dispose()
      }
    }
  },
}
