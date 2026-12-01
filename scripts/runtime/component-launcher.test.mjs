import test from 'node:test'
import assert from 'node:assert/strict'
import { createHash } from 'node:crypto'
import { mkdtemp, writeFile, readFile, rm } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { setTimeout as delay } from 'node:timers/promises'
import { componentWorkerEnvironment, windowsComponentLaunch, launchComponentWorker } from './component-launcher.mjs'

const operation = 'b1111111-2222-3333-4444-555555555555'
test('Windows helper payload has one case-insensitive system root key', () => {
  const launch = windowsComponentLaunch({ config: { base: '/workspace', input: {
    SystemRoot: 'C:\\Windows', SYSTEMROOT: 'C:\\Windows',
  }, env: {} }, job: '/job', operation, worker: '/worker' })
  const payload = JSON.parse(launch.payload)
  const names = Object.keys(payload.env).map(name => name.toLowerCase())
  assert.equal(new Set(names).size, names.length)
  assert.equal(payload.env.SystemRoot, 'C:\\Windows')
})
test('helper environment excludes inherited manager paths and Windows launch retains exact task identity', () => {
  const config = { base: '/workspace', input: { HOME: '/user', PATH: '/bin', AGENT_MANAGER_HOMES_ROOT: '/live/accounts',
    NODE_OPTIONS: '--inspect', UNRELATED_SECRET: 'excluded', AIXAND_LOCAL_PORT: '18753',
    AIXAND_LOCAL_CARRIER_PORT: '18765', TMPDIR: '/qualification/tmp' }, env: {} }
  const env = componentWorkerEnvironment(config)
  assert.equal(env.HOME, '/user'); assert.equal(env.AIXAND_LOCAL_HOME, '/workspace')
  assert.equal(env.NODE_OPTIONS, ''); assert.equal(env.AGENT_MANAGER_HOMES_ROOT, undefined)
  assert.equal(env.UNRELATED_SECRET, undefined)
  assert.equal(env.AIXAND_LOCAL_PORT, '18753'); assert.equal(env.AIXAND_LOCAL_CARRIER_PORT, '18765')
  assert.equal(env.TMPDIR, '/qualification/tmp')
  const launch = windowsComponentLaunch({ config, job: '/job', operation, worker: '/worker' })
  assert.equal(launch.taskName, 'AixandComponentUpdate-' + operation)
  const script = Buffer.from(launch.args.at(-1), 'base64').toString('utf16le')
  assert.match(script, /Interactive/)
  assert.doesNotMatch(script, /live\/accounts|UNRELATED_SECRET/)
  assert.throws(() => windowsComponentLaunch({ config, operation: 'invalid' }), /identity/)
})

test('Windows launches keep a long environment out of both command lines and verify the staged payload', () => {
  const path = 'C:/Program Files/Provider/bin;'.repeat(600)
  const launch = windowsComponentLaunch({ config: { base: '/workspace', input: { PATH: path }, env: {} },
    job: '/workspace/updates/jobs/' + operation + '/job.json', operation, worker: '/worker' })
  const registrationScript = Buffer.from(launch.args.at(-1), 'base64').toString('utf16le')
  const registration = JSON.parse(Buffer.from(registrationScript.match(/FromBase64String\('([^']+)'\)/)[1], 'base64'))
  const workerScript = Buffer.from(registration.args.split(' ').at(-1), 'base64').toString('utf16le')
  const encodedFile = workerScript.match(/FromBase64String\('([^']+)'\)/)[1]
  const digest = createHash('sha256').update(launch.payload).digest('hex').toUpperCase()

  assert.ok(launch.program.length + launch.args.join(' ').length < 32767)
  assert.ok(launch.program.length + registration.args.length < 32767)
  assert.equal(Buffer.from(encodedFile, 'base64').toString(), launch.payloadFile)
  assert.ok(workerScript.includes(digest))
  assert.ok(workerScript.indexOf('ComputeHash($bytes)') < workerScript.indexOf('ConvertFrom-Json'))
  assert.equal(JSON.parse(launch.payload).env.PATH, path)
  assert.ok(!workerScript.includes(path))
})

test('POSIX external launcher executes an exact finite worker and exposes its observed result', { skip: process.platform === 'win32' }, async () => {
  const root = await mkdtemp(join(tmpdir(), 'suite-component-launcher-'))
  try {
    const worker = join(root, 'worker.mjs'), job = join(root, 'job.json'), result = join(root, 'result.json')
    await writeFile(job, JSON.stringify({ result, operation }))
    await writeFile(worker, `import {readFile,writeFile} from 'node:fs/promises'; const job=JSON.parse(await readFile(process.argv[2])); await writeFile(job.result,JSON.stringify({operation:job.operation,pid:process.pid,outside:process.argv[3],home:process.env.HOME,manager:process.env.AGENT_MANAGER_HOME??null}));`)
    const receipt = await launchComponentWorker({ worker, job, operation, config: { base: root, input: { HOME: root, AGENT_MANAGER_HOME: '/live/state' }, env: {} } })
    let observed
    for (let index = 0; index < 100; index++) {
      try { observed = JSON.parse(await readFile(result, 'utf8')); break } catch (error) { if (error.code !== 'ENOENT') throw error }
      await delay(20)
    }
    assert.deepEqual(observed, { operation, pid: receipt.pid, outside: '--outside-lifecycle', home: root, manager: null })
    assert.equal(receipt.outsideLifecycle, true)
  } finally { await rm(root, { recursive: true, force: true }) }
})
