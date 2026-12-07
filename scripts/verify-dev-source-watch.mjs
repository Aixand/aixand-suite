// Linux smoke test using disposable Suite state and an offline provider.
import assert from 'node:assert/strict'
import { execFile, spawn } from 'node:child_process'
import { randomUUID } from 'node:crypto'
import { copyFileSync, existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, statSync, symlinkSync, writeFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { createServer } from 'node:net'
import { tmpdir } from 'node:os'
import { delimiter, dirname, join, resolve } from 'node:path'
import { setTimeout as delay } from 'node:timers/promises'
import { fileURLToPath } from 'node:url'
import { promisify } from 'node:util'

const run = promisify(execFile)
const suite = resolve(dirname(fileURLToPath(import.meta.url)), '..')
const managers = resolve(suite, '../manager-suites')
const args = process.argv.slice(2)
const bootstrap = args.length === 1 && args[0] === '--bootstrap'
assert.ok(!args.length || bootstrap, 'Usage: node scripts/verify-dev-source-watch.mjs [--bootstrap]')
const activeProfile = join(suite, '.aixand/dev/sources.json')
const nativeBuild = existsSync(activeProfile) ? JSON.parse(readFileSync(activeProfile)).nativeBuild : null
const binaries = resolve(process.env.AIXAND_UNDERCURRENT_BIN_DIR || nativeBuild?.undercurrent ||
  (existsSync(join(suite, 'build/dev-undercurrent/debug/uc')) ? join(suite, 'build/dev-undercurrent/debug') : resolve(suite, '../undercurrent/target/debug')))
let runner = resolve(process.env.AIXAND_RUNNER_BIN || nativeBuild?.runner || join(suite, 'build/dev-runner/debug/runner'))
assert.equal(process.platform, 'linux')
if (!bootstrap)
  for (const path of [join(binaries, 'uc'), runner, join(suite, 'apps/server/node_modules'), join(suite, 'apps/web/node_modules')])
    assert.ok(existsSync(path), `Missing ${path}. Run ./dev.sh develop --full-stack or pass --bootstrap.`)

mkdirSync(join(suite, 'build'), { recursive: true })
const temp = mkdtempSync(join(suite, 'build/source-watch-'))
const checkout = join(temp, 'suite')
const state = mkdtempSync(join(tmpdir(), 'suite-watch-'))
const receipts = join(checkout, '.aixand/dev')
const json = path => JSON.parse(readFileSync(path, 'utf8'))
const writeJson = (path, value) => writeFileSync(path, JSON.stringify(value))
let child, closed, output = '', daemonHome, env

async function copyCheckout(source, target, paths) {
  const { stdout } = await run('git', ['ls-files', '-z', '--cached', '--others', '--exclude-standard', '--', ...paths],
    { cwd: source, maxBuffer: 4 * 1024 * 1024 })
  for (const file of new Set(stdout.split('\0').filter(Boolean))) {
    const from = join(source, file)
    if (!existsSync(from)) continue
    const to = join(target, file)
    mkdirSync(dirname(to), { recursive: true })
    copyFileSync(from, to)
  }
}

async function ports() {
  const servers = Array.from({ length: 4 }, () => createServer())
  try {
    await Promise.all(servers.map(server => new Promise((ready, reject) =>
      server.once('error', reject).listen(0, '127.0.0.1', ready))))
    return servers.map(server => server.address().port)
  } finally {
    for (const server of servers) server.close()
  }
}

async function until(probe, description, timeout = 90_000) {
  const deadline = Date.now() + timeout
  do {
    const result = await probe()
    if (result) return result
    if (child && (child.exitCode !== null || child.signalCode !== null)) break
    await delay(100)
  } while (Date.now() < deadline)
  throw new Error(`Timed out waiting for ${description}.\n${output}`)
}

async function chat(url, cwd) {
  const origin = new URL(url).origin
  const password = 'Disposable source check 42!'
  const setup = await fetch(url + '/api/auth/setup', {
    method: 'POST', headers: { origin, 'content-type': 'application/json' },
    body: JSON.stringify({ password, confirmation: password }),
  })
  assert.ok(setup.ok, await setup.text())
  const cookie = setup.headers.getSetCookie()[0].split(';')[0]
  const { WebSocket } = createRequire(join(checkout, 'apps/server/package.json'))('ws')
  const socket = new WebSocket(url.replace('http:', 'ws:') + '/api/agents/ws', { origin, headers: { cookie } })
  const requests = new Map()
  const ready = new Promise((resolveReady, reject) => {
    socket.once('error', reject)
    socket.on('message', raw => {
      const reply = JSON.parse(raw)
      if (reply.type === 'ready') resolveReady()
      const request = requests.get(reply.id)
      if (request) {
        requests.delete(reply.id)
        if (reply.type === 'error') request.reject(new Error(reply.message))
        else request.resolve(reply.result)
      }
    })
  })
  const command = (op, args) => new Promise((resolveReply, reject) => {
    const id = randomUUID()
    requests.set(id, { resolve: resolveReply, reject })
    socket.send(JSON.stringify({ id, op, args }))
  })
  let timer
  try {
    await Promise.race([new Promise((_, reject) => { timer = setTimeout(() => reject(new Error('Fixture chat timed out')), 25_000) }),
      (async () => {
        await ready
        const key = randomUUID()
        const created = await command('chat-create', { key, provider: 'codex', profile: 'work', mode: 'chat',
          backend: 'native-codex', model: 'fixture-fast', cwd, permissionMode: 'read-only', suiteTools: false })
        assert.equal(created.id ?? created.chat?.id, key)
        await command('chat-send', { key: randomUUID(), chatId: key, text: 'hello' })
        await until(async () => {
          const value = await command('chat-open', { chatId: key })
          assert.notEqual(value.status, 'failed', JSON.stringify(value))
          return value.status === 'completed' || (value.status === 'ready' && Boolean(value.turnId))
        }, 'the fixture chat turn', 24_000)
      })()])
  } finally {
    clearTimeout(timer)
    socket.terminate()
  }
}

try {
  await copyCheckout(suite, checkout, ['dev.sh', 'scripts', 'apps/server', 'apps/web',
    ...(bootstrap ? ['workflow', 'release'] : ['workflow/runner/python', 'workflow/ir/examples/real-agent']),
    'sdks/python', 'services/connect', 'mcps/orchestration'])
  const agentSource = join(temp, bootstrap ? 'manager-suites/agent-manager' : 'agent-manager')
  const baseEnv = Object.fromEntries(Object.entries(process.env).filter(([key]) =>
    !/^(AIXAND_|AGENTS?_|AGENT_MANAGER_|CONVERSATION_MANAGER_|UNDERCURRENT_|RUNNER_|WORKFLOW_|SUITE_|CARRIER_|VOX_|PYTHONPATH$|PYTHONHOME$|NODE_ENV$)/.test(key)))
  const settings = options => ({ cwd: checkout, env: env ?? baseEnv, timeout: 600_000, maxBuffer: 8 * 1024 * 1024, ...options })
  const dev = (...args) => run('bash', ['dev.sh', ...args], settings())
  if (bootstrap) {
    for (const [source, name] of [[managers, 'manager-suites'], [resolve(suite, '../carrier'), 'carrier'],
      [resolve(suite, '../undercurrent'), 'undercurrent-worktree']])
      await run('git', ['clone', '--quiet', '--shared', '--no-tags', source, join(temp, name)])
    const setup = ['develop', '--full-stack', '--source', `undercurrent=${join(temp, 'undercurrent-worktree')}`]
    console.log('Preparing the stack from fresh sibling checkouts.')
    await dev(...setup)
    const profilePath = join(receipts, 'sources.json')
    const prepared = json(profilePath)
    const { undercurrent, terminalBridge, workflowBridge } = prepared.nativeBuild
    runner = prepared.nativeBuild.runner
    const files = [...['uc', 'uc-daemon', 'uc-session-host', 'uc-python-bridge'].map(name => join(undercurrent, name)),
      runner, terminalBridge, workflowBridge, ...['server', 'web'].map(app => join(checkout, 'apps', app, 'node_modules/.aixand-develop'))]
    const times = () => files.map(path => statSync(path, { bigint: true }).mtimeNs)
    const previous = times()
    const dotenv = join(checkout, 'apps/server/.env')
    const custom = readFileSync(dotenv, 'utf8') + '\n# Keep this workspace setting.\n'
    writeFileSync(dotenv, custom)
    await dev(...setup)
    assert.deepEqual(json(profilePath), prepared)
    assert.deepEqual(times(), previous)
    assert.equal(readFileSync(dotenv, 'utf8'), custom)
    assert.ok(!existsSync(join(receipts, 'undercurrent.json')), 'Setup must not start a daemon.')
    console.log('Second setup reused the Python environment, npm dependencies, and all native binaries.')
  } else {
    await copyCheckout(managers, temp, ['agent-manager'])
    for (const app of ['server', 'web'])
      symlinkSync(join(suite, 'apps', app, 'node_modules'), join(checkout, 'apps', app, 'node_modules'), 'dir')
    Object.assign(baseEnv, { AIXAND_RUNNER_BIN: runner, AIXAND_UNDERCURRENT_BIN_DIR: binaries })
    await dev('prepare', '--source', `agent-manager=${agentSource}`, '--source', `carrier=${resolve(suite, '../carrier')}`,
      '--source', `undercurrent=${resolve(suite, '../undercurrent')}`, '--native-undercurrent')
  }
  const webPackage = join(checkout, 'apps/web/package.json')
  const web = json(webPackage)
  web.scripts.dev = 'vite --host 127.0.0.1'
  writeJson(webPackage, web)
  const { python } = json(join(receipts, 'sources.json'))
  const fixture = JSON.parse((await run(python, ['-B', join(checkout, 'apps/server/agent-bridge/tests/fixture.py'), state], settings())).stdout)
  const provider = join(state, 'offline-provider')
  writeFileSync(provider, readFileSync(join(checkout, 'apps/server/agent-bridge/tests/app_server_provider.py'), 'utf8')
    .replace('#!/usr/bin/env python3', '#!' + python))
  writeJson(join(state, 'offline-provider-evidence.json'), { directory: join(state, 'provider-evidence') })
  const [apiPort, webPort, carrierPort, productionPort] = await ports()
  const api = `http://127.0.0.1:${apiPort}`
  const carrier = `http://127.0.0.1:${carrierPort}`
  const template = join(state, 'sdk.json')
  writeJson(template, { python_paths: [state], applications: { probe: 'source_probe:run' },
    connection: { state_dir: join(state, 'workflow-effects') } })
  writeFileSync(join(checkout, 'apps/server/.env'), [
    `CORS_ORIGINS=${api}`, 'AIXAND_AUTH_DEV_HTTP=1', 'CARRIER_AUTO_PROVISION=0',
  ].join('\n'))
  env = { ...baseEnv, ...Object.fromEntries(Object.entries(fixture.environment).filter(([key, value]) =>
    value && !['HOME', 'USERPROFILE', 'UNDERCURRENT_HOME', 'TMPDIR', 'TMP', 'TEMP'].includes(key))),
    AGENTS_PYTHON: python, HOST: '127.0.0.1', PORT: String(apiPort), AIXAND_WEB_PORT: String(webPort),
    AIXAND_PRODUCTION_PORT: String(productionPort), WORKFLOW_SDK_CONFIG: template,
    AIXAND_AUTH_DATABASE: join(state, 'auth.db'), CARRIER_URL: carrier,
    CARRIER_STATE_DIR: join(state, 'carrier-state'), CARRIER_DATABASE: join(state, 'carrier.db') }
  const hold = join(state, 'hold-workflow')
  writeFileSync(join(state, 'source_probe.py'), `import asyncio
from pathlib import Path
from aixand import messaging
async def run(*, connection, arguments):
    if arguments.get("hold"):
        while Path(${JSON.stringify(hold)}).exists():
            await asyncio.sleep(0.1)
        return []
    runtime = await connection.runtime()
    assert isinstance(await runtime.list(), list)
    sender = await messaging.mailbox("suite-test/sender/one", connection=connection)
    receiver = await messaging.mailbox("suite-test/receiver/one", connection=connection)
    await sender.send("editable source delivery", to=receiver.address)
    result = await receiver.wait(timeout=5)
    return [message.content for message in result.messages]
`)
  const workflow = join(state, 'source-watch.json')
  writeJson(workflow, { ir_version: '0.1', name: 'source_watch', inputs: {},
    body: { kind: 'sequence', steps: [{ kind: 'operation', id: 'probe',
      operation: { id: 'aixand.application.run', version: '1.0.0' },
      inputs: { name: { kind: 'literal', value: 'probe' }, arguments: { kind: 'literal', value: {} } } }] },
    outputs: { proof: { type: { kind: 'json' }, value: { kind: 'ref', source: 'step', step: 'probe', output: 'result' } } } })
  const busy = join(state, 'busy-workflow.json')
  const busyWorkflow = json(workflow)
  busyWorkflow.body.steps[0].inputs.arguments.value = { hold: true }
  writeJson(busy, busyWorkflow)
  const { stdout: library } = await run(python, ['-IB', '-c', 'import sysconfig; print(sysconfig.get_config_var("LIBDIR"))'])
  const runnerEnv = { ...env, LD_LIBRARY_PATH: [library.trim(), env.LD_LIBRARY_PATH].filter(Boolean).join(delimiter) }
  const request = async (...args) => JSON.parse((await run(runner, ['--home', env.WORKFLOW_RUNNER_HOME, ...args],
    settings({ env: runnerEnv }))).stdout)

  child = spawn('bash', ['dev.sh', 'serve', '--watch-sources'], { cwd: checkout, env, stdio: ['ignore', 'pipe', 'pipe'] })
  closed = new Promise(resolveClose => {
    child.once('error', error => { output += error.message; resolveClose(1) })
    child.once('close', resolveClose)
  })
  for (const stream of [child.stdout, child.stderr])
    stream.on('data', chunk => { output = (output + chunk).slice(-48_000) })
  await until(() => output.includes('Watching source edits'), 'the source watcher')
  daemonHome = json(join(receipts, 'undercurrent.json')).home
  const original = json(join(receipts, 'agent-bridge.json')).pid
  const originalRunner = json(join(receipts, 'runner.json')).pid
  writeFileSync(hold, '')
  const { job: holding } = await request('submit', busy, '--key', 'hold-watch')
  await until(async () => (await request('inspect', holding.id)).state === 'running', 'a running workflow')
  const marker = join(state, 'edited-import')
  const edited = join(agentSource, 'agent_manager/__init__.py')
  writeFileSync(edited, readFileSync(edited, 'utf8') + `
import os as _watch_os
if _watch_os.environ.get("AIXAND_DEV_AGENT_RECEIPT"):
    from pathlib import Path as _WatchPath
    _WatchPath(${JSON.stringify(marker)}).write_text(str(_watch_os.getpid()))
`)
  await until(() => output.includes('Waiting for queued or running Runner jobs'), 'the pending reload')
  assert.equal(json(join(receipts, 'agent-bridge.json')).pid, original)
  assert.equal(json(join(receipts, 'runner.json')).pid, originalRunner)
  rmSync(hold)
  await until(() => output.includes('Reloaded agent-manager from source.'), 'the Agent Manager reload')
  const current = json(join(receipts, 'agent-bridge.json')).pid
  assert.notEqual(current, original)
  assert.notEqual(json(join(receipts, 'runner.json')).pid, originalRunner)
  assert.equal(readFileSync(marker, 'utf8'), String(current))

  await chat(api, state)
  const { job } = await request('submit', workflow, '--key', 'source-watch')
  const result = await until(async () => {
    const value = await request('inspect', job.id)
    assert.notEqual(value.state, 'failed', JSON.stringify(value.error))
    return value.state === 'completed' ? value.result : undefined
  }, 'Runner delivery', 30_000)
  assert.deepEqual(result.proof, ['editable source delivery'])
  child.kill('SIGINT')
  assert.equal(await Promise.race([closed, delay(10_000, 'timeout', { ref: false })]), 0)
  assert.ok((await fetch(api + '/api/health')).ok)
  console.log('Busy-work deferral, source edit, targeted restart, offline chat, Runner delivery, and Ctrl+C passed.')
} catch (error) {
  console.error(output)
  throw error
} finally {
  if (child?.exitCode === null && child?.signalCode === null) {
    child.kill('SIGINT')
    await Promise.race([closed, delay(10_000, undefined, { ref: false })])
  }
  const record = join(receipts, 'undercurrent.json')
  if (existsSync(record)) {
    daemonHome ??= json(record).home
    await run('bash', ['dev.sh', 'stop'], { cwd: checkout, env, timeout: 60_000 })
  }
  if (daemonHome) rmSync(daemonHome, { recursive: true, force: true })
  rmSync(state, { recursive: true, force: true })
  rmSync(temp, { recursive: true, force: true })
}
