import { useRef, useState } from 'react'
import type { AgentsModel } from '../agents/model'

export type RemoteChatDevice = { id: string; name: string; projectRoots: string[] }

export function useRemoteChatDevices(agents: AgentsModel) {
  const [devices, setDevices] = useState<RemoteChatDevice[]>([])
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')
  const pending = useRef(false)

  async function load() {
    if (pending.current || agents.status !== 'connected') return
    pending.current = true
    setLoading(true)
    setError('')
    try {
      const result = await agents.request<{ devices: RemoteChatDevice[] }>('connect-chat-devices')
      setDevices(result.devices)
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : 'Could not load paired devices.')
    } finally {
      pending.current = false
      setLoading(false)
    }
  }

  return { devices, loading, error, load }
}
