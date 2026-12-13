import { useEffect, useRef, useState } from 'react'
import { Button, Dialog, Select, TextField } from 'bbb-design'
import { AgentError } from '../agents/client'
import type { AgentsModel } from '../agents/model'
import { useContentFieldVariant } from '../branding/ContentTheme'
import { randomUUID } from '../uuid'
import type { DeviceManagers, ProjectRun, ProjectTestRequest } from './model'

export function ProjectTestDialog({ copy, agents, connected, onStart }: {
  copy: ProjectRun; agents: AgentsModel; connected: boolean; onStart: (request: ProjectTestRequest) => Promise<unknown>
}) {
  const variant = useContentFieldVariant()
  const api = useRef(agents)
  api.current = agents
  const [open, setOpen] = useState(false)
  const [managers, setManagers] = useState<DeviceManagers | null>(null)
  const [managerError, setManagerError] = useState('')
  const [profile, setProfile] = useState('auto')
  const [command, setCommand] = useState('')
  const [attempt, setAttempt] = useState<ProjectTestRequest | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const deviceId = copy.deviceId

  useEffect(() => {
    if (!open || !connected || !deviceId) return
    let active = true
    setManagers(null)
    setManagerError('')
    void api.current.request<DeviceManagers>('connect-managers-inspect', { deviceId }).then((result) => {
      if (active) setManagers(result)
    }).catch((cause: Error) => { if (active) setManagerError(cause.message) })
    return () => { active = false }
  }, [open, connected, deviceId])

  const availableProfile = profile === 'auto' || managers?.profiles.some((entry) => `profile:${entry.profile}` === profile)
  const ready = connected && Boolean(attempt || managers?.managedCodex && availableProfile && command.trim())
  async function start() {
    if (busy || !ready) return
    const request: ProjectTestRequest = attempt ?? { key: randomUUID(), command: command.trim(),
      profileSelection: profile === 'auto' ? { mode: 'auto' } : { mode: 'specific', profile: profile.slice(8) } }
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
      setError(uncertain ? 'Suite lost the start confirmation. Check the chat for the run or retry the same request.'
        : cause instanceof Error ? cause.message : 'Suite could not start the test.')
    } finally {
      setBusy(false)
    }
  }

  return <Dialog title="Run tests on device" open={open} onOpenChange={(value) => { if (!busy) setOpen(value) }}
    trigger={<Button variant="secondary" size="sm" disabled={!connected}>Run tests</Button>}>
    <form className="form-stack command-project-form" onSubmit={(event) => { event.preventDefault(); void start() }}>
      <p className="connect-path">Run on <strong>{copy.device}</strong> in <code>{copy.cwd}</code>.</p>
      <Select label="Device profile" variant={variant} value={profile}
        disabled={!connected || !managers?.managedCodex || busy || Boolean(attempt)}
        options={[{ id: 'auto', label: 'Auto · Agent Manager' }, ...(managers?.profiles ?? []).map((entry) => ({
          id: `profile:${entry.profile}`, label: entry.profile,
        }))]} onChange={setProfile} />
      {connected && !managers && !managerError && <p role="status">Checking Agent Manager on the device…</p>}
      {(managerError || managers?.managedCodex === false) && <p role="alert">{managerError || managers?.reason || 'Managed Codex is unavailable on this device.'}</p>}
      {!connected && <p role="status">Waiting for Suite to reconnect.</p>}
      <TextField label="Test command" variant={variant} value={command} maxLength={2000} required
        placeholder="python -m unittest -q" disabled={busy || Boolean(attempt)}
        onChange={(event) => setCommand(event.target.value)} />
      {error && <p role="alert">{error}</p>}
      <div className="command-project-form-actions">
        <Button variant="ghost" disabled={busy} onPress={() => setOpen(false)}>Close</Button>
        <Button type="submit" loading={busy} disabled={busy || !ready}>{attempt ? 'Retry same run' : 'Run tests'}</Button>
      </div>
    </form>
  </Dialog>
}
