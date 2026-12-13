// Isolated Suite Server, Conductor, Carrier and managed offline provider.
import { spawn, spawnSync, execFileSync } from 'node:child_process'
import { access, mkdir, mkdtemp, readdir, readFile, writeFile, rm } from 'node:fs/promises'
import { createRequire } from 'node:module'
import { tmpdir } from 'node:os'
import { resolve, dirname, delimiter } from 'node:path'
import { fileURLToPath } from 'node:url'
import { createServer } from 'node:net'
import { chromium, expect } from '@playwright/test'
import { buildTestServer, testAuthEnvironment, authenticateTestPage, testSessionToken } from './isolated-test-server.mjs'

const web = resolve(dirname(fileURLToPath(import.meta.url)), '..')
const server = resolve(web, '../server')
const apiOnly = process.argv.includes('--api-only')
let python = process.env.AGENTS_TEST_PYTHON ?? resolve(web, '../../workflow/ir/.venv/bin/python')
const binaries = process.env.UNDERCURRENT_BIN_DIR ?? resolve(web, '../../../undercurrent/target/debug')
const conductor = resolve(process.env.AIXAND_TEST_CONDUCTOR_ROOT ?? resolve(web, '../../../conductor'))
const conversationCli = resolve(conductor, 'packages/orchestration/conversation/dist/cli.js')
const supervisionCli = resolve(conductor, 'packages/orchestration/supervision/dist/cli.js')
for (const cli of [conversationCli, supervisionCli]) {
  await access(cli).catch(() => { throw new Error(`Build Conductor before running the supervision fixture. Missing ${cli}`) })
}
const WebSocket = createRequire(resolve(server, 'package.json'))('ws')
const work = await mkdtemp(resolve(tmpdir(), 'aixand-command-'))
const env = { ...process.env, ...testAuthEnvironment(),
  PATH: [dirname(python), binaries, process.env.PATH].join(delimiter),
  PYTHONPATH: [resolve(web, '../../mcps/orchestration/src'), resolve(web, '../../services/connect'), resolve(web, '../../../manager-suites/agent-manager'),
    resolve(web, '../../../undercurrent/python/src'),
    ...['mcp-manager', 'server-manager', 'prompt-manager', 'skill-manager', 'resource-sources']
      .map(name => resolve(web, '../../../manager-suites', name, 'src'))].join(delimiter),
  PYTHONDONTWRITEBYTECODE: '1',
  UNDERCURRENT_PYTHON_BRIDGE: resolve(binaries, 'uc-python-bridge'), AGENTS_PYTHON: python,
  AGENTS_STATE_DIR: resolve(work, 'chats'), AGENTS_SCRATCH_DIR: resolve(work, 'scratch'), AGENTS_CWD: work,
  AGENTS_WORKSPACE_TOOLS: '1', TERMINAL_CWD: work,
  CARRIER_AUTO_PROVISION: '0', CARRIER_DATABASE: resolve(work, 'carrier.db'), SUITE_WORKFLOW_SOCKET: '',
  CARRIER_STATE_DIR: resolve(work, 'carrier'), CARRIER_STATE_DATABASE: resolve(work, 'carrier/suite.db'),
  WORKFLOW_RUNNER_HOME: resolve(work, 'unused-runner'), CARRIER_USER_CREDENTIALS: resolve(work, 'carrier-user.json'),
  CARRIER_MAILBOXES_FILE: '', CARRIER_AGENT_CONFIG: '',
  SUITE_CONDUCTOR_CLI: conversationCli, SUITE_CONDUCTOR_CHAT_ROUTE: '0',
  CONDUCTOR_STATE_DIR: resolve(work, 'conductor'),
  SUITE_SUPERVISION_LEGACY_DATABASE: '', SUITE_CONDUCTOR_DEFINITIONS_HOME: '', SUITE_CONDUCTOR_IR_CLI: '',
}
const evidenceDirectory = resolve(work, 'provider-evidence')
const children = [], logs = []
let browser, backend, failed = false
function start(command, args, cwd, extra = {}) {
  const child = spawn(command, args, { cwd, env: { ...env, ...testAuthEnvironment(), ...extra }, detached: true, stdio: ['ignore', 'pipe', 'pipe'] })
  let output = ''
  for (const stream of [child.stdout, child.stderr]) stream.on('data', chunk => { output = (output + chunk).slice(-10000) })
  children.push(child); logs.push(() => output)
  return child
}
async function stop(child) {
  if (!child || child.exitCode !== null || child.signalCode !== null) return
  const done = new Promise(finish => child.once('exit', finish))
  child.kill('SIGTERM')
  const timer = setTimeout(() => { try { process.kill(-child.pid, 'SIGKILL') } catch {} }, 12000)
  await done; clearTimeout(timer)
}
async function port() {
  const socket = createServer()
  await new Promise(ready => socket.listen(0, '127.0.0.1', ready))
  const value = socket.address().port
  await new Promise(closed => socket.close(closed))
  return value
}
async function ready(url) {
  await expect.poll(async () => { try { return (await fetch(url)).ok } catch { return false } }, { timeout: 20000 }).toBe(true)
}
function request(apiOrigin, origin, op, args = {}) {
  return new Promise((done, reject) => {
    const endpoint = new URL('/api/agents/ws', apiOrigin)
    endpoint.protocol = 'ws:'
    const socket = new WebSocket(endpoint, { origin, headers: { Cookie: `aixand-dev-session=${testSessionToken()}` } })
    const id = crypto.randomUUID()
    const timer = setTimeout(() => { socket.close(); reject(new Error('Command test request timed out')) }, 30000)
    socket.onerror = event => { clearTimeout(timer); reject(event.error ?? new Error('Command test connection failed')) }
    socket.onclose = event => { clearTimeout(timer); reject(new Error(`Command test connection closed (${event.code}) ${event.reason}`)) }
    socket.onmessage = ({ data }) => {
      const message = JSON.parse(data)
      if (message.type === 'ready') socket.send(JSON.stringify({ id, op, args }))
      if (message.id === id) {
        clearTimeout(timer); socket.close()
        message.type === 'error' ? reject(new Error(message.message)) : done(message.result)
      }
    }
  })
}
async function providerCalls() {
  const files = await readdir(evidenceDirectory)
  const threads = await Promise.all(files.filter(file => file.endsWith('.json')).map(async file =>
    JSON.parse(await readFile(resolve(evidenceDirectory, file), 'utf8'))))
  return threads.flatMap(thread => thread.mcpCalls ?? [])
}
try {
  // Captured Suite tools use Python's isolated mode, which ignores PYTHONPATH.
  python = execFileSync(python, ['-c', `
import os, sys, venv
from pathlib import Path
root = Path(sys.argv[1]) / 'fixture-python'
venv.EnvBuilder(with_pip=False, symlinks=True).create(root)
site = next(root.glob('lib/python*/site-packages'))
site.joinpath('offline-suite.pth').write_text('\\n'.join(path for path in sys.path if os.path.isabs(path)) + '\\n')
print(root / 'bin/python')
`, work], { env, encoding: 'utf8' }).trim()
  env.AGENTS_PYTHON = python
  env.PATH = [dirname(python), env.PATH].join(delimiter)
  const fixture = JSON.parse(execFileSync(python, [resolve(server, 'agent-bridge/tests/fixture.py'), work], { env, encoding: 'utf8' }))
  Object.assign(env, fixture.environment)
  const provider = await readFile(resolve(server, 'agent-bridge/tests/app_server_provider.py'), 'utf8')
  await writeFile(resolve(work, 'offline-provider'), provider.replace('#!/usr/bin/env python3', `#!${python}`), { mode: 0o700 })
  await mkdir(evidenceDirectory)
  await writeFile(resolve(work, 'offline-provider-evidence.json'), JSON.stringify({ directory: evidenceDirectory }))
  const carrierPort = await port()
  env.CARRIER_URL = `http://127.0.0.1:${carrierPort}`
  start(python, [resolve(server, 'agent-bridge/tests/chat_carrier.py'), env.CARRIER_DATABASE, String(carrierPort)], work)
  await ready(`${env.CARRIER_URL}/openapi.json`)
  const apiPort = await port(), webPort = await port()
  const origin = `http://127.0.0.1:${webPort}`
  start(resolve(binaries, 'uc-daemon'), [], work)
  await expect.poll(() => spawnSync(resolve(binaries, 'uc'), ['daemon', 'status'], { env, timeout: 2000 }).status, { timeout: 20000 }).toBe(0)
  const main = buildTestServer(server, work)
  const launch = () => start(process.execPath, [main], server, { HOST: '127.0.0.1', PORT: String(apiPort), CORS_ORIGINS: origin })
  backend = launch()
  await ready(`http://127.0.0.1:${apiPort}/api/health`)
  const apiOrigin = 'http://127.0.0.1:' + apiPort
  const call = (op, args) => request(apiOrigin, origin, op, args)
  await expect.poll(async () => (await call('command-capabilities')).watchKinds).toContain('delegation')

  let page
  const errors = []
  if (!apiOnly) {
    start(process.execPath, ['scripts/test-vite-live.mjs', '--host', '127.0.0.1', '--port', String(webPort), '--strictPort'], web,
      { AIXAND_SERVER_URL: apiOrigin })
    await ready(origin)
    browser = await chromium.launch({ env })
    page = await browser.newPage({ viewport: { width: 1440, height: 1000 } })
    page.on('pageerror', error => errors.push(error.message))
    await authenticateTestPage(page, origin)
  }

  async function runScenario({ scenario, projectName, path, evaluations, followUps, progress }) {
    const project = await call('project-create', { name: projectName, path })
    const target = await call('chat-create', { key: crypto.randomUUID(), profile: 'work', mode: 'work', projectId: project.id })
    const controller = await call('chat-create', {
      key: crypto.randomUUID(), profile: 'work', mode: 'work', projectId: project.id, suiteTools: true,
    })
    const prompt = 'supervise ' + scenario + ' [' + target.title + '](#/chat/' + target.id + ') '
    if (page) {
      await page.goto(origin + '/#/chat/' + controller.id)
      const instructions = page.getByRole('textbox', { name: 'Instructions', exact: true })
      await instructions.fill('supervise ' + scenario + ' @chat:')
      await page.getByRole('listbox', { name: 'Chat suggestions', exact: true }).getByRole('option')
        .filter({ hasText: target.id.slice(0, 8) }).click()
      await expect(instructions).toHaveValue(prompt)
      await page.getByRole('button', { name: 'Send message', exact: true }).click()
      await expect(page.getByRole('button', { name: 'Supervising: open supervision' })).toBeVisible({ timeout: 25000 })
    } else {
      await call('chat-send', { key: crypto.randomUUID(), chatId: controller.id, text: prompt })
    }
    const byController = async () => (await call('command-list')).monitors
      .find(row => row.conversationChatId === controller.id)
    await expect.poll(byController, { timeout: 25000 }).toBeTruthy()
    const { id } = await byController()
    const detail = () => call('command-get', { monitorId: id })
    await expect.poll(async () => {
      const { monitor } = await detail()
      if (monitor.state === 'needs_input') throw new Error(monitor.error || monitor.progress)
      return monitor.state === 'waiting' && !monitor.currentRunId && JSON.parse(monitor.memory || '{}').stage === 'finish'
    }, { timeout: 55000 }).toBe(true)

    // Restart Suite after the supervisor checkpoints to wait for the final result.
    await page?.goto('about:blank')
    await stop(backend)
    backend = launch()
    await ready(apiOrigin + '/api/health')
    await expect.poll(async () => {
      const { monitor } = await detail()
      if (monitor.state === 'needs_input') throw new Error(monitor.error || monitor.progress)
      return monitor.state
    }, { timeout: 35000 }).toBe('completed')
    const finished = await detail()
    expect(finished.monitor).toMatchObject({ id, conversationChatId: controller.id, evaluations })
    expect(finished.monitor.progress).toContain(progress)
    expect(finished.activity.filter(entry => entry.kind === 'evaluation_finished')).toHaveLength(evaluations)
    expect(finished.observations.filter(item => item.kind === 'delegated_report')).toHaveLength(1)
    expect(finished.observations.filter(item => item.kind === 'chat' && item.targetId === target.id)).toHaveLength(followUps)
    expect(finished.monitor.evidence).toHaveLength(followUps + 1)
    const calls = (await providerCalls()).filter(item => item.arguments.monitorId === id)
    expect(calls.filter(item => item.name === 'checkpoint_monitor')).toHaveLength(evaluations)
    expect(calls.filter(item => item.name === 'delegate_monitor_task')).toHaveLength(1)
    expect(calls.filter(item => item.name === 'follow_up_monitor').map(item => item.arguments.chatId))
      .toEqual(Array(followUps).fill(target.id))

    if (page) {
      await page.goto(origin + '/#/command/monitors/' + id)
      await expect(page).toHaveURL(new RegExp('/chat/' + controller.id + '/supervision/' + id + '$'))
      await page.keyboard.press('Escape')
      await expect(page.getByRole('button', { name: 'Completed: open supervision' })).toBeVisible()
      await expect(page.getByRole('article', { name: 'Supervision update', exact: true }).last()).toContainText(progress)
      await expect(page.getByRole('article', { name: 'Your message', exact: true }).first()).toContainText('supervise ' + scenario)
      await expect(page.getByRole('log', { name: 'Conversation messages' })).not.toContainText('Evaluate the saved mandate during this turn')
      expect(errors).toEqual([])
    }
  }

  await runScenario({ scenario: 'checkout', projectName: 'Command test project', path: work,
    evaluations: 3, followUps: 1, progress: 'Checkout requirements verified.' })
  const architecture = resolve(work, 'architecture')
  await mkdir(architecture)
  await runScenario({ scenario: 'architecture', projectName: 'Undercurrent', path: architecture,
    evaluations: 4, followUps: 2, progress: 'Architecture brief: transport and policy have separate owners.' })
  const calls = await providerCalls()
  expect(calls.filter(item => item.name === 'create_monitor')).toHaveLength(2)
  expect(calls.filter(item => ['read_chat', 'get_chat_status', 'get_chat_message_status', 'inspect_conversation',
    'inspect_execution_operation', 'get_delegated_task'].includes(item.name))).toHaveLength(0)
  console.log('Checkout and architecture supervision passed through Suite, Conductor, Carrier and the offline provider.' +
    (apiOnly ? '' : ' Browser navigation and supervision updates passed.'))
} catch (error) {
  failed = true
  console.error(error)
  for (const log of logs) console.error(log())
  console.error(`Isolated artifacts retained at ${work}`)
} finally {
  await browser?.close()
  spawnSync(resolve(binaries, 'uc'), ['stop', '--all', '--force'], { env, timeout: 10000, stdio: 'ignore' })
  spawnSync(resolve(binaries, 'uc'), ['daemon', 'stop'], { env, timeout: 10000, stdio: 'ignore' })
  for (const child of [...children].reverse()) await stop(child)
  // Only the daemon and sessions under this private test runtime are stopped.
  if (!failed) await rm(work, { recursive: true, force: true })
}
if (failed) process.exitCode = 1
