// Use production delivery for the existing tool updates and an isolated signing key
// for the unpublished alpha.7 application and compatibility preview.
import assert from 'node:assert/strict'
import { execFile, spawn } from 'node:child_process'
import { createHash, generateKeyPairSync, sign } from 'node:crypto'
import { createReadStream } from 'node:fs'
import { cp, mkdir, readFile, realpath, stat, writeFile } from 'node:fs/promises'
import { createServer } from 'node:net'
import { dirname, join, resolve, sep } from 'node:path'
import { promisify } from 'node:util'
import { pathToFileURL } from 'node:url'
import { setTimeout as delay } from 'node:timers/promises'

const exec = promisify(execFile)
const json = async file => JSON.parse(await readFile(file, 'utf8'))
const hash = bytes => createHash('sha256').update(bytes).digest('hex')
const sha256 = async file => {
  const result = createHash('sha256')
  for await (const bytes of createReadStream(file)) result.update(bytes)
  return result.digest('hex')
}
async function port() {
  const server = createServer()
  await new Promise(ready => server.listen(0, '127.0.0.1', ready))
  const number = server.address().port
  await new Promise(ready => server.close(ready))
  return String(number)
}

const [oldInstaller, oldSha, installer, newSha, newBuild, oldRunner, directory, report, role = 'server'] = process.argv.slice(2)
for (const path of [oldInstaller, installer, oldRunner, directory, report]) assert.ok(path)
assert.ok(['server', 'desktop'].includes(role))
const desktop = role === 'desktop', mac = process.platform === 'darwin'
const verifiedCache = process.env.AIXAND_TEST_VERIFIED_TOOL_CACHE
if (desktop && !mac) assert.equal(process.env.AIXAND_DISPOSABLE_TEST_OS, '1', 'Desktop Linux test needs a disposable package database')
assert.match(newBuild, /^[a-f0-9]{64}$/)
assert.equal(await sha256(oldInstaller), oldSha)
assert.equal(await sha256(installer), newSha)
await mkdir(directory)
const work = await realpath(directory)
const home = join(work, 'home'), base = join(work, 'state'), app = join(work, 'app')
await mkdir(home)
await mkdir(base)
const options = {
  HOME: home, USERPROFILE: home, PATH: '/usr/bin:/bin:/usr/sbin:/sbin',
  XDG_CONFIG_HOME: join(home, 'config'), XDG_DATA_HOME: join(home, 'data'),
  XDG_CACHE_HOME: join(home, 'cache'), XDG_STATE_HOME: join(home, 'state'),
  AIXAND_LOCAL_HOME: base, AIXAND_LOCAL_PORT: await port(), AIXAND_LOCAL_CARRIER_PORT: await port(),
  AIXAND_SKIP_PATH_REGISTRATION: '1', AIXAND_SHARED_PRODUCT_PREFIX: join(work, 'products'),
}
Object.assign(process.env, options)
const run = async (program, args) => (await exec(program, args, {
  env: options, cwd: work, timeout: 900_000, maxBuffer: 4 * 1024 ** 2,
})).stdout.trim()
let root = join(app, 'runtime'), application
if (!desktop) {
  await run(resolve(oldInstaller), ['install', '--directory', app, '--configure-later', '--installation-mode', 'isolated', '--yes'])
  const record = await json(join(app, 'server-installation.json'))
  options.AIXAND_LOCAL_PORT = String(record.port)
  options.AIXAND_LOCAL_CARRIER_PORT = String(record.carrierPort)
} else if (mac) {
  const mount = join(work, 'mount'), installedApp = join(work, 'Aixand.app')
  await mkdir(mount)
  await run('/usr/bin/hdiutil', ['attach', '-readonly', '-nobrowse', '-mountpoint', mount, resolve(oldInstaller)])
  try { await run('/usr/bin/ditto', [join(mount, 'Aixand.app'), installedApp]) }
  finally { await run('/usr/bin/hdiutil', ['detach', mount]) }
  await run('/usr/bin/codesign', ['--verify', '--deep', '--strict', installedApp])
  const executable = await run('/usr/libexec/PlistBuddy', ['-c', 'Print CFBundleExecutable', join(installedApp, 'Contents/Info.plist')])
  application = join(installedApp, 'Contents/MacOS', executable)
  root = join(installedApp, 'Contents/Resources/runtime')
} else {
  await run('/usr/bin/dpkg', ['-i', resolve(oldInstaller)])
  root = '/usr/lib/Aixand/runtime'
}
const node = join(root, 'node/bin/node')
const fromRuntime = name => import(pathToFileURL(join(root, name)).href)
const runtime = await fromRuntime('runtime.mjs')
const products = await fromRuntime('products.mjs')
const selection = await fromRuntime('product-selection.mjs')
const tools = await fromRuntime('product-updates.mjs')
const native = await fromRuntime('updates.mjs')
const launcher = await fromRuntime('component-launcher.mjs')
const manifest = await json(join(root, 'manifest.json'))
assert.equal(manifest.version, '0.1.0-alpha.6')
assert.notEqual(manifest.build, newBuild)
const config = () => runtime.configuration(root, options)
let active = false, cookie, csrf, relaunchedPid
const installed = () => products.installedProductTools(root, options, base)
const marker = join(base, 'retained')
const password = 'Qualification fixture password 6294!'
const passed = []

async function request(current, path, body) {
  const origin = new URL(current.address).origin
  const response = await fetch(origin + '/api/' + path, {
    method: body ? 'POST' : 'GET',
    headers: { Origin: origin, ...(cookie ? { Cookie: cookie } : {}), ...(csrf ? { 'X-CSRF-Token': csrf } : {}),
      ...(body ? { 'Content-Type': 'application/json' } : {}) },
    ...(body ? { body: JSON.stringify(body) } : {}), signal: AbortSignal.timeout(30000),
  })
  assert.ok(response.ok, path + ' ' + response.status + ' ' + await response.clone().text())
  if (response.headers.get('set-cookie')) cookie = response.headers.get('set-cookie').split(';')[0]
  return response.json()
}

const session = '902db022-962a-4c9d-a718-3061c8161e50'
const profile = 'native-upgrade-qualification'
async function savedState(create) {
  const agent = async (...args) => JSON.parse(await run(installed().commands.agent, ['codex', ...args, '--json']))
  if (create) await agent('profile', 'new', profile)
  const info = await agent('profile', 'show', profile)
  assert.ok(resolve(info.home).startsWith(work + sep))
  const file = join(info.home, 'sessions', 'rollout-2026-11-30T05-00-00-' + session + '.jsonl')
  if (create) {
    await mkdir(dirname(file), { recursive: true })
    await writeFile(file, JSON.stringify({ type: 'session_meta',
      payload: { id: session, cwd: base, timestamp: '2026-11-30T05:00:00Z' } }) + '\n')
  }
  const entry = (await agent('sessions')).find(row => row.native_id === session)
  assert.equal(entry?.origin_environment_id, info.environment_id)
  return { profile: info.profile_id, environment: info.environment_id, ref: entry.ref, history: await sha256(file) }
}

async function complete(read, done) {
  const limit = Date.now() + 20 * 60_000
  while (Date.now() < limit) {
    const value = await read()
    assert.notEqual(value.phase, 'failed', value.error || value.message)
    if (value.phase === done) return value
    await delay(1000)
  }
  assert.fail('Timed out waiting for ' + done)
}

try {
  const catalog = products.productCatalog(root)
  const runner = await json(join(oldRunner, 'release-manifest.json'))
  assert.equal(runner.target, catalog.target)
  assert.equal(runner.products.runner.version, '0.1.0-alpha.1')
  const runnerDigest = await sha256(join(oldRunner, 'release-manifest.json'))
  const runnerObject = selection.productObjectPath(base, 'runner', runnerDigest)
  await mkdir(dirname(runnerObject), { recursive: true })
  await cp(resolve(oldRunner), runnerObject, { recursive: true })
  await native.atomicJson(selection.productSelectionPath(base),
    { schema: 1, assemblies: { runner: { manifestSha256: runnerDigest, compatibleBuilds: [manifest.build] } } })
  const { saveInstallationPlan } = await fromRuntime('installation-plan.mjs')
  await saveInstallationPlan(root, options, base, 'isolated')
  const acceptedLicenses = catalog.assemblies.flatMap(row => row.licenses).map(item => item.sha256)
  await products.installProducts(root, options, base, { acceptedLicenses })
  await writeFile(marker, 'retain workspace data')
  await native.updateSettings(config(), { daily: false })
  const components = await fromRuntime('component-updates.mjs')
  await components.saveComponentState(config(), { ...components.componentState(config()), daily: false })
  await tools.saveProductUpdateState(config(), { ...tools.productUpdateState(config()), daily: false })
  active = true
  await runtime.start(config())
  await request(config(), 'auth/setup', { password, confirmation: password })
  csrf = (await request(config(), 'auth/session')).csrfToken
  const saved = await savedState(true)
  assert.match(await run(installed().runner, ['--version']), /0\.1\.0-alpha\.1/)
  const toolDependencies = { lifecycle: runtime, launchWorker: launcher.launchComponentWorker }
  await tools.productUpdateAction(config(), 'check', {}, toolDependencies)
  const ids = ['agent-manager', 'conversation-manager', 'runner']
  const candidate = (await tools.productUpdateAction(config(), 'status')).candidates
  assert.equal(candidate['agent-manager']?.version, '0.1.3-beta.1')
  assert.equal(candidate.runner?.version, '0.1.0-alpha.2')
  assert.equal(candidate['conversation-manager']?.version, '0.1.2-beta')
  const productionState = tools.productUpdateState(config())
  const liveFeed = JSON.parse(productionState.envelope.payload)
  assert.equal(liveFeed.schema, 2)
  const archives = new Map()
  if (verifiedCache) {
    for (const id of ids) {
      const artifact = candidate[id].artifact
      assert.match(artifact.sha256, /^[a-f0-9]{64}$/)
      const file = join(verifiedCache, artifact.sha256 + '.archive')
      assert.equal((await stat(file)).size, artifact.size)
      assert.equal(await sha256(file), artifact.sha256)
      archives.set(artifact.url, file)
    }
  }
  const downloadDependencies = verifiedCache ? { ...toolDependencies, fetch: async url => {
    assert.ok(archives.has(url), 'The requested tool archive was not in the signed offer')
    return new Response(createReadStream(archives.get(url)))
  } } : toolDependencies
  await tools.productUpdateAction(config(), 'download', { products: ids }, downloadDependencies)
  const toolPlan = await tools.productUpdateAction(config(), 'plan', { products: ids }, toolDependencies)
  const toolConsent = { confirmed: true, revision: toolPlan.revision, restartConsent: true,
    acceptedLicenses: toolPlan.licenses.map(item => item.sha256) }
  await tools.productUpdateAction(config(), 'install', toolConsent, toolDependencies)
  await complete(() => tools.productUpdateState(config()), 'completed')
  assert.deepEqual(await savedState(false), saved)
  assert.equal(await run(installed().commands.agent, ['--version']), '0.1.3b1')
  assert.match(await run(installed().commands['conversation-manager'], ['--version']), /0\.1\.2(?:b0|-beta)\b/)
  assert.match(await run(installed().runner, ['--version']), /0\.1\.0-alpha\.2/)
  passed.push('All three production-signed tool offers downloaded, installed and restarted alpha.6')
  console.log(passed.at(-1))

  const trustPath = join(root, 'update-config.json')
  const trust = await json(trustPath)
  const key = generateKeyPairSync('ed25519')
  const keyId = 'qualification'
  await native.atomicJson(trustPath, { ...trust, keys: { ...trust.keys, [keyId]: key.publicKey.export({ type: 'spki', format: 'pem' }) } })
  const signPreview = value => {
    const payload = JSON.stringify(value)
    return { schema: 1, keyId, payload, signature: sign(null, Buffer.from(payload), key.privateKey).toString('base64') }
  }
  const sequence = Date.now(), issuedAt = new Date(sequence).toISOString(), expiresAt = new Date(sequence + 86400000).toISOString()
  const version = '0.1.0-alpha.7', pathVersion = version + '.r' + sequence
  const product = desktop ? 'aixand-desktop' : 'aixand-server'
  const kind = desktop ? mac ? 'macos-app' : 'deb' : 'server-setup'
  const extension = desktop ? mac ? '.tar.gz' : '.deb' : ''
  const target = native.artifactTarget() + (kind === 'deb' ? '-deb' : '')
  const url = trust.origin + '/' + product + '/' + pathVersion + '/Aixand-qualification' + extension
  const preview = signPreview({
    schema: 1, product, apiProtocol: 1, version, pathVersion, sequence,
    issuedAt, publishedAt: issuedAt, expiresAt, notes: 'Isolated qualification fixture',
    artifacts: { [target]: { url, kind, size: (await stat(installer)).size,
      sha256: newSha, build: newBuild, releaseSequence: 7, licenses: [],
      products: catalog.assemblies.flatMap(row => Object.entries(row.products).map(([id, item]) =>
        ({ id, version: item.version, release: item.release }))) } },
  })
  const transfer = { fetch: async requested => {
    if (requested === trust.origin + '/' + product + '/latest.json') return new Response(JSON.stringify(preview))
    assert.equal(requested, url)
    return new Response(createReadStream(installer))
  } }
  await native.checkUpdates(config(), {}, transfer)
  await native.downloadUpdate(config(), transfer)
  const blocked = await native.updatePlan(config())
  assert.equal(blocked.ready, false)
  assert.deepEqual(blocked.productBlockers.map(row => row.id).sort(), ids)
  const compatible = signPreview({ ...liveFeed, sequence: Math.max(sequence, liveFeed.sequence + 1), issuedAt, expiresAt,
    products: Object.fromEntries(ids.map(id => [id, liveFeed.products[id].map(offer => ({ ...offer, compatibleBuilds: [...new Set([...offer.compatibleBuilds, newBuild])] }))])) })
  await tools.productUpdateAction(config(), 'check', {}, {
    fetch: async requested => {
      assert.ok(requested.endsWith('/catalog.json'))
      return new Response(JSON.stringify(compatible))
    },
  })
  const plan = await native.updatePlan(config())
  assert.equal(plan.ready, true)
  assert.deepEqual(plan.productBlockers, [])
  const selected = await native.productSelectionSnapshot(base)
  assert.deepEqual(selected.assemblies, ids)
  console.log('The alpha.6 updater accepted the isolated compatibility preview for the selected tools.')
  const releaseLicenses = plan.licenses.map(item => item.sha256)
  if (kind === 'deb') {
    await runtime.prepareUpdate(config())
    await runtime.stop(config())
    await run('/usr/bin/dpkg', ['-i', resolve(installer)])
    await run(node, [join(root, 'runtime.mjs'), 'setup', 'install',
      JSON.stringify({ repair: true, acceptedLicenses: releaseLicenses })])
    await run(node, [join(root, 'runtime.mjs'), 'start'])
  } else {
    const consent = { confirmed: true, revision: plan.revision, acceptedLicenses: releaseLicenses }
    if (desktop) {
      const closing = spawn('/bin/sleep', ['1'])
      await new Promise((ready, fail) => { closing.once('spawn', ready); closing.once('error', fail) })
      Object.assign(consent, { application, parentPid: closing.pid })
    }
    await native.launchUpdate(config(), consent)
    await complete(() => json(join(base, 'updates', role, 'state.json')), 'complete')
    const finished = await native.updateStatus(config())
    relaunchedPid = finished.relaunchedPid
  }
  const incoming = await json(join(root, 'manifest.json'))
  assert.equal(incoming.version, version)
  assert.equal(incoming.build, newBuild)
  assert.deepEqual(await json(trustPath), trust)
  assert.equal((await native.productSelectionSnapshot(base)).digest, selected.digest)
  assert.equal(await readFile(marker, 'utf8'), 'retain workspace data')
  assert.deepEqual(await savedState(false), saved)
  assert.equal(await run(installed().commands.agent, ['--version']), '0.1.3b1')
  assert.match(await run(installed().commands['conversation-manager'], ['--version']), /0\.1\.2(?:b0|-beta)\b/)
  assert.match(await run(installed().runner, ['--version']), /0\.1\.0-alpha\.2/)
  await request(config(), 'auth/session')
  // Restore only the test's catalog checkpoint. The isolated preview advanced the
  // rollback floor beyond the public catalog, which was never changed by the test.
  await tools.saveProductUpdateState(config(), productionState)
  const checkedAt = Date.now()
  assert.equal((await request(config(), 'updates/products', { action: 'check' })).started, true)
  const catalogDeadline = checkedAt + 60000
  while ((tools.productUpdateState(config()).checkedAt ?? 0) < checkedAt && Date.now() < catalogDeadline) await delay(250)
  assert.ok(tools.productUpdateState(config()).checkedAt >= checkedAt, 'The live catalog check did not finish')
  const liveCatalog = await request(config(), 'updates/products')
  const catalogState = tools.productUpdateState(config())
  const installedStatus = JSON.parse(await run(node, [join(root, 'runtime.mjs'), 'product-updates', 'status']))
  assert.equal(installedStatus.inventory.build, newBuild)
  assert.equal(liveCatalog.error, null)
  assert.equal(liveCatalog.inventory.products['agent-manager'].version, '0.1.3-beta.1')
  assert.equal(liveCatalog.inventory.products.runner.version, '0.1.0-alpha.2')
  assert.equal(catalogState.feedSchema, 2)
  assert.ok(Object.hasOwn(trust.keys, catalogState.envelope.keyId))
  passed.push('The upgraded application retained authentication, tool selections, profile and saved session on alpha.7')
  passed.push('The upgraded application read the live signed product catalog')
  await writeFile(report, JSON.stringify({ verified: true, role, target: catalog.target,
    previousBuild: manifest.build, build: newBuild, packageSha256: newSha,
    scope: (kind === 'deb' ? 'System package manager upgrade' : 'Native update worker')
      + ' with isolated release-preview signatures and production-signed tool archives.',
    toolArchiveSource: verifiedCache ? 'Published archives verified against the live signed catalog' : 'Live signed catalog downloads',
    checks: passed }, null, 2) + '\n')
  console.log(passed.slice(1).join('\n'))
} finally {
  if (relaunchedPid) {
    try { process.kill(relaunchedPid, 'SIGTERM') }
    catch (error) { if (error.code !== 'ESRCH') console.error(error.message) }
  }
  if (active) await run(node, [join(root, 'runtime.mjs'), 'stop']).catch(error => console.error(error.message))
}
