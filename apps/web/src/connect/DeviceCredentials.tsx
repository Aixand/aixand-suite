import { useEffect, useRef, useState } from 'react'
import { Button, Dialog, Select } from 'bbb-design'
import type { AgentsModel } from '../agents/model'
import { useContentFieldVariant } from '../branding/ContentTheme'
import { requestId } from '../terminals/connection'
import type { Device } from './model'

type Grant = {
  id: string
  label: string
  profile: string
  mode: 'device' | 'copy'
  lifetime: 'persistent' | 'chat'
  state: 'pending' | 'ready' | 'removing' | 'removed'
  expiresAt: number | null
}

export function DeviceCredentials({ agents, device, onClose }: { agents: AgentsModel; device: Device; onClose: () => void }) {
  const fieldVariant = useContentFieldVariant()
  const request = useRef(agents.request); request.current = agents.request
  const [rows, setRows] = useState<Grant[]>([])
  const [mode, setMode] = useState<'device' | 'copy'>('device')
  const [lifetime, setLifetime] = useState<'persistent' | 'chat'>('persistent')
  const [source, setSource] = useState('')
  const [remove, setRemove] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const attempt = useRef<{ key: string; signature: string } | null>(null)
  const deviceId = device.id
  const online = device.status === 'ready' && agents.status === 'connected'
  const profiles = agents.catalog?.profiles.filter(row => row.provider === 'codex') ?? []
  const launcher = device.os === 'Windows' ? 'aixand-connect.cmd' : 'aixand-connect'

  useEffect(() => {
    if (!online) return
    let active = true
    request.current<{ grants: Grant[] }>('connect-profile-list', { deviceId })
      .then(result => { if (active) setRows(result.grants) })
      .catch(cause => { if (active) setError(cause instanceof Error ? cause.message : 'Could not load Codex authorizations.') })
    return () => { active = false }
  }, [deviceId, online])

  function update(grant: Grant) {
    setRows(rows => grant.state === 'removed' ? rows.filter(row => row.id !== grant.id) :
      rows.some(row => row.id === grant.id) ? rows.map(row => row.id === grant.id ? grant : row) : [...rows, grant])
  }

  async function act(work: () => Promise<void>, fallback?: string) {
    if (busy) return
    setBusy(true); setNotice(''); setError('')
    try { await work() }
    catch (cause) {
      const detail = cause instanceof Error ? cause.message : 'The companion did not confirm the request.'
      setError(fallback ? fallback + ' ' + detail : detail)
    } finally { setBusy(false) }
  }

  async function create() {
    const options = mode === 'copy' ? { mode, lifetime, sourceProfile: source } : { mode, lifetime: 'persistent' }
    const signature = JSON.stringify(options)
    if (attempt.current?.signature !== signature) attempt.current = { key: requestId(), signature }
    const result = await request.current<Grant>('connect-profile-create', { ...options, deviceId, key: attempt.current.key })
    update(result)
    if (result.state === 'ready') setNotice('Codex authorization saved on this device.')
    if (result.state === 'pending' && mode === 'copy') setError('Codex could not verify this copy. Remove it or authorize on the device.')
    attempt.current = null
  }

  return <Dialog title={`Codex authorizations on ${device.name}`} open onOpenChange={open => { if (!open && !busy) onClose() }}
    trigger={<Button hidden style={{ display: 'none' }}>Open Codex authorizations</Button>}>
    <div className="connect-form">
      {!online && <p role="status">Connect this device to manage its Codex authorizations.</p>}
      <form className="connect-form" onSubmit={event => { event.preventDefault(); void act(create) }}>
        <Select label="Authorization method" variant={fieldVariant} value={mode} disabled={busy || !online}
          options={[{ id: 'device', label: 'Authorize on this device' },
            { id: 'copy', label: 'Copy Server credentials', disabled: !device.credentialCopy }]}
          onChange={value => setMode(value === 'copy' ? 'copy' : 'device')} />
        {online && !device.credentialCopy && <p className="settings-help">Credential copying requires encryption support and a pairing from the updated companion.</p>}
        {mode === 'copy' && <>
          <Select label="Server Codex profile" variant={fieldVariant} value={source} disabled={busy || !online}
            options={profiles.map(row => ({ id: row.profile, label: row.profile }))} onChange={setSource} />
          <Select label="Access duration" variant={fieldVariant} value={lifetime} disabled={busy || !online}
            options={[{ id: 'persistent', label: 'Save on this device' }, { id: 'chat', label: 'One chat, up to one hour' }]}
            onChange={value => setLifetime(value === 'chat' ? 'chat' : 'persistent')} />
          <p className="settings-help">This copies the Server profile’s file-based Codex sign-in. Removing the device copy leaves the Server sign-in in place.</p>
        </>}
        <Button type="submit" size="sm" disabled={busy || !online || (mode === 'copy' && (!source || !device.credentialCopy))}>
          {mode === 'copy' ? 'Copy Server credentials' : 'Set up device sign-in'}
        </Button>
      </form>
      {rows.map(row => <section className="connect-form" key={row.id} aria-label={row.label}>
        <strong>{row.label}</strong>
        <p>Remote profile <code>{row.profile}</code></p>
        {row.expiresAt && <p>Expires {new Date(row.expiresAt).toLocaleString()}</p>}
        {row.state === 'ready' && <p>Choose this profile when starting a remote chat.</p>}
        {row.state === 'pending' && row.mode === 'device' && <>
          <p>Run this command on {device.name} and follow the Codex sign-in instructions.</p>
          <code>{launcher} --login-profile {row.id}</code>
          <Button size="sm" variant="secondary" disabled={busy || !online} onPress={() => { void act(async () => {
            const result = await request.current<Grant>('connect-profile-status', { deviceId, grantId: row.id })
            update(result)
            setNotice(result.state === 'ready' ? 'Codex sign-in confirmed.' : 'Codex is waiting for sign-in on the device.')
          }) }}>Check sign-in</Button>
        </>}
        {row.state === 'removing' && <p>Removal is awaiting confirmation from the companion.</p>}
        {remove === row.id ? <div className="connect-row">
          <p>Remove this authorization and close its remote Codex sessions?</p>
          <Button size="sm" variant="danger" disabled={busy || !online} onPress={() => { void act(async () => {
            const result = await request.current<Grant>('connect-profile-remove', { deviceId, grantId: row.id })
            if (result.state !== 'removed') throw new Error('The companion has yet to confirm removal.')
            update(result); setRemove(null); setNotice('The companion confirmed credential removal.')
          }, 'Removal unconfirmed.') }}>Confirm removal</Button>
          <Button size="sm" variant="ghost" disabled={busy} onPress={() => setRemove(null)}>Keep authorization</Button>
        </div> : <Button size="sm" variant="ghost" disabled={busy} onPress={() => setRemove(row.id)}>Remove authorization</Button>}
      </section>)}
      {error && <p role="alert">{error}</p>}
      {notice && <p role="status">{notice}</p>}
    </div>
  </Dialog>
}
