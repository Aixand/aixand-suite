import { Button, Icon } from 'bbb-design'
import { AgentQuestions } from './AgentQuestions'
import type { BackendResponse, ChatRequest } from './model'

export type AnswerValues = { decision?: string; answers?: Record<string, string>; response?: BackendResponse }
export function AgentRequest({ request, disabled, onAnswer }: {
  request: ChatRequest
  disabled: boolean
  onAnswer: (requestId: string, values: AnswerValues) => Promise<void>
}) {
  const questions = request.params.questions
  if (['item/tool/requestUserInput', 'sdk/question'].includes(request.method) && questions) {
    return <AgentQuestions key={request.requestId} request={request} disabled={disabled} onAnswer={onAnswer} />
  }
  if (['server-manager/request', 'conversation-manager/request'].includes(request.method) && request.params.kind === 'permission') {
    return <section className="command-agent-request" aria-label="Agent approval"><strong>Approval requested</strong><p>{request.params.message}</p>
      {request.autoApprovalError && <p role="alert">Automatic approval failed: {request.autoApprovalError}. Choose an option below to respond manually.</p>}
      <div className="command-answer-options">{request.params.choices?.map(option => <Button key={option.option_id ?? option.optionId} disabled={disabled}
        onPress={() => { void onAnswer(request.requestId, { response: { outcome: 'selected', option_id: (option.option_id ?? option.optionId)! } }) }}>{option.name}</Button>)}
        <Button variant="ghost" disabled={disabled} onPress={() => { void onAnswer(request.requestId, { response: { outcome: 'cancelled' } }) }}>Cancel permission request</Button>
      </div></section>
  }
  const mcpToolApproval = request.method === 'mcpServer/elicitation/request' && request.params.mode === 'form'
    && request.params._meta?.codex_approval_kind === 'mcp_tool_call' && request.params.requestedSchema?.type === 'object'
    && !Object.keys(request.params.requestedSchema.properties ?? {}).length && !request.params.requestedSchema.required?.length
  const approval = mcpToolApproval || ['item/commandExecution/requestApproval', 'item/fileChange/requestApproval', 'item/permissions/requestApproval'].includes(request.method)
  return <section className="command-agent-request" aria-label="Agent approval">
    <div className="command-request-heading"><Icon name="info" /><strong>{approval ? 'Approval requested' : 'Agent needs your input'}</strong></div>
    {request.autoApprovalError && <p role="alert">Automatic approval failed: {request.autoApprovalError}. Use the approval buttons below to respond manually.</p>}
    {request.params.reason && <p>{request.params.reason}</p>}
    {request.params.message && <p>{request.params.message}</p>}
    {request.params.command && <pre>{request.params.command}</pre>}
    {request.params.networkApprovalContext && <p>Network access: {request.params.networkApprovalContext.host} ({request.params.networkApprovalContext.protocol})</p>}
    {request.params.permissions !== undefined && <pre>{JSON.stringify(request.params.permissions, null, 2)}</pre>}
    <div className="command-answer-options">
      {approval && <Button disabled={disabled} onPress={() => { void onAnswer(request.requestId, { decision: 'accept' }) }}>Approve once</Button>}
      {(approval || request.method === 'mcpServer/elicitation/request') &&
        <Button variant="ghost" disabled={disabled} onPress={() => { void onAnswer(request.requestId, { decision: 'decline' }) }}>Deny</Button>}
      {!approval && request.method !== 'mcpServer/elicitation/request' && <p>Use Stop to cancel this request.</p>}
    </div>
  </section>
}
