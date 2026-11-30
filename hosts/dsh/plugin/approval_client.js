import { createRequire } from 'node:module'
import { pathToFileURL } from 'node:url'
import { setTimeout as delay } from 'node:timers/promises'

export async function mountApprovalClient(ctx, mcp, factory, moduleUrl, rawNames, assertLive) {
  if (typeof factory !== 'function' || mcp.transport !== 'stdio') {
    throw new Error('approval_transport_unavailable')
  }
  const credential = mcp.env?.TRISESSION_CONNECTION_PROOF
  if (typeof credential !== 'string' || !/^[0-9a-f]{64}$/.test(credential)
      || !mcp.env?.TRISESSION_CONNECTION_ID) {
    throw new Error('approval_connection_unconfigured')
  }
  const require = createRequire(moduleUrl)
  const sdk = await import(pathToFileURL(require.resolve('@modelcontextprotocol/client')))
  const { StdioClientTransport } = await import(pathToFileURL(require.resolve('@modelcontextprotocol/client/stdio')))
  const client = new sdk.Client({ name: 'trisession-dsh-approval', version: '0.1.0' })
  const transport = new StdioClientTransport({
    command: mcp.command, args: mcp.args, cwd: mcp.cwd, env: mcp.env, stderr: 'ignore',
  })
  const disposers = []
  const outstanding = new Set()
  const dispose = async () => {
    for (const disposeTool of disposers.splice(0)) disposeTool()
    try {
      await Promise.all([...outstanding].map((requestId) => cancel(requestId)))
    } finally {
      await client.close()
    }
  }

  const approval = (method, params, signal) => client.request({
    method: 'trisession/' + method,
    params: { ...params, connection_proof: credential },
  }, sdk.specTypeSchemas.Result, { signal, timeout: 10000 })

  const cancel = async (requestId) => {
    try { await approval('approval_status', { request_id: requestId, cancel: true }) } catch { /* expires */ }
  }

  const request = async (name, args, exec) => {
    let requestId = ''
    let forwarded = false
    try {
      assertLive(exec)
      if (!args.taskId || args.includeArchived) throw new Error('approval_task_scope')
      if (!exec.callId) throw new Error('approval_call_missing')
      const started = Date.now()
      let decision = await approval('approval_request', {
        tool_name: name, tool_args: args, host_call_id: exec.callId,
      }, exec.signal)
      requestId = decision?.requestId || ''
      if (requestId) outstanding.add(requestId)
      while (decision?.ok && decision.state === 'pending' && Date.now() - started < 120000) {
        await delay(400, undefined, { signal: exec.signal })
        assertLive(exec)
        decision = await approval('approval_status', { request_id: requestId, cancel: false }, exec.signal)
      }
      requestId = decision?.requestId || requestId
      assertLive(exec)
      const isUsableCommitted = (resp) => (
        Boolean(resp?.ok) && resp.state === 'committed' && resp.tool === name
        && typeof resp.receiptId === 'string' && resp.receiptId.length > 0
        && resp.readOnly !== true
        && (name !== 'trisession_claim_task' || !resp.decision || resp.decision === 'executed')
      )
      if (isUsableCommitted(decision)) {
        const result = { ok: true, taskId: decision.taskId, attempt: decision.attempt, recovered: true,
          state: name === 'trisession_claim_task' ? 'claimed' :
            name === 'trisession_send_message' ? 'inbox_committed' : 'accepted' }
        if (name === 'trisession_claim_task') result.claimReceiptId = decision.receiptId
        else if (name === 'trisession_submit_result') result.receiptId = decision.receiptId
        else if (name === 'trisession_send_message') result.messageId = decision.receiptId
        else throw new Error('approval_delivery_unknown:' + requestId)
        outstanding.delete(requestId)
        return { content: [{ type: 'text', text: JSON.stringify(result) }], structuredContent: result }
      }
      if (!decision?.ok || decision.state !== 'issued'
          || !/^[0-9a-f]{64}$/.test(requestId)
          || !/^[A-Za-z0-9_-]{1,128}$/.test(decision.proofNonce || '')) {
        throw new Error('approval_not_issued')
      }
      forwarded = true
      outstanding.delete(requestId)
      const result = await client.callTool({
        name, arguments: args,
        _meta: {
          trisessionConnectionProof: credential,
          trisessionProofNonce: decision.proofNonce,
          trisessionApprovalRequestId: requestId,
        },
      }, { signal: exec.signal, timeout: 10000 })
      if (result?.isError && result._meta?.errorCode === 'coordinator_result_unknown') {
        throw new Error('coordinator_result_unknown')
      }
      return result
    } catch {
      if (requestId && !forwarded) await cancel(requestId)
      if (forwarded) {
        // One authenticated readback is safe after a lost response. Never resend the tool.
        let readback
        try {
          readback = await approval('approval_status', { request_id: requestId, cancel: false })
        } catch { /* unknown remains unknown */ }
        const usableReadback = (
          Boolean(readback?.ok) && readback.state === 'committed' && readback.tool === name
          && typeof readback.receiptId === 'string' && readback.receiptId.length > 0
          && readback.readOnly !== true
          && (name !== 'trisession_claim_task' || !readback.decision || readback.decision === 'executed')
        )
        if (usableReadback) {
          const result = {
            ok: true, taskId: readback.taskId, attempt: readback.attempt,
            state: name === 'trisession_claim_task' ? 'claimed' :
              name === 'trisession_send_message' ? 'inbox_committed' : 'accepted', recovered: true,
          }
          if (name === 'trisession_claim_task') result.claimReceiptId = readback.receiptId
          else if (name === 'trisession_submit_result') result.receiptId = readback.receiptId
          else if (name === 'trisession_send_message') result.messageId = readback.receiptId
          else throw new Error('approval_delivery_unknown:' + requestId)
          return { content: [{ type: 'text', text: JSON.stringify(result) }], structuredContent: result }
        }
      }
      throw new Error(forwarded ? 'approval_delivery_unknown:' + requestId : 'approval_not_issued')
    } finally {
      outstanding.delete(requestId)
    }
  }

  try {
    await client.connect(transport)
    const { tools } = await client.listTools()
    const selected = tools.filter((tool) => rawNames.includes(tool.name))
    if (selected.length !== rawNames.length || new Set(selected.map((t) => t.name)).size !== rawNames.length) {
      throw new Error('approval_tool_set_mismatch')
    }
    for (const tool of selected) {
      const publicName = 'mcp__' + mcp.serverName + '__' + tool.name
      disposers.push(ctx.tools.register(factory(ctx, {
        name: publicName, rawName: tool.name,
        description: tool.description ?? '', inputSchema: tool.inputSchema, outputSchema: tool.outputSchema,
        taskRequired: tool.execution?.taskSupport === 'required',
        call: (args, exec) => request(tool.name, args, exec),
      })))
    }
    return { dispose }
  } catch (error) {
    await dispose()
    throw error
  }
}
