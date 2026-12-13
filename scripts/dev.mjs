import { constants, existsSync, accessSync, readFileSync } from 'node:fs'
import { dirname, delimiter, isAbsolute, join, resolve } from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'
import { homedir } from 'node:os'
import { isDeepStrictEqual, parseEnv, promisify } from 'node:util'
import { execFile } from 'node:child_process'
import { createHash } from 'node:crypto'
import { connect } from 'node:net'
import { setTimeout as delay } from 'node:timers/promises'
import { checkSource, probeUndercurrent, readJson, readSources, reportSources, runningAgentBridge, sourceAgentReady, writeJson } from './dev-sources.mjs'
import { binaryIdentity, daemonStatus, ensureSourceDaemon, nativeUndercurrent, recordedDaemon, reportCarrier, reportDaemon,
  reportRunner, runnerSettings, stopSourceDaemon, verifyRunner } from './dev-native.mjs'

const execute = promisify(execFile)
const root = resolve(dirname(fileURLToPath(import.meta.url)), '..')
const serverDir = join(root, 'apps/server')
const irDir = join(root, 'workflow/ir')
const envFile = join(serverDir, '.env')
const productionEnvFile = join(serverDir, '.env.production')
const suiteGroup = 'aixand-suite'
const usage = `Usage: ./dev.sh prepare [--source COMPONENT[=PATH] ... | --local-sources] [--native-undercurrent]
       ./dev.sh doctor | develop | check | test [--component ID]
       ./dev.sh develop [--component ID] [--source COMPONENT[=PATH] ...]
       ./dev.sh develop --full-stack [--server-only] [--source COMPONENT[=PATH] ... | --local-sources]
       ./dev.sh doctor --sources
       ./dev.sh check --source agent-manager|carrier|undercurrent
       ./dev.sh build --release [--component ID]
       ./dev.sh package --component ID --stage PATH --target TARGET --output ARCHIVE [--runtime PATH]
       ./dev.sh package --product ID [PRODUCT OPTIONS]
       ./dev.sh verify --artifact PATH [--component ID]
       ./dev.sh install | reinstall | uninstall | plan | inspect | export-release [PRODUCT OPTIONS]
       ./dev.sh serve [--production | --server-only] [--dry-run]
       ./dev.sh serve [--server-only] --watch-sources
       ./dev.sh restart --component COMPONENT [--dry-run]
       ./dev.sh stop [--production] [--dry-run]

Uses a running Undercurrent daemon or starts the selected isolated source daemon.
Starts missing Suite services in detached uc sessions: aixand-carrier,
aixand-server, aixand-runner, aixand-web.
New sessions use the fixed server profile, which also sets their role to server.
Managed services join the aixand-suite group and launch with app=aixand-suite.
New sessions register continuous uc health checks; web checks its root page (/).
Healthy services already running outside uc are reused unless a source selection
requires its own process. Existing managed sessions with a changed source
environment are recreated. Use restart after editing an editable package.
--watch-sources reloads selected Agent Manager and Carrier source edits when
the managed workspace is idle. Ctrl+C ends the watcher.
--server-only prepares or starts the development backend and its runtimes.

--production starts the compiled backend and built frontend together on port 8753
without Vite. Build first with: node scripts/production.mjs build
It gracefully replaces this checkout's managed development backend and removes
its managed Vite session, reusing Carrier and Runner. Unmanaged backends must be
stopped separately. To switch back, stop aixand-server before ./dev.sh serve.
Production reads .env.production over .env. Use stop --production when its runtime
paths differ from development. Healthy production sessions are not rebuilt or restarted.

Services load apps/server/.env after launch; credentials stay out of uc state.
Exported non-secret configuration takes precedence; put credentials in .env.
Uses Suite’s workflow/runner build (target/debug/runner, then target/release/runner)
or runner on PATH. Override executables with AIXAND_RUNNER_BIN / AIXAND_CARRIER_BIN.
Runner uses WORKFLOW_SDK_CONFIG and WORKFLOW_CWD (defaults: the prepared real-agent
example and workflow/ir), WORKFLOW_RUNNER_HOME / RUNNER_HOME, and SUITE_WORKFLOW_SOCKET.
AIXAND_WEB_PORT defaults to 5173; AIXAND_SERVE_TIMEOUT defaults to 60 seconds.

--dry-run checks prerequisites and prints planned commands without starting them.
Agent/provider processes, MCP connections and Vox are managed by Suite on demand.
This command does not install dependencies, configure logins, or repair agent state.

stop shuts down an isolated source daemon and its processes. With a shared
daemon, it stops and cleans Suite services, labelled agents, and local workers,
including the configured local Carrier. Both commands support --dry-run.
`

function fail(message) { throw new Error(message) }
function fileEnv(path) { return existsSync(path) ? parseEnv(readFileSync(path, 'utf8')) : {} }
function absolute(value, base = serverDir) {
  if (value === '~' || value.startsWith('~/')) value = homedir() + value.slice(1)
  return isAbsolute(value) ? value : resolve(base, value)
}
function executable(value) {
  const candidates = isAbsolute(value) || value.includes('/') || value.includes('\\') ? [resolve(value)]
    : (process.env.PATH ?? '').split(delimiter).map(dir => resolve(dir, value))
  return candidates.find(path => {
    try { accessSync(path, constants.X_OK); return true } catch { return false }
  })
}
function port(value, name) {
  const number = Number(value)
  if (!Number.isInteger(number) || number < 1 || number > 65535) fail(`${name} must be a port between 1 and 65535.`)
  return number
}
function quote(value) { return `'${value.replaceAll("'", "'\\''")}'` }
function httpHealth(endpoint) {
  return { argument: `http:${endpoint}`, configuration: { kind: 'http_endpoint', endpoint } }
}
function commandHealth(program, args, env = {}) {
  // uc splits command rules on whitespace without interpreting shell quotes.
  // Encode the argv so configured executable/home paths remain literal, even
  // when they contain spaces. This probe inherits no service dotenv secrets.
  if (/\s/.test(process.execPath)) fail('Undercurrent command health checks require a Node executable path without whitespace.')
  const payload = Buffer.from(JSON.stringify([program, args, env])).toString('base64')
  const probe = `((p,a,e)=>require('node:child_process').execFileSync(p,a,{env:{...process.env,...e},timeout:1500,stdio:'ignore'}))(...JSON.parse(Buffer.from('${payload}','base64').toString()))`
  const command = { program: process.execPath, arguments: ['--eval', probe] }
  return { argument: `exit-command:${command.program} ${command.arguments.join(' ')}`, configuration: { kind: 'command', command } }
}
function credentialLike(key, value) {
  // Match Undercurrent's raw-environment boundary. Credential values belong in
  // the service's runtime .env, rather than the persisted uc launch recipe.
  const name = key.toLowerCase().replaceAll(/[^a-z0-9]/g, '')
  return ['accesstoken', 'apikey', 'authorization', 'clientsecret', 'credential', 'password', 'passwd', 'privatekey', 'secret', 'sessioncookie', 'token'].some(marker => name.includes(marker))
    || /^(bearer |basic |sk-|ghp_|AKIA)/i.test(value.trim()) || /-----BEGIN (RSA )?PRIVATE KEY-----/.test(value)
}
let selectedDaemon
function ucHint(command) {
  return selectedDaemon
    ? `UNDERCURRENT_HOME=${quote(selectedDaemon.home)} ${quote(selectedDaemon.cli)} ${command}`
    : `uc ${command}`
}

async function uc(args, timeoutSeconds = 5) {
  try {
    const env = { ...process.env, ...selectedDaemon?.env }
    if (selectedDaemon) delete env.UNDERCURRENT_CONFIG
    return (await execute(selectedDaemon?.cli ?? 'uc', ['--timeout', `${timeoutSeconds}s`, ...args],
      { env, timeout: (timeoutSeconds + 5) * 1000, maxBuffer: 1024 * 1024 })).stdout
  } catch (error) {
    fail(`uc ${args.slice(0, 2).join(' ')} failed. ${error.stderr?.trim() || 'The command could not complete; check uc daemon status.'}`)
  }
}
async function session(name) {
  const result = JSON.parse(await uc(['--json', 'ls', '--name', name, '--page-size', '1']))
  return result.items.find(row => row.name === name)
}
async function groupServices(services, dryRun) {
  const selected = []
  for (const service of services) {
    const current = dryRun ? service.current : await session(service.name)
    if (current || dryRun && !service.healthy) selected.push({ name: service.name, id: current?.id })
  }
  if (!selected.length) return

  const groups = JSON.parse(await uc(['--json', 'group', 'ls']))
  const existing = groups.find(group => group.name === suiteGroup)
  const group = existing
    ? JSON.parse(await uc(['--json', 'group', 'inspect', suiteGroup]))
    : { members: [] }
  if (group.deleting || group.pending_name)
    fail(`The uc group ${suiteGroup} has a pending operation. Inspect it with: uc group inspect ${suiteGroup}`)
  for (const service of selected) {
    if (group.members.some(member => member.name === service.name && member.session_id !== service.id && member.restorable))
      fail(`The uc group ${suiteGroup} has a saved shell named ${service.name}. Resolve that membership before grouping Suite services.`)
  }
  if (!existing) {
    console.log(`${dryRun ? 'Would create' : 'Creating'} uc group ${suiteGroup}.`)
    if (!dryRun) await uc(['group', 'create', suiteGroup, '--cwd', root])
  }
  for (const service of selected) {
    const stale = group.members.filter(member => member.name === service.name && member.session_id !== service.id)
    for (const member of stale) {
      console.log(`${dryRun ? 'Would remove' : 'Removing'} stale ${service.name} membership from ${suiteGroup}.`)
      if (!dryRun) await uc(['group', 'remove', suiteGroup, member.session_id])
    }
    if (group.members.some(member => member.session_id === service.id)) continue
    console.log(`${dryRun ? 'Would add' : 'Adding'} ${service.name} to uc group ${suiteGroup}.`)
    if (!dryRun) await uc(['group', 'add', suiteGroup, service.name])
  }
  if (!dryRun) console.log(`Open the service group with: ${ucHint(`group attach ${suiteGroup}`)}`)
}
async function httpReady(url, service) {
  try {
    const response = await fetch(url, { signal: AbortSignal.timeout(1500), redirect: 'error' })
    if (!response.ok) { await response.body?.cancel(); return false }
    if (!service) { await response.body?.cancel(); return true }
    const body = await response.json()
    return body.status === 'ok' && body.service === service
  } catch { return false }
}
function runnerRequest(socketPath, request) {
  return new Promise((resolveReply, rejectReply) => {
    const socket = connect(socketPath)
    let data = ''
    const finish = (value, error) => { socket.destroy(); error ? rejectReply(error) : resolveReply(value) }
    const unavailable = () => finish(undefined, new Error('Runner connection unavailable'))
    socket.setTimeout(1500, unavailable)
    socket.on('error', unavailable)
    socket.on('connect', () => socket.end(JSON.stringify(request) + '\n'))
    socket.on('data', chunk => {
      data += chunk
      if (data.length > 1024 * 1024) return unavailable()
      if (!data.includes('\n')) return
      try {
        const reply = JSON.parse(data.slice(0, data.indexOf('\n')))
        if (reply.ok === true) finish(reply.data)
        else unavailable()
      } catch { unavailable() }
    })
    socket.on('end', unavailable)
  })
}

async function runnerReady(socketPath) {
  try {
    const health = await runnerRequest(socketPath, { op: 'health' })
    if (health?.service !== 'runner') return false
    if (!health.capabilities?.workflow_graphs?.includes(2) || !health.capabilities?.chat_spawn_policy?.includes(1))
      return 'outdated'
    return true
  } catch {
    return false
  }
}

async function stopManagedSession(service) {
  let current = await session(service.name)
  if (!current) return
  const id = service.current.id
  if (current.id !== id) fail(`${service.name} changed while inspecting it. Run the command again.`)
  if (['running', 'starting'].includes(current.lifecycle.state)) {
    console.log(`Stopping ${service.name} gracefully…`)
    await uc(['stop', service.name, '--graceful'], 40)
  }
  const deadline = Date.now() + 40_000
  while (current && !['stopped', 'exited', 'failed'].includes(current.lifecycle.state)) {
    if (Date.now() >= deadline) fail(`${service.name} did not stop; its launch configuration was left intact.`)
    await delay(200)
    current = await session(service.name)
    if (current && current.id !== id) fail(`${service.name} changed while stopping it. Run the command again.`)
  }
  return current
}

async function removeManagedSession(service, dryRun) {
  if (dryRun) {
    console.log(`Would stop and clean ${service.name} before changing its launch configuration.`)
    return
  }
  const current = await stopManagedSession(service)
  if (!current) return
  const id = current.id
  await uc(['clean', service.name, '--yes'])
  const groups = JSON.parse(await uc(['--json', 'group', 'ls']))
  if (groups.some(group => group.name === suiteGroup)) {
    const group = JSON.parse(await uc(['--json', 'group', 'inspect', suiteGroup]))
    if (group.members.some(member => member.session_id === id && !member.restorable))
      await uc(['group', 'remove', suiteGroup, id])
  }
}

function serverMode(detail, productionUrl) {
  const config = detail.configuration
  const args = config.command?.arguments ?? []
  if (args.includes(join(serverDir, 'dist/production-main.js')) ||
    args.includes('start:prod') || config.labels?.['suite.mode'] === 'production') return 'production'
  if (config.health?.rules?.some(rule => rule.endpoint === `${productionUrl}/api/health`)) return 'production'
  return 'development'
}

function runnerBinary(config, profile) {
  if (config.AIXAND_RUNNER_BIN) return executable(config.AIXAND_RUNNER_BIN)
  if (profile?.nativeBuild) return executable(profile.nativeBuild.runner)
  const name = process.platform === 'win32' ? 'runner.exe' : 'runner'
  const candidates = [join(root, 'workflow/runner/target/debug', name), join(root, 'workflow/runner/target/release', name), name]
  if (profile) candidates.unshift(join(root, 'build/dev-runner/debug', name))
  return candidates.map(executable).find(Boolean)
}

function sourceBridges(profile, config) {
  if (!profile?.nativeBuild) return {}
  return Object.fromEntries([
    ['TERMINAL_BRIDGE_PATH', profile.nativeBuild.terminalBridge],
    ['WORKFLOW_BRIDGE_PATH', profile.nativeBuild.workflowBridge],
  ].map(([key, built]) => {
    const path = absolute(config[key] || built)
    if (!executable(path)) fail(`Missing ${path}. Run ./dev.sh develop --full-stack.`)
    return [key, path]
  }))
}

async function sourceRunner(profile, native, config) {
  const template = absolute(config.WORKFLOW_SDK_CONFIG || join(irDir, 'examples/real-agent/runtime.example.json'))
  const options = readJson(template)
  if (!options) fail(`Runner SDK configuration is missing: ${template}.`)
  const workflowCwd = absolute(config.WORKFLOW_CWD || irDir)
  const extraPaths = config.WORKFLOW_SDK_CONFIG ? (options.python_paths ?? []).map(path => absolute(path, workflowCwd)) : []
  const bridge = native?.env.UNDERCURRENT_PYTHON_BRIDGE ||
    (config.UNDERCURRENT_PYTHON_BRIDGE ? absolute(config.UNDERCURRENT_PYTHON_BRIDGE) : executable('uc-python-bridge') || 'uc-python-bridge')
  const carrier = { url: new URL(config.CARRIER_URL || 'http://127.0.0.1:8765').href.replace(/\/$/, ''),
    database: absolute(config.CARRIER_DATABASE || join(homedir(), '.aixand/carrier/carrier.db')) }
  return runnerSettings(profile, options, { bridge, carrier, extraPaths, path: native?.env.PATH ?? process.env.PATH,
    home: native?.home || absolute(config.UNDERCURRENT_HOME || join(homedir(), '.aixand/undercurrent')) })
}

async function serve({ dryRun = false, production = false, serverOnly = false, restartComponent, beforeReload } = {}) {
  const development = { ...fileEnv(envFile), ...process.env }
  const deployment = { ...fileEnv(envFile), ...fileEnv(productionEnvFile), ...process.env }
  const config = production ? deployment : development
  if (config.UNDERCURRENT_HOME) process.env.UNDERCURRENT_HOME = absolute(config.UNDERCURRENT_HOME)
  const profile = production ? null : readSources(root)
  const native = nativeUndercurrent(root, profile, config, absolute)
  selectedDaemon = native
  const daemonRestart = native && restartComponent === 'undercurrent'
  const targetedRestart = restartComponent && !daemonRestart
  const localAgents = profile?.sources['agent-manager']
  const localCarrier = profile?.sources.carrier
  if (profile && config.AIXAND_PACKAGED_RUNTIME === '1')
    fail('The prepared source environment requires source development mode.')
  if (profile && config.AGENTS_PYTHON && absolute(config.AGENTS_PYTHON) !== profile.python)
    fail('AGENTS_PYTHON overrides the prepared source interpreter. Clear it to use this selection.')
  if (localAgents && config.AGENTS_MANAGER_SOURCE && absolute(config.AGENTS_MANAGER_SOURCE) !== localAgents.path)
    fail('AGENTS_MANAGER_SOURCE points outside the prepared Agent Manager checkout.')
  if (localCarrier && ((config.CARRIER_PYTHON && absolute(config.CARRIER_PYTHON) !== profile.python) ||
      (config.CARRIER_SOURCE && absolute(config.CARRIER_SOURCE) !== localCarrier.path) || config.AIXAND_CARRIER_BIN))
    fail('Clear CARRIER_PYTHON, CARRIER_SOURCE and AIXAND_CARRIER_BIN overrides that conflict with the prepared Carrier checkout.')
  if (!native && !executable('uc')) fail('Undercurrent CLI (uc) is missing from PATH. Install it and run: uc daemon start')
  const stateDir = absolute(config.XDG_STATE_HOME || join(homedir(), '.local/state'))
  const runnerHome = absolute(config.WORKFLOW_RUNNER_HOME || config.RUNNER_HOME || join(stateDir, 'runner'))
  const suiteSocket = absolute(config.SUITE_WORKFLOW_SOCKET || join(absolute(config.AGENTS_STATE_DIR || join(stateDir, 'aixand/chats')), 'native-workflows.sock'))
  const sdk = profile ? await sourceRunner(profile, native, config) : null
  const bridges = sourceBridges(profile, config)
  const sdkConfig = sdk?.file ?? absolute(config.WORKFLOW_SDK_CONFIG || join(irDir, 'examples/real-agent/runtime.example.json'))
  const workflowCwd = absolute(config.WORKFLOW_CWD || irDir)
  const pythonBin = profile ? dirname(profile.python) : absolute(config.WORKFLOW_PYTHON_BIN ||
    join(root, process.platform === 'win32' ? '.venv/Scripts' : '.venv/bin'))
  const developmentPort = production ? Number(development.PORT || '3000') : port(development.PORT || '3000', 'PORT')
  const developmentHost = ['0.0.0.0', '::'].includes(development.HOST) ? '127.0.0.1' : (development.HOST || '127.0.0.1')
  const developmentUrl = Number.isInteger(developmentPort) && developmentPort > 0 && developmentPort <= 65535
    ? `http://${developmentHost.includes(':') ? `[${developmentHost}]` : developmentHost}:${developmentPort}` : undefined
  const productionPort = production ? port(deployment.AIXAND_PRODUCTION_PORT || '8753', 'AIXAND_PRODUCTION_PORT') : Number(deployment.AIXAND_PRODUCTION_PORT || '8753')
  const productionHost = deployment.AIXAND_PRODUCTION_HOST || '127.0.0.1'
  if (production && !['127.0.0.1', '::1'].includes(productionHost)) fail('AIXAND_PRODUCTION_HOST must be a loopback address.')
  const productionUrl = Number.isInteger(productionPort) && productionPort > 0 && productionPort <= 65535
    ? `http://${productionHost.includes(':') ? `[${productionHost}]` : productionHost}:${productionPort}` : undefined
  const serverPort = production ? productionPort : developmentPort
  const serverHost = production ? productionHost : developmentHost
  const serverUrl = `http://${serverHost.includes(':') ? `[${serverHost}]` : serverHost}:${serverPort}`
  const serveWeb = !production && !serverOnly
  const webPort = serveWeb ? port(config.AIXAND_WEB_PORT || '5173', 'AIXAND_WEB_PORT') : undefined
  const webUrl = serveWeb ? `http://127.0.0.1:${webPort}` : serverUrl
  const carrierUrl = new URL(config.CARRIER_URL || 'http://127.0.0.1:8765')
  const carrierDb = absolute(config.CARRIER_DATABASE || join(homedir(), '.aixand/carrier/carrier.db'))
  const runnerBin = runnerBinary(config, profile)
  const carrierBin = executable(localCarrier ? profile.python : config.AIXAND_CARRIER_BIN || 'carrier')
  const npmBin = executable('npm')
  const timeout = Number(config.AIXAND_SERVE_TIMEOUT || 60) * 1000
  if (!Number.isFinite(timeout) || timeout < 1000 || timeout > 600_000) fail('AIXAND_SERVE_TIMEOUT must be between 1 and 600 seconds.')
  const launchTimeout = Math.max(15, Math.ceil(timeout / 1000))
  if (native && productionUrl && productionUrl !== developmentUrl && await httpReady(`${productionUrl}/api/health`, 'aixand-server'))
    fail('A production backend is already running. Stop it before starting development against the same workspace.')

  // Undercurrent launches from its daemon environment. Persist only non-secret
  // overrides; launch-service loads the application's .env inside the child.
  const overrides = Object.fromEntries(Object.entries(process.env).filter(([key]) =>
    !['AIXAND_DEV_AGENT_RECEIPT', 'AIXAND_DEV_RUNNER_RECEIPT', 'AIXAND_DEV_RUNNER_PYTHON_VERSION', 'AIXAND_DEV_RUNNER_BINARY_REVISION'].includes(key) &&
    (['CONDUCTOR_STATE_DIR', 'CONDUCTOR_MANAGER_DESCRIPTOR'].includes(key) ||
      /^(AGENTS?_|AGENT_MANAGER_|UNDERCURRENT_|WORKFLOW_|RUNNER_|SUITE_|CARRIER_|VOX_|AIXAND_|PROMPT_|PROMPTS_|SKILL_|SKILLS_|MCP_|MCPS_|SERVER_MANAGER_|SERVERS_|RESOURCE_|XDG_|TERMINAL_|HF_)/.test(key))))
  for (const [key, value] of Object.entries(overrides)) {
    if (credentialLike(key, value)) fail(`Exported ${key} cannot be persisted as a uc launch variable. Put it in apps/server/.env so the service can load it after launch.`)
  }
  const shared = { ...overrides, PATH: process.env.PATH ?? '', HOME: homedir(), ...native?.env,
    ...(sdk ? { UNDERCURRENT_PYTHON_BRIDGE: sdk.config.connection.bridge } : {}),
    WORKFLOW_RUNNER_HOME: runnerHome, SUITE_WORKFLOW_SOCKET: suiteSocket,
    CARRIER_URL: carrierUrl.href.replace(/\/$/, ''), CARRIER_DATABASE: carrierDb }
  const runnerRevision = sdk && runnerBin ? binaryIdentity(runnerBin) : null
  const runnerEnv = { ...shared, ...sdk?.env,
    PATH: `${pythonBin}${delimiter}${sdk?.env.PATH ?? shared.PATH}`,
    ...(sdk ? { AIXAND_DEV_RUNNER_RECEIPT: sdk.receipt, AIXAND_DEV_RUNNER_PYTHON_VERSION: sdk.version,
      AIXAND_DEV_RUNNER_BINARY_REVISION: runnerRevision ?? '' } : {}) }
  if (sdk) await verifyRunner(runnerBin, profile, sdk, runnerEnv)
  const daemonOnline = native ? await ensureSourceDaemon(native, uc, { dryRun, restart: daemonRestart })
    : Boolean(await daemonStatus(uc))
  if (!daemonOnline && !native)
    fail('Undercurrent is offline or unreachable. Start it with: uc daemon start\nThen rerun: ./dev.sh serve')
  if (daemonOnline) {
    if (native && !dryRun) {
      try {
        await probeUndercurrent(profile.python, serverDir, native.env)
      } catch (error) {
        fail(`Selected Undercurrent SDK and Python bridge could not connect to ${native.home}. ${error.stderr?.trim() || error.message}`)
      }
    }
    if (!beforeReload) console.log('Undercurrent is online.')
    // Fail before launching anything when the selected CLI cannot create groups headlessly.
    await uc(['group', 'create', '--help'])
  }

  const productionEntry = join(serverDir, 'dist/production-main.js')
  const productionWeb = absolute(config.AIXAND_PRODUCTION_WEB_DIST || join(root, 'apps/web/dist'))
  const services = [
    { name: 'aixand-carrier', cwd: root, sourcePython: localCarrier && profile.python,
      command: [carrierBin, ...(localCarrier ? ['-I', '-B', join(root, 'scripts/dev-carrier.py'), join(profile.directory, 'carrier.json')] : []),
        'serve', '--host', carrierUrl.hostname.replace(/^\[|\]$/g, ''), '--port', String(port(carrierUrl.port || 80, 'CARRIER_URL port')), '--db', carrierDb],
      health: httpHealth(new URL('/health', carrierUrl).href),
      ready: () => httpReady(new URL('/health', carrierUrl), 'carrier'),
      preflight() {
        if (!carrierBin) fail('Carrier is unavailable. Install carrier or set AIXAND_CARRIER_BIN.')
        if (carrierUrl.protocol !== 'http:' || !['localhost', '127.0.0.1', '[::1]'].includes(carrierUrl.hostname))
          fail('Configured Carrier is unavailable. Start it on its configured host; this launcher only starts loopback HTTP Carrier services.')
      } },
    { name: 'aixand-server', cwd: serverDir, sourcePython: profile?.python,
      command: production ? [process.execPath, productionEntry] : [npmBin, 'run', 'start:dev'],
      env: {
        ...shared, ...(production ? { NODE_ENV: 'production' } : { HOST: config.HOST || '127.0.0.1', PORT: String(serverPort) }),
        ...(profile?.nativeBuild ? { ...sdk.env, ...bridges } : {}),
        ...(profile ? { AGENTS_PYTHON: profile.python } : {}),
        ...(localCarrier ? { CARRIER_PYTHON: profile.python } : {}),
        ...(profile ? { AIXAND_DEV_AGENT_RECEIPT: profile.receipt } : {}),
        WORKFLOW_SDK_CONFIG: sdkConfig, WORKFLOW_CWD: workflowCwd, WORKFLOW_PYTHON_BIN: pythonBin },
      health: httpHealth(`${serverUrl}/api/health`),
      ready: async () => await httpReady(`${serverUrl}/api/health`, 'aixand-server') &&
        (!production || await httpReady(`${serverUrl}/`) && await httpReady(`${serverUrl}/recovery.html`)),
      preflight() {
        if ((!production && !npmBin) || !existsSync(join(serverDir, 'node_modules'))) fail('Prepare aixand-server first: cd apps/server && npm ci')
        if (production && (!existsSync(productionEntry) || !existsSync(join(serverDir, 'dist/production.js')) || !existsSync(join(productionWeb, 'index.html')) || !existsSync(join(productionWeb, 'recovery.html'))))
          fail('Build production first: node scripts/production.mjs build')
      } },
    { name: 'aixand-runner', cwd: workflowCwd, sourcePython: profile?.python,
      command: [runnerBin, '--home', runnerHome, 'serve', '--sdk-config', sdkConfig, '--suite-socket', suiteSocket],
      env: runnerEnv,
      health: commandHealth(runnerBin, ['--home', runnerHome, 'health'], sdk?.env),
      ready: async () => {
        const result = await runnerReady(join(runnerHome, 'runner.sock'))
        if (result === 'outdated') fail('An existing Runner is missing current Suite workflow capabilities. Rebuild with --features sdk and restart that Runner before rerunning ./dev.sh serve.')
        return result
      },
      preflight() {
        if (!runnerBin) fail('Build Runner first: cd workflow/runner && cargo build --locked --features sdk (or set AIXAND_RUNNER_BIN).')
        if (!sdk && !existsSync(sdkConfig)) fail(`Runner SDK configuration is missing: ${sdkConfig}. Set WORKFLOW_SDK_CONFIG in apps/server/.env.`)
        if (!existsSync(workflowCwd)) fail(`WORKFLOW_CWD does not exist: ${workflowCwd}`)
      } },
    ...(serveWeb ? [{ name: 'aixand-web', cwd: join(root, 'apps/web'), command: [npmBin, 'run', 'dev', '--', '--port', String(webPort), '--strictPort'],
      env: { ...overrides, PATH: process.env.PATH ?? '', HOME: homedir(), AIXAND_SERVER_URL: serverUrl }, envFile: false,
      health: httpHealth(`${webUrl}/`),
      ready: async () => await httpReady(webUrl) && await httpReady(`${webUrl}/api/health`, 'aixand-server'),
      preflight() { if (!npmBin || !existsSync(join(root, 'apps/web/node_modules'))) fail('Prepare aixand-web first: cd apps/web && npm ci') } }] : []),
  ]

  const backend = services.find(service => service.name === 'aixand-server')
  const restartNames = ['aixand-server']
  if (profile) restartNames.push('aixand-runner')
  if (restartComponent === 'carrier' && localCarrier) restartNames.push('aixand-carrier')
  if (restartComponent && restartComponent !== 'agent-manager' && !Object.hasOwn(profile?.sources ?? {}, restartComponent))
    fail(`Select ${restartComponent} with ./dev.sh prepare --source before restarting its processes.`)
  const selectedServices = targetedRestart ? services.filter(service => restartNames.includes(service.name)) : services
  // Check all prerequisites before stopping or creating any sessions.
  for (const service of selectedServices) {
    if (service.sourcePython || native) service.sourceRevision = createHash('sha256').update(JSON.stringify([
      service.sourcePython, native?.revision, service.command, service.health.configuration,
      service === backend ? [sdkConfig, bridges] : service.name === 'aixand-runner' ? runnerRevision : null,
    ])).digest('hex')
    service.current = daemonOnline ? await session(service.name) : undefined
    if (service.current) {
      const detail = JSON.parse(await uc(['--json', 'inspect', service.name]))
      if (resolve(detail.configuration.working_directory) !== service.cwd)
        fail(`The uc name ${service.name} belongs to another working directory. Inspect it with: uc inspect ${service.name}`)
      if (service.name === 'aixand-server') {
        const currentMode = serverMode(detail, productionUrl)
        if (!production && currentMode === 'production' && ['running', 'starting', 'stopping'].includes(service.current.lifecycle.state))
          fail('aixand-server is in production mode. Stop it with uc stop aixand-server --graceful before switching to ./dev.sh serve.')
        service.replaceRecipe = currentMode !== (production ? 'production' : 'development') ||
          production && !detail.configuration.health?.rules?.some(rule => isDeepStrictEqual(rule, service.health.configuration))
      }
      const recordedSource = detail.configuration.labels?.['suite.source']
      const changedSource = recordedSource !== service.sourceRevision
      if ((changedSource || targetedRestart) && detail.configuration.labels?.['suite.root'] !== root)
        fail(`${service.name} is not owned by this checkout. Stop that service before switching sources.`)
      if (changedSource) service.replaceRecipe = true
      if (detail.configuration.profile !== 'server' || detail.configuration.profile_binding !== 'fixed')
        console.warn(`${service.name}: saved uc configuration does not use a fixed server profile. Recreate this session to apply --profile server; reusing or restarting it preserves its saved configuration.`)
      if (!service.replaceRecipe && !detail.configuration.health?.rules?.some(rule => isDeepStrictEqual(rule, service.health.configuration)))
        console.warn(`${service.name}: saved uc configuration is missing the expected health check. Recreate this session to apply --healthy-when; uc restart preserves saved health rules.`)
    }
    service.healthy = await service.ready()
    const managedRunning = ['running', 'starting'].includes(service.current?.lifecycle.state)
    if (!managedRunning && service.healthy && (service.sourcePython || native || targetedRestart || service.replaceRecipe))
      fail(`${service.name} is already running outside the managed session. Stop that service before applying this source selection.`)
    if (targetedRestart && !service.current)
      fail(`${service.name} has no managed session. Start it with ./dev.sh serve.`)
    if ((!service.healthy && !service.current) || service.replaceRecipe) service.preflight()
  }
  if (production && developmentUrl && productionUrl !== developmentUrl && await httpReady(`${developmentUrl}/api/health`, 'aixand-server')) {
    if (!backend.replaceRecipe || !['running', 'starting'].includes(backend.current?.lifecycle.state))
      fail(`An unmanaged development backend is running at ${developmentUrl}. Stop it before starting production against the same workspace.`)
    if (backend.healthy) fail('Both development and production backend addresses are active. Stop the duplicate backend before continuing.')
  }
  if (!production && !native && productionUrl && productionUrl !== developmentUrl && await httpReady(`${productionUrl}/api/health`, 'aixand-server'))
    fail('A production backend is already running. Stop it before starting development against the same workspace.')
  let retiredWeb
  if (production) {
    backend.preflight()
    try {
      await execute(process.execPath, ['--input-type=module', '-e',
        'const p = await import(process.argv[1]); p.loadProductionEnvironment(); p.productionConfiguration();',
        pathToFileURL(join(serverDir, 'dist/production.js')).href], { cwd: serverDir, timeout: 10_000 })
    } catch (error) {
      fail(`Production configuration check failed before changing any service. ${error.stderr?.trim() || error.message}`)
    }
    const current = await session('aixand-web')
    if (current) {
      const detail = JSON.parse(await uc(['--json', 'inspect', 'aixand-web']))
      if (resolve(detail.configuration.working_directory) !== join(root, 'apps/web'))
        fail('The uc name aixand-web belongs to another working directory; it was left untouched.')
      retiredWeb = { name: 'aixand-web', current }
    }
  }
  // Only after every service and mode conflict has been checked may a cutover stop anything.
  if (beforeReload) {
    if (selectedServices.some(service => service.replaceRecipe))
      fail('Service launch settings changed. Run ./dev.sh serve to apply them before restarting the watcher.')
    const pending = await beforeReload()
    if (pending) return pending
  }
  if (sdk && !dryRun) writeJson(sdk.file, sdk.config)
  if (retiredWeb) await removeManagedSession(retiredWeb, dryRun)
  for (const service of selectedServices) {
    if (service.replaceRecipe) {
      await removeManagedSession(service, dryRun)
      service.current = undefined
    } else if (targetedRestart) {
      service.current = dryRun ? { ...service.current, lifecycle: { state: 'stopped' } }
        : await stopManagedSession(service)
    } else if (service.healthy || await service.ready()) {
      if (service === backend && localAgents && !sourceAgentReady(profile))
        fail(`Server is responding, but its agent bridge has not reported the selected Agent Manager. Inspect: ${ucHint('logs aixand-server')}`)
      console.log(`${service.name}: ready (${service.current ? 'existing uc session' : 'existing service'}).`)
      continue
    }
    const state = service.current?.lifecycle.state
    if (state === 'stopping') fail(`${service.name} is stopping. Wait for it to finish, then rerun ./dev.sh serve.`)
    if (state !== 'running' && state !== 'starting') {
      if (service.current) {
        console.log(`${dryRun ? 'Would restart' : 'Restarting'} stopped session ${service.name}.`)
        if (!dryRun) await uc(['restart', service.name], launchTimeout)
      } else {
        const args = ['start', service.name, '--profile', 'server', '--cwd', service.cwd, '--stop-timeout', '20s', '--healthy-when', service.health.argument, '--label', 'app=aixand-suite', '--label', `suite.root=${root}`]
        if (service.name === 'aixand-server') args.push('--label', `suite.mode=${production ? 'production' : 'development'}`)
        if (service.sourceRevision) args.push('--label', `suite.source=${service.sourceRevision}`)
        for (const [key, value] of Object.entries(service.env ?? shared)) args.push('--env', `${key}=${value}`)
        const files = service.envFile === false ? ['-'] : production ? [envFile, productionEnvFile] : [envFile]
        const command = [process.execPath, join(root, 'scripts/launch-service.mjs'), ...files, '--', ...service.command]
        args.push('--', ...command)
        if (dryRun) console.log(`Would start ${service.name}: ${ucHint(`start ${service.name}`)} --profile server --healthy-when ${quote(service.health.argument)} --label app=aixand-suite --label ${quote(`suite.root=${root}`)}${service.name === 'aixand-server' ? ` --label suite.mode=${production ? 'production' : 'development'}` : ''} --cwd ${quote(service.cwd)} -- ${command.map(quote).join(' ')} (configured environment forwarded)`)
        else { console.log(`Starting ${service.name}…`); await uc(args, launchTimeout) }
      }
    } else console.log(`${service.name}: waiting for the existing session…`)
    if (dryRun) continue
    const deadline = Date.now() + timeout
    while (!await service.ready() || (service === backend && localAgents && !sourceAgentReady(profile))) {
      const current = await session(service.name)
      if (!current || !['running', 'starting'].includes(current.lifecycle.state))
        fail(`${service.name} exited before becoming ready. Inspect: ${ucHint(`logs ${service.name}`)}`)
      if (Date.now() >= deadline)
        fail(`${service.name} did not become ready within ${timeout / 1000}s. Inspect: ${ucHint(`logs ${service.name}`)}\nExisting services were left running.`)
      await delay(500)
    }
    console.log(`${service.name}: ready.`)
  }
  if (daemonOnline) await groupServices(selectedServices, dryRun)
  if (!beforeReload) {
    console.log(dryRun ? 'Dry run complete; no services were started.' : `Suite infrastructure is ready: ${webUrl}\nAgent chats and Vox launch their provider processes on demand. Inspect services with: ${ucHint('ls')}`)
    return { isolated: Boolean(native), serviceNames: services.map(service => service.name),
      runner: request => runnerRequest(join(runnerHome, 'runner.sock'), request) }
  }
}

async function serveWatching(serverOnly) {
  const { sourceWatcher, reloadBlocker } = await import('./dev-watch.mjs')
  const watcher = sourceWatcher(root, readSources(root))
  const controller = new AbortController()
  const interrupt = () => controller.abort()
  process.on('SIGINT', interrupt)
  process.on('SIGTERM', interrupt)
  try {
    const workspace = await serve({ serverOnly })
    const blocker = () => reloadBlocker({ root, uc, ...workspace })
    await watcher.watch({
      blocker, signal: controller.signal,
      reload: restartComponent => serve({ serverOnly, restartComponent, beforeReload: async () => {
        const pending = await blocker()
        return watcher.stale() || (controller.signal.aborted && 'Watching stopped.') || pending
      } }),
    })
  } finally {
    process.off('SIGINT', interrupt)
    process.off('SIGTERM', interrupt)
    watcher.close()
  }
}

try {
  const args = process.argv.slice(2)
  const flags = args.slice(1)
  const validFlags = flags.every(value => ['--production', '--dry-run'].includes(value)) && new Set(flags).size === flags.length
  if (!args.length || ['help', '--help', '-h'].includes(args[0])) console.log(usage)
  else if (args[0] === 'doctor' && flags[0] === '--sources' &&
      (flags.length === 1 || flags.length === 3 && flags[1] === '--profile-file')) {
    const candidate = flags[2]
    const profile = readSources(root, candidate)
    if (candidate && !profile) fail(`Prepared source profile is missing: ${candidate}`)
    await reportSources(root, profile)
    if (profile) {
      const config = { ...fileEnv(envFile), ...process.env }
      const native = nativeUndercurrent(root, profile, config, absolute)
      selectedDaemon = native
      const sdk = await sourceRunner(profile, native, config)
      const runner = runnerBinary(config, profile)
      const bridges = sourceBridges(profile, config)
      let matches = true
      if (candidate) {
        if (native) console.log(`Undercurrent binaries ready in ${dirname(native.cli)}`)
        console.log(`Runner binary configured: ${runner ?? 'missing'}`)
      } else {
        matches = !native || await reportDaemon(native, uc)
        const bridge = runningAgentBridge(profile)
        if (!bridge) console.log('Running agent bridge: no source process recorded.')
        else {
          console.log(`Running agent bridge (PID ${bridge.pid}): ${bridge.version} at ${bridge.module}`)
          if (bridge.runtime) console.log(`Agent bridge connects through ${bridge.runtime.bridge} at ${bridge.runtime.home}`)
          if (bridge.python !== profile.python || profile.sources['agent-manager'] && !sourceAgentReady(profile)) {
            console.log('The running agent bridge differs from the prepared selection. Run ./dev.sh serve.')
            matches = false
          }
        }
        if (!reportCarrier(profile)) matches = false
        if (!reportRunner(profile, sdk, runner)) matches = false
      }
      for (const [key, path] of Object.entries(bridges)) console.log(`${key} configured at ${path}`)
      await verifyRunner(runner, profile, sdk, { ...native?.env, ...sdk.env })
      if (!matches) process.exitCode = 1
    }
  }
  else if (args[0] === 'check' && flags[0] === '--source' && flags.length === 2) {
    const profile = readSources(root)
    const config = { ...fileEnv(envFile), ...process.env }
    const native = flags[1] === 'undercurrent' && nativeUndercurrent(root, profile, config, absolute)
    process.exitCode = await checkSource(root, profile, flags[1], { ...config, ...native?.env })
  }
  else if (['doctor', 'develop', 'check', 'test', 'build', 'package', 'verify', 'install', 'reinstall', 'uninstall', 'plan', 'inspect', 'export-release'].includes(args[0])) {
    const { spawnSync } = await import('node:child_process')
    const result = spawnSync(process.env.AIXAND_DEV_PYTHON || (process.platform === 'win32' ? 'python' : 'python3'), [join(root, 'scripts/workspace.py'), ...args], { stdio: 'inherit' })
    if (result.error) throw result.error
    process.exitCode = result.status ?? 1
  }
  else if (args[0] === 'prepare') {
    const { spawnSync } = await import('node:child_process')
    const result = spawnSync(process.env.AIXAND_DEV_PYTHON || (process.platform === 'win32' ? 'python' : 'python3'), [join(root, 'scripts/prepare-dependencies.py'), ...flags], { stdio: 'inherit' })
    if (result.error) throw result.error
    process.exitCode = result.status ?? 1
  }
  else if (args[0] === 'serve') {
    const production = flags.includes('--production')
    const serverOnly = flags.includes('--server-only')
    const dryRun = flags.includes('--dry-run')
    const watch = flags.includes('--watch-sources')
    if (new Set(flags).size !== flags.length || flags.some(flag =>
      !['--production', '--server-only', '--dry-run', '--watch-sources'].includes(flag)) ||
      (production && serverOnly) || (watch && (production || dryRun))) fail(usage)
    if (watch) await serveWatching(serverOnly)
    else await serve({ dryRun, production, serverOnly })
  }
  else if (args[0] === 'restart' && flags[0] === '--component' && flags[1] &&
      (flags.length === 2 || flags.length === 3 && flags[2] === '--dry-run'))
    await serve({ dryRun: flags.includes('--dry-run'), restartComponent: flags[1] })
  else if (args[0] === 'stop' && validFlags) {
    const production = flags.includes('--production')
    const dryRun = flags.includes('--dry-run')
    const config = { ...fileEnv(envFile), ...(production ? fileEnv(productionEnvFile) : {}), ...process.env }
    selectedDaemon = !production && (recordedDaemon(root) ?? nativeUndercurrent(root, readSources(root), config, absolute))
    if (selectedDaemon) {
      if (!await stopSourceDaemon(selectedDaemon, uc, dryRun)) console.log('Isolated Undercurrent is offline.')
    } else {
      const { stopSuite } = await import('./stop.mjs')
      if (config.UNDERCURRENT_HOME) process.env.UNDERCURRENT_HOME = absolute(config.UNDERCURRENT_HOME)
      await stopSuite({ root, config, uc, dryRun })
    }
  }
  else fail(usage)
} catch (error) {
  console.error(`dev.sh: ${error.message}`)
  process.exitCode = 1
}
