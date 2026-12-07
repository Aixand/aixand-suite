import { createHash } from 'node:crypto'
import { execFile } from 'node:child_process'
import { accessSync, constants, existsSync, mkdirSync, mkdtempSync, realpathSync, rmSync, statSync } from 'node:fs'
import { homedir, tmpdir } from 'node:os'
import { delimiter, dirname, join } from 'node:path'
import { promisify } from 'node:util'
import { readJson, runningProcess, within, writeJson } from './dev-sources.mjs'

const execute = promisify(execFile)
const digest = value => createHash('sha256').update(JSON.stringify(value)).digest('hex')
const binary = name => name + (process.platform === 'win32' ? '.exe' : '')

export function binaryIdentity(path) {
  const info = statSync(path)
  return digest([realpathSync(path), info.size, info.mtimeMs, info.ino])
}

function localDaemon(root) {
  const home = join(homedir(), '.aixand', 'suite-dev', digest(root).slice(0, 16))
  const receipt = join(root, '.aixand/dev/undercurrent.json')
  return { home, receipt }
}

export function nativeUndercurrent(root, profile, config, absolute) {
  if (!profile?.nativeUndercurrent) return null
  const directory = absolute(config.AIXAND_UNDERCURRENT_BIN_DIR || profile.nativeBuild?.undercurrent ||
    join(dirname(profile.sources.undercurrent.path), 'target/debug'))
  const tools = Object.fromEntries(['uc', 'uc-daemon', 'uc-session-host', 'uc-python-bridge']
    .map(name => [name, join(directory, binary(name))]))
  const identity = Object.values(tools).map(path => {
    try {
      accessSync(path, constants.X_OK)
      if (!statSync(path).isFile()) throw new Error('not a file')
      return binaryIdentity(path)
    } catch {
      throw new Error(`Undercurrent build is missing ${path}. Build undercurrent-cli, undercurrent-daemon and undercurrent-python-bridge, or set AIXAND_UNDERCURRENT_BIN_DIR.`)
    }
  })
  if (config.UNDERCURRENT_CONFIG)
    throw new Error('Clear UNDERCURRENT_CONFIG to use the isolated Undercurrent daemon.')
  const daemon = localDaemon(root)
  const env = {
    UNDERCURRENT_HOME: daemon.home, UNDERCURRENT_PYTHON_BRIDGE: tools['uc-python-bridge'],
    PATH: `${directory}${delimiter}${process.env.PATH ?? ''}`,
  }
  return { ...daemon, revision: digest(identity), cli: tools.uc, tools, env }
}

export async function daemonStatus(uc) {
  try {
    const status = JSON.parse(await uc(['--json', 'daemon', 'status']))
    return status.accepting_connections ? status : null
  } catch {
    return null
  }
}

function ownedDaemon(native, status) {
  const record = readJson(native.receipt)
  return record?.home === native.home && record.epoch === status?.server_epoch ? record : null
}

export async function ensureSourceDaemon(native, uc, { dryRun, restart }) {
  const status = await daemonStatus(uc)
  if (status) {
    const recorded = ownedDaemon(native, status)
    if (!recorded) throw new Error(`An unrecognized Undercurrent daemon is running in ${native.home}. Check that home before using it.`)
    if (!restart && recorded.revision !== native.revision)
      throw new Error('The Undercurrent build changed. Run ./dev.sh restart --component undercurrent to use it.')
    if (!restart) return true
    console.log(`${dryRun ? 'Would stop' : 'Stopping'} isolated Undercurrent at ${native.home}.`)
    if (!dryRun) await uc(['--json', 'daemon', 'stop'], 40)
  }
  console.log(`${dryRun ? 'Would start' : 'Starting'} ${native.tools['uc-daemon']} in ${native.home}.`)
  if (dryRun) return Boolean(status)
  mkdirSync(native.home, { recursive: true, mode: 0o700 })
  const started = JSON.parse(await uc(['--json', 'daemon', 'start'], 40))
  if (started.state !== 'started' || !started.status?.accepting_connections)
    throw new Error('The selected Undercurrent daemon did not start. Run ./dev.sh serve again to inspect it.')
  writeJson(native.receipt, { home: native.home, epoch: started.status.server_epoch,
    revision: native.revision, tools: native.tools })
  return true
}

export function recordedDaemon(root) {
  const native = localDaemon(root)
  const record = readJson(native.receipt)
  return record?.home === native.home ? { ...native, cli: record.tools.uc, tools: record.tools,
    env: { UNDERCURRENT_HOME: native.home } } : null
}

export async function stopSourceDaemon(native, uc, dryRun) {
  const status = await daemonStatus(uc)
  if (!status) return false
  if (!ownedDaemon(native, status))
    throw new Error(`The running daemon in ${native.home} is outside this launcher's ownership.`)
  console.log(`${dryRun ? 'Would stop' : 'Stopping'} isolated Undercurrent at ${native.home}.`)
  if (!dryRun) {
    await uc(['--json', 'daemon', 'stop'], 40)
    rmSync(native.receipt, { force: true })
  }
  return true
}

export async function reportDaemon(native, uc) {
  const status = await daemonStatus(uc)
  const actual = ownedDaemon(native, status)
  console.log(`Undercurrent home: ${native.home}`)
  for (const [name, expected] of Object.entries(native.tools)) {
    console.log(`  ${name} configured: ${expected}`)
    console.log(`  ${name} running bundle: ${actual?.tools[name] ?? (status ? 'unverified daemon' : 'offline')}`)
  }
  if (status && !actual) {
    console.log('The running daemon was started outside this launcher. Inspect its home before switching sources.')
    return false
  }
  if (actual && actual.revision !== native.revision) {
    console.log('Undercurrent source differs. Run ./dev.sh restart --component undercurrent.')
    return false
  }
  return true
}

export async function runnerSettings(profile, template, options) {
  const { stdout } = await execute(profile.python, ['-I', '-B', '-c', [
    'import json, site, sys, sysconfig',
    'print(json.dumps(dict(version=".".join(map(str, sys.version_info[:2])), executable=sys.executable,',
    '    home=sys.base_prefix, prefix=sys.prefix, base_executable=sys._base_executable,',
    '    paths=site.getsitepackages(), library=sysconfig.get_config_var("LIBDIR"))))',
  ].join('\n')], { timeout: 10_000 })
  const { version, paths, library, ...interpreter } = JSON.parse(stdout)
  const config = {
    ...template, python_interpreter: interpreter, python_paths: [...new Set([...paths, ...options.extraPaths])],
    connection: {
      ...template.connection,
      carrier: { ...options.carrier, ...template.connection?.carrier },
      ...(options.bridge ? { bridge: options.bridge } : {}),
      ...(options.home ? { runtime_home: options.home } : {}),
    },
  }
  const env = {}
  const libraryVariable = { linux: 'LD_LIBRARY_PATH', darwin: 'DYLD_FALLBACK_LIBRARY_PATH' }[process.platform]
  if (libraryVariable && library)
    env[libraryVariable] = [library, process.env[libraryVariable]].filter(Boolean).join(delimiter)
  if (process.platform === 'win32')
    env.PATH = [options.path, dirname(interpreter.base_executable)].filter(Boolean).join(delimiter)
  return {
    config, env, version,
    file: join(dirname(dirname(profile.python)), `runner-${digest(config).slice(0, 20)}.json`),
    receipt: join(profile.directory, 'runner.json'),
  }
}

export function runnerSourcesMatch(info, profile, settings) {
  return info?.prefix === settings.config.python_interpreter.prefix &&
    (info.bridge ?? undefined) === settings.config.connection.bridge &&
    (info.home ?? undefined) === settings.config.connection.runtime_home &&
    ['agent-manager', 'carrier', 'undercurrent'].every(name => {
      const source = profile.sources[name]
      return !source || within(source.path, info.modules?.[source.module])
    })
}

export async function verifyRunner(runner, profile, settings, env) {
  const command = profile.nativeBuild ? './dev.sh develop --full-stack'
    : `PYO3_PYTHON=${JSON.stringify(profile.python)} cargo build --locked --features sdk --manifest-path workflow/runner/Cargo.toml --target-dir build/dev-runner`
  if (!runner) throw new Error(`Runner is missing. From the Suite root, run ${command}`)
  const temporary = mkdtempSync(join(tmpdir(), 'suite-runner-'))
  try {
    const path = join(temporary, 'sdk.json')
    writeJson(path, settings.config)
    const { stdout } = await execute(runner, ['sdk-check', '--sdk-config', path, '--python-version', settings.version],
      { env: { ...process.env, ...env }, timeout: 20_000 })
    if (!runnerSourcesMatch(JSON.parse(stdout), profile, settings))
      throw new Error('Runner resolved a different Python environment, bridge, or SDK checkout.')
  } catch (error) {
    throw new Error(`${error.stderr?.trim() || error.message}\nFrom the Suite root, run ${command}`)
  } finally {
    rmSync(temporary, { recursive: true, force: true })
  }
}

export function reportRunner(profile, settings, runner) {
  const live = runningProcess(settings.receipt)
  console.log(`Runner binary configured: ${runner ?? 'missing'}`)
  console.log(`Runner Python configured: ${profile.python}`)
  console.log(`Runner Python running: ${live ? `${live.python} (PID ${live.pid})` : 'no source process recorded'}`)
  console.log(`Runner bridge configured: ${settings.config.connection.bridge ?? 'PATH lookup'}`)
  if (!live) return true
  console.log(`Runner binary running: ${live.binary ?? 'unknown'}`)
  console.log(`Runner bridge running configuration: ${live.bridge ?? 'PATH lookup'}`)
  for (const [name, file] of Object.entries(live.modules ?? {})) console.log(`  ${name}: ${file}`)
  if (runner && live.binaryRevision === binaryIdentity(runner) && runnerSourcesMatch(live, profile, settings)) return true
  console.log('Runner source differs. Run ./dev.sh serve to update its launch configuration.')
  return false
}

export function reportCarrier(profile) {
  const selected = profile.sources.carrier
  if (!selected) return true
  const live = runningProcess(join(profile.directory, 'carrier.json'))
  console.log(`Carrier Python configured: ${profile.python}`)
  console.log(`Carrier running: ${live ? `${live.python} (PID ${live.pid}), ${live.module}` : 'no source process recorded'}`)
  if (!live || live.python === profile.python && within(selected.path, live.module)) return true
  console.log('Carrier source differs. Run ./dev.sh serve to update its launch configuration.')
  return false
}
