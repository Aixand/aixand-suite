import { DatabaseSync } from 'node:sqlite'
import { readdirSync, statSync } from 'node:fs'
import { dirname, extname, join } from 'node:path'
import { setTimeout as delay } from 'node:timers/promises'
import { readSources } from './dev-sources.mjs'

const editable = ['agent-manager', 'carrier']
const dataExtensions = new Set(['.py', '.pyi', '.toml', '.json', '.yaml', '.yml', '.js', '.mjs'])
const ignored = new Set(['__pycache__', 'build', 'dist', 'node_modules', 'target', 'tests'])

function stamp(path) {
  try {
    const info = statSync(path, { bigint: true })
    return `${info.ino}:${info.size}:${info.mtimeNs}:${info.ctimeNs}`
  } catch (error) {
    if (error.code !== 'ENOENT') throw error
    return null
  }
}

function collect(directory, include, snapshot) {
  let entries
  try {
    entries = readdirSync(directory, { withFileTypes: true })
  } catch (error) {
    if (error.code !== 'ENOENT') throw error
    return
  }
  for (const entry of entries) {
    if (entry.name.startsWith('.') || ignored.has(entry.name)) continue
    const path = join(directory, entry.name)
    if (entry.isDirectory()) collect(path, include, snapshot)
    else if (include(entry.name)) snapshot.set(path, stamp(path))
  }
}

function changed(before, after) {
  return before.size !== after.size || [...before].some(([path, value]) => after.get(path) !== value)
}

export async function reloadBlocker({ root, serviceNames, isolated, uc, runner }) {
  try {
    let after = 0
    while (true) {
      const page = await runner({ op: 'list', after, limit: 100 })
      if (!Array.isArray(page?.jobs) || page.jobs.length > 100) throw new Error('Invalid jobs page')
      if (page.jobs.some(job => ['queued', 'running'].includes(job.state)))
        return 'Waiting for queued or running Runner jobs to finish.'
      if (page.jobs.length < 100) break
      const next = page.jobs.at(-1).sequence
      if (!Number.isSafeInteger(next) || next <= after) throw new Error('Invalid job sequence')
      after = next
    }
  } catch {
    return 'Runner activity is unavailable.'
  }

  try {
    let cursor
    const seen = new Set()
    do {
      const page = JSON.parse(await uc(['--json', 'ls', '--projection', 'with-labels', '--page-size', '100',
        ...(cursor ? ['--cursor', cursor] : [])]))
      if (!Array.isArray(page.items)) throw new Error('Invalid sessions page')
      for (const row of page.items) {
        if (serviceNames.includes(row.name) || !['running', 'starting', 'stopping'].includes(row.lifecycle.state)) continue
        const owner = row.labels?.['suite.root']
        if (owner === root || (!owner && (isolated || row.labels?.app === 'aixand-suite' ||
          row.labels?.['cm.app'] === 'conversation-manager')))
          return 'Waiting for managed workspace sessions to stop.'
      }
      cursor = page.next_cursor
      if (seen.has(cursor)) throw new Error('Repeated sessions cursor')
      if (cursor) seen.add(cursor)
    } while (cursor)
  } catch {
    return 'Undercurrent activity is unavailable.'
  }
  return null
}

export function sourceWatcher(root, profile) {
  const components = editable.filter(name => profile?.sources[name])
  if (!components.length)
    throw new Error('Prepare Agent Manager or Carrier with --source before using --watch-sources.')
  const native = profile.sources.undercurrent && dirname(profile.sources.undercurrent.path)
  const metadataFiles = [join(root, 'scripts/runtime/dependencies.lock.json'),
    ...Object.values(profile.sources).map(source => join(source.path, 'pyproject.toml'))]
  const metadata = () => new Map(metadataFiles.map(path => [path, stamp(path)]))
  const packageWatch = name => {
    const { path, module } = profile.sources[name]
    const snapshot = new Map()
    for (const directory of [join(path, module), join(path, 'src', module)])
      collect(directory, file => dataExtensions.has(extname(file)), snapshot)
    return snapshot
  }
  const nativeWatch = () => {
    const snapshot = new Map()
    if (native) {
      for (const name of ['Cargo.toml', 'Cargo.lock', 'rust-toolchain.toml'])
        snapshot.set(name, stamp(join(native, name)))
      for (const name of ['crates', 'schemas', 'vendor'])
        collect(join(native, name), file => ['.rs', '.json'].includes(extname(file)) || file === 'Cargo.toml', snapshot)
    }
    return snapshot
  }

  // The database lock is released by the OS even if the watcher is killed.
  const lock = new DatabaseSync(join(profile.directory, 'source-watch.sqlite'))
  try {
    lock.exec('BEGIN IMMEDIATE')
  } catch (error) {
    lock.close()
    if (error.errcode === 5) throw new Error('A source watcher is already running for this checkout.')
    throw error
  }

  const close = () => lock.close()
  try {
    const initialMetadata = metadata()
    let lastNative = nativeWatch()
    const previous = new Map(components.map(name => [name, packageWatch(name)]))
    const stale = () => {
      const selected = readSources(root)
      if (selected?.key !== profile.key || selected.python !== profile.python ||
          JSON.stringify(selected.nativeBuild) !== JSON.stringify(profile.nativeBuild) ||
          Boolean(selected.nativeUndercurrent) !== Boolean(profile.nativeUndercurrent))
        return 'Source selection changed. Run ./dev.sh serve --watch-sources again.'
      if (changed(initialMetadata, metadata()))
        return `Dependency metadata changed. Run ./dev.sh ${profile.nativeBuild ? 'develop --full-stack' : 'prepare'} with your source selection, then start the watcher again.`
      return null
    }
    return {
      stale, close,
      async watch({ blocker, reload, signal }) {
        const pending = new Set()
        let lastChange = 0
        let lastNotice
        let retryAfterEdit = false
        console.log(`Watching source edits for ${components.join(' and ')}. Ctrl+C stops watching and leaves services running.`)
        while (!signal.aborted) {
          const reason = stale()
          if (reason) {
            console.log(reason)
            return
          }
          const nextNative = nativeWatch()
          if (changed(lastNative, nextNative)) {
            const build = profile.nativeBuild ? 'Rerun ./dev.sh develop --full-stack with your source selection.'
              : 'Rebuild the native tools.'
            console.log(`Undercurrent Rust inputs changed. ${build} Run ./dev.sh restart --component undercurrent for a native source stack.`)
            lastNative = nextNative
          }
          for (const name of components) {
            const snapshot = packageWatch(name)
            if (changed(previous.get(name), snapshot)) {
              previous.set(name, snapshot)
              pending.add(name)
              lastChange = Date.now()
              retryAfterEdit = false
            }
          }
          if (pending.size && !retryAfterEdit && Date.now() - lastChange >= 500) {
            const result = await blocker()
            if (signal.aborted) return
            if (result) {
              if (lastNotice !== result) console.log(`Source reload pending. ${result}`)
              lastNotice = result
            } else {
              const names = [...pending].join(' and ')
              const component = pending.has('carrier') ? 'carrier' : 'agent-manager'
              try {
                const deferred = await reload(component)
                if (deferred) {
                  if (lastNotice !== deferred) console.log(`Source reload pending. ${deferred}`)
                  lastNotice = deferred
                } else {
                  pending.clear()
                  lastNotice = undefined
                  console.log(`Reloaded ${names} from source.`)
                }
              } catch (error) {
                console.error(`Could not reload ${names}. ${error.message}\nThe watcher will retry after another source edit. Run ./dev.sh serve if a service needs recovery.`)
                retryAfterEdit = true
              }
            }
          }
          await delay(lastNotice ? 1500 : 300, undefined, { signal }).catch(error => {
            if (error.name !== 'AbortError') throw error
          })
        }
      },
    }
  } catch (error) {
    close()
    throw error
  }
}
