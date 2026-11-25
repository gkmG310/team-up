import { execFile } from 'node:child_process'
import { readFileSync, realpathSync } from 'node:fs'
import { isAbsolute } from 'node:path'
import { fileURLToPath } from 'node:url'
import { promisify } from 'node:util'
import { startWakeBridge } from './wake.js'

const run = promisify(execFile)
const candidate = fileURLToPath(new URL('../../../', import.meta.url))
const manifest = JSON.parse(readFileSync(new URL('../../../mcp/tools.json', import.meta.url), 'utf8'))
const endpoint = 'opencode'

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
  id: 'trisession-opencode',
  async setup(ctx) {
    const options = ctx.options ?? {}
    if (options.enabled !== true) return
    if (options.source !== 'synthetic' && options.source !== 'real') {
      throw new Error('必须明确配置 OpenCode 接入来源')
    }
    if (options.source === 'real' && process.env.TRISESSION_ALLOW_REAL_DELIVERY !== '1') return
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
        realDirectory(ctx.location.directory) !== directory) return
    async function verifyTarget() {
      const session = await ctx.session.get({ sessionID: options.targetSessionId })
      return session?.id === options.targetSessionId &&
        session.projectID === options.targetProjectId &&
        !session.parentID &&
        !session.time?.archived &&
        realDirectory(session.location.directory) === directory
    }
    if (!await verifyTarget()) return

    const lifetime = new AbortController()
    let ready = false
    function canDispatch(context) {
      return ready && !lifetime.signal.aborted && context?.sessionID === options.targetSessionId &&
        context.signal && !context.signal.aborted &&
        (options.source !== 'real' || process.env.TRISESSION_ALLOW_REAL_DELIVERY === '1')
    }
    const registry = await ctx.tool.transform((editor) => {
      for (const tool of manifest.tools) {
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
      stopWake = await startWakeBridge(ctx, options, verifyTarget, lifetime.signal)
    } catch (error) {
      lifetime.abort()
      await registry.dispose()
      throw error
    }
    ready = true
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