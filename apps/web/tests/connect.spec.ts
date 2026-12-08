import { expect, test, type Page } from './fixtures'
import AxeBuilder from '@axe-core/playwright'
import type { ConnectStatus, Device, ProjectRun, Transfer } from '../src/connect/model'

const chatId = 'a01a1d94-dafd-4c3d-9f93-a1e6eb4c7921'
const deviceId = 'b01a1d94-dafd-4c3d-9f93-a1e6eb4c7921'
const transferId = 'c01a1d94-dafd-4c3d-9f93-a1e6eb4c7921'
const archId = 'f01a1d94-dafd-4c3d-9f93-a1e6eb4c7921'

async function fixture(page: Page, conversation?: 'history' | 'send' | 'copy' | 'test' | 'compare', credentialSetup = false) {
  let settings: ConnectStatus = { configured: false, apiUrl: 'https://api.netbird.io/api' }
  const devices: Device[] = []
  if (credentialSetup) {
    settings = { ...settings, configured: true }
    devices.push({ id: deviceId, peerId: 'peer', name: 'Windows PC', ip: '100.80.1.2', port: 47831,
      os: 'Windows', receiveDir: null, paired: true, online: true, status: 'ready',
      capabilities: { files: true, codex: true, credentialProfiles: true }, credentialCopy: true })
  }
  if (conversation === 'send' || conversation === 'copy' || conversation === 'test' || conversation === 'compare') {
    devices.push({ id: deviceId, peerId: 'peer', name: 'Windows PC', ip: '100.80.1.2', port: 47831,
      os: 'Windows', receiveDir: 'C:\\Users\\Owner\\Downloads', paired: true, online: true, status: 'ready',
      capabilities: { files: true, codex: false, projectSnapshots: conversation !== 'send', managedChat: conversation === 'compare' } })
    if (conversation === 'copy') {
      devices.push({ ...devices[0], id: 'files-only', name: 'Files only', capabilities: { files: true, codex: false } })
    }
    if (conversation === 'compare') {
      devices.push({ ...devices[0], id: archId, name: 'Arch Linux', os: 'Linux', ip: '100.80.1.3' })
    }
  }
  let loseRevocation = false
  let loseCredentialRemoval = credentialSetup
  let grant: { id: string; label: string; profile: string; mode: string; lifetime: string; state: string; expiresAt: null } | undefined
  let accepted = conversation === 'history'
  let sendKey: string | undefined
  let copy: ProjectRun | undefined
  let run: ProjectRun | undefined
  let comparison: ProjectRun | undefined
  if (conversation === 'test') {
    copy = { id: 'd01a1d94-dafd-4c3d-9f93-a1e6eb4c7921', chatId, childChatId: null, purpose: 'copy',
      projectId: 'suite-project', project: 'Suite', deviceId, device: 'Windows PC', status: 'completed', stage: 'staging',
      bytesSent: 4096, size: 4096, snapshotId: 'a'.repeat(64), cwd: '/remote/aixand-snapshots/fixture', revision: 1,
      cancelRequested: false, error: null, report: null, updatedAt: 4, createdAt: 4 }
  }
  let transfer: Transfer = { id: transferId, chatId, deviceId, device: 'Windows PC', source: 'dist/app.zip', name: 'app.zip',
    status: 'sending', bytesSent: 1024, size: 4096, destination: null, sha256: null, error: null,
    sourceCallId: 'send-call', sourceTurnId: 'turn', revision: 2, createdAt: 2, updatedAt: 2 }
  const operations: { op: string; args: Record<string, unknown> }[] = []
  const chat = () => ({ id: chatId, profile: 'work', provider: 'codex', auth: null, model: 'model', cwd: '/project', project: 'Suite',
    mode: 'chat', title: 'Send build to Windows', status: 'completed', createdAt: 1, updatedAt: 2, revision: 1, requests: [],
    items: [{ id: 'user', type: 'userMessage', text: 'Copy dist/app.zip to my Windows PC', turnId: 'turn' },
      { id: 'send-call', type: 'dynamicToolCall', text: 'send_file\nAccepted', turnId: 'turn' },
      { id: 'reply', type: 'agentMessage', text: 'The transfer has started.', turnId: 'turn' }],
    fileTransfersAvailable: conversation === 'send',
    projectCopyAvailable: conversation === 'copy' || conversation === 'test' || conversation === 'compare',
    projectRuns: [...(copy ? [copy] : []), ...(run ? [run] : []), ...(comparison ? [comparison] : [])],
    transfers: accepted ? [transfer] : [] })
  let emit: (value: Transfer) => void = () => {}
  await page.routeWebSocket('**/api/carrier/ws', (route) => { route.send(JSON.stringify({ type: 'ready' })); route.onMessage(() => {}) })
  await page.routeWebSocket('**/api/agents/ws', (route) => {
    emit = (value) => route.send(JSON.stringify({ type: 'connect-transfer-updated', transfer: value }))
    route.send(JSON.stringify({ type: 'ready' }))
    route.onMessage((raw) => {
      const message = JSON.parse(String(raw)); operations.push(message)
      let result: unknown = {}
      switch (message.op) {
        case 'catalog': result = { profiles: [{ id: 'codex/work', profile: 'work', provider: 'codex', auth: null, active_runs: 0 }], auths: [], capabilities: [], cwd: '/project' }; break
        case 'sessions': result = { runs: [], runtimeError: null }; break
        case 'models': case 'mcp-jobs': case 'chat-launches': case 'project-list': result = []; break
        case 'mcp-catalog': result = { servers: [] }; break
        case 'mcp-preview': result = { selection: {}, states: [] }; break
        case 'agent-operations': result = { operations: [] }; break
        case 'project-discovery-list': result = { jobs: [], nextOffset: null }; break
        case 'spawn-settings-get': result = { defaultMode: 'read-only', revision: 0 }; break
        case 'chat-list': result = conversation ? [chat()] : []; break
        case 'chat-open': result = chat(); break
        case 'connect-devices': case 'connect-status': result = { ...settings, devices }; break
        case 'connect-profile-list': result = { grants: grant && grant.state !== 'removed' ? [grant] : [] }; break
        case 'connect-profile-create':
          grant = { id: message.args.key, profile: `connect-${message.args.key}`, label: 'Device sign-in',
            mode: message.args.mode, lifetime: message.args.lifetime, state: 'pending', expiresAt: null }
          result = grant; break
        case 'connect-profile-status': grant = { ...grant!, state: 'ready' }; result = grant; break
        case 'connect-profile-remove':
          grant = { ...grant!, state: 'removed' }
          if (loseCredentialRemoval) {
            loseCredentialRemoval = false
            route.send(JSON.stringify({ type: 'error', id: message.id, code: 'connection_lost', message: 'The device stopped replying.' }))
            return
          }
          result = grant; break
        case 'connect-configure': settings = { configured: true, apiUrl: message.args.apiUrl }; result = settings; break
        case 'connect-peers': result = { peers: [{ id: 'peer', name: 'Windows PC', ip: '100.80.1.2', os: 'Windows', connected: true },
          { id: 'offline', name: 'MacBook', ip: '100.80.1.3', os: 'Darwin', connected: false }] }; break
        case 'connect-pair': {
          const device: Device = { id: deviceId, peerId: 'peer', name: message.args.name, ip: '100.80.1.2', port: message.args.port,
            os: 'Windows', receiveDir: 'C:\\Users\\Owner\\Downloads', paired: true, online: true, status: 'ready',
            capabilities: { files: true, codex: false, managerDiscovery: true } }
          devices.push(device); result = device; break
        }
        case 'connect-managers-inspect': result = { schema: 'aixand-connect/managers-1',
          packages: { agent: { installed: true, version: '0.1.0', configured: true } }, profiles: [{ profile: 'personal', auth: null }],
          runtime: { ready: conversation === 'test' || conversation === 'compare' },
          managedCodex: conversation === 'test' || conversation === 'compare',
          reason: conversation === 'test' || conversation === 'compare' ? null : 'Codex 0.174.0 is outside the supported range >=0.162.1,<0.167.0. Aixand recommends 0.166.0.' }; break
        case 'connect-forget': devices.length = 0; result = { removed: true }; break
        case 'connect-revoke': {
          if (loseRevocation) {
            loseRevocation = false
            devices[0].status = 'revocation-pending'
            route.send(JSON.stringify({ type: 'error', id: message.id, code: 'connect', message: 'Revocation is unconfirmed. Check the companion and retry' }))
            return
          }
          devices.length = 0; result = { deviceId, revoked: true }; break
        }
        case 'connect-send': {
          if (!sendKey) {
            sendKey = message.args.key
            accepted = true
            transfer = { ...transfer, sourceCallId: null, sourceTurnId: null, source: message.args.path }
            emit(transfer)
            route.send(JSON.stringify({ type: 'error', id: message.id, code: 'timeout', message: 'Send reply lost' }))
            return
          }
          result = transfer
          break
        }
        case 'connect-project-copy': {
          copy = { id: message.args.key, chatId, childChatId: null, purpose: 'copy', projectId: 'suite-project',
            project: 'Suite', deviceId, device: 'Windows PC', status: 'uncertain', stage: 'staging', bytesSent: 4096, size: 4096,
            snapshotId: 'a'.repeat(64), cwd: null, cancelRequested: false, error: 'Suite lost the reply', revision: 1,
            createdAt: 4, updatedAt: 4, report: null }
          result = copy
          break
        }
        case 'connect-project-check': {
          if (comparison && message.args.runId === comparison.id) {
            comparison = { ...comparison, status: 'completed', revision: 2, targets: comparison.targets?.map(item =>
              item.id === message.args.targetId ? { ...item, status: 'completed', error: null, cwd: 'C:\\Projects\\copy',
                report: { outcome: 'failed', summary: 'Fixture failure', checks: [{ command: comparison!.command!, exitCode: 1, output: 'FAILED' }] } } : item) }
            result = comparison
            route.send(JSON.stringify({ type: 'connect-project-updated', run: comparison }))
            break
          }
          if (run && message.args.runId === run.id) {
            run = { ...run, status: 'completed', error: null, revision: 2,
              report: { outcome: 'passed', summary: 'The companion recorded the test command’s exit code.',
                checks: [{ command: run.command!, exitCode: 0, output: 'Ran 1 test\nOK' }] } }
            route.send(JSON.stringify({ type: 'connect-project-updated', run }))
            result = run
            break
          }
          if (!copy) throw new Error('Project copy was not started')
          copy = { ...copy, status: 'completed', cwd: 'C:\\Projects\\aixand-snapshots\\fixture', revision: 2, error: null }
          route.send(JSON.stringify({ type: 'connect-project-updated', run: copy }))
          result = copy
          break
        }
        case 'connect-project-start': {
          if (!copy) throw new Error('Project copy was not found')
          run = { ...copy, id: message.args.key, purpose: 'test', command: message.args.command, status: 'uncertain',
            stage: 'running', childChatId: 'e01a1d94-dafd-4c3d-9f93-a1e6eb4c7921',
            profileSelection: message.args.profileSelection, selectedProfile: 'personal', error: 'Connection lost', createdAt: 5, updatedAt: 5 }
          result = run
          break
        }
        case 'connect-project-compare': {
          const saved: ProjectRun = { id: message.args.key, chatId, childChatId: null, purpose: 'matrix', projectId: 'suite-project',
            project: 'Suite', deviceId: null, device: '', status: 'uncertain', stage: 'testing', bytesSent: 0, size: 4096,
            snapshotId: 'a'.repeat(64), command: message.args.command, cwd: null, cancelRequested: false, error: null, report: null,
            revision: 1, createdAt: 5, updatedAt: 5, fileCount: 1 }
          comparison = { ...saved, targets: [
            { ...saved, id: 'windows-result', purpose: 'test', deviceId, device: 'Windows PC', error: 'Lost the reply' },
            { ...saved, id: 'arch-result', purpose: 'test', deviceId: archId, device: 'Arch Linux', status: 'completed',
              cwd: '/projects/copy', report: { outcome: 'passed', summary: 'Fixture passed',
                checks: [{ command: saved.command!, exitCode: 0, output: 'OK' }] } },
          ] }
          result = comparison
          break
        }
        case 'connect-cancel': transfer = { ...transfer, status: 'cancelled', error: 'Cancelled', revision: transfer.revision + 1 }; result = transfer; emit(transfer); break
        case 'connect-check': transfer = { ...transfer, status: 'completed', bytesSent: transfer.size, error: null,
          destination: 'C:\\Users\\Owner\\Downloads\\app.zip', sha256: 'a'.repeat(64), revision: transfer.revision + 1 }; result = transfer; emit(transfer); break
      }
      route.send(JSON.stringify({ type: 'result', id: message.id, result }))
    })
  })
  return { operations, loseNextRevocation: () => { loseRevocation = true },
    update: (changes: Partial<Transfer>) => { transfer = { ...transfer, ...changes, revision: transfer.revision + 1 }; emit(transfer) },
    stale: () => emit({ ...transfer, revision: 1, status: 'sending' }) }
}

test('choose a platform and download managed companions before configuring NetBird', async ({ page }) => {
  await fixture(page)
  await page.route('**/api/connect/companion/managed', route => route.fulfill({ json: {
    available: true, macosArm64: true, windowsX64: true, installers: ['linux-x86_64', 'windows-x86_64'],
  } }))
  await page.route('**/api/connect/companion/managed/linux-x86_64', route => route.fulfill({
    contentType: 'application/gzip',
    headers: { 'Content-Disposition': 'attachment; filename="aixand-connect-managed-linux-x86_64.tar.gz"' },
    body: Buffer.from('managed archive fixture'),
  }))
  await page.route('**/api/connect/companion/managed/windows-x86_64', route => route.fulfill({
    contentType: 'application/zip',
    headers: { 'Content-Disposition': 'attachment; filename="aixand-connect-managed-windows-x86_64.zip"' },
    body: Buffer.from('managed Windows archive fixture'),
  }))
  await page.route('**/api/connect/companion/managed/macos-arm64', route => route.fulfill({
    contentType: 'application/gzip',
    headers: { 'Content-Disposition': 'attachment; filename="aixand-connect-managed-macos-arm64.tar.gz"' },
    body: Buffer.from('managed macOS archive fixture'),
  }))
  await page.goto('/#/settings?section=devices')
  await page.getByRole('button', { name: 'Device actions', exact: true }).click()
  await page.getByRole('menuitem', { name: 'Add device', exact: true }).click()
  const dialog = page.getByRole('dialog', { name: 'Connect NetBird', exact: true })
  await dialog.getByRole('button', { name: 'Companion setup', exact: true }).click()
  await expect(dialog.getByText(/\.\/install\.sh --start/)).toBeVisible()
  const pending = page.waitForEvent('download')
  await dialog.getByRole('link', { name: 'Download managed companion for Linux x86-64' }).click()
  const download = await pending
  expect(download.suggestedFilename()).toBe('aixand-connect-managed-linux-x86_64.tar.gz')
  expect(await download.failure()).toBeNull()
  await dialog.getByRole('button', { name: /Receiving platform/ }).click()
  await page.getByRole('option', { name: 'Windows x86-64', exact: true }).click()
  await expect(dialog.getByText(/\.\\install\.cmd --start/)).toBeVisible()
  const pendingWindows = page.waitForEvent('download')
  await dialog.getByRole('link', { name: 'Download managed companion for Windows x86-64' }).click()
  const windows = await pendingWindows
  expect(windows.suggestedFilename()).toBe('aixand-connect-managed-windows-x86_64.zip')
  expect(await windows.failure()).toBeNull()
  await dialog.getByRole('button', { name: /Receiving platform/ }).click()
  await page.getByRole('option', { name: 'macOS Apple silicon', exact: true }).click()
  await expect(dialog.getByText(/tar -xzf aixand-connect-managed-macos-arm64.tar.gz/)).toBeVisible()
  await expect(dialog.getByText(/--project-root/)).toBeVisible()
  const pendingMacos = page.waitForEvent('download')
  await dialog.getByRole('link', { name: 'Download managed companion for macOS Apple silicon' }).click()
  const macos = await pendingMacos
  expect(macos.suggestedFilename()).toBe('aixand-connect-managed-macos-arm64.tar.gz')
  expect(await macos.failure()).toBeNull()
})

test('connect NetBird, download the companion, pair a device, and revoke it', async ({ page }) => {
  const state = await fixture(page)
  await page.route('**/api/connect/companion/managed', route => route.fulfill({ json: { available: false } }))
  await page.goto('/#/settings?section=devices')
  await expect(page.getByRole('textbox', { name: 'NetBird API token', exact: true })).toHaveCount(0)
  await page.getByRole('button', { name: 'Device actions', exact: true }).click()
  await page.getByRole('menuitem', { name: 'Add device', exact: true }).click()
  await expect(page.getByRole('dialog', { name: 'Connect NetBird', exact: true })).toBeVisible()
  await page.getByRole('textbox', { name: 'NetBird API token', exact: true }).fill('test-token-' + 'x'.repeat(32))
  await page.getByRole('button', { name: 'Save NetBird connection', exact: true }).click()
  await expect(page.getByText('NetBird connected. Load your devices to pair a companion.')).toBeVisible()
  const dialog = page.getByRole('dialog', { name: 'Add device', exact: true })
  await expect(dialog).toBeVisible()
  await expect(dialog.getByRole('button', { name: 'Download companion', exact: true })).toBeHidden()
  await dialog.getByRole('button', { name: 'Companion setup', exact: true }).click()
  await expect(dialog.getByRole('button', { name: 'Download companion', exact: true })).toBeVisible()
  await expect(dialog.getByText('This Suite server has no managed companion download configured.')).toBeVisible()
  await page.route('**/api/connect/companion', route => route.fulfill({ contentType: 'application/zip', body: Buffer.from('PK companion fixture') }))
  const pendingDownload = page.waitForEvent('download')
  await dialog.getByRole('button', { name: 'Download companion', exact: true }).click()
  const download = await pendingDownload
  expect(download.suggestedFilename()).toBe('aixand-connect.pyz')
  expect(await download.failure()).toBeNull()
  await dialog.getByRole('button', { name: 'Companion setup', exact: true }).click()
  await page.getByRole('button', { name: 'Load NetBird devices' }).click()
  await page.getByRole('button', { name: /Receiving NetBird device/ }).click()
  await expect(page.getByRole('option', { name: /MacBook/ })).toHaveAttribute('aria-disabled', 'true')
  await page.getByRole('option', { name: /Windows PC/ }).click()
  await page.getByRole('textbox', { name: 'One-time pairing code', exact: true }).fill('p'.repeat(43))
  await page.getByRole('button', { name: 'Pair device', exact: true }).click()
  await expect(page.getByText('Ready to receive', { exact: true })).toBeVisible()
  await expect(dialog).toHaveCount(0)
  await expect(page.getByRole('button', { name: 'Device actions', exact: true })).toBeFocused()
  await page.getByRole('button', { name: 'Device actions', exact: true }).click()
  await page.getByRole('menuitem', { name: 'Add device', exact: true }).click()
  await expect(page.getByRole('textbox', { name: 'One-time pairing code', exact: true })).toHaveValue('')
  await page.getByRole('button', { name: 'Close device setup', exact: true }).click()
  expect(state.operations.find((row) => row.op === 'connect-pair')?.args).toMatchObject({ peerId: 'peer', port: 47831, name: 'Windows PC' })
  const storage = await page.evaluate(() => JSON.stringify({ ...localStorage, ...sessionStorage }))
  expect(storage).not.toContain('test-token'); expect(storage).not.toContain('p'.repeat(43))
  await page.reload()
  await expect(page.getByText('Ready to receive', { exact: true })).toBeVisible()
  await page.getByRole('button', { name: 'Device details for Windows PC', exact: true }).click()
  await page.getByText('Managers on this device', { exact: true }).click()
  await page.getByRole('button', { name: 'Check managers on Windows PC', exact: true }).click()
  await expect(page.getByText('Agent Manager: Installed · 0.1.0 · configured', { exact: true })).toBeVisible()
  await expect(page.getByText('Managed Codex not ready', { exact: true })).toBeVisible()
  await expect(page.getByText(/Codex 0\.174\.0 is outside the supported range.*Aixand recommends 0\.166\.0\./)).toBeVisible()
  await expect(page.getByText('Device profiles: personal', { exact: true })).toBeVisible()
  expect(state.operations.find((row) => row.op === 'connect-managers-inspect')?.args).toEqual({ deviceId })
  state.loseNextRevocation()
  await page.getByRole('button', { name: 'Revoke access to Windows PC', exact: true }).click()
  await page.getByRole('button', { name: 'Revoke access', exact: true }).click()
  await expect(page.getByText('Revocation unconfirmed', { exact: true })).toBeVisible()
  await expect(page.getByRole('alert')).toContainText('Revocation is unconfirmed')
  await page.getByRole('button', { name: 'Revoke access', exact: true }).click()
  await expect(page.getByText('No devices paired yet.')).toBeVisible()
  await expect(page.getByText('Access revoked for Windows PC.')).toBeVisible()
  expect(state.operations.filter((row) => row.op === 'connect-revoke').map(row => row.args)).toEqual([{ deviceId }, { deviceId }])
})

test('set up Codex sign-in and remove its device authorization after a lost reply', async ({ page }) => {
  const { operations } = await fixture(page, undefined, true)
  await page.goto('/#/settings?section=devices')
  await page.getByRole('button', { name: 'Device details for Windows PC' }).click()
  await page.getByRole('button', { name: 'Manage Codex authorizations' }).click()
  const dialog = page.getByRole('dialog', { name: 'Codex authorizations on Windows PC' })
  await dialog.getByRole('button', { name: 'Set up device sign-in' }).click()
  await expect(dialog.getByText(/aixand-connect\.cmd --login-profile/)).toBeVisible()
  await dialog.getByRole('button', { name: 'Check sign-in' }).click()
  await expect(dialog.getByText('Codex sign-in confirmed.')).toBeVisible()
  await dialog.getByRole('button', { name: 'Remove authorization' }).click()
  await dialog.getByRole('button', { name: 'Confirm removal' }).click()
  await expect(dialog.getByRole('alert')).toContainText('Removal unconfirmed.')
  await dialog.getByRole('button', { name: 'Confirm removal' }).click()
  await expect(dialog.getByText('The companion confirmed credential removal.')).toBeVisible()
  await expect(dialog.getByRole('region', { name: 'Device sign-in' })).toHaveCount(0)
  const created = operations.find(row => row.op === 'connect-profile-create')
  expect(created?.args).toMatchObject({ mode: 'device', lifetime: 'persistent', deviceId })
  expect(operations.filter(row => row.op === 'connect-profile-remove').map(row => row.args))
    .toEqual([{ deviceId, grantId: created?.args.key }, { deviceId, grantId: created?.args.key }])
})

test('send a saved project file and recover a lost acceptance with the same request', async ({ page }) => {
  const state = await fixture(page, 'send')
  await page.goto(`/#/chat/${chatId}`)
  await page.getByRole('button', { name: 'Send file', exact: true }).click()
  const dialog = page.getByRole('dialog', { name: 'Send file to a device', exact: true })
  await dialog.getByRole('button', { name: /Receiving device$/ }).click()
  await page.getByRole('option', { name: 'Windows PC', exact: true }).click()
  await dialog.getByRole('textbox', { name: 'Project file path' }).fill('dist/app.zip')
  await dialog.getByRole('button', { name: 'Send file', exact: true }).click()
  await expect(dialog.getByRole('alert')).toContainText('lost the send confirmation')
  await dialog.getByRole('button', { name: 'Retry same send', exact: true }).click()
  await expect(dialog).toBeHidden()
  const requests = state.operations.filter(row => row.op === 'connect-send').map(row => row.args)
  expect(requests).toHaveLength(2)
  expect(requests[0]).toMatchObject({ chatId, deviceId, path: 'dist/app.zip' })
  expect(requests[1]).toEqual(requests[0])
  const card = page.getByRole('article', { name: 'File transfer: app.zip', exact: true })
  await expect(card).toHaveCount(1)
  await expect(card.getByRole('progressbar')).toHaveAttribute('value', '1024')
})

test('chat transfer progress, verified receipt, stale events, and reload', async ({ page }) => {
  const state = await fixture(page, 'history')
  await page.goto(`/#/chat/${chatId}`)
  const card = page.getByRole('article', { name: 'File transfer: app.zip', exact: true })
  await expect(card).toBeVisible()
  await expect(card.getByRole('progressbar')).toHaveAttribute('value', '1024')
  state.update({ status: 'uncertain', error: 'Connection lost. Check delivery before retrying.' })
  await expect(card.getByText('Delivery unconfirmed')).toBeVisible()
  await card.getByRole('button', { name: 'Check delivery', exact: true }).click()
  await expect(card.getByText('Delivered and verified')).toBeVisible()
  await expect(card).toContainText('C:\\Users\\Owner\\Downloads\\app.zip')
  state.stale()
  await expect(card.getByText('Delivered and verified')).toBeVisible()
  await page.reload()
  await expect(card.getByText('Delivered and verified')).toBeVisible()
  expect(state.operations.filter((row) => row.op === 'connect-send')).toHaveLength(0)
})

test('copy a saved project, check its remote folder, and reopen the receipt', async ({ page }) => {
  const state = await fixture(page, 'copy')
  await page.goto(`/#/chat/${chatId}`)
  await page.getByRole('button', { name: 'Copy project', exact: true }).click()
  const dialog = page.getByRole('dialog', { name: 'Copy project to a device', exact: true })
  await dialog.getByRole('button', { name: /Receiving device$/ }).click()
  await expect(page.getByRole('option', { name: 'Files only', exact: true })).toHaveCount(0)
  await page.getByRole('option', { name: 'Windows PC', exact: true }).click()
  await dialog.getByRole('button', { name: 'Copy project', exact: true }).click()
  const card = page.getByRole('article', { name: 'Project copy: Suite on Windows PC', exact: true })
  await expect(card).toContainText('Check copy status')
  await expect(card.getByRole('button', { name: 'Stop project copy', exact: true })).toHaveCount(0)
  await card.getByRole('button', { name: 'Check project copy', exact: true }).click()
  await expect(card).toContainText('Project ready')
  await expect(card).toContainText('C:\\Projects\\aixand-snapshots\\fixture')
  await page.reload()
  await expect(card).toContainText('Project ready')
  const requests = state.operations.filter(row => row.op.startsWith('connect-project-'))
  expect(requests.map(row => row.op)).toEqual(['connect-project-copy', 'connect-project-check'])
  expect(requests[1].args).toEqual({ chatId, runId: requests[0].args.key })
})

test('chat cancellation and mobile accessibility', async ({ page }) => {
  const state = await fixture(page, 'history')
  await page.setViewportSize({ width: 390, height: 844 })
  await page.goto(`/#/chat/${chatId}`)
  const card = page.getByRole('article', { name: 'File transfer: app.zip', exact: true })
  await card.getByRole('button', { name: 'Cancel transfer', exact: true }).click()
  await expect(card.getByText('Cancelled', { exact: true }).first()).toBeVisible()
  expect(state.operations.find((row) => row.op === 'connect-cancel')?.args).toEqual({ chatId, transferId })
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
  expect((await new AxeBuilder({ page }).include('.connect-transfer').withTags(['wcag2a', 'wcag2aa', 'wcag21aa']).analyze()).violations).toEqual([])
})

test('run the chosen test command on a copy and reopen the same result', async ({ page }) => {
  const state = await fixture(page, 'test')
  await page.goto(`/#/chat/${chatId}`)
  await page.getByRole('article', { name: 'Project copy: Suite on Windows PC', exact: true })
    .getByRole('button', { name: 'Run tests', exact: true }).click()
  const dialog = page.getByRole('dialog', { name: 'Run tests on device', exact: true })
  await expect(dialog).toContainText('/remote/aixand-snapshots/fixture')
  await dialog.getByRole('button', { name: /Device profile$/ }).click()
  await page.getByRole('option', { name: 'personal', exact: true }).click()
  await dialog.getByRole('textbox', { name: 'Test command', exact: true }).fill('python -m unittest -q')
  await dialog.getByRole('button', { name: 'Run tests', exact: true }).click()
  const card = page.getByRole('article', { name: 'Project test: Suite on Windows PC', exact: true })
  await expect(card).toContainText('Check run status')
  await page.reload()
  await card.getByRole('button', { name: 'Check project run', exact: true }).click()
  await expect(card).toContainText('Tests passed')
  await expect(card).toContainText('Exit 0')
  await card.getByText('Command output', { exact: true }).click()
  await expect(card).toContainText('Ran 1 test')
  await expect(card.getByRole('button', { name: 'Open remote chat', exact: true })).toBeVisible()
  const starts = state.operations.filter(row => row.op === 'connect-project-start')
  expect(starts).toHaveLength(1)
  expect(starts[0].args).toMatchObject({ chatId, command: 'python -m unittest -q',
    copyId: 'd01a1d94-dafd-4c3d-9f93-a1e6eb4c7921', profileSelection: { mode: 'specific', profile: 'personal' } })
  expect(state.operations.find(row => row.op === 'connect-project-check')?.args).toEqual({ chatId, runId: starts[0].args.key })
})

test('compare two devices and recover one machine independently', async ({ page }) => {
  const state = await fixture(page, 'compare')
  await page.goto(`/#/chat/${chatId}`)
  await page.getByRole('button', { name: 'Compare tests', exact: true }).click()
  const dialog = page.getByRole('dialog', { name: 'Compare tests across devices', exact: true })
  await dialog.getByRole('button', { name: /First device$/ }).click()
  await page.getByRole('option', { name: 'Windows PC', exact: true }).click()
  await dialog.getByRole('button', { name: /Second device$/ }).click()
  await expect(page.getByRole('option', { name: 'Windows PC', exact: true })).toHaveCount(0)
  await page.getByRole('option', { name: 'Arch Linux', exact: true }).click()
  await dialog.getByRole('textbox', { name: 'Test command', exact: true }).fill('python -m unittest -q')
  await dialog.getByRole('button', { name: 'Compare tests', exact: true }).click()
  const card = page.getByRole('article', { name: 'Project comparison: Suite', exact: true })
  const arch = card.getByRole('region', { name: 'Test on Arch Linux', exact: true })
  const windows = card.getByRole('region', { name: 'Test on Windows PC', exact: true })
  await expect(arch.getByText('Passed', { exact: true })).toBeVisible()
  await expect(windows.getByText('Unconfirmed', { exact: true })).toBeVisible()
  await page.reload()
  await windows.getByRole('button', { name: 'Check machine', exact: true }).click()
  await expect(card.getByText('Results ready')).toBeVisible()
  await windows.getByText('Workspace and test details').click()
  await expect(windows).toContainText('Exit 1')
  await expect(windows).toContainText('FAILED')
  await arch.getByText('Workspace and test details').click()
  await expect(arch).toContainText('Exit 0')
  const starts = state.operations.filter(row => row.op === 'connect-project-compare')
  expect(starts).toHaveLength(1)
  expect(starts[0].args).toMatchObject({ chatId, deviceIds: [deviceId, archId], command: 'python -m unittest -q',
    targetProfiles: [deviceId, archId].map(deviceId => ({ deviceId, profileSelection: { mode: 'specific', profile: 'personal' } })) })
  expect(state.operations.find(row => row.op === 'connect-project-check')?.args).toEqual({ chatId, runId: starts[0].args.key, targetId: 'windows-result' })
})
