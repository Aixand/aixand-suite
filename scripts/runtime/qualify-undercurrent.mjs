// Exercise the packaged HTTP API and external worker with --native-feed
// (embedded trust), --hosted-feed (real downloads), or --local-native (ephemeral trust).
// GUI and native installer verification are separate.
import assert from 'node:assert/strict'
import { constants, createReadStream, existsSync } from 'node:fs'
import { cp, mkdir, readFile, writeFile, mkdtemp, rm, stat, realpath } from 'node:fs/promises'
import { createHash, generateKeyPairSync, sign } from 'node:crypto'
import { parseArgs, promisify } from 'node:util'
import { execFile } from 'node:child_process'
import { dirname, join, resolve, sep } from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'
import { Readable } from 'node:stream'
import { createServer } from 'node:net'
import { setTimeout as delay } from 'node:timers/promises'
import { installProducts, installedProductTools, productStatus, productLocation, removePrivateProducts, removeSharedProducts } from './products.mjs'
import { saveInstallationPlan } from './installation-plan.mjs'
import { productObjectPath, productSelectionPath } from './product-selection.mjs'
import { productDefinitions } from './product-feed.mjs'
import { runProductUpdateWorker } from './product-update-worker.mjs'

const execute = promisify(execFile), own = dirname(fileURLToPath(import.meta.url))
const hash = bytes => createHash('sha256').update(bytes).digest('hex')
async function fileHash(file) {
  const digest = createHash('sha256'); for await (const block of createReadStream(file)) digest.update(block); return digest.digest('hex')
}
export async function qualifyProductEngine(options) {
  const id = 'undercurrent'
  assert.ok(options.product === undefined || options.product === id, 'Choose Undercurrent for this qualifier')
  const selection = productDefinitions[id].product
  const nativeModes = ['native-feed', 'hosted-feed', 'local-native'].filter(mode => options[mode])
  const native = nativeModes.length > 0
  const diagnostic = !options['native-feed'] && !options['hosted-feed']
  assert.ok(nativeModes.length <= 1, 'Choose one native feed source')
  assert.ok(!options['local-catalog'] || diagnostic, 'The qualification feed defines its own schema')
  assert.ok(native, 'This product qualification requires a running Suite lifecycle')
  for (const name of ['runtime', 'old-artifact', 'new-archive', 'new-sha256', 'work', 'report']) assert.ok(options[name], 'Required: --' + name)
  assert.ok(!options.scope || ['private', 'shared'].includes(options.scope), 'Choose private or shared scope')
  const shared = options.scope === 'shared'
  assert.ok(id !== 'undercurrent' || !shared, 'The shared daemon requires its separate maintenance qualification')
  const source = await realpath(resolve(options.runtime))
  let work = resolve(options.work)
  assert.ok(!existsSync(work), 'Choose a fresh disposable qualification directory')
  await mkdir(work, { recursive: true, mode: 0o700 }); work = await realpath(work)
  await writeFile(join(work, 'OWNED_BY_PRODUCT_UPDATE_QUALIFICATION'), 'disposable qualification\n')
  const root = join(work, 'application'), base = join(work, 'workspace')
  const home = join(work, 'home')
  const temporary = process.platform === 'win32' ? join(work, 'tmp')
    : await realpath(await mkdtemp(process.platform === 'darwin' ? '/tmp/a3p-' : '/var/tmp/ucqa-'))
  for (const path of [home, temporary, base]) await mkdir(path, { recursive: true })
  for (const name of Object.keys(process.env)) if (/^(AGENT_MANAGER_|CONVERSATION_MANAGER_|MCP_MANAGER_|PROMPT_MANAGER_|SKILL_MANAGER_|AIXAND_MANAGER_|CARRIER_|UNDERCURRENT_|RUNNER_|ORCHESTRATION_)/.test(name)
    || ['PYTHONHOME', 'PYTHONPATH', 'VIRTUAL_ENV', 'NODE_OPTIONS', 'NODE_PATH', 'GH_TOKEN', 'GITHUB_TOKEN', 'CLOUDFLARE_API_TOKEN', 'UPDATE_SIGNING_KEY'].includes(name)) delete process.env[name]
  Object.assign(process.env, { HOME: home, USERPROFILE: home, LOCALAPPDATA: join(home, 'AppData/Local'), APPDATA: join(home, 'AppData/Roaming'),
    PATH: process.platform === 'win32' ? join(process.env.SystemRoot || 'C:/Windows', 'System32') : '/usr/bin:/bin',
    XDG_CONFIG_HOME: join(home, '.config'), XDG_DATA_HOME: join(home, '.local/share'), XDG_STATE_HOME: join(home, '.local/state'), XDG_CACHE_HOME: join(home, '.cache'),
    AIXAND_LOCAL_HOME: base, AIXAND_SHARED_PRODUCT_PREFIX: join(work, 'unused-shared-store'), AIXAND_SKIP_PATH_REGISTRATION: '1', TMPDIR: temporary, TMP: temporary, TEMP: temporary })
  if (shared) {
    process.env.UNDERCURRENT_HOME = join(work, 'shared-uc')
    for (const name of ['AGENT', 'CONVERSATION', 'MCP', 'PROMPT', 'SKILL']) process.env[name + '_MANAGER_HOME'] = join(work, 'shared-settings', name.toLowerCase())
  }
  await mkdir(root)
  if (native) await cp(source, root, { recursive: true, verbatimSymlinks: true, mode: constants.COPYFILE_FICLONE })
  else for (const name of ['manifest.json', 'python', 'products']) await cp(join(source, name), join(root, name), { recursive: true, verbatimSymlinks: true, mode: constants.COPYFILE_FICLONE })
  if (!native) await cp(join(own, 'product-update-artifact.py'), join(root, 'product-update-artifact.py'))
  const coordinator = await import(pathToFileURL(join(native ? root : own, 'product-updates.mjs')).href)
  const { productUpdateAction, productUpdateState, currentProductUpdatePlan } = coordinator
  const manifest = JSON.parse(await readFile(join(root, 'manifest.json'), 'utf8'))
  assert.match(manifest.build, /^[a-f0-9]{64}$/)
  const pair = generateKeyPairSync('ed25519'), trust = { schema: 1, enabled: true, origin: 'https://downloads.aixand.org',
    keys: { qualification: pair.publicKey.export({ type: 'spki', format: 'pem' }) } }
  if (diagnostic) await writeFile(join(root, 'update-config.json'), JSON.stringify(trust))
  let config = { root, base, input: { ...process.env }, env: { ...process.env } }
  const oldArtifact = resolve(options['old-artifact']), oldBytes = await readFile(join(oldArtifact, 'release-manifest.json'))
  const oldManifest = JSON.parse(oldBytes), oldDigest = hash(oldBytes)
  const catalog = JSON.parse(await readFile(join(root, 'products/catalog.json'), 'utf8'))
  assert.equal(oldManifest.selection, selection)
  assert.equal(oldManifest.target, catalog.target)
  const selected = productObjectPath(base, id, oldDigest)
  await mkdir(dirname(selected), { recursive: true }); await cp(oldArtifact, selected, { recursive: true })
  await mkdir(join(base, 'config'))
  await writeFile(productSelectionPath(base), JSON.stringify({ schema: 1, assemblies: { [id]: { manifestSha256: oldDigest, compatibleBuilds: [manifest.build] } } }))
  await saveInstallationPlan(root, config.input, base, shared ? 'shared' : 'isolated')
  const prefix = productLocation(root, config.input, base).prefix
  const { productCatalog } = await import('./products.mjs')
  const acceptedLicenses = productCatalog(root).assemblies.flatMap(row => row.licenses).map(row => row.sha256)
  console.log('Installing packaged products in a disposable workspace.')
  await installProducts(root, config.input, base, { acceptedLicenses })
  const receipt = () => readFile(join(prefix, 'installation-receipt.json'), 'utf8').then(JSON.parse)
  assert.equal((await receipt()).products[selection].product.release, oldManifest.products[selection].release)
  const before = await receipt()
  await writeFile(join(base, 'history-marker'), 'keep history, settings and account state')
  const archive = resolve(options['new-archive']); assert.equal(await fileHash(archive), options['new-sha256'])
  const candidateBytes = await readFile(options['new-manifest'] ?? join(root, 'products/artifacts', id, 'release-manifest.json'))
  const nextManifest = JSON.parse(candidateBytes)
  assert.equal(nextManifest.target, catalog.target)
  assert.equal(nextManifest.selection, selection)
  const next = nextManifest.products[selection]
  assert.notEqual(oldManifest.products[selection].version, next.version)
  const row = catalog.assemblies.find(row => row.id === id)
  const envelope = options['native-feed'] ? JSON.parse(await readFile(resolve(options['native-feed']), 'utf8')) : null
  const schema = envelope ? JSON.parse(envelope.payload).schema : options['local-catalog'] ? 2 : 1
  const artifactUrl = `${trust.origin}/aixand-suite-products/${catalog.target}/${id}/candidate.archive`
  const archiveSize = (await stat(archive)).size
  const unsignedFeed = build => {
    const candidate = {
      selection, version: next.version, release: next.release, compatibleBuilds: [build], requires: {},
      licenses: row.licenses, artifact: { url: artifactUrl,
        sha256: options['new-sha256'], size: archiveSize, manifestSha256: hash(candidateBytes) },
    }
    return JSON.stringify({ schema, product: 'aixand-suite-products', target: catalog.target,
      sequence: build === manifest.build ? 2 : 1, issuedAt: new Date().toISOString(),
      expiresAt: new Date(Date.now() + 86400000).toISOString(), products: { [id]: schema === 2 ? [candidate] : candidate } })
  }
  let compatible = true
  const feedEnvelope = () => {
    if (envelope) return envelope
    const payload = unsignedFeed(compatible ? manifest.build : '0'.repeat(64))
    return { schema: 1, keyId: 'qualification', payload, signature: sign(null, Buffer.from(payload), pair.privateKey).toString('base64') }
  }
  const assertInstalled = async () => assert.equal((await receipt()).products[selection].product.release, next.release)
  const events = []; let running = true, jobFile
  const dependencies = { fetch: async url => {
    if (url.endsWith('/latest.json') || url.endsWith('/catalog.json')) {
      const expected = schema === 2 ? '/catalog.json' : '/latest.json'
      return url.endsWith(expected) ? new Response(JSON.stringify(feedEnvelope())) : new Response(null, { status: 404 })
    }
    return new Response(Readable.toWeb(createReadStream(archive)))
  },
    lifecycle: { status: async () => ({ services: [{ state: running ? 'running' : 'stopped' }] }), updateBlockers: async () => [],
      prepareUpdate: async () => { events.push('prepare') }, stop: async () => { running = false; events.push('stop') },
      start: async () => { await assertInstalled(); running = true; events.push('restart-fixture') } },
    launchWorker: async ({ job }) => { jobFile = job; return { outsideLifecycle: true, pid: process.pid } } }
  let nativeLifecycle, nativeRunning = false, cookie, csrf
  const password = 'Disposable native updater qualification 9274!'
  const request = async (path, body) => {
    const origin = new URL(config.address).origin
    const response = await fetch(new URL(path, origin), { method: body ? 'POST' : 'GET',
      headers: { Origin: origin, ...(cookie ? { Cookie: cookie } : {}), ...(csrf && body ? { 'X-CSRF-Token': csrf } : {}), ...(body ? { 'Content-Type': 'application/json' } : {}) },
      ...(body ? { body: JSON.stringify(body) } : {}), signal: AbortSignal.timeout(30000) })
    assert.ok([200, 201].includes(response.status), `${path}: ${response.status} ${await response.clone().text()}`)
    if (response.headers.get('set-cookie')) cookie = response.headers.get('set-cookie').split(';')[0]
    return response.json()
  }
  let undercurrentEpoch
  const undercurrentData = async phase => {
    if (id !== 'undercurrent') return
    const isWindows = process.platform === 'win32'
    const home = resolve(config.env.UNDERCURRENT_HOME)
    assert.ok(home.startsWith(resolve(base) + sep), 'Undercurrent home must be inside the disposable fixture')
    const run = async (command, args) => (await execute(command, args, {
      env: config.env, timeout: 60000, windowsHide: true,
    })).stdout.trim()
    const { commands } = installedProductTools(root, config.input, base)
    const expected = phase === 'before' ? '0.1.0-beta' : '0.1.0-beta.1'
    assert.equal(await run(commands.uc, ['--version']), 'uc ' + expected)
    assert.equal(await run(commands['uc-daemon'], ['--version']), 'uc-daemon ' + expected)
    const status = JSON.parse(await run(commands.uc, ['--json', 'daemon', 'status']))
    assert.equal(status.accepting_connections, true)
    if (phase !== 'before') assert.notEqual(status.server_epoch, undercurrentEpoch)
    assert.equal(typeof status.server_epoch, 'string')
    undercurrentEpoch = status.server_epoch
    await run(join(root, 'python', isWindows ? 'python.exe' : 'bin/python3'),
      ['-I', '-B', join(own, 'qualify-undercurrent-data.py'), phase, home, commands['uc-python-bridge'], base])
  }
  try {
    if (native) {
      nativeLifecycle = await import(pathToFileURL(join(root, 'runtime.mjs')).href)
      const freePort = async () => {
        const server = createServer(); await new Promise(resolve => server.listen(0, '127.0.0.1', resolve))
        const port = server.address().port; await new Promise(resolve => server.close(resolve)); return String(port)
      }
      process.env.AIXAND_LOCAL_PORT = await freePort(); process.env.AIXAND_LOCAL_CARRIER_PORT = await freePort()
      config = nativeLifecycle.configuration(root, { ...process.env })
      const components = await import(pathToFileURL(join(root, 'component-updates.mjs')).href)
      await components.saveComponentState(config, { ...components.componentState(config), daily: false })
      await coordinator.saveProductUpdateState(config, { ...productUpdateState(config), daily: false })
      if (manifest.releaseSequence > 0) {
        await (await import(pathToFileURL(join(root, 'updates.mjs')).href)).updateSettings(config, { daily: false })
      } else {
        assert.ok(diagnostic, 'Native release qualification requires a positive application release sequence')
      }
      delete dependencies.lifecycle
      dependencies.launchWorker = (await import(pathToFileURL(join(root, 'component-launcher.mjs')).href)).launchComponentWorker
      dependencies.lifecycle = nativeLifecycle
      if (options['hosted-feed']) delete dependencies.fetch
      nativeRunning = true
      await nativeLifecycle.start(config)
      await request('/api/auth/setup', { password, confirmation: password })
      csrf = (await request('/api/auth/session')).csrfToken
      assert.equal(typeof csrf, 'string')
      const inventory = await request('/api/updates/products')
      assert.ok(inventory.available, 'Packaged authenticated product update API must be enabled')
      await undercurrentData('before')
    }
    if (diagnostic) {
      compatible = false
      await productUpdateAction(config, 'check', {}, dependencies)
      assert.equal(Object.hasOwn((await productUpdateAction(config, 'status')).candidates, id), false)
      compatible = true
    }
    await productUpdateAction(config, 'check', {}, dependencies)
    const state = productUpdateState(config)
    const status = await productUpdateAction(config, 'status')
    const useCatalog = (state.feedSchema ?? schema) === 2
    const candidates = useCatalog ? (status.versions[id] ?? []).filter(item => item.selectable)
      : [status.candidates[id]].filter(Boolean)
    assert.ok(candidates.some(item => item.release === next.release), 'The qualified product must be offered to this runtime')
    const choice = useCatalog ? { releases: { [id]: next.release } } : { products: [id] }
    await productUpdateAction(config, 'download', choice, dependencies)
    const plan = await currentProductUpdatePlan(config, productUpdateState(config), dependencies)
    assert.equal(plan.ready, true); assert.deepEqual(plan.blockers, [])
    assert.equal(plan.candidates[id].artifact.sha256, options['new-sha256'])
    assert.equal(plan.candidates[id].artifact.manifestSha256, hash(candidateBytes))
    if (nativeLifecycle) { assert.equal(plan.running, true); assert.equal(plan.restartRequired, true) }
    console.log('Applying the signed product update through the real native installation engine.')
    const consent = { confirmed: true, revision: plan.revision, acceptedLicenses, restartConsent: true }
    if (nativeLifecycle) {
      const reviewed = await request('/api/updates/products', { action: 'plan', ...choice })
      assert.equal(reviewed.revision, plan.revision)
      assert.equal((await request('/api/updates/products', { action: 'install', ...consent })).started, true)
    } else await productUpdateAction(config, 'install', consent, dependencies)
    if (nativeLifecycle) {
      const deadline = Date.now() + 20 * 60_000
      while (Date.now() < deadline) {
        const state = productUpdateState(config)
        if (state.phase === 'completed') break
        assert.notEqual(state.phase, 'failed', state.error || state.message)
        await delay(1000)
      }
      assert.equal(productUpdateState(config).phase, 'completed', 'External worker must finish the real restart')
      assert.equal(productUpdateState(config).recovery.stopAttempted, true, 'Worker must stop the original service lifecycle')
      config = nativeLifecycle.configuration(root, { ...process.env })
      await request('/api/auth/login', { password })
      assert.ok((await request('/api/updates/products')).inventory)
      await undercurrentData('after')
      if (id === 'undercurrent') {
        const { operation } = productUpdateState(config)
        const snapshot = JSON.parse(await readFile(join(base, 'software/product-updates/jobs', operation,
          'workspace-database-snapshots.json'), 'utf8'))
        assert.ok(snapshot.some(item => item.file === 'uc/state/undercurrent.db'), 'The worker must snapshot the private daemon database')
      }
    } else {
      const job = JSON.parse(await readFile(jobFile, 'utf8'))
      await runProductUpdateWorker(config, { ...job, path: jobFile }, { ...dependencies, outsideLifecycle: true })
    }
    assert.equal(productStatus(root, config.input, base).ready, true)
    if (!nativeLifecycle) assert.deepEqual(events, ['prepare', 'stop', 'restart-fixture'])
    assert.equal(await readFile(join(base, 'history-marker'), 'utf8'), 'keep history, settings and account state')
    const after = await receipt()
    await assertInstalled()
    for (const product of Object.keys(before.products)) {
      if (product !== selection) assert.equal(after.products[product].payload, before.products[product].payload)
    }
    const updated = (await productUpdateAction(config, 'status')).candidates[id]
    assert.ok(updated?.release !== next.release, 'The installed product must no longer be offered for upgrade')
    console.log('Repairing the selected catalog without reverting the independent update.')
    if (id === 'undercurrent' && nativeLifecycle) {
      await nativeLifecycle.stop(config)
      nativeRunning = false
    }
    await installProducts(root, config.input, base, { acceptedLicenses, repair: true })
    await assertInstalled()
    if (id === 'undercurrent' && nativeLifecycle) {
      config = nativeLifecycle.configuration(root, { ...process.env })
      nativeRunning = true
      await nativeLifecycle.start(config)
      await request('/api/auth/login', { password })
      await undercurrentData('repair')
    }
    if (nativeLifecycle) {
      await nativeLifecycle.stop(config)
      nativeRunning = false
    }
    if (shared) {
      if (nativeLifecycle) await execute(config.tools.uc, ['daemon', 'stop'], { env: config.env, windowsHide: true, timeout: 60000 })
      await removeSharedProducts(root, config.input, base, Object.keys(after.products))
    } else await removePrivateProducts(root, config.input, base)
    assert.equal(await readFile(join(base, 'history-marker'), 'utf8'), 'keep history, settings and account state')
    const report = { schema: 1, kind: diagnostic ? 'product-update-engine-qualification' : 'product-update-qualification',
      verified: true, target: catalog.target, product: id, installationScope: shared ? 'shared' : 'private', runtimeRole: manifest.installation?.role,
      runtimeVersion: manifest.version, previousVersion: oldManifest.products[selection].version, version: next.version, release: next.release,
      compatibleBuilds: [manifest.build], manifestSha256: hash(candidateBytes), archiveSha256: options['new-sha256'], checks: { httpPlanAndInstall: Boolean(nativeLifecycle), upgrade: true, restart: Boolean(nativeLifecycle), signedCheck: true, realEngineUpgrade: true,
        otherProductsUnchanged: true,
        ...(id === 'undercurrent' ? { undercurrentSessionsRetained: true, undercurrentNewTerminalWorking: true,
          undercurrentDatabaseSnapshot: true, existingSuitePythonSdkCompatible: true } : {}),
        selectedRepair: true, dataRetained: true, softwareRemoved: true },
      scope: nativeLifecycle ? 'Packaged native runtime, authenticated HTTP API, external worker and actual Server restart. '
        + (options['hosted-feed'] ? 'Hosted signed feed and archive.' : 'Local feed and archive transport.')
        : 'Real native products and engine; application lifecycle fixture. No native GUI, HTTP API or real Server restart qualification.' }
    await mkdir(dirname(resolve(options.report)), { recursive: true }); await writeFile(resolve(options.report), JSON.stringify(report, null, 2) + '\n')
    console.log(JSON.stringify(report))
  } finally {
    if (nativeRunning) await nativeLifecycle.stop(config)
    if (process.platform !== 'win32') await rm(temporary, { recursive: true, force: true })
  }
}
if (process.argv[1] && import.meta.url === pathToFileURL(resolve(process.argv[1])).href) {
  const names = ['runtime', 'old-artifact', 'new-archive', 'new-sha256', 'work', 'report', 'native-feed', 'scope', 'product', 'new-manifest']
  const flags = ['local-native', 'local-catalog', 'hosted-feed']
  try {
    const { values } = parseArgs({ options: {
      ...Object.fromEntries(names.map(name => [name, { type: 'string' }])),
      ...Object.fromEntries(flags.map(name => [name, { type: 'boolean' }])),
    } })
    await qualifyProductEngine(values)
  }
  catch (error) { console.error(error.stack); process.exitCode = 1 }
}
