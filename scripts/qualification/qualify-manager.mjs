import assert from 'node:assert/strict'
import { execFile } from 'node:child_process'
import { createHash, generateKeyPairSync, sign } from 'node:crypto'
import { createReadStream, existsSync } from 'node:fs'
import { access, mkdir, readFile, realpath, stat, writeFile } from 'node:fs/promises'
import { createServer } from 'node:net'
import { dirname, join, resolve } from 'node:path'
import { promisify } from 'node:util'
import { pathToFileURL } from 'node:url'
import { setTimeout as delay } from 'node:timers/promises'

const exec = promisify(execFile)
const read = async file => JSON.parse(await readFile(file, 'utf8'))
const [candidateDirectory, runtimeDirectory, scratch, expectedBuild, mode] = process.argv.slice(2)
const resume = mode === '--resume-verified-preflight'
const live = mode === '--live'
const longPath = mode === '--long-path'
const version = process.argv[7] ?? '0.1.0-alpha.4'
const work = await realpath(scratch), runtime = await realpath(runtimeDirectory), candidate = resolve(candidateDirectory)
await access(join(work, 'OWNED_BY_CONVERSATION_QUALIFICATION'))
assert.equal(dirname(runtime), work, 'Use a disposable runtime alongside the workspace marker.')
const load = name => import(pathToFileURL(join(runtime, name)).href)
const manifest = await read(join(runtime, 'manifest.json'))
assert.equal(manifest.version, version)
assert.equal(manifest.releaseSequence, Number(version.split('.').at(-1)))
assert.equal(manifest.build, expectedBuild)
const proof = await read(join(candidate, 'verified-native.json'))
const products = await load('products.mjs')
const catalog = products.productCatalog(runtime)
const verified = proof.targets[catalog.target]
assert.equal(proof.version, '0.1.2-beta')
assert.ok(proof.producerArchivesVerified && verified)
const archive = join(candidate, verified.archive)
assert.equal((await stat(archive)).size, verified.size)
const digest = createHash('sha256')
for await (const chunk of createReadStream(archive)) digest.update(chunk)
assert.equal(digest.digest('hex'), verified.sha256)

const workspace = join(work, longPath ? 'manager-workspace' : 'workspace'), home = join(work, 'home'), temp = join(work, 'tmp')
for (const folder of [workspace, home, temp]) {
  if (resume) await access(folder)
  else await mkdir(folder)
}
const port = async () => {
  const server = createServer()
  await new Promise((ready, fail) => server.once('error', fail).listen(0, '127.0.0.1', ready))
  const n = server.address().port
  await new Promise(ready => server.close(ready))
  return String(n)
}
const tempRoot = process.platform === 'win32' ? temp : '/tmp'
const env = {
  PATH: process.platform === 'win32' ? join(process.env.SystemRoot, 'System32') : '/usr/bin:/bin',
  ...(process.platform === 'win32' ? { SystemRoot: process.env.SystemRoot } : {}),
  HOME: home, USERPROFILE: home, LOCALAPPDATA: join(home, 'AppData/Local'), APPDATA: join(home, 'AppData/Roaming'),
  TMPDIR: tempRoot, TMP: tempRoot, TEMP: tempRoot, AIXAND_LOCAL_HOME: workspace, AIXAND_LOCAL_PORT: await port(),
  AIXAND_LOCAL_CARRIER_PORT: await port(), AIXAND_SKIP_PATH_REGISTRATION: '1', AIXAND_SHARED_PRODUCT_PREFIX: join(work, 'unused-products'),
}
for (const key of Object.keys(process.env)) if (/^(AIXAND_|UNDERCURRENT_|RUNNER_|CARRIER_|(AGENT|CONVERSATION|MCP|PROMPT|SKILL)_MANAGER_|XDG_)/.test(key)
  || ['NODE_OPTIONS', 'NODE_PATH', 'PYTHONHOME', 'PYTHONPATH', 'VIRTUAL_ENV'].includes(key)) delete process.env[key]
Object.assign(process.env, env)

const lifecycle = await load('runtime.mjs')
const updates = await load('updates.mjs')
const updater = await load('product-updates.mjs')
const components = await load('component-updates.mjs')
const productSelection = await load('product-selection.mjs')
const installPlan = await load('installation-plan.mjs')
const config = () => lifecycle.configuration(runtime, env)
const trustPath = join(runtime, 'update-config.json'), trust = await read(trustPath)
assert.ok(trust.enabled && trust.origin === 'https://downloads.aixand.org')
const keys = generateKeyPairSync('ed25519')
const previewKey = 'conversation-qualification'
if (!live) await updates.atomicJson(trustPath, { ...trust, keys: { ...trust.keys, [previewKey]: keys.publicKey.export({ type: 'spki', format: 'pem' }) } })

const id = 'conversation-manager', before = catalog.assemblies.find(row => row.id === id)
const licenseSource = join(work, 'license-verification')
const checkPath = productSelection.productObjectPath(licenseSource, id, verified.manifestSha256)
await mkdir(dirname(checkPath), { recursive: true })
const python = join(runtime, process.platform === 'win32' ? 'python/python.exe' : 'python/bin/python3')
if (!resume || !existsSync(checkPath)) await exec(python, ['-I', '-B', join(runtime, 'product-update-artifact.py'), '--archive', archive, '--output', checkPath,
  '--helper', join(runtime, 'products/consumer'), '--archive-sha256', verified.sha256, '--manifest-sha256',
  verified.manifestSha256, '--target', catalog.target, '--selection', verified.selection], { windowsHide: true, env, timeout: 15 * 60_000 })
const offer = productSelection.selectedProductAssembly(licenseSource, before, { manifestSha256: verified.manifestSha256 }, catalog.target)
const now = Date.now(), prefix = trust.origin + '/aixand-suite-products/' + catalog.target
const url = prefix + '/' + id + '/0.1.2-beta/' + verified.archive
const payload = JSON.stringify({ schema: 2, product: 'aixand-suite-products', target: catalog.target, sequence: now,
  issuedAt: new Date(now).toISOString(), expiresAt: new Date(now + 86400000).toISOString(),
  products: { [id]: [{ selection: verified.selection, version: proof.version, release: verified.release, compatibleBuilds: [manifest.build],
    requires: {}, licenses: offer.licenses, artifact: { url, sha256: verified.sha256, size: verified.size, manifestSha256: verified.manifestSha256 } }] },
})
const envelope = { schema: 1, keyId: previewKey, payload, signature: sign(null, Buffer.from(payload), keys.privateKey).toString('base64') }
const fixtureTransport = async path => {
  if (path === prefix + '/catalog.json') return new Response(JSON.stringify(envelope))
  assert.equal(path, url)
  return new Response(createReadStream(archive))
}
const password = 'Disposable Conversation Manager test password 1472!'
let cookie, csrf
const origin = new URL(config().address).origin
async function request(path, body) {
  const response = await fetch(origin + '/api/' + path, {
    method: body ? 'POST' : 'GET',
    headers: { Origin: origin, ...(cookie ? { Cookie: cookie } : {}), ...(csrf ? { 'X-CSRF-Token': csrf } : {}),
      ...(body ? { 'Content-Type': 'application/json' } : {}) },
    ...(body ? { body: JSON.stringify(body) } : {}), signal: AbortSignal.timeout(45_000),
  })
  assert.ok(response.ok, path + ': ' + response.status)
  if (response.headers.has('set-cookie')) cookie = response.headers.get('set-cookie').split(';')[0]
  return response.json()
}
const command = async (name, args = ['--version']) => {
  const binary = products.installedProductTools(runtime, env, workspace).commands[name]
  return (await exec(binary, args, { env: config().env, windowsHide: true, timeout: 120_000 })).stdout.trim()
}
try {
  if (resume) {
    const state = updater.productUpdateState(config())
    assert.equal(state.phase, 'failed')
    assert.equal(state.error, 'Active work or product installation conflicts block this update.')
    assert.equal(products.productStatus(runtime, env, workspace).ready, true)
    assert.ok(!existsSync(join(workspace, 'updates', 'activation.json')))
  } else {
    await installPlan.saveInstallationPlan(runtime, env, workspace, 'isolated')
    await products.installProducts(runtime, env, workspace, { acceptedLicenses: catalog.assemblies.flatMap(row => row.licenses).map(row => row.sha256) })
  }
  await updates.updateSettings(config(), { daily: false })
  await components.saveComponentState(config(), { ...components.componentState(config()), daily: false })
  await updater.saveProductUpdateState(config(), { ...updater.productUpdateState(config()), daily: false })
  await lifecycle.start(config())
  if (resume) await request('auth/login', { password })
  else await request('auth/setup', { password, confirmation: password })
  csrf = (await request('auth/session')).csrfToken
  assert.match(await command(id), /0\.1\.0(?:b0|-beta)\b/)
  const runner = await command('runner')
  const cmConfig = config().env.CONVERSATION_MANAGER_CONFIG
  assert.ok(cmConfig.startsWith(workspace + (process.platform === 'win32' ? '\\' : '/')))
  const originalConfig = await readFile(cmConfig, 'utf8')
  const dataMarker = '\n# Qualification data retained through the manager update.\n'
  const marker = resume ? originalConfig : originalConfig + dataMarker
  if (resume) assert.ok(marker.endsWith(dataMarker))
  else await writeFile(cmConfig, marker)
  const releases = { [id]: verified.release }
  const dependencies = live ? {lifecycle} : {fetch:fixtureTransport,lifecycle}
  await updater.productUpdateAction(config(), 'check', {}, dependencies)
  if (live) {
    const signed = updater.productUpdateState(config()).envelope
    assert.ok(Object.hasOwn(trust.keys, signed.keyId))
    const candidate = JSON.parse(signed.payload).products[id].find(item => item.release === verified.release)
    assert.equal(candidate.artifact.sha256, verified.sha256)
    assert.ok(candidate.compatibleBuilds.includes(manifest.build))
  }
  await updater.productUpdateAction(config(), 'download', { releases }, dependencies)
  if (longPath) {
    assert.equal(process.platform, 'win32')
    const staged = productSelection.productObjectPath(workspace,id,verified.manifestSha256)
    assert.ok(join(staged,'objects','0'.repeat(64)).length > 260, 'Expected an artifact object path beyond MAX_PATH')
  }
  const plan = await request('updates/products', { action: 'plan', releases })
  assert.ok(plan.ready && plan.restartRequired)
  assert.deepEqual(plan.selectedReleases, releases)
  const reviewed = await updater.currentProductUpdatePlan(config(), updater.productUpdateState(config()), dependencies)
  assert.equal(reviewed.revision, plan.revision)
  assert.deepEqual(reviewed.order, [id])
  assert.deepEqual(reviewed.blockers, [])
  assert.equal((await request('updates/products', { action: 'install', confirmed: true, revision: plan.revision,
    restartConsent: true, acceptedLicenses: plan.licenses.map(license => license.sha256) })).started, true)
  const until = Date.now() + 45 * 60_000
  while (updater.productUpdateState(config()).phase !== 'completed' && Date.now() < until) {
    const state = updater.productUpdateState(config())
    assert.notEqual(state.phase, 'failed', state.error || state.message)
    await delay(1000)
  }
  assert.equal(updater.productUpdateState(config()).phase, 'completed')
  await request('auth/session')
  const result = await request('updates/products')
  assert.equal(result.inventory.products[id].version, proof.version)
  assert.match(await command(id), /0\.1\.2(?:b0|-beta)\b/)
  assert.equal(await command('runner'), runner)
  assert.deepEqual((await updates.productSelectionSnapshot(workspace)).assemblies, [id])
  assert.equal(await readFile(cmConfig, 'utf8'), marker)
  assert.equal((await read(join(runtime, 'manifest.json'))).build, manifest.build)
  await writeFile(join(work, 'qualification.json'), JSON.stringify({
    passed: true, longPath, transport: live ? 'production' : 'preview', target: catalog.target, role: manifest.installation.role, build: manifest.build,
    candidate: proof.version, packageSha256: verified.sha256, release: verified.release,
    ...(resume ? { verifierVariant: 'Candidate Windows extended-length path fix exercised in a disposable runtime.' } : {}),
    checks: ['signed exact release selection', 'native product worker', 'manager-only selection', 'manager command upgraded',
      'manager configuration retained', 'Runner command version unchanged', 'application build and authenticated session retained'],
  }, null, 2) + '\n')
  console.log('Conversation Manager independently upgraded to ' + proof.version + ' on ' + catalog.target)
} finally {
  await lifecycle.stop(config()).catch(error => console.error(error.message))
  if (!live) await updates.atomicJson(trustPath, trust)
}
