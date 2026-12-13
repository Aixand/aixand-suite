import { useEffect, useRef, useState } from 'react'
import { useConnectionRecovery } from '../auth/useConnectionRecovery'
import { requestId } from '../terminals/connection'
import { JobError, JobsConnection, type JobEvents, type JobResult, type JobState } from './builder/jobs'
import type { Failure, Json, RunEvent } from './ir'

const storage = 'aixand.ir.workflow.run.v1'
type SavedRun = { key: string; source: string; inputs: Record<string, Json>; id?: string }
type Job = { id: string; state: JobState }
const transient = new Set(['connection_lost', 'runner_timeout', 'runner_connection', 'runner_protocol', 'runner_route_unavailable'])

function restore(): SavedRun | null {
  try {
    const saved = JSON.parse(localStorage.getItem(storage) ?? 'null')
    return saved && typeof saved.key === 'string' && typeof saved.source === 'string' && saved.inputs && typeof saved.inputs === 'object' ? saved : null
  } catch {
    return null
  }
}

export function useEditorJob(enabled: boolean) {
  const [saved, setSaved] = useState(restore)
  const currentRun = useRef(saved)
  const connection = useRef<JobsConnection | null>(null)
  const generation = useRef(0)
  const [connected, setConnected] = useState(false)
  const [running, setRunning] = useState(false)
  const [retryable, setRetryable] = useState(false)
  const [events, setEvents] = useState<RunEvent[]>([])
  const [outputs, setOutputs] = useState<JobResult['result']>(null)
  const [failure, setFailure] = useState<Failure | null>(null)
  const recovery = useConnectionRecovery(connect, enabled)

  function save(run: SavedRun | null) {
    currentRun.current = run
    setSaved(run)
    try {
      if (run) localStorage.setItem(storage, JSON.stringify(run))
      else localStorage.removeItem(storage)
    } catch {
      // The current connection can still monitor its job.
    }
  }

  async function monitor(client: JobsConnection, run: SavedRun, submit = false) {
    const version = ++generation.current
    const watching = () => connection.current === client && generation.current === version
    setRunning(true)
    setRetryable(false)
    setFailure(null)
    setOutputs(null)
    setEvents([])
    try {
      let id = run.id
      if (!id) {
        let job = await client.request<Job | null>('lookup', { key: run.key })
        if (!watching()) return
        if (!job && submit) {
          const response = await client.request<{ job: Job }>('submit', { submission: {
            key: run.key, workflow: JSON.parse(run.source), inputs: run.inputs, metadata: { origin: 'aixand.workflow-editor' },
          } })
          job = response.job
        }
        if (!watching()) return
        if (!job) {
          setRetryable(true)
          setRunning(false)
          return
        }
        id = job.id
        save({ ...run, id })
      }
      let after = 0
      while (watching()) {
        const page: JobEvents = await client.request('events', { id, after })
        if (!watching()) return
        const observations = page.events.filter((event) => event.kind === 'ir' && event.data.event !== 'agent_session')
        setEvents((previous) => [...previous, ...observations.map((event) => event.data as RunEvent)])
        after = page.next_after
        if (page.has_more) continue
        if (page.state !== 'queued' && page.state !== 'running') {
          const final = await client.request<JobResult>('result', { id })
          if (!watching()) return
          setOutputs(final.result)
          setFailure(final.error ?? (final.state !== 'completed' ? { code: final.state, message: `Run ${final.state}.` } : null))
          setRunning(false)
          return
        }
        await new Promise((resolve) => setTimeout(resolve, 350))
      }
    } catch (error) {
      if (!watching()) return
      if (error instanceof JobError && transient.has(error.code)) {
        setFailure({ code: error.code, message: 'Reconnecting to the retained workflow run.' })
        client.close()
        setConnected(false)
        recovery.failed()
        return
      }
      setFailure(error instanceof JobError ? { code: error.code, message: error.message }
        : { code: 'request', message: error instanceof Error ? error.message : 'Workflow request failed.' })
      setRunning(false)
    }
  }

  function connect() {
    connection.current?.close()
    setConnected(false)
    const client = new JobsConnection(() => {
      if (connection.current !== client) return
      recovery.ready()
      setConnected(true)
      const run = currentRun.current
      if (run) void monitor(client, run)
    }, () => {
      if (connection.current !== client) return
      setConnected(false)
      recovery.failed()
    })
    connection.current = client
  }

  useEffect(() => () => {
    const previous = connection.current
    connection.current = null
    previous?.close()
  }, [enabled])

  function start(source: string, inputs: Record<string, Json>) {
    if (!connection.current || !connected) return
    const run = { key: requestId(), source, inputs }
    save(run)
    void monitor(connection.current, run, true)
  }

  function retry() {
    if (connected && connection.current && currentRun.current) {
      void monitor(connection.current, currentRun.current, true)
    }
  }

  async function cancel() {
    const client = connection.current
    const run = currentRun.current
    if (!client || !run || !connected) return
    try {
      const job = await client.request<Job | null>('cancel_key', { key: run.key })
      if (client !== connection.current || currentRun.current?.key !== run.key) return
      if (!job) {
        ++generation.current
        save(null)
        setRunning(false)
        setRetryable(false)
        setFailure({ code: 'cancelled', message: 'Submission cancelled.' })
      }
    } catch (error) {
      if (client === connection.current && currentRun.current?.key === run.key) {
        setFailure({ code: 'cancel_request', message: error instanceof Error ? error.message : 'Cancellation failed.' })
      }
    }
  }

  return { connected, running, retryable, events, outputs, failure, executedSource: saved?.source ?? '', start, retry, cancel }
}
