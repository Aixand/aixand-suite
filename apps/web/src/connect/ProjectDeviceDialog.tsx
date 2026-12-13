import { useEffect, useRef, useState } from 'react'
import { Button, Dialog, Select, TextField } from 'bbb-design'
import { AgentError } from '../agents/client'
import type { AgentsModel } from '../agents/model'
import { useContentFieldVariant } from '../branding/ContentTheme'
import { randomUUID } from '../uuid'
import type { ConnectStatus } from './model'

type DeviceRequest = { key: string; deviceId: string; path: string }

export function ProjectDeviceDialog({ agents, project, kind, onSubmit }: {
  agents: AgentsModel; project: string; kind: 'file' | 'project'; onSubmit: (request: DeviceRequest) => Promise<unknown>
}) {
  const variant = useContentFieldVariant()
  const api = useRef(agents)
  api.current = agents
  const connected = agents.status === 'connected'
  const [open, setOpen] = useState(false)
  const [inventory, setInventory] = useState<ConnectStatus | null>(null)
  const [inventoryError, setInventoryError] = useState('')
  const [deviceId, setDeviceId] = useState('')
  const [path, setPath] = useState('')
  const [attempt, setAttempt] = useState<DeviceRequest | null>(null)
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

  const copy = kind === 'project'
  const action = copy ? 'Copy project' : 'Send file'
  const devices = (inventory?.devices ?? []).filter((device) => device.paired && device.status === 'ready' &&
    (copy ? device.capabilities?.projectSnapshots : device.capabilities?.files))
  const canStart = connected && (attempt || devices.some((device) => device.id === deviceId) && (copy || Boolean(path.trim())))

  function changeOpen(value: boolean) {
    if (busy) return
    if (!value) {
      setError('')
      if (!attempt) { setDeviceId(''); setPath('') }
    }
    setOpen(value)
  }

  async function submit() {
    if (busy || !canStart) return
    const request = attempt ?? { key: randomUUID(), deviceId, path }
    setBusy(true)
    setError('')
    try {
      await onSubmit(request)
      setOpen(false)
      setAttempt(null)
      setDeviceId('')
      setPath('')
    } catch (cause) {
      if (cause instanceof AgentError && (cause.uncertain || ['connection_lost', 'timeout', 'pending'].includes(cause.code ?? ''))) {
        setAttempt(request)
        setError(copy ? 'Suite lost the copy confirmation. Check the chat for the project copy or retry the same request.'
          : 'Suite lost the send confirmation. Check the chat for a transfer card or retry the same request.')
      } else {
        setAttempt(null)
        setError(cause instanceof Error ? cause.message : copy ? 'Suite could not start the project copy.' : 'Suite could not send the file.')
      }
    } finally {
      setBusy(false)
    }
  }

  return <Dialog title={copy ? 'Copy project to a device' : 'Send file to a device'} open={open} onOpenChange={changeOpen}
    trigger={<Button variant="ghost" size="sm" disabled={!connected}>{action}</Button>}>
    <form className="form-stack command-project-form" onSubmit={(event) => { event.preventDefault(); void submit() }}>
      {copy ? <><p>Copy the current source files from {project || 'this chat’s saved project'} into a new folder on the device.</p>
        <p>Git history, dependency folders, build output, and common credential files are excluded.</p></>
        : <p>Choose a file inside {project || 'this chat’s saved project'}. The device saves it in its receiving folder.</p>}
      <Select label="Receiving device" variant={variant} value={deviceId}
        disabled={busy || Boolean(attempt) || !connected || !devices.length}
        options={devices.map((device) => ({ id: device.id, label: device.name }))}
        onChange={setDeviceId} />
      {connected && !inventory && !inventoryError && <p role="status">Checking paired devices…</p>}
      {(inventoryError || inventory?.inventoryError) && <p role="alert">{inventoryError || inventory?.inventoryError}</p>}
      {inventory && !inventory.inventoryError && !devices.length && <p role="status">{copy
        ? 'No paired devices are ready to receive a project. Start the companion with a project root and check Settings → Devices.'
        : 'No paired devices are ready to receive files. Check Settings → Devices.'}</p>}
      {!connected && <p role="status">Waiting for Suite to reconnect.</p>}
      {!copy && <TextField label="Project file path" variant={variant} value={path} required maxLength={4096}
        placeholder="dist/app.zip" disabled={busy || Boolean(attempt)} onChange={(event) => setPath(event.target.value)} />}
      {error && <p role="alert">{error}</p>}
      <div className="command-project-form-actions">
        <Button variant="ghost" disabled={busy} onPress={() => changeOpen(false)}>Close</Button>
        <Button type="submit" loading={busy} disabled={busy || !canStart}>{attempt ? copy ? 'Retry same copy' : 'Retry same send' : action}</Button>
      </div>
    </form>
  </Dialog>
}
