import { useEffect, useState } from 'react'
import { Select } from 'bbb-design'
import { nativeClient, workspaceFetch } from '../auth/transport'

const managed = '/api/connect/companion/managed'
const targets = [
  {
    id: 'linux-x86_64', label: 'Linux x86-64', availability: 'available',
    install: (ip?: string) => `tar -xzf aixand-connect-managed-linux-x86_64.tar.gz
cd aixand-connect-managed-linux-x86_64
./install.sh${ip ? ` --bind ${ip}` : ''} --start`,
    commands: (ip: string) => `tar -xzf aixand-connect-managed-linux-x86_64.tar.gz
cd aixand-connect-managed-linux-x86_64
./bin/aixand-connect --bind ${ip} --receive-dir "$HOME/Downloads/Aixand" --project-root "$HOME/projects" --pair`,
  },
  {
    id: 'macos-arm64', label: 'macOS Apple silicon', availability: 'macosArm64',
    install: (ip?: string) => `tar -xzf aixand-connect-managed-macos-arm64.tar.gz
cd aixand-connect-managed-macos-arm64
./install.sh${ip ? ` --bind ${ip}` : ''} --start`,
    commands: (ip: string) => `tar -xzf aixand-connect-managed-macos-arm64.tar.gz
cd aixand-connect-managed-macos-arm64
./bin/aixand-connect --bind ${ip} --receive-dir "$HOME/Downloads/Aixand" --project-root "$HOME/projects" --pair`,
  },
  {
    id: 'windows-x86_64', label: 'Windows x86-64', availability: 'windowsX64',
    install: (ip?: string) => `Expand-Archive -LiteralPath .\\aixand-connect-managed-windows-x86_64.zip -DestinationPath .
Set-Location .\\aixand-connect-managed-windows-x86_64
.\\install.cmd${ip ? ` --bind ${ip}` : ''} --start`,
    commands: (ip: string) => `Expand-Archive -LiteralPath .\\aixand-connect-managed-windows-x86_64.zip -DestinationPath .
Set-Location .\\aixand-connect-managed-windows-x86_64
.\\bin\\aixand-connect.cmd --bind ${ip} --receive-dir "$env:USERPROFILE\\Downloads\\Aixand" --project-root "$env:USERPROFILE\\projects" --pair`,
  },
] as const

type Availability = Partial<Record<typeof targets[number]['availability'], boolean>> & { installers?: string[] }

export function ManagedCompanionSetup({ ip }: { ip?: string }) {
  const [availability, setAvailability] = useState<Availability | 'loading' | 'error'>('loading')
  const [selected, setSelected] = useState('')

  useEffect(() => {
    const controller = new AbortController()
    void workspaceFetch(managed, { credentials: 'same-origin', cache: 'no-store', signal: controller.signal })
      .then(async response => {
        if (response.status === 404) return {}
        if (!response.ok) throw new Error('Managed download availability check failed')
        return await response.json()
      })
      .then(available => { if (!controller.signal.aborted) setAvailability(available ?? {}) })
      .catch(() => { if (!controller.signal.aborted) setAvailability('error') })
    return () => controller.abort()
  }, [])

  const available = targets.filter(target => typeof availability === 'object' && availability[target.availability] === true)
  const target = available.find(item => item.id === selected) ?? available[0]
  const installer = target && typeof availability === 'object' && availability.installers?.includes(target.id)
  return <section aria-label="Managed Codex Chat setup">
    <h3>Managed Codex Chat</h3>
    {availability === 'loading' && <p role="status">Checking for the managed companion…</p>}
    {typeof availability === 'object' && !target && <p role="status">This Suite server has no managed companion download configured.</p>}
    {availability === 'error' && <p role="status">Couldn’t check the managed download. Reopen Companion setup to retry.</p>}
    {target && <>
      {available.length > 1 && <Select label="Receiving platform" value={target.id} options={[...available]} onChange={setSelected} />}
      {nativeClient
        ? <p>Sign in to this Suite server in your browser and open Devices to download the managed companion.</p>
        : <p><a href={`${managed}/${target.id}`}>Download managed companion for {target.label}</a></p>}
      {installer ? <ol className="connect-setup">
        <li>On the receiving device, run these commands to install and start the companion. Choose a project folder during setup to enable remote Chat and tests.
          <pre>{target.install(ip)}</pre>
        </li>
        <li>Keep the companion running, allow TCP 47831 from the Suite host, and enter the one-time code below. For remote Chat and tests, install and sign in to Codex on the receiving device.</li>
        <li>Use the installed launcher shown in the terminal for later starts. To upgrade, stop the running companion and run the installer from the new archive. The installation keeps its settings and pairing.</li>
      </ol> : <ol className="connect-setup">
        <li>On the receiver, install a compatible Codex CLI and sign in locally. Keep the project inside a directory you want to make available to Suite.</li>
        <li>Extract the archive and run these commands on the receiver. Replace the project directory and use the receiver’s NetBird IPv4 address.
          <pre>{target.commands(ip ?? 'NETBIRD_IP')}</pre>
        </li>
        <li>Keep the companion running and allow TCP 47831 from the Suite host. Enter the one-time code below. On later starts, use the same settings and omit <code>--pair</code>.</li>
      </ol>}
    </>}
  </section>
}
