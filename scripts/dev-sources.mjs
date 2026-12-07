import { existsSync, readFileSync, renameSync, rmSync, writeFileSync } from 'node:fs'
import { randomUUID } from 'node:crypto'
import { delimiter, isAbsolute, join, relative, sep } from 'node:path'
import { execFile, spawnSync } from 'node:child_process'
import { promisify } from 'node:util'

const execute = promisify(execFile)

export function readJson(path) {
  try {
    return JSON.parse(readFileSync(path, 'utf8'))
  } catch (error) {
    if (error.code !== 'ENOENT') throw error
    return null
  }
}

export function writeJson(path, value) {
  const pending = path + '.' + randomUUID()
  try {
    writeFileSync(pending, JSON.stringify(value) + '\n', { flag: 'wx', mode: 0o600 })
    renameSync(pending, path)
  } finally {
    rmSync(pending, { force: true })
  }
}

export function readSources(root, path) {
  const directory = join(root, '.aixand/dev')
  const profile = readJson(path ?? join(directory, 'sources.json'))
  if (!profile) return null
  const environment = typeof profile.python === 'string' ? relative(directory, profile.python) : ''
  const pythonPath = /^venv-[^/\\]+[/\\](?:bin[/\\]python|Scripts[/\\]python\.exe)$/
  if (profile.schema !== 1 || !/^[0-9a-f]{64}$/.test(profile.key) || !pythonPath.test(environment) ||
      (profile.nativeUndercurrent && !profile.sources?.undercurrent) ||
      (profile.nativeBuild && (!profile.nativeUndercurrent ||
        ['undercurrent', 'runner', 'terminalBridge', 'workflowBridge'].some(name =>
          !within(join(root, 'build'), profile.nativeBuild[name])))) ||
      !existsSync(profile.python) || !profile.sources || !Object.entries(profile.sources).length ||
      Object.values(profile.sources).some(item => !item || typeof item.path !== 'string' || !isAbsolute(item.path) ||
        typeof item.module !== 'string' || typeof item.distribution !== 'string'))
    throw new Error('The local source selection is invalid. Run ./dev.sh prepare again.')
  return { ...profile, directory, receipt: join(directory, 'agent-bridge.json') }
}

export function within(root, file) {
  if (typeof file !== 'string' || !isAbsolute(file)) return false
  const path = relative(root, file)
  return path !== '..' && !path.startsWith('..' + sep) && !isAbsolute(path)
}

export function runningProcess(receipt) {
  const info = readJson(receipt)
  if (!Number.isSafeInteger(info?.pid) || info.pid <= 0) return null
  try {
    process.kill(info.pid, 0)
    return info
  } catch (error) {
    if (error.code === 'ESRCH' || error.code === 'EPERM') return null
    throw error
  }
}

export function runningAgentBridge(profile) {
  return runningProcess(profile.receipt)
}
export function sourceAgentReady(profile) {
  const info = runningAgentBridge(profile)
  return info?.python === profile.python && within(profile.sources['agent-manager'].path, info.module)
}

export async function reportSources(root, profile) {
  const defaultPython = join(root, process.platform === 'win32' ? '.venv/Scripts/python.exe' : '.venv/bin/python')
  const python = profile?.python ?? defaultPython
  console.log(`Suite Python: ${python} (${profile ? 'editable source selection' : 'pinned environment'})`)
  if (!existsSync(python)) throw new Error('Run ./dev.sh prepare to create the Suite Python environment.')
  const selected = profile?.sources ?? { 'agent-manager': { distribution: 'aixand-agent-manager', module: 'agent_manager' } }
  const { stdout } = await execute(python, ['-I', '-B', '-c', [
    'import importlib.metadata, importlib.util, json, pathlib, sys',
    'for name, item in json.loads(sys.argv[1]).items():',
    '    spec = importlib.util.find_spec(item["module"])',
    '    print(json.dumps([name, importlib.metadata.version(item["distribution"]),',
    '                      str(pathlib.Path(spec.origin).resolve()) if spec and spec.origin else None]))',
  ].join('\n'), JSON.stringify(selected)], { cwd: root, timeout: 10_000 })
  for (const line of stdout.trim().split('\n')) {
    const [name, version, path] = JSON.parse(line)
    console.log(`${name} ${version}: ${path ?? 'module unavailable'}`)
    if (!path || (selected[name].path && !within(selected[name].path, path)))
      throw new Error(`${name} was not resolved from the selected checkout. Run ./dev.sh prepare again.`)
  }
}

export async function probeUndercurrent(python, cwd, config) {
  const env = { ...process.env }
  for (const key of ['UNDERCURRENT_HOME', 'UNDERCURRENT_PYTHON_BRIDGE']) {
    if (config[key]) env[key] = config[key]
  }
  await execute(python, ['-I', '-B', '-c', [
      'import asyncio',
      'from undercurrent import Client',
      'async def check():',
      '    async with Client(request_timeout=5) as client:',
      '        if not isinstance(await client.list(), list):',
      '            raise RuntimeError("Unexpected Undercurrent session list response")',
      'asyncio.run(check())',
  ].join('\n')], { cwd, env, timeout: 15_000 })
}

export async function checkSource(root, profile, name, config = {}) {
  if (!['agent-manager', 'carrier', 'undercurrent'].includes(name))
    throw new Error('Source checks are available for agent-manager, carrier and undercurrent.')
  const python = profile?.python ?? join(root, process.platform === 'win32' ? '.venv/Scripts/python.exe' : '.venv/bin/python')
  await reportSources(root, profile)
  const cwd = join(root, 'apps/server')
  if (name === 'undercurrent') {
    await probeUndercurrent(python, cwd, config)
    console.log('Undercurrent SDK connected through the configured Python bridge and listed sessions.')
    return 0
  }
  if (name === 'carrier') {
    if (!existsSync(join(cwd, 'dist/carrier/carrier.service.js')))
      throw new Error('Build Suite Server first: npm --prefix apps/server run build')
    const result = spawnSync(process.execPath, [join(root, 'scripts/runtime/verify-carrier-bridge.mjs'),
      cwd, python], { cwd: root, env: { ...process.env, PYTHONPATH: '' }, stdio: 'inherit' })
    if (result.error) throw result.error
    return result.status ?? 1
  }
  const env = { ...process.env, PYTHONDONTWRITEBYTECODE: '1', PYTHONPATH: [
    join(cwd, 'agent-bridge'), join(cwd, 'shared'), join(root, 'mcps/orchestration/src'),
  ].join(delimiter) }
  for (const pattern of ['test_chat_manager_boundary.py', 'test_onboarding_native.py']) {
    const result = spawnSync(python, ['-B', '-m', 'unittest', 'discover', '-s', 'agent-bridge/tests', '-p', pattern],
      { cwd, env, stdio: 'inherit' })
    if (result.error) throw result.error
    if (result.status !== 0) return result.status ?? 1
  }
  return 0
}
