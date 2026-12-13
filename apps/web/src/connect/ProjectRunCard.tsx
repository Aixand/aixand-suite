import { useState } from 'react'
import { Badge, Button } from 'bbb-design'
import { fileSize, type ProjectRun, type ProjectTestRequest } from './model'
import { ProjectComparisonCard } from './ProjectComparisonCard'
import type { AgentsModel } from '../agents/model'
import './connect.css'
import { ProjectProfile } from './ProjectProfile'
import { ProjectTestDialog } from './ProjectTestDialog'

const labels: Record<string, string> = { preparing: 'Preparing snapshot', sending: 'Sending project', staging: 'Preparing remote folder',
  starting: 'Starting tests', running: 'Testing', waiting: 'Needs your response', uncertain: 'Check run status', failed: 'Run failed', cancelled: 'Stopped', completed: 'Tests finished' }
const outcomes: Record<string, string> = { passed: 'Tests passed', failed: 'Tests failed', blocked: 'Tests blocked', unconfirmed: 'Review test result' }

export function ProjectRunCard({ run, connected, agents, onAction, onOpen, onStartTest }: {
  run: ProjectRun; connected: boolean
  agents?: AgentsModel
  onAction?: (id: string, action: 'cancel' | 'check', targetId?: string) => Promise<unknown>
  onOpen?: (id: string) => void
  onStartTest?: (copyId: string, request: ProjectTestRequest) => Promise<unknown>
}) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const copy = run.purpose === 'copy'
  const copyLabel: Record<string, string> = { completed: 'Project ready', failed: 'Copy failed', uncertain: 'Check copy status' }
  const label = (copy && copyLabel[run.status]) || (run.report ? outcomes[run.report.outcome] : labels[run.status] ?? run.status)
  const active = !['completed', 'failed', 'cancelled'].includes(run.status)
  async function act(action: 'cancel' | 'check') {
    setBusy(true); setError('')
    try { await onAction?.(run.id, action) } catch (cause) { setError((cause as Error).message) }
    finally { setBusy(false) }
  }
  if (run.purpose === 'matrix') return <ProjectComparisonCard run={run} connected={connected} onAction={onAction} onOpen={onOpen} />
  return <article className="connect-transfer connect-project-run" aria-label={`Project ${copy ? 'copy' : 'test'}: ${run.project} on ${run.device}`}>
    <div className="connect-row"><strong>{run.project} → {run.device}</strong><Badge>{label}</Badge></div>
    {!copy && <ProjectProfile run={run} />}
    {run.status === 'sending' && <><progress aria-label={`Project transfer progress for ${run.project}`} max={Math.max(1, run.size)} value={run.bytesSent} />
      <p>{fileSize(run.bytesSent)} / {fileSize(run.size)}</p></>}
    {run.fileCount != null && <p>{run.fileCount} source files · {fileSize(run.sourceBytes ?? 0)}</p>}
    {run.cwd && <p className="connect-path">{copy ? 'Project folder' : 'Remote workspace'}: <code>{run.cwd}</code></p>}
    {run.command && !run.report?.checks.length && <p className="connect-path">Test command <code>{run.command}</code></p>}
    {run.status === 'waiting' && <p>Open the remote chat to answer Codex or approve a command.</p>}
    {run.report && <div><p>{run.report.summary}</p><p className="settings-help">Test report from Codex on {run.device}. Execution details are in the remote chat.</p>
      {!!run.report.checks.length && <ul>{run.report.checks.map((check, i) => <li className="connect-path" key={i}>
        <code>{check.command}</code> · {check.exitCode === null ? 'Not run' : `Exit ${check.exitCode}`}
        {check.output && <details><summary>Command output</summary><pre className="connect-command-output">{check.output}</pre></details>}
      </li>)}</ul>}
    </div>}
    {run.snapshotId && <details><summary>Snapshot details</summary><p className="connect-path">Source identity: <code>{run.snapshotId}</code></p>
      <p>Includes current working files. Dependency folders, build output, common credentials{run.gitIgnored ? ', and Git-ignored untracked files' : ''} are excluded.</p>
      {!!run.excludedCount && <p>{run.excludedCount} additional paths excluded.</p>}</details>}
    {run.error && <p>{run.error}</p>}
    {!connected && active && <p role="status">Reconnect to refresh this run’s progress.</p>}
    <div className="connect-row">
      {copy && run.status === 'completed' && run.cwd && run.deviceId && agents && onStartTest &&
        <ProjectTestDialog copy={run} agents={agents} connected={connected} onStart={(request) => onStartTest(run.id, request)} />}
      {onOpen && run.cwd && run.childChatId && !run.childConversationDeleted && <Button variant="secondary" size="sm" onPress={() => onOpen(run.childChatId!)}>{run.status === 'waiting' ? 'Open chat to respond' : 'Open remote chat'}</Button>}
      {onAction && run.status === 'uncertain' && <Button variant="secondary" size="sm" disabled={!connected || busy} onPress={() => { void act('check') }}>{copy ? 'Check project copy' : 'Check project run'}</Button>}
      {onAction && active && !(copy && run.stage === 'staging') && <Button variant="ghost" size="sm" disabled={!connected || busy || run.cancelRequested} onPress={() => { void act('cancel') }}>{run.cancelRequested ? 'Stopping…' : copy ? 'Stop project copy' : 'Stop project run'}</Button>}
    </div>
    {error && <p role="alert">{error}</p>}
  </article>
}
