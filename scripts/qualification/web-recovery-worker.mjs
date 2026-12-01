import { readFile } from 'node:fs/promises'
import { join, dirname } from 'node:path'
import { pathToFileURL } from 'node:url'
import { execFile } from 'node:child_process'
import { promisify } from 'node:util'

const job = JSON.parse(await readFile(process.argv[2], 'utf8'))
const fromRuntime = path => import(pathToFileURL(join(job.root, path)))
const { atomicJson } = await fromRuntime('updates.mjs')
await atomicJson(join(dirname(process.argv[2]),'lease.json'),{operation:job.operation,pid:process.pid})
const lifecycle = await fromRuntime('runtime.mjs')
const { runComponentWorker } = await fromRuntime('component-update-worker.mjs')
const config = lifecycle.configuration(job.root, { ...process.env, AIXAND_LOCAL_HOME: job.base })
let interrupted = false
try {
  await runComponentWorker(config, job, { outsideLifecycle: true, lifecycle: {
    ...lifecycle,
    configuration(root, input) {
      if (!interrupted) {
        interrupted = true
        throw new Error('Qualification interrupted activation before runtime startup')
      }
      return lifecycle.configuration(root, input)
    },
  } })
} catch (error) {
  if (!interrupted || error.message !== 'Qualification interrupted activation before runtime startup') throw error
}
finally {
  if (process.platform === 'win32' && /^AixandComponentUpdate-[a-f0-9-]{36}$/.test(job.taskName || '')) {
    const program=join(process.env.SystemRoot,'System32/WindowsPowerShell/v1.0/powershell.exe')
    await promisify(execFile)(program,['-NoProfile','-NonInteractive','-Command',
      `Unregister-ScheduledTask -TaskName '${job.taskName}' -Confirm:$false`],
      {timeout:30000,windowsHide:true}).catch(() => {})
  }
}
