// Test the actual Server installer and its installed runtime with disposable state.
import assert from 'node:assert/strict'
import { execFile } from 'node:child_process'
import { mkdtemp, mkdir, readFile, rm } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join, resolve } from 'node:path'
import { promisify } from 'node:util'

assert.equal(process.platform, 'win32')
assert.equal(process.arch, 'x64')
const [installer, release] = process.argv.slice(2)
assert.match(release, /^[a-f0-9]{64}$/u)

const root = await mkdtemp(join(tmpdir(), 'ax-server-proof-'))
const home = join(root, 'home')
const app = join(root, 'app')
const env = {
  ...process.env, HOME: home, USERPROFILE: home, LOCALAPPDATA: join(home, 'local'),
  APPDATA: join(home, 'roaming'), AIXAND_LOCAL_HOME: join(root, 'state'),
  AIXAND_SHARED_PRODUCT_PREFIX: join(root, 'products'), AIXAND_SKIP_PATH_REGISTRATION: '1',
}
for (const name of ['AGENT_MANAGER_HOME', 'AGENT_MANAGER_CONFIG', 'UNDERCURRENT_HOME',
  'AIXAND_SETUP_USER_ENV', 'AIXAND_SUITE_INSTANCE_ID', 'PYTHONHOME', 'PYTHONPATH', 'VIRTUAL_ENV']) {
  delete env[name]
}
const run = promisify(execFile)
const options = { cwd: root, env, windowsHide: true, timeout: 30 * 60_000, maxBuffer: 8 * 1024 * 1024 }
try {
  await mkdir(home)
  await run(resolve(installer), ['install', '--directory', app, '--configure-later',
    '--installation-mode', 'isolated', '--yes'], options)
  const marker = JSON.parse(await readFile(join(app, 'server-installation.json'), 'utf8'))
  assert.equal(marker.application, 'org.aixand.server')
  assert.equal(marker.directory, app)

  const { stdout } = await run(process.execPath, [
    join(import.meta.dirname, 'verify-server.mjs'), join(app, 'runtime'), release,
  ], options)
  const proof = JSON.parse(stdout)
  assert.deepEqual(proof.conductor, { release, managedChatRoute: true, chatTestsPassed: 4 })
  console.log(JSON.stringify({ ...proof, installerTested: true }))
} catch (error) {
  if (error.stdout) console.error(error.stdout)
  if (error.stderr) console.error(error.stderr)
  throw error
} finally {
  await rm(root, { recursive: true, force: true, maxRetries: 10, retryDelay: 500 })
}
