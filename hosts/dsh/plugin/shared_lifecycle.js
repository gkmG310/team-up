import { execFile } from 'node:child_process'
import { createHash, createHmac } from 'node:crypto'
import { existsSync } from 'node:fs'
import { promisify } from 'node:util'

const run = promisify(execFile)

export function bindEpoch(config, epoch) {
  const base = config.guard.mcp.env
  if (!epoch || typeof epoch.sessionId !== 'string' || !/^[A-Za-z0-9._:-]{1,256}$/.test(epoch.sessionId)
      || typeof epoch.generation !== 'string' || !/^[1-9][0-9]{0,15}$/.test(epoch.generation)
      || !/^[0-9a-f]{64}$/.test(base.TRISESSION_CONNECTION_PROOF)
      || !/^DSH-[0-9a-f]{24}$/.test(base.TRISESSION_CONNECTION_ID)) throw new Error('dsh_binding_invalid')
  const id = base.TRISESSION_CONNECTION_ID
  const proof = base.TRISESSION_CONNECTION_PROOF
  const digest = createHash('sha256').update(proof, 'ascii').digest('hex')
  const scope = 'teamup-dsh-rebind:' + epoch.generation + ':' + epoch.sessionId
  const expectedId = epoch.generation === '1' ? id
    : 'DSH-' + createHmac('sha256', id).update(scope, 'ascii').digest('hex').slice(0, 24)
  if (expectedId !== epoch.connectionId
      || (epoch.generation === '1' && epoch.sessionId !== config.guard.targetSessionId)) {
    throw new Error('dsh_binding_invalid')
  }
  const connectionProof = epoch.generation === '1' ? proof
    : createHmac('sha256', digest).update(scope, 'ascii').digest('hex')
  return {
    guard: { ...config.guard, targetSessionId: epoch.sessionId,
      mcp: { ...config.guard.mcp, env: { ...base, TRISESSION_CONNECTION_ID: expectedId,
        TRISESSION_CONNECTION_PROOF: connectionProof } } },
    bridge: { ...config.bridge, session_id: epoch.sessionId },
  }
}

async function readBinding(mcp) {
  const { stdout } = await run(mcp.command, [...mcp.args.slice(0, 4), '--binding'], {
    cwd: mcp.cwd, env: { ...process.env, ...mcp.env },
    timeout: 5000, maxBuffer: 4096, windowsHide: true,
  })
  return JSON.parse(stdout)
}

export async function mountSharedLifecycle(ctx, config, guard, bridge, read = readBinding) {
  const production = config.bridge.session_rebind === true
  const stopped = () => Boolean(config.bridge.lifecycle_stop_file) &&
    (Date.now() >= config.bridge.lifecycle_expires_at || existsSync(config.bridge.lifecycle_stop_file))
  if (stopped()) throw new Error('shared_pilot_stopped')
  let guardHandle, bridgeHandle, active, pending, closed = false
  let newest = 0n

  const dispose = async () => {
    try {
      if (guardHandle) {
        await guardHandle.dispose()
        guardHandle = undefined
      }
    } finally {
      if (bridgeHandle) {
        await bridgeHandle.dispose()
        bridgeHandle = undefined
      }
    }
  }
  const mount = async (current) => {
    guardHandle = ctx.plugin(guard, current.guard)
    try {
      await guardHandle
      bridgeHandle = ctx.plugin(bridge, current.bridge)
      await bridgeHandle
    } catch (error) {
      await dispose()
      throw error
    }
  }
  const tick = () => {
    if (closed || pending) return
    pending = (async () => {
      if (stopped()) {
        await dispose()
        return
      }
      if (!production) return
      const epoch = await read(config.guard.mcp)
      if (closed || stopped()) return
      const current = bindEpoch(config, epoch)
      const generation = BigInt(epoch.generation)
      if (generation < newest || (active && generation === newest)) return
      newest = generation
      active = false
      await dispose()
      if (closed || stopped()) return
      await mount(current)
      active = true
    })().catch(() => {}).finally(() => { pending = undefined })
  }
  if (!production) await mount(config)
  if (production || config.bridge.lifecycle_stop_file) {
    ctx.effect(() => {
      tick()
      const timer = setInterval(tick, production ? 3000 : 250)
      return async () => {
        closed = true
        clearInterval(timer)
        await pending
        await dispose()
      }
    })
  }
}
