import { randomUUID } from '../uuid'
import { useEffect, useRef, useState } from 'react'
import { Badge, Button, Icon, Select, Sheet, Textarea } from 'bbb-design'
import { PageLoading } from '../components/PageLoading'
import type { Workspace } from '../workspace/model'
import type { Activity, ActivityHistory, Monitor, WorkflowHistory } from './model'
import { chatSupervision, supervisionChat, supervisionLabel } from './supervision'
import './supervision.css'

export function SupervisionBadge({ monitor }: { monitor: Monitor }) {
  return <span className={`supervision-badge supervision-badge--${monitor.state}`}><Icon name="eye" />{supervisionLabel(monitor)}</span>
}

/** Resolve old monitor bookmarks into the conversation that owns the mandate. */
export function SupervisionLink({ workspace: w, monitorId, navigate }: { workspace: Workspace; monitorId: string; navigate: (route: string) => void }) {
  useEffect(() => { void w.command.open(monitorId); return () => { void w.command.open(null) } }, [monitorId])
  const monitor = w.command.monitors.find(row => row.id === monitorId)
  const linkedChat = monitor && [supervisionChat(monitor), monitor.supervisorChatId]
    .find(id => id && w.chats.chats.some(chat => chat.id === id))
  useEffect(() => { if (linkedChat) navigate(`chat/${linkedChat}/supervision/${monitorId}`) }, [linkedChat, monitorId])
  if (monitor && !linkedChat) return <section className="supervision-resolving" aria-label="Supervision">
    <h1>Supervision</h1>
    <Button variant="ghost" onPress={() => navigate('chat/supervising')}>Back to chats</Button>
    <SupervisionControl workspace={w} focusId={monitorId} navigate={navigate} standalone />
  </section>
  return <div className="supervision-resolving"><PageLoading label="Opening the supervising conversation…" size="panel" />
    {w.command.error && <p role="alert">{w.command.error}</p>}
    <Button variant="ghost" onPress={() => navigate('chat/supervising')}>Back to chats</Button></div>
}

type EvidenceKind = 'evidence' | 'action' | 'workflow-run-get'
const evidenceKey: Record<EvidenceKind, string> = { evidence: 'evidenceId', action: 'actionId', 'workflow-run-get': 'runKey' }

function mergeActivity(earlier: Activity[], later: Activity[]) {
  return [...new Map([...earlier, ...later].map(entry => [entry.sequence, entry])).values()]
    .sort((a, b) => a.sequence - b.sequence)
}

function SupervisionActivity({ recent, nextBefore, load, read }: {
  recent: Activity[]; nextBefore: number | null
  load: (before: number) => Promise<ActivityHistory>
  read: (id: string, kind?: EvidenceKind) => Promise<void>
}) {
  const [history, setHistory] = useState<ActivityHistory>(() => ({ entries: recent, nextBefore }))
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')
  useEffect(() => {
    setHistory(previous => {
      const newest = previous.entries.at(-1)
      // A burst can roll the entire previous page out of the live window.
      if (!newest || (recent[0] && newest.sequence < recent[0].sequence))
        return { entries: recent, nextBefore }
      return { entries: mergeActivity(previous.entries, recent), nextBefore: previous.nextBefore }
    })
  }, [recent, nextBefore])
  async function loadOlder() {
    const before = history.nextBefore
    if (before === null || loading) return
    setLoading(true); setError('')
    try {
      const page = await load(before)
      setHistory(previous => previous.nextBefore === before
        ? { entries: mergeActivity(page.entries, previous.entries), nextBefore: page.nextBefore }
        : previous)
    } catch (cause) { setError(cause instanceof Error ? cause.message : 'Could not load older activity.') }
    finally { setLoading(false) }
  }
  return <section aria-label="Supervision activity"><h3>Activity</h3>
    {history.nextBefore !== null && <Button variant="ghost" size="sm" onPress={() => { void loadOlder() }} disabled={loading}>Load older activity</Button>}
    {error && <p role="alert">{error}</p>}
    <ol className="supervision-activity" aria-busy={loading}>{history.entries.map(entry => <li key={entry.sequence}>
      <p>{entry.text}</p><small>{new Date(entry.createdAt).toLocaleString()}</small>
      {entry.evidenceId && <Button variant="ghost" size="sm" onPress={() => { void read(entry.evidenceId!) }}>Read report</Button>}
      {entry.actionId && <Button variant="ghost" size="sm" onPress={() => { void read(entry.actionId!, 'action') }}>Inspect action</Button>}
    </li>)}</ol>
  </section>
}

export function SupervisionControl({ workspace: w, chatId, focusId, navigate, standalone = false }: {
  workspace: Workspace; chatId?: string; focusId?: string; navigate: (route: string) => void; standalone?: boolean
}) {
  const monitors = standalone ? w.command.monitors.filter(monitor => monitor.id === focusId) : chatSupervision(w.command.monitors, chatId)
  const [open, setOpen] = useState(Boolean(focusId))
  const [selected, setSelected] = useState(focusId ?? '')
  const [direction, setDirection] = useState('')
  const [evidence, setEvidence] = useState<{ id: string; kind: EvidenceKind; text: string; nextOffset: number | null } | null>(null)
  const [olderWorkflowRuns, setOlderWorkflowRuns] = useState<(WorkflowHistory & { monitorId: string }) | null>(null)
  const [loadingRuns, setLoadingRuns] = useState(false)
  const [error, setError] = useState('')
  const retry = useRef<{ signature: string; key: string } | null>(null)
  const current = monitors.find(row => row.id === selected) ?? monitors[0]
  const detail = w.command.detail?.monitor.id === current?.id ? w.command.detail : null
  const monitor = detail?.monitor ?? current
  const visibleMonitor = useRef(monitor?.id); visibleMonitor.current = monitor?.id
  useEffect(() => { setOpen(Boolean(focusId)); setSelected(focusId ?? ''); setDirection(''); setEvidence(null); setError('') }, [chatId, focusId])
  useEffect(() => {
    if (standalone) return
    void w.command.open(open && current ? current.id : null)
    return () => { void w.command.open(null) }
  }, [open, current?.id, standalone])
  if (!monitor) return null
  const olderRuns = olderWorkflowRuns?.monitorId === monitor.id ? olderWorkflowRuns : null
  const history = detail?.workflowHistory
  const nextRunPage = olderRuns ? olderRuns.nextBefore : history?.nextBefore
  async function action(op: string, extra: object = {}) {
    const args = { monitorId: monitor.id, ...extra }
    const signature = JSON.stringify([op, args])
    if (!retry.current || retry.current.signature !== signature) retry.current = { signature, key: randomUUID() }
    setError('')
    try { await w.command.mutate(op, { key: retry.current.key, ...args }); retry.current = null; setDirection('') }
    catch (cause) { setError(cause instanceof Error ? cause.message : 'Could not update supervision.') }
  }
  async function read(id: string, kind: EvidenceKind = 'evidence', offset = 0) {
    try {
      const page = await w.command.request<{ text: string; nextOffset: number | null }>(`command-${kind}`, {
        monitorId: monitor.id, [evidenceKey[kind]]: id, offset,
        ...(monitor.legacyReadOnly && kind !== 'workflow-run-get' ? { legacy: true } : {}),
      })
      if (visibleMonitor.current !== monitor.id) return
      setEvidence(prior => ({ id, kind, text: offset && prior?.id === id && prior.kind === kind ? prior.text + page.text : page.text, nextOffset: page.nextOffset }))
      setError('')
    } catch (cause) {
      if (visibleMonitor.current === monitor.id) setError(cause instanceof Error ? cause.message : 'Could not read the saved evidence.')
    }
  }
  async function loadOlderRuns() {
    if (!nextRunPage || loadingRuns) return
    setLoadingRuns(true)
    try {
      const page = await w.command.request<WorkflowHistory>('command-workflow-run-history', { monitorId: monitor.id, before: nextRunPage })
      setOlderWorkflowRuns(prior => ({
        ...page, monitorId: monitor.id, runs: [...(prior?.monitorId === monitor.id ? prior.runs : []), ...page.runs],
      }))
      setError('')
    } catch (cause) { setError(cause instanceof Error ? cause.message : 'Could not read the archived workflow runs.') }
    finally { setLoadingRuns(false) }
  }
  const body = <>
    {monitors.length > 1 && <Select label="Responsibility" value={monitor.id} options={monitors.map(row => ({ id: row.id, label: row.title }))}
      onChange={id => { setSelected(id); setEvidence(null); setDirection(''); setError('') }} />}
    <section aria-label="Supervision progress"><h3>{monitor.title}</h3><p className="supervision-preserve">{monitor.progress}</p>
      <Badge tone="neutral">{supervisionLabel(monitor)}</Badge>
      {monitor.parentMonitorId && <p><a href={`#/chat/supervision/${monitor.parentMonitorId}`}>Open parent monitor</a></p>}
      {monitor.suspendedByParent && monitor.parentMonitorId && <p role="status">Waiting for the parent monitor to resume.</p>}
      {monitor.assignment?.kind === 'group' && <p>Group {monitor.assignment.id}</p>}
      {monitor.error && <p role="alert">{monitor.error}</p>}
      {!monitor.legacyReadOnly && !w.command.connected && <p role="status">Offline. Supervision continues while the server is running.</p>}
      {!monitor.legacyReadOnly && <div className="supervision-actions">
        {['scheduled', 'running', 'waiting'].includes(monitor.state) && <Button variant="secondary" disabled={w.command.busy || !w.command.connected} onPress={() => { void action('command-pause') }}>Pause supervision</Button>}
        {['paused', 'needs_input'].includes(monitor.state) && <Button disabled={w.command.busy || !w.command.connected} onPress={() => { void action('command-resume') }}>Resume supervision</Button>}
        {!['cancelled', 'completed'].includes(monitor.state) && <Button variant="ghost" disabled={w.command.busy || !w.command.connected} onPress={() => { void action('command-cancel') }}>Stop supervision</Button>}
      </div>}
    </section>
    <details open><summary>Brief and requirements</summary><p className="supervision-preserve">{monitor.instruction}</p>
      {monitor.completionCriteria && <><h3>Completion criteria</h3><p className="supervision-preserve">{monitor.completionCriteria}</p></>}
      {monitor.memory && <><h3>Remembered progress</h3><p className="supervision-preserve">{monitor.memory}</p></>}
    </details>
    {!detail && <p role="status">Loading supervision details…</p>}
    {w.command.error && <p role="alert">{w.command.error} <Button variant="ghost" onPress={() => { void w.command.open(monitor.id) }}>Retry</Button></p>}
    {detail && <>
      <section aria-label="Watched resources"><h3>Watching</h3>
        {detail.watches.length ? <ul className="supervision-resources">{detail.watches.map((watch, index) => <li key={watch.id ?? index}>
          <Badge tone="neutral">{watch.kind === 'nested_monitor' ? 'Child monitor' : watch.kind === 'delegated_report' ? 'Delegated task' : watch.queueId ? 'Queued follow-up' : watch.kind}</Badge>
          {watch.kind === 'chat' ? <a href={`#/chat/${watch.targetId}`}>{w.chats.chats.find(chat => chat.id === watch.targetId)?.title ?? 'Open watched chat'}</a>
            : watch.kind === 'workflow' ? <a href={`#/workflows/runs/${watch.targetId}`}>Open workflow</a>
              : watch.kind === 'nested_monitor' ? <a href={`#/chat/supervision/${watch.targetId}`}>Open child monitor</a>
              : watch.kind === 'delegated_report' && watch.parentChatId ? <a href={`#/chat/${watch.parentChatId}`}>{watch.targetId}</a>
              : <span>{watch.kind === 'timer' ? watch.intervalSeconds ? `Every ${watch.intervalSeconds / 60} minutes` : watch.nextAt ? new Date(watch.nextAt).toLocaleString() : 'Scheduled timer' : watch.targetId}</span>}
          <small>{watch.error ? `Unavailable (${watch.error})` : watch.done ? 'Settled' : monitor.legacyReadOnly ? 'Recorded pending' : 'Active'}</small>
        </li>)}</ul> : <p>The supervisor will choose what to watch.</p>}
      </section>
      {!!detail.delegations?.length && <section aria-label="Delegated work"><h3>Delegated work</h3><ul className="supervision-resources">
        {detail.delegations.map(launch => <li key={launch.id}><a href={`#/chat/${launch.chatId}`}>{launch.title}</a><small>{launch.status}</small></li>)}
      </ul></section>}
      {!!history?.runs.length && <section aria-label="Archived workflow runs"><h3>Archived workflow runs</h3><ul className="supervision-resources">
        {[...history.runs, ...(olderRuns?.runs ?? [])].map(run => <li key={run.key}>
          <Button variant="ghost" size="sm" onPress={() => { void read(run.key, 'workflow-run-get') }}>{run.jobId ?? run.key}</Button>
          {run.state && <small>{run.state}</small>}
        </li>)}</ul>
        {nextRunPage && <Button variant="ghost" size="sm" disabled={loadingRuns} onPress={() => { void loadOlderRuns() }}>Load older runs</Button>}
      </section>}
      {!monitor.legacyReadOnly && monitor.state !== 'cancelled' && <form className="supervision-direction" onSubmit={event => { event.preventDefault(); if (direction.trim()) void action('command-update', { expectedRevision: monitor.revision, direction: direction.trim() }) }}>
        <Textarea label="Update the brief" rows={3} value={direction} maxLength={32000} onChange={event => setDirection(event.target.value)} />
        <Button type="submit" disabled={!direction.trim() || w.command.busy || !w.command.connected}>Save direction</Button>
      </form>}
      <SupervisionActivity key={monitor.id} recent={detail.activity} nextBefore={detail.nextActivityBefore ?? null} read={read}
        load={before => w.command.request<ActivityHistory>('command-activity', { monitorId: monitor.id, before, ...(monitor.legacyReadOnly ? { legacy: true } : {}) })} />
      {monitor.evidence.length > 0 && <section aria-label="Completion evidence"><h3>Evidence</h3><ul>{monitor.evidence.map(ref => <li key={ref}>
        {ref.startsWith('#/chat/') || ref.startsWith('#/workflows/') ? <a href={ref}>{ref}</a>
          : /^[\da-f]{8}-[\da-f-]{27}$/i.test(ref) ? <Button variant="ghost" onPress={() => { void read(ref) }}>{ref}</Button> : <span>{ref}</span>}
      </li>)}</ul></section>}
      {evidence && <section aria-label="Saved evidence"><h3>Saved evidence</h3><pre className="supervision-evidence">{evidence.text}</pre>
        {evidence.nextOffset !== null && <Button variant="ghost" onPress={() => { void read(evidence.id, evidence.kind, evidence.nextOffset!) }}>Read next part</Button>}</section>}
    </>}
    <details><summary>Execution settings</summary><p>{monitor.evaluations} / {monitor.limits.maxEvaluations} evaluations · {monitor.permissionMode}</p>
      {monitor.nesting && <p>{monitor.subtreeEvaluations ?? monitor.evaluations} evaluations including child monitors · Up to {monitor.nesting.maxChildren} child monitors across {monitor.nesting.maxDepth} levels</p>}
      <p>{monitor.profile ?? 'Automatic profile'}{monitor.limits.deadline ? ` · Due ${new Date(monitor.limits.deadline).toLocaleString()}` : ''}</p>
      {!monitor.legacyReadOnly && monitor.state !== 'cancelled' && <div className="supervision-actions">
        <Button variant="secondary" disabled={w.command.busy || !w.command.connected || monitor.limits.maxEvaluations >= 10000} onPress={() => { void action('command-update', {
          expectedRevision: monitor.revision, limits: { maxEvaluations: Math.min(10000, monitor.limits.maxEvaluations + 100) },
        }) }}>Allow 100 more evaluations</Button>
        <Button variant="ghost" disabled={w.command.busy || !w.command.connected} onPress={() => { void action('command-update', { expectedRevision: monitor.revision, freshSession: true }) }}>Use a fresh execution chat</Button>
      </div>}
      {monitor.supervisorChatId && monitor.supervisorChatId !== chatId && w.chats.chats.some(chat => chat.id === monitor.supervisorChatId) &&
        <Button variant="ghost" onPress={() => { setOpen(false); navigate(`chat/${monitor.supervisorChatId}`) }}>Open execution chat</Button>}
    </details>
    {error && <p role="alert">{error}</p>}
  </>
  if (standalone) return <div className="supervision-sheet">{body}</div>
  return <Sheet title="Supervision" side="end" open={open} onOpenChange={setOpen} bodyClassName="supervision-sheet"
    trigger={<Button variant="ghost" size="sm" className="supervision-trigger" aria-label={`${supervisionLabel(monitor)}: open supervision`}>
      <SupervisionBadge monitor={monitor} />{monitors.length > 1 && <span>({monitors.length})</span>}<Icon name="chevron-down" />
    </Button>}>{body}</Sheet>
}
