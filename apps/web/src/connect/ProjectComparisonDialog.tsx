import { useEffect, useRef, useState } from 'react'
import { Button, Dialog, Select, TextField } from 'bbb-design'
import { AgentError } from '../agents/client'
import type { AgentsModel } from '../agents/model'
import { useContentFieldVariant } from '../branding/ContentTheme'
import { randomUUID } from '../uuid'
import type { ComparisonRequest, ConnectStatus, DeviceManagers } from './model'

export function ProjectComparisonDialog({ agents, onStart }: {
  agents: AgentsModel; onStart: (request: ComparisonRequest) => Promise<unknown>
}) {
  const variant = useContentFieldVariant()
  const connected = agents.status === 'connected'
  const api = useRef(agents)
  api.current = agents
  const [open, setOpen] = useState(false)
  const [inventory, setInventory] = useState<ConnectStatus | null>(null)
  const [inventoryError, setInventoryError] = useState('')
  const [first, setFirst] = useState('')
  const [second, setSecond] = useState('')
  const [managers, setManagers] = useState<Record<string, { result?: DeviceManagers; error?: string }>>({})
  const [profiles, setProfiles] = useState<Record<string, string>>({})
  const [command, setCommand] = useState('')
  const [attempt, setAttempt] = useState<ComparisonRequest | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  useEffect(() => {
    if (!open || !connected) return
    let active = true
    setInventory(null)
    setInventoryError('')
    void api.current.request<ConnectStatus>('connect-devices').then((result) => {
      if (active) setInventory(result)
    }).catch((cause: Error) => { if (active) setInventoryError(cause.message) })
    return () => { active = false }
  }, [open, connected])

  useEffect(() => {
    if (!open || !connected) return
    let active = true
    setManagers({})
    for (const deviceId of [first, second].filter(Boolean)) {
      void api.current.request<DeviceManagers>('connect-managers-inspect', { deviceId }).then(result => {
        if (!active) return
        setManagers(previous => ({ ...previous, [deviceId]: { result } }))
        setProfiles(previous => previous[deviceId] ? previous : { ...previous,
          [deviceId]: result.profiles.length === 1 ? `profile:${result.profiles[0].profile}` : 'auto' })
      }).catch((cause: Error) => {
        if (active) setManagers(previous => ({ ...previous, [deviceId]: { error: cause.message } }))
      })
    }
    return () => { active = false }
  }, [open, connected, first, second])

  const devices = (inventory?.devices ?? []).filter(device => device.paired && device.status === 'ready'
    && device.capabilities?.projectSnapshots && device.capabilities?.managedChat)
  const options = devices.map(device => ({ id: device.id, label: device.name }))
  const ready = connected && Boolean(attempt || command.trim() && first !== second
    && [first, second].every(id => {
      const manager = managers[id]?.result
      const profile = profiles[id]
      return devices.some(device => device.id === id) && manager?.managedCodex
        && (profile === 'auto' || manager.profiles.some(item => `profile:${item.profile}` === profile))
    }))
  const disabled = !connected || busy || Boolean(attempt)

  async function start() {
    if (busy || !ready) return
    const request: ComparisonRequest = attempt ?? {
      key: randomUUID(), deviceIds: [first, second], command: command.trim(),
      targetProfiles: [first, second].map(deviceId => ({ deviceId,
        profileSelection: profiles[deviceId] === 'auto' ? { mode: 'auto' } : { mode: 'specific', profile: profiles[deviceId].slice(8) },
      })),
    }
    setBusy(true)
    setError('')
    try {
      await onStart(request)
      setOpen(false)
      setAttempt(null)
      setCommand('')
    } catch (cause) {
      const uncertain = cause instanceof AgentError && (cause.uncertain || ['connection_lost', 'timeout', 'pending'].includes(cause.code ?? ''))
      setAttempt(uncertain ? request : null)
      setError(uncertain ? 'Suite lost the start confirmation. Check the chat or retry the same comparison.'
        : cause instanceof Error ? cause.message : 'Suite could not start the comparison.')
    } finally {
      setBusy(false)
    }
  }

  return <Dialog title="Compare tests across devices" open={open} onOpenChange={value => { if (!busy) setOpen(value) }}
    trigger={<Button variant="ghost" size="sm" disabled={!connected}>Compare tests</Button>}>
    <form className="form-stack command-project-form" onSubmit={event => { event.preventDefault(); void start() }}>
      <p>Suite sends the same snapshot and test command to both devices.</p>
      <Select label="First device" variant={variant} value={first} disabled={disabled}
        options={options.filter(option => option.id !== second)} onChange={setFirst} />
      <Select label="Second device" variant={variant} value={second} disabled={disabled}
        options={options.filter(option => option.id !== first)} onChange={setSecond} />
      {[first, second].filter(Boolean).map(deviceId => {
        const { result, error: managerError } = managers[deviceId] ?? {}
        const device = devices.find(item => item.id === deviceId)?.name ?? 'Device'
        return <div key={deviceId}>
          <Select label={`Profile on ${device}`} variant={variant} value={profiles[deviceId] ?? 'auto'}
            disabled={disabled || !result?.managedCodex}
            options={[{ id: 'auto', label: 'Auto · Agent Manager' }, ...(result?.profiles ?? []).map(item => ({
              id: `profile:${item.profile}`, label: item.profile,
            }))]} onChange={profile => setProfiles(previous => ({ ...previous, [deviceId]: profile }))} />
          {connected && !result && !managerError && <p role="status">Checking profiles on {device}…</p>}
          {(managerError || result?.managedCodex === false) &&
            <p role="alert">{managerError || result?.reason || `Managed Chat is unavailable on ${device}.`}</p>}
        </div>
      })}
      {connected && !inventory && !inventoryError && <p role="status">Checking paired devices…</p>}
      {(inventoryError || inventory?.inventoryError) && <p role="alert">{inventoryError || inventory?.inventoryError}</p>}
      {inventory && !inventory.inventoryError && devices.length < 2 && <p role="status">Two paired devices need project-copy and managed Chat support.</p>}
      {!connected && <p role="status">Waiting for Suite to reconnect.</p>}
      <TextField label="Test command" variant={variant} value={command} maxLength={2000} required
        placeholder="python -m unittest -q" disabled={disabled} onChange={event => setCommand(event.target.value)} />
      {error && <p role="alert">{error}</p>}
      <div className="command-project-form-actions">
        <Button variant="ghost" disabled={busy} onPress={() => setOpen(false)}>Close</Button>
        <Button type="submit" loading={busy} disabled={busy || !ready}>{attempt ? 'Retry same comparison' : 'Compare tests'}</Button>
      </div>
    </form>
  </Dialog>
}
