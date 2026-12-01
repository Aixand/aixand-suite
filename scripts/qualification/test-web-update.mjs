import assert from 'node:assert/strict'
import { execFile } from 'node:child_process'
import { createHash, generateKeyPairSync, sign } from 'node:crypto'
import { createReadStream } from 'node:fs'
import { access, mkdir, readFile, realpath, rename, writeFile } from 'node:fs/promises'
import { join, dirname, resolve } from 'node:path'
import { promisify } from 'node:util'
import { pathToFileURL, fileURLToPath } from 'node:url'
import { setTimeout as delay } from 'node:timers/promises'

const exec = promisify(execFile)
const read = async path => JSON.parse(await readFile(path, 'utf8'))
const hash = bytes => createHash('sha256').update(bytes).digest('hex')
async function fileHash(path) {
  const digest = createHash('sha256')
  for await (const bytes of createReadStream(path)) digest.update(bytes)
  return digest.digest('hex')
}
const [runtimePath, expectedBuild, packageDirectory, mode, report] = process.argv.slice(2)
assert.ok(['preview', 'recovery', 'production'].includes(mode))
const root = await realpath(runtimePath), work = dirname(root)
await access(join(work,'OWNED_BY_WEB_UPDATE_QUALIFICATION'))
const candidate = await read(join(packageDirectory,'release.json'))
const base = join(work, 'workspace'), home = join(work, 'home')
const windows = process.platform === 'win32'
await mkdir(home)
await mkdir(base)
const temp = windows ? join(work, 'tmp') : '/tmp'
if (windows) await mkdir(temp)
const ports = await import('node:net')
async function port() {
  const server = ports.createServer()
  await new Promise((ready, fail) => server.once('error',fail).listen(0,'127.0.0.1',ready))
  const number = String(server.address().port)
  await new Promise(ready => server.close(ready))
  return number
}
const env = {
  HOME: home, USERPROFILE: home, TMPDIR: temp, TMP: temp, TEMP: temp,
  PATH: windows ? join(process.env.SystemRoot,'System32') : '/usr/bin:/bin:/usr/sbin:/sbin',
  ...(windows ? {SystemRoot:process.env.SystemRoot} : {}),
  LOCALAPPDATA: join(home,'AppData/Local'), APPDATA: join(home,'AppData/Roaming'),
  XDG_CONFIG_HOME: join(home, 'config'), XDG_DATA_HOME: join(home, 'data'),
  XDG_STATE_HOME: join(home, 'state'), XDG_CACHE_HOME: join(home, 'cache'),
  AIXAND_LOCAL_HOME: base, AIXAND_SKIP_PATH_REGISTRATION: '1',
  AIXAND_LOCAL_PORT: await port(), AIXAND_LOCAL_CARRIER_PORT: await port(),
  AIXAND_SHARED_PRODUCT_PREFIX: join(work, 'external-products'),
}
for (const key of Object.keys(process.env)) {
  if (/^(AIXAND_|UNDERCURRENT_|RUNNER_|CARRIER_|(AGENT|CONVERSATION|MCP|PROMPT|SKILL)_MANAGER_|XDG_)/.test(key)
      || ['NODE_OPTIONS','NODE_PATH','PYTHONHOME','PYTHONPATH','VIRTUAL_ENV'].includes(key)) delete process.env[key]
}
Object.assign(process.env, env)
const load = file => import(pathToFileURL(join(root, file)))
const manifest = await read(join(root, 'manifest.json'))
assert.equal(manifest.installation.role, 'desktop')
const version = manifest.version
assert.equal(version, '0.1.0-alpha.6')
assert.equal(manifest.releaseSequence, 6)
assert.equal(manifest.build, expectedBuild)
const runtime = await load('runtime.mjs')
const updates = await load('updates.mjs')
const components = await load('component-updates.mjs')
const products = await load('products.mjs')
const launcher = await load('component-launcher.mjs')
const planInstaller = await load('installation-plan.mjs')
const config = () => runtime.configuration(root, env)
const trustPath = join(root, 'update-config.json')
const trust = await read(trustPath)
assert.equal(trust.enabled, true)
assert.equal(trust.origin, 'https://downloads.aixand.org')
const artifact = resolve(packageDirectory, candidate.file)
assert.equal(await fileHash(artifact), candidate.sha256)
const target = products.productCatalog(root).target
assert.equal(candidate.target, target)
const python = join(root, windows ? 'python/python.exe' : 'python/bin/python3')
const extracted = join(work,'asset-verification')
const checked = await exec(python, [join(root,'scripts/release/artifacts.py'),'verify','--artifact',artifact,
  '--component','web','--target',target,'--sha256',candidate.sha256,'--extract',extracted],
  {env,timeout:120000,maxBuffer:8*1024*1024,windowsHide:true})
const metadata = JSON.parse(checked.stdout)
assert.equal(metadata.release, candidate.release)
assert.equal(metadata.inputs.runtime, manifest.build)
assert.equal(components.componentDigest(metadata), candidate.manifestSha256)
const endpoint = trust.origin + '/aixand-suite-components/desktop/' + target + '/latest.json'
let transport
if (mode !== 'production') {
  const { privateKey, publicKey } = generateKeyPairSync('ed25519')
  const keyId = hash(publicKey.export({ type: 'spki', format: 'der' })).slice(0, 16)
  const now=Date.now()
  const date=new Date(now).toISOString()
  const offer={ version: metadata.version, release: metadata.release, target, kind:metadata.kind,
    activation: metadata.activation, requires: metadata.requires, inputs: metadata.inputs,
    artifact:{ url: trust.origin+'/aixand-suite-components/web/'+candidate.version+'/'+candidate.release+'-'+candidate.sha256+'.tar.gz',
      size:candidate.size,sha256:candidate.sha256,manifestSha256:candidate.manifestSha256 }, licenses:[] }
  const payload=JSON.stringify({schema:2,product:'aixand-suite-components',role:'desktop',target,sequence:now,
    issuedAt:date,publishedAt:date,expiresAt:new Date(now+86400000).toISOString(),components:{web:offer}})
  const envelope={schema:1,keyId,payload,signature:sign(null,Buffer.from(payload),privateKey).toString('base64')}
  await updates.atomicJson(trustPath, { ...trust, keys: { ...trust.keys, [keyId]: publicKey.export({ type: 'spki', format: 'pem' }) } })
  transport = async url => {
    if (url === endpoint) return new Response(JSON.stringify(envelope))
    assert.equal(url, offer.artifact.url)
    return new Response(createReadStream(artifact))
  }
}
let cookie, csrf, recoveryOperation, active = false
const origin = new URL(config().address).origin
async function request(route, body) {
  const response = await fetch(origin + route, {
    method: body ? 'POST' : 'GET',
    headers: { Origin: origin, ...(cookie ? { Cookie: cookie } : {}), ...(csrf ? { 'X-CSRF-Token': csrf } : {}),
      ...(body ? { 'Content-Type': 'application/json' } : {}) },
    ...(body ? { body: JSON.stringify(body) } : {}), signal: AbortSignal.timeout(45000),
  })
  assert.ok(response.ok, route + ' ' + response.status + ' ' + await response.clone().text())
  if (response.headers.has('set-cookie')) cookie = response.headers.get('set-cookie').split(';')[0]
  return response
}
const api = async (name, body) => (await request('/api/' + name, body)).json()
const served = async route => Buffer.from(await (await request(route)).arrayBuffer())
const marker = join(base, 'web-upgrade-fixture.txt')
const expectedPage = await readFile(join(extracted,'index.html'))
const asset = /src="(\/?assets\/[^"]+\.js)"/.exec(expectedPage.toString())[1].replace(/^\//, '')
const expectedScript = await readFile(join(extracted,asset))
const dependencies = { lifecycle: runtime, ...(transport ? { fetch: transport } : {}) }

try {
  await planInstaller.saveInstallationPlan(root, env, base, 'isolated')
  const catalog = products.productCatalog(root)
  await products.installProducts(root, env, base, { acceptedLicenses: catalog.assemblies.flatMap(row => row.licenses).map(row => row.sha256) })
  await writeFile(marker, 'retained across the Web-only update')
  await updates.updateSettings(config(), { daily: false })
  await components.saveComponentState(config(), { ...components.componentState(config()), daily: false })
  active = true
  await runtime.start(config())
  const password = 'Disposable Web upgrade password 5491!'
  await api('auth/setup', { password, confirmation: password })
  csrf = (await api('auth/session')).csrfToken
  const before = (await api('updates')).inventory
  const beforeProducts = (await api('updates/products')).inventory
  await api('updates/application')
  const appPage = await served('/')
  assert.notEqual(hash(appPage), hash(expectedPage), 'The baseline needs a different Web distribution')
  const beforeSelection = await updates.componentSelectionSnapshot(base)

  await components.componentUpdateAction(config(), 'check', {}, dependencies)
  const status = await api('updates')
  assert.deepEqual(Object.keys(status.candidates), ['web'])
  assert.equal(status.candidates.web.version, candidate.version)
  assert.equal(status.candidates.web.release, candidate.release)
  assert.equal(status.candidates.web.artifact.sha256, candidate.sha256)
  await components.componentUpdateAction(config(), 'download', { components: ['web'] }, dependencies)
  const plan = await api('updates', { action: 'plan', components: ['web'] })
  assert.ok(plan.ready && plan.restartRequired)
  assert.deepEqual(Object.keys(plan.candidates), ['web'])
  assert.deepEqual(plan.blockers, [])
  assert.deepEqual(plan.unsupported, [])
  const consent = { confirmed: true, revision: plan.revision, restartConsent: true, acceptedLicenses: plan.licenses.map(row => row.sha256) }
  const operation = mode === 'recovery'
    ? await components.componentUpdateAction(config(), 'install', consent, {
      ...dependencies, launchWorker: input => launcher.launchComponentWorker({ ...input,
        worker: fileURLToPath(new URL('./web-recovery-worker.mjs', import.meta.url)) }),
    })
    : await api('updates', { action: 'install', ...consent })
  assert.equal(operation.started, true)
  const end = Date.now() + 25 * 60_000
  while (!['completed', 'failed'].includes(components.componentState(config()).phase) && Date.now() < end) await delay(250)
  const state = components.componentState(config())
  if (mode === 'recovery') {
    assert.equal(state.phase, 'failed')
    assert.equal(state.error, 'Qualification interrupted activation before runtime startup')
    assert.ok(state.recovery.stopAttempted && state.recovery.commitAttempted && !state.recoveryRequired)
    assert.deepEqual(await updates.componentSelectionSnapshot(base), beforeSelection)
    assert.equal(hash(await served('/')), hash(appPage))
    recoveryOperation = state.operation
  } else {
    assert.equal(state.phase, 'completed', state.error)
    assert.equal(hash(await served('/')), hash(expectedPage))
    assert.equal(hash(await served('/' + asset)), hash(expectedScript))
  }
  await api('auth/session')
  const after = (await api('updates')).inventory
  assert.equal(after.components.web.release, mode === 'recovery' ? before.components.web.release : candidate.release)
  for (const [id, item] of Object.entries(before.components)) if (id !== 'web') assert.deepEqual(after.components[id], item)
  assert.deepEqual((await api('updates/products')).inventory, beforeProducts)
  assert.deepEqual(await read(join(root, 'manifest.json')), manifest)
  assert.equal(await readFile(marker, 'utf8'), 'retained across the Web-only update')
  await writeFile(report, JSON.stringify({ passed: true, role: 'desktop', target: candidate.target, mode,
    appVersion: version, build: manifest.build, previousWeb: before.components.web.version, candidate: candidate.version,
    release: candidate.release, archiveSha256: candidate.sha256, installedWeb: after.components.web.version,
    checks: ['signed feed', 'verified archive and Web-only plan', 'external component worker',
      mode === 'recovery' ? 'previous selection and served assets restored' : 'updated HTML and JavaScript served',
      'Server and product releases retained', 'workspace data and sign-in retained'] }, null, 2) + '\n')
  console.log('Verified', version, mode, 'on the packaged Suite runtime.')
} finally {
  if (recoveryOperation) {
    const journal = join(base, 'updates/activation.json')
    const reservation = await read(journal)
    assert.equal(reservation.operation, recoveryOperation)
    assert.equal(reservation.kind, 'component')
    assert.ok(Number.isInteger(reservation.workerPid) && reservation.workerPid > 0)
    const end = Date.now() + 30_000
    for (;;) {
      try { process.kill(reservation.workerPid, 0) }
      catch (error) { if (error.code !== 'ESRCH') throw error; break }
      assert.ok(Date.now() < end, 'The fixture worker did not exit')
      await delay(200)
    }
    // The failure journal is part of the proof. Archive it before stopping this owned fixture.
    await rename(journal, join(work, 'recovery-reservation.json'))
  }
  if (active) await runtime.stop(config())
  if (mode !== 'production') await updates.atomicJson(trustPath, trust)
}
