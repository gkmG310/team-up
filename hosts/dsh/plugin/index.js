import { mountApprovalClient } from './approval_client.js'
/**
 * Thin DSH host guard for the trisession MCP tools.
 *
 * The plugin is the sole mount point for one official dsh-mcp-client instance.
 * It installs a monotonic guard before the client can register tools, then
 * verifies the exact public tool set, and only then marks the instance ready.
 *
 * A protected execution must enter pre-execute and pass the guard during the
 * same mount. A prepared call from another mount, or a call waiting in the old
 * approval pipeline, cannot be admitted by the new client. Weak execution
 * references avoid retaining calls cancelled before dispatch.
 *
 * Config:
 *   targetSessionId: exact native DSH SessionId of the one allowed old session
 *   mcp: official dsh-mcp-client config; mcp.serverName must be "trisession"
 *   toolsManifest: absolute path to the one versioned mcp/tools.json
 *   mcpClientModuleUrl: synthetic-only module URL (deployment uses package dep)
 *   hooks.beforeSend: synthetic-only async barrier before the MCP body
 *   hooks.afterDispatch: synthetic-only pending-admission observer after cleanup
 */
import fs from 'node:fs'

export const name = 'trisession-thin-guard'
export const inject = ['tools']

const FIXED_SERVER_NAME = 'trisession'

function loadManifest(config) {
  const manifestPath = String(config?.toolsManifest || '').trim()
  if (!manifestPath) throw new Error('tools_manifest_missing')
  const manifest = JSON.parse(fs.readFileSync(manifestPath, 'utf8'))
  const tools = Array.isArray(manifest?.tools) ? manifest.tools : []
  const names = tools.map((tool) => String(tool?.name || '')).filter(Boolean)
  if (!names.length || names.length !== tools.length || new Set(names).size !== names.length) {
    throw new Error('tools_manifest_invalid')
  }
  return names
}

function deny(code, reason) {
  return { reason, info: { name: 'trisession-thin-guard', code } }
}

function deniedResult(code, reason) {
  return {
    isError: true,
    content: [{ type: 'text', text: `Error: ${reason}` }],
    error: { message: reason, info: { name: 'trisession-thin-guard', code } },
  }
}

function publicName(serverName, rawName) {
  return `mcp__${serverName}__${rawName}`
}

export async function apply(ctx, config) {
  const targetSessionId = String(config?.targetSessionId || '').trim()
  const mcp = config?.mcp
  const approvalPilot = config?.approvalPilot === true
  const sharedLedgerPilot = config?.sharedLedgerPilot === true
  if (sharedLedgerPilot && !approvalPilot) throw new Error('shared_pilot_requires_approval_guard')
  const serverName = String(mcp?.serverName || '').trim()
  const beforeSend = config?.hooks?.beforeSend
  const afterDispatch = config?.hooks?.afterDispatch

  if (!targetSessionId) throw new Error('target_session_missing')
  if (!mcp || !mcp.transport) throw new Error('mcp_config_missing')
  if (serverName !== FIXED_SERVER_NAME) {
    throw new Error(`server_name_unsupported: ${serverName || '(empty)'}`)
  }
  if (config?.serverName !== undefined && config.serverName !== serverName) {
    throw new Error('server_name_config_mismatch')
  }
  const allRaw = loadManifest(config)
  const requiredRaw = approvalPilot && !sharedLedgerPilot ? allRaw.filter((name) => name !== 'trisession_send_message') : allRaw
  if (approvalPilot && (beforeSend || afterDispatch)) throw new Error('approval_test_hook_forbidden')
  const expected = new Set(requiredRaw.map((raw) => publicName(serverName, raw)))
  if (expected.size !== requiredRaw.length) throw new Error('expected_tool_set_invalid')

  const moduleUrl = config.mcpClientModuleUrl
    || (config.mcpClientModule ? '' : import.meta.resolve('@deepseek-ai/dsh-mcp-client'))
  const mcpClientModule = config.mcpClientModule || await import(moduleUrl)
  if (approvalPilot && config.mcpClientModule) throw new Error('approval_mock_client_forbidden')

  const prefix = `mcp__${serverName}__`
  const protectedCall = (exec) => String(exec.name || '').startsWith(prefix)
  let ready = false
  let disposed = false
  let clientHandle
  const started = new WeakSet()
  const admitted = new WeakSet()
  const executing = new WeakSet()
  let pending = 0

  const callerError = (exec) => {
    const caller = exec.agent && String(exec.agent.id || '')
    if (!caller) return ['CALLER_ID_MISSING', '缺少宿主调用者身份']
    if (caller !== targetSessionId || exec.parent !== undefined) {
      return ['TARGET_SESSION_ONLY', '仅绑定的目标旧会话可以调用该 MCP 工具']
    }
    return null
  }

  const stopPreflight = ctx.on('tools/pre-execute', (exec, next) => {
    if (protectedCall(exec) && ready && !disposed) started.add(exec)
    return next()
  })
  const guard = ctx.tools.guard((exec) => {
    if (!protectedCall(exec)) return undefined
    if (!ready || disposed) return deny('GUARD_NOT_READY', 'guard 尚未就绪；受保护工具保持关闭')
    if (!expected.has(exec.name)) return deny('TOOL_NOT_ALLOWED', '当前版本没有登记此工具')
    const error = callerError(exec)
    if (error) return deny(...error)
    if (!started.delete(exec)) {
      return deny('ADMISSION_MISSING', '调用未进入当前保护生命周期')
    }
    // The host's retained selection revalidates the exact registration again
    // at dispatchToolBody, even if another execute hook waits after this guard.
    if (!exec.toolSet || !ctx.tools.executable(exec.name, exec.agent, exec.toolSet)) {
      return deny('SELECTION_REQUIRED', '缺少此轮宿主工具选择，或选择已过期')
    }
    admitted.add(exec)
    return undefined
  })

  const executeGuard = async (exec, next) => {
    if (!protectedCall(exec)) return next()
    if (!ready || disposed) {
      return deniedResult('GUARD_NOT_READY', 'guard 尚未就绪；受保护工具保持关闭')
    }
    if (!admitted.delete(exec)) {
      return deniedResult('ADMISSION_MISSING', '调用未经当前保护生命周期准入')
    }
    const error = callerError(exec)
    if (error) return deniedResult(...error)
    pending += 1
    try {
      if (typeof beforeSend === 'function') await beforeSend(exec)
      if (!ready || disposed) {
        return deniedResult('LIFECYCLE_REVOKED', '保护生命周期已撤销，旧请求不得转发')
      }
      executing.add(exec)
      return await next()
    } finally {
      executing.delete(exec)
      pending -= 1
      if (typeof afterDispatch === 'function') afterDispatch(pending)
    }
  }
  ctx.on('tools/execute', executeGuard)

  const cleanup = async () => {
    if (disposed) return
    disposed = true
    ready = false
    try {
      if (clientHandle) await clientHandle.dispose()
    } finally {
      stopPreflight()
      guard()
    }
  }
  ctx.effect(() => cleanup)

  try {
    if (approvalPilot) {
      const assertLive = (exec) => {
        if (!ready || disposed || exec.signal?.aborted || !executing.has(exec)
            || callerError(exec) || !ctx.tools.executable(exec.name, exec.agent, exec.toolSet)) {
          throw new Error('approval_execution_revoked')
        }
      }
      clientHandle = await mountApprovalClient(ctx, mcp, mcpClientModule.createMcpToolDefinition,
                                               moduleUrl, requiredRaw, assertLive)
    } else {
      clientHandle = ctx.plugin(mcpClientModule, mcp)
      await clientHandle
    }
    if (disposed) throw new Error('plugin_disposed_during_startup')

    // Verify the exact public tool set before allowing any protected call.
    const names = ctx.tools.definitions
      ? [...ctx.tools.definitions()].map((definition) => String(definition.name || ''))
      : []
    const registered = new Set(names.filter((name) => name.startsWith(prefix)))
    const missing = [...expected].filter((name) => !registered.has(name))
    const extra = [...registered].filter((name) => !expected.has(name))
    if (missing.length || extra.length) {
      throw new Error(`protected_tool_set_mismatch: missing=${missing.join(',')} extra=${extra.join(',')}`)
    }

    ready = true
  } catch (error) {
    try { await cleanup() } catch { /* already failing */ }
    throw error
  }
}
